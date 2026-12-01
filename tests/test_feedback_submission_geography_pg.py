"""
Real-Postgres tests (opt-in like the other *_pg files) of `copy_to_submission`: the validated state / district of the
extraction are written to submissions.state / district in the SAME transaction as the extraction rows, whatever the
value (a label such as `Unmapped` or `Not answered` included, so a dashboard filter never drops a checked session), and
cleared to NULL when the session is reset (persona change, questionnaire relabel) until the new extraction writes them.
submissions.session_type is a copy of feedback_submissions.session_type, kept in step at ingest and on a persona change.
A config without the key leaves the columns alone. Fake LLM only. SYNTHETIC data only.
"""
import copy
import json

import pytest

import factories
import pg_support
from app.database.feedback_extraction_operations import extract_submission
from seed_support import extraction_config_id, extraction_config_v1
from test_feedback_pii_masking_pg import MASKING_NAME, Fake, _mask_names, _run, _session

DSN = pg_support.SERVER_URL
pytestmark = pytest.mark.skipif(DSN is None or DSN == "", reason=pg_support.SKIP_REASON)

SPECIAL = ["Prefer not to say", "Unmapped", "Invalid response", "Outside India"]


async def _config(conn, copy=True, masking=False):
    raw = {"schema_version": 1, "persona": "Youth", "session_type": "Youth_Voice", "prompt_name": "Feedback Metadata Extraction",
           "fields": [{"name": "state", "kind": "category", "description": "State.",
                       "categories": ["Karnataka", "Delhi", *SPECIAL]},
                      {"name": "district", "kind": "free_text", "description": "District.", "categories": SPECIAL}],
           "pii": {"masking_prompt_name": MASKING_NAME} if masking else {}}
    if copy:
        raw["copy_to_submission"] = {"state": "state", "district": "district"}
    await conn.execute("UPDATE config_version SET config = $2::jsonb WHERE config_id = $1::uuid",
                       extraction_config_id("Youth_Voice"), json.dumps(raw))
    if not masking:
        await conn.execute(
            "UPDATE prompt_version SET system_prompt = system_prompt || E'\n{{pii_types}}' "
            "WHERE prompt_id = (SELECT id FROM prompts WHERE name = 'Feedback Metadata Extraction') "
            "AND system_prompt NOT LIKE '%{{pii_types}}%'")


def _answer(state, district):
    return json.dumps({"fields": {"state": {"value": state, "raw": state, "confidence": 1, "justification": "said"},
                                  "district": {"value": district, "raw": district, "confidence": 1, "justification": "said"}},
                       "pii": {"detected": False, "types": []}})


async def _geo(conn, sid):
    row = await conn.fetchrow("SELECT state, district FROM submissions WHERE submission_id = $1", sid)
    return row["state"], row["district"]


async def _extract(pool, sid, state, district, masking=None):
    return await extract_submission(pool, sid, "mitra", llm_function=Fake(masking=masking, extraction=_answer(state, district)))


def test_a_valid_state_and_district_are_copied_with_the_extraction():
    async def body(conn, pool):
        sid = await _session(conn, masking=None)
        await _config(conn)
        assert await _geo(conn, sid) == (None, None)
        await _extract(pool, sid, "Karnataka", "Mysuru")
        assert await _geo(conn, sid) == ("Karnataka", "Mysuru")
        assert await conn.fetchval("SELECT count(*) FROM feedback_extracted_data WHERE submission_id = $1", sid) == 2
    _run(body)


@pytest.mark.parametrize("state, district, expected", [
    ("Prefer not to say", "Mysuru", ("Prefer not to say", "Mysuru")),     # the district stays next to an unusable state
    ("Unmapped", "Bangalore Rural", ("Unmapped", "Bangalore Rural")),
    ("Karnataka", "Unmapped", ("Karnataka", "Unmapped")),
    ("Karnataka", "Outside India", ("Karnataka", "Outside India")),
    ("Outside India", "Outside India", ("Outside India", "Outside India")),
    ("Karnataka", "Prefer not to say", ("Karnataka", "Prefer not to say")),
])
def test_every_value_is_written_and_nothing_is_left_null_after_an_extraction(state, district, expected):
    async def body(conn, pool):
        sid = await _session(conn, masking=None)
        await _config(conn)
        await _extract(pool, sid, state, district)
        assert await _geo(conn, sid) == expected
    _run(body)


