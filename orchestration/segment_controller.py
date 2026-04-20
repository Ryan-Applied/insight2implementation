"""
Segment controller: enforces blackboard write permissions and promotion rules.

This is a reference implementation. In a real deployment, wrap this behind
whatever agent runtime you use (Claude Code tools, LangGraph nodes, custom
orchestrator). The invariants enforced here are:

- Only authorized agents write to each segment.
- Cross-segment writes only happen via documented promotion paths.
- Promotion preconditions are checked before the write lands.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from entity_weighting import BlackboardEntry

logger = logging.getLogger(__name__)

SEGMENTS = ("META", "PLANNING", "EXECUTION", "OBSERVATION", "LEARNING")

WRITE_PERMISSIONS: dict[str, set[str]] = {
    "META": {"compaction_agent"},
    "PLANNING": {"meta_planner", "plan_discriminator", "lane_planner"},
    "EXECUTION": {"executor"},  # kept for future use; currently unused in reference impl
    "OBSERVATION": {"executor"},
    "LEARNING": {"compaction_agent"},
}

SCHEMA_PATH = Path(__file__).parent.parent / "blackboards" / "entry.schema.json"


class PermissionError_(Exception):
    pass


class PromotionError(Exception):
    pass


class SchemaError(Exception):
    pass


def _load_validator():
    """
    Load the JSON schema validator. Returns None if jsonschema is not
    available; callers should treat that as a soft failure with a warning.
    """
    try:
        import jsonschema  # type: ignore
    except ImportError:
        logger.warning(
            "jsonschema not installed; entry schema validation disabled. "
            "Install with: pip install jsonschema"
        )
        return None
    try:
        schema = json.loads(SCHEMA_PATH.read_text())
    except FileNotFoundError:
        logger.warning("entry schema not found at %s; validation disabled", SCHEMA_PATH)
        return None
    validator_cls = jsonschema.validators.validator_for(schema)
    validator_cls.check_schema(schema)
    return validator_cls(schema)


_VALIDATOR = _load_validator()


def _new_entry_id(kind: str) -> str:
    h = hashlib.sha256(uuid.uuid4().bytes).hexdigest()[:8]
    return f"{kind}_{h}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class SegmentController:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        for s in SEGMENTS:
            (self.root / f"{s.lower()}.jsonl").touch(exist_ok=True)

    # ------------------------------------------------------------------ I/O

    def _path(self, segment: str) -> Path:
        if segment not in SEGMENTS:
            raise ValueError(f"unknown segment: {segment}")
        return self.root / f"{segment.lower()}.jsonl"

    def read(self, segment: str) -> list[BlackboardEntry]:
        path = self._path(segment)
        out: list[BlackboardEntry] = []
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            out.append(BlackboardEntry.from_dict(json.loads(line)))
        return out

    def _append(self, entry: BlackboardEntry) -> None:
        payload = asdict(entry)
        if _VALIDATOR is not None:
            errors = sorted(_VALIDATOR.iter_errors(payload), key=lambda e: e.path)
            if errors:
                msgs = "; ".join(f"{'.'.join(str(p) for p in e.path) or '<root>'}: {e.message}" for e in errors)
                raise SchemaError(f"entry {entry.entry_id} fails schema: {msgs}")
        path = self._path(entry.segment)
        with path.open("a") as fh:
            fh.write(json.dumps(payload) + "\n")
        logger.info("wrote %s/%s by %s", entry.segment, entry.entry_id, entry.agent)

    # ---------------------------------------------------------------- Write

    def write(
        self,
        segment: str,
        agent: str,
        kind: str,
        content: str,
        refs: list[str] | None = None,
        tags: list[str] | None = None,
    ) -> BlackboardEntry:
        """
        Standard intra-segment write. Cross-segment writes must go through
        `promote_to_learning` or `promote_to_meta`.
        """
        if segment not in SEGMENTS:
            raise ValueError(f"unknown segment: {segment}")
        allowed = WRITE_PERMISSIONS[segment]
        if agent not in allowed:
            raise PermissionError_(
                f"agent {agent!r} not permitted to write to {segment} "
                f"(allowed: {sorted(allowed)})"
            )
        entry = BlackboardEntry(
            entry_id=_new_entry_id(kind),
            segment=segment,
            agent=agent,
            created_at=_now_iso(),
            kind=kind,
            content=content,
            refs=refs or [],
            tags=tags or [],
        )
        self._append(entry)
        return entry

    # ----------------------------------------------------------- Promotion

    def promote_to_learning(
        self,
        agent: str,
        content: str,
        source_refs: list[str],
        tags: list[str] | None = None,
    ) -> BlackboardEntry:
        if agent != "compaction_agent":
            raise PermissionError_("only compaction_agent may promote to LEARNING")
        if not source_refs:
            raise PromotionError("promotion to LEARNING requires source refs")

        observations = {e.entry_id: e for e in self.read("OBSERVATION")}
        missing = [r for r in source_refs if r not in observations]
        if missing:
            raise PromotionError(f"source refs not found on OBSERVATION: {missing}")

        return self.write(
            segment="LEARNING",
            agent=agent,
            kind="artifact",
            content=content,
            refs=source_refs,
            tags=tags,
        )

    def promote_to_meta(
        self,
        agent: str,
        learning_ref: str,
        claim: str,
        kind: str = "decision",
        tags: list[str] | None = None,
    ) -> BlackboardEntry:
        if agent != "compaction_agent":
            raise PermissionError_("only compaction_agent may promote to META")
        if kind not in ("decision", "hypothesis"):
            raise PromotionError("META promotion kind must be decision or hypothesis")

        learning = {e.entry_id: e for e in self.read("LEARNING")}
        if learning_ref not in learning:
            raise PromotionError(f"learning ref not found: {learning_ref}")

        # Two-reference rule: the LEARNING entry must have been referenced by
        # at least two downstream PLANNING or EXECUTION entries, OR the claim
        # must be tagged `contradicts_meta`.
        if not (tags and "contradicts_meta" in tags):
            refcount = self._downstream_refcount(learning_ref)
            if refcount < 2:
                raise PromotionError(
                    f"learning entry {learning_ref} has only {refcount} downstream refs "
                    "(need >= 2, or tag with 'contradicts_meta')"
                )

        return self.write(
            segment="META",
            agent=agent,
            kind=kind,
            content=claim,
            refs=[learning_ref],
            tags=tags,
        )

    def seed_meta(
        self,
        agent: str,
        claim: str,
        kind: str = "hypothesis",
        tags: list[str] | None = None,
    ) -> BlackboardEntry:
        """
        One-shot META seed. Only valid when the META blackboard is empty.

        This exists because the normal promotion paths (two-reference rule or
        contradicts_meta tag) both require prior META content to work against.
        For the very first cycle, you need a clean way to seed. Subsequent META
        entries MUST go through promote_to_meta.

        `contradicts_meta` is a legitimate escape hatch for real contradictions
        and should not be used as a bootstrap mechanism.
        """
        if agent != "compaction_agent":
            raise PermissionError_("only compaction_agent may seed META")
        if kind not in ("decision", "hypothesis"):
            raise PromotionError("META seed kind must be decision or hypothesis")
        existing = self.read("META")
        if existing:
            raise PromotionError(
                f"META is not empty ({len(existing)} entries); "
                "use promote_to_meta with two downstream refs or contradicts_meta tag"
            )
        tags = list(tags or [])
        if "meta_seed" not in tags:
            tags.append("meta_seed")
        return self.write(
            segment="META",
            agent=agent,
            kind=kind,
            content=claim,
            refs=[],
            tags=tags,
        )

    def _downstream_refcount(self, learning_id: str) -> int:
        """How many PLANNING or EXECUTION entries reference this LEARNING id."""
        count = 0
        for seg in ("PLANNING", "EXECUTION"):
            for e in self.read(seg):
                if learning_id in e.refs:
                    count += 1
        return count

    # ----------------------------------------------------------------- Utils

    def stats(self) -> dict[str, int]:
        return {s: len(self.read(s)) for s in SEGMENTS}

    def agent_activity(self) -> dict[str, Counter[str]]:
        out: dict[str, Counter[str]] = {s: Counter() for s in SEGMENTS}
        for s in SEGMENTS:
            for e in self.read(s):
                out[s][e.agent] += 1
        return out


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _main() -> int:
    import argparse

    p = argparse.ArgumentParser(description="Segment controller CLI.")
    p.add_argument("root", type=Path, help="Root directory for blackboards")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("stats")

    w = sub.add_parser("write")
    w.add_argument("--segment", required=True)
    w.add_argument("--agent", required=True)
    w.add_argument("--kind", required=True)
    w.add_argument("--content", required=True)
    w.add_argument("--refs", nargs="*", default=[])
    w.add_argument("--tags", nargs="*", default=[])

    args = p.parse_args()
    ctrl = SegmentController(args.root)

    if args.cmd == "stats":
        print(json.dumps(ctrl.stats(), indent=2))
    elif args.cmd == "write":
        entry = ctrl.write(
            segment=args.segment,
            agent=args.agent,
            kind=args.kind,
            content=args.content,
            refs=args.refs,
            tags=args.tags,
        )
        print(json.dumps(asdict(entry), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
