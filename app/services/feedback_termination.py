"""
Termination detection for 1MV feedback conversations (shared prompt `1m_bots_termination_detection`).

Given a conversation, its persona (`session_type`), and session date, asks the LLM to evaluate
whether the respondent was terminated at a screening step and return ONLY a strict boolean flag
plus an allowlisted reason code (never free text):
    {"detected_termination": true | false, "termination_reason": "<allowed code>" | null}
"""
import json
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Optional, Tuple

from app.services.feedback_extraction import Conversation, ExtractionOutputError

ALLOWED_TERMINATION_REASONS: Dict[str, FrozenSet[str]] = {
    "Youth_Voice": frozenset({"NO_CONSENT", "AGE_BELOW_12", "AGE_ABOVE_25", "INVALID_AGE"}),
    "General_Public_Voice": frozenset({"NO_CONSENT", "AGE_BELOW_12", "AGE_12_TO_25", "INVALID_AGE"}),
    "Parent_Voice": frozenset({"NO_CONSENT", "NOT_PARENT_OR_GUARDIAN"}),
    "Educator_Voice": frozenset({"NO_CONSENT"}),
}

ALL_TERMINATION_REASONS: FrozenSet[str] = frozenset().union(*ALLOWED_TERMINATION_REASONS.values())

STANDALONE_OUTPUT_CONTRACT = (
    "\n\nReturn ONLY one JSON object, no markdown:\n"
    '{"detected_termination": true | false, "termination_reason": "<one allowed reason code>" | null}'
)


@dataclass(frozen=True)
class TerminationResult:
    detected_termination: bool
    termination_reason: Optional[str]
    response: str
    usage: Dict[str, Any]


def strip_markdown_fences(text: str) -> str:
    s = text.strip()
    if s.startswith("```"):
        lines = s.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        s = "\n".join(lines).strip()
    return s


def validate_termination_reason(
    detected: bool,
    raw_reason: Any,
    session_type: Optional[str] = None,
) -> Optional[str]:
    """
    Strictly validates `termination_reason` against the persona allowlist.
    Never returns free text: returns `None` when `detected` is False or raises `ExtractionOutputError`
    when `detected` is True and the code is missing or not allowed.
    """
    if not detected:
        return None
    if not isinstance(raw_reason, str) or not raw_reason.strip():
        raise ExtractionOutputError("termination_reason must be a non-empty allowed code when detected_termination is true")
    code = raw_reason.strip().upper()
    allowed = ALLOWED_TERMINATION_REASONS.get(session_type or "", ALL_TERMINATION_REASONS)
    if code not in allowed:
        # The code is model output and can hold personal data: it never enters the message (llm_logs, Temporal history).
        raise ExtractionOutputError(
            f"termination_reason is not an allowed code for session_type {session_type!r}"
        )
    return code


def render_termination_prompt(
    system_template: str,
    user_template: str,
    session_type: str,
    conversation: Conversation,
    session_date: Optional[str] = None,
) -> str:
    """
    Renders the standalone termination detection prompt using `{session_type}`, `{session_date}`,
    and full `conversation.text` (including closing bot turns), appending the standalone JSON output contract.
    """
    date_str = session_date or "unknown"
    system = (
        system_template
        .replace("{{session_type}}", session_type)
        .replace("{session_type}", session_type)
        .replace("{{session_date}}", date_str)
        .replace("{session_date}", date_str)
    )
    user = (
        user_template
        .replace("{{session_type}}", session_type)
        .replace("{session_type}", session_type)
        .replace("{{session_date}}", date_str)
        .replace("{session_date}", date_str)
        .replace("{{text}}", conversation.text)
    )
    return f"{system}\n\n{user}{STANDALONE_OUTPUT_CONTRACT}"


def parse_termination_response(text: Any, session_type: Optional[str] = None) -> Tuple[bool, Optional[str]]:
    """
    Strictly parses the LLM response for `1m_bots_termination_detection`.
    Expects a JSON object with boolean `detected_termination` and allowlisted `termination_reason`
    (`None` when `detected_termination` is false). Never returns free text.
    """
    if not isinstance(text, str) or not text.strip():
        raise ExtractionOutputError("the termination detection answer is empty")
    try:
        parsed = json.loads(strip_markdown_fences(text))
    except (ValueError, RecursionError):
        raise ExtractionOutputError("the termination detection answer is not valid JSON") from None
    if not isinstance(parsed, dict):
        raise ExtractionOutputError("the termination detection answer must be one JSON object")
    detected = parsed.get("detected_termination")
    if not isinstance(detected, bool):
        raise ExtractionOutputError("the termination detection answer must have a boolean 'detected_termination'")
    reason = validate_termination_reason(detected, parsed.get("termination_reason"), session_type)
    return detected, reason


