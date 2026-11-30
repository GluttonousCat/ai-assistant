"""Dependency ratchet: forbid new upward imports and SQL outside the storage layer.

Existing debt is recorded per module/import/count, never as a whole-directory
exemption. Remove or reduce baseline entries when migrating the corresponding
code; an entry that no longer occurs fails the check as well. This checker
requires no database, config, network or model.
"""
from __future__ import annotations

import ast
from collections import Counter
import json
from pathlib import Path

from core.paths import project_root

ROOT = project_root()
BASELINE = ROOT / "docs" / "ops" / "dependency_baseline.json"
FORBIDDEN = {
    "core": {"api", "harness", "skills", "tools", "storage", "jobs", "workflows"},
    "storage": {"api", "harness", "skills", "tools", "jobs", "workflows"},
    "tools": {"api", "harness", "skills", "jobs", "workflows"},
    "harness": {"api", "storage", "jobs", "workflows"},
    "skills": {"api", "storage", "jobs", "workflows"},
    "api": {"storage", "jobs", "workflows"},
}
# Layers that reach data through storage only.
LAYERS = (*FORBIDDEN, "jobs", "workflows")
# Methods that run a SQL statement. execute_batch is deliberately absent: it is
# also the name of the off-peak queue's worker call.
SQL_CALLS = {
    "execute", "executemany", "execute_values", "executescript",
    "fetch_all", "fetch_one", "fetch_value", "fetch_df", "fetch_df_stream",
    "fetchmany", "fetchall",
}


def _sources(layer: str, root: Path):
    for path in (root / layer).rglob("*.py"):
        if "tests" not in path.parts:
            yield path


def violations(root: Path = ROOT) -> Counter:
    found = Counter()
    for layer in LAYERS:
        for path in _sources(layer, root):
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
            name = path.relative_to(root).as_posix()
            for node in ast.walk(tree):
                modules = []
                if isinstance(node, ast.Import):
                    modules = [n.name for n in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                    modules = [node.module]
                for module in modules:
                    if module.split(".")[0] in FORBIDDEN.get(layer, ()):
                        found[f"{name} -> {module}"] += 1
                # A statement runs inside storage only: elsewhere a call to an
                # executing method is SQL that left its repository.
                if layer != "storage" and isinstance(node, ast.Call):
                    func = node.func
                    called = getattr(func, "attr", None) or getattr(func, "id", None)
                    if called in SQL_CALLS:
                        found[f"{name} -> {called}()"] += 1
    return found


def check(root: Path = ROOT, baseline: Path = BASELINE) -> tuple[Counter, Counter]:
    """(violations the baseline does not cover, baseline entries above what still occurs)."""
    tracked = Counter(json.loads(baseline.read_text(encoding="utf-8")))
    found = violations(root)
    return found - tracked, tracked - found


def new_violations(root: Path = ROOT) -> Counter:
    return check(root)[0]


def main() -> int:
    new, stale = check()
    if new:
        print("New violations; move the code instead of extending the baseline:")
        print(json.dumps(dict(new), ensure_ascii=False, indent=2))
    if stale:
        print("Baseline entries that no longer occur at that count; remove them:")
        print(json.dumps(dict(stale), ensure_ascii=False, indent=2))
    if new or stale:
        return 1
    print("No dependency violations; SQL runs in the storage layer only.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
