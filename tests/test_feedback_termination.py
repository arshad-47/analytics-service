import json
import pytest

from app.services.feedback_extraction import Conversation, ExtractionOutputError
from app.services.feedback_termination import (
    ALLOWED_TERMINATION_REASONS,
    append_termination_to_masking_system_prompt,
    extract_termination_from_combined_response,
    parse_termination_response,
    render_termination_prompt,
    termination_transcript_section,
)
from app.services.feedback_extraction import build_conversation
from app.services.feedback_pii_masking import MaskingStep, build_masking_input, render_masking_prompt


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

    section = termination_transcript_section("[1] Bot: Start?\n[2] Respondent: {columns}\n[3] Bot: Thank you!")
    assert "[3] Bot: Thank you!" in section
    assert "{columns}" in section


def _rows(*turns):
    """feedbacks rows: ('bot'|'resp', text, question_key) in order; a respondent row has a parent_id."""
    return [{"sequence": i, "message": text, "translated_message": "", "question_key": key,
             "parent_id": i - 1 if role == "resp" else None} for i, (role, text, key) in enumerate(turns, start=1)]


def _combined_prompt(rows, closing_keys=("THANKS",)):
    """The prompt of the combined call as the activity builds it: the masking pairs without the closing turns, the full transcript apart."""
    pairs = build_masking_input(build_conversation(rows, closing_keys))
    transcript = termination_transcript_section(build_conversation(rows, ()).text)
    return render_masking_prompt(MaskingStep("keys {columns}", "Answers: {{text}}", lambda p: ("{}", {}), transcript), pairs)


def test_combined_prompt_shows_the_closing_turn_so_an_early_close_differs_from_a_normal_close():
    early = _rows(("bot", "Do you consent?", "CONSENT"), ("resp", "No", None), ("bot", "Thank you for your time.", "THANKS"))
    normal = _rows(("bot", "Do you consent?", "CONSENT"), ("resp", "Yes", None), ("bot", "How was the session?", "Q1"),
                   ("resp", "Good", None), ("bot", "Thank you for your time.", "THANKS"))
    early_prompt, normal_prompt = _combined_prompt(early), _combined_prompt(normal)
    for prompt in (early_prompt, normal_prompt):
        assert "[%d] Bot: Thank you for your time." % (3 if prompt is early_prompt else 5) in prompt   # the closing turn is there
    # the masking pairs alone cannot tell them apart; the transcript can: the thank-you follows the consent answer directly
    assert "[2] Respondent: No\n[3] Bot: Thank you for your time." in early_prompt
    assert "[4] Respondent: Good\n[5] Bot: Thank you for your time." in normal_prompt


def test_trailing_unanswered_question_is_visible_in_the_combined_prompt():
    rows = _rows(("bot", "Do you consent?", "CONSENT"), ("resp", "Yes", None), ("bot", "What is your age?", "AGE"))
    prompt = _combined_prompt(rows)
    assert "[3] Bot: What is your age?" in prompt
    assert "What is your age?" not in build_masking_input(build_conversation(rows, ("THANKS",)))["2"]["question"]


def test_respondent_text_with_a_template_placeholder_is_shown_as_typed():
    rows = _rows(("bot", "Do you consent?", "CONSENT"), ("resp", "Literal {{text}} and {columns}", None),
                 ("bot", "Thank you for your time.", "THANKS"))
    prompt = _combined_prompt(rows)
    assert "[2] Respondent: Literal {{text}} and {columns}" in prompt            # in the transcript, untouched
    assert prompt.count("Answers: ") == 1 and prompt.index("[2] Respondent: Literal") < prompt.index("Answers: ")
