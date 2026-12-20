"""t('key', **values). Strings come only from <lang>.json (docs/06: UI English, i18n from day one)."""

from __future__ import annotations

import json
import os
from functools import cache
from pathlib import Path

_DIR = Path(__file__).parent


@cache
def _table(lang: str) -> dict[str, str]:
    """<lang>.json plus every <lang>.d/*.json (one file per P2 lane, so lanes never edit the same
    file). A key defined twice is a bug: the later file (sorted by name) wins."""
    path = _DIR / f"{lang}.json"
    if not path.exists():
        lang, path = "en", _DIR / "en.json"
    table: dict[str, str] = json.loads(path.read_text())
    extra = _DIR / f"{lang}.d"
    if extra.is_dir():
        for f in sorted(extra.glob("*.json")):
            table.update(json.loads(f.read_text()))
    return table


def t(key: str, **values: object) -> str:
    lang = os.environ.get("PEPO_LANG", "en")
    text = _table(lang).get(key) or _table("en").get(key) or key
    return text.format(**values) if values else text
