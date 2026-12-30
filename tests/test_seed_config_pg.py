"""
Real-Postgres tests of seed_config.sql executed the way app/database/db.py executes it: the seed creates the 4 leader
categories, 4 programs, 11 configs and their 11 active version-1 rows; running it again changes nothing; it writes
the 'mitra' tenant first when the database has none (an existing tenant is never touched); it never overwrites or resurrects what a user changed (a new
config_version, a deactivated version 1, renamed rows, a config an operator created under another id); an already
seeded database is a no-op; the documented "new config_version" recipe keeps one active version per config; and
Database.initialize_schema runs it.

Opt-in: skipped unless FEEDBACK_TEST_DATABASE_URL names a Postgres server (tests/pg_support.py creates a scratch database for this file alone and drops it afterwards) (the tests wipe the seeded tables before each case). Synthetic data only.
"""
import asyncio
import json
import logging

import asyncpg
import pytest
import pg_support

from app.config import settings
from app.database.db import db
from app.database.feedback_extraction_operations import ExtractionSetupError, load_extraction_config
from seed_support import (
    PERSONAS, extraction_config_id, extraction_config_v1, mitra_config_v1, seed_config, seed_config_blocks, state_list_v1, with_place_lists)

DSN = pg_support.SERVER_URL
pytestmark = pytest.mark.skipif(
    DSN is None or DSN == "", reason="FEEDBACK_TEST_DATABASE_URL not set (real Postgres required)")

BLOCKS = seed_config_blocks()
YOUTH = PERSONAS["Youth"]
PARENT = PERSONAS["Parent"]
COUNTS = {"leader_category": 4, "programs": 4, "config": 13, "config_version": 26}   # 11 v1 + Parent v2 + 4 category-update versions + 2 lists + 4 district-list versions + 4 termination-detection versions


def _run(body, tenant=True):
    """Runs `body(conn)` on the scratch database: schema applied, the seeded tables wiped, tenant 'mitra' present or not."""
    async def main():
        conn = await asyncpg.connect(DSN)
        try:
            await conn.execute(pg_support.schema_sql())
            for table in ("config_version", "config", "programs", "leader_category", "tenant"):
                await conn.execute(f"DELETE FROM {table}")
            if tenant:
                await conn.execute("INSERT INTO tenant (name, code) VALUES ('Mitra', 'mitra')")
            return await body(conn)
        finally:
            await conn.close()
    return asyncio.run(main())


def _json(value):
    return json.loads(value) if isinstance(value, str) else value


async def _counts(conn):
    return {t: await conn.fetchval(f"SELECT count(*) FROM {t}") for t in COUNTS}


async def _snapshot(conn):
    """Every seeded row with its own ids and timestamps: an untouched row is byte-identical."""
    out = {}
    for table in ("leader_category", "programs", "config", "config_version"):
        rows = await conn.fetch(f"SELECT * FROM {table} ORDER BY 1")
        out[table] = [{k: (json.dumps(_json(v), sort_keys=True) if k == "config" and table == "config_version" else str(v))
                       for k, v in dict(r).items()} for r in rows]
    return out


async def _versions(conn, config_id):
    rows = await conn.fetch("SELECT version, is_active, config, created_by FROM config_version WHERE config_id = $1::uuid "
                            "ORDER BY version", config_id)
    return [(r["version"], r["is_active"], _json(r["config"]), r["created_by"]) for r in rows]


# ------------------------------------------------------------------------------------------------ what it writes

def test_the_seed_writes_4_categories_4_programs_13_configs_each_with_one_active_version():
    async def body(conn):
        await seed_config(conn)
        assert await _counts(conn) == COUNTS
        rows = await conn.fetch("SELECT config_id::text, version, is_active, created_by FROM config_version")
        assert {(r["version"], r["is_active"], r["created_by"]) for r in rows} == {(1, True, "seed"), (1, False, "seed"), (2, False, "seed"), (3, False, "seed"),
                                                                                   (4, True, "seed"), (4, False, "seed"), (5, True, "seed")}
        assert len({r["config_id"] for r in rows}) == 13
        assert await conn.fetchval("SELECT count(*) FROM tenant") == 1                 # the tenant was there: not duplicated
    _run(body)


