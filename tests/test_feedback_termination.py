import json
import pytest

from app.services.feedback_extraction import Conversation, ExtractionOutputError
from app.services.feedback_termination import (
    ALLOWED_TERMINATION_REASONS,
    append_termination_to_masking_system_prompt,
    append_termination_transcript_to_masking_user_prompt,
    extract_termination_from_combined_response,
    parse_termination_response,
    render_termination_prompt,
)


def _dummy_conversation(text: str = "[1] Bot: Can we get started?\n[2] Respondent: No\n[3] Bot: Thank you!") -> Conversation:
    return Conversation(turns=(), text=text, respondent_answers=1, conversation_id="conv-1")


def test_parse_valid_reasons_per_persona():
    for session_type, codes in ALLOWED_TERMINATION_REASONS.items():
        for code in codes:
            raw = json.dumps({"detected_termination": True, "termination_reason": code})
            assert parse_termination_response(raw, session_type=session_type) == (True, code)


def test_parse_false_always_returns_none_reason():
    raw = json.dumps({"detected_termination": False, "termination_reason": "should never be stored"})
    assert parse_termination_response(raw, session_type="Youth_Voice") == (False, None)


def test_parse_rejects_free_text_and_wrong_persona_reason():
    # Free-text justification must be rejected
    with pytest.raises(ExtractionOutputError):
        parse_termination_response(
            json.dumps({"detected_termination": True, "termination_reason": "User named Ravi said age 10"}),
            session_type="Youth_Voice",
        )
    # Educator only allows NO_CONSENT
    with pytest.raises(ExtractionOutputError):
        parse_termination_response(
            json.dumps({"detected_termination": True, "termination_reason": "AGE_BELOW_12"}),
            session_type="Educator_Voice",
        )
    # Parent does not allow AGE_ABOVE_25
    with pytest.raises(ExtractionOutputError):
        parse_termination_response(
            json.dumps({"detected_termination": True, "termination_reason": "AGE_ABOVE_25"}),
            session_type="Parent_Voice",
        )


def test_rejected_reason_text_never_enters_the_error_message():
    secret = "ravi.kumar@example.org"
    for raw in (secret, secret.upper()):
        with pytest.raises(ExtractionOutputError) as caught:
            parse_termination_response(
                json.dumps({"detected_termination": True, "termination_reason": raw}), session_type="Youth_Voice")
        assert "ravi" not in str(caught.value).lower() and "example.org" not in str(caught.value).lower()
        assert "Youth_Voice" in str(caught.value)


def test_render_termination_prompt_replaces_placeholders_and_appends_contract():
    rendered = render_termination_prompt(
        "Persona: {{session_type}} / {session_type} Date: {{session_date}} / {session_date}",
        "Conv for {session_type}:\n{{text}}",
        "Youth_Voice",
        _dummy_conversation("[1] Bot: Hello"),
        session_date="2026-12-28",
    )
    assert "{{session_type}}" not in rendered
    assert "{session_type}" not in rendered
    assert "{{session_date}}" not in rendered
    assert "{session_date}" not in rendered
    assert "Youth_Voice" in rendered
    assert "2026-12-28" in rendered
    assert "termination_reason" in rendered


def test_combined_response_strips_termination_keys_and_preserves_duplicate_key_error():
    raw = json.dumps({
        "2": {"masked_text": "No", "pii_found": [], "abusive_language": False, "abusive_spans": []},
        "detected_termination": True,
        "termination_reason": "NO_CONSENT",
    })
    cleaned, detected, reason = extract_termination_from_combined_response(raw, session_type="Parent_Voice")
    assert detected is True
    assert reason == "NO_CONSENT"
    parsed = json.loads(cleaned)
    assert "detected_termination" not in parsed
    assert "termination_reason" not in parsed
    assert "2" in parsed

    # Duplicate key inside masking answer must NOT be normalized away
    dup_raw = '{"2": {"masked_text": "<PERSON>", "masked_text": "Sample Person"}, "detected_termination": false, "termination_reason": null}'
    out_text, out_flag, out_reason = extract_termination_from_combined_response(dup_raw, session_type="Parent_Voice")
    assert out_text == dup_raw
    assert out_flag is None
    assert out_reason is None


def test_combined_response_invalid_reason_returns_unknown_without_marker():
    for bad_reason in ("User said age 10", None, "", "AGE_BELOW_12"):
        raw = json.dumps({
            "2": {"masked_text": "hello", "pii_found": [], "abusive_language": False, "abusive_spans": []},
            "detected_termination": True,
            "termination_reason": bad_reason,
        })
        cleaned, detected, reason = extract_termination_from_combined_response(raw, session_type="Educator_Voice")
        assert detected is None
        assert reason is None
        assert "2" in json.loads(cleaned)


def test_append_termination_to_masking_system_prompt_replaces_placeholders():
    combined_sys = append_termination_to_masking_system_prompt(
        "Masking prompt",
        "Rules for {{session_type}} on {session_date}",
        "General_Public_Voice",
        session_date="2026-12-29",
    )
    assert "General_Public_Voice" in combined_sys
    assert "2026-12-29" in combined_sys
    assert '"termination_reason"' in combined_sys

    combined_user = append_termination_transcript_to_masking_user_prompt(
        "Input: {{text}}",
        "[1] Bot: Start?\n[2] Respondent: {columns}\n[3] Bot: Thank you!",
    )
    assert "[3] Bot: Thank you!" in combined_user
    assert "{columns}" in combined_user