def test_a_later_extraction_overwrites_what_an_earlier_one_wrote():
    async def body(conn, pool):
        sid = await _session(conn, masking=None)
        await _config(conn)
        await _extract(pool, sid, "Karnataka", "Mysuru")
        await _extract(pool, sid, "Delhi", "Unmapped")
        assert await _geo(conn, sid) == ("Delhi", "Unmapped")
        await _extract(pool, sid, "Unmapped", "Mysuru")
        assert await _geo(conn, sid) == ("Unmapped", "Mysuru")
    _run(body)


def test_the_columns_equal_the_extracted_rows_after_an_extraction():
    async def body(conn, pool):
        sid = await _session(conn, masking=None)
        await _config(conn)
        await _extract(pool, sid, "Unmapped", "Bangalore Rural")
        rows = {r["field_name"]: r["value"] for r in await conn.fetch(
            "SELECT field_name, value FROM feedback_extracted_data WHERE submission_id = $1", sid)}
        assert await _geo(conn, sid) == (rows["state"], rows["district"]) == ("Unmapped", "Bangalore Rural")
    _run(body)


def test_a_session_flagged_for_pii_keeps_its_state_and_district():
    async def body(conn, pool):
        sid = await _session(conn)                                         # the answers hold a name: flagged
        await _config(conn, masking=True)
        await _extract(pool, sid, "Karnataka", "Mysuru", masking=_mask_names)
        assert await conn.fetchval("SELECT pii_detected FROM feedback_submissions WHERE submission_id = $1", sid) is True
        assert await _geo(conn, sid) == ("Karnataka", "Mysuru")
    _run(body)


def test_a_config_without_the_key_leaves_the_columns_untouched():
    async def body(conn, pool):
        sid = await _session(conn, masking=None)
        await conn.execute("UPDATE submissions SET state = 'Kerala', district = 'Kochi' WHERE submission_id = $1", sid)
        await _config(conn, copy=False)
        await _extract(pool, sid, "Karnataka", "Mysuru")
        assert await _geo(conn, sid) == ("Kerala", "Kochi")
    _run(body)


def _relabel_helpers():
    import test_feedback_relabel_pg as r
    return r


def test_a_relabel_that_resets_the_session_clears_the_copied_place():
    r = _relabel_helpers()

    async def body(conn, pool):
        # the seeded Youth config asks the same fields in V1 and V2 now: use a program config with a V2-only field
        program = await r._program(conn)
        own = copy.deepcopy(extraction_config_v1("Youth"))
        own["fields"].append({"name": "only_v2", "kind": "free_text", "description": "asked since V2", "versions": ["V2"]})
        await factories.add_config(conn, program, "any", r.YOUTH, own, config_type="feedback_extraction")
        y1, _ = await r._ingest(conn, program, "103", r.YOUTH)
        y2, _ = await r._ingest(conn, program, "103", r.YOUTH)
        for sid in (y1, y2):
            await r._pretend_extracted(conn, sid)
            await conn.execute("UPDATE submissions SET state = 'Karnataka', district = 'Mysuru' WHERE submission_id = $1", sid)
        new, res = await r._ingest(conn, program, "89", r.YOUTH)         # the asked fields change: both are reset
        assert sorted(res["reset_submission_ids"]) == sorted([y1, y2])
        for sid in (y1, y2):
            assert await _geo(conn, sid) == (None, None)
    r._run(body)


