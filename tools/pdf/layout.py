# -*- encoding: utf-8 -*-
"""Page layout detection with DocLayout-YOLO Universal (release-v2), CPU only.

The detector is optional: without its package or verified checkpoint every call
raises LayoutUnavailable and callers keep their text-layer fallback.
"""
from __future__ import annotations

import hashlib
import os
import threading
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import Image

from core.logger import get_logger
from tools.pdf.text import FITZ_LOCK

logger = get_logger(__name__)

# Official universal checkpoint of release-v2 (22 layout categories), pinned to the
# same revision as the package commit. A different file is refused, never detected with.
WEIGHTS = "DocLayout-YOLO-universal.pt"
WEIGHTS_SHA256 = "5fc093f0b75c9dff30d78d87530dccaae21e64ad91f6b1091da2b9551062cf37"
WEIGHTS_URL = ("/juliozhao/DocLayout-YOLO/resolve/17ee7e2cd22d7ba7f3e13aac908e26eded7f81bd"
               f"/universal/{WEIGHTS}")
DPI, IMGSZ, CONF, IOU = 150, 1024, 0.25, 0.5
# One detector per process; the off-peak workers take turns on it.
_LOCK = threading.Lock()


class LayoutUnavailable(RuntimeError):
    """The detector package or its verified checkpoint is not installed."""


@dataclass(frozen=True)
class Region:
    """One detected block of a page; box is in PDF points from the top-left."""

    kind: str
    score: float
    box: tuple


def model_dir() -> Path:
    from core.config import get_config

    return Path(get_config().get("pdf.layout_model_dir", "output/models"))


def _sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def download_weights() -> Path:
    """Fetch the pinned checkpoint once; parsing never downloads by itself."""
    import requests

    target = model_dir() / WEIGHTS
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file() and _sha256(target) == WEIGHTS_SHA256:
        return target
    partial = target.with_suffix(".part")
    endpoint = os.environ.get("HF_ENDPOINT", "https://huggingface.co").rstrip("/")
    logger.info(f"下载版面模型权重 {WEIGHTS}")
    with requests.get(endpoint + WEIGHTS_URL, stream=True, timeout=120) as response:
        response.raise_for_status()
        with partial.open("wb") as out:
            for chunk in response.iter_content(1 << 20):
                out.write(chunk)
    if _sha256(partial) != WEIGHTS_SHA256:
        partial.unlink()
        raise LayoutUnavailable(f"版面模型权重校验失败: {partial.name}")
    partial.replace(target)
    return target


@lru_cache(maxsize=1)
def _detector():
    # Keep the vendored library offline: no usage sync, no settings written to the user profile.
    os.environ.setdefault("YOLO_OFFLINE", "true")
    os.environ.setdefault("YOLO_CONFIG_DIR", str(model_dir() / ".ultralytics"))
    try:
        from ultralytics import YOLO
    except ImportError as exc:
        raise LayoutUnavailable("未安装版面检测包 doclayout-yolo") from exc
    path = model_dir() / WEIGHTS
    if not path.is_file() or _sha256(path) != WEIGHTS_SHA256:
        raise LayoutUnavailable(f"缺少校验通过的版面模型权重: {path}")
    return YOLO(str(path), task="detect")


def detect_image(image: Image.Image, zoom: float) -> list[Region]:
    """Regions of one rendered page in reading order; zoom is its pixels per PDF point."""
    with _LOCK:
        result, = _detector().predict(image.convert("RGB"), imgsz=IMGSZ, conf=CONF, iou=IOU,
                                       device="cpu", verbose=False)
    regions = [Region(result.names[int(kind)], float(score), tuple(round(v / zoom, 1) for v in box))
               for box, score, kind in zip(result.boxes.xyxy.tolist(), result.boxes.conf.tolist(),
                                           result.boxes.cls.tolist())]
    return reading_order(regions)


FURNITURE = ("header", "footer", "page_number")


def reading_order(regions: list[Region]) -> list[Region]:
    """Top-down order: a block spanning most of the width closes a band, and the blocks of
    a band split by a clear vertical gutter read left column first. Headers and footers
    stay outside the flow and do not widen it."""
    regions = sorted(regions, key=lambda r: (r.box[1], r.box[0]))
    body = [r for r in regions if r.kind not in FURNITURE]
    if len(body) < 3:
        return regions
    left = min(r.box[0] for r in body)
    span = (max(r.box[2] for r in body) - left) or 1.0
    ordered, band = [], []

    def flush():
        ordered.extend(_band_order(band, left, span))
        band.clear()

    for region in body:
        if region.box[2] - region.box[0] >= 0.6 * span:
            flush()
            ordered.append(region)
        else:
            band.append(region)
    flush()
    # Page furniture keeps its place without joining the flow: headers above, footers below.
    return ([r for r in regions if r.kind == "header"] + ordered
            + [r for r in regions if r.kind != "header" and r.kind in FURNITURE])


def _band_order(band, left, span):
    """band arrives sorted by top edge; a gutter, when one splits it, reads left first."""
    tolerance, middle = 0.02 * span, left + span / 2
    edges = sorted({edge for r in band for edge in (r.box[0], r.box[2])
                    if left + 0.15 * span < edge < left + 0.85 * span})
    gutters = [edge for edge in edges
               if any(r.box[2] <= edge + tolerance for r in band)
               and any(r.box[0] >= edge - tolerance for r in band)
               and not any(r.box[0] < edge - tolerance and r.box[2] > edge + tolerance for r in band)]
    if not gutters:
        return band
    return sorted(band, key=lambda r: (r.box[0] >= min(gutters, key=lambda e: abs(e - middle)), r.box[1]))


if __name__ == "__main__":
    print(download_weights())
