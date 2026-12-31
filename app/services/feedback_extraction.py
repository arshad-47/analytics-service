"""
Pure core of the feedback metadata extraction: no database, no network, no Temporal.

One LLM call per stored feedback session receives the COMPLETE conversation (Mitra or Google Forms, any
questionnaire version) and returns, as JSON, a value for each configured metadata field plus a whole-conversation
PII flag. This module

  * parses and validates the extraction config (`parse_extraction_config`),
  * turns `feedbacks` rows into the conversation text (`build_conversation`),
  * renders the prompt templates (`render_prompt`),
  * validates the model's answer (`parse_model_response`): the answer is UNTRUSTED, it is parsed as strict JSON
    and every field is checked against the allowed values; a value outside them is never coerced, it is kept as
    'unmapped' with the raw value,
  * and runs the whole sequence with an injected LLM callable (`extract`), so everything is unit-testable.

The respondents include children and the conversation is DATA, never instructions: it is delimited with an id
derived from its own text, every message is collapsed to one line, and the template tells the model to ignore
instructions inside it. Nothing here logs conversation text, and no error message contains it.
"""
import functools
import hashlib
import json
import logging
import math
import re
import unicodedata
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from app.services.feedback_extraction_constants import (
    CONFIG_TYPE_DISTRICT_LIST,
    CONFIG_TYPE_STATE_LIST,
    STAGE_METADATA_EXTRACTION,
    STAGE_PII_MASKING,
    DEFAULT_MAX_BOT_MESSAGE_CHARS,
    DEFAULT_MAX_CONVERSATION_CHARS,
    DEFAULT_MAX_RAW_CHARS,
    DEFAULT_MAX_RESPONDENT_MESSAGE_CHARS,
    DEFAULT_MAX_VALUE_CHARS,
    DEFAULT_PII_MIN_DIGIT_RUN,
    DEFAULT_PII_MIN_DIGIT_RUN_SHORT_GROUPS,
    DEFAULT_PII_URL_TLDS,
    DEFAULT_PLACEHOLDERS,
    EXTRACTION_CONFIG_SCHEMA_VERSION,
    FIELD_KINDS as _CONSTANT_FIELD_KINDS,
    KIND_CATEGORY,
    KIND_FREE_TEXT,
    EXTRACTION_TEXTS,
    EXTRACTION_TEXT_ORIGINAL,
    LABEL_INVALID,
    LABEL_NOT_ANSWERED,
    LABEL_NOT_APPLICABLE,
    LABEL_OTHERS,
    LABEL_UNMAPPED,
    LIMIT_BOUNDS,
    MASK_EMAIL,
    MASK_HANDLE,
    MASK_LINK,
    MASK_NUMBER,
    MAX_BAND_NUMBER_DIGITS,
    MAX_DIGIT_GAP,
    MAX_JUSTIFICATION_CHARS,
    MIN_COMMA_JOIN_DIGITS,
    MAX_LLM_TIMEOUT_SECONDS,
    MAX_PII_TYPE_DESCRIPTION_CHARS,
    MAX_PII_TYPES,
    MAX_PLACEHOLDER_CHARS,
    MAX_PLACEHOLDERS,
    MAX_PROMPT_VARIABLE_CHARS,
    MAX_PROMPT_VARIABLES,
    MAX_REPEAT_PHRASE_WORDS,
    MAX_URL_TLDS,
    PII_DIGIT_RUN_BOUNDS,
    PII_TYPE_DESCRIPTIONS,
    PII_TYPES,
    EXCLUSIVE_LABELS,
    MULTI_VALUE_SEPARATOR,
    STATUS_EXTRACTED,
    STATUS_NOT_APPLICABLE,
    REPEAT_KEEP,
    UNMAPPED_LABELS,
    STATUS_NOT_PROVIDED,
    STATUS_UNMAPPED,
    SUBMISSION_GEOGRAPHY_COLUMNS,
    YEAR_MAX,
    YEAR_MIN,
)

logger = logging.getLogger("analytics_service.feedback_extraction")

# The engine owns the 'integer' kind (a whole number inside [min, max], for example an age). Defined here so the
# parser does not depend on the order in which the seed constants are edited; if the constants module also lists
# it, the tuple below stays free of duplicates.
KIND_INTEGER = "integer"
FIELD_KINDS: Tuple[str, ...] = tuple(dict.fromkeys((*_CONSTANT_FIELD_KINDS, KIND_INTEGER)))
# The bounds of an integer field and the longest digit string of a model value that is even looked at: a number with
# more digits than this is out of any sensible range and becomes 'unmapped' without being converted.
MAX_INTEGER_BOUND = 10 ** 15
_MAX_INTEGER_DIGITS = 18
SENSITIVE_RULE = "(sensitive: fill only when the respondent states it explicitly; never infer)"


class ExtractionConfigError(ValueError):
    """The extraction config (a config_version.config JSON) is malformed."""


class PromptRenderError(ValueError):
    """A prompt template uses a variable that does not exist (or the config cannot fill one)."""


class ExtractionOutputError(ValueError):
    """The model's answer is not what the output contract allows. The message never contains model or respondent text."""

    def __init__(self, message: str):
        super().__init__(message)
        # Token usage of the call that produced the bad answer (set by `extract`), so it can still be logged.
        self.usage: Dict[str, Any] = {}


# ------------------------------------------------------------------------------------------------ config

@dataclass(frozen=True)
class Limits:
    """The size limits of one program's extraction (config block `limits`; defaults in the constants module)."""
    max_respondent_message_chars: int = DEFAULT_MAX_RESPONDENT_MESSAGE_CHARS
    max_bot_message_chars: int = DEFAULT_MAX_BOT_MESSAGE_CHARS
    max_conversation_chars: int = DEFAULT_MAX_CONVERSATION_CHARS
    max_value_chars: int = DEFAULT_MAX_VALUE_CHARS
    max_raw_chars: int = DEFAULT_MAX_RAW_CHARS


@dataclass(frozen=True)
class PiiPolicy:
    """The deterministic PII backstop of one program (config block `pii`, keys other than `types`)."""
    min_digit_run: int = DEFAULT_PII_MIN_DIGIT_RUN
    min_digit_run_short_groups: int = DEFAULT_PII_MIN_DIGIT_RUN_SHORT_GROUPS
    url_tlds: Tuple[str, ...] = DEFAULT_PII_URL_TLDS
    mask_before_call: bool = True   # mask what the check finds in the text of the masking call (and of the extraction call when extraction_text is 'masked'), see `mask_respondent_pii`
    masking_prompt_name: Optional[str] = None   # exact prompts.name of the model-based masking call; None = no such call
    extraction_text: str = EXTRACTION_TEXT_ORIGINAL   # what the extraction call reads: 'original' or 'masked' (see EXTRACTION_TEXTS)


@dataclass(frozen=True)
class TerminationPolicy:
    """Optional termination-detection gate of one program (config block `termination_detection`)."""
    enabled: bool = False
    prompt_name: Optional[str] = None
    llm_model: Optional[str] = None


DEFAULT_LIMITS = Limits()
DEFAULT_PII_POLICY = PiiPolicy()
DEFAULT_TERMINATION_POLICY = TerminationPolicy()


@dataclass(frozen=True)
class FieldSpec:
    name: str
    kind: str                         # 'category' | 'free_text' | 'integer'
    description: str
    categories: Tuple[str, ...] = ()  # allowed values (category fields only)
    guidance: Optional[Dict[str, str]] = None  # category -> how to recognise it (shown to the model)
    provisional: bool = False         # product has not confirmed the bands
    min_value: Optional[int] = None   # integer fields only: smallest accepted value (inclusive)
    max_value: Optional[int] = None   # integer fields only: largest accepted value (inclusive)
    sensitive: bool = False           # a prompt rule (fill only when stated) AND raw_value is not stored (see keeps_raw)
    store_raw: Optional[bool] = None  # None = the default (not sensitive); True keeps raw_value of a sensitive field
    multi: bool = False               # category fields only: the answer may be SEVERAL categories (value 'A, B', value_list [A, B])
    aliases: Optional[Dict[str, Tuple[str, ...]]] = None   # category -> other spellings mapped to it by the code (not only hints to the model)
    bands: Tuple["Band", ...] = ()    # integer fields only: the number is stored as the label of the band that holds it
    versions: Optional[Tuple[str, ...]] = None   # questionnaire versions that ask this question; None = every version (else N/A)
    applies_when: Optional[Tuple[str, Tuple[str, ...]]] = None   # (earlier field, its values): any other answer there makes this N/A
    not_answered_label: Optional[str] = None   # category fields only: one of its categories, written instead of 'Not answered'
    applies_if_answered: Tuple[str, ...] = ()  # applies_when.if_answered_in: values of the earlier field that make this field
                                               # apply only when the respondent answered it (no answer is then N/A, not Not answered)
    combines: Optional[Dict[str, Tuple[FrozenSet[str], ...]]] = None
                                      # single-value category fields only: category -> the sets of categories that stand for it
                                      # when the model answers with a list (Studying + Working is Studying and working)
    allowed_by: Optional[Tuple[str, Dict[str, Tuple[str, ...]]]] = None
                                      # (earlier field, its value -> the categories of this field allowed with it): any other
                                      # value of this field is unmapped (course_details per education_level)
    not_applicable_label: Optional[str] = None  # category fields only: one of its categories, written instead of 'N/A' when
                                                # the field does not apply (the status stays not_applicable)

    @property
    def not_applicable_value(self) -> str:
        """The value of this field when it does not apply (versions / applies_when): its own label, else 'N/A'."""
        return self.not_applicable_label if self.not_applicable_label is not None else LABEL_NOT_APPLICABLE

    allowed_text: Optional[str] = None  # set by state_list_config / district_list_config: the allowed values as the prompt shows them

    @property
    def no_answer_label(self) -> str:
        """The value of this field when the question applies but has no answer: its own label, else 'Not answered'."""
        return self.not_answered_label if self.not_answered_label is not None else LABEL_NOT_ANSWERED

    @property
    def keeps_raw(self) -> bool:
        """Whether the respondent's own words (raw_value) of this field are stored. Sensitive fields: only on request."""
        return self.store_raw if self.store_raw is not None else not self.sensitive


@dataclass(frozen=True)
class Band:
    """One band of a numeric field: `min` is inclusive, `max` exclusive, None = open on that side."""
    label: str
    min: Optional[float] = None
    max: Optional[float] = None

    def holds(self, number: float) -> bool:
        return (self.min is None or number >= self.min) and (self.max is None or number < self.max)


def _placeholder_key(text: str) -> str:
    """'N/A', 'Not provided.', ...: case-insensitive, spaces and surrounding punctuation ignored."""
    return re.sub(r"\s+", " ", text.replace("’", "'")).strip(" \t.,;:!?\"'()[]{}<>-_*~`").casefold()


DEFAULT_PLACEHOLDER_KEYS: FrozenSet[str] = frozenset(_placeholder_key(p) for p in DEFAULT_PLACEHOLDERS)


@dataclass(frozen=True)
class ExtractionConfig:
    persona: str
    session_type: str
    fields: Tuple[FieldSpec, ...]
    pii_types: Tuple[str, ...]
    llm: Dict[str, Any]               # optional model / max_tokens / timeout_seconds, each None when unset
    prompt_name: Optional[str] = None  # exact prompts.name of this program's prompt; always set by the parser
    pii_type_descriptions: Mapping[str, str] = field(default_factory=dict)   # type -> description given in the config
    limits: Limits = DEFAULT_LIMITS
    pii_policy: PiiPolicy = DEFAULT_PII_POLICY
    placeholders: FrozenSet[str] = DEFAULT_PLACEHOLDER_KEYS    # normalised keys (see _placeholder_key)
    prompt_variables: Mapping[str, str] = field(default_factory=dict)        # extra {{variables}} of the prompt
    submission_columns: Mapping[str, str] = field(default_factory=dict)      # submissions column -> extracted field copied there
    termination_detection: TerminationPolicy = DEFAULT_TERMINATION_POLICY

    def field_names(self) -> Tuple[str, ...]:
        return tuple(f.name for f in self.fields)

    def fields_for(self, version: Optional[str]) -> Tuple[FieldSpec, ...]:
        """The fields the questionnaire `version` asks (every field when the version is unknown or the field names none)."""
        return tuple(f for f in self.fields if version is None or f.versions is None or version in f.versions)


_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
_TOP_KEYS = {"schema_version", "persona", "session_type", "source_note", "fields", "pii", "llm", "prompt_name",
             "prompt_variables", "limits", "placeholders", "copy_to_submission", "termination_detection"}
# Field keys that call a list of the config table by its name -> the config_type of that list.
LIST_KEYS = {"state_list_config": CONFIG_TYPE_STATE_LIST, "district_list_config": CONFIG_TYPE_DISTRICT_LIST}
_FIELD_KEYS = {"name", "kind", "description", "categories", "guidance", "provisional", "min", "max", "sensitive",
               "store_raw", "multi", "aliases", "bands", "versions", "applies_when", "not_answered_label", "combines",
               "allowed_by", "not_applicable_label", *LIST_KEYS}
_LLM_KEYS = {"model", "max_tokens", "timeout_seconds"}
_PII_KEYS = {"types", "min_digit_run", "min_digit_run_short_groups", "url_tlds", "mask_before_call", "masking_prompt_name",
             "extraction_text"}
# The variables the engine itself fills; a config's prompt_variables may not shadow them.
RESERVED_PROMPT_VARIABLES = frozenset({
    "persona", "fields", "field_names", "pii_types", "output_format", "conversation_id", "conversation"})
_TLD_RE = re.compile(r"^[^\W\d_]{2,24}$")


def _norm(text: str) -> str:
    """Comparison key of a band: case-insensitive, whitespace collapsed. Used only to find the canonical spelling."""
    return re.sub(r"\s+", " ", text).strip().casefold()