def test_every_row_equals_the_block_it_was_written_from_ids_names_flags_and_jsonb_content():
    async def body(conn):
        await seed_config(conn)
        for persona, p in PERSONAS.items():
            lc = await conn.fetchrow("SELECT name, tenant_code FROM leader_category WHERE id = $1::uuid", p["leader_category_id"])
            assert (lc["name"], lc["tenant_code"]) == (persona, "mitra")
            prog = await conn.fetchrow("SELECT name, leaders_id::text AS leader, tenant_code FROM programs WHERE id = $1::uuid",
                                       p["program_id"])
            assert (prog["name"], prog["leader"], prog["tenant_code"]) == ("1M Voice", p["leader_category_id"], "mitra")
        for block in BLOCKS:
            row = await conn.fetchrow(
                "SELECT config_source, name, config_type, program_id::text AS program_id, tenant_code, leader_id, session_type, "
                "bot_id, bot_name FROM config WHERE id = $1::uuid", block["id"])
            assert dict(row) == {
                "config_source": block["config_source"], "name": block["name"], "config_type": block["config_type"],
                "program_id": block["program_id"], "tenant_code": "mitra", "leader_id": None,
                "session_type": block["session_type"], "bot_id": block["bot_id"], "bot_name": block["bot_name"]}
            version = await conn.fetchrow(
                "SELECT version, is_active, created_by, change_note, config = $2::jsonb AS same FROM config_version "
                "WHERE config_id = $1::uuid AND version = 1", block["id"], json.dumps(block["config"]))
            expected_active = block["config_type"] != "feedback_extraction"   # every extraction config has a later version
            assert (version["version"], version["is_active"], version["created_by"], version["change_note"]) == (
                1, expected_active, "seed", block["change_note"])
            assert version["same"] is True                                             # jsonb equality inside Postgres
    _run(body)


def test_the_seeded_configs_are_the_ones_the_loaders_find():
    async def body(conn):
        await seed_config(conn)
        active = await conn.fetchval(
            "SELECT cv.config FROM config c JOIN config_version cv ON cv.config_id = c.id AND cv.is_active "
            "WHERE c.config_type = 'feedback_upload' AND c.config_source = 'mitra' AND c.session_type = $1", YOUTH["session_type"])
        assert _json(active) == mitra_config_v1("Youth")
        ext = await conn.fetchval("SELECT config FROM config_version WHERE config_id = $1::uuid AND version = 1", extraction_config_id("Parent_Voice"))
        assert _json(ext) == extraction_config_v1("Parent")
    _run(body)


# ------------------------------------------------------------------------------------------------ idempotent

def test_running_it_twice_or_thrice_changes_nothing_not_even_a_version_row_id_or_timestamp():
    async def body(conn):
        await seed_config(conn)
        first = await _snapshot(conn)
        await seed_config(conn)
        await seed_config(conn)
        assert await _snapshot(conn) == first
        assert await _counts(conn) == COUNTS
    _run(body)


def test_the_file_is_one_script_that_one_execute_runs_inside_a_transaction_and_rolls_back_cleanly():
    async def body(conn):
        tx = conn.transaction()
        await tx.start()
        await seed_config(conn)
        assert await _counts(conn) == COUNTS
        await tx.rollback()
        assert await _counts(conn) == {t: 0 for t in COUNTS}
    _run(body)


# ------------------------------------------------------------------------------------------------ tenant missing

def test_without_the_tenant_the_seed_creates_it_and_then_all_its_rows():
    async def body(conn):
        assert await conn.fetchval("SELECT count(*) FROM tenant") == 0
        await seed_config(conn)
        tenant = await conn.fetchrow("SELECT name, code, created_by FROM tenant")
        assert (tenant["name"], tenant["code"], tenant["created_by"]) == ("Mitra", "mitra", "seed")
        assert await _counts(conn) == COUNTS
        await seed_config(conn)                                                   # and a second run adds nothing
        assert await conn.fetchval("SELECT count(*) FROM tenant") == 1 and await _counts(conn) == COUNTS
    _run(body, tenant=False)


