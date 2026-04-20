"""
Calibration analyzer: consumes reconciliation logs, detects systematic
disagreements between compaction agent decisions and deterministic ranking,
proposes config adjustments.

Output is a `CalibrationProposal` — NEVER auto-applied. A human or META-layer
reviewer approves before `config/weighting.json` is updated.

Signals tracked:
- silent_preserve_rate: agent preserves low-rank entries without justification.
  High rate suggests the weighter under-values something.
- drop_disagreement_rate: agent drops top-K entries WITH justification.
  High rate on a kind/tag suggests kind_prior is too high.
- kind_lift: which kinds appear disproportionately in silent preserves.
- entity_lift: which entity kinds appear disproportionately in silent preserves.
- marker_gaps: justifications mention markers not in the current marker config.
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path

from entity_weighting import BlackboardEntry, WeightingConfig, extract_entities, get_config

logger = logging.getLogger(__name__)


@dataclass
class ReconciliationRecord:
    plan_id: str
    accepted: bool
    unjustified_drops: list[str]
    silent_preserves: list[str]
    ranking_digest: str
    notes: list[str]

    @classmethod
    def from_dict(cls, d: dict) -> "ReconciliationRecord":
        return cls(
            plan_id=d["plan_id"],
            accepted=d["accepted"],
            unjustified_drops=list(d.get("unjustified_drops", [])),
            silent_preserves=list(d.get("silent_preserves", [])),
            ranking_digest=d.get("ranking_digest", ""),
            notes=list(d.get("notes", [])),
        )


@dataclass
class CalibrationProposal:
    total_logs_analyzed: int
    total_plans: int
    acceptance_rate: float
    silent_preserve_rate: float
    unjustified_drop_rate: float
    kind_lift: dict[str, float]
    entity_kind_lift: dict[str, float]
    marker_gap_candidates: list[str]
    proposed_weight_adjustments: dict[str, float]
    proposed_kind_prior_adjustments: dict[str, float]
    confidence: str  # "low" | "medium" | "high"
    rationale: list[str]

    def to_dict(self) -> dict:
        return asdict(self)


def _load_logs(log_dir: Path) -> list[ReconciliationRecord]:
    records: list[ReconciliationRecord] = []
    for p in sorted(log_dir.glob("reconcile_*.json")):
        try:
            records.append(ReconciliationRecord.from_dict(json.loads(p.read_text())))
        except (json.JSONDecodeError, KeyError) as exc:
            logger.warning("skipping unreadable log %s: %s", p, exc)
    return records


def _load_entry_lookup(blackboard_paths: list[Path]) -> dict[str, BlackboardEntry]:
    out: dict[str, BlackboardEntry] = {}
    for p in blackboard_paths:
        if not p.exists():
            continue
        for line in p.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                e = BlackboardEntry.from_dict(json.loads(line))
            except (json.JSONDecodeError, KeyError):
                continue
            out[e.entry_id] = e
    return out


_JUSTIFICATION_NOTE_PATTERN = re.compile(r"justification:\s*(.+)", re.IGNORECASE)


def analyze(
    log_dir: Path,
    blackboard_paths: list[Path],
    cfg: WeightingConfig | None = None,
    min_logs: int = 5,
) -> CalibrationProposal:
    cfg = cfg or get_config()
    records = _load_logs(log_dir)
    entries = _load_entry_lookup(blackboard_paths)

    proposal = CalibrationProposal(
        total_logs_analyzed=len(records),
        total_plans=len(records),
        acceptance_rate=0.0,
        silent_preserve_rate=0.0,
        unjustified_drop_rate=0.0,
        kind_lift={},
        entity_kind_lift={},
        marker_gap_candidates=[],
        proposed_weight_adjustments={},
        proposed_kind_prior_adjustments={},
        confidence="low",
        rationale=[],
    )

    if not records:
        proposal.rationale.append("no reconciliation logs found")
        return proposal

    accepted = sum(1 for r in records if r.accepted)
    proposal.acceptance_rate = accepted / len(records)

    silent_ids: list[str] = []
    unjustified_ids: list[str] = []
    for r in records:
        silent_ids.extend(r.silent_preserves)
        unjustified_ids.extend(r.unjustified_drops)

    total_touched = len(silent_ids) + len(unjustified_ids) or 1
    proposal.silent_preserve_rate = len(silent_ids) / total_touched
    proposal.unjustified_drop_rate = len(unjustified_ids) / total_touched

    # Kind lift: what kinds appear in silent preserves vs. their population rate
    population_kind_counts: Counter[str] = Counter(e.kind for e in entries.values())
    silent_kind_counts: Counter[str] = Counter()
    for eid in silent_ids:
        entry = entries.get(eid)
        if entry is not None:
            silent_kind_counts[entry.kind] += 1

    total_pop = sum(population_kind_counts.values()) or 1
    total_silent = sum(silent_kind_counts.values()) or 1
    for kind, pop_count in population_kind_counts.items():
        pop_rate = pop_count / total_pop
        silent_rate = silent_kind_counts.get(kind, 0) / total_silent
        if pop_rate > 0:
            lift = silent_rate / pop_rate
            proposal.kind_lift[kind] = round(lift, 3)

    # Entity-kind lift over silent preserves
    silent_entity_counts: Counter[str] = Counter()
    pop_entity_counts: Counter[str] = Counter()
    for entry in entries.values():
        for ent in extract_entities(entry.content, cfg):
            pop_entity_counts[ent.kind] += 1
    for eid in silent_ids:
        entry = entries.get(eid)
        if entry is None:
            continue
        for ent in extract_entities(entry.content, cfg):
            silent_entity_counts[ent.kind] += 1

    total_pop_ents = sum(pop_entity_counts.values()) or 1
    total_silent_ents = sum(silent_entity_counts.values()) or 1
    for kind, pop_count in pop_entity_counts.items():
        pop_rate = pop_count / total_pop_ents
        silent_rate = silent_entity_counts.get(kind, 0) / total_silent_ents
        if pop_rate > 0:
            lift = silent_rate / pop_rate
            proposal.entity_kind_lift[kind] = round(lift, 3)

    # Marker gap detection: words that appear often in silent-preserve entries
    # but aren't in current marker sets
    from entity_weighting import _all_markers  # type: ignore

    known_markers = set(_all_markers(cfg.decision_markers)) | set(_all_markers(cfg.ephemeral_markers))
    silent_word_counts: Counter[str] = Counter()
    for eid in silent_ids:
        entry = entries.get(eid)
        if entry is None:
            continue
        words = re.findall(r"[a-z][a-z\-]{3,}", entry.content.lower())
        silent_word_counts.update(words)

    stopwords = {"this", "that", "with", "from", "have", "been", "were", "they",
                 "which", "their", "there", "what", "when", "would", "should",
                 "could", "more", "some", "than", "then", "will", "your", "into",
                 "also", "about", "because", "after", "before"}
    for word, count in silent_word_counts.most_common(40):
        if word in stopwords or word in known_markers:
            continue
        if count >= 3:
            proposal.marker_gap_candidates.append(word)
    proposal.marker_gap_candidates = proposal.marker_gap_candidates[:10]

    # Proposals
    # If entity_kind_lift is very high for a kind, we should weight entity_rarity higher
    high_lift_entities = [k for k, v in proposal.entity_kind_lift.items() if v > 1.5]
    if high_lift_entities and proposal.silent_preserve_rate > 0.15:
        current = cfg.weights.get("entity_rarity", 1.0)
        proposal.proposed_weight_adjustments["entity_rarity"] = round(current * 1.15, 3)
        proposal.rationale.append(
            f"silent preserves are entity-rich in kinds {high_lift_entities}; "
            "increase entity_rarity weight 15%"
        )

    # If a kind shows lift > 1.4 in silent preserves, bump its kind_prior
    for kind, lift in proposal.kind_lift.items():
        if lift > 1.4 and kind in cfg.kind_priors:
            current = cfg.kind_priors[kind]
            adjusted = min(1.0, round(current + 0.1, 3))
            if adjusted > current:
                proposal.proposed_kind_prior_adjustments[kind] = adjusted
                proposal.rationale.append(
                    f"kind '{kind}' appears {lift:.2f}x in silent preserves vs population; "
                    f"bump kind_prior {current} -> {adjusted}"
                )

    # If unjustified drop rate is high, the agent is struggling with the contract
    # (not a weighting problem, operational signal)
    if proposal.unjustified_drop_rate > 0.1:
        proposal.rationale.append(
            f"unjustified drop rate is {proposal.unjustified_drop_rate:.2%}; "
            "agent may be drifting from the reconciliation contract (operational, not weighting)"
        )

    # Confidence based on sample size
    if len(records) >= min_logs * 4:
        proposal.confidence = "high"
    elif len(records) >= min_logs:
        proposal.confidence = "medium"
    else:
        proposal.confidence = "low"
        proposal.rationale.append(f"only {len(records)} logs; need {min_logs} for medium confidence")

    return proposal


def _main() -> int:
    import argparse

    p = argparse.ArgumentParser(description="Analyze reconciliation logs and propose calibration adjustments.")
    p.add_argument("--log-dir", type=Path, required=True)
    p.add_argument("--blackboard", type=Path, action="append", required=True,
                   help="Path to a blackboard JSONL (repeatable)")
    p.add_argument("--config", type=Path, default=None)
    p.add_argument("--min-logs", type=int, default=5)
    args = p.parse_args()

    cfg = None
    if args.config:
        from entity_weighting import set_config
        cfg = WeightingConfig.load(args.config)
        set_config(cfg)

    proposal = analyze(args.log_dir, args.blackboard, cfg=cfg, min_logs=args.min_logs)
    print(json.dumps(proposal.to_dict(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
