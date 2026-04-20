"""Tests for entity_weighting. Run with `python -m pytest tests/ -q`."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "orchestration"))

from entity_weighting import (  # noqa: E402
    BlackboardEntry,
    WeightingConfig,
    digest_ranking,
    extract_entities,
    rank_entries,
    set_config,
)


@pytest.fixture(autouse=True)
def _reset_config():
    """Ensure each test loads the real config fresh."""
    set_config(WeightingConfig.load())
    yield
    set_config(WeightingConfig.load())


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


# -----------------------------------------------------------------------------
# Entity extraction
# -----------------------------------------------------------------------------


def test_extracts_cve_and_mitre():
    text = "Exploited CVE-2024-12345 using technique T1190 on 10.0.0.5"
    entities = extract_entities(text)
    kinds = {e.kind for e in entities}
    assert "cve" in kinds
    assert "mitre_technique" in kinds
    assert "ip_v4" in kinds


def test_deduplicates_entities():
    text = "CVE-2024-12345 is also CVE-2024-12345 and CVE-2024-12345"
    entities = extract_entities(text)
    cves = [e for e in entities if e.kind == "cve"]
    assert len(cves) == 1


def test_aws_arn_extraction():
    arn = "arn:aws:ec2:us-east-1:123456789012:instance/i-abc123"
    entities = extract_entities(f"target is {arn}")
    kinds = {e.kind for e in entities}
    assert "aws_arn" in kinds


def test_cve_does_not_also_match_jira_key():
    """
    CVE-2024-12345 would match both the cve pattern and the jira_key pattern
    (CVE is 3 uppercase letters, hyphen, 4 digits). First-match-wins on
    character ranges must prevent the overlap.
    """
    entities = extract_entities("Exploited CVE-2024-12345 on target")
    kinds = [e.kind for e in entities]
    assert "cve" in kinds
    assert "jira_key" not in kinds


def test_jira_key_still_matches_when_no_cve_overlap():
    entities = extract_entities("Tracking this in SEC-4821 for the team")
    kinds = [e.kind for e in entities]
    assert "jira_key" in kinds


def test_aws_arn_beats_aws_account_number_inside_it():
    """The ARN contains a 12-digit account number. ARN should win the range."""
    arn = "arn:aws:s3:::my-bucket"
    text = f"Access denied on {arn} for account 123456789012"
    entities = extract_entities(text)
    # The account number outside the ARN should still match separately
    kinds = [e.kind for e in entities]
    assert "aws_arn" in kinds
    assert "aws_account" in kinds  # the standalone one, not swallowed by ARN


# -----------------------------------------------------------------------------
# Ranking properties
# -----------------------------------------------------------------------------


def test_empty_returns_empty():
    assert rank_entries([]) == []


def test_decision_outranks_ephemeral_note():
    entries = [
        _entry("dec_1", "Decision: pivot to CVE-2024-12345 exploitation", kind="decision"),
        _entry("note_1", "Let me try something, maybe this works", kind="note"),
    ]
    ranked = rank_entries(entries)
    assert ranked[0].entry_id == "dec_1"
    assert ranked[-1].entry_id == "note_1"


def test_pagerank_accumulates_on_cited_entries():
    # Chain: three entries all reference entry_root
    entries = [
        _entry("root", "Root observation with CVE-2024-99999"),
        _entry("a", "Follow-up A", refs=["root"]),
        _entry("b", "Follow-up B", refs=["root"]),
        _entry("c", "Follow-up C", refs=["root"]),
    ]
    ranked = rank_entries(entries)
    by_id = {s.entry_id: s for s in ranked}
    # Root should have highest centrality
    assert by_id["root"].components["centrality"] > by_id["a"].components["centrality"]
    assert by_id["root"].components["centrality"] > by_id["b"].components["centrality"]


def test_pagerank_ignores_refs_outside_set():
    # ref to an entry that doesn't exist in the set should not crash
    entries = [
        _entry("a", "standalone entry", refs=["nonexistent_entry"]),
        _entry("b", "another standalone entry"),
    ]
    ranked = rank_entries(entries)
    assert len(ranked) == 2


def test_digest_is_stable():
    entries = [
        _entry("a", "CVE-2024-12345 decision", kind="decision"),
        _entry("b", "another observation"),
    ]
    d1 = digest_ranking(rank_entries(entries))
    d2 = digest_ranking(rank_entries(entries))
    assert d1 == d2


def test_weights_can_be_overridden():
    entries = [
        _entry("new", "recent entry", created_at="2026-04-19T10:00:00Z"),
        _entry("old", "ancient entry", created_at="2020-01-01T00:00:00Z"),
    ]
    # Default config: recency matters
    default_ranked = rank_entries(entries)
    # Override: zero out recency weight
    overridden = rank_entries(entries, weights={"recency": 0.0})
    default_spread = default_ranked[0].score - default_ranked[-1].score
    overridden_spread = overridden[0].score - overridden[-1].score
    assert overridden_spread < default_spread


# -----------------------------------------------------------------------------
# Multilingual markers
# -----------------------------------------------------------------------------


def test_additional_language_markers_are_honored(tmp_path: Path):
    cfg_data = json.loads((ROOT / "config" / "weighting.json").read_text())
    cfg_data["decision_markers"]["es"] = ["decision", "resultado", "causa raiz"]
    cfg_data["ephemeral_markers"]["es"] = ["tal vez", "quiza"]
    cfg_path = tmp_path / "weighting.json"
    cfg_path.write_text(json.dumps(cfg_data))
    set_config(WeightingConfig.load(cfg_path))

    entries = [
        _entry("es_decision", "La causa raiz fue CVE-2024-12345", kind="observation"),
        _entry("es_ephemeral", "tal vez sea relevante, quiza no", kind="observation"),
    ]
    ranked = rank_entries(entries)
    # Spanish decision markers should lift the first entry above the ephemeral one
    assert ranked[0].entry_id == "es_decision"


def test_missing_config_path_raises(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        WeightingConfig.load(tmp_path / "does_not_exist.json")


def test_malformed_config_regex_flag_raises(tmp_path: Path):
    cfg_data = json.loads((ROOT / "config" / "weighting.json").read_text())
    cfg_data["entity_patterns"].append({"kind": "bogus", "pattern": ".", "flags": "NONSENSE"})
    cfg_path = tmp_path / "weighting.json"
    cfg_path.write_text(json.dumps(cfg_data))
    with pytest.raises(ValueError, match="unknown regex flag"):
        WeightingConfig.load(cfg_path)
