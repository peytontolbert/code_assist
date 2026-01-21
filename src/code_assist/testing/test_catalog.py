from __future__ import annotations

import argparse
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class Suite:
    suite_id: str
    description: str
    command: list[str]


def _repo_root() -> Path:
    # This module lives at: src/code_assist/testing/test_catalog.py
    # Repo root is three parents up from `src/`.
    return Path(__file__).resolve().parents[3]


def _load_catalog(path: Path) -> list[Suite]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("catalog root must be a mapping")
    suites_raw = raw.get("suites")
    if not isinstance(suites_raw, list):
        raise ValueError("catalog.suites must be a list")

    suites: list[Suite] = []
    for idx, item in enumerate(suites_raw):
        if not isinstance(item, dict):
            raise ValueError(f"catalog.suites[{idx}] must be a mapping")
        suite_id = item.get("id")
        desc = item.get("description", "")
        cmd = item.get("command")
        if not isinstance(suite_id, str) or not suite_id.strip():
            raise ValueError(f"catalog.suites[{idx}].id must be a non-empty string")
        if not isinstance(desc, str):
            raise ValueError(f"catalog.suites[{idx}].description must be a string")
        if not isinstance(cmd, list) or not all(isinstance(x, str) and x for x in cmd):
            raise ValueError(f"catalog.suites[{idx}].command must be a list[str]")
        suites.append(Suite(suite_id=suite_id, description=desc, command=cmd))

    # Validate uniqueness
    ids = [s.suite_id for s in suites]
    dupes = {x for x in ids if ids.count(x) > 1}
    if dupes:
        raise ValueError(f"duplicate suite ids: {sorted(dupes)}")
    return suites


def _catalog_default_path() -> Path:
    return _repo_root() / "tests" / "test_catalog.yml"


def _by_id(suites: list[Suite]) -> dict[str, Suite]:
    return {s.suite_id: s for s in suites}


def _print_table(rows: list[tuple[str, str]]) -> None:
    if not rows:
        return
    width = max(len(r[0]) for r in rows)
    for k, v in rows:
        print(f"{k.ljust(width)}  {v}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m code_assist.testing.test_catalog",
        description="List and run test suites declared in tests/test_catalog.yml",
    )
    parser.add_argument(
        "--catalog",
        default=str(_catalog_default_path()),
        help="Path to the YAML test catalog (default: tests/test_catalog.yml)",
    )

    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="List available suites")

    run_p = sub.add_parser("run", help="Run a suite by id")
    run_p.add_argument("suite_id", help="Suite id (see: list)")
    run_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the resolved command without executing it",
    )
    run_p.add_argument(
        "pytest_args",
        nargs=argparse.REMAINDER,
        help="Extra args passed through to pytest (prefix with --, e.g. -- -x -vv)",
    )

    args = parser.parse_args(argv)
    catalog_path = Path(args.catalog).expanduser().resolve()
    suites = _load_catalog(catalog_path)
    suites_by_id = _by_id(suites)

    if args.cmd == "list":
        rows = [(s.suite_id, s.description) for s in suites]
        _print_table(rows)
        return 0

    if args.cmd == "run":
        suite = suites_by_id.get(args.suite_id)
        if suite is None:
            print(f"Unknown suite id: {args.suite_id}", file=sys.stderr)
            print("Available suites:", file=sys.stderr)
            for s in suites:
                print(f"  - {s.suite_id}", file=sys.stderr)
            return 2

        extra = list(args.pytest_args)
        if extra[:1] == ["--"]:
            extra = extra[1:]

        cmd = list(suite.command) + extra
        repo_root = _repo_root()
        env = dict(os.environ)
        env.setdefault("PYTHONPATH", str(repo_root / "src"))

        if args.dry_run:
            print("cwd:", str(repo_root))
            print("cmd:", " ".join(cmd))
            return 0

        proc = subprocess.run(cmd, cwd=str(repo_root), env=env)
        return proc.returncode

    raise AssertionError(f"unhandled cmd: {args.cmd}")


if __name__ == "__main__":
    raise SystemExit(main())


