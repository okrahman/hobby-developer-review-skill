#!/usr/bin/env python3
"""One private, sequential clock per interactive review."""

import argparse
import json
import math
import time
from pathlib import Path

# Minutes, checks, optional reviewers
LIMITS = {"quick": (5, 2, 0), "risk": (15, 4, 1), "release": (25, 6, 1), "deep": (40, 8, 2)}


def status(state, now):
    minutes, checks, reviewers = LIMITS[state["mode"]]
    seconds = 60 * min(minutes, state["minutes"] or minutes)
    elapsed = max(0, now - state["started"])
    return {
        **state,
        "remaining_seconds": max(0, math.floor(seconds - elapsed)),
        "work_seconds": max(0, math.floor(seconds * 0.85 - elapsed)),
        "checks_left": max(0, checks - state["checks_used"]),
        "reviewers_left": max(0, reviewers - state["reviewers_used"]),
    }


def apply(args, now):
    path = args.state
    if args.action == "start":
        start = args.started if args.started is not None else now
        if (
            not 0 <= start <= now
            or args.checks_used < 0
            or (args.minutes is not None and args.minutes <= 0)
        ):
            raise ValueError("invalid start time, ceiling or check count")
        state = dict(
            mode=args.mode,
            started=start,
            minutes=args.minutes,
            checks_used=args.checks_used,
            reviewers_used=0,
        )
        with path.open("x") as handle:
            json.dump(state, handle)
    else:
        state = json.loads(path.read_text())
        current = status(state, now)
        if args.action == "status":
            return current
        if not current["work_seconds"]:
            return dict(current, allowed=False, reason="work window closed")
        if args.action == "raise":
            if LIMITS[args.mode] <= LIMITS[state["mode"]]:
                raise ValueError("only a higher mode is permitted")
            state["mode"] = args.mode
        else:
            key = args.action + "s"
            if not current[key + "_left"]:
                return dict(current, allowed=False, reason="limit reached")
            state[key + "_used"] += 1
        temp = path.with_suffix(".next")
        temp.write_text(json.dumps(state))
        temp.replace(path)
    result = status(state, now)
    return dict(result, allowed=bool(result["work_seconds"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("start", "status", "check", "reviewer", "raise"):
        sub = actions.add_parser(action)
        sub.add_argument("--state", type=Path, required=True)
        if action in ("start", "raise"):
            sub.add_argument("--mode", choices=LIMITS, required=True)
        if action == "start":
            sub.add_argument("--started", type=float)
            sub.add_argument("--checks-used", type=int, default=0)
            sub.add_argument("--minutes", type=int)
    try:
        print(json.dumps(apply(parser.parse_args(), time.time())))
    except (OSError, KeyError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