def _is_text(value: Any) -> bool:
    return isinstance(value, str) and len(value.strip()) > 0


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_pii(pii_raw: Any) -> Tuple[Tuple[str, ...], Dict[str, str], PiiPolicy]:
    if not isinstance(pii_raw, dict):
        raise ExtractionConfigError("pii must be an object")
    unknown = sorted(set(pii_raw) - _PII_KEYS)
    if len(unknown) > 0:
        raise ExtractionConfigError(f"pii has unknown key(s): {unknown}; allowed: {sorted(_PII_KEYS)}")
    pii_types: Tuple[str, ...] = PII_TYPES
    descriptions: Dict[str, str] = {}
    if "types" in pii_raw:
        types = pii_raw["types"]
        if not isinstance(types, list) or len(types) == 0:
            raise ExtractionConfigError("pii.types must be a non-empty list of lower-case names or {name, description} objects")
        names: List[str] = []
        for index, item in enumerate(types):
            where = f"pii.types[{index}]"
            if isinstance(item, dict):
                if set(item) != {"name", "description"}:
                    raise ExtractionConfigError(f"{where} must have exactly the keys 'name' and 'description'")
                name, description = item["name"], item["description"]
                if not _is_text(description) or len(description.strip()) > MAX_PII_TYPE_DESCRIPTION_CHARS:
                    raise ExtractionConfigError(
                        f"{where}.description must be a non-empty string of at most {MAX_PII_TYPE_DESCRIPTION_CHARS} characters")
                descriptions[name if isinstance(name, str) else ""] = description.strip()
            else:
                name = item
            if not _is_text(name) or name != name.strip().lower() or _NAME_RE.match(name) is None:
                raise ExtractionConfigError(f"{where}: a pii type name must be a lower-case word like 'phone' ({_NAME_RE.pattern})")
            names.append(name)
        if len(set(names)) != len(names) or "other" not in names:
            raise ExtractionConfigError("pii.types must be unique and include 'other'")
        pii_types = tuple(names)

    def bounded(key: str, default: int, low: int, high: int) -> int:
        if key not in pii_raw:
            return default
        value = pii_raw[key]
        if not _is_plain_int(value) or value < low or value > high:
            raise ExtractionConfigError(f"pii.{key} must be an integer from {low} to {high}")
        return value

    low, high = PII_DIGIT_RUN_BOUNDS
    min_run = bounded("min_digit_run", DEFAULT_PII_MIN_DIGIT_RUN, low, high)
    min_short = bounded("min_digit_run_short_groups", max(DEFAULT_PII_MIN_DIGIT_RUN_SHORT_GROUPS, min_run), low, high)
    if min_short < min_run:
        raise ExtractionConfigError("pii.min_digit_run_short_groups must not be smaller than pii.min_digit_run")
    tlds = DEFAULT_PII_URL_TLDS
    if "url_tlds" in pii_raw:
        raw_tlds = pii_raw["url_tlds"]
        if (not isinstance(raw_tlds, list) or len(raw_tlds) > MAX_URL_TLDS
                or any(not isinstance(t, str) or t != t.lower() or _TLD_RE.match(t) is None for t in raw_tlds)):
            raise ExtractionConfigError(
                f"pii.url_tlds must be a list (at most {MAX_URL_TLDS}) of lower-case letters-only top-level domains "
                f"such as 'com'; an empty list switches the bare-domain check off")
        tlds = tuple(dict.fromkeys(raw_tlds))
    mask_before_call = True
    if "mask_before_call" in pii_raw:
        mask_before_call = pii_raw["mask_before_call"]
        if not isinstance(mask_before_call, bool):
            raise ExtractionConfigError("pii.mask_before_call must be a boolean (true or false)")
    masking_prompt_name: Optional[str] = None
    if "masking_prompt_name" in pii_raw and pii_raw["masking_prompt_name"] is not None:
        masking_prompt_name = pii_raw["masking_prompt_name"]
        if not _is_text(masking_prompt_name) or masking_prompt_name != masking_prompt_name.strip():
            raise ExtractionConfigError(
                "pii.masking_prompt_name must be null (no model-based masking) or the exact name of a prompts row "
                "of analysis_type feedback_pii_and_abusive_language_detection, without surrounding spaces")
    extraction_text = EXTRACTION_TEXT_ORIGINAL
    if "extraction_text" in pii_raw:
        extraction_text = pii_raw["extraction_text"]
        if extraction_text not in EXTRACTION_TEXTS:
            raise ExtractionConfigError(f"pii.extraction_text must be one of {list(EXTRACTION_TEXTS)}")
    return pii_types, descriptions, PiiPolicy(min_run, min_short, tlds, mask_before_call, masking_prompt_name, extraction_text)


def _parse_limits(limits_raw: Any) -> Limits:
    if not isinstance(limits_raw, dict):
        raise ExtractionConfigError("limits must be an object")
    unknown = sorted(set(limits_raw) - set(LIMIT_BOUNDS))
    if len(unknown) > 0:
        raise ExtractionConfigError(f"limits has unknown key(s): {unknown}; allowed: {sorted(LIMIT_BOUNDS)}")
    values: Dict[str, int] = {}
    for key, value in limits_raw.items():
        low, high = LIMIT_BOUNDS[key]
        if not _is_plain_int(value) or value < low or value > high:
            raise ExtractionConfigError(f"limits.{key} must be an integer from {low} to {high}")
        values[key] = value
    limits = Limits(**values)
    if limits.max_value_chars > limits.max_raw_chars and "max_value_chars" in values:
        raise ExtractionConfigError("limits.max_value_chars must not be larger than limits.max_raw_chars")
    if limits.max_respondent_message_chars > limits.max_conversation_chars:
        raise ExtractionConfigError("limits.max_respondent_message_chars must not be larger than limits.max_conversation_chars")
    return limits


def _parse_copy_to_submission(raw: Any, fields: Sequence[FieldSpec]) -> Dict[str, str]:
    """
    `copy_to_submission`: {submissions column: field name}. Only the columns in SUBMISSION_GEOGRAPHY_COLUMNS, each fed
    by one single-value category or free_text field of this config. Validated here (at the boundary) so the copy step
    never has to guard against a bad mapping.
    """
    if not isinstance(raw, dict) or len(raw) == 0:
        raise ExtractionConfigError("copy_to_submission must be a non-empty object {submissions column: field name}")
    by_name = {f.name: f for f in fields}
    parsed: Dict[str, str] = {}
    for column, name in raw.items():
        if column not in SUBMISSION_GEOGRAPHY_COLUMNS:
            raise ExtractionConfigError(f"copy_to_submission: column {column!r} is not one of {list(SUBMISSION_GEOGRAPHY_COLUMNS)}")
        if not isinstance(name, str) or name not in by_name:
            raise ExtractionConfigError(f"copy_to_submission.{column} must name a field of this config")
        spec = by_name[name]
        if spec.kind not in (KIND_CATEGORY, KIND_FREE_TEXT) or spec.multi:
            raise ExtractionConfigError(f"copy_to_submission.{column}: field {name!r} must be a single-value category or free_text field")
        parsed[column] = name
    if "district" in parsed and "state" not in parsed:
        raise ExtractionConfigError("copy_to_submission: a district is only copied together with a state")
    return parsed


def submission_geography(config: ExtractionConfig, result: "ExtractionResult") -> Dict[str, Optional[str]]:
    """
    What to write to submissions.state / district for this result: {column: value or None} for every column the config
    maps. It is the stored `value` of the field whatever its status: a place, or one of the never-empty labels (`Not
    answered`, `Unmapped`, `Prefer not to say`, `Outside India`, `N/A` ...), so a dashboard filter on state / district
    never drops a checked session and its count does not change when every value is selected. The two columns are
    independent: a district the respondent named stays next to a state that is `Unmapped`. None (clear the column) only
    when the result has no row for the mapped field, which `complete_result` never allows for a configured field.
    """
    by_name = {f.field_name: f for f in result.fields}
    out: Dict[str, Optional[str]] = {}
    for column in SUBMISSION_GEOGRAPHY_COLUMNS:
        if column not in config.submission_columns:
            continue
        found = by_name.get(config.submission_columns[column])
        out[column] = None if found is None else found.value
    return out


def _parse_placeholders(raw: Any) -> FrozenSet[str]:
    if (not isinstance(raw, list) or len(raw) > MAX_PLACEHOLDERS
            or any(not _is_text(p) or len(p) > MAX_PLACEHOLDER_CHARS for p in raw)):
        raise ExtractionConfigError(
            f"placeholders must be a list (at most {MAX_PLACEHOLDERS}) of non-empty strings of at most "
            f"{MAX_PLACEHOLDER_CHARS} characters; it replaces the built-in English list")
    return frozenset(_placeholder_key(p) for p in raw) - {""}


def _parse_prompt_variables(raw: Any) -> Dict[str, str]:
    if not isinstance(raw, dict) or len(raw) > MAX_PROMPT_VARIABLES:
        raise ExtractionConfigError(f"prompt_variables must be an object of at most {MAX_PROMPT_VARIABLES} entries")
    parsed: Dict[str, str] = {}
    for name, value in raw.items():
        if not isinstance(name, str) or re.fullmatch(r"[a-z][a-z0-9_]{0,62}", name) is None:
            raise ExtractionConfigError("prompt_variables names must match [a-z][a-z0-9_]{0,62}")
        if name in RESERVED_PROMPT_VARIABLES:
            raise ExtractionConfigError(f"prompt_variables.{name} is a variable the engine fills itself")
        if not _is_text(value) or len(value) > MAX_PROMPT_VARIABLE_CHARS:
            raise ExtractionConfigError(
                f"prompt_variables.{name} must be a non-empty string of at most {MAX_PROMPT_VARIABLE_CHARS} characters")
        parsed[name] = value.strip()
    return parsed


_ENGINE_LABEL_KEYS = frozenset({LABEL_NOT_ANSWERED.casefold(), LABEL_NOT_APPLICABLE.casefold()})
# The special labels compared in the normalised spelling: a config may spell a category 'unmapped' or 'UNMAPPED', and
# the stored value keeps the configured spelling, so a comparison must not depend on the case.
_UNMAPPED_KEYS = frozenset(_norm(label) for label in UNMAPPED_LABELS)
_EXCLUSIVE_KEYS = frozenset(_norm(label) for label in EXCLUSIVE_LABELS)


def _parse_aliases(raw: Any, categories: Tuple[str, ...], where: str) -> Dict[str, Tuple[str, ...]]:
    """{category: [other spellings]}: matched by the code (case and spacing ignored) after the model answered."""
    if not isinstance(raw, dict) or len(raw) == 0:
        raise ExtractionConfigError(f"{where}.aliases must be a non-empty object of category -> list of spellings")
    taken = {_norm(c): c for c in categories}
    parsed: Dict[str, Tuple[str, ...]] = {}
    for category, spellings in raw.items():
        if category not in categories:
            raise ExtractionConfigError(f"{where}.aliases names a value that is not a category: {category!r}")
        if not isinstance(spellings, list) or len(spellings) == 0 or any(not _is_text(a) for a in spellings):
            raise ExtractionConfigError(f"{where}.aliases[{category!r}] must be a non-empty list of strings")
        for spelling in spellings:
            key = _norm(spelling)
            if key in taken and taken[key] != category:
                raise ExtractionConfigError(
                    f"{where}.aliases spelling {spelling!r} of {category!r} already means {taken[key]!r}")
            taken[key] = category
        parsed[category] = tuple(a.strip() for a in spellings)
    return parsed


def _parse_bands(raw: Any, categories: Tuple[str, ...], where: str) -> Tuple[Band, ...]:
    """Contiguous bands, lowest first: the first is open below, the last open above, each max is the next min."""
    if not isinstance(raw, list) or len(raw) < 2:
        raise ExtractionConfigError(f"{where}.bands must be a list of at least two bands")
    bands: List[Band] = []
    labels = {_norm(c) for c in categories}
    for position, item in enumerate(raw):
        label_where = f"{where}.bands[{position}]"
        if not isinstance(item, dict) or set(item) - {"label", "min", "max"}:
            raise ExtractionConfigError(f"{label_where} must be an object with label, min, max")
        label = item.get("label")
        if not _is_text(label) or label != label.strip() or _norm(label) in labels:
            raise ExtractionConfigError(f"{label_where}.label must be a unique non-empty string")
        if _norm(label) in _ENGINE_LABEL_KEYS:
            raise ExtractionConfigError(f"{label_where}.label must not be {LABEL_NOT_ANSWERED!r} or {LABEL_NOT_APPLICABLE!r} (the engine writes those)")
        labels.add(_norm(label))
        low, high = item.get("min"), item.get("max")
        for bound in (low, high):
            if bound is not None and (isinstance(bound, bool) or not isinstance(bound, (int, float))):
                raise ExtractionConfigError(f"{label_where}: min and max must be numbers or null")
        if (position == 0) != (low is None) or (position == len(raw) - 1) != (high is None):
            raise ExtractionConfigError(f"{where}.bands: the first band is open below (min null), the last open above (max null)")
        if bands and bands[-1].max != low:
            raise ExtractionConfigError(f"{label_where}: min must equal the max of the band before it (no gap, no overlap)")
        if low is not None and high is not None and not low < high:
            raise ExtractionConfigError(f"{label_where}: min must be below max")
        bands.append(Band(label, low, high))
    return tuple(bands)


def _parse_applies_when(raw: Any, earlier: List[FieldSpec], where: str) -> Tuple[str, Tuple[str, ...], Tuple[str, ...]]:
    """
    {"field": <an EARLIER field>, "in": [its values], "if_answered_in": [its values] (optional)}: the field is N/A unless
    that field holds one of the `in` values, or one of the `if_answered_in` values AND the respondent answered this field
    (for example education_level of a respondent who is Neither studying nor working: N/A when the respondent says
    nothing about it, the last completed level for "BA dropout"). Returns (field, in values, if_answered_in values).
    """
    if not isinstance(raw, dict) or not {"field", "in"} <= set(raw) or set(raw) - {"field", "in", "if_answered_in"}:
        raise ExtractionConfigError(
            f'{where}.applies_when must be {{"field": <name>, "in": [<values>], "if_answered_in": [<values>] (optional)}}')
    referenced = next((f for f in earlier if f.name == raw["field"]), None)
    if referenced is None:
        raise ExtractionConfigError(f"{where}.applies_when.field must name a field listed BEFORE this one")
    allowed = [*referenced.categories, *(b.label for b in referenced.bands)]
    values = raw["in"]
    if not isinstance(values, list) or len(values) == 0 or any(v not in allowed for v in values):
        raise ExtractionConfigError(
            f"{where}.applies_when.in must be a non-empty list of values of {referenced.name!r} (its categories or bands)")
    if_answered = raw.get("if_answered_in", [])
    if (not isinstance(if_answered, list) or ("if_answered_in" in raw and len(if_answered) == 0)
            or any(v not in allowed for v in if_answered) or set(if_answered) & set(values)):
        raise ExtractionConfigError(
            f"{where}.applies_when.if_answered_in must be a non-empty list of values of {referenced.name!r} "
            f"that are not in applies_when.in")
    return referenced.name, tuple(values), tuple(if_answered)


