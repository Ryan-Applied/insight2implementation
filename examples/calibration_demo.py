"""
Calibration example: generate a corpus of reconciliation logs with a known
bias, then run the calibration analyzer and verify it detects the signal.

The synthetic bias we inject: the agent keeps preserving 'signal'-kind entries
that are ranked low. A properly working analyzer should flag signal as a
high-lift kind and propose raising its kind_prior.
"""

from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "orchestration"))

from calibration import analyze  # noqa: E402


def _mk_blackboard(path: Path, n_logs: int = 12) -> None:
    """Write a synthetic OBSERVATION blackboard."""
    lines = []
    now = datetime.now(timezone.utc)
    # Kind distribution: many observations, few signals (signal is rare)
    for i in range(n_logs * 4):
        ts = (now - timedelta(minutes=i)).isoformat(timespec="seconds").replace("+00:00", "Z")
        lines.append(json.dumps({
            "entry_id": f"observation_{i:04d}",
            "segment": "OBSERVATION",
            "agent": "executor",
            "created_at": ts,
            "kind": "observation",
            "content": f"Routine scan observation {i}: hit 192.168.1.{i % 254 + 1}",
            "refs": [],
            "tags": [],
        }))
    # Inject a handful of 'signal' entries that are actually important
    for i in range(n_logs):
        ts = (now - timedelta(minutes=100 + i)).isoformat(timespec="seconds").replace("+00:00", "Z")
        lines.append(json.dumps({
            "entry_id": f"signal_{i:04d}",
            "segment": "OBSERVATION",
            "agent": "executor",
            "created_at": ts,
            "kind": "signal",
            "content": f"ABORT signal {i}: abort condition hit on CVE-2024-{10000 + i}",
            "refs": [],
            "tags": [],
        }))
    path.write_text("\n".join(lines) + "\n")


def _mk_logs(log_dir: Path, n_logs: int = 12) -> None:
    """Generate synthetic reconciliation logs with signal entries as silent preserves."""
    log_dir.mkdir(parents=True, exist_ok=True)
    for i in range(n_logs):
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        data = {
            "plan_id": f"compact-OBSERVATION-{i}",
            "accepted": True,
            "top_k_threshold": 5,
            "unjustified_drops": [],
            "silent_preserves": [f"signal_{i:04d}"],  # signal entries kept silently
            "ranking_digest": f"digest{i:02d}",
            "notes": [],
        }
        (log_dir / f"reconcile_plan_{i}.json").write_text(json.dumps(data))


def main() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        bb_path = root / "observation.jsonl"
        log_dir = root / "reconciliation_logs"

        _mk_blackboard(bb_path)
        _mk_logs(log_dir)

        proposal = analyze(log_dir, [bb_path], min_logs=5)
        print(json.dumps(proposal.to_dict(), indent=2))

        # Verify analyzer detected the signal
        assert proposal.kind_lift.get("signal", 0) > 1.0, \
            "analyzer failed to detect signal-kind lift"
        assert proposal.confidence in ("medium", "high"), \
            f"expected medium/high confidence with 12 logs, got {proposal.confidence}"
        print("\nanalyzer correctly detected signal-kind lift", proposal.kind_lift.get("signal"))


if __name__ == "__main__":
    main()
