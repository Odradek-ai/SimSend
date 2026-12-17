"""Command line for the Twin-2K benchmark. Run from backend/: .venv/bin/python -m bench.twin2k <command>."""

import argparse
import sys
from pathlib import Path

from . import split

SETUPS_PATH = Path("bench/setups.json")
CROWD_DIR = Path("bench/data/twin2k")
SEALED_PATH = split.SEALED_PATH


def _stopped(e: Exception) -> int:
    print(f"Stopped: {e}", file=sys.stderr)
    return 1


def crowd_services():
    """The services the personas command uses; None means the real ones. Tests replace this function."""
    return None


def cmd_personas(args: argparse.Namespace) -> int:
    from .crowd import build_crowd
    from .setups import MissingKey, load_setup

    try:
        setup = load_setup(args.setup, path=SETUPS_PATH)
    except (ValueError, RuntimeError) as e:  # unknown setup, unreadable setups.json
        return _stopped(e)
    try:
        path = build_crowd(setup, n=args.n, out_dir=CROWD_DIR, services=crowd_services())
    except MissingKey as e:
        return _stopped(e)
    print(f"Crowd file: {path}")
    return 0


def cmd_prepare(args: argparse.Namespace) -> int:
    from .split import prepare

    prepare(Path(args.data_dir), Path(args.out_dir), sealed_path=SEALED_PATH)
    return 0


def default_crowd(directory: Path | None = None) -> Path:
    """The only personas-*.jsonl crowd file in directory; stops when there is none or more than one."""
    directory = CROWD_DIR if directory is None else directory
    found = sorted(Path(directory).glob("personas-*.jsonl"))
    if not found:
        raise SystemExit(f"no crowd file (personas-*.jsonl) in {directory}; build one with the personas command")
    if len(found) > 1:
        names = ", ".join(p.name for p in found)
        raise SystemExit(f"several crowd files in {directory} ({names}); pick one with --crowd")
    return found[0]


def cmd_run(args: argparse.Namespace) -> int:
    import asyncio

    from .runner import RUN_DIR, RunRefused, run
    from .setups import MissingKey, load_setup

    try:
        setups = [load_setup(name, path=SETUPS_PATH) for name in (args.setup or ["env"])]
    except (ValueError, RuntimeError) as e:  # unknown setup, unreadable setups.json
        return _stopped(e)
    crowd = None
    if args.condition != "direct":
        crowd = Path(args.crowd) if args.crowd else default_crowd()
    try:
        run_id = asyncio.run(run(args.condition, setups, args.sealed, args.max_cost, args.yes, Path(args.run_dir),
                                 prepared_dir=Path(args.prepared_dir), crowd_path=crowd, resume=args.resume,
                                 sealed_path=SEALED_PATH))
    except (RunRefused, MissingKey) as e:
        return _stopped(e)
    print(f"Run ID: {run_id}")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    from .report import build_report, default_run_ids

    run_ids = args.run or default_run_ids(Path(args.run_dir))
    try:
        path = build_report(run_ids, Path(args.run_dir), Path(args.out_dir), prepared_dir=Path(args.prepared_dir),
                            crowd_dir=Path(args.crowd_dir), sealed_path=SEALED_PATH)
    except (FileNotFoundError, ValueError) as e:
        print(f"Stopped: {e}", file=sys.stderr)
        return 1
    print(f"Report: {path}")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    import asyncio

    if args.setup != "env":
        print(f"Stopped: check runs only with --setup env (got {args.setup!r}). The after side's answers come from "
              "the models the local SimSend runs, which only env describes.", file=sys.stderr)
        return 1
    from .check import CheckFailed, CheckRefused, run_check
    from .setups import load_setup

    try:
        setup = load_setup(args.setup, path=SETUPS_PATH)
    except (ValueError, RuntimeError) as e:
        return _stopped(e)
    try:
        run_id = asyncio.run(run_check(args.base_url, setup, Path(args.run_dir), rounds=args.rounds,
                                       prepared_dir=Path(args.prepared_dir), sealed_path=SEALED_PATH))
    except (CheckRefused, CheckFailed) as e:
        print(f"Stopped: {e}", file=sys.stderr)
        return 1
    print(f"Run ID: {run_id}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=".venv/bin/python -m bench.twin2k")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("personas", help="build (or reuse) the frozen crowd")
    p.add_argument("--setup", default="env")
    p.add_argument("--n", type=int, default=300)
    p.set_defaults(func=cmd_personas)

    p = sub.add_parser("prepare", help="split products and write the prepared cells file")
    p.add_argument("--data-dir", default="bench/data/twin2k")
    p.add_argument("--out-dir", default="bench/data/twin2k/prepared")
    p.set_defaults(func=cmd_prepare)

    p = sub.add_parser("run", help="ask one condition's questions and write a run file")
    p.add_argument("--condition", required=True, choices=["crowd", "faceless", "direct"])
    p.add_argument("--setup", action="append", help="setup name, repeatable (default: env)")
    p.add_argument("--sealed", action="store_true", help="run the sealed products (once per setup and prompt hash)")
    p.add_argument("--max-cost", type=float, default=10.0, help="stop above this estimate in EUR unless --yes")
    p.add_argument("--yes", action="store_true",
                   help="go ahead whatever the estimate: switches the cost cap off (needed for a null price)")
    p.add_argument("--crowd", help="crowd file (default: the only personas-*.jsonl in bench/data/twin2k)")
    p.add_argument("--resume", metavar="RUN_ID",
                   help="continue that run in its own file, asking its calls that have no answer yet (failed, or "
                        "never asked because the run was stopped); the only way to finish a sealed run")
    p.add_argument("--prepared-dir", default="bench/data/twin2k/prepared")
    p.add_argument("--run-dir", default="bench/data/twin2k/runs")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("report", help="score run files and write the Markdown report")
    p.add_argument("--run", action="append", metavar="RUN_ID",
                   help="run ID, repeatable (default: the latest run of each condition, development and sealed "
                        "apart); every run file of the same run group is read with it")
    p.add_argument("--run-dir", default="bench/data/twin2k/runs")
    p.add_argument("--prepared-dir", default="bench/data/twin2k/prepared")
    p.add_argument("--crowd-dir", default="bench/data/twin2k")
    p.add_argument("--out-dir", default="bench/data/twin2k/reports")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("check", help="rounds or no rounds: drive a local SimSend and compare purchase answers")
    p.add_argument("--base-url", default="http://localhost:5001", help="a local SimSend (localhost only)")
    p.add_argument("--setup", default="env", help="must be env: the models the local SimSend runs, from .env")
    p.add_argument("--rounds", type=int, default=10)
    p.add_argument("--prepared-dir", default="bench/data/twin2k/prepared")
    p.add_argument("--run-dir", default="bench/data/twin2k/runs")
    p.set_defaults(func=cmd_check)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
