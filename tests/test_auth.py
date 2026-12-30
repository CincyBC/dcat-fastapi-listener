"""Catalog login: a fake Keycloak and a fake catalog on a local port."""

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import pytest

from dcat_listener import auth as auth_module
from dcat_listener.auth import ClientCredentials
from dcat_listener.hook import QueryBuffer
from dcat_listener.shipper import Shipper

SECRET = "s3cret-not-for-logs"


class Fake:
    def __init__(self):
        self.token_status = 200
        self.catalog_status = 200
        self.token_requests: list[dict] = []
        self.flushes: list[str | None] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                sent = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/token":
                    fake.token_requests.append({k: v[0] for k, v in parse_qs(sent.decode()).items()})
                    status = fake.token_status
                    body = {"access_token": f"tok-{len(fake.token_requests)}", "expires_in": 300}
                    if status != 200:
                        body = {"error_description": f"bad {SECRET}"}
                else:
                    fake.flushes.append(self.headers.get("Authorization"))
                    status, body = fake.catalog_status, {}
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"


@pytest.fixture
def fake():
    f = Fake()
    yield f
    f.server.shutdown()
    f.server.server_close()


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for name in ("DCAT_TOKEN_URL", "DCAT_CLIENT_ID", "DCAT_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(auth_module.time, "monotonic", lambda: now[0])
    return now


def shipper(fake, *, client=True):
    credentials = ClientCredentials.from_settings(f"{fake.url}/token", "apis", SECRET) if client else None
    buf = QueryBuffer()
    return buf, Shipper(buf, catalog_url=f"{fake.url}/api/v1/lineage/sql", api_slug="x", credentials=credentials)


async def flush(buf, ship):
    buf.record("GET", "/v1/users", {"users"})
    await ship.flush()


def warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "dcat_listener" and r.levelno == logging.WARNING]


def assert_no_secret(caplog):
    assert SECRET not in caplog.text
    assert "tok-" not in caplog.text


def test_settings_come_from_arguments_or_environment(monkeypatch):
    assert ClientCredentials.from_settings(None, None, None) is None
    monkeypatch.setenv("DCAT_TOKEN_URL", "http://kc/token")
    monkeypatch.setenv("DCAT_CLIENT_ID", "apis")
    assert ClientCredentials.from_settings(None, None, None) is None
    monkeypatch.setenv("DCAT_CLIENT_SECRET", SECRET)
    assert ClientCredentials.from_settings(None, None, None) is not None


async def test_token_is_sent_cached_and_renewed(fake, clock, caplog):
    caplog.set_level(logging.DEBUG)
    buf, ship = shipper(fake)
    await flush(buf, ship)
    clock[0] += 269
    await flush(buf, ship)
    clock[0] += 1
    await flush(buf, ship)
    assert fake.flushes == ["Bearer tok-1", "Bearer tok-1", "Bearer tok-2"]
    assert fake.token_requests[0] == {"grant_type": "client_credentials", "client_id": "apis", "client_secret": SECRET}
    assert not buf.snapshot()
    assert_no_secret(caplog)


async def test_no_client_configured_sends_no_authorization(fake):
    buf, ship = shipper(fake, client=False)
    await flush(buf, ship)
    assert fake.flushes == [None]
    assert fake.token_requests == []


@pytest.mark.parametrize("status", [401, 503])
async def test_keycloak_down_still_flushes_to_an_open_catalog(fake, caplog, status):
    fake.token_status = status
    buf, ship = shipper(fake)
    await flush(buf, ship)
    await flush(buf, ship)
    assert fake.flushes == [None, None]
    assert not buf.snapshot()
    assert len(warnings(caplog)) == 1
    assert_no_secret(caplog)


async def test_keycloak_unreachable(caplog):
    credentials = ClientCredentials("http://127.0.0.1:1/token", "apis", SECRET)
    buf = QueryBuffer()
    ship = Shipper(buf, catalog_url="http://127.0.0.1:1/x", api_slug="x", credentials=credentials)
    await flush(buf, ship)  # neither answers: nothing raises and nothing is lost
    assert buf.get("GET", "/v1/users") == {"users"}
    assert_no_secret(caplog)


@pytest.mark.parametrize("status", [401, 403])
async def test_a_refused_flush_warns_once_and_keeps_the_mappings(fake, caplog, status):
    caplog.set_level(logging.DEBUG)
    fake.catalog_status = status
    buf, ship = shipper(fake)
    await flush(buf, ship)
    await flush(buf, ship)
    assert buf.get("GET", "/v1/users") == {"users"}
    assert len(warnings(caplog)) == 1 and str(status) in warnings(caplog)[0]
    assert fake.flushes == ["Bearer tok-1", "Bearer tok-2"]  # a refused token is not kept
    assert_no_secret(caplog)

    fake.catalog_status = 200
    await ship.flush()
    assert not buf.snapshot()
    fake.catalog_status = status
    await flush(buf, ship)
    assert len(warnings(caplog)) == 2  # it warns again after a success
