# -*- encoding: utf-8 -*-
"""tools/pdf/layout: reading order and the detector contract (no model, no downloads)"""
from __future__ import annotations

import pytest
from PIL import Image

from tools.pdf import layout
from tools.pdf.layout import LayoutUnavailable, Region, reading_order


def _regions(*boxes):
    return [Region(kind, 0.9, box) for kind, box in boxes]


def test_reading_order_keeps_a_single_column_top_down_with_headers_first():
    ordered = reading_order(_regions(("footer", (40, 700, 120, 720)), ("text", (40, 200, 560, 260)),
                                     ("header", (40, 20, 300, 40)), ("text", (40, 100, 560, 160)),
                                     ("title", (40, 60, 560, 90))))
    assert [(r.kind, r.box[1]) for r in ordered] == [
        ("header", 20), ("title", 60), ("text", 100), ("text", 200), ("footer", 700)]


def test_reading_order_reads_the_left_column_before_the_right_one():
    ordered = reading_order(_regions(("title", (40, 40, 560, 70)), ("text", (320, 100, 560, 220)),
                                     ("text", (40, 100, 300, 160)), ("text", (40, 180, 300, 220))))
    assert [(r.box[0], r.box[1]) for r in ordered] == [(40, 40), (40, 100), (40, 180), (320, 100)]


def test_reading_order_starts_a_new_band_after_a_wide_block():
    ordered = reading_order(_regions(("text", (320, 100, 560, 160)), ("text", (40, 100, 300, 160)),
                                     ("table", (40, 200, 560, 300)), ("text", (320, 320, 560, 380)),
                                     ("text", (40, 320, 300, 380))))
    assert [(r.kind, r.box[0], r.box[1]) for r in ordered] == [
        ("text", 40, 100), ("text", 320, 100), ("table", 40, 200), ("text", 40, 320), ("text", 320, 320)]


def test_reading_order_does_not_split_stacked_narrow_blocks_into_columns():
    ordered = reading_order(_regions(("text", (40, 100, 200, 130)), ("text", (240, 140, 400, 170)),
                                     ("text", (40, 180, 300, 210))))
    assert [r.box[1] for r in ordered] == [100, 140, 180]


def test_detector_is_absent_without_the_package_or_a_verified_checkpoint(tmp_path, monkeypatch):
    monkeypatch.setattr(layout, "model_dir", lambda: tmp_path)
    layout._detector.cache_clear()
    with pytest.raises(LayoutUnavailable):
        layout._detector()
    (tmp_path / layout.WEIGHTS).write_bytes(b"not the checkpoint")
    with pytest.raises(LayoutUnavailable):
        layout._detector()


def test_download_refuses_a_checkpoint_with_another_hash(tmp_path, monkeypatch):
    monkeypatch.setattr(layout, "model_dir", lambda: tmp_path)

    class Answer:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def raise_for_status(self):
            pass

        def iter_content(self, size):
            return iter([b"foreign weights"])

    monkeypatch.setattr("requests.get", lambda *a, **k: Answer())
    with pytest.raises(LayoutUnavailable):
        layout.download_weights()
    assert not (tmp_path / layout.WEIGHTS).exists() and not list(tmp_path.glob("*.part"))


class _List(list):
    def tolist(self):
        return list(self)


def test_detect_image_scales_boxes_to_points_and_returns_reading_order(monkeypatch):
    class Boxes:
        xyxy = _List([[102.0, 204.0, 306.0, 408.0], [51.0, 102.0, 765.0, 153.0]])
        conf = _List([0.8, 0.7])
        cls = _List([0, 1])

    class Model:
        names = {0: "text", 1: "title"}
        calls = []

        def predict(self, image, **kwargs):
            self.calls.append((image.size, kwargs))
            return [type("Result", (), {"boxes": Boxes(), "names": self.names})]

    model = Model()
    monkeypatch.setattr(layout, "_detector", lambda: model)
    regions = layout.detect_image(Image.new("RGB", (1224, 1584)), zoom=2.0)
    assert [(r.kind, r.score, r.box) for r in regions] == [
        ("title", 0.7, (25.5, 51.0, 382.5, 76.5)), ("text", 0.8, (51.0, 102.0, 153.0, 204.0))]
    assert model.calls == [((1224, 1584), {"imgsz": 1024, "conf": 0.25, "iou": 0.5, "device": "cpu", "verbose": False})]