def test_an_existing_mitra_tenant_is_never_touched():
    async def body(conn):
        await conn.execute("INSERT INTO tenant (name, code, created_by) VALUES ('Our Own Name', 'mitra', 'ops')")
        await seed_config(conn)
        tenant = await conn.fetchrow("SELECT name, created_by FROM tenant WHERE code = 'mitra'")
        assert (tenant["name"], tenant["created_by"]) == ("Our Own Name", "ops")
        assert await conn.fetchval("SELECT count(*) FROM tenant") == 1 and await _counts(conn) == COUNTS
    _run(body, tenant=False)


def test_another_tenant_alone_does_not_stop_the_seed_and_is_left_alone():
    async def body(conn):
        await conn.execute("INSERT INTO tenant (name, code) VALUES ('Other', 'other')")
        await seed_config(conn)
        assert await _counts(conn) == COUNTS
        assert {r["code"] for r in await conn.fetch("SELECT code FROM tenant")} == {"other", "mitra"}
        assert await conn.fetchval("SELECT name FROM tenant WHERE code = 'other'") == "Other"
    _run(body, tenant=False)


# ------------------------------------------------------------------------------------------------ never overwrites

def test_a_user_edit_a_new_active_version_with_version_1_kept_inactive_is_never_touched():
    async def body(conn):
        await seed_config(conn)
        cid = extraction_config_id("Youth_Voice")
        edited = extraction_config_v1("Youth")
        edited["fields"] = edited["fields"][:3]
        await conn.execute("UPDATE config_version SET is_active = FALSE WHERE config_id = $1::uuid", cid)
        await conn.execute("INSERT INTO config_version (config_id, version, is_active, config, created_by, change_note) "
                           "SELECT $1::uuid, max(version) + 1, TRUE, $2::jsonb, 'ops', 'fewer fields' "
                           "FROM config_version WHERE config_id = $1::uuid", cid, json.dumps(edited))
        before = await _snapshot(conn)
        await seed_config(conn)
        await seed_config(conn)
        assert await _snapshot(conn) == before
        versions = await _versions(conn, cid)
        assert [(v[0], v[1]) for v in versions] == [(1, False), (2, False), (3, False), (4, False), (5, True)] and versions[4][2] == edited
    _run(body)


def test_version_1_removed_while_a_later_version_exists_is_not_resurrected_and_the_active_index_holds():
    async def body(conn):
        await seed_config(conn)
        await conn.execute("DELETE FROM config_version WHERE config_id = $1::uuid", PARENT["config_id"])
        await conn.execute("INSERT INTO config_version (config_id, version, config) VALUES ($1::uuid, 2, '{}'::jsonb)", PARENT["config_id"])
        await seed_config(conn)                               # an unguarded v1 insert would raise on uq_config_version_active
        assert [(v[0], v[1]) for v in await _versions(conn, PARENT["config_id"])] == [(2, True)]
    _run(body)


def test_a_config_whose_every_version_was_deleted_gets_version_1_again_like_a_fresh_one():
    async def body(conn):
        await seed_config(conn)
        await conn.execute("DELETE FROM config_version WHERE config_id = $1::uuid", PARENT["config_id"])
        await seed_config(conn)
        assert [(v[0], v[1], v[3]) for v in await _versions(conn, PARENT["config_id"])] == [(1, True, "seed")]
    _run(body)


def test_renamed_rows_and_an_edited_name_survive():
    async def body(conn):
        await seed_config(conn)
        await conn.execute("UPDATE config SET name = 'edited', bot_id = '999' WHERE id = $1::uuid", YOUTH["config_id"])
        await conn.execute("UPDATE programs SET name = 'renamed' WHERE id = $1::uuid", YOUTH["program_id"])
        await conn.execute("UPDATE leader_category SET name = 'Renamed' WHERE id = $1::uuid", YOUTH["leader_category_id"])
        await seed_config(conn)
        assert await conn.fetchval("SELECT name FROM config WHERE id = $1::uuid", YOUTH["config_id"]) == "edited"
        assert await conn.fetchval("SELECT bot_id FROM config WHERE id = $1::uuid", YOUTH["config_id"]) == "999"
        assert await conn.fetchval("SELECT name FROM programs WHERE id = $1::uuid", YOUTH["program_id"]) == "renamed"
        assert await conn.fetchval("SELECT name FROM leader_category WHERE id = $1::uuid", YOUTH["leader_category_id"]) == "Renamed"
        assert await _counts(conn) == COUNTS
    _run(body)


