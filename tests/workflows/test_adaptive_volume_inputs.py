import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pandas as pd
import pytest

from workflows.quant.inputs import adaptive_volume as inputs


def test_derived_cache_preserves_only_the_two_native_arms(tmp_path, monkeypatch):
    (tmp_path / "excluded.json").write_text("{}", encoding="utf8")
    all_arms = {"hourly_30f": [1], "hourly_30f_market": [2], "legacy_v8": [3]}
    monkeypatch.setattr(inputs, "assemble", lambda _: (all_arms, {}))
    selected = inputs.prepare_candidates({}, tmp_path, "first")
    assert selected == {"hourly_30f": [1], "hourly_30f_market": [2]}

    monkeypatch.setattr(inputs, "assemble", lambda _: (all_arms, {"stock": "missing"}))
    assert inputs.prepare_candidates({}, tmp_path, "first") == selected
    with pytest.raises(ValueError, match="exclusions"):
        inputs.prepare_candidates({}, tmp_path, "second")


def test_corrupt_cache_is_rebuilt_and_concurrent_publish_is_atomic(
    tmp_path, monkeypatch
):
    (tmp_path / "excluded.json").write_text("{}", encoding="utf8")
    expected = {"hourly_30f": [1], "hourly_30f_market": [2]}
    barrier = Barrier(2)

    def prepare(_):
        barrier.wait(timeout=5)
        return expected, {}

    monkeypatch.setattr(inputs, "assemble", prepare)
    with ThreadPoolExecutor(max_workers=2) as pool:
        runs = [
            pool.submit(inputs.prepare_candidates, {}, tmp_path, "same")
            for _ in range(2)
        ]
        assert all(run.result() == expected for run in runs)
    (cache,) = (tmp_path / "prepared").iterdir()
    cache.write_bytes(cache.read_bytes()[:-4])
    monkeypatch.setattr(inputs, "assemble", lambda _: (expected, {}))
    assert inputs.prepare_candidates({}, tmp_path, "same") == expected
    monkeypatch.setattr(inputs, "assemble", lambda _: pytest.fail("unexpected rebuild"))
    assert inputs.prepare_candidates({}, tmp_path, "same") == expected


def test_new_panel_freezes_exclusions_only_if_coverage_is_sufficient(
    tmp_path, monkeypatch
):
    arms = {"hourly_30f": [1], "hourly_30f_market": [2]}
    excluded = {"stock0": "missing"}
    monkeypatch.setattr(inputs, "assemble", lambda _: (arms, excluded))
    with pytest.raises(ValueError, match="5%"):
        inputs.prepare_candidates(
            {"members": list(range(19))}, tmp_path, "small", new_panel=True
        )
    assert not (tmp_path / "excluded.json").exists()
    assert (
        inputs.prepare_candidates(
            {"members": list(range(20))}, tmp_path, "enough", new_panel=True
        )
        == arms
    )
    assert (
        json.loads((tmp_path / "excluded.json").read_text(encoding="utf8")) == excluded
    )


def test_rejects_revised_source_before_reading_pickle(tmp_path, monkeypatch):
    monkeypatch.setattr(inputs, "project_root", lambda: tmp_path)
    folder = tmp_path / "output" / "quant" / "volume"
    run, baseline = folder / "sentiment" / "l1", folder / "replays" / "v1"
    run.mkdir(parents=True)
    baseline.mkdir(parents=True)
    quotes = folder / "inputs.pkl"
    quotes.write_bytes(b"frozen")
    quote_hash = inputs.digest(quotes)
    control = baseline / "declaration.json"
    control.write_text(json.dumps({"input_sha256": quote_hash}), encoding="utf8")
    (run / "declaration.json").write_text(
        json.dumps(
            dict(
                timing="prior",
                baseline="v1",
                baseline_declaration=inputs.digest(control),
                stock_quote_sha256=quote_hash,
                breadth_file="breadth.pkl",
                breadth_sha256="0",
            )
        ),
        encoding="utf8",
    )
    quotes.write_bytes(b"revision")
    monkeypatch.setattr(
        pd, "read_pickle", lambda _: pytest.fail("unexpected pickle read")
    )
    with pytest.raises(ValueError, match="inputs.pkl"):
        inputs.load_adaptive_inputs(run)
