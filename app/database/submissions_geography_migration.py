"""
One-off upgrade of the feedback rows already stored in `submissions` (run by `tools/migrate_submissions_geography.py`):

  1. `submissions.session_type` is copied from `feedback_submissions.session_type` (the persona filter of the dashboards).
  2. `submissions.state` / `district` are set from `feedback_extracted_data.value` of the session, whatever its status
     (`Unmapped`, `Not answered`, `Prefer not to say` ... included), so a dashboard filter on state or district never
     drops a session that was checked. WHICH extracted field feeds which column is read from the `copy_to_submission`
     block of the config version that wrote the rows (the same rule the extraction uses), never assumed; a session whose
     rows were written by a config without that block is left alone, as the extraction leaves it.

A session that has no extracted rows yet (not checked, failed, or skipped) keeps NULL: the columns are written only
after an extraction, by the extraction itself. Story and discussion rows are never touched. `updated_at` is not
touched either: a backfill is not a change of the session, and the retry sweep reads `updated_at` of failed and
processing rows.

Everything runs in ONE transaction. The old values of every row that changes are first copied into
`submissions_geography_backup`. The checks at the end must hold, otherwise the transaction is rolled back and nothing
is written. Without `apply` the same statements run and are rolled back (a dry run whose counts are the ones an apply
produces). A second run changes nothing.

Roll back a run (the batch is the `run_at` of its backup rows):
    UPDATE submissions s SET state = b.state, district = b.district, session_type = b.session_type
    FROM submissions_geography_backup b
    WHERE b.submission_id = s.submission_id AND b.tenant_code = s.tenant_code AND b.run_at = '<run_at>';
"""
from typing import Any, Dict, Optional

import asyncpg

BACKUP_TABLE = "submissions_geography_backup"

# The checks that must be 0 for a run to be committed; the others are information.
MUST_BE_ZERO = ("session_type_missing_or_different", "extracted_but_column_null", "non_feedback_rows_with_session_type")

# The value of the extracted field that feeds each column, per session. $1 = tenant code or NULL for all.
_SOURCE_CTE = """
    WITH src AS (
        SELECT d.submission_id, d.tenant_code,
               max(d.value) FILTER (WHERE d.field_name = cv.config -> 'copy_to_submission' ->> 'state') AS state_value,
               max(d.value) FILTER (WHERE d.field_name = cv.config -> 'copy_to_submission' ->> 'district') AS district_value
        FROM feedback_extracted_data d
        JOIN config_version cv ON cv.id = d.config_version_id
        WHERE (cv.config -> 'copy_to_submission') IS NOT NULL
          AND ($1::text IS NULL OR d.tenant_code = $1)
        GROUP BY d.submission_id, d.tenant_code
    )
"""


class _Rollback(Exception):
    """Raised inside the transaction to roll it back (a dry run)."""


def _affected(tag: str) -> int:
    """Row count of an asyncpg command tag such as 'UPDATE 12'."""
    return int(tag.rsplit(" ", 1)[1])


