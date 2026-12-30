"""Tests for the CLIs of the termination work: migrate-scripts/backfill_termination_detection.py and tools/run_feedback_extraction.py."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, _ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


backfill = _load("backfill_termination_detection_cli", "migrate-scripts/backfill_termination_detection.py")
run_tool = _load("run_feedback_extraction_termination_cli", "tools/run_feedback_extraction.py")


def _parse(*argv: str):
    import argparse
    import sys
    from unittest import mock

    with mock.patch.object(sys, "argv", ["backfill", "--tenant-code", "mitra", *argv]):
        captured = {}

        async def fake_run(args):
            captured["args"] = args
            return 0

        with mock.patch.object(backfill, "run_termination_backfill", fake_run):
            assert backfill.main() == 0
    return captured["args"]


def test_backfill_submission_ids_keep_their_commas():
    args = _parse("--submission-ids", "11,189", "--submission-ids", " 12,221 ", "--submission-id", "11,189")
    assert backfill.parse_submission_ids(args.submission_ids) == ["11,189", "12,221"]     # whole ids, duplicates dropped


def test_backfill_without_ids_selects_every_session():
    assert backfill.parse_submission_ids(_parse().submission_ids) is None


def test_backfill_refuses_an_empty_id():
    with pytest.raises(SystemExit):
        _parse("--submission-id", "  ")


def test_backfill_text_describes_the_status_dependent_gate():
    assert "<= 18" not in backfill.__doc__ and "<= 18" not in backfill.fetch_first_gate_submissions.__doc__
    assert "COMPLETED" in backfill.fetch_first_gate_submissions.__doc__


def _outcome(stages, detected=True):
    return SimpleNamespace(run=None, detected_termination=detected, stages=stages)


def test_terminated_session_counts_its_billed_masking_call():
    agg = run_tool._new_aggregates("Youth_Voice", dry_run=True)
    stages = [{"name": "pii_masking", "status": "success", "prompt_tokens": 123, "completion_tokens": 7},
              {"name": "termination_detection", "status": "success"},
              {"name": "metadata_extraction", "status": "skipped", "reason": "detected_termination"}]
    run_tool._add_outcome(agg, _outcome(stages), 5, {})
    assert agg["submissions"]["terminated"] == 1 and agg["submissions"]["processed"] == 1
    assert agg["submissions"]["llm_calls"] == 1
    assert agg["tokens"] == {"prompt": 123, "completion": 7}


def test_a_session_without_a_billed_call_counts_none():
    agg = run_tool._new_aggregates("Youth_Voice", dry_run=True)
    run_tool._add_outcome(agg, _outcome([{"name": "pii_masking", "status": "failed"}], detected=False), 5, {})
    assert agg["submissions"]["llm_calls"] == 0 and agg["tokens"] == {"prompt": 0, "completion": 0}
