"""
Format existing numeric `submission_id` values (4+ digits, without commas) into
comma-separated format (e.g. '10555' -> '10,555') across `submissions` and its
child tables.

    python tools/format_comma_submission_ids.py [--tenant-code T]
    python tools/format_comma_submission_ids.py [--tenant-code T] --apply

Without --apply it is a DRY RUN: the same statements run inside a transaction
that is rolled back, and the printed JSON says "applied": false. With --apply
the transaction is committed ("applied": true).

IMPORTANT: Stop the Kafka consumer and Temporal workers before running with
--apply so in-flight status updates are not lost during parent-row replacement.
"""
import argparse
import asyncio
import json
import sys
from pathlib import Path

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import settings  # noqa: E402

CHILD_TABLES = [
    "discussion_submissions",
    "story_submissions",
    "statements",
    "llm_logs",
    "analysis_results",
    "ranking",
    "submission_metrics",
    "feedback_submissions",
    "feedbacks",
    "feedback_extracted_data",
    "feedback_extraction",
    "feedback_extractions",
]


def _format_comma(raw: str) -> str:
    return f"{int(raw):,}"


async def format_comma_submission_ids(pool, *, tenant_code: str | None = None, apply: bool = False) -> dict:
    async with pool.acquire() as conn:
        tx = conn.transaction()
        await tx.start()
        try:
            rows = await conn.fetch(
                """
                SELECT s.submission_id, s.tenant_code
                FROM submissions s
                WHERE s.submission_id ~ '^[0-9]{4,}$'
                  AND ($1::text IS NULL OR s.tenant_code = $1)
                ORDER BY s.tenant_code, s.submission_id
                """,
                tenant_code,
            )

            candidates = []
            skipped_existing = 0
            for r in rows:
                old_id = r["submission_id"]
                t_code = r["tenant_code"]
                new_id = _format_comma(old_id)
                exists = await conn.fetchval(
                    "SELECT 1 FROM submissions WHERE submission_id = $1 AND tenant_code = $2",
                    new_id,
                    t_code,
                )
                if exists:
                    skipped_existing += 1
                    continue
                candidates.append((old_id, new_id, t_code))

            existing_tables = {
                r["table_name"]
                for r in await conn.fetch(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
                )
            }
            active_child_tables = [t for t in CHILD_TABLES if t in existing_tables]

            updated_counts = {"submissions": 0, **{t: 0 for t in active_child_tables}}
            if candidates:
                # Discover all non-PK columns of submissions so we can clone the parent row
                # with the new submission_id, repoint child FKs, and delete the old parent row.
                col_rows = await conn.fetch(
                    """
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = 'submissions' AND column_name <> 'id'
                    ORDER BY ordinal_position
                    """
                )
                cols = [r["column_name"] for r in col_rows]
                insert_cols = ", ".join(["id"] + cols)
                select_cols = ", ".join(["gen_random_uuid()"] + [
                    "$1" if c == "submission_id" else ("'__tmp_' || $2" if c == "session_id" else c)
                    for c in cols
                ])

                for old_id, new_id, t_code in candidates:
                    orig_session_id = await conn.fetchval(
                        "SELECT session_id FROM submissions WHERE submission_id = $1 AND tenant_code = $2",
                        old_id,
                        t_code,
                    )
                    await conn.execute(
                        f"INSERT INTO submissions ({insert_cols}) "
                        f"SELECT {select_cols} FROM submissions WHERE submission_id = $2 AND tenant_code = $3",
                        new_id,
                        old_id,
                        t_code,
                    )
                    for table in active_child_tables:
                        c_res = await conn.execute(
                            f"UPDATE {table} SET submission_id = $1 WHERE submission_id = $2 AND tenant_code = $3",
                            new_id,
                            old_id,
                            t_code,
                        )
                        updated_counts[table] += int(c_res.split()[-1])
                    d_res = await conn.execute(
                        "DELETE FROM submissions WHERE submission_id = $1 AND tenant_code = $2",
                        old_id,
                        t_code,
                    )
                    await conn.execute(
                        "UPDATE submissions SET session_id = $1 WHERE submission_id = $2 AND tenant_code = $3",
                        orig_session_id,
                        new_id,
                        t_code,
                    )
                    updated_counts["submissions"] += int(d_res.split()[-1])

            if apply:
                await tx.commit()
            else:
                await tx.rollback()

            return {
                "applied": apply,
                "tenant_code": tenant_code,
                "candidates_found": len(rows),
                "to_update": len(candidates),
                "skipped_already_exists": skipped_existing,
                "updated_counts": updated_counts,
            }
        except Exception:
            await tx.rollback()
            raise


async def _run(args):
    pool = await asyncpg.create_pool(settings.DATABASE_URL)
    try:
        return await format_comma_submission_ids(pool, tenant_code=args.tenant_code, apply=args.apply)
    finally:
        await pool.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--tenant-code", help="only this tenant (default: every tenant)")
    parser.add_argument("--apply", action="store_true",
                        help="commit the changes; without it nothing is written (dry run)")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = asyncio.run(_run(args))
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print("APPLIED: changes committed" if result["applied"] else "DRY RUN: nothing was written")
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
