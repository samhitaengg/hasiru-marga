"""Append-only audit trail.

Every plan push (intent, ack, rejection), every degrade/restore, every
manual override is a line of JSONL with a UTC timestamp and a hash
chain (each record carries the previous record's hash), so the log is
tamper-evident -- the property a government operator will actually ask
about. Swap the file for Postgres later; the interface stays.
"""
from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


class AuditLog:
    def __init__(self, path: Optional[str | Path] = None):
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self._prev_hash = "genesis"
        self._mem: list[dict] = []  # kept even with file backing, for API reads
        if self.path and self.path.exists():
            for line in self.path.read_text().splitlines():
                rec = json.loads(line)
                self._mem.append(rec)
                self._prev_hash = rec["hash"]

    def write(self, event: str, **fields) -> dict:
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": event,
            **fields,
            "prev": self._prev_hash,
        }
        blob = json.dumps(rec, sort_keys=True).encode()
        rec["hash"] = hashlib.sha256(blob).hexdigest()[:16]
        with self._lock:
            self._prev_hash = rec["hash"]
            self._mem.append(rec)
            if self.path:
                with self.path.open("a") as f:
                    f.write(json.dumps(rec) + "\n")
        return rec

    def tail(self, n: int = 50) -> list[dict]:
        return self._mem[-n:]

    def verify_chain(self) -> bool:
        prev = "genesis"
        for rec in self._mem:
            body = {k: v for k, v in rec.items() if k != "hash"}
            if body.get("prev") != prev:
                return False
            blob = json.dumps(body, sort_keys=True).encode()
            if hashlib.sha256(blob).hexdigest()[:16] != rec["hash"]:
                return False
            prev = rec["hash"]
        return True
