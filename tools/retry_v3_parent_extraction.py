"""
Re-run `feedback_metadata_extraction` for V3 Parent submissions whose
`child_gender` or `disability` fields were previously marked N/A with
"Not asked in questionnaire version V3".

    python tools/retry_v3_parent_extraction.py [--tenant-code T]
    python tools/retry_v3_parent_extraction.py [--tenant-code T] --apply

Without --apply it is a DRY RUN: it only prints how many submissions match
and does not modify the database or call `/v1/retry-step`.
"""
import argparse
import asyncio
import json
import sys
import urllib.request
from pathlib import Path

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import settings  # noqa: E402


async def retry_v3_parent_extraction(
    pool,
    *,
    tenant_code: str | None = None,
    api_url: str = "http://localhost:8000/v1/retry-step",
    apply: bool = False,
) -> dict:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT DISTINCT s.submission_id, s.session_id, s.tenant_code
            FROM feedback_extracted_data fed
            JOIN submissions s
              ON s.submission_id = fed.submission_id AND s.tenant_code = fed.tenant_code
            WHERE fed.field_name IN ('child_gender', 'disability')
              AND fed.justification = 'Not asked in questionnaire version V3'
              AND ($1::text IS NULL OR s.tenant_code = $1)
            ORDER BY s.tenant_code, s.submission_id
            """,
            tenant_code,
        )

        if not apply or not rows:
            return {
                "applied": apply,
                "tenant_code": tenant_code,
                "matched_submissions": len(rows),
                "sample_submission_ids": [r["submission_id"] for r in rows[:10]],
                "retried": 0,
                "errors": [],
            }

        await conn.execute(
            """
            UPDATE submissions
            SET status = 'failed',
                process_status = NULL
            WHERE (submission_id, tenant_code) IN (
                SELECT DISTINCT fed.submission_id, fed.tenant_code
                FROM feedback_extracted_data fed
                WHERE fed.field_name IN ('child_gender', 'disability')
                  AND fed.justification = 'Not asked in questionnaire version V3'
                  AND ($1::text IS NULL OR fed.tenant_code = $1)
            )
            """,
            tenant_code,
        )

    retried = 0
    errors = []
    for r in rows:
        payload = json.dumps({
            "submission_id": r["submission_id"],
            "session_id": r["session_id"],
            "tenant_code": r["tenant_code"],
        }).encode()
        req = urllib.request.Request(
            api_url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {settings.AUTH_TOKEN}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                if 200 <= resp.status < 300:
                    retried += 1
                else:
                    errors.append({"submission_id": r["submission_id"], "status": resp.status})
        except Exception as exc:
            errors.append({"submission_id": r["submission_id"], "error": str(exc)})

    return {
        "applied": True,
        "tenant_code": tenant_code,
        "matched_submissions": len(rows),
        "retried": retried,
        "errors": errors,
    }


async def _run(args):
    pool = await asyncpg.create_pool(settings.DATABASE_URL)
    try:
        return await retry_v3_parent_extraction(
            pool,
            tenant_code=args.tenant_code,
            api_url=args.api_url,
            apply=args.apply,
        )
    finally:
        await pool.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--tenant-code", help="only this tenant (default: every tenant)")
    parser.add_argument("--api-url", default="http://localhost:8000/v1/retry-step",
                        help="retry-step endpoint URL")
    parser.add_argument("--apply", action="store_true",
                        help="mark matched rows failed and call /v1/retry-step (without it: dry run)")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = asyncio.run(_run(args))
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print("APPLIED: retry triggered" if result["applied"] else "DRY RUN: nothing was written")
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 1 if result["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
