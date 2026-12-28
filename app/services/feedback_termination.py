"""
Termination detection for 1MV feedback conversations (shared prompt `1m_bots_termination_detection`).

Given a conversation and its persona (`session_type`), asks the LLM to evaluate the 9 termination/blocker rules
and return:
    {"detected_termination": true | false, "justification": "<short reason or null>"}
"""
import json
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from app.services.feedback_extraction import Conversation, ExtractionOutputError
from app.services.feedback_extraction_constants import MAX_JUSTIFICATION_CHARS


@dataclass(frozen=True)
class TerminationResult:
    detected_termination: bool
    justification: Optional[str]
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


def render_termination_prompt(
    system_template: str,
    user_template: str,
    session_type: str,
    conversation: Conversation,
) -> str:
    """Renders the termination detection prompt using `{session_type}` and full `conversation.text` (including closing bot turns)."""
    system = system_template.replace("{{session_type}}", session_type).replace("{session_type}", session_type)
    user = (
        user_template
        .replace("{{session_type}}", session_type)
        .replace("{session_type}", session_type)
        .replace("{{text}}", conversation.text)
    )
    return f"{system}\n\n{user}"


def parse_termination_response(text: Any) -> Tuple[bool, Optional[str]]:
    """
    Strictly parses the LLM response for `1m_bots_termination_detection`.
    Expects a JSON object with boolean `detected_termination` and optional string `justification`.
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
    raw_just = parsed.get("justification")
    if raw_just is None:
        justification: Optional[str] = None
    elif isinstance(raw_just, str):
        cleaned = raw_just.strip()
        justification = cleaned[:MAX_JUSTIFICATION_CHARS] if cleaned else None
    else:
        justification = str(raw_just).strip()[:MAX_JUSTIFICATION_CHARS] or None
    return detected, justification


def append_termination_to_masking_system_prompt(
    masking_system_template: str,
    termination_system_template: str,
    session_type: str,
) -> str:
    """
    Appends the `1m_bots_termination_detection` rules onto the `pii_masking` system prompt on the fly,
    instructing the model to return `detected_termination` and `justification` as top-level keys
    in the same JSON object as the masked sequence entries.
    """
    td_rules = (
        termination_system_template
        .replace("{{session_type}}", session_type)
        .replace("{session_type}", session_type)
    )
    addon = (
        "\n\n"
        "## Additional task: Termination Detection (same JSON object)\n\n"
        f"In addition to masking each sequence key above, also evaluate whether this `{session_type}` "
        "conversation was terminated early using the rules below:\n\n"
        f"{td_rules}\n\n"
        "Add these two top-level keys to the SAME JSON object you return (do NOT wrap in a nested object, "
        "and keep every sequence key unchanged):\n"
        '- "detected_termination": true or false (boolean)\n'
        '- "justification": "<short reason if true, otherwise null>"\n'
    )
    return masking_system_template + addon


def extract_termination_from_combined_response(text: Any) -> Tuple[Any, Optional[bool], Optional[str]]:
    """
    Extracts and strips `detected_termination` and `justification` from a combined
    `pii_masking + termination_detection` JSON response so the remaining object can be
    passed directly to the standard masking response parser.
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
    raw_just = parsed.pop("justification", None)
    if raw_just is None and "termination_reason" in parsed:
        raw_just = parsed.pop("termination_reason", None)
    else:
        parsed.pop("termination_reason", None)
    if not has_flag or not isinstance(raw_flag, bool):
        return json.dumps(parsed, ensure_ascii=False), None, None
    if raw_just is None:
        justification: Optional[str] = None
    elif isinstance(raw_just, str):
        cleaned = raw_just.strip()
        justification = cleaned[:MAX_JUSTIFICATION_CHARS] if cleaned else None
    else:
        justification = str(raw_just).strip()[:MAX_JUSTIFICATION_CHARS] or None
    return json.dumps(parsed, ensure_ascii=False), raw_flag, justification
