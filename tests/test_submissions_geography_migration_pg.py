"""
Real-Postgres tests of the upgrade of stored feedback rows (app/database/submissions_geography_migration.py, run by
tools/migrate_submissions_geography.py): `submissions.session_type` is copied from feedback_submissions and
`submissions.state` / `district` are filled from feedback_extracted_data (every value, labels included), in one
transaction with a backup of the old values, a dry run that writes nothing, and checks that roll the run back.
The "old" state of a database is built by extracting normally and then putting back what the previous release left
(NULL session_type, NULL state / district for a label). Fake LLM only. SYNTHETIC data only.
"""
import json

import pytest

import pg_support
from app.database.feedback_extraction_operations import extract_submission
from app.database.submissions_geography_migration import BACKUP_TABLE, migrate_submissions_geography
from test_feedback_pii_masking_pg import Fake, _run, _session
from test_feedback_submission_geography_pg import _config, _answer, _geo

DSN = pg_support.SERVER_URL
pytestmark = pytest.mark.skipif(DSN is None or DSN == "", reason=pg_support.SKIP_REASON)


async def _extracted_session(conn, pool, state, district):
    sid = await _session(conn, masking=None)
    await _config(conn)
    await extract_submission(pool, sid, "mitra", llm_function=Fake(masking=None, extraction=_answer(state, district)))
    return sid


async def _as_the_previous_release_left_it(conn, sid):
    """No persona copy, and a label (not a valid place) written as NULL, the district cleared with an unusable state."""
    await conn.execute("UPDATE submissions SET session_type = NULL, state = NULL, district = NULL WHERE submission_id = $1", sid)


async def _columns(conn, sid):
    row = await conn.fetchrow("SELECT session_type, state, district FROM submissions WHERE submission_id = $1", sid)
    return row["session_type"], row["state"], row["district"]


def test_a_dry_run_reports_the_work_and_writes_nothing():
    async def body(conn, pool):
        sid = await _extracted_session(conn, pool, "Unmapped", "Bangalore Rural")
        await _as_the_previous_release_left_it(conn, sid)
        result = await migrate_submissions_geography(pool)
        assert result["applied"] is False
        assert result["session_type_set"] == 1 and result["geography_set"] == 1 and result["backed_up"] == 1
        assert await _columns(conn, sid) == (None, None, None)
        assert await conn.fetchval(f"SELECT to_regclass('{BACKUP_TABLE}')") is None       # rolled back with the rest
    _run(body)


def test_apply_copies_the_persona_and_every_extracted_value_and_backs_up_the_old_ones():
    async def body(conn, pool):
        sid = await _extracted_session(conn, pool, "Unmapped", "Bangalore Rural")
        await _as_the_previous_release_left_it(conn, sid)
        await conn.execute("UPDATE submissions SET state = 'Kerala' WHERE submission_id = $1", sid)    # an old value
        result = await migrate_submissions_geography(pool, apply=True)
        assert result["applied"] is True
        assert await _columns(conn, sid) == ("Youth_Voice", "Unmapped", "Bangalore Rural")
        old = await conn.fetchrow(f"SELECT session_type, state, district FROM {BACKUP_TABLE} WHERE submission_id = $1", sid)
        assert (old["session_type"], old["state"], old["district"]) == (None, "Kerala", None)
        assert result["checks"]["session_type_missing_or_different"] == 0
        assert result["checks"]["extracted_but_column_null"] == 0
    _run(body)


def test_a_second_run_changes_nothing():
    async def body(conn, pool):
        sid = await _extracted_session(conn, pool, "Prefer not to say", "Not answered")
        await _as_the_previous_release_left_it(conn, sid)
        await migrate_submissions_geography(pool, apply=True)
        again = await migrate_submissions_geography(pool, apply=True)
        assert again["session_type_set"] == 0 and again["geography_set"] == 0 and again["backed_up"] == 0
        assert await _columns(conn, sid) == ("Youth_Voice", "Prefer not to say", "Not answered")
    _run(body)


def test_updated_at_is_not_touched_because_a_backfill_is_not_a_change():
    async def body(conn, pool):
        sid = await _extracted_session(conn, pool, "Karnataka", "Mysuru")
        await _as_the_previous_release_left_it(conn, sid)
        before = await conn.fetchval("SELECT updated_at FROM submissions WHERE submission_id = $1", sid)
        await migrate_submissions_geography(pool, apply=True)
        assert await conn.fetchval("SELECT updated_at FROM submissions WHERE submission_id = $1", sid) == before
    _run(body)


