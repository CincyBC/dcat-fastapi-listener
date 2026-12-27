import logging

import pytest

from dcat_listener.access import analyze


def rw(sql, dialect="postgresql"):
    access = analyze(sql, dialect)
    assert access is not None, "did not parse"
    return access.reads, access.writes


CASES = {
    "select": (
        "SELECT a.id, a.street FROM loc.addr a WHERE a.zip = %(zip)s ORDER BY a.city",
        {"loc.addr": {"id", "street", "zip", "city"}},
        {},
    ),
    "asyncpg_placeholders": (
        "SELECT loc.addr.id FROM loc.addr WHERE loc.addr.id = $1::UUID LIMIT $2::INTEGER",
        {"loc.addr": {"id"}},
        {},
    ),
    "join_and_star": (
        "SELECT * FROM a.x x JOIN a.y y USING (k) WHERE y.z IS NULL",
        {"a.x": {"k"}, "a.y": {"k", "z"}},
        {},
    ),
    "output_alias_is_not_a_column": (
        "SELECT count(*) AS n, t.k FROM s.t t GROUP BY t.k ORDER BY n DESC",
        {"s.t": {"k"}},
        {},
    ),
    "insert_values": (
        "INSERT INTO s.t (a, b) VALUES ($1::VARCHAR, $2::VARCHAR) RETURNING s.t.id",
        {"s.t": {"id"}},
        {"s.t": {"a", "b"}},
    ),
    "insert_select": (
        "INSERT INTO s.t (a, b) SELECT u.x, u.y FROM s.u u WHERE u.flag",
        {"s.u": {"x", "y", "flag"}},
        {"s.t": {"a", "b"}},
    ),
    "on_conflict_update": (
        "INSERT INTO s.t (k, v) VALUES (1, 2) ON CONFLICT (k) DO UPDATE "
        "SET v = EXCLUDED.v, n = s.t.n + 1",
        {"s.t": {"k", "n"}},
        {"s.t": {"k", "v", "n"}},
    ),
    "update_from": (
        "UPDATE s.t AS t SET a = u.x, b = now() FROM s.u u WHERE u.id = t.id",
        {"s.u": {"x", "id"}, "s.t": {"id"}},
        {"s.t": {"a", "b"}},
    ),
    "update_one_table": (
        "UPDATE s.t SET a = b WHERE id = $1",
        {"s.t": {"b", "id"}},
        {"s.t": {"a"}},
    ),
    "delete_using": (
        "DELETE FROM s.t t USING s.u u WHERE u.id = t.id AND t.old",
        {"s.u": {"id"}, "s.t": {"id", "old"}},
        {"s.t": set()},
    ),
    "delete_subquery": (
        "DELETE FROM s.t WHERE id IN (SELECT tid FROM s.u WHERE gone)",
        {"s.t": {"id"}, "s.u": {"tid", "gone"}},
        {"s.t": set()},
    ),
    "merge": (
        "MERGE INTO s.t t USING s.u u ON t.id = u.id "
        "WHEN MATCHED THEN UPDATE SET a = u.a "
        "WHEN NOT MATCHED THEN INSERT (id, a) VALUES (u.id, u.a)",
        {"s.t": {"id"}, "s.u": {"id", "a"}},
        {"s.t": {"a", "id"}},
    ),
    "data_modifying_cte": (
        "WITH gone AS (DELETE FROM s.q WHERE done RETURNING id, name), "
        "kept AS (INSERT INTO s.h (qid, name) SELECT g.id, g.name FROM gone g RETURNING qid) "
        "SELECT count(*) FROM kept",
        {"s.q": {"done", "id", "name"}, "s.h": {"qid"}},
        {"s.q": set(), "s.h": {"qid", "name"}},
    ),
    "cte_is_not_a_table": (
        "WITH x AS (SELECT u.a FROM s.u u) SELECT x.a, q.b FROM x, LATERAL "
        "(SELECT v.b FROM s.v v WHERE v.a = x.a) q",
        {"s.u": {"a"}, "s.v": {"a", "b"}},
        {},
    ),
    "functions_are_not_tables": (
        "SELECT r.n, k FROM s.t r, unnest(r.tags) AS k, generate_series(1, 3) g",
        {"s.t": {"n", "tags"}},
        {},
    ),
    "system_catalogs_skipped": (
        "SELECT to_regclass('s.t') FROM pg_catalog.pg_class JOIN information_schema.tables t ON true",
        {},
        {},
    ),
    "quoted_case_is_kept": ('SELECT "Id" FROM S."T"', {"s.T": {"Id"}}, {}),
    "truncate": ("TRUNCATE TABLE s.a, s.b", {}, {"s.a": set(), "s.b": set()}),
    "refresh": ("REFRESH MATERIALIZED VIEW CONCURRENTLY s.mv", {}, {"s.mv": set()}),
    "set": ("SET search_path TO s", {}, {}),
}


@pytest.mark.parametrize("name", CASES)
def test_reads_and_writes(name):
    sql, reads, writes = CASES[name]
    assert rw(sql) == (reads, writes)


def test_temp_table_is_not_a_write():
    access = analyze("CREATE TEMP TABLE tmp ON COMMIT DROP AS SELECT u.a FROM s.u u")
    assert access.temp == {"tmp"}
    assert access.reads == {"s.u": {"a"}}
    assert access.writes == {}


def test_sqlite_placeholders():
    assert rw("UPDATE t SET a = ? WHERE id = ?", "sqlite") == ({"t": {"id"}}, {"t": {"a"}})


@pytest.mark.parametrize("sql", ["this is not sql", "SELECT FROM WHERE ((", "DO $$ BEGIN END $$"])
def test_unparseable_is_none_and_silent(sql, caplog):
    with caplog.at_level(logging.DEBUG):
        assert analyze(sql + " -- SECRETVALUE") is None
    assert "SECRETVALUE" not in caplog.text