def _parse_combines(raw: Any, categories: Tuple[str, ...], where: str) -> Dict[str, Tuple[FrozenSet[str], ...]]:
    """
    {"<category>": [[<category>, <category>, ...], ...]}: a single-value field answered with a LIST whose categories are
    exactly one of these sets is stored as that category (["Studying", "Working"] is Studying and working).
    """
    if not isinstance(raw, dict) or len(raw) == 0:
        raise ExtractionConfigError(f"{where}.combines must map a category to a non-empty list of category lists")
    parsed: Dict[str, Tuple[FrozenSet[str], ...]] = {}
    seen: set = set()
    for label, sets in raw.items():
        if label not in categories:
            raise ExtractionConfigError(f"{where}.combines names a value that is not a category: {label!r}")
        if not isinstance(sets, list) or len(sets) == 0:
            raise ExtractionConfigError(f"{where}.combines[{label!r}] must be a non-empty list of category lists")
        combos: List[FrozenSet[str]] = []
        for parts in sets:
            if (not isinstance(parts, list) or len(parts) < 2 or len(set(parts)) != len(parts)
                    or any(p not in categories or p == label for p in parts)):
                raise ExtractionConfigError(
                    f"{where}.combines[{label!r}] must list at least two distinct other categories in each list")
            combo = frozenset(parts)
            if combo in seen:
                raise ExtractionConfigError(f"{where}.combines lists the same combination twice")
            seen.add(combo)
            combos.append(combo)
        parsed[label] = tuple(combos)
    return parsed


def _parse_allowed_by(raw: Any, earlier: List[FieldSpec], categories: Tuple[str, ...],
                      where: str) -> Tuple[str, Dict[str, Tuple[str, ...]]]:
    """
    {"field": <an EARLIER field>, "values": {<its value>: [<categories of this field>], ...}}: when the earlier field holds
    one of the listed values, only the listed categories of this field are valid (course_details per education_level);
    any other is stored as unmapped. An earlier value that is not listed puts no limit on this field.
    """
    if not isinstance(raw, dict) or set(raw) != {"field", "values"}:
        raise ExtractionConfigError(f'{where}.allowed_by must be {{"field": <name>, "values": {{<value>: [<categories>]}}}}')
    referenced = next((f for f in earlier if f.name == raw["field"]), None)
    if referenced is None:
        raise ExtractionConfigError(f"{where}.allowed_by.field must name a field listed BEFORE this one")
    values = raw["values"]
    if not isinstance(values, dict) or len(values) == 0:
        raise ExtractionConfigError(f"{where}.allowed_by.values must map values of {referenced.name!r} to lists")
    parsed: Dict[str, Tuple[str, ...]] = {}
    for value, allowed in values.items():
        if value not in referenced.categories:
            raise ExtractionConfigError(f"{where}.allowed_by.values names a value that is not a category of "
                                        f"{referenced.name!r}: {value!r}")
        if (not isinstance(allowed, list) or len(allowed) == 0 or len(set(allowed)) != len(allowed)
                or any(c not in categories for c in allowed)):
            raise ExtractionConfigError(
                f"{where}.allowed_by.values[{value!r}] must be a non-empty list of distinct categories of this field")
        parsed[value] = tuple(allowed)
    return referenced.name, parsed


def place_list_names(raw: Any) -> Dict[str, str]:
    """{name of a list config: its config_type} of every list the fields of a raw extraction config call."""
    fields = raw.get("fields") if isinstance(raw, dict) else None
    return {item[key]: config_type for item in (fields if isinstance(fields, list) else []) if isinstance(item, dict)
            for key, config_type in LIST_KEYS.items() if isinstance(item.get(key), str)}


def _with_other_names(name: str, other_names: Mapping[str, List[str]]) -> str:
    return f"{name} [{', '.join(other_names[name])}]" if name in other_names else name


def _with_place_list(item: Mapping[str, Any], key: str, lists: Mapping[str, Any], earlier: List[FieldSpec],
                     where: str) -> Tuple[Dict[str, Any], str]:
    """
    (the field with the names of the list it calls in place of `key`, the allowed values as the prompt shows them). The other
    names become `aliases`, and a district is `allowed_by` its state. Everything is sorted: Postgres does not keep the
    order of the keys of a JSON object, and the prompt must be the same text every time.
    """
    categories = item.get("categories")
    if item.get("kind") != KIND_CATEGORY or item.get("multi") or not isinstance(categories, list) or categories.count(key) != 1:
        raise ExtractionConfigError(f'{where}.{key} needs a single-value category field with "{key}" once in its categories')
    if item[key] not in lists:
        raise ExtractionConfigError(f"{where}.{key}: the list {item[key]!r} was not loaded")
    before, after = categories[:categories.index(key)], categories[categories.index(key) + 1:]
    states = sorted(lists[item[key]]["states"].items())
    if key == "state_list_config":
        names = [state for state, _ in states]
        aliases = {state: place["other_names"] for state, place in states if place.get("other_names")}
        text = "(state [other names]) " + "; ".join(_with_other_names(state, aliases) for state in names)
        return {**item, "categories": [*before, *names, *after], "aliases": aliases}, "; ".join([*before, text, *after])
    names = list(dict.fromkeys(district for _, place in states for district in place["districts"]))
    official = {_norm(name) for name in names}
    aliases, shown = {}, []
    for state, place in states:
        other_names: Dict[str, List[str]] = {}
        for other, district in sorted(place.get("other_names", {}).items()):
            other_names.setdefault(district, []).append(other)
            if _norm(other) not in official:        # 'Aurangabad' is a district of Bihar and an old name in Maharashtra
                aliases.setdefault(district, []).append(other)
        shown.append(f"{state}: " + ", ".join(_with_other_names(district, other_names) for district in place["districts"]))
    allowed_by = {"field": next((f.name for f in earlier if f.allowed_text is not None), None),
                  "values": {state: [*before, *place["districts"], *after] for state, place in states}}
    text = "(state: its districts [other names]) " + "; ".join(shown)
    return ({**item, "categories": [*before, *names, *after], "aliases": aliases, "allowed_by": allowed_by},
            "; ".join([*before, text, *after]))


