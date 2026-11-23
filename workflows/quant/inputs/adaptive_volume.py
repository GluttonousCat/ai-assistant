"""Load the frozen, local 60F/30F and L1 inputs for regime research."""

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import pickle
import time
from uuid import uuid4

import pandas as pd

from core.logger import get_logger
from core.paths import project_root
from skills.quant.prepare import MarketSeries
from skills.quant.sentiment_cycle import sentiment_cycle
from workflows.quant.studies.provenance import digest, freeze
from workflows.quant.studies.sentiment_volume_30f import align_sentiment
from workflows.quant.studies.volume_trend_30f import assemble

logger = get_logger(__name__)


@dataclass
class AdaptiveInputs:
    candidates: dict[str, list[MarketSeries]]
    calendar: pd.DatetimeIndex
    clock: pd.DatetimeIndex
    market: pd.DataFrame
    sentiment: pd.DataFrame
    prior_sentiment: pd.DataFrame
    provenance: dict
    baseline: Path


def _verified_file(folder, name, expected):
    path = (folder / name).resolve()
    if path.parent != folder or digest(path) != expected:
        raise ValueError(
            f"Frozen research input does not match its declaration: {name}"
        )
    return path


def prepare_candidates(payload, baseline, key, *, new_panel=False):
    """Reuse a validated panel or freeze first-time exclusions for a new panel."""
    manifest = baseline / "excluded.json"
    if not new_panel and not manifest.is_file():
        raise FileNotFoundError(manifest)
    cache = baseline / "prepared" / f"volume_{key}.cache"
    if cache.exists() and manifest.is_file():
        data = cache.read_bytes()
        checksum_size = sha256().digest_size
        content = memoryview(data)[checksum_size:]
        if data[:checksum_size] == sha256(content).digest():
            return pickle.loads(content)
        logger.warning("Rebuilding damaged prepared volume cache %s", cache.name)
    stocks, excluded = assemble(payload)
    if new_panel:
        if not stocks["hourly_30f"] or len(excluded) > len(payload["members"]) * 0.05:
            raise ValueError(
                "Over 5% of the panel lacks usable 60F/30F inputs or the panel is empty"
            )
        freeze(manifest, excluded)
    elif excluded != json.loads(manifest.read_text(encoding="utf8")):
        raise ValueError("Stock exclusions differ from the original 60F/30F replay")
    selected = {arm: stocks[arm] for arm in ("hourly_30f", "hourly_30f_market")}
    cache.parent.mkdir(exist_ok=True)
    temporary = cache.with_suffix(f".{uuid4().hex}.pending")
    try:
        content = pickle.dumps(selected, protocol=pickle.HIGHEST_PROTOCOL)
        with temporary.open("wb") as stream:
            stream.write(sha256(content).digest())
            stream.write(content)
        for attempt in range(4):
            try:
                temporary.replace(cache)
                break
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.05)
    finally:
        temporary.unlink(missing_ok=True)
    return selected


def load_adaptive_inputs(sentiment_run: Path) -> AdaptiveInputs:
    """Read a completed local prior-session L1 study without querying the warehouse."""
    root = project_root()
    run = Path(sentiment_run).resolve()
    folder = run.parent.parent
    if (
        not run.is_relative_to(root / "output" / "quant")
        or run.parent.name != "sentiment"
    ):
        raise ValueError("Expected a trusted local sentiment run under output/quant")
    sentiment_manifest = run / "declaration.json"
    spec = json.loads(sentiment_manifest.read_text(encoding="utf8"))
    if spec["timing"] != "prior":
        raise ValueError("A prior-session L1 control is required")
    baseline = (folder / "replays" / spec["baseline"]).resolve()
    if baseline.parent != folder / "replays":
        raise ValueError("Expected a local frozen volume replay")
    control_manifest = _verified_file(
        baseline, "declaration.json", spec["baseline_declaration"]
    )
    control = json.loads(control_manifest.read_text(encoding="utf8"))
    if control["input_sha256"] != spec["stock_quote_sha256"]:
        raise ValueError("L1 and volume replays used different quotes")
    quotes = _verified_file(folder, "inputs.pkl", control["input_sha256"])
    breadth = _verified_file(folder, spec["breadth_file"], spec["breadth_sha256"])
    sources = dict(control["code_sha256"])
    # Execution can evolve independently of the frozen candidate generator.
    sources.pop("skills/quant/tranche_engine.py")
    for name in (
        "skills/quant/sentiment_cycle.py",
        "workflows/quant/studies/sentiment_volume_30f.py",
    ):
        sources[name] = spec["code_sha256"][name]
    for name, expected in sources.items():
        if digest(root / name) != expected:
            raise ValueError(f"Frozen signal or L1 source changed: {name}")

    payload = pd.read_pickle(quotes)
    days = pd.DatetimeIndex(payload["calendar"])
    calendar = pd.DatetimeIndex(spec["calendar"])
    if not days.equals(
        calendar[(calendar >= control["start"]) & (calendar <= control["end"])]
    ):
        raise ValueError("Stock and L1 exchange calendars disagree")
    if [member["ts_code"] for member in payload["members"]] != control["codes"]:
        raise ValueError("Stock membership differs from its frozen declaration")
    scored = sentiment_cycle(pd.read_pickle(breadth))
    prior = align_sentiment(scored, calendar, "prior")
    key = spec["baseline_declaration"]
    candidates = prepare_candidates(payload, baseline, key)
    exclusions = json.loads((baseline / "excluded.json").read_text(encoding="utf8"))
    expected_codes = [code for code in control["codes"] if code not in exclusions]
    if any(
        [stock.code for stock in stocks] != expected_codes
        for stocks in candidates.values()
    ):
        raise ValueError("Prepared candidates differ from the frozen stock membership")
    return AdaptiveInputs(
        candidates=candidates,
        calendar=calendar,
        clock=days + pd.Timedelta(hours=15),
        market=payload["market"],
        sentiment=scored,
        prior_sentiment=prior,
        provenance=dict(
            sentiment_declaration_sha256=digest(sentiment_manifest),
            volume_declaration_sha256=spec["baseline_declaration"],
            input_sha256=spec["stock_quote_sha256"],
            breadth_sha256=spec["breadth_sha256"],
            sample=control["sample"],
            universe_size=control["universe_size"],
            start=control["start"],
            end=control["end"],
        ),
        baseline=baseline,
    )
