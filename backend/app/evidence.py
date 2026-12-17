"""Evidence log: every approval decision, with a hash of the agent definition it applies to.

Records are chained (each one holds the hash of the previous record), so edits are detectable.
For production, write to immutable storage (for example Azure Blob Storage with a time-based retention policy).
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from .config import settings

_FILE = Path(__file__).resolve().parents[1] / settings.evidence_file


def _hash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def definition_hash(definition: dict) -> str:
    return _hash(definition)


def read_all() -> list[dict]:
    if not _FILE.exists():
        return []
    return [json.loads(line) for line in _FILE.read_text(encoding="utf-8").splitlines() if line.strip()]


def record(entry: dict) -> dict:
    records = read_all()
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **entry,
        "previous_hash": records[-1]["hash"] if records else None,
    }
    entry["hash"] = _hash(entry)
    with _FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
    return entry


def verify_chain(records: list[dict]) -> bool:
    previous = None
    for r in records:
        body = {k: v for k, v in r.items() if k != "hash"}
        if r.get("previous_hash") != previous or _hash(body) != r["hash"]:
            return False
        previous = r["hash"]
    return True