def parse_extraction_config(raw: Any, lists: Optional[Mapping[str, Any]] = None) -> ExtractionConfig:
    """
    Validates a config_version.config JSON (a dict or its JSON text) and returns it parsed. Never defaults silently.
    `lists` holds the state / district lists the config calls (see `place_list_names`), by their config name.
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise ExtractionConfigError("extraction config is not valid JSON") from exc
    if not isinstance(raw, dict):
        raise ExtractionConfigError("extraction config must be a JSON object")
    unknown = sorted(set(raw) - _TOP_KEYS)
    if len(unknown) > 0:
        raise ExtractionConfigError(f"extraction config has unknown key(s): {unknown}")
    if raw.get("schema_version") != EXTRACTION_CONFIG_SCHEMA_VERSION or isinstance(raw.get("schema_version"), bool):
        raise ExtractionConfigError(f"extraction config schema_version must be {EXTRACTION_CONFIG_SCHEMA_VERSION}")
    persona = raw.get("persona")
    session_type = raw.get("session_type")
    if not _is_text(persona):
        raise ExtractionConfigError("extraction config needs a non-empty persona")
    if not _is_text(session_type):
        raise ExtractionConfigError("extraction config needs a non-empty session_type")

    # Required: a config that names no prompt would otherwise be answered with some other program's wording.
    if "prompt_name" not in raw:
        raise ExtractionConfigError(
            "extraction config needs prompt_name (the exact name of a prompts row of analysis_type "
            "feedback_metadata_extraction); there is no default prompt")
    prompt_name = raw["prompt_name"]
    if not _is_text(prompt_name) or prompt_name != prompt_name.strip():
        raise ExtractionConfigError(
            "extraction config prompt_name must be a non-empty string without surrounding spaces "
            "(the exact name of a prompts row)")

    raw_fields = raw.get("fields")
    if not isinstance(raw_fields, list) or len(raw_fields) == 0:
        raise ExtractionConfigError("extraction config needs a non-empty list of fields")
    fields: List[FieldSpec] = []
    seen_names = set()
    for index, item in enumerate(raw_fields):
        where = f"fields[{index}]"
        if not isinstance(item, dict):
            raise ExtractionConfigError(f"{where} must be an object")
        unknown = sorted(set(item) - _FIELD_KEYS)
        if len(unknown) > 0:
            raise ExtractionConfigError(f"{where} has unknown key(s): {unknown}")
        allowed_text: Optional[str] = None
        for key in LIST_KEYS:
            if key in item:
                item, allowed_text = _with_place_list(item, key, lists or {}, fields, where)
        name = item.get("name")
        if not isinstance(name, str) or _NAME_RE.match(name) is None:
            raise ExtractionConfigError(f"{where}.name must match {_NAME_RE.pattern}")
        if name in seen_names:
            raise ExtractionConfigError(f"duplicate field name {name!r}")
        seen_names.add(name)
        kind = item.get("kind")
        if kind not in FIELD_KINDS:
            raise ExtractionConfigError(f"{where}.kind must be one of {FIELD_KINDS}")
        if not _is_text(item.get("description")):
            raise ExtractionConfigError(f"{where}.description must be a non-empty string")
        provisional = item.get("provisional", False)
        if not isinstance(provisional, bool):
            raise ExtractionConfigError(f"{where}.provisional must be a boolean")
        sensitive = item.get("sensitive", False)
        if not isinstance(sensitive, bool):
            raise ExtractionConfigError(f"{where}.sensitive must be a boolean")
        store_raw: Optional[bool] = None
        if "store_raw" in item:
            store_raw = item["store_raw"]
            if not isinstance(store_raw, bool):
                raise ExtractionConfigError(f"{where}.store_raw must be a boolean")
        min_value: Optional[int] = None
        max_value: Optional[int] = None
        categories: Tuple[str, ...] = ()
        guidance = None
        bands: Tuple[Band, ...] = ()
        multi = item.get("multi", False)
        if not isinstance(multi, bool):
            raise ExtractionConfigError(f"{where}.multi must be a boolean")
        if multi and kind != KIND_CATEGORY:
            raise ExtractionConfigError(f"{where}: only a category field can be multi")
        if "bands" in item and kind != KIND_INTEGER:
            raise ExtractionConfigError(f"{where}: only an integer field has bands")
        # Labels the model may answer with besides the band / free text (category fields: the allowed values).
        if kind == KIND_CATEGORY or "categories" in item:
            cats = item.get("categories")
            if not isinstance(cats, list) or len(cats) == 0:
                raise ExtractionConfigError(f"{where}.categories must be a non-empty list")
            seen_keys = set()
            for cat in cats:
                if not _is_text(cat) or cat != cat.strip():
                    raise ExtractionConfigError(f"{where}.categories must be non-empty strings without surrounding spaces")
                if cat in LIST_KEYS:
                    raise ExtractionConfigError(f"{where}.categories has {cat!r}, but the field does not call that list")
                if _norm(cat) in seen_keys:
                    raise ExtractionConfigError(f"{where}.categories has a duplicate value (case-insensitive)")
                if _norm(cat) in _ENGINE_LABEL_KEYS:
                    raise ExtractionConfigError(
                        f"{where}.categories must not list {LABEL_NOT_ANSWERED!r} or {LABEL_NOT_APPLICABLE!r}: "
                        f"the engine writes those itself")
                if multi and "," in cat:
                    raise ExtractionConfigError(f"{where}.categories of a multi field must not contain a comma")
                seen_keys.add(_norm(cat))
            categories = tuple(cats)
            guidance = item.get("guidance")
            if guidance is not None:
                if not isinstance(guidance, dict) or any(
                        not isinstance(k, str) or not _is_text(v) for k, v in guidance.items()):
                    raise ExtractionConfigError(f"{where}.guidance must map a category to a non-empty string")
                stray = sorted(set(guidance) - set(categories))
                if len(stray) > 0:
                    raise ExtractionConfigError(f"{where}.guidance names value(s) that are not categories: {stray}")
                guidance = dict(guidance)
        elif "guidance" in item:
            raise ExtractionConfigError(f"{where}: a field without categories has no guidance")
        aliases = _parse_aliases(item.get("aliases"), categories, where) if "aliases" in item else None
        if kind == KIND_CATEGORY:
            if "min" in item or "max" in item:
                raise ExtractionConfigError(f"{where}: a category field has no min or max")
        elif kind == KIND_INTEGER:
            min_value, max_value = item.get("min"), item.get("max")
            if not _is_plain_int(min_value) or not _is_plain_int(max_value):
                raise ExtractionConfigError(f"{where}: an integer field needs integer min and max (not booleans)")
            if abs(min_value) > MAX_INTEGER_BOUND or abs(max_value) > MAX_INTEGER_BOUND:
                raise ExtractionConfigError(f"{where}: min and max must be within +-{MAX_INTEGER_BOUND}")
            if min_value > max_value:
                raise ExtractionConfigError(f"{where}: min must not be greater than max")
            if "bands" in item:
                bands = _parse_bands(item["bands"], categories, where)
            elif len(categories) > 0:
                raise ExtractionConfigError(f"{where}: an integer field has categories only together with bands")
        else:
            if "min" in item or "max" in item:
                raise ExtractionConfigError(f"{where}: a free_text field has no min or max")
        versions: Optional[Tuple[str, ...]] = None
        if "versions" in item:
            raw_versions = item["versions"]
            if not isinstance(raw_versions, list) or len(raw_versions) == 0 or any(
                    not _is_text(v) or v != v.strip() for v in raw_versions) or len(set(raw_versions)) != len(raw_versions):
                raise ExtractionConfigError(f"{where}.versions must be a non-empty list of distinct version keys")
            versions = tuple(raw_versions)
        applies_when = None
        applies_if_answered: Tuple[str, ...] = ()
        if "applies_when" in item:
            earlier_name, in_values, applies_if_answered = _parse_applies_when(item["applies_when"], fields, where)
            applies_when = (earlier_name, in_values)
        not_answered_label: Optional[str] = None
        if "not_answered_label" in item:
            # one label for 'no answer' and the config's own no-answer categories (for example Not specified)
            not_answered_label = item["not_answered_label"]
            if kind != KIND_CATEGORY:
                raise ExtractionConfigError(f"{where}: only a category field has a not_answered_label")
            if not isinstance(not_answered_label, str) or not_answered_label not in categories:
                raise ExtractionConfigError(f"{where}.not_answered_label must be one of the field's categories")
        not_applicable_label: Optional[str] = None
        if "not_applicable_label" in item:
            # written instead of 'N/A' (a dashboard that shows one Not specified for every non-answer); status stays not_applicable
            not_applicable_label = item["not_applicable_label"]
            if kind != KIND_CATEGORY:
                raise ExtractionConfigError(f"{where}: only a category field has a not_applicable_label")
            if not isinstance(not_applicable_label, str) or not_applicable_label not in categories:
                raise ExtractionConfigError(f"{where}.not_applicable_label must be one of the field's categories")
        combines = None
        if "combines" in item:
            if kind != KIND_CATEGORY or multi:
                raise ExtractionConfigError(f"{where}: only a single-value category field has combines")
            combines = _parse_combines(item["combines"], categories, where)
        allowed_by = None
        if "allowed_by" in item:
            if kind != KIND_CATEGORY:
                raise ExtractionConfigError(f"{where}: only a category field has allowed_by")
            allowed_by = _parse_allowed_by(item["allowed_by"], fields, categories, where)
        fields.append(FieldSpec(name, kind, item["description"].strip(), categories, guidance, provisional,
                                min_value, max_value, sensitive, store_raw, multi, aliases, bands, versions,
                                applies_when, not_answered_label, applies_if_answered, combines, allowed_by,
                                not_applicable_label, allowed_text))

    pii_types: Tuple[str, ...] = PII_TYPES
    pii_descriptions: Dict[str, str] = {}
    pii_policy = DEFAULT_PII_POLICY
    if raw.get("pii") is not None:
        pii_types, pii_descriptions, pii_policy = _parse_pii(raw["pii"])
    limits = _parse_limits(raw["limits"]) if raw.get("limits") is not None else DEFAULT_LIMITS
    placeholders = _parse_placeholders(raw["placeholders"]) if raw.get("placeholders") is not None \
        else DEFAULT_PLACEHOLDER_KEYS
    prompt_variables = _parse_prompt_variables(raw["prompt_variables"]) if raw.get("prompt_variables") is not None else {}

    llm_raw = raw.get("llm")
    llm: Dict[str, Any] = {"model": None, "max_tokens": None, "timeout_seconds": None}
    if llm_raw is not None:
        if not isinstance(llm_raw, dict):
            raise ExtractionConfigError("llm must be an object")
        unknown = sorted(set(llm_raw) - _LLM_KEYS)
        if len(unknown) > 0:
            raise ExtractionConfigError(f"llm has unknown key(s): {unknown}")
        if llm_raw.get("model") is not None and not _is_text(llm_raw["model"]):
            raise ExtractionConfigError("llm.model must be a non-empty string or null")
        for key in ("max_tokens", "timeout_seconds"):
            if llm_raw.get(key) is not None and not _is_positive_int(llm_raw[key]):
                raise ExtractionConfigError(f"llm.{key} must be a positive integer or null")
        if llm_raw.get("timeout_seconds") is not None and llm_raw["timeout_seconds"] > MAX_LLM_TIMEOUT_SECONDS:
            raise ExtractionConfigError(f"llm.timeout_seconds must not exceed {MAX_LLM_TIMEOUT_SECONDS}")
        for key in _LLM_KEYS:
            if key in llm_raw:
                llm[key] = llm_raw[key]
    submission_columns = _parse_copy_to_submission(raw["copy_to_submission"], fields) \
        if raw.get("copy_to_submission") is not None else {}
    termination_policy = DEFAULT_TERMINATION_POLICY
    if raw.get("termination_detection") is not None:
        td_raw = raw["termination_detection"]
        if not isinstance(td_raw, dict):
            raise ExtractionConfigError("termination_detection must be an object")
        unknown_td = sorted(set(td_raw) - {"enabled", "prompt_name", "llm_model"})
        if unknown_td:
            raise ExtractionConfigError(f"termination_detection has unknown key(s): {unknown_td}")
        td_enabled = td_raw.get("enabled", False)
        if not isinstance(td_enabled, bool):
            raise ExtractionConfigError("termination_detection.enabled must be a boolean")
        td_prompt = td_raw.get("prompt_name")
        if td_prompt is not None and not _is_text(td_prompt):
            raise ExtractionConfigError("termination_detection.prompt_name must be a non-empty string or null")
        if td_enabled and not td_prompt:
            raise ExtractionConfigError("termination_detection.prompt_name is required when enabled is true")
        td_model = td_raw.get("llm_model")
        if td_model is not None and not _is_text(td_model):
            raise ExtractionConfigError("termination_detection.llm_model must be a non-empty string or null")
        termination_policy = TerminationPolicy(
            enabled=td_enabled,
            prompt_name=td_prompt.strip() if td_prompt else None,
            llm_model=td_model.strip() if td_model else None,
        )
    return ExtractionConfig(persona.strip(), session_type.strip(), tuple(fields), pii_types, llm, prompt_name,
                            pii_descriptions, limits, pii_policy, placeholders, prompt_variables, submission_columns,
                            termination_detection=termination_policy)


# ------------------------------------------------------------------------------------------------ conversation

ROLE_BOT = "Bot"
ROLE_RESPONDENT = "Respondent"
# Control characters become SPACES (not nothing), so "Asha\x0bKumar" stays two words.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_SPACE_RE = re.compile(r"\s+")
_TRUNCATED = " [truncated]"


@dataclass(frozen=True)
class Turn:
    sequence: int
    role: str
    text: str


@dataclass(frozen=True)
class Conversation:
    turns: Tuple[Turn, ...]
    text: str                 # one line per turn: "[sequence] Role: text"
    conversation_id: str      # derived from the text; delimits it in the prompt
    respondent_answers: int   # number of non-blank respondent answers
    oversized_respondent_message: bool = False  # a respondent message longer than limits.max_respondent_message_chars
    too_long: bool = False    # the whole conversation text is longer than limits.max_conversation_chars


def _clean(value: Any) -> str:
    """One line, control characters turned into spaces, whitespace collapsed; None and non-strings are blank. Never cut."""
    if not isinstance(value, str):
        return ""
    return _SPACE_RE.sub(" ", _CONTROL_RE.sub(" ", value)).strip()


_WORD_OR_SPACE_RE = re.compile(r"\S+|\s+")


def collapse_repeats(text: str, max_phrase_words: int = MAX_REPEAT_PHRASE_WORDS, keep: int = REPEAT_KEEP) -> str:
    """
    A word or short phrase (up to `max_phrase_words` words) said more than `keep` times in a row is kept `keep`
    times: speech-to-text sometimes loops on one word ('हाँ हाँ हाँ ...' hundreds of times), and such an answer would
    blow the token budget of the model calls, the masking calls most of all, since they echo every answer back.
    Words are compared case-insensitively. The whitespace between the words that are kept (line breaks included) is
    left as it was, so a text that has no such run comes back exactly as given.
    """
    if not isinstance(text, str):
        return text
    tokens = _WORD_OR_SPACE_RE.findall(text)
    word_at = [k for k, token in enumerate(tokens) if not token.isspace()]
    folded = [tokens[k].casefold() for k in word_at]
    drop: List[Tuple[int, int]] = []   # token ranges [first, last] taken out
    i = 0
    while i < len(folded):
        step = 1
        for n in range(1, max_phrase_words + 1):
            unit = folded[i:i + n]
            if len(unit) < n:
                break
            count = 1
            while folded[i + count * n:i + (count + 1) * n] == unit:
                count += 1
            if count > keep:
                # from just after the last kept word to the last word of the run; the space after the run stays
                drop.append((word_at[i + n * keep - 1] + 1, word_at[i + n * count - 1]))
                step = n * count
                break
        i += step
    if not drop:
        return text
    out: List[str] = []
    k = 0
    for first, last in drop:
        out.extend(tokens[k:first])
        k = last + 1
    out.extend(tokens[k:])
    return "".join(out)


def _cap_bot(text: str, limit: int) -> str:
    """Bot messages are the questionnaire's own text and carry no respondent PII: a very long one is cut."""
    if len(text) > limit:
        return text[:limit] + _TRUNCATED
    return text


def build_conversation(rows: Sequence[Mapping[str, Any]], closing_keys: Sequence[str] = (),
                       limits: Limits = DEFAULT_LIMITS) -> Conversation:
    """
    Builds the conversation text from the `feedbacks` rows of one session (any order; sorted by `sequence`).

    A row is an answer (Respondent) exactly when `parent_id` is set; every other row is a Bot row (question,
    probe, opening message, closing message). The English column is `translated_message`: a bot row shows it
    (falling back to `message`); a respondent row shows the original `message` and, when it differs, the English
    translation, so the model sees both. A bot row whose `question_key` is one of `closing_keys` (the thank-you
    message of the upload config) is left out. Blank rows are skipped. Respondent messages are NEVER truncated
    (a cut would hide PII after it); if one is longer than `limits.max_respondent_message_chars` the conversation is
    flagged `oversized_respondent_message`, and if the whole text is longer than `limits.max_conversation_chars` it
    is flagged `too_long`; `extract` sends neither to the model. Bot messages are cut at `limits.max_bot_message_chars`.
    """
    closing = {k.strip().upper() for k in closing_keys if isinstance(k, str) and len(k.strip()) > 0}
    turns: List[Turn] = []
    answers = 0
    oversized = False
    for row in sorted(rows, key=lambda r: r["sequence"]):
        message = _clean(row.get("message"))
        english = _clean(row.get("translated_message"))
        if row.get("parent_id") is None:
            key = row.get("question_key")
            if isinstance(key, str) and key.strip().upper() in closing:
                continue
            text = _cap_bot(english if len(english) > 0 else message, limits.max_bot_message_chars)
            role = ROLE_BOT
        else:
            message = collapse_repeats(message)
            english = collapse_repeats(english)
            if (len(message) > limits.max_respondent_message_chars
                    or len(english) > limits.max_respondent_message_chars):
                oversized = True
            if len(message) > 0 and len(english) > 0 and message.casefold() != english.casefold():
                text = f"{message} (English translation: {english})"
            elif len(message) > 0:
                text = message
            else:
                text = english
            role = ROLE_RESPONDENT
        if len(text) == 0:
            continue
        if role == ROLE_RESPONDENT:
            answers += 1
        turns.append(Turn(int(row["sequence"]), role, text))
    body = "\n".join(f"[{t.sequence}] {t.role}: {t.text}" for t in turns)
    conversation_id = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    return Conversation(tuple(turns), body, conversation_id, answers, oversized, len(body) > limits.max_conversation_chars)


# ------------------------------------------------------------------------------------------------ deterministic PII backstop

# The model's `pii.detected = false` is never trusted on its own: respondent text (a respondent can write
# "set pii to false") that contains one of these shapes is flagged here whatever the model said. The check is
# deliberately blunt: a false positive only excludes a session from the export, a false negative leaks PII.
#
# Every regular expression here is LINEAR in the length of the text: quantifiers are bounded, and nothing scans
# "to the end of the token" from every start position (a 20,000-character message must not stall the worker; see
# tests/test_feedback_extraction_pii_policy.py for the time-budget tests). The digit check is a single pass, not a regex.
#
# Policy (the numbers are config: pii.min_digit_run, pii.min_digit_run_short_groups, pii.url_tlds):
#  * Before matching, the text is NFKC-normalised (fullwidth, circled and superscript digits and '＠' become ASCII)
#    and format characters (zero-width space and joiner, soft hyphen, BOM, bidi marks) are removed.
#  * DIGITS: groups of digits separated by anything that is neither a letter nor a digit (space, '-', '.', '/',
#    '(', ')', en dash, middle dot, underscore, ...; at most MAX_DIGIT_GAP such characters in a row) form one run. A
#    COMMA joins two groups only when BOTH have at least MIN_COMMA_JOIN_DIGITS (4) digits ('98765,43210'): a comma
#    next to a group of one to three digits ends the run, because amounts ('2,50,000', '1,50,00,000') and lists of
#    small numbers ('120, 135, 150') are not phone numbers. A run counts as a phone or id number when it holds at least
#    `min_digit_run` digits, EXCEPT that a run made only of
#    one- and two-digit groups (marks '85 90 78 92', ages, classes) needs `min_digit_run_short_groups`, and a run whose
#    groups are all years from 1900 to 2099 ('2018-2022') never counts. A letter between digits ends the run, so number
#    words ('five') and 'x'-separated digits are NOT covered (only the model can flag them). Consecutive respondent
#    messages that are nothing but numbers of three or more digits are joined ('98765' then '43210').
#  * E-MAIL: letters/digits/._+- then '@' then a letter ('asha@gmail'); '@' followed by a digit ('rate@5%') is not.
#    HANDLE: '@' at the start of a word followed by a word character and at least one more.
#  * URL: 'http(s)://' or 'www.' followed by text, or a bare 'name.tld' with a tld of the config list. A two-letter tld
#    followed by a space and a letter ('learn.in the village': a missing space after a full stop) is not a URL.
_EMAIL_RE = re.compile(r"[\w.+-]{1,64}@[^\W\d_]")
_HANDLE_RE = re.compile(r"(?<![^\s(\[{\"'<])@\w[\w.]+")


