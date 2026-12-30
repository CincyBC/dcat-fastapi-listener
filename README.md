# dcat-fastapi-listener

Lightweight SQLAlchemy query listener for FastAPI apps. Captures which database tables and columns each API endpoint reads and writes at runtime and ships the mappings to a DCAT catalog for lineage tracking.

## How it works

1. A **middleware** (plain ASGI) tags each request with its HTTP method and path template via a context variable. Streaming responses, background tasks and tasks created by a request keep that tag
2. A **SQLAlchemy `before_cursor_execute` hook** captures every SQL statement, extracts table and column names (each distinct statement is parsed once), and associates them with the current request
3. A **background shipper** periodically POSTs the accumulated endpoint→table mappings to the catalog, then drops what was sent. A failed post is merged back into the buffer

All hooks are wrapped in `try/except` — if the listener fails at any point, the API request proceeds unaffected.

## Install

```bash
pip install git+https://github.com/cincybc/dcat-fastapi-listener.git
```

Or pin to a tag:

```bash
pip install git+https://github.com/cincybc/dcat-fastapi-listener.git@v0.3.0
```

## Usage

```python
from fastapi import FastAPI
from sqlalchemy import create_engine
from dcat_listener import attach_query_listener

app = FastAPI()
engine = create_engine("postgresql://...")

attach_query_listener(
    app,
    engine,
    catalog_url="http://192.168.86.115/api/v1/lineage/sql",
    api_slug="psql-hamco",
    flush_interval=300.0,  # seconds between flushes (default: 5 min)
)
```

That's it. The listener will start capturing SQL queries and shipping lineage data on the flush interval and on shutdown.

### Several engines, and engines created later

```python
buf, shipper = attach_query_listener(
    app, [engine, async_engine], catalog_url=..., api_slug="mdm", payload_version=2
)
...
shipper.attach_engine(lazy_engine)  # idempotent; `engine` may also be None above
```

Call `attach_query_listener` after anything that assigns `app.router.lifespan_context`, or that assignment replaces the flush timer.

## Catalog login

For a catalog that needs a login, set all three; with any of them missing the post goes out without a token, as before.

| Parameter | Environment variable | Value |
|---|---|---|
| `token_url` | `DCAT_TOKEN_URL` | `http://<keycloak>/realms/<realm>/protocol/openid-connect/token` |
| `client_id` | `DCAT_CLIENT_ID` | the Keycloak client with service accounts on |
| `client_secret` | `DCAT_CLIENT_SECRET` | its secret, from a Secret, never in code |

The token is cached until shortly before it expires. A flush the catalog refuses (401 / 403) is logged once as a warning and kept in the buffer.

## What gets shipped

Names of tables and columns only. Statement text, literals and parameters are never stored, logged or sent, and neither is the requested URL (only the route template). The database name is the database part of the engine URL; host, user and password are never read.

### Version 1 (default)

The shipper POSTs JSON to `catalog_url`:

```json
{
  "api_slug": "psql-hamco",
  "mappings": [
    {"method": "GET", "path": "/v1/address/", "tables": ["addresses"]},
    {"method": "POST", "path": "/v1/address/", "tables": ["addresses", "parcel_to_address"]}
  ]
}
```

`columns` (from SELECT statements) is also sent per mapping, or `null`.

### Version 2 (`payload_version=2`)

One mapping per (method, path, database), reads and writes apart:

```json
{
  "api_slug": "mdm",
  "version": 2,
  "mappings": [
    {"method": "POST", "path": "/api/v1/things/{id}", "database": "hamco_parcels",
     "reads": {"loc.things": ["id"]},
     "writes": {"loc.things": ["name", "updated_at"]}}
  ]
}
```

- Writes: INSERT (column list; an `INSERT ... SELECT` source is a read), `ON CONFLICT DO UPDATE`, UPDATE (SET columns), DELETE, MERGE, TRUNCATE, REFRESH MATERIALIZED VIEW, CREATE TABLE AS, and data-modifying CTEs. A write with no known columns has an empty list.
- Reads: every column a statement uses, including WHERE, JOIN and ORDER BY. A column that cannot be tied to one table is left out; `SELECT *` records the table only.
- Temporary tables and system catalogs are left out. Database functions are opaque: what they write is not seen.
- Statements that cannot be parsed are counted (`buf.unparsed`, and an INFO log line on flush).

The catalog side receives this and writes `prov:used` / `ex:modifiesTable` lineage triples linking operation nodes to table nodes.

## Configuration

| Parameter | Default | Description |
|---|---|---|
| `catalog_url` | (required) | URL of the catalog lineage ingestion endpoint |
| `api_slug` | `""` | API slug matching the Oxigraph operation URI prefix |
| `payload_version` | `1` | `2` needs a catalog that accepts it |
| `flush_interval` | `300.0` | Seconds between automatic flushes |
| `max_entries` | `2048` | Max unique (method, path, database) entries to buffer |

## Development

```bash
uv venv && uv pip install -e ".[dev]"
.venv/bin/pytest
```
