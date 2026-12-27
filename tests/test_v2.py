import asyncio
import json
import os
import uuid

import httpx
import pytest
from fastapi import APIRouter, BackgroundTasks, FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from dcat_listener import attach_query_listener
from dcat_listener.hook import QueryBuffer, database_name


def _sqlite(tmp_path, name):
    engine = create_engine(f"sqlite:///{tmp_path / name}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE t (id INTEGER, v TEXT)"))
    return engine


def _run(engine, sql, **params):
    with engine.begin() as conn:
        conn.execute(text(sql), params)


def _attach(app, engines, **kwargs):
    return attach_query_listener(
        app, engines, catalog_url="http://catalog/x", api_slug="a", payload_version=2, **kwargs
    )


def _by_key(shipper):
    return {
        (m["method"], m["path"], m["database"]): (m["reads"], m["writes"])
        for m in shipper.build_payload()["mappings"]
    }


def test_two_engines_and_prefixed_router_templates(tmp_path):
    first, second = _sqlite(tmp_path, "one.db"), _sqlite(tmp_path, "two.db")
    app = FastAPI()
    inner = APIRouter(prefix="/things")
    outer = APIRouter(prefix="/v2")

    @inner.post("/{thing_id}")
    def save(thing_id: str):
        _run(first, "SELECT v FROM t WHERE id = :i", i=thing_id)
        _run(second, "INSERT INTO t (id, v) VALUES (1, :v)", v=thing_id)

    outer.include_router(inner)
    app.include_router(outer, prefix="/api")
    buf, shipper = _attach(app, [first, second])
    TestClient(app).post("/api/v2/things/PARAMSECRET")

    assert _by_key(shipper) == {
        ("POST", "/api/v2/things/{thing_id}", "one.db"): ({"t": ["id", "v"]}, {}),
        ("POST", "/api/v2/things/{thing_id}", "two.db"): ({}, {"t": ["id", "v"]}),
    }
    payload = shipper.build_payload()
    assert payload["version"] == 2 and payload["api_slug"] == "a"
    assert "PARAMSECRET" not in json.dumps(payload)
    assert "SELECT" not in json.dumps(payload)
    assert str(tmp_path) not in json.dumps(payload)


def test_engine_attached_after_startup(tmp_path):
    app = FastAPI()
    late = _sqlite(tmp_path, "late.db")

    @app.get("/q")
    def q():
        _run(late, "SELECT v FROM t")

    buf, shipper = _attach(app, None)
    client = TestClient(app)
    client.get("/q")
    assert _by_key(shipper) == {}
    shipper.attach_engine(late)
    shipper.attach_engine(late)
    client.get("/q")
    assert _by_key(shipper) == {("GET", "/q", "late.db"): ({"t": ["v"]}, {})}


def test_streaming_and_background_work_keep_the_route(tmp_path):
    engine = _sqlite(tmp_path, "s.db")
    app = FastAPI()

    @app.get("/stream")
    async def stream():
        def rows():
            yield "a\n"
            _run(engine, "SELECT v FROM t")
            yield "b\n"

        return StreamingResponse(rows())

    @app.post("/later")
    async def later(tasks: BackgroundTasks):
        tasks.add_task(_run, engine, "UPDATE t SET v = 'x'")

    @app.post("/spawn")
    async def spawn():
        async def work():
            await asyncio.sleep(0.05)
            _run(engine, "DELETE FROM t")

        app.state.task = asyncio.create_task(work())

    @app.get("/wait")
    async def wait():
        await app.state.task

    buf, shipper = _attach(app, engine)
    with TestClient(app) as client:
        client.get("/stream")
        client.post("/later")
        client.post("/spawn")
        client.get("/wait")
        got = _by_key(shipper)
    assert got[("GET", "/stream", "s.db")] == ({"t": ["v"]}, {})
    assert got[("POST", "/later", "s.db")] == ({}, {"t": ["v"]})
    assert got[("POST", "/spawn", "s.db")] == ({}, {"t": []})
    assert ("GET", "/wait", "s.db") not in got


def test_unmatched_urls_are_never_recorded(tmp_path):
    engine = _sqlite(tmp_path, "u.db")
    app = FastAPI()
    buf, shipper = _attach(app, engine)
    TestClient(app).get("/nowhere/PARAMSECRET")
    assert _by_key(shipper) == {}