async def migrate_submissions_geography(pool: asyncpg.Pool, *, tenant_code: Optional[str] = None,
                                        apply: bool = False) -> Dict[str, Any]:
    """
    Run the upgrade described in the module docstring. Returns counts only (no values): {"applied": bool, ...}.
    Raises ValueError, with nothing written, when a check in MUST_BE_ZERO fails.
    """
    result: Dict[str, Any] = {"applied": False, "tenant_code": tenant_code}
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                result["feedback_sessions"] = await conn.fetchval(
                    "SELECT count(*) FROM feedback_submissions WHERE $1::text IS NULL OR tenant_code = $1", tenant_code)
                result["feedback_sessions_without_session_type"] = await conn.fetchval(
                    "SELECT count(*) FROM feedback_submissions WHERE session_type IS NULL "
                    "AND ($1::text IS NULL OR tenant_code = $1)", tenant_code)

                run_at = await conn.fetchval("SELECT now()")
                await conn.execute(f"""
                    CREATE TABLE IF NOT EXISTS {BACKUP_TABLE} (
                        run_at        TIMESTAMPTZ NOT NULL,
                        submission_id TEXT NOT NULL,
                        tenant_code   TEXT NOT NULL,
                        state         TEXT,
                        district      TEXT,
                        session_type  TEXT,
                        PRIMARY KEY (run_at, submission_id, tenant_code)
                    )""")
                # the old values of every row that one of the two updates below changes
                result["backed_up"] = _affected(await conn.execute(f"""
                    {_SOURCE_CTE}
                    INSERT INTO {BACKUP_TABLE} (run_at, submission_id, tenant_code, state, district, session_type)
                    SELECT $2::timestamptz, s.submission_id, s.tenant_code, s.state, s.district, s.session_type
                    FROM submissions s
                    JOIN feedback_submissions fs ON fs.submission_id = s.submission_id AND fs.tenant_code = s.tenant_code
                    LEFT JOIN src ON src.submission_id = s.submission_id AND src.tenant_code = s.tenant_code
                    WHERE ($1::text IS NULL OR s.tenant_code = $1)
                      AND ((fs.session_type IS NOT NULL AND s.session_type IS DISTINCT FROM fs.session_type)
                           OR (src.state_value IS NOT NULL AND s.state IS DISTINCT FROM src.state_value)
                           OR (src.district_value IS NOT NULL AND s.district IS DISTINCT FROM src.district_value))
                    """, tenant_code, run_at))

                result["session_type_set"] = _affected(await conn.execute(
                    """
                    UPDATE submissions s SET session_type = fs.session_type
                    FROM feedback_submissions fs
                    WHERE fs.submission_id = s.submission_id AND fs.tenant_code = s.tenant_code
                      AND fs.session_type IS NOT NULL AND s.session_type IS DISTINCT FROM fs.session_type
                      AND ($1::text IS NULL OR s.tenant_code = $1)
                    """, tenant_code))

                result["geography_set"] = _affected(await conn.execute(f"""
                    {_SOURCE_CTE}
                    UPDATE submissions s
                    SET state = COALESCE(src.state_value, s.state),
                        district = COALESCE(src.district_value, s.district)
                    FROM src
                    WHERE s.submission_id = src.submission_id AND s.tenant_code = src.tenant_code
                      AND ((src.state_value IS NOT NULL AND s.state IS DISTINCT FROM src.state_value)
                           OR (src.district_value IS NOT NULL AND s.district IS DISTINCT FROM src.district_value))
                    """, tenant_code))

                checks = await _checks(conn, tenant_code)
                result["checks"] = checks
                failed = [name for name in MUST_BE_ZERO if checks[name] != 0]
                if len(failed) > 0:
                    raise ValueError(f"a check failed, nothing was written: {failed} (counts: {checks})")
                if not apply:
                    raise _Rollback()
                result["applied"] = True
    except _Rollback:
        pass
    return result


async def _checks(conn: asyncpg.Connection, tenant_code: Optional[str]) -> Dict[str, int]:
    """Counts after the updates, inside the same transaction."""
    scope = "($1::text IS NULL OR s.tenant_code = $1)"
    joined = "JOIN feedback_submissions fs ON fs.submission_id = s.submission_id AND fs.tenant_code = s.tenant_code"
    return {
        "session_type_missing_or_different": await conn.fetchval(
            f"SELECT count(*) FROM submissions s {joined} "
            f"WHERE {scope} AND fs.session_type IS NOT NULL AND s.session_type IS DISTINCT FROM fs.session_type",
            tenant_code),
        # a session with extracted rows (written by a config that copies them) must show them
        "extracted_but_column_null": await conn.fetchval(
            f"""
            {_SOURCE_CTE}
            SELECT count(*) FROM src JOIN submissions s ON s.submission_id = src.submission_id AND s.tenant_code = src.tenant_code
            WHERE (src.state_value IS NOT NULL AND s.state IS NULL) OR (src.district_value IS NOT NULL AND s.district IS NULL)
            """, tenant_code),
        "non_feedback_rows_with_session_type": await conn.fetchval(
            f"SELECT count(*) FROM submissions s WHERE {scope} AND s.session_type IS NOT NULL AND NOT EXISTS "
            f"(SELECT 1 FROM feedback_submissions fs WHERE fs.submission_id = s.submission_id AND fs.tenant_code = s.tenant_code)",
            tenant_code),
        # information: feedback sessions without extracted rows keep NULL until their extraction runs
        "feedback_state_still_null": await conn.fetchval(
            f"SELECT count(*) FROM submissions s {joined} WHERE {scope} AND s.state IS NULL", tenant_code),
        "feedback_district_still_null": await conn.fetchval(
            f"SELECT count(*) FROM submissions s {joined} WHERE {scope} AND s.district IS NULL", tenant_code),
    }