def append_termination_to_masking_system_prompt(
    masking_system_template: str,
    termination_system_template: str,
    session_type: str,
    session_date: Optional[str] = None,
    full_conversation_text: Optional[str] = None,
) -> str:
    """
    Appends the `1m_bots_termination_detection` rules onto the `pii_masking` system prompt on the fly,
    instructing the model to return `detected_termination` and `termination_reason` (allowlisted code or null)
    as top-level keys in the same JSON object as the masked sequence entries.
    When `full_conversation_text` is provided, includes the complete ordered transcript (including
    closing/trailing bot turns) so termination rules have the same evidence as the standalone path.
    """
    date_str = session_date or "unknown"
    td_rules = (
        termination_system_template
        .replace("{{session_type}}", session_type)
        .replace("{session_type}", session_type)
        .replace("{{session_date}}", date_str)
        .replace("{session_date}", date_str)
    )
    transcript_section = (
        f"\n\nFull ordered conversation for termination detection (use this, not only the masking pairs below):\n"
        f"{full_conversation_text}\n"
        if full_conversation_text
        else ""
    )
    addon = (
        "\n\n"
        "## Additional task: Termination Detection (same JSON object)\n\n"
        f"In addition to masking each sequence key above, also evaluate whether this `{session_type}` "
        "conversation was terminated at a screening step using the rules below:\n\n"
        f"{td_rules}"
        f"{transcript_section}\n\n"
        "Add these two top-level keys to the SAME JSON object you return (do NOT wrap in a nested object, "
        "and keep every sequence key unchanged):\n"
        '- "detected_termination": true or false (boolean)\n'
        '- "termination_reason": "<one allowed reason code>" or null\n'
    )
    return masking_system_template + addon


def termination_transcript_section(full_conversation_text: str) -> str:
    """
    The full ordered conversation (closing and trailing bot turns included) as the block that goes in front of the
    `pii_masking` USER prompt. It is given to `MaskingStep.transcript`, not merged into the template: respondent text
    never enters the system prompt and is never touched by the `{columns}` / `{{text}}` substitutions.
    """
    return (
        "Full ordered conversation for termination detection (use this, not only the masking pairs below):\n"
        f"{full_conversation_text}"
    )


def extract_termination_from_combined_response(
    text: Any,
    session_type: Optional[str] = None,
) -> Tuple[Any, Optional[bool], Optional[str]]:
    """
    Extracts and strips `detected_termination` and `termination_reason` from a combined
    `pii_masking + termination_detection` JSON response so the remaining object can be
    passed directly to the standard masking response parser.
    Preserves strict duplicate-key rejection for the masking parser.
    Never returns free-text justifications.
    """
    if not isinstance(text, str) or not text.strip():
        return text, None, None

    def reject_duplicate_keys(pairs: list[Tuple[str, Any]]) -> Dict[str, Any]:
        obj: Dict[str, Any] = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"duplicate key: {key}")
            obj[key] = value
        return obj

    try:
        parsed = json.loads(strip_markdown_fences(text), object_pairs_hook=reject_duplicate_keys)
    except (ValueError, RecursionError):
        return text, None, None
    if not isinstance(parsed, dict):
        return text, None, None
    has_flag = "detected_termination" in parsed
    raw_flag = parsed.pop("detected_termination", None)
    raw_reason = parsed.pop("termination_reason", None)
    parsed.pop("justification", None)
    if not has_flag or not isinstance(raw_flag, bool):
        return json.dumps(parsed, ensure_ascii=False), None, None
    reason: Optional[str] = None
    if raw_flag:
        try:
            reason = validate_termination_reason(True, raw_reason, session_type)
        except ExtractionOutputError:
            # Never store TERMINATED with a null/invalid reason, and never write a permanent false marker:
            # return None (unknown) so a later run or retry can re-evaluate this session.
            return json.dumps(parsed, ensure_ascii=False), None, None
    return json.dumps(parsed, ensure_ascii=False), raw_flag, reason