def test_unparsed_statements_are_counted_and_harmless(tmp_path):
    engine = _sqlite(tmp_path, "p.db")
    app = FastAPI()

    @app.get("/x")
    def x():
        with engine.connect() as conn:
            conn.exec_driver_sql("REINDEX")
        return 1

    buf, shipper = _attach(app, engine)
    assert TestClient(app).get("/x").status_code == 200
    assert buf.unparsed == 1


def test_each_statement_is_parsed_once(tmp_path, monkeypatch):
    from dcat_listener import hook

    engine = _sqlite(tmp_path, "c.db")
    calls = []
    real = hook.analyze
    monkeypatch.setattr(hook, "analyze", lambda *a: calls.append(1) or real(*a))
    app = FastAPI()

    @app.get("/x")
    def x():
        _run(engine, "SELECT v FROM t WHERE id = :i", i=1)

    _attach(app, engine)
    client = TestClient(app)
    for _ in range(3):
        client.get("/x")
    assert len(calls) == 1


def test_database_name_has_no_host_or_credentials():
    engine = create_async_engine("postgresql+asyncpg://user:pw@host.example:5432/five")
    assert database_name(engine.sync_engine) == "five"


def test_buffer_merges_databases_for_version_1():
    buf = QueryBuffer()
    buf.record("GET", "/a", {"x"}, database="one")
    buf.record("GET", "/a", {"y"}, database="two")
    assert buf.snapshot() == {("GET", "/a"): {"x", "y"}}


async def test_records_made_during_a_failed_flush_are_merged(monkeypatch):
    app = FastAPI()
    buf, shipper = _attach(app, None)
    buf.record("GET", "/a", database="d", reads={"t": {"one"}})

    async def post(self, *args, **kwargs):
        buf.record("GET", "/a", database="d", reads={"t": {"two"}})
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    await shipper.flush()
    assert buf.snapshot_access()[("GET", "/a", "d")]["reads"] == {"t": {"one", "two"}}


async def test_records_made_during_a_good_flush_are_kept(monkeypatch):
    app = FastAPI()
    buf, shipper = _attach(app, None)
    buf.record("GET", "/a", database="d", reads={"t": {"one"}})

    async def post(self, url, **kwargs):
        buf.record("GET", "/b", database="d", reads={"t": {"two"}})
        return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    await shipper.flush()
    assert list(buf.snapshot_access()) == [("GET", "/b", "d")]


PG_URL = os.environ.get("DCAT_TEST_PG_URL")  # postgresql://user:pw@localhost:port/db


@pytest.mark.skipif(not PG_URL, reason="DCAT_TEST_PG_URL not set (throwaway Postgres)")
def test_real_asyncpg_and_psycopg_statements():
    from sqlalchemy import Column, Integer, MetaData, String, Table, Uuid, insert, select

    schema = f"s_{uuid.uuid4().hex[:8]}"
    metadata = MetaData(schema=schema)
    t = Table(
        "t", metadata,
        Column("id", Integer, primary_key=True), Column("v", String), Column("u", Uuid),
    )
    base = PG_URL.split("://", 1)[1]
    sync = create_engine("postgresql+psycopg://" + base)
    with sync.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
        metadata.create_all(conn)
    try:
        app = FastAPI()
        asy = create_async_engine("postgresql+asyncpg://" + base, poolclass=NullPool)

        @app.post("/a")
        async def a():
            async with asy.begin() as conn:
                await conn.execute(
                    insert(t).returning(t.c.id),
                    [{"v": str(i), "u": uuid.uuid4()} for i in range(1500)],
                )
                await conn.execute(select(t).where(t.c.id.in_([1, 2, 3])))
                await conn.execute(t.update().where(t.c.u == uuid.uuid4()).values(v="z"))

        @app.post("/s")
        def s():
            with sync.begin() as conn:
                conn.execute(select(t.c.v).where(t.c.id.in_([1, 2])).limit(1))
                conn.execute(t.delete().where(t.c.v.like("z%")))

        buf, shipper = _attach(app, [sync, asy])
        client = TestClient(app)
        assert client.post("/a").status_code == 200
        assert client.post("/s").status_code == 200
        database = asy.url.database
        got = _by_key(shipper)
        name = f"{schema}.t"
        assert got[("POST", "/a", database)] == (
            {name: ["id", "u", "v"]}, {name: ["u", "v"]},
        )
        assert got[("POST", "/s", database)] == ({name: ["id", "v"]}, {name: []})
        assert buf.unparsed == 0
    finally:
        with sync.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        sync.dispose()
