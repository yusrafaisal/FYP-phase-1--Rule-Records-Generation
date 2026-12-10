"""Saves every version of a record as a plain JSON file: runs/<record_id>/v001.json, v002.json ... with a note per version."""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

RUNS = Path(__file__).resolve().parent.parent / "runs"


def save(record: dict, note: str, runs_dir: Path | None = None) -> Path:
    d = (runs_dir or RUNS) / record["record_id"]
    d.mkdir(parents=True, exist_ok=True)
    n = len(list(d.glob("v*.json"))) + 1
    record.setdefault("review", {}).setdefault("history", []).append({"version": n, "at": datetime.now().isoformat(timespec="seconds"), "note": note})
    p = d / f"v{n:03d}.json"
    p.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    return p


def versions(record_id: str, runs_dir: Path | None = None) -> list[Path]:
    return sorted(((runs_dir or RUNS) / record_id).glob("v*.json"))


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))
