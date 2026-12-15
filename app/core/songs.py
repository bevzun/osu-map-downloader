"""Scanning the osu! Songs folder for sets that are already installed."""
from __future__ import annotations

import os
import re
from pathlib import Path

_ID = re.compile(r"^n?(\d+)")
_OSU_SET_ID = re.compile(r"^BeatmapSetID:\s*(\d+)")


def _set_id_from_osu(folder: Path) -> int | None:
    try:
        with os.scandir(folder) as it:
            for e in it:
                if e.is_file() and e.name.lower().endswith(".osu"):
                    with open(e.path, "r", encoding="utf-8", errors="ignore") as f:
                        for i, line in enumerate(f):
                            if i >= 60:
                                break
                            m = _OSU_SET_ID.match(line.strip())
                            if m:
                                return int(m.group(1))
                    return None
    except OSError:
        pass
    return None


def scan_have(folder: str | Path | None) -> tuple[set[int], set[int]]:
    """Returns (installed set ids, ids of .osz files osu! failed to import)."""
    have: set[int] = set()
    failed: set[int] = set()
    if not folder:
        return have, failed
    folder = Path(folder)
    if not folder.is_dir():
        return have, failed
    try:
        with os.scandir(folder) as it:
            for e in it:
                m = _ID.match(e.name)
                if m:
                    if e.is_dir() or e.name.lower().endswith(".osz"):
                        have.add(int(m.group(1)))
                elif e.is_dir() and e.name.lower() != "failed":
                    sid = _set_id_from_osu(Path(e.path))
                    if sid:
                        have.add(sid)
    except OSError:
        pass
    fdir = folder / "Failed"
    if fdir.is_dir():
        for e in fdir.iterdir():
            m = _ID.match(e.name)
            if m:
                failed.add(int(m.group(1)))
    return have, failed
