"""
One-time correction script to remap submissions created under the 9 duplicate
"Shiksha Chaupals" / "Women leader (WL)" rows (Dec 18, 2026 7:34-7:35 PM) back to
the canonical Shiksha Chaupal / Women Leader IDs and delete the duplicates.

Usage:
    # Dry run (default - shows counts only, rolls back)
    ./venv/bin/python migrate-scripts/programs_correction.py --tenant-code mitra

    # Apply changes (commits in a single transaction)
    ./venv/bin/python migrate-scripts/programs_correction.py --tenant-code mitra --apply
"""
import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.database.db import db  # noqa: E402

TARGET_PROGRAM_ID = "4687e70a-41f0-46e0-92bb-e887735ee91e"   # Shiksha Chaupal
TARGET_LEADER_ID = "1407a18c-efa3-41d1-9385-a447bb7689ef"    # Women Leader

BAD_PROGRAM_IDS = [
    "47e34747-2f71-4da9-85d5-7377ffbff669",
    "4fc842c4-e08d-4f69-886d-bbd099040c6b",
    "4fcf4a01-9204-46d5-968c-30ef051f7793",
    "8a4e0433-ddaf-4788-9f20-f11e39913584",
    "cfc1a6e9-9254-41e5-b906-a90542c1db1c",
    "89bcbe50-f33d-4a46-b454-c6168f08f8e4",
    "b4d8777c-bf43-4e45-9ddb-19440516b1c2",
    "5aeefbf2-ebb9-4d03-8b41-b5d78dd8e651",
    "ad4837b8-6af4-4503-8c07-c322b09924f0",
]

BAD_LEADER_IDS = [
    "8903e1ae-c2d4-43ee-bc24-9cb81b2de188",
    "2470b70a-fe43-4326-9554-307d7738f1e0",
    "90bcf645-542c-428f-9a08-cc7eab87937b",
    "f53f1afe-45f2-4e1d-b811-93b5698ff42c",
    "2a9f9367-58a4-4e8e-af7e-4af8d8bc71b8",
    "0ddec6a6-72af-4683-a83b-9e670199d3a5",
    "5d805562-2e70-4845-8bca-b0fad7a014e4",
    "424d82d5-e821-49e0-81c2-f931c5e6c183",
    "267ba394-4ed7-483f-9332-379bd8f937fd",
]