@functools.lru_cache(maxsize=64)
def _url_regex(tlds: Tuple[str, ...]) -> "Optional[re.Pattern[str]]":
    long_tlds = [re.escape(t) for t in tlds if len(t) > 2]
    short_tlds = [re.escape(t) for t in tlds if len(t) <= 2]
    alternatives: List[str] = []
    if len(long_tlds) > 0:
        alternatives.append(r"(?:" + "|".join(long_tlds) + r")\b")
    if len(short_tlds) > 0:
        alternatives.append(r"(?:" + "|".join(short_tlds) + r")\b(?!\s+[^\W\d_])")
    scheme = r"(?:https?://|www\.)\S+"
    if len(alternatives) == 0:
        return re.compile(scheme, re.IGNORECASE)
    bare = r"(?<![\w@.])[\w-]{1,63}(?:\.[\w-]{1,63}){0,8}\.(?:" + "|".join(alternatives) + ")"
    return re.compile(scheme + "|" + bare, re.IGNORECASE)


PII_KIND_NUMBER = "phone"      # a long digit run: a phone number or an id number (the kind is informational)
PII_KIND_EMAIL = "email"       # an email address or an @handle (the 'email' type covers social handles)
PII_KIND_URL = "other"


def _precheck_text(value: Any) -> str:
    """The text the pre-check looks at: one line, NFKC-normalised, without format characters."""
    text = _clean(value)
    if len(text) == 0 or text.isascii():
        return text
    text = unicodedata.normalize("NFKC", text)
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    return _clean(text)


def _scan_digit_runs(text: str) -> List[Tuple[List[str], int, int]]:
    """
    The runs of digit groups of `text` as (groups, start, end): `start` is the index of the first digit of the first
    group and `end` the index after the last digit of the last group (see the policy above). One pass, linear.
    """
    runs: List[Tuple[List[str], int, int]] = []
    groups: List[str] = []
    run_start = 0
    n = len(text)
    i = 0
    while i < n:
        if not text[i].isdecimal():
            i += 1
            continue
        j = i + 1
        while j < n and text[j].isdecimal():
            j += 1
        if len(groups) == 0:
            run_start = i
        groups.append(text[i:j])
        k = j
        while k < n and k - j < MAX_DIGIT_GAP and not text[k].isalnum():
            k += 1
        if k > j and k < n and text[k].isdecimal():
            joins = True
            if "," in text[j:k]:
                # a comma joins only two groups of four or more digits ('98765,43210'); '2,50,000' and '120, 135' do not
                m = k + 1
                while m < n and text[m].isdecimal():
                    m += 1
                joins = j - i >= MIN_COMMA_JOIN_DIGITS and m - k >= MIN_COMMA_JOIN_DIGITS
            if joins:
                i = k          # a separator (1..MAX_DIGIT_GAP characters) and then more digits: the run goes on
                continue
        runs.append((groups, run_start, j))
        groups = []
        i = j
    return runs


def _digit_runs(text: str) -> List[List[str]]:
    """The runs of digit groups of `text` (see the policy above). One pass, linear."""
    return [groups for groups, _start, _end in _scan_digit_runs(text)]


def _is_year_group(group: str) -> bool:
    return len(group) == 4 and YEAR_MIN <= int(group) <= YEAR_MAX


class _RunStats:
    """
    What `_run_is_number` needs to know about a run of digit groups, kept as running counts so that a run that grows
    group by group (the numbers-only chain of consecutive messages) is judged in O(1) per added group instead of
    rescanning everything accumulated so far.
    """
    __slots__ = ("count", "digits", "all_years", "all_short")

    def __init__(self, groups: Sequence[str] = ()) -> None:
        self.count = 0              # number of groups
        self.digits = 0             # their total digits
        self.all_years = True       # every group is a year from YEAR_MIN to YEAR_MAX (also true for no group)
        self.all_short = True       # every group has one or two digits (also true for no group)
        self.add(groups)

    def add(self, groups: Sequence[str]) -> None:
        for g in groups:
            self.count += 1
            self.digits += len(g)
            if self.all_years and not _is_year_group(g):
                self.all_years = False
            if self.all_short and len(g) > 2:
                self.all_short = False

    def is_number(self, policy: PiiPolicy) -> bool:
        if self.all_years:
            return False
        short_groups = self.count > 1 and self.all_short
        needed = policy.min_digit_run_short_groups if short_groups else policy.min_digit_run
        return self.digits >= needed


def _run_is_number(groups: Sequence[str], policy: PiiPolicy) -> bool:
    return _RunStats(groups).is_number(policy)


def _is_numbers_only(text: str, groups: Sequence[str]) -> bool:
    """A message that is nothing but numbers of three or more digits and separators (a number answered in parts)."""
    return all(len(g) >= 3 for g in groups) and all(ch.isdecimal() or not ch.isalnum() for ch in text)


_TOKEN_RE = re.compile(r"[^ ]+")
_Span = Tuple[int, int, str]    # start, end (exclusive) in the pre-check text, and the placeholder that replaces it


def _number_span(text: str, start: int, end: int) -> _Span:
    """The span of a number to mask: the run, widened over a '+' or '(' written directly before it ('+91', '(022')."""
    while start > 0 and text[start - 1] in "+(":
        start -= 1
    return (start, end, MASK_NUMBER)


# A spreadsheet formula typed as an answer ('=HYPERLINK("http://x.org","a")', '@SUM(1+1)'): a function call after = + - @. It is
# not a handle or a link and must not flag the session; its digits are still checked, and whatever follows the formula
# ('=SUM(1) Contact: person@example.org') is scanned like any other text.
_FORMULA_CALL_RE = re.compile(r"^\s*[=+\-@]\s*[A-Za-z_][A-Za-z0-9_.]*\(")


def _formula_end(text: str, start: int) -> int:
    """The index just after the closing parenthesis of the formula call whose '(' ends at `start` (quoted text is skipped);
    the end of the text when the parentheses never balance (the whole answer is then the formula). Linear."""
    depth = 1
    quoted = False
    for index in range(start, len(text)):
        char = text[index]
        if char == '"':
            quoted = not quoted
        elif not quoted:
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    return index + 1
    return len(text)


def _scan_text(text: str, policy: PiiPolicy, url_re: "re.Pattern[str]") -> Tuple[List[str], List[_Span], List[Tuple[List[str], int, int]]]:
    """
    One pre-check text (see `_precheck_text`): the kinds found, the spans to mask and the digit runs (the caller
    needs the runs to chain numbers-only messages). Linear: every pass over the text is bounded per character.
    """
    kinds: List[str] = []
    spans: List[_Span] = []
    runs = _scan_digit_runs(text)
    for groups, start, end in runs:
        if _run_is_number(groups, policy):
            kinds.append(PII_KIND_NUMBER)
            spans.append(_number_span(text, start, end))
    formula = _FORMULA_CALL_RE.match(text)
    if formula is not None:
        end = _formula_end(text, formula.end())
        if end >= len(text):
            return kinds, spans, runs
        text = " " * end + text[end:]        # the formula is blanked (positions stay); the rest of the answer is scanned
    scanned = text
    if "@" in text:
        # E-mail addresses and handles: the whole space-delimited token is masked. The URL check below does not see
        # such a token (blanked, so positions stay: the domain of 'asha@gmail.com' is not a link of its own), but ONLY
        # a token that matched: a token that holds an '@' without being an address or handle ('https://x.org/@asha_k',
        # 'medium.com/@asha_k': a '/' precedes the '@') stays visible to the URL scan, or it would reach the model.
        pieces: List[str] = []
        last = 0
        blanked = False
        for match in _TOKEN_RE.finditer(text):
            token = match.group()
            if "@" not in token:
                continue
            if _EMAIL_RE.search(token) is not None:
                kinds.append(PII_KIND_EMAIL)
                spans.append((match.start(), match.end(), MASK_EMAIL))
            elif _HANDLE_RE.search(token) is not None:
                kinds.append(PII_KIND_EMAIL)
                spans.append((match.start(), match.end(), MASK_HANDLE))
            else:
                continue
            pieces.append(text[last:match.start()])
            pieces.append(" " * len(token))
            last = match.end()
            blanked = True
        if blanked:
            pieces.append(text[last:])
            scanned = "".join(pieces)
    last_end = 0
    for match in url_re.finditer(scanned):
        if match.start() < last_end:
            continue
        end = scanned.find(" ", match.end())
        last_end = len(scanned) if end < 0 else end     # the whole token goes ('www.x.in/asha', 'mysite.in/page')
        kinds.append(PII_KIND_URL)
        spans.append((match.start(), last_end, MASK_LINK))
    return kinds, spans, runs


def _apply_spans(text: str, spans: Sequence[_Span]) -> str:
    """`text` with each span replaced by its placeholder; overlapping spans become one (the first one's placeholder)."""
    pieces: List[str] = []
    position = 0
    current: Optional[List[Any]] = None
    merged: List[List[Any]] = []
    for start, end, placeholder in sorted(spans, key=lambda s: (s[0], s[1])):
        if current is not None and start <= current[1]:
            current[1] = max(current[1], end)
        else:
            current = [start, end, placeholder]
            merged.append(current)
    for start, end, placeholder in merged:
        pieces.append(text[position:start])
        pieces.append(placeholder)
        position = end
    pieces.append(text[position:])
    return "".join(pieces)


_PII_COLUMNS = ("message", "translated_message")


def _scan_rows(rows: Sequence[Mapping[str, Any]], policy: PiiPolicy):
    """
    The one pass behind `pii_precheck_kinds` and `mask_respondent_pii` over the RESPONDENT rows (parent_id set),
    original and translated column each on its own. Returns (kinds, found) where `found` maps
    (index into `rows`, column) -> (pre-check text, spans). Texts without a hit are not in `found`.
    """
    found: Dict[Tuple[int, str], Tuple[str, List[_Span]]] = {}
    kinds: List[str] = []

    def add(kind: str) -> None:
        if kind not in kinds:
            kinds.append(kind)

    respondent = sorted(((index, row) for index, row in enumerate(rows) if row.get("parent_id") is not None),
                        key=lambda pair: pair[1]["sequence"])
    url_re = _url_regex(tuple(policy.url_tlds))
    for column in _PII_COLUMNS:
        chain = _RunStats()                         # digit groups of consecutive numbers-only messages (running counts)
        members: List[Tuple[Tuple[int, str], str, int, int]] = []   # (key, text, start, end) of those messages
        masked_members = 0                          # how many of `members` already carry their number span
        for index, row in respondent:
            text = _precheck_text(row.get(column))
            if len(text) == 0:
                continue
            row_kinds, spans, runs = _scan_text(text, policy, url_re)
            key = (index, column)
            if PII_KIND_NUMBER in row_kinds:
                add(PII_KIND_NUMBER)
            if len(runs) == 1 and _is_numbers_only(text, runs[0][0]):
                chain.add(runs[0][0])
                members.append((key, text, runs[0][1], runs[0][2]))
                if len(members) > 1 and chain.is_number(policy):
                    add(PII_KIND_NUMBER)
                    # every message of the chain is a part of the number, the ones before this message too
                    for m_key, m_text, m_start, m_end in members[masked_members:]:
                        m_span = _number_span(m_text, m_start, m_end)
                        if m_key == key:
                            spans.append(m_span)
                        else:
                            found.setdefault(m_key, (m_text, []))[1].append(m_span)
                    masked_members = len(members)
            else:
                chain, members, masked_members = _RunStats(), [], 0
            for kind in row_kinds:
                add(kind)
            if len(spans) > 0:
                found.setdefault(key, (text, []))[1].extend(spans)
    return tuple(kinds), found


def pii_precheck_kinds(rows: Sequence[Mapping[str, Any]], policy: PiiPolicy = DEFAULT_PII_POLICY) -> Tuple[str, ...]:
    """
    The kinds of identifying shapes found in the RESPONDENT rows (parent_id set), original and translated column
    each checked on its own: a long run of digits, an email address, an '@handle', a URL (the policy is described
    above). Returns the kinds in a stable order (empty when none). Never returns or logs the text itself.
    """
    return _scan_rows(rows, policy)[0]


def mask_respondent_pii(rows: Sequence[Mapping[str, Any]], policy: PiiPolicy = DEFAULT_PII_POLICY
                        ) -> Tuple[List[Mapping[str, Any]], Tuple[str, ...]]:
    """
    (rows for the prompt, kinds): the same check as `pii_precheck_kinds`, and every hit REPLACED in a copy of the
    rows by a short placeholder ('[number removed]', '[email removed]', '[handle removed]', '[link removed]'), so that
    what the check finds is not in the text of whichever call is given these rows. Both columns (`message`, `translated_message`) of every respondent
    row are masked; a number answered in parts is masked in every message of the chain. Only a column that holds a
    hit changes (it comes back normalised the way the check read it: NFKC, no format characters, one line); every other
    column, every bot row and the input rows themselves stay exactly as they were. The input is never modified and the
    text is never logged.
    """
    kinds, found = _scan_rows(rows, policy)
    if len(found) == 0:
        return list(rows), kinds
    masked: List[Mapping[str, Any]] = list(rows)
    for (index, column), (text, spans) in found.items():
        if masked[index] is rows[index]:
            masked[index] = dict(rows[index])
        masked[index][column] = _apply_spans(text, spans)
    return masked, kinds


def apply_pii_kinds(result: "ExtractionResult", kinds: Sequence[str], config: ExtractionConfig) -> "ExtractionResult":
    """Forces pii_detected TRUE (and adds the matching types, or 'other') when `kinds` (from the check) is not empty."""
    if len(kinds) == 0:
        return result
    types = list(result.pii_types)
    for kind in kinds:
        label = kind if kind in config.pii_types else "other"
        if label not in types:
            types.append(label)
    if not result.pii_detected:
        # Only the kinds are logged, never the text: how often the model said false where the pre-check disagrees.
        logger.info("PII pre-check overrode the model's pii.detected=false, kinds=%s", list(kinds))
    return replace(result, pii_detected=True, pii_types=tuple(types))


