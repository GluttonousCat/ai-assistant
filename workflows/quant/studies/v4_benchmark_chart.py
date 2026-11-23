"""Plot full-period and July V4 accounts against the frozen CSI 300 price index."""

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from core.local_state import read_json
from workflows.quant.studies.provenance import digest


def comparison(report, market):
    prices = market.loc[market.ts_code.eq("000300.SH"), ["trade_date", "close"]].copy()
    prices.index = pd.to_datetime(prices.trade_date)
    if not prices.index.is_unique:
        raise ValueError("Duplicate CSI 300 dates")
    equity = pd.DataFrame(report["equity"]).set_index("date")
    equity.index = pd.to_datetime(equity.index)
    if (
        equity.empty
        or not equity.index.is_unique
        or not equity.index.is_monotonic_increasing
    ):
        raise ValueError("Invalid account calendar")
    close = prices.close.reindex(equity.index).astype(float)
    if not np.isfinite(close).all() or (close <= 0).any():
        raise ValueError("Missing or invalid CSI 300 close on an account date")
    initial = report["config"]["base"]["initial_cash"]
    return pd.DataFrame(
        {
            "strategy": (equity.equity / initial - 1) * 100,
            "hs300": (close / close.iloc[0] - 1) * 100,
        }
    )


def render(panel, folder):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.dates as dates
    import matplotlib.pyplot as plt
    from matplotlib.ticker import PercentFormatter

    summary = read_json(folder / "summary_v2.json", strict=True)
    context = panel / "context.pkl"
    if digest(context) != summary["panel"]["context"]:
        raise ValueError("Market context differs from the frozen replay")
    market = pd.read_pickle(context)["market"]
    plt.rcParams["font.sans-serif"] = [
        "Microsoft YaHei",
        "Noto Sans CJK SC",
        "DejaVu Sans",
    ]
    fig, axes = plt.subplots(2, figsize=(9, 6.8), layout="constrained", sharey=True)
    fig.suptitle("60F 双形态策略与沪深 300", fontsize=18, fontweight="bold")
    for ax, label, filename, title in zip(
        axes,
        ("full", "july"),
        ("all.json", "all_july.json"),
        ("1 月起连续运行", "7 月起独立账户"),
        strict=True,
    ):
        report = folder / filename
        if digest(report) != summary["accounts"]["all"][label]["report_sha256"]:
            raise ValueError("Account differs from the frozen summary")
        frame = comparison(read_json(report, strict=True), market)
        for key, name, color in (
            ("strategy", "策略", "#91492c"),
            ("hs300", "沪深 300", "#386888"),
        ):
            ax.plot(
                frame.index,
                frame[key],
                color=color,
                linewidth=2,
                label=f"{name}  {frame[key].iloc[-1]:+.2f}%",
            )
        ax.set_title(title, loc="left")
        ax.set_ylabel("累计收益")
        ax.yaxis.set_major_formatter(PercentFormatter(100, decimals=0))
        ax.xaxis.set_major_locator(dates.MonthLocator())
        ax.xaxis.set_major_formatter(dates.DateFormatter("%m月"))
        ax.spines[["right", "top"]].set_visible(False)
        ax.grid(axis="y", alpha=0.18)
        ax.axhline(0, color="#888", linewidth=0.6)
        ax.legend(loc="lower left", ncol=2, frameon=False)
        start, end = frame.index[[0, -1]]
        print(
            f"{start.date()} to {end.date()} ({len(frame)} sessions): "
            f"strategy {frame.strategy.iloc[-1]:+.4f}%, CSI 300 {frame.hs300.iloc[-1]:+.4f}%"
        )
    axes[-1].set_xlabel("交易日期 · 沪深 300 价格指数按各窗口首日收盘归零")
    fig.savefig(folder / "hs300_comparison.png", dpi=165)
    plt.close(fig)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("report_folder", type=Path)
    args = parser.parse_args()
    render(args.panel, args.report_folder)