def test_a_session_without_extracted_rows_keeps_null_until_its_extraction_runs():
    async def body(conn, pool):
        sid = await _session(conn, masking=None)                      # stored, never extracted
        result = await migrate_submissions_geography(pool, apply=True)
        assert await _columns(conn, sid) == ("Youth_Voice", None, None)
        assert result["checks"]["feedback_state_still_null"] == 1 and result["checks"]["feedback_district_still_null"] == 1
        assert result["geography_set"] == 0
    _run(body)


def test_a_story_row_is_never_touched():
    async def body(conn, pool):
        await conn.execute(
            "INSERT INTO submissions (submission_id, tenant_code, submission_type, state, district) "
            "VALUES ('story-1', 'mitra', 'story', 'Bihar', NULL)")
        await _as_the_previous_release_left_it(conn, await _extracted_session(conn, pool, "Karnataka", "Mysuru"))
        result = await migrate_submissions_geography(pool, apply=True)
        row = await conn.fetchrow("SELECT session_type, state, district FROM submissions WHERE submission_id = 'story-1'")
        assert (row["session_type"], row["state"], row["district"]) == (None, "Bihar", None)
        assert result["checks"]["non_feedback_rows_with_session_type"] == 0
    _run(body)


def test_a_config_that_does_not_copy_leaves_the_place_alone_but_the_persona_is_still_copied():
    async def body(conn, pool):
        sid = await _extracted_session(conn, pool, "Karnataka", "Mysuru")
        await _config(conn, copy=False)
        await conn.execute("UPDATE feedback_extracted_data SET config_version_id = "
                           "(SELECT id FROM config_version WHERE is_active LIMIT 1) WHERE submission_id = $1", sid)
        await conn.execute("UPDATE config_version SET config = config - 'copy_to_submission'")
        await _as_the_previous_release_left_it(conn, sid)
        await conn.execute("UPDATE submissions SET state = 'Kerala' WHERE submission_id = $1", sid)
        await migrate_submissions_geography(pool, apply=True)
        assert await _columns(conn, sid) == ("Youth_Voice", "Kerala", None)
    _run(body)


def test_which_field_feeds_which_column_is_read_from_the_config_that_wrote_the_rows():
    async def body(conn, pool):
        sid = await _extracted_session(conn, pool, "Karnataka", "Mysuru")
        await _as_the_previous_release_left_it(conn, sid)
        await conn.execute("UPDATE config_version SET config = jsonb_set(config, '{copy_to_submission}', "
                           "'{\"state\": \"district\", \"district\": \"state\"}'::jsonb) WHERE config ? 'copy_to_submission'")
        await migrate_submissions_geography(pool, apply=True)
        assert await _columns(conn, sid) == ("Youth_Voice", "Mysuru", "Karnataka")      # the mapping, not the names
    _run(body)


def test_another_tenant_is_left_alone():
    async def body(conn, pool):
        sid = await _extracted_session(conn, pool, "Karnataka", "Mysuru")
        await _as_the_previous_release_left_it(conn, sid)
        result = await migrate_submissions_geography(pool, tenant_code="no-such-tenant", apply=True)
        assert result["session_type_set"] == 0 and result["geography_set"] == 0
        assert await _columns(conn, sid) == (None, None, None)
    _run(body)


def test_the_restore_statement_of_the_docstring_puts_the_old_values_back():
    async def body(conn, pool):
        sid = await _extracted_session(conn, pool, "Karnataka", "Mysuru")
        await _as_the_previous_release_left_it(conn, sid)
        await conn.execute("UPDATE submissions SET state = 'Kerala' WHERE submission_id = $1", sid)
        await migrate_submissions_geography(pool, apply=True)
        await conn.execute(
            f"UPDATE submissions s SET state = b.state, district = b.district, session_type = b.session_type "
            f"FROM {BACKUP_TABLE} b WHERE b.submission_id = s.submission_id AND b.tenant_code = s.tenant_code")
        assert await _columns(conn, sid) == (None, "Kerala", None)
    _run(body)
