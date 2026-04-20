"""Tests for SegmentController permission and promotion invariants."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "orchestration"))

from segment_controller import (  # noqa: E402
    PermissionError_,
    PromotionError,
    SegmentController,
)


@pytest.fixture
def ctrl(tmp_path: Path) -> SegmentController:
    return SegmentController(tmp_path)


def test_executor_cannot_write_to_meta(ctrl: SegmentController):
    with pytest.raises(PermissionError_):
        ctrl.write("META", "executor", "decision", "sneaky")


def test_meta_planner_cannot_write_to_meta(ctrl: SegmentController):
    with pytest.raises(PermissionError_):
        ctrl.write("META", "meta_planner", "hypothesis", "not allowed")


def test_only_compaction_agent_writes_learning(ctrl: SegmentController):
    obs = ctrl.write("OBSERVATION", "executor", "observation", "CVE-2024-12345 found")
    with pytest.raises(PermissionError_):
        ctrl.promote_to_learning("meta_planner", "compacted content", source_refs=[obs.entry_id])


def test_promotion_to_learning_requires_source_refs(ctrl: SegmentController):
    with pytest.raises(PromotionError):
        ctrl.promote_to_learning("compaction_agent", "compacted", source_refs=[])


def test_promotion_rejects_missing_source_refs(ctrl: SegmentController):
    with pytest.raises(PromotionError, match="source refs not found"):
        ctrl.promote_to_learning("compaction_agent", "compacted", source_refs=["ghost_entry"])


def test_meta_promotion_requires_two_refs_or_contradicts_tag(ctrl: SegmentController):
    obs = ctrl.write("OBSERVATION", "executor", "observation", "CVE-2024-12345 found")
    learn = ctrl.promote_to_learning("compaction_agent", "CVE pattern learned",
                                     source_refs=[obs.entry_id])
    # No downstream refs -> should fail without contradicts_meta
    with pytest.raises(PromotionError, match="downstream refs"):
        ctrl.promote_to_meta("compaction_agent", learn.entry_id, "claim")


def test_meta_promotion_allowed_with_contradicts_tag(ctrl: SegmentController):
    obs = ctrl.write("OBSERVATION", "executor", "observation", "evidence")
    learn = ctrl.promote_to_learning("compaction_agent", "learning",
                                     source_refs=[obs.entry_id])
    meta = ctrl.promote_to_meta("compaction_agent", learn.entry_id,
                                "contradicts existing assumption",
                                tags=["contradicts_meta"])
    assert meta.segment == "META"


def test_meta_promotion_allowed_with_two_downstream_refs(ctrl: SegmentController):
    obs = ctrl.write("OBSERVATION", "executor", "observation", "evidence")
    learn = ctrl.promote_to_learning("compaction_agent", "learning",
                                     source_refs=[obs.entry_id])
    # Two PLANNING entries reference the LEARNING entry
    ctrl.write("PLANNING", "lane_planner", "decision", "plan A uses learning",
               refs=[learn.entry_id])
    ctrl.write("PLANNING", "lane_planner", "decision", "plan B uses learning",
               refs=[learn.entry_id])
    meta = ctrl.promote_to_meta("compaction_agent", learn.entry_id, "distilled claim")
    assert meta.segment == "META"


def test_meta_promotion_kind_must_be_decision_or_hypothesis(ctrl: SegmentController):
    obs = ctrl.write("OBSERVATION", "executor", "observation", "evidence")
    learn = ctrl.promote_to_learning("compaction_agent", "learning",
                                     source_refs=[obs.entry_id])
    with pytest.raises(PromotionError, match="kind must be"):
        ctrl.promote_to_meta("compaction_agent", learn.entry_id, "claim",
                             kind="note", tags=["contradicts_meta"])


def test_stats_tracks_all_segments(ctrl: SegmentController):
    ctrl.write("OBSERVATION", "executor", "observation", "a")
    ctrl.write("OBSERVATION", "executor", "observation", "b")
    ctrl.write("PLANNING", "meta_planner", "hypothesis", "c")
    stats = ctrl.stats()
    assert stats["OBSERVATION"] == 2
    assert stats["PLANNING"] == 1
    assert stats["META"] == 0


def test_seed_meta_works_when_empty(ctrl: SegmentController):
    seeded = ctrl.seed_meta("compaction_agent", "initial hypothesis")
    assert seeded.segment == "META"
    assert "meta_seed" in seeded.tags
    assert ctrl.stats()["META"] == 1


def test_seed_meta_rejects_when_meta_nonempty(ctrl: SegmentController):
    ctrl.seed_meta("compaction_agent", "first")
    with pytest.raises(PromotionError, match="META is not empty"):
        ctrl.seed_meta("compaction_agent", "second")


def test_seed_meta_rejects_wrong_agent(ctrl: SegmentController):
    with pytest.raises(PermissionError_):
        ctrl.seed_meta("meta_planner", "sneaky seed")


def test_seed_meta_rejects_invalid_kind(ctrl: SegmentController):
    with pytest.raises(PromotionError, match="kind must be"):
        ctrl.seed_meta("compaction_agent", "claim", kind="note")


# -----------------------------------------------------------------------------
# Schema validation on write
# -----------------------------------------------------------------------------


def test_schema_rejects_unknown_kind(ctrl: SegmentController):
    """
    'thought' is not in the kind enum. Writes should fail at schema validation,
    not silently land on disk and break the ranker downstream.
    """
    from segment_controller import SchemaError
    with pytest.raises(SchemaError, match="kind"):
        ctrl.write("OBSERVATION", "executor", "thought", "not a valid kind")


def test_schema_rejects_unknown_segment_via_bad_write(ctrl: SegmentController):
    # Caught at segment-path lookup before even reaching schema, but prove it
    with pytest.raises(ValueError, match="unknown segment"):
        ctrl.write("SECRET", "executor", "observation", "nope")


def test_schema_rejects_empty_content(ctrl: SegmentController):
    from segment_controller import SchemaError
    with pytest.raises(SchemaError, match="content"):
        ctrl.write("OBSERVATION", "executor", "observation", "")


def test_schema_accepts_valid_entry(ctrl: SegmentController):
    # Sanity: no false positives on the happy path
    entry = ctrl.write("OBSERVATION", "executor", "observation",
                       "CVE-2024-12345 present on target")
    assert entry.entry_id.startswith("observation_")