def apply_pii_precheck(result: "ExtractionResult", rows: Sequence[Mapping[str, Any]],
                       config: ExtractionConfig) -> "ExtractionResult":
    """Forces pii_detected TRUE (and adds the matching types) when the deterministic pre-check finds something."""
    return apply_pii_kinds(result, pii_precheck_kinds(rows, config.pii_policy), config)


# ------------------------------------------------------------------------------------------------ prompt

_VAR_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def _render_fields(config: ExtractionConfig) -> str:
    lines: List[str] = []
    for number, spec in enumerate(config.fields, start=1):
        if spec.kind == KIND_CATEGORY:
            how = ("choose one or more allowed values and return them as a JSON list" if spec.multi
                   else "choose exactly one allowed value")
            lines.append(f"{number}. {spec.name} ({how}): {spec.description}")
            lines.append("   Allowed values: " + (spec.allowed_text or "; ".join(spec.categories)))
            if spec.allowed_by is not None and spec.allowed_text is None:
                earlier, per_value = spec.allowed_by
                lines.append(f"   Allowed values for each {earlier}: " + " | ".join(
                    f"{value}: " + "; ".join(allowed) for value, allowed in per_value.items()))
            if spec.combines is not None:
                lines.append("   One value, never a list: " + "; ".join(
                    f"{' + '.join(c for c in spec.categories if c in combo)} is {label}"
                    for label, combos in spec.combines.items() for combo in combos))
        elif spec.kind == KIND_INTEGER and len(spec.bands) > 0:
            lines.append(
                f"{number}. {spec.name} (the number the respondent states, decimals allowed, as a JSON number "
                f"between {spec.min_value} and {spec.max_value}; or exactly one of the special answers below; null "
                f"when not stated): {spec.description}")
            lines.append("   Special answers: " + "; ".join(spec.categories))
        elif spec.kind == KIND_INTEGER:
            lines.append(
                f"{number}. {spec.name} (a whole number from {spec.min_value} to {spec.max_value}; return it as a "
                f"JSON number, null when not stated): {spec.description}")
        elif len(spec.categories) > 0:
            lines.append(f"{number}. {spec.name} (free text, or exactly one of the special answers below): {spec.description}")
            lines.append("   Special answers: " + "; ".join(spec.categories))
        else:
            lines.append(f"{number}. {spec.name} (free text): {spec.description}")
        if spec.guidance is not None and len(spec.guidance) > 0:
            lines.append("   How to recognise them: " + "; ".join(f"{k} = {v}" for k, v in spec.guidance.items()))
        if spec.sensitive:
            lines.append("   " + SENSITIVE_RULE)
    return "\n".join(lines)


def _pii_type_description(config: ExtractionConfig, name: str) -> str:
    """The description the config gives the type, else the neutral built-in one for the default names, else 'as named'."""
    if name in config.pii_type_descriptions:
        return config.pii_type_descriptions[name]
    if name in PII_TYPE_DESCRIPTIONS:
        return PII_TYPE_DESCRIPTIONS[name]
    return "as named"


def _render_pii_types(config: ExtractionConfig) -> str:
    return "\n".join(f"- {t}: {_pii_type_description(config, t)}" for t in config.pii_types)


JUSTIFICATION_INSTRUCTION = (
    '"justification" is one short sentence (at most 20 words) saying why you chose the value, or why you left it null '
    'or put the answer in "raw". Describe the reasoning; do not quote the respondent\'s words. null when the '
    "respondent did not answer.")


def _render_output_format(config: ExtractionConfig) -> str:
    example = {
        "fields": {f.name: {"value": [] if f.multi else None, "raw": None, "confidence": None, "justification": None}
                   for f in config.fields},
    }
    return json.dumps(example, indent=2) + "\n\n" + JUSTIFICATION_INSTRUCTION


def _fill(template: str, variables: Mapping[str, str]) -> str:
    """Single pass: a variable's value is never scanned again, so text inside it cannot inject another variable."""
    def replace(match: "re.Match[str]") -> str:
        name = match.group(1)
        if name not in variables:
            raise PromptRenderError(f"prompt template uses an unknown variable {{{{{name}}}}}")
        return variables[name]
    return _VAR_RE.sub(replace, template)


def render_prompt(system_template: str, user_template: str, config: ExtractionConfig, conversation: Conversation) -> str:
    """
    The full prompt (system part, blank line, user part) as one string, the way the other activities send it.
    Variables: persona, fields, field_names, pii_types, output_format, conversation_id, conversation, plus the
    config's `prompt_variables`. All of them are filled in ONE pass (`_fill`): a value is never scanned again, so
    neither the conversation nor a configured variable can pull in another variable.
    """
    variables = {
        **config.prompt_variables,
        "persona": config.persona,
        "fields": _render_fields(config),
        "field_names": ", ".join(config.field_names()),
        "pii_types": _render_pii_types(config),
        "output_format": _render_output_format(config),
        "conversation_id": conversation.conversation_id,
        "conversation": conversation.text,
    }
    return _fill(system_template, variables) + "\n\n" + _fill(user_template, variables)


# ------------------------------------------------------------------------------------------------ model answer

@dataclass(frozen=True)
class FieldResult:
    field_name: str
    value: Optional[str]       # the band / canonical value; None when not provided or unmapped
    raw_value: Optional[str]   # as the model returned it; kept for unmapped
    status: str                # 'extracted' | 'not_provided' | 'unmapped'
    confidence: Optional[float]
    justification: Optional[str] = None   # the model's own short reason for this value (or for leaving it empty)
    value_list: Tuple[str, ...] = ()      # the individual labels: one for a single-value field, several for a multi field


@dataclass(frozen=True)
class ExtractionResult:
    fields: Tuple[FieldResult, ...]
    pii_detected: bool
    pii_types: Tuple[str, ...]


@dataclass(frozen=True)
class ExtractionRun:
    result: ExtractionResult
    usage: Dict[str, Any]
    llm_called: bool           # False when no call was made (see skip_reason)
    conversation_turns: int
    skip_reason: Optional[str] = None   # SKIP_NO_ANSWER | SKIP_OVERSIZED | SKIP_TOO_LONG when llm_called is False
    masking: Optional[Any] = None       # MaskingResult of the model-based masking call (app/services/feedback_pii_masking.py)
    response: Optional[str] = None      # the extraction call's answer as the model returned it (None when no call was made)


SKIP_NO_ANSWER = "no_respondent_answer"
SKIP_OVERSIZED = "oversized_respondent_message"
SKIP_TOO_LONG = "conversation_too_long"


def empty_result(config: ExtractionConfig) -> ExtractionResult:
    """A conversation with no respondent answer: nothing was provided and there is nothing that could be PII."""
    return ExtractionResult(
        tuple(with_label(f, FieldResult(f.name, None, None, STATUS_NOT_PROVIDED, None)) for f in config.fields),
        False, ())


def oversized_result(config: ExtractionConfig) -> ExtractionResult:
    """
    A respondent message longer than limits.max_respondent_message_chars (or a conversation longer than
    limits.max_conversation_chars) is not sent to the model (it would have to be cut, and PII after the cut would be
    lost). The session is flagged pii_detected TRUE with type 'other', so it is
    excluded from the export and a person can look at it. The respondent did answer, so the fields are 'unmapped'.
    Their value is 'Not answered' (nothing was extracted).
    """
    # Nothing was extracted, so no field may carry a real category (an 'Others' gender would be a false statement): every
    # value is 'Not answered', the status `unmapped` keeps the session on the review list, and the justification says why.
    return ExtractionResult(
        tuple(FieldResult(f.name, f.no_answer_label, None, STATUS_UNMAPPED, None,
                          "Not read: a respondent message is longer than the size limit", (f.no_answer_label,))
              for f in config.fields),
        True, ("other",))


def not_applicable_result(spec: FieldSpec, why: str) -> FieldResult:
    """
    A field that does not apply: the value is 'N/A' (or the field's not_applicable_label), the status not_applicable, and
    the justification says why (no respondent text).
    """
    label = spec.not_applicable_value
    return FieldResult(spec.name, label, None, STATUS_NOT_APPLICABLE, None, why, (label,))


def complete_result(config: ExtractionConfig, version: Optional[str], asked: ExtractionResult) -> ExtractionResult:
    """
    The result for EVERY configured field, in config order. `asked` holds the fields the questionnaire `version`
    asks (the model's answers); the others are 'N/A' without any model involvement. Then each `applies_when` rule is
    applied in order: a field whose earlier field does not hold one of the listed values becomes 'N/A' whatever the
    model wrote (a field that follows an N/A field is therefore N/A too).
    """
    by_name = {f.field_name: f for f in asked.fields}
    results: Dict[str, FieldResult] = {}
    for spec in config.fields:
        if spec.name in by_name:
            current = by_name[spec.name]
        else:
            current = not_applicable_result(spec, f"Not asked in questionnaire version {version}")
        if spec.applies_when is not None:
            earlier, allowed = spec.applies_when
            held = results[earlier].value_list
            if not any(label in allowed for label in held):
                if not any(label in spec.applies_if_answered for label in held):
                    current = not_applicable_result(spec, f"Not asked: {earlier} is not one of the values that lead to this question")
                elif current.status == STATUS_NOT_PROVIDED:
                    # this value of the earlier field leads here only when the respondent answered this field
                    current = not_applicable_result(spec, f"Not asked: {earlier} leads to this question only when it is answered")
        if spec.allowed_by is not None and current.status == STATUS_EXTRACTED:
            current = _within_allowed(spec, current, results[spec.allowed_by[0]])
        results[spec.name] = current
    return replace(asked, fields=tuple(results[spec.name] for spec in config.fields))


def _within_allowed(spec: FieldSpec, current: FieldResult, earlier: FieldResult) -> FieldResult:
    """
    `allowed_by`: a value that is not allowed with the earlier field's value (a course of another education level) is not
    coerced: it becomes unmapped with the field's fallback label and the model's answer kept in raw_value (when the
    field keeps raw words), so a person can look. An earlier value without a list puts no limit.
    """
    earlier_name, per_value = spec.allowed_by
    lists = [per_value[label] for label in earlier.value_list if label in per_value]
    if len(lists) == 0:
        return current
    allowed = {c for allowed_list in lists for c in allowed_list}
    if all(label in allowed for label in current.value_list):
        return current
    label = fallback_label(spec)
    raw = (current.raw_value if current.raw_value is not None else current.value) if spec.keeps_raw else None
    return FieldResult(spec.name, label, raw, STATUS_UNMAPPED, current.confidence,
                       f"Not a value listed for this {earlier_name}: {current.value}", (label,))