def test_a_config_an_operator_created_under_another_id_for_the_same_key_is_left_alone_and_nothing_fails():
    async def body(conn):
        # the program and the leader category exist (an older seed), the Youth Mitra config was created by hand
        await seed_config(conn)
        await conn.execute("DELETE FROM config WHERE id = $1::uuid", YOUTH["config_id"])
        manual = await conn.fetchval(
            "INSERT INTO config (config_source, name, config_type, program_id, tenant_code, session_type) "
            "VALUES ('mitra', 'manual', 'feedback_upload', $1::uuid, 'mitra', $2) RETURNING id::text",
            YOUTH["program_id"], YOUTH["session_type"])
        await conn.execute("INSERT INTO config_version (config_id, version, config) VALUES ($1::uuid, 1, '{\"manual\": true}'::jsonb)", manual)
        await seed_config(conn)
        assert await conn.fetchval("SELECT count(*) FROM config WHERE id = $1::uuid", YOUTH["config_id"]) == 0
        assert [(v[0], v[2]) for v in await _versions(conn, manual)] == [(1, {"manual": True})]
        assert await conn.fetchval("SELECT count(*) FROM config_version WHERE config_id = $1::uuid", YOUTH["config_id"]) == 0
    _run(body)


def test_an_already_seeded_database_is_a_no_op_for_a_partial_seed_too():
    async def body(conn):
        # a database that holds only some of the rows (an older seed): the rest is added, the existing rows stay
        await seed_config(conn)
        await conn.execute("DELETE FROM config WHERE session_type = 'Educator_Voice'")
        await conn.execute("UPDATE config SET name = 'kept' WHERE id = $1::uuid", PARENT["config_id"])
        await seed_config(conn)
        assert await _counts(conn) == COUNTS
        assert await conn.fetchval("SELECT name FROM config WHERE id = $1::uuid", PARENT["config_id"]) == "kept"
    _run(body)


# ------------------------------------------------------------------------------------------------ the new-version recipe

def test_the_documented_recipe_writes_a_new_active_version_and_the_seed_keeps_it():
    """docs/feedback-extraction-bands.md, 'Changing a band or a field': deactivate the active version, insert the next one."""
    async def body(conn):
        await seed_config(conn)
        cid = extraction_config_id("Educator_Voice")
        new = extraction_config_v1("Educator")
        new["fields"][4]["categories"] = new["fields"][4]["categories"][:-1]
        async with conn.transaction():
            await conn.execute("UPDATE config_version SET is_active = FALSE, updated_at = now() "
                               "WHERE config_id = $1::uuid AND is_active", cid)
            await conn.execute(
                "INSERT INTO config_version (config_id, version, is_active, config, created_by, change_note) "
                "SELECT $1::uuid, COALESCE(MAX(version), 0) + 1, TRUE, $2::jsonb, 'ops', 'drop the last band' "
                "FROM config_version WHERE config_id = $1::uuid", cid, json.dumps(new))
        await seed_config(conn)
        versions = await _versions(conn, cid)
        assert [(v[0], v[1], v[3]) for v in versions] == [(1, False, "seed"), (2, False, "seed"), (3, False, "seed"), (4, False, "seed"), (5, True, "ops")]
        assert versions[4][2] == new
        assert await conn.fetchval("SELECT count(*) FROM config_version WHERE is_active") == 13     # one active per config
        assert await conn.fetchval(
            "SELECT count(*) FROM (SELECT config_id FROM config_version WHERE is_active GROUP BY 1 HAVING count(*) > 1) t") == 0
    _run(body)


# ------------------------------------------------------------------------------------------------ the real startup path

def test_initialize_schema_runs_the_seed_on_an_empty_database_and_every_restart_changes_nothing(monkeypatch, caplog):
    async def body(conn):
        pool = await asyncpg.create_pool(DSN, min_size=1, max_size=2)
        monkeypatch.setattr(settings, "RESET_DB", False)
        db.pool = pool
        try:
            with caplog.at_level(logging.WARNING, logger="analytics_service.db"):
                await db.initialize_schema()
            assert await conn.fetchval("SELECT count(*) FROM tenant WHERE code = 'mitra'") == 1
            assert await _counts(conn) == COUNTS
            assert not any(r.getMessage().startswith("Config seed") for r in caplog.records)   # nothing to warn about
            first = await _snapshot(conn)
            await db.initialize_schema()                                        # every start runs it again
            assert await _snapshot(conn) == first and await _counts(conn) == COUNTS
        finally:
            db.pool = None
            await pool.close()
    _run(body, tenant=False)