def test_a_label_only_relabel_keeps_the_copied_place_with_the_kept_extraction():
    r = _relabel_helpers()

    async def body(conn, pool):
        program = r._seeded("General Public")
        g1, _ = await r._ingest(conn, program, "103", r.GENERAL)
        await r._pretend_extracted(conn, g1)
        await conn.execute("UPDATE submissions SET state = 'Karnataka', district = 'Mysuru' WHERE submission_id = $1", g1)
        _, res = await r._ingest(conn, program, "89", r.GENERAL)         # V1 -> V2 but the same fields: nothing to redo
        assert res["reset_submission_ids"] == []
        assert await _geo(conn, g1) == ("Karnataka", "Mysuru")
    r._run(body)


def test_a_persona_change_of_an_existing_session_clears_the_copied_place():
    r = _relabel_helpers()
    import factories

    async def body(conn, pool):
        from app.database.operations import insert_or_update_submission
        program = r._seeded("Youth")
        event = factories.conversation_event(program, r.YOUTH, "mitra", "V1", bot_id="103")
        sid = event["submissionId"]
        await insert_or_update_submission(conn, event)
        await r._pretend_extracted(conn, sid)
        await conn.execute("UPDATE submissions SET state = 'Karnataka', district = 'Mysuru' WHERE submission_id = $1", sid)
        moved = json.loads(json.dumps(event))
        moved["data"]["sessionType"] = "Parent_Voice"                    # redelivered as another persona
        await insert_or_update_submission(conn, moved)
        assert await conn.fetchval("SELECT count(*) FROM feedback_extracted_data WHERE submission_id = $1", sid) == 0
        assert await _geo(conn, sid) == (None, None)
    r._run(body)


# ------------------------------------------------------------------------------------------------ submissions.session_type

async def _persona(conn, sid):
    row = await conn.fetchrow(
        "SELECT s.session_type AS copy, fs.session_type AS original FROM submissions s "
        "JOIN feedback_submissions fs ON fs.submission_id = s.submission_id AND fs.tenant_code = s.tenant_code "
        "WHERE s.submission_id = $1", sid)
    return row["copy"], row["original"]


def test_the_session_type_is_copied_to_submissions_at_ingest():
    async def body(conn, pool):
        sid = await _session(conn, masking=None)
        copy_, original = await _persona(conn, sid)
        assert copy_ == original == "Youth_Voice"
    _run(body)


def test_a_persona_change_moves_the_copy_with_the_original():
    r = _relabel_helpers()

    async def body(conn, pool):
        from app.database.operations import insert_or_update_submission
        program = r._seeded("Youth")
        event = factories.conversation_event(program, r.YOUTH, "mitra", "V1", bot_id="103")
        sid = event["submissionId"]
        await insert_or_update_submission(conn, event)
        assert await _persona(conn, sid) == ("Youth_Voice", "Youth_Voice")
        moved = json.loads(json.dumps(event))
        moved["data"]["sessionType"] = "Parent_Voice"
        await insert_or_update_submission(conn, moved)
        assert await _persona(conn, sid) == ("Parent_Voice", "Parent_Voice")
    r._run(body)


def test_a_redelivery_with_the_same_persona_keeps_the_copy():
    r = _relabel_helpers()

    async def body(conn, pool):
        from app.database.operations import insert_or_update_submission
        program = r._seeded("Youth")
        event = factories.conversation_event(program, r.YOUTH, "mitra", "V1", bot_id="103")
        sid = event["submissionId"]
        await insert_or_update_submission(conn, event)
        await insert_or_update_submission(conn, json.loads(json.dumps(event)))
        assert await _persona(conn, sid) == ("Youth_Voice", "Youth_Voice")
    r._run(body)


def test_the_copy_never_disagrees_with_the_original_anywhere():
    """The drift check: no stored feedback session may have a copy that differs from its original."""
    async def body(conn, pool):
        await _session(conn, masking=None)
        drift = await conn.fetchval(
            "SELECT count(*) FROM submissions s JOIN feedback_submissions fs "
            "ON fs.submission_id = s.submission_id AND fs.tenant_code = s.tenant_code "
            "WHERE s.session_type IS DISTINCT FROM fs.session_type")
        assert drift == 0
    _run(body)
