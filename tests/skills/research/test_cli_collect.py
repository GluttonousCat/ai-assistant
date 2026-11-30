"""Stage 1 must work for a stock name that has never been researched before."""
from types import SimpleNamespace

from skills.research import cli


def collectors(monkeypatch, tushare):
    monkeypatch.setattr("skills.research.sources.tushare_source.collect_tushare_facts", tushare)
    monkeypatch.setattr(
        "skills.research.sources.report_source.collect_report_views",
        lambda *args, **kwargs: SimpleNamespace(views=[]),
    )
    monkeypatch.setattr(cli, "validate_shard", lambda shard: [])
    saved = []
    monkeypatch.setattr(cli, "save_shard", lambda shard, path: saved.append(path))
    return saved


def test_a_new_stock_name_is_resolved_by_the_collector(monkeypatch, tmp_path):
    """The name resolves only after collection, so the target directory is unknown until then."""
    saved = collectors(
        monkeypatch,
        lambda stock, years, out_dir: SimpleNamespace(ts_code="600519.SH", facts=[]),   # wrote elsewhere
    )

    code, rdir = cli.stage_collect(
        "贵州茅台", years=5, annual_years=[], days=30, out_root=tmp_path
    )
    assert (code, rdir) == ("600519.SH", tmp_path / "research" / "600519.SH")
    assert saved == [tmp_path / "research" / "600519.SH" / "facts_tushare.json"]


def test_a_collector_that_wrote_into_the_target_directory_is_not_copied(monkeypatch, tmp_path):
    def wrote(stock, years, out_dir):
        out_dir.mkdir(parents=True)
        (out_dir / "facts_tushare.json").write_text("{}", encoding="utf-8")
        return SimpleNamespace(ts_code=stock, facts=[])

    saved = collectors(monkeypatch, wrote)

    code, rdir = cli.stage_collect(
        "600519.SH", years=5, annual_years=[], days=30, out_root=tmp_path
    )
    assert (code, rdir) == ("600519.SH", tmp_path / "research" / "600519.SH")
    assert saved == []
