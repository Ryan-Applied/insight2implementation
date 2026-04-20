"""
Deterministic entity weighting for blackboard entries.

Config-driven: entity patterns, markers, weights, and priors all live in
`config/weighting.json`. Extend that file per domain; do not hard-code here.

The compaction agent MUST call `rank_entries` before deciding what to
preserve. Final compaction plan must reconcile against this ranking; any
top-K entry dropped without justification will be rejected by the reconciler.

Design rules:
- No LLM calls in this module. Pure deterministic scoring.
- Multiple signal channels; none is allowed to dominate alone.
- Centrality uses damped PageRank over the ref graph, not just in-degree.
- Markers are segmented by language for multilingual corpora.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = Path(__file__).parent.parent / "config" / "weighting.json"

_FLAG_MAP = {
    "IGNORECASE": re.IGNORECASE,
    "MULTILINE": re.MULTILINE,
    "DOTALL": re.DOTALL,
    "UNICODE": re.UNICODE,
}


@dataclass(frozen=True)
class WeightingConfig:
    entity_patterns: tuple[tuple[str, re.Pattern[str]], ...]
    decision_markers: dict[str, tuple[str, ...]]
    ephemeral_markers: dict[str, tuple[str, ...]]
    weights: dict[str, float]
    kind_priors: dict[str, float]
    recency_half_life_hours: float
    pagerank_damping: float
    pagerank_iterations: int
    pagerank_tolerance: float

    @classmethod
    def load(cls, path: Path | None = None) -> "WeightingConfig":
        path = path or DEFAULT_CONFIG_PATH
        raw = json.loads(path.read_text())
        patterns: list[tuple[str, re.Pattern[str]]] = []
        for p in raw["entity_patterns"]:
            flags = 0
            for f in (p.get("flags") or "").split("|"):
                f = f.strip()
                if f:
                    if f not in _FLAG_MAP:
                        raise ValueError(f"unknown regex flag: {f!r}")
                    flags |= _FLAG_MAP[f]
            patterns.append((p["kind"], re.compile(p["pattern"], flags)))
        return cls(
            entity_patterns=tuple(patterns),
            decision_markers={k: tuple(v) for k, v in raw["decision_markers"].items()},
            ephemeral_markers={k: tuple(v) for k, v in raw["ephemeral_markers"].items()},
            weights=dict(raw["weights"]),
            kind_priors=dict(raw["kind_priors"]),
            recency_half_life_hours=float(raw["recency_half_life_hours"]),
            pagerank_damping=float(raw["pagerank"]["damping"]),
            pagerank_iterations=int(raw["pagerank"]["iterations"]),
            pagerank_tolerance=float(raw["pagerank"]["tolerance"]),
        )


_CONFIG: WeightingConfig | None = None


def get_config() -> WeightingConfig:
    global _CONFIG
    if _CONFIG is None:
        _CONFIG = WeightingConfig.load()
    return _CONFIG


def set_config(cfg: WeightingConfig) -> None:
    global _CONFIG
    _CONFIG = cfg


@dataclass
class Entity:
    kind: str
    value: str

    def key(self) -> str:
        return f"{self.kind}:{self.value.lower()}"


@dataclass
class BlackboardEntry:
    entry_id: str
    segment: str
    agent: str
    created_at: str
    kind: str
    content: str
    refs: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: dict) -> "BlackboardEntry":
        return cls(
            entry_id=d["entry_id"],
            segment=d["segment"],
            agent=d["agent"],
            created_at=d["created_at"],
            kind=d["kind"],
            content=d["content"],
            refs=list(d.get("refs", [])),
            tags=list(d.get("tags", [])),
        )


@dataclass
class ScoredEntry:
    entry_id: str
    score: float
    components: dict[str, float]
    entities: list[Entity]

    def to_dict(self) -> dict:
        return {
            "entry_id": self.entry_id,
            "score": round(self.score, 4),
            "components": {k: round(v, 4) for k, v in self.components.items()},
            "entities": [asdict(e) for e in self.entities],
        }


def extract_entities(text: str, cfg: WeightingConfig | None = None) -> list[Entity]:
    cfg = cfg or get_config()
    # First-match-wins over character ranges. Patterns earlier in the config
    # take priority. Collect all candidate matches, sort by (start, -length),
    # accept greedily without overlap, then deduplicate by (kind, value).
    candidates: list[tuple[int, int, str, str]] = []
    for priority, (kind, pat) in enumerate(cfg.entity_patterns):
        for m in pat.finditer(text):
            candidates.append((m.start(), m.end(), kind, m.group(0)))
            # priority captured implicitly by config order; stable sort preserves it
    # Sort by start ascending, then by length descending so longer specific
    # matches beat shorter ones at the same position. Config order breaks ties
    # because Python's sort is stable.
    candidates.sort(key=lambda t: (t[0], -(t[1] - t[0])))

    claimed: list[tuple[int, int]] = []
    seen_keys: set[str] = set()
    out: list[Entity] = []
    for start, end, kind, value in candidates:
        if any(not (end <= cs or start >= ce) for cs, ce in claimed):
            continue  # overlaps an already-claimed range
        claimed.append((start, end))
        e = Entity(kind=kind, value=value)
        if e.key() in seen_keys:
            continue
        seen_keys.add(e.key())
        out.append(e)
    return out


def _all_markers(markers_by_lang: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for lang_markers in markers_by_lang.values():
        for m in lang_markers:
            key = m.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(key)
    return tuple(out)


def _decision_density(text: str, cfg: WeightingConfig) -> float:
    lowered = text.lower()
    decision = _all_markers(cfg.decision_markers)
    ephemeral = _all_markers(cfg.ephemeral_markers)
    hits = sum(1 for m in decision if m in lowered)
    penalties = sum(1 for m in ephemeral if m in lowered)
    raw = hits - 0.5 * penalties
    return 1.0 / (1.0 + math.exp(-raw))


def _recency_weight(
    created_at: str, cfg: WeightingConfig, now: datetime | None = None
) -> float:
    now = now or datetime.now(timezone.utc)
    try:
        ts = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        logger.warning("unparseable timestamp on entry: %r", created_at)
        return 0.5
    age_hours = max(0.0, (now - ts).total_seconds() / 3600.0)
    return 0.5 ** (age_hours / cfg.recency_half_life_hours)


def _pagerank(entries: list[BlackboardEntry], cfg: WeightingConfig) -> dict[str, float]:
    """
    Damped PageRank over the ref graph.

    Conceptual edge direction: if entry A cites entry B in A.refs, B is more
    load-bearing because A depends on it. So rank flows from A to B.
    """
    ids = [e.entry_id for e in entries]
    if not ids:
        return {}

    id_set = set(ids)
    # For each node, list of nodes it sends rank TO (i.e., its refs that exist in the set)
    successors: dict[str, list[str]] = {e.entry_id: [r for r in e.refs if r in id_set] for e in entries}

    n = len(ids)
    rank = {i: 1.0 / n for i in ids}
    d = cfg.pagerank_damping
    base = (1.0 - d) / n

    for _ in range(cfg.pagerank_iterations):
        new_rank: dict[str, float] = {i: base for i in ids}
        dangling_sum = 0.0
        for node in ids:
            succ = successors[node]
            if not succ:
                dangling_sum += rank[node]
            else:
                share = rank[node] / len(succ)
                for s in succ:
                    new_rank[s] += d * share
        if dangling_sum:
            dangling_share = d * dangling_sum / n
            for i in ids:
                new_rank[i] += dangling_share

        delta = sum(abs(new_rank[i] - rank[i]) for i in ids)
        rank = new_rank
        if delta < cfg.pagerank_tolerance:
            break

    max_r = max(rank.values()) or 1.0
    return {i: rank[i] / max_r for i in ids}


def _kind_prior(kind: str, cfg: WeightingConfig) -> float:
    return cfg.kind_priors.get(kind, 0.5)


def _entity_rarity_bonus(entity_counts: Counter[str], entities: list[Entity]) -> float:
    if not entities:
        return 0.0
    total = sum(entity_counts.values()) or 1
    scores = []
    for e in entities:
        c = entity_counts.get(e.key(), 1)
        scores.append(math.log(1 + total / c))
    return min(1.0, sum(scores) / (len(scores) * math.log(1 + total)))


def rank_entries(
    entries: Iterable[BlackboardEntry],
    top_k: int | None = None,
    weights: dict[str, float] | None = None,
    cfg: WeightingConfig | None = None,
) -> list[ScoredEntry]:
    cfg = cfg or get_config()
    entries = list(entries)
    if not entries:
        return []

    w = dict(cfg.weights)
    if weights:
        w.update(weights)

    entity_counts: Counter[str] = Counter()
    per_entry_entities: dict[str, list[Entity]] = {}
    for e in entries:
        ents = extract_entities(e.content, cfg)
        per_entry_entities[e.entry_id] = ents
        for ent in ents:
            entity_counts[ent.key()] += 1

    centrality = _pagerank(entries, cfg)
    now = datetime.now(timezone.utc)

    scored: list[ScoredEntry] = []
    for e in entries:
        ents = per_entry_entities[e.entry_id]
        comps = {
            "entity_rarity": _entity_rarity_bonus(entity_counts, ents),
            "decision_density": _decision_density(e.content, cfg),
            "kind_prior": _kind_prior(e.kind, cfg),
            "recency": _recency_weight(e.created_at, cfg, now=now),
            "centrality": centrality.get(e.entry_id, 0.0),
        }
        score = sum(w.get(k, 0.0) * v for k, v in comps.items())
        scored.append(
            ScoredEntry(
                entry_id=e.entry_id,
                score=score,
                components=comps,
                entities=ents,
            )
        )

    scored.sort(key=lambda s: s.score, reverse=True)
    if top_k is not None:
        return scored[:top_k]
    return scored


def digest_ranking(ranked: list[ScoredEntry]) -> str:
    payload = json.dumps(
        [{"id": s.entry_id, "score": round(s.score, 3)} for s in ranked],
        sort_keys=True,
    ).encode()
    return hashlib.sha256(payload).hexdigest()[:16]


def _main() -> int:
    import argparse

    p = argparse.ArgumentParser(description="Rank blackboard entries deterministically.")
    p.add_argument("blackboard", type=Path, help="Path to blackboard JSONL file")
    p.add_argument("--top-k", type=int, default=20)
    p.add_argument("--config", type=Path, default=None)
    p.add_argument("--json", action="store_true")
    args = p.parse_args()

    if args.config:
        set_config(WeightingConfig.load(args.config))

    raw = [json.loads(line) for line in args.blackboard.read_text().splitlines() if line.strip()]
    entries = [BlackboardEntry.from_dict(r) for r in raw]
    ranked = rank_entries(entries, top_k=args.top_k)

    if args.json:
        print(json.dumps([s.to_dict() for s in ranked], indent=2))
    else:
        for s in ranked:
            print(f"{s.score:7.3f}  {s.entry_id}  ents={len(s.entities)}")
        print(f"\ndigest={digest_ranking(ranked)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
