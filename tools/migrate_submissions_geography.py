"""
Upgrade the feedback rows already stored in `submissions` after the release that added `submissions.session_type`
and made `state` / `district` carry every extracted value (see app/database/submissions_geography_migration.py).

    python tools/migrate_submissions_geography.py [--tenant-code T]
    python tools/migrate_submissions_geography.py [--tenant-code T] --apply

Without --apply it is a DRY RUN: the same statements run inside a transaction that is rolled back, and the printed
JSON says "applied": false. With --apply the transaction is committed ("applied": true). Both print counts only.
Connecting runs the normal startup schema step, so the new column and its index exist before the upgrade runs.
Every row that changes is first copied into `submissions_geography_backup` (how to restore: see the module above).
A second run changes nothing. Reads DATABASE_URL like the application does.
"""
import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.database.db import db  # noqa: E402
from app.database.submissions_geography_migration import migrate_submissions_geography  # noqa: E402


async def _run(args):
    await db.connect()
    try:
        return await migrate_submissions_geography(db.pool, tenant_code=args.tenant_code, apply=args.apply)
    finally:
        await db.disconnect()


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
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print("APPLIED: changes committed" if result["applied"] else "DRY RUN: nothing was written")
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
