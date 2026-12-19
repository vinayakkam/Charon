from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

GOLDEN_DIR = Path(__file__).parent / "golden"
FIXED_NOW = datetime(2026, 12, 19, 10, 30, tzinfo=UTC)


@pytest.fixture
def now() -> datetime:
    return FIXED_NOW


@pytest.fixture
def golden() -> Any:
    """Compare a dict to tests/golden/<name>.json. UPDATE_GOLDEN=1 rewrites the file."""

    def check(name: str, data: dict[str, Any]) -> None:
        path = GOLDEN_DIR / f"{name}.json"
        rendered = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        if os.environ.get("UPDATE_GOLDEN") == "1" or not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(rendered, encoding="utf-8")
        assert rendered == path.read_text(encoding="utf-8"), (
            f"{name} changed; review it, then rerun with UPDATE_GOLDEN=1 to accept"
        )

    return check
