"""RetryStorm command line.

    python -m retrystorm compare                       # the four built-in policies against a 30 s DB slowdown
    python -m retrystorm compare --capacity 0.2 --duration 60
    python -m retrystorm check policy.json             # your own policy (see examples/policy.json)

Exit codes for `check`: 0 = recovers within --max-recovery seconds, 1 = metastable or slow, 2 = invalid input.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .sim import Fault, SimError, compare, from_config, run_custom


def _row(r: dict) -> str:
    rec = "never (metastable)" if r["metastable"] else f"{r['recovery_s']} s"
    amp = max(r["amplification"])
    return f"  {r['label']:<32} success {r['success_pct']:>6}%   recovery {rec:<19} peak load {amp:>5}×   wasted {r['wasted_pct']:>5}%"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="retrystorm", description="Simulate retry storms and compare resilience policies")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("compare")
    c.add_argument("--rps", type=float, default=300)
    c.add_argument("--capacity", type=float, default=0.35, help="capacity of the database during the fault (0-1)")
    c.add_argument("--duration", type=float, default=30, help="fault duration in seconds")
    c.add_argument("--format", choices=["text", "json"], default="text")
    k = sub.add_parser("check")
    k.add_argument("config")
    k.add_argument("--max-recovery", type=float, default=30)
    k.add_argument("--format", choices=["text", "json"], default="text")
    args = p.parse_args(argv)
    try:
        if args.cmd == "compare":
            res = compare(Fault(capacity_factor=args.capacity, duration_s=args.duration), args.rps)
        else:
            res = run_custom(from_config(json.loads(Path(args.config).read_text(encoding="utf-8"))))
    except (OSError, ValueError, SimError) as exc:
        print(f"retrystorm: {exc}", file=sys.stderr)
        return 2
    runs = res["runs"] if args.cmd == "compare" else [res]
    if args.format == "json":
        for r in runs:
            r.pop("series", None)
        print(json.dumps(res, indent=2))
    else:
        print(
            f"RetryStorm: {'database at ' + str(int(args.capacity * 100)) + '% capacity for ' + str(int(args.duration)) + ' s' if args.cmd == 'compare' else args.config}"
        )
        for r in runs:
            print(_row(r))
            for f in r["findings"]:
                print(f"      ! {f['kind']}: {f['detail']}")
    if args.cmd == "compare":
        return 0
    ok = not res["metastable"] and (res["recovery_s"] or 0) <= args.max_recovery
    return 0 if ok else 1
