"""Remember the last speaker and the latency that was tuned for it.

Stored as JSON in %APPDATA%\\airout\\config.json. Losing the file only loses
those two conveniences, so every error here is swallowed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict


def _path() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home())
    return Path(base) / "airout" / "config.json"


def load() -> Dict[str, Any]:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(**changes: Any) -> None:
    data = load()
    data.update(changes)
    try:
        path = _path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
