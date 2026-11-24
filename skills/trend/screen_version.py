"""Display names for frozen screening strategies."""
import json
from pathlib import Path

_LABELS = json.loads(Path(__file__).with_name("screen_versions.json").read_text(encoding="utf-8"))


def screen_version_label(version):
    return _LABELS.get(version, "其他版本") if version else "版本未记录"


def is_release_config(config):
    return config.get("selection_mode") in ("resonance", "dual_volume", "v4")