async def run_correction(tenant_code: str, apply_changes: bool) -> int:
    await db.connect()
    try:
        async with db.pool.acquire() as conn:
            target_ok = await conn.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1 FROM programs
                    WHERE id = $1::uuid AND leaders_id = $2::uuid AND tenant_code = $3
                )
                """,
                TARGET_PROGRAM_ID, TARGET_LEADER_ID, tenant_code,
            )
            if not target_ok:
                print(
                    json.dumps({
                        "error": "Target program_id/leaders_id pair not found for tenant",
                        "tenant_code": tenant_code,
                        "target_program_id": TARGET_PROGRAM_ID,
                        "target_leader_id": TARGET_LEADER_ID,
                    }, indent=2)
                )
                return 1

            tx = conn.transaction()
            await tx.start()
            try:
                sub_count = await conn.fetchval(
                    """
                    SELECT count(*) FROM submissions
                    WHERE tenant_code = $1
                      AND (program_id = ANY($2::uuid[]) OR leader_id = ANY($3::uuid[]))
                    """,
                    tenant_code, BAD_PROGRAM_IDS, BAD_LEADER_IDS,
                )
                fb_count = await conn.fetchval(
                    "SELECT count(*) FROM feedbacks WHERE tenant_code = $1 AND program_id = ANY($2::uuid[])",
                    tenant_code, BAD_PROGRAM_IDS,
                )
                cfg_count = await conn.fetchval(
                    """
                    SELECT count(*) FROM config
                    WHERE tenant_code = $1
                      AND (program_id = ANY($2::uuid[]) OR leader_id = ANY($3::uuid[]))
                    """,
                    tenant_code, BAD_PROGRAM_IDS, BAD_LEADER_IDS,
                )
                prog_count = await conn.fetchval(
                    "SELECT count(*) FROM programs WHERE tenant_code = $1 AND id = ANY($2::uuid[])",
                    tenant_code, BAD_PROGRAM_IDS,
                )
                leader_count = await conn.fetchval(
                    "SELECT count(*) FROM leader_category WHERE tenant_code = $1 AND id = ANY($2::uuid[])",
                    tenant_code, BAD_LEADER_IDS,
                )

                summary = {
                    "applied": apply_changes,
                    "tenant_code": tenant_code,
                    "target_program_id": TARGET_PROGRAM_ID,
                    "target_leader_id": TARGET_LEADER_ID,
                    "submissions_to_remap": sub_count,
                    "feedbacks_to_remap": fb_count,
                    "configs_to_remap": cfg_count,
                    "programs_to_delete": prog_count,
                    "leader_categories_to_delete": leader_count,
                }

                if apply_changes:
                    update_sub = await conn.execute(
                        """
                        UPDATE submissions
                        SET program_id = $2::uuid,
                            leader_id = $3::uuid,
                            updated_at = now()
                        WHERE tenant_code = $1
                          AND (program_id = ANY($4::uuid[]) OR leader_id = ANY($5::uuid[]))
                        """,
                        tenant_code, TARGET_PROGRAM_ID, TARGET_LEADER_ID, BAD_PROGRAM_IDS, BAD_LEADER_IDS,
                    )
                    update_fb = await conn.execute(
                        """
                        UPDATE feedbacks
                        SET program_id = $2::uuid,
                            updated_at = now()
                        WHERE tenant_code = $1
                          AND program_id = ANY($3::uuid[])
                        """,
                        tenant_code, TARGET_PROGRAM_ID, BAD_PROGRAM_IDS,
                    )
                    update_cfg = await conn.execute(
                        """
                        UPDATE config
                        SET program_id = $2::uuid,
                            leader_id = $3::uuid,
                            updated_at = now()
                        WHERE tenant_code = $1
                          AND (program_id = ANY($4::uuid[]) OR leader_id = ANY($5::uuid[]))
                        """,
                        tenant_code, TARGET_PROGRAM_ID, TARGET_LEADER_ID, BAD_PROGRAM_IDS, BAD_LEADER_IDS,
                    )
                    del_prog_status = await conn.execute(
                        "DELETE FROM programs WHERE tenant_code = $1 AND id = ANY($2::uuid[])",
                        tenant_code, BAD_PROGRAM_IDS,
                    )
                    del_leader_status = await conn.execute(
                        "DELETE FROM leader_category WHERE tenant_code = $1 AND id = ANY($2::uuid[])",
                        tenant_code, BAD_LEADER_IDS,
                    )
                    summary["result"] = {
                        "submissions_updated": update_sub,
                        "feedbacks_updated": update_fb,
                        "configs_updated": update_cfg,
                        "programs_deleted": del_prog_status,
                        "leader_categories_deleted": del_leader_status,
                    }
                    await tx.commit()
                    print("APPLIED: programs & leader_category correction")
                else:
                    await tx.rollback()
                    print("DRY RUN: no changes committed (pass --apply to execute)")

                print(json.dumps(summary, indent=2))
                return 0
            except Exception:
                await tx.rollback()
                raise
    finally:
        await db.disconnect()


def main() -> int:
    parser = argparse.ArgumentParser(description="Remap duplicate Shiksha Chaupals / Women leader (WL) rows.")
    parser.add_argument("--tenant-code", default="mitra", help="Tenant code (default: mitra)")
    parser.add_argument("--apply", action="store_true", help="Commit changes (default is dry run)")
    args = parser.parse_args()
    return asyncio.run(run_correction(args.tenant_code, args.apply))


if __name__ == "__main__":
    raise SystemExit(main())
