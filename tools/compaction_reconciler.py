"""
Reconciler: enforces the compaction-agent contract.

The compaction agent produces a `CompactionPlan` (which entries it wants to
preserve, merge, or drop). Before that plan is applied, this reconciler diffs
it against the deterministic ranking from `entity_weighting.rank_entries`.

Contract enforced here:
- Agent has final authority.
- Agent must justify every top-K entry it drops.
- Every unjustified drop blocks the compaction from applying.
- All reconciliation decisions are logged for meta-learning.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from entity_weighting import BlackboardEntry, ScoredEntry, rank_entries

logger = logging.getLogger(__name__)

Action = Literal["preserve", "merge", "drop"]


@dataclass
class CompactionItem:
    entry_id: str
    action: Action
    # Required when action == "drop" and entry is in top-K
    # Required when action == "merge" — points at the target entry
    justification: str | None = None
    merge_target: str | None = None


@dataclass
class CompactionPlan:
    plan_id: str
    segment: str
    created_at: str
    items: list[CompactionItem]
    summary: str  # agent's one-paragraph rationale

    @classmethod
    def from_dict(cls, d: dict) -> "CompactionPlan":
        return cls(
            plan_id=d["plan_id"],
            segment=d["segment"],
            created_at=d["created_at"],
            items=[CompactionItem(**it) for it in d["items"]],
            summary=d["summary"],
        )


@dataclass
class ReconciliationResult:
    plan_id: str
    accepted: bool
    top_k_threshold: int
    unjustified_drops: list[str] = field(default_factory=list)
    silent_preserves: list[str] = field(default_factory=list)  # low-rank kept
    ranking_digest: str = ""
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def reconcile(
    entries: list[BlackboardEntry],
    plan: CompactionPlan,
    top_k: int = 20,
    strict: bool = True,
) -> ReconciliationResult:
    """
    Compare plan against deterministic ranking.

    `strict=True` rejects the plan if any top-K entry is dropped without
    justification. `strict=False` still logs violations but accepts the plan.
    """
    ranked = rank_entries(entries)
    top_ids = {s.entry_id for s in ranked[:top_k]}
    low_ids = {s.entry_id for s in ranked[top_k:]}

    from entity_weighting import digest_ranking

    result = ReconciliationResult(
        plan_id=plan.plan_id,
        accepted=True,
        top_k_threshold=top_k,
        ranking_digest=digest_ranking(ranked[:top_k]),
    )

    item_by_id = {it.entry_id: it for it in plan.items}

    # Check 1: every top-K entry dropped must carry a justification
    for tid in top_ids:
        it = item_by_id.get(tid)
        if it is None:
            result.notes.append(f"top-K entry {tid} not addressed by plan")
            if strict:
                result.accepted = False
            continue
        if it.action == "drop" and not (it.justification and it.justification.strip()):
            result.unjustified_drops.append(tid)

    # Check 2: low-rank entries preserved without comment are allowed but flagged
    for it in plan.items:
        if it.entry_id in low_ids and it.action == "preserve" and not it.justification:
            result.silent_preserves.append(it.entry_id)

    # Check 3: merge targets must exist in the plan
    for it in plan.items:
        if it.action == "merge":
            if not it.merge_target or it.merge_target not in item_by_id:
                result.notes.append(f"merge item {it.entry_id} points at missing target {it.merge_target}")
                if strict:
                    result.accepted = False

    if result.unjustified_drops and strict:
        result.accepted = False
        result.notes.append(
            f"{len(result.unjustified_drops)} unjustified top-K drops block plan"
        )

    return result


def write_reconciliation_log(result: ReconciliationResult, log_dir: Path) -> Path:
    log_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = log_dir / f"reconcile_{result.plan_id}_{ts}.json"
    path.write_text(json.dumps(result.to_dict(), indent=2))
    logger.info("reconciliation log written: %s", path)
    return path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _main() -> int:
    import argparse

    p = argparse.ArgumentParser(description="Reconcile a compaction plan against deterministic ranking.")
    p.add_argument("blackboard", type=Path)
    p.add_argument("plan", type=Path)
    p.add_argument("--top-k", type=int, default=20)
    p.add_argument("--log-dir", type=Path, default=Path("./reconciliation_logs"))
    p.add_argument("--non-strict", action="store_true")
    args = p.parse_args()

    raw = [json.loads(line) for line in args.blackboard.read_text().splitlines() if line.strip()]
    entries = [BlackboardEntry.from_dict(r) for r in raw]
    plan = CompactionPlan.from_dict(json.loads(args.plan.read_text()))

    result = reconcile(entries, plan, top_k=args.top_k, strict=not args.non_strict)
    log_path = write_reconciliation_log(result, args.log_dir)

    print(json.dumps(result.to_dict(), indent=2))
    return 0 if result.accepted else 2


if __name__ == "__main__":
    raise SystemExit(_main())
