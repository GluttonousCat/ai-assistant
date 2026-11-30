"""Keep test observations and the zsxq pause out of the running application's state."""

import ast
import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture(autouse=True)
def isolate_task_observations(tmp_path, monkeypatch):
    from core import observability

    monkeypatch.setattr(
        observability, "get_config", lambda: SimpleNamespace(root_dir=tmp_path)
    )


@pytest.fixture(autouse=True)
def isolate_zsxq_pause(tmp_path, monkeypatch):
    """The pause of the group's API is a file under output/: one recorded by the
    running service must not silence a test, and a test must not silence the service."""
    from tools.zsxq import pause

    monkeypatch.setattr(pause, "_file", lambda: tmp_path / "zsxq-paused.json")


def lifespan_scheduler_factories():
    """(module, name, label) for every scheduler factory the lifespan starts, in start order.

    The lifespan only logs a failing start, so a factory left unstubbed would run
    production jobs from a test. The names come from its source, which keeps a
    factory added later covered; one that cannot be located fails here, before
    the lifespan runs."""
    from jobs import lifecycle

    tree = ast.parse(Path(lifecycle.__file__).read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "lifespan"
    )
    names = []
    for node in ast.walk(function):
        if not (isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "schedulers" for target in node.targets
        )):
            continue
        for entry in node.value.elts:
            if isinstance(entry, ast.Tuple) and isinstance(entry.elts[0], ast.Name):
                names.append(entry.elts[0].id)
    imported = {
        alias.name: importlib.import_module(node.module)
        for node in ast.walk(function)
        if isinstance(node, ast.ImportFrom) and node.module
        for alias in node.names
    }
    assert names, "lifespan no longer defines its schedulers tuple"
    return [
        (imported.get(name, lifecycle), name,
         name.removeprefix("get_").removesuffix("_scheduler"))
        for name in names
    ]