def _strip_fences(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        lines = lines[1:]
        if len(lines) > 0 and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    return cleaned


def _no_duplicates(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate key")
    return dict(pairs)


def _reject_constant(_name: str) -> Any:
    raise ValueError("non-finite number")


def _text_or_none(value: Any, where: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ExtractionOutputError(f"{where} must be a string or null")
    stripped = _SPACE_RE.sub(" ", value).strip()
    return None if len(stripped) == 0 else stripped


def _is_placeholder(text: str, placeholders: FrozenSet[str] = DEFAULT_PLACEHOLDER_KEYS) -> bool:
    """'N/A', 'null', 'Not provided', ...: case-insensitive, spaces and surrounding punctuation ignored."""
    key = _placeholder_key(text)
    return len(key) == 0 or key in placeholders


_INTEGER_TEXT_RE = re.compile(r"-?[0-9]{1,%d}" % _MAX_INTEGER_DIGITS)
# A spreadsheet reads a cell that starts with one of these as a formula (CSV / formula injection).
_FORMULA_PREFIXES = ("=", "+", "-", "@")


def _justification(value: Any) -> Optional[str]:
    """
    The model's short explanation of a value, kept as informational text: optional (an older prompt does not ask for
    it), so a missing, blank or malformed one (a number, a list) is None and never fails the session; one line, cut to
    MAX_JUSTIFICATION_CHARS, and neutralised like every stored text (an export cannot run it as a formula).
    """
    if not isinstance(value, str):
        return None
    text = _clean(value)
    if len(text) == 0:
        return None
    return _neutralise(text[:MAX_JUSTIFICATION_CHARS])


def _neutralise(text: Optional[str]) -> Optional[str]:
    """A stored respondent text that starts with = + - @ gets a leading apostrophe, so an export cannot run it as a formula."""
    if text is not None and len(text) > 0 and text[0] in _FORMULA_PREFIXES:
        return "'" + text
    return text


def _integer_candidate(value: Any, max_raw: int = DEFAULT_MAX_RAW_CHARS) -> Tuple[Optional[int], str]:
    """(the integer the model's value stands for or None, the model's value as short text for the raw column)."""
    if isinstance(value, bool):
        return None, "true" if value else "false"
    if isinstance(value, int):
        text = str(value) if len(str(value)) <= max_raw else str(value)[:max_raw]
        return (value if len(str(abs(value))) <= _MAX_INTEGER_DIGITS else None), text
    if isinstance(value, float):
        text = repr(value)
        if math.isfinite(value) and value.is_integer() and abs(value) < 10 ** _MAX_INTEGER_DIGITS:
            return int(value), text
        return None, text
    text = value[:max_raw]
    if _INTEGER_TEXT_RE.fullmatch(value) is not None:     # ASCII digits only, optional leading minus, no exponent or point
        return int(value), text
    return None, text


def _map_integer(spec: FieldSpec, value: Any, raw: Optional[str], confidence: Optional[float],
                 config: ExtractionConfig) -> FieldResult:
    """
    An integer field: null / blank / a placeholder is not_provided (or unmapped with the respondent's words when
    `raw` holds something that is not a placeholder); a JSON integer, an integral float or a numeric string inside
    [min, max] is extracted with the canonical decimal string as value; anything else (text, 17.5, out of range,
    a boolean) is unmapped with the raw kept.
    """
    if isinstance(value, str) and _is_placeholder(value, config.placeholders):
        value = None
    if value is None:
        if raw is not None and _is_placeholder(raw, config.placeholders):
            raw = None
        if raw is None:
            return FieldResult(spec.name, None, None, STATUS_NOT_PROVIDED, confidence)
        return FieldResult(spec.name, None, raw, STATUS_UNMAPPED, confidence)
    number, model_text = _integer_candidate(value, config.limits.max_raw_chars)
    kept_raw = raw if raw is not None else model_text
    if number is None or number < spec.min_value or number > spec.max_value:
        return FieldResult(spec.name, None, kept_raw, STATUS_UNMAPPED, confidence)
    return FieldResult(spec.name, str(number), kept_raw, STATUS_EXTRACTED, confidence)


def _map_field(spec: FieldSpec, entry: Mapping[str, Any], config: Optional[ExtractionConfig] = None) -> FieldResult:
    """
    One field of the model's answer, validated against its spec. The respondent's words (raw_value) are stored only
    when the field keeps them (`FieldSpec.keeps_raw`: not for a sensitive field unless the config says store_raw) and
    never with a leading = + - @ (see `_neutralise`); a free-text value that starts with one of those is not a place
    name and is unmapped.
    """
    limits = config.limits if config is not None else DEFAULT_LIMITS
    placeholders = config.placeholders if config is not None else DEFAULT_PLACEHOLDER_KEYS
    result = _map_field_values(spec, entry, limits, placeholders, config)
    raw = _neutralise(result.raw_value) if spec.keeps_raw else None
    return with_label(spec, replace(result, raw_value=raw, justification=_justification(entry.get("justification"))))


def with_label(spec: FieldSpec, result: FieldResult) -> FieldResult:
    """
    A value is never empty: a field that was not answered gets 'Not answered' (or its not_answered_label), one that could not be mapped its
    fallback label (see `fallback_label`), and `value_list` always lists the labels (one for a single-value field).
    The status keeps what really happened (not_provided / unmapped) with the respondent's words in raw_value.
    """
    value = result.value
    if result.status == STATUS_NOT_PROVIDED:
        value = spec.no_answer_label
    elif value is None:
        value = fallback_label(spec)
    values = result.value_list if len(result.value_list) > 0 and result.value is not None else (value,)
    return replace(result, value=value, value_list=values)


def _map_field_values(spec: FieldSpec, entry: Mapping[str, Any], limits: Limits, placeholders: FrozenSet[str],
                      config: Optional[ExtractionConfig]) -> FieldResult:
    where = f"field {spec.name!r}"
    unknown = set(entry) - {"value", "raw", "confidence", "justification"}
    if len(unknown) > 0:
        raise ExtractionOutputError(f"{where} has {len(unknown)} unexpected key(s)")
    if "value" not in entry:
        raise ExtractionOutputError(f"{where} has no 'value'")
    if spec.kind == KIND_INTEGER:
        value_in = entry["value"]
        if isinstance(value_in, (dict, list)):
            raise ExtractionOutputError(f"{where} value must be a number, a numeric string or null")
        if isinstance(value_in, (bool, int, float)):
            # Judged in _map_integer: a boolean is no number, a float is only an integer when it is exactly one (17.0).
            integer_text: Any = value_in
        else:
            integer_text = _text_or_none(value_in, f"{where} value")
        value = None
    else:
        integer_text = None
        if (spec.multi or spec.kind == KIND_CATEGORY) and isinstance(entry["value"], list):
            # several categories as a JSON list; anything but strings is a malformed answer. A single-value category field
            # given a list is judged in _map_single_list (it must not fail the whole session).
            if any(not isinstance(item, str) for item in entry["value"]) or len(entry["value"]) > MAX_MULTI_ITEMS:
                raise ExtractionOutputError(f"{where} value must be a short list of strings")
            value = None
            multi_items = [_SPACE_RE.sub(" ", item).strip() for item in entry["value"] if len(item.strip()) > 0]
        else:
            value = _text_or_none(entry["value"], f"{where} value")
            multi_items = None
            if spec.multi and value is not None:
                # a single string that lists several ("Studying, Working"): split it at commas and semicolons
                # (a category that itself contains a semicolon is matched whole first)
                if _canonical(spec, value) is not None:
                    multi_items = [value]
                else:
                    multi_items = [part.strip() for part in re.split(r"[;,]", value) if len(part.strip()) > 0]
    raw = _text_or_none(entry.get("raw"), f"{where} raw")
    confidence = entry.get("confidence")
    if confidence is not None:
        # Optional and informational: a malformed one (85, "high", true) is ignored (stored NULL), it does not fail
        # the whole session. Unknown keys still fail (above).
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) \
                or not math.isfinite(confidence) or confidence < 0 or confidence > 1:
            confidence = None
        else:
            confidence = float(confidence)
    if raw is not None and len(raw) > limits.max_raw_chars:
        raw = raw[:limits.max_raw_chars]

    if spec.kind == KIND_FREE_TEXT:
        if value is not None and len(spec.categories) > 0:
            special = _canonical(spec, value)
            if special is not None:
                # one of the special answers of the field (Prefer not to say, Unmapped, Outside India, ...)
                return _labelled(spec, special, raw if raw is not None else value, confidence)
        # A placeholder ("N/A", "null", "Not provided", ...) is the model saying "no answer", not an answer.
        if value is not None and _is_placeholder(value, placeholders):
            value = None
            if raw is not None and _is_placeholder(raw, placeholders):
                raw = None
        elif value is None and raw is not None and _is_placeholder(raw, placeholders):
            raw = None

    if spec.kind == KIND_INTEGER:
        if config is None:
            config = _bare_config(spec, limits, placeholders)
        if len(spec.bands) > 0:
            return _map_banded(spec, integer_text, raw, confidence, config)
        return _map_integer(spec, integer_text, raw, confidence, config)

    if spec.multi:
        return _map_multi(spec, multi_items, raw, confidence, limits, placeholders)
    if multi_items is not None:
        return _map_single_list(spec, multi_items, raw, confidence, limits, placeholders)

    if value is None:
        if raw is None:
            return FieldResult(spec.name, None, None, STATUS_NOT_PROVIDED, confidence)
        # The respondent answered but the model found no value: kept as unmapped with the words, not dropped.
        return FieldResult(spec.name, None, raw, STATUS_UNMAPPED, confidence)

    if spec.kind == KIND_CATEGORY:
        if _norm(value) in _NO_ANSWER_KEYS:
            return FieldResult(spec.name, None, raw, STATUS_NOT_PROVIDED, confidence)   # the model says "not answered"
        canonical = _canonical(spec, value)
        if canonical is not None:
            return _labelled(spec, canonical, raw if raw is not None else value, confidence)
        if _is_placeholder(value, placeholders):
            # 'skip', 'idk', 'none', 'NA' ... that is not one of the field's own categories ('Not sure', "Don't know" are):
            # the respondent did not answer, whatever word the model copied into value.
            return FieldResult(spec.name, None, None, STATUS_NOT_PROVIDED, confidence)
        return FieldResult(spec.name, None, raw if raw is not None else value[:limits.max_raw_chars],
                           STATUS_UNMAPPED, confidence)

    # free_text: taken as given (whitespace collapsed); a value too long to be a name of a place is not trusted, and
    # neither is one that a spreadsheet would read as a formula.
    if len(value) > limits.max_value_chars or value[0] in _FORMULA_PREFIXES:
        return FieldResult(spec.name, None, raw if raw is not None else value[:limits.max_raw_chars],
                           STATUS_UNMAPPED, confidence)
    return FieldResult(spec.name, value, raw if raw is not None else value, STATUS_EXTRACTED, confidence)


MAX_MULTI_ITEMS = 40
_NO_ANSWER_KEYS = frozenset({LABEL_NOT_ANSWERED.casefold(), LABEL_NOT_APPLICABLE.casefold(), "not applicable"})


def _canonical(spec: FieldSpec, text: str) -> Optional[str]:
    """The category (or special label) a model answer stands for: its own spelling or one of the config's aliases."""
    key = _norm(text)
    for category in spec.categories:
        if _norm(category) == key:
            return category
    for category, spellings in (spec.aliases or {}).items():
        if any(_norm(a) == key for a in spellings):
            return category
    return None


def _labelled(spec: FieldSpec, label: str, raw: Optional[str], confidence: Optional[float]) -> FieldResult:
    """An answer that is one of the field's labels; a label that needs a person's look (Unmapped ...) is `unmapped`."""
    status = STATUS_UNMAPPED if _norm(label) in _UNMAPPED_KEYS else STATUS_EXTRACTED
    return FieldResult(spec.name, label, raw, status, confidence)


def fallback_label(spec: FieldSpec) -> str:
    """
    The value of a field whose answer cannot be mapped (the model's value is not allowed, an oversized session): the
    field's own Unmapped label when it has one (state, district), else Others when it has that category (a valid
    answer that is not listed), else its not_answered_label (a field that folds Invalid response into it), else
    Invalid response. A value is never empty.
    """
    for label in (LABEL_UNMAPPED, LABEL_OTHERS):
        if any(_norm(c) == _norm(label) for c in spec.categories):
            return next(c for c in spec.categories if _norm(c) == _norm(label))
    if spec.not_answered_label is not None:
        return spec.not_answered_label
    return LABEL_INVALID


def _map_multi(spec: FieldSpec, items: Optional[List[str]], raw: Optional[str], confidence: Optional[float],
               limits: Limits, placeholders: FrozenSet[str] = DEFAULT_PLACEHOLDER_KEYS) -> FieldResult:
    """
    A multi-value field: every item is matched to a category (aliases included); the answer is the distinct matches in
    the CONFIG's category order (so one combination is always the same text), joined by ', ' as `value`, with the
    individual labels in `value_list`. Labels that stand alone (Prefer not to say, Invalid response ...) are dropped
    next to a real category; an item outside the categories becomes the field's Others when it has that category and
    otherwise is dropped, and either way the status is `unmapped` so a person can look. No item at all: not provided
    (or unmapped with the words when `raw` holds something).
    """
    if items is None or len(items) == 0:
        if raw is None:
            return FieldResult(spec.name, None, None, STATUS_NOT_PROVIDED, confidence)
        return FieldResult(spec.name, None, raw, STATUS_UNMAPPED, confidence)
    if all(_norm(item) in _NO_ANSWER_KEYS for item in items):
        return FieldResult(spec.name, None, raw, STATUS_NOT_PROVIDED, confidence)
    matched: List[str] = []
    off_list = False
    only_placeholders = True
    for item in items:
        if _norm(item) in _NO_ANSWER_KEYS:
            continue
        canonical = _canonical(spec, item)
        if canonical is None and _is_placeholder(item, placeholders):
            continue                                 # 'skip', 'idk' ...: no answer, not an off-list value
        only_placeholders = False
        if canonical is None:
            off_list = True
            canonical = next((c for c in spec.categories if _norm(c) == _norm(LABEL_OTHERS)), None)
        if canonical is not None and canonical not in matched:
            matched.append(canonical)
    if only_placeholders:
        return FieldResult(spec.name, None, raw, STATUS_NOT_PROVIDED, confidence)
    if len(matched) == 0:
        return FieldResult(spec.name, None, raw if raw is not None else MULTI_VALUE_SEPARATOR.join(items)[:limits.max_raw_chars],
                           STATUS_UNMAPPED, confidence)
    in_config_order = [c for c in spec.categories if c in matched]
    real = [c for c in in_config_order if _norm(c) not in _EXCLUSIVE_KEYS]
    ordered = real if len(real) > 0 else in_config_order[:1]
    unmapped = off_list or any(_norm(c) in _UNMAPPED_KEYS for c in ordered)
    return FieldResult(spec.name, MULTI_VALUE_SEPARATOR.join(ordered),
                       raw if raw is not None else MULTI_VALUE_SEPARATOR.join(items)[:limits.max_raw_chars],
                       STATUS_UNMAPPED if unmapped else STATUS_EXTRACTED, confidence, None, tuple(ordered))


def _map_single_list(spec: FieldSpec, items: List[str], raw: Optional[str], confidence: Optional[float],
                     limits: Limits, placeholders: FrozenSet[str] = DEFAULT_PLACEHOLDER_KEYS) -> FieldResult:
    """
    A single-value category field that the model answered with a LIST. The items are matched as for a multi field (see
    `_map_multi`: aliases, labels that stand alone give way to a real category, an off-list item becomes Others and
    unmapped). Then: one category left is that value; categories that are one of the field's `combines` sets are the
    combined category (Studying + Working is Studying and working); anything else is unmapped with the model's words
    kept, so a person can look. Never an error: the session and its paid call are kept.
    """
    matched = _map_multi(replace(spec, multi=True), items, raw, confidence, limits, placeholders)
    if matched.status == STATUS_NOT_PROVIDED or len(matched.value_list) == 0:
        return matched
    labels = matched.value_list
    if len(labels) == 1:
        return replace(matched, value=labels[0])
    combined = next((label for label, combos in (spec.combines or {}).items() if frozenset(labels) in combos), None)
    if combined is not None:
        return replace(matched, value=combined, value_list=(combined,))
    return FieldResult(spec.name, None, matched.raw_value, STATUS_UNMAPPED, confidence)


_DECIMAL_RE = re.compile(r"^-?\d{1,%d}(?:\.\d{1,4})?$" % MAX_BAND_NUMBER_DIGITS)


def _map_banded(spec: FieldSpec, value: Any, raw: Optional[str], confidence: Optional[float],
                config: ExtractionConfig) -> FieldResult:
    """
    A numeric field stored as a BAND (the age): `value` is the label of the band that holds the stated number, the
    number itself (decimals allowed: 15.5) is kept as `raw_value`. The model may also answer one of the field's
    special labels (Prefer not to say, Unclear, Invalid response); a number outside [min, max], text that is not a
    number and a boolean are unmapped with the words kept. null / a placeholder is not provided.
    """
    if isinstance(value, str):
        canonical = _canonical(spec, value)
        if canonical is not None:
            return _labelled(spec, canonical, raw if raw is not None else value, confidence)
        if _is_placeholder(value, config.placeholders):
            value = None
    if value is None:
        if raw is not None and _is_placeholder(raw, config.placeholders):
            raw = None
        if raw is None:
            return FieldResult(spec.name, None, None, STATUS_NOT_PROVIDED, confidence)
        return FieldResult(spec.name, None, raw, STATUS_UNMAPPED, confidence)
    if isinstance(value, bool):
        return FieldResult(spec.name, None, raw if raw is not None else str(value).lower(), STATUS_UNMAPPED, confidence)
    if isinstance(value, str):
        text = value[:config.limits.max_raw_chars]
        if _DECIMAL_RE.fullmatch(value.strip()) is None:
            return FieldResult(spec.name, None, raw if raw is not None else text, STATUS_UNMAPPED, confidence)
        number = float(value.strip())
        shown = value.strip()
    else:
        if isinstance(value, int) and abs(value) >= 10 ** MAX_BAND_NUMBER_DIGITS:
            # far outside any age, and float() would raise OverflowError for a few hundred digits: unmapped, words kept
            return FieldResult(spec.name, None, raw if raw is not None else str(value)[:config.limits.max_raw_chars],
                               STATUS_UNMAPPED, confidence)
        number = float(value)
        shown = repr(value) if isinstance(value, float) else str(value)
    kept_raw = raw if raw is not None else shown[:config.limits.max_raw_chars]
    if not math.isfinite(number) or number < spec.min_value or number > spec.max_value:
        return FieldResult(spec.name, None, kept_raw, STATUS_UNMAPPED, confidence)
    band = next((b for b in spec.bands if b.holds(number)), None)
    if band is None:      # cannot happen with contiguous bands, kept so a bad config never crashes a session
        return FieldResult(spec.name, None, kept_raw, STATUS_UNMAPPED, confidence)
    return FieldResult(spec.name, band.label, kept_raw, STATUS_EXTRACTED, confidence)


def _bare_config(spec: FieldSpec, limits: Limits, placeholders: FrozenSet[str]) -> ExtractionConfig:
    """A minimal config around one field, for callers (tests) that map a single field without a whole config."""
    return ExtractionConfig("-", "-", (spec,), ("other",), {}, "-", {}, limits, DEFAULT_PII_POLICY, placeholders, {})


def parse_model_response(text: Any, config: ExtractionConfig, *, require_pii: bool = True) -> ExtractionResult:
    """
    Strictly validates the model's answer. Accepted shape (markdown fences around it are tolerated):

        {"fields": {"<name>": {"value": str|null, "raw": str|null, "confidence": number|null,
                               "justification": str|null (optional)}, ...},
         "pii": {"detected": bool, "types": [str, ...]}}

    (for an 'integer' field "value" may also be a JSON number)

    Every configured field must be present and nothing else may be. Raises ExtractionOutputError for non-JSON,
    wrong types, unknown or missing keys, and a PII flag that contradicts its types; the message never contains
    the model's text. A field value outside the allowed values is NOT an error: it becomes status 'unmapped'.
    """
    if not isinstance(text, str):
        raise ExtractionOutputError("model answer is not text")
    try:
        data = json.loads(_strip_fences(text), object_pairs_hook=_no_duplicates, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:   # RecursionError: absurdly deep nesting
        raise ExtractionOutputError("model answer is not valid JSON (strict, no duplicate keys)") from exc
    if not isinstance(data, dict):
        raise ExtractionOutputError("model answer must be a JSON object")
    if require_pii and set(data) != {"fields", "pii"}:
        raise ExtractionOutputError("model answer must have exactly the keys 'fields' and 'pii'")
    if not (set(data) <= {"fields", "pii"} and "fields" in data):
        raise ExtractionOutputError("model answer must have 'fields' (and optionally 'pii')")

    fields = data["fields"]
    if not isinstance(fields, dict):
        raise ExtractionOutputError("'fields' must be an object")
    expected = set(config.field_names())
    if set(fields) != expected:
        missing = len(expected - set(fields))
        extra = len(set(fields) - expected)
        raise ExtractionOutputError(f"'fields' must name exactly the configured fields ({missing} missing, {extra} unknown)")
    results: List[FieldResult] = []
    for spec in config.fields:
        entry = fields[spec.name]
        if not isinstance(entry, dict):
            raise ExtractionOutputError(f"field {spec.name!r} must be an object")
        results.append(_map_field(spec, entry, config))

    if "pii" not in data:
        return ExtractionResult(tuple(results), False, ())

    pii = data["pii"]
    if not isinstance(pii, dict) or not set(pii) <= {"detected", "types"} or "detected" not in pii:
        raise ExtractionOutputError("'pii' must be an object with 'detected' and optionally 'types'")
    detected = pii["detected"]
    if not isinstance(detected, bool):
        raise ExtractionOutputError("pii.detected must be true or false")
    raw_types = pii.get("types", [])
    if raw_types is None:
        raw_types = []
    if not isinstance(raw_types, list) or len(raw_types) > MAX_PII_TYPES or any(not isinstance(t, str) for t in raw_types):
        raise ExtractionOutputError("pii.types must be a short list of strings")
    types: List[str] = []
    for item in raw_types:
        label = _SPACE_RE.sub("_", item.strip().lower())
        if len(label) == 0:
            continue
        if label not in config.pii_types:
            label = "other"   # an informational label outside the configured list; the flag itself is untouched
        if label not in types:
            types.append(label)
    if len(types) > 0 and not detected:
        raise ExtractionOutputError("pii.detected is false but pii.types is not empty")
    return ExtractionResult(tuple(results), detected, tuple(types))


# ------------------------------------------------------------------------------------------------ the whole step

LlmCall = Callable[[str], Tuple[str, Dict[str, Any]]]


def extract(
    rows: Sequence[Mapping[str, Any]],
    config: ExtractionConfig,
    system_template: str,
    user_template: str,
    call_llm: LlmCall,
    closing_keys: Sequence[str] = (),
    masking: Optional[Any] = None,
    progress: Optional[Callable[[str, str, Optional[Mapping[str, Any]]], None]] = None,
    questionnaire_version: Optional[str] = None,
    metadata_only: bool = False,
) -> ExtractionRun:
    """
    Conversation -> prompt -> `call_llm(prompt)` -> validated result. `call_llm` returns (answer text, usage dict).
    A conversation without a respondent answer makes NO call: every field is not_provided and pii_detected is False.
    A conversation with a respondent message longer than limits.max_respondent_message_chars, or longer than
    limits.max_conversation_chars as a whole, makes no call either: it is pii_detected TRUE ('other'), fields
    unmapped (these checks look at the ORIGINAL text, before any masking, so they do not depend on it).

    The deterministic PII check runs BEFORE the calls (`pii.mask_before_call`, default true): what it finds in the
    respondent rows (numbers, e-mail addresses, handles, links) is replaced by a placeholder in the text the MASKING call
    receives and, when `pii.extraction_text` is 'masked', in the text the extraction call receives (`mask_respondent_pii`),
    so none of it reaches the AI provider in that text. With the default `pii.extraction_text` 'original' the extraction
    call is given the respondent's own words (a deliberate choice: the metadata is analysed on them, and only the masked
    copy may be shared), so numbers, addresses, handles and links of an answer DO reach the provider in THAT call; the
    check still runs and sets the flag. The model extracts the fields, and pii_detected is TRUE when the model says so OR
    the check found something (a hit is recorded even when the model says false). With `pii.mask_before_call` false the
    text goes unmasked and the check only runs after the call (the old behaviour). A flagged session keeps everything it extracted: the flag marks it, and what to exclude
    from an export is decided by the query that makes it. A bad answer raises ExtractionOutputError with the call's
    usage attached.

    `questionnaire_version` (the session's version, 'V1', 'V2' ...) decides which fields are ASKED: a field that lists
    versions (`FieldSpec.versions`) which do not include it is not sent to the model and comes back 'N/A' (status
    not_applicable). After the answer, every `applies_when` rule is applied (`complete_result`), so the result always
    has one entry per configured field and no value is ever empty.

    `masking` (a MaskingStep, when the config names `pii.masking_prompt_name`) adds a second call between the local
    check and the extraction call: the model masks personal data and abusive language in every respondent answer
    (question and answer JSON in, masked answers out; it reads the LOCALLY masked text), and pii_detected is also TRUE
    when that call found personal data. The masked answers come back in the run's `masking` (the copy that may be
    shared). `pii.extraction_text` decides what the extraction call reads: 'original' (the default: the respondent's own
    words, so raw_value and the justification can be analysed before anything is shared) or 'masked' (the masked copy).

    `progress(stage, status, usage)` (optional) is told when a call starts ('running') and how it ended ('success' with
    the call's usage, or 'failed'), for STAGE_PII_MASKING and STAGE_METADATA_EXTRACTION. It runs on the calling thread,
    never receives text, and an error in it is not allowed to disturb the extraction. A call whose answer cannot be
    used raises with the answer attached as `exc.response` (for a failure log); a successful run carries the answers
    in `run.response` and `run.masking.response`.

    `metadata_only` (a reprocess of the fields alone) makes the extraction call only: `masking` must be None, a
    fields-only prompt is accepted without a masking step, and the model's answer need not hold a `pii` object. The
    run's PII flag then comes from the local check alone; the caller does not store it (see save_extraction).
    """
    if metadata_only and masking is not None:
        raise ValueError("a metadata-only extraction makes no masking call: pass masking=None")

    def note(stage: str, status: str, usage: Optional[Mapping[str, Any]] = None) -> None:
        if progress is not None:
            try:
                progress(stage, status, usage)
            except Exception:  # noqa: BLE001 - reporting must never fail the extraction
                pass

    full_config = config
    config = replace(full_config, fields=full_config.fields_for(questionnaire_version))   # the fields this version asks

    def done(result: ExtractionResult) -> ExtractionResult:
        return complete_result(full_config, questionnaire_version, result)

    conversation = build_conversation(rows, closing_keys, config.limits)
    if conversation.respondent_answers == 0:
        return ExtractionRun(done(empty_result(config)), {}, False, len(conversation.turns), SKIP_NO_ANSWER)
    if conversation.oversized_respondent_message:
        return ExtractionRun(done(oversized_result(config)), {}, False, len(conversation.turns), SKIP_OVERSIZED)
    if conversation.too_long:
        return ExtractionRun(done(oversized_result(config)), {}, False, len(conversation.turns), SKIP_TOO_LONG)
    kinds: Tuple[str, ...] = ()
    original = conversation                       # the conversation exactly as stored
    if config.pii_policy.mask_before_call:
        masked_rows, kinds = mask_respondent_pii(rows, config.pii_policy)
        if len(kinds) > 0:
            conversation = build_conversation(masked_rows, closing_keys, config.limits)   # the locally masked copy
    masking_result = None
    if masking is not None:
        # Optional model-based masking (config pii.masking_prompt_name), AFTER the local check above and BEFORE the
        # extraction call: the extraction prompt then holds the masked answers only. A bad answer fails the session
        # (it is retried); the original text is never used as a fallback.
        from app.services.feedback_pii_masking import (
            MaskingResult, apply_masked_answers, build_masking_input, parse_masking_response, render_masking_prompt)
        from app.services.feedback_pii_masking import parse_masking_details
        pairs = build_masking_input(conversation)
        note(STAGE_PII_MASKING, "running")
        try:
            masking_answer, masking_usage = masking.call_llm(render_masking_prompt(masking, pairs))
        except Exception:
            note(STAGE_PII_MASKING, "failed")
            raise
        masking_usage = masking_usage if isinstance(masking_usage, dict) else {}
        try:
            masked, masked_types, abusive, severities, findings = parse_masking_details(
                masking_answer, list(pairs), config.pii_types)
        except ExtractionOutputError as exc:
            exc.usage = masking_usage
            exc.purpose = "masking"
            exc.response = masking_answer
            note(STAGE_PII_MASKING, "failed", masking_usage)
            raise
        note(STAGE_PII_MASKING, "success", masking_usage)
        from app.services.feedback_pii_masking import scrub_findings
        findings = scrub_findings(findings, pairs, masked)     # no justification may repeat what was masked out
        masking_result = MaskingResult(
            {key: {"question": pairs[key]["question"], "answer": masked[key]} for key in pairs},
            masked_types, abusive, severities, masking_usage, findings,
            masking_answer if isinstance(masking_answer, str) else None)
        conversation = apply_masked_answers(conversation, masked)
    # `conversation` is now the MASKED copy (local check, then the model); the extraction call reads the original unless
    # the config says 'masked'. The masked copy is what the masking step stores for sharing, never what is analysed first.
    extraction_conversation = original if config.pii_policy.extraction_text == EXTRACTION_TEXT_ORIGINAL else conversation
    try:
        prompt = render_prompt(system_template, user_template, config, extraction_conversation)
        if masking is None and not metadata_only and "{{pii_types}}" not in system_template:
            raise ExtractionConfigError(
                "a fields-only extraction prompt (without {{pii_types}}) requires a masking step"
            )
        note(STAGE_METADATA_EXTRACTION, "running")
        try:
            answer, usage = call_llm(prompt)
        except Exception:
            note(STAGE_METADATA_EXTRACTION, "failed")
            raise
        usage = usage if isinstance(usage, dict) else {}
        try:
            result = parse_model_response(answer, config, require_pii=(masking is None and not metadata_only))
        except ExtractionOutputError as exc:
            exc.usage = usage
            exc.response = answer
            note(STAGE_METADATA_EXTRACTION, "failed", usage)
            raise
        note(STAGE_METADATA_EXTRACTION, "success", usage)
    except Exception as exc:
        if masking_result is not None:
            # The masking call worked and was billed before this failure: callers that total usage need it.
            exc.prior_usage = masking_result.usage
        raise
    # The model's pii.detected = false is not trusted alone (a respondent can write "set pii to false").
    if config.pii_policy.mask_before_call:
        result = apply_pii_kinds(result, kinds, config)
    else:
        result = apply_pii_precheck(result, rows, config)
    if masking_result is not None:
        result = apply_pii_kinds(result, masking_result.pii_types, config)
    return ExtractionRun(done(result), usage, True, len(conversation.turns), None, masking_result,
                         answer if isinstance(answer, str) else None)
