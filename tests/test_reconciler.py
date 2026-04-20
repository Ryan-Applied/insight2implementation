"""Tests for compaction_reconciler."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

from compaction_reconciler import (  # noqa: E402
    CompactionItem,
    CompactionPlan,
    reconcile,
)
from entity_weighting import BlackboardEntry  # noqa: E402


def _entry(eid, content, kind="observation", refs=None, created_at="2026-04-19T10:00:00Z"):
    return BlackboardEntry(
        entry_id=eid,
        segment="OBSERVATION",
        agent="executor",
        created_at=created_at,
        kind=kind,
        content=content,
        refs=list(refs or []),
    )


def test_rejects_unjustified_top_k_drop():
    entries = [
        _entry("dec", "Decision: pivot to CVE-2024-12345", kind="decision"),
        _entry("note", "just a thought, maybe"),
    ]
    plan = CompactionPlan(
        plan_id="p1",
        segment="OBSERVATION",
        created_at="2026-04-19T11:00:00Z",
        summary="drop everything",
        items=[
            CompactionItem(entry_id="dec", action="drop"),  # unjustified top-K drop
            CompactionItem(entry_id="note", action="drop", justification="ephemeral"),
        ],
    )
    result = reconcile(entries, plan, top_k=1, strict=True)
    assert not result.accepted
    assert "dec" in result.unjustified_drops


def test_accepts_justified_top_k_drop():
    entries = [
        _entry("dec", "Decision: pivot to CVE-2024-12345", kind="decision"),
        _entry("note", "just a thought"),
    ]
    plan = CompactionPlan(
        plan_id="p2",
        segment="OBSERVATION",
        created_at="2026-04-19T11:00:00Z",
        summary="drop with justification",
        items=[
            CompactionItem(entry_id="dec", action="drop",
                           justification="Superseded by LEARNING entry learn_abc"),
            CompactionItem(entry_id="note", action="drop", justification="ephemeral"),
        ],
    )
    result = reconcile(entries, plan, top_k=1, strict=True)
    assert result.accepted


def test_merge_target_must_exist():
    entries = [_entry("a", "CVE-2024-12345 observation", kind="decision")]
    plan = CompactionPlan(
        plan_id="p3",
        segment="OBSERVATION",
        created_at="2026-04-19T11:00:00Z",
        summary="merge to missing target",
        items=[
            CompactionItem(entry_id="a", action="merge", merge_target="does_not_exist",
                           justification="consolidate"),
        ],
    )
    result = reconcile(entries, plan, top_k=1, strict=True)
    assert not result.accepted


def test_silent_preserves_flagged_but_accepted():
    # Low-ranked entry preserved without justification -> flagged, not rejected
    entries = [
        _entry("dec", "Decision: CVE-2024-12345", kind="decision"),
        _entry("note", "minor thing"),
    ]
    plan = CompactionPlan(
        plan_id="p4",
        segment="OBSERVATION",
        created_at="2026-04-19T11:00:00Z",
        summary="preserve decision, silent preserve note",
        items=[
            CompactionItem(entry_id="dec", action="preserve"),
            CompactionItem(entry_id="note", action="preserve"),  # silent preserve
        ],
    )
    result = reconcile(entries, plan, top_k=1, strict=True)
    assert result.accepted
    assert "note" in result.silent_preserves


def test_top_k_not_addressed_fails_strict():
    entries = [
        _entry("a", "Decision: CVE-2024-12345", kind="decision"),
        _entry("b", "Another decision with T1190", kind="decision"),
    ]
    plan = CompactionPlan(
        plan_id="p5",
        segment="OBSERVATION",
        created_at="2026-04-19T11:00:00Z",
        summary="partial plan",
        items=[CompactionItem(entry_id="a", action="preserve")],
    )
    result = reconcile(entries, plan, top_k=2, strict=True)
    assert not result.accepted


def test_non_strict_mode_accepts_with_issues():
    entries = [
        _entry("dec", "Decision: CVE-2024-12345", kind="decision"),
    ]
    plan = CompactionPlan(
        plan_id="p6",
        segment="OBSERVATION",
        created_at="2026-04-19T11:00:00Z",
        summary="drop without justification",
        items=[CompactionItem(entry_id="dec", action="drop")],
    )
    result = reconcile(entries, plan, top_k=1, strict=False)
    # Non-strict: issue recorded but accepted
    assert result.accepted
    assert "dec" in result.unjustified_drops