# ------------------------------------------------------------------------------------------------ the versions with the lists

def test_every_persona_gets_a_version_that_calls_the_two_lists_and_nothing_else_changes():
    async def body(conn):
        await seed_config(conn)
        for persona, newest in (("Youth", 4), ("Parent", 5), ("General Public", 4), ("Educator", 4)):
            session_type = PERSONAS[persona]["session_type"]
            versions = {v[0]: v for v in await _versions(conn, extraction_config_id(session_type))}
            assert [n for n, v in versions.items() if v[1]] == [newest]
            assert versions[newest - 1][2] == with_place_lists(versions[newest - 2][2])
            assert versions[newest][2] == {
                **versions[newest - 1][2],
                "termination_detection": {"enabled": True, "prompt_name": "1m_bots_termination_detection"},
            }
            program_id = await conn.fetchval("SELECT program_id FROM config WHERE id = $1::uuid", extraction_config_id(session_type))
            loaded = await load_extraction_config(conn, "mitra", session_type, program_id, "mitra")
            assert loaded["version"] == newest
            state, district = (next(f for f in loaded["config"].fields if f.name == name) for name in ("state", "district"))
            assert district.allowed_by[0] == "state" and len(district.allowed_by[1]) == 36
            assert list(state.categories[:36]) == sorted(state_list_v1()["states"]) and "Orissa" in state.aliases["Odisha"]
    _run(body)


@pytest.mark.parametrize("setup, expected", [
    # edited by hand before this release: version 4 is the operator's, so the seed leaves the config alone
    ("INSERT INTO config_version (config_id, version, is_active, config) SELECT config_id, 4, FALSE, config FROM config_version "
     "WHERE config_id = $1::uuid AND version = 3", [(1, False), (2, False), (3, True), (4, False)]),
    # switched off by hand with no version 4 yet: the seed adds version 4 as the active one, as every earlier version was added
    ("UPDATE config_version SET is_active = FALSE WHERE config_id = $1::uuid", [(1, False), (2, False), (3, False), (4, True)]),
])
def test_the_new_version_next_to_an_edited_or_switched_off_config(setup, expected):
    async def body(conn):
        await seed_config(conn)
        cid = extraction_config_id("Youth_Voice")
        # back to the config as it was before this release: the district-list version 3 active, no version 4
        await conn.execute("DELETE FROM config_version WHERE config_id = $1::uuid AND version = 4", cid)
        await conn.execute("UPDATE config_version SET is_active = (version = 3) WHERE config_id = $1::uuid", cid)
        await conn.execute(setup, cid)
        await seed_config(conn)
        assert [(v[0], v[1]) for v in await _versions(conn, cid)] == expected
    _run(body)


@pytest.mark.parametrize("config_type", ["state_list", "district_list"])
def test_a_config_that_calls_a_list_fails_clearly_without_it(config_type):
    async def body(conn):
        await seed_config(conn)
        await conn.execute("UPDATE config_version SET is_active = FALSE WHERE config_id IN "
                           "(SELECT id FROM config WHERE config_type = $1)", config_type)
        with pytest.raises(ExtractionSetupError, match=config_type):
            await load_extraction_config(conn, "mitra", "Youth_Voice", YOUTH["program_id"], "mitra")
    _run(body)


def test_a_state_renamed_in_one_list_only_fails_clearly():
    async def body(conn):
        await seed_config(conn)
        await conn.execute(
            "UPDATE config_version SET config = jsonb_set(config, '{states}', (config -> 'states') - 'Goa' || '{\"GOA State\": {}}') "
            "WHERE config_id = (SELECT id FROM config WHERE config_type = 'state_list')")
        with pytest.raises(ValueError, match="not a category of 'state': 'Goa'"):
            await load_extraction_config(conn, "mitra", "Youth_Voice", YOUTH["program_id"], "mitra")
    _run(body)
