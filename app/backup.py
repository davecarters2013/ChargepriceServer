"""Sicherung von Fahrtenbuch und Lade-Protokoll der App.

Der Server behält jeden Eintrag, den er einmal bekommen hat. Entfernt wird nur, was die App ausdrücklich als
gelöscht meldet – eine frisch installierte, leere App kann die Sicherung also nicht überschreiben.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import date, datetime, timezone
from pathlib import Path

logger = logging.getLogger("chargeprice.backup")

KINDS = ("trips", "charges")
KEEP_DAILY_COPIES = 30


def _empty() -> dict:
    return {"saved_at": None, "trips": [], "charges": []}


def _read(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if all(isinstance(data[kind], list) for kind in KINDS):
            return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _write(path: Path, data: dict) -> None:
    """Erst daneben schreiben, dann austauschen: ein Stromausfall hinterlässt nie eine halbe Datei."""
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class LogbookBackup:
    def __init__(self, data_dir: Path) -> None:
        self.dir = data_dir / "backup"
        self.path = self.dir / "logbook.json"

    def _daily_copies(self) -> list[Path]:
        return sorted(self.dir.glob("logbook-20*.json"), reverse=True)

    def load(self) -> dict:
        if self.path.exists():
            data = _read(self.path)
            if data is not None:
                return data
            logger.error("Sicherung %s ist beschädigt, nutze die letzte Tageskopie", self.path)
        for copy in self._daily_copies():
            data = _read(copy)
            if data is not None:
                return data
        return _empty()

    def save(self, incoming: dict[str, list[dict]], deleted: dict[str, list[str]]) -> dict:
        """Übernimmt neue und geänderte Einträge und liefert, wie viel jetzt gesichert ist."""
        self.dir.mkdir(parents=True, exist_ok=True)
        current = self.load()
        if self.path.exists() and _read(self.path) is None:
            os.replace(self.path, self.dir / f"defekt-{datetime.now():%Y%m%d-%H%M%S}.json")

        # Stand von vor der ersten Änderung des Tages aufheben
        copy = self.dir / f"logbook-{date.today().isoformat()}.json"
        if not copy.exists() and any(current[kind] for kind in KINDS):
            _write(copy, current)
            for old in self._daily_copies()[KEEP_DAILY_COPIES:]:
                old.unlink()

        updated: dict = {"saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        for kind in KINDS:
            entries = {e["id"]: e for e in current[kind]}
            entries.update({e["id"]: e for e in incoming[kind]})
            for entry_id in deleted[kind]:
                entries.pop(entry_id, None)
            updated[kind] = sorted(entries.values(), key=lambda e: e.get("timestampEpochMs") or 0, reverse=True)
        _write(self.path, updated)
        return summary(updated)


def summary(data: dict) -> dict:
    return {"saved_at": data.get("saved_at"), **{kind: len(data[kind]) for kind in KINDS}}
