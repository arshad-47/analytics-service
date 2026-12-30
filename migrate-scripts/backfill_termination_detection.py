"""
Temporal-tracked backfill CLI for 1MV Feedback Termination Detection ONLY.

First gate (approved SQL filter):
  - submissions.submission_type = 'feedback'
  - NOT (feedback_submissions.completion_status = 'COMPLETED' AND COALESCE(MAX(feedbacks.sequence), 0) >= 18)
  - NOT (COALESCE(feedback_submissions.meta_data, '{}'::jsonb) ? 'termination')
  - Active feedback_extraction config has termination_detection.enabled = true

Triggers `FeedbackTerminationBackfillWorkflow` (id: feedback-termination-backfill-<tenant>-<submission_id>)
per matched session, which runs ONLY `1m_bots_termination_detection` (no pii_masking, no metadata_extraction).

Usage:
    # Dry run (default): inspect matched counts and sample IDs
    ./venv/bin/python migrate-scripts/backfill_termination_detection.py --tenant-code mitra

    # Apply: dispatch Temporal workflows
    ./venv/bin/python migrate-scripts/backfill_termination_detection.py --tenant-code mitra --limit 10 --apply
"""
import argparse
import asyncio
import json
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from temporalio.common import WorkflowIDReusePolicy

from app.config import settings  # noqa: E402
from app.database.db import db  # noqa: E402
from app.temporal.client import get_temporal_client  # noqa: E402
from app.temporal.workflows import FeedbackTerminationBackfillWorkflow  # noqa: E402

FIRST_GATE_MAX_SEQUENCE = 18


def parse_submission_ids(raw: Optional[str]) -> Optional[List[str]]:
    if not raw:
        return None
    ids = [part.strip() for part in raw.split(",") if part.strip()]
    return ids or None


async def fetch_first_gate_submissions(
    conn,
    tenant_code: str,
    session_type: Optional[str],
    submission_ids: Optional[List[str]],
    limit: Optional[int],
) -> List[Dict[str, str]]:
    """Returns eligible feedback submissions matching the approved sequence <= 18 first gate."""
    rows = await conn.fetch(
        """
        WITH active_td_personas AS (
            SELECT DISTINCT c.session_type
            FROM config c
            JOIN config_version cv ON cv.config_id = c.id
            WHERE c.config_type = 'feedback_extraction'
              AND c.tenant_code = $1
              AND cv.is_active = TRUE
              AND (cv.config -> 'termination_detection' ->> 'enabled')::boolean IS TRUE
        ),
        session_seq AS (
            SELECT
                fs.submission_id,
                s.session_id,
                fs.session_type,
                COALESCE(MAX(f.sequence), 0) AS max_sequence
            FROM submissions s
            JOIN feedback_submissions fs
              ON fs.submission_id = s.submission_id
             AND fs.tenant_code = s.tenant_code
            JOIN active_td_personas tp
              ON tp.session_type = fs.session_type
            LEFT JOIN feedbacks f
              ON f.submission_id = s.submission_id
             AND f.tenant_code = s.tenant_code
            WHERE s.submission_type = 'feedback'
              AND s.tenant_code = $1
              AND NOT (COALESCE(fs.meta_data, '{}'::jsonb) ? 'termination')
              AND ($2::text IS NULL OR fs.session_type = $2)
              AND ($3::text[] IS NULL OR s.submission_id = ANY($3::text[]))
            GROUP BY fs.submission_id, s.session_id, fs.session_type, fs.completion_status
            HAVING NOT (fs.completion_status = 'COMPLETED' AND COALESCE(MAX(f.sequence), 0) >= $4)
        )
        SELECT submission_id, session_id, session_type, max_sequence
        FROM session_seq
        ORDER BY session_type, submission_id
        LIMIT $5
        """,
        tenant_code,
        session_type,
        submission_ids,
        FIRST_GATE_MAX_SEQUENCE,
        limit,
    )
    return [
        {
            "submission_id": str(r["submission_id"]),
            "session_id": str(r["session_id"]),
            "session_type": str(r["session_type"]),
            "max_sequence": int(r["max_sequence"]),
        }
        for r in rows
    ]


async def run_termination_backfill(args: argparse.Namespace) -> int:
    settings.DATABASE_POOL_MIN_SIZE = 1
    settings.DATABASE_POOL_MAX_SIZE = 2
    await db.connect()
    try:
        async with db.pool.acquire() as conn:
            matched = await fetch_first_gate_submissions(
                conn,
                args.tenant_code,
                args.session_type,
                parse_submission_ids(args.submission_ids),
                args.limit,
            )

        by_type: Dict[str, List[str]] = {}
        for row in matched:
            by_type.setdefault(row["session_type"], []).append(row["submission_id"])

        summary = {
            "applied": bool(args.apply),
            "gate_max_sequence": FIRST_GATE_MAX_SEQUENCE,
            "total_matched": len(matched),
            "matched": {
                stype: {"count": len(sids), "sample_ids": sids[:5]}
                for stype, sids in sorted(by_type.items())
            },
            "dispatched": 0,
            "errors": [],
        }

        if not args.apply:
            print("DRY RUN: nothing was dispatched")
            print(json.dumps(summary, indent=2))
            return 0

        client = await get_temporal_client()
        for row in matched:
            sid = row["submission_id"]
            wf_id = f"feedback-termination-backfill-{args.tenant_code}-{sid}" + (f"-{args.run_tag}" if args.run_tag else "")
            payload = {
                "submission_id": sid,
                "tenant_code": args.tenant_code,
                "dry_run": False,
                "llm_model": args.model,
                "max_tokens": args.max_tokens,
                "llm_timeout_seconds": args.timeout,
            }
            try:
                await client.start_workflow(
                    FeedbackTerminationBackfillWorkflow.run,
                    payload,
                    id=wf_id,
                    task_queue=settings.TEMPORAL_QUEUE,
                    id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
                )
                summary["dispatched"] += 1
            except Exception as exc:  # noqa: BLE001
                summary["errors"].append({"submission_id": sid, "error": str(exc)})

        print("APPLIED: 1MV termination detection backfill")
        print(json.dumps(summary, indent=2))
        return 0 if not summary["errors"] else 1
    finally:
        await db.disconnect()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Backfill 1m_bots_termination_detection ONLY (sequence <= 18 gate) via Temporal."
    )
    parser.add_argument("--tenant-code", required=True, help="Tenant code (e.g. mitra)")
    parser.add_argument("--session-type", default=None, help="Optional filter (e.g. Parent_Voice)")
    parser.add_argument("--submission-ids", default=None, help="Optional comma-separated submission_ids")
    parser.add_argument("--limit", type=int, default=None, help="Optional max records to process")
    parser.add_argument("--model", default=None, help="Optional LLM model override")
    parser.add_argument("--max-tokens", type=int, default=None, help="Optional max_tokens override")
    parser.add_argument("--timeout", type=int, default=None, help="Optional timeout override (seconds)")
    parser.add_argument("--apply", action="store_true", help="Dispatch Temporal workflows (default is dry run)")
    parser.add_argument("--run-tag", default="", help="Optional suffix (letters, digits, -, _) for workflow IDs when re-running a session locally after clearing its DB marker")
    args = parser.parse_args()
    if args.run_tag and not re.fullmatch(r"[A-Za-z0-9_-]+", args.run_tag):
        parser.error("--run-tag may only contain letters, digits, '-' and '_'")
    return asyncio.run(run_termination_backfill(args))


if __name__ == "__main__":
    raise SystemExit(main())
