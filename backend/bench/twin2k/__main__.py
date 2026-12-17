"""Command line for the Twin-2K benchmark. Run from backend/: python -m bench.twin2k <command>."""

import argparse
import sys
from pathlib import Path

SETUPS_PATH = Path("bench/setups.json")


def cmd_personas(args: argparse.Namespace) -> int:
    from .crowd import build_crowd
    from .setups import load_setup

    setup = load_setup(args.setup, path=SETUPS_PATH)
    path = build_crowd(setup, n=args.n)
    print(f"Crowd file: {path}")
    return 0


def cmd_prepare(args: argparse.Namespace) -> int:
    from .split import prepare

    prepare(Path(args.data_dir), Path(args.out_dir))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m bench.twin2k")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("personas", help="build (or reuse) the frozen crowd")
    p.add_argument("--setup", default="env")
    p.add_argument("--n", type=int, default=300)
    p.set_defaults(func=cmd_personas)

    p = sub.add_parser("prepare", help="split products and write the prepared cells file")
    p.add_argument("--data-dir", default="bench/data/twin2k")
    p.add_argument("--out-dir", default="bench/data/twin2k/prepared")
    p.set_defaults(func=cmd_prepare)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
