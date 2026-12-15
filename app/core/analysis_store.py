"""Thread-safe SQLite store for versioned mod-aware beatmap features and saved player profiles."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .beatmap_features import (
    ANALYZER_VERSION,
    canonical_mods_str,
    content_revision,
    extract_beatmap_features,
)
from .paths import data_dir

_SCHEMA = """
CREATE TABLE IF NOT EXISTS beatmap_features (
    difficulty_id INTEGER NOT NULL,
    content_revision TEXT NOT NULL,
    mods TEXT NOT NULL,
    analyzer_version TEXT NOT NULL,
    set_id INTEGER NOT NULL DEFAULT 0,
    stars REAL NOT NULL DEFAULT 0.0,
    bpm_effective REAL NOT NULL DEFAULT 0.0,
    ar_effective REAL NOT NULL DEFAULT 0.0,
    cs_effective REAL NOT NULL DEFAULT 0.0,
    od_effective REAL NOT NULL DEFAULT 0.0,
    drain_time_s REAL NOT NULL DEFAULT 0.0,
    features_json TEXT NOT NULL,
    patterns_json TEXT NOT NULL,
    attributes_json TEXT NOT NULL,
    classifier_json TEXT,
    updated_at REAL NOT NULL,
    PRIMARY KEY (difficulty_id, content_revision, mods, analyzer_version)
);

CREATE INDEX IF NOT EXISTS idx_bf_diff_mods_ver
    ON beatmap_features (difficulty_id, mods, analyzer_version, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_bf_mods_ver_sr
    ON beatmap_features (mods, analyzer_version, stars, bpm_effective, ar_effective);

CREATE TABLE IF NOT EXISTS player_profiles (
    profile_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    user_id INTEGER NOT NULL DEFAULT 0,
    source_kind TEXT NOT NULL DEFAULT 'player',
    country TEXT NOT NULL DEFAULT '',
    avatar TEXT NOT NULL DEFAULT '',
    saved_at REAL NOT NULL,
    history_mode TEXT NOT NULL DEFAULT 'playcount_only',
    played_diffs_json TEXT NOT NULL,
    summary_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mod_stars (
    difficulty_id INTEGER NOT NULL,
    mods TEXT NOT NULL,
    stars REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (difficulty_id, mods)
);
"""


def _row_to_record(row: sqlite3.Row) -> dict:
    return {
        "difficulty_id": int(row["difficulty_id"]),
        "set_id": int(row["set_id"]),
        "content_revision": str(row["content_revision"]),
        "mods": str(row["mods"]),
        "analyzer_version": str(row["analyzer_version"]),
        "features": json.loads(row["features_json"]),
        "patterns": json.loads(row["patterns_json"]),
        "attributes": json.loads(row["attributes_json"]),
        "classifier": json.loads(row["classifier_json"]) if row["classifier_json"] else None,
        "updated_at": float(row["updated_at"]),
    }


class AnalysisStore:
    """Persistent SQLite cache keyed by (difficulty_id, content_revision, mods, analyzer_version)."""

    def __init__(self, path: Path | None = None):
        self.path = path if path is not None else (data_dir() / "analysis_v2.sqlite")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(_SCHEMA)

    @contextmanager
    def _connect(self):
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.path), timeout=30.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA synchronous=NORMAL;")
            try:
                yield conn
                conn.commit()
            finally:
                conn.close()

    def close(self):
        # Connections are opened per-operation so no lingering Windows file handle stays locked.
        pass

    def get(
        self,
        difficulty_id: int,
        content_rev: str,
        mods: str = "NM",
        analyzer_version: str = ANALYZER_VERSION,
    ) -> dict | None:
        mods_str = canonical_mods_str(mods)[0] if mods != "NM" else "NM"
        with self._connect() as conn:
            cur = conn.execute(
                """
                SELECT * FROM beatmap_features
                WHERE difficulty_id = ? AND content_revision = ? AND mods = ? AND analyzer_version = ?
                LIMIT 1
                """,
                (int(difficulty_id), str(content_rev), mods_str, str(analyzer_version)),
            )
            row = cur.fetchone()
            return _row_to_record(row) if row is not None else None

    def get_latest(
        self,
        difficulty_id: int,
        mods: str = "NM",
        analyzer_version: str = ANALYZER_VERSION,
    ) -> dict | None:
        mods_str = canonical_mods_str(mods)[0] if mods != "NM" else "NM"
        with self._connect() as conn:
            cur = conn.execute(
                """
                SELECT * FROM beatmap_features
                WHERE difficulty_id = ? AND mods = ? AND analyzer_version = ?
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (int(difficulty_id), mods_str, str(analyzer_version)),
            )
            row = cur.fetchone()
            return _row_to_record(row) if row is not None else None

    def get_many_latest(
        self,
        difficulty_ids: list[int] | set[int],
        mods: str = "NM",
        analyzer_version: str = ANALYZER_VERSION,
    ) -> dict[int, dict]:
        ids = sorted({int(x) for x in difficulty_ids if x})
        if not ids:
            return {}
        mods_str = canonical_mods_str(mods)[0] if mods != "NM" else "NM"
        out: dict[int, dict] = {}
        chunk_size = 500
        with self._connect() as conn:
            for idx in range(0, len(ids), chunk_size):
                chunk = ids[idx:idx + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                cur = conn.execute(
                    f"""
                    SELECT * FROM beatmap_features
                    WHERE difficulty_id IN ({placeholders})
                      AND mods = ? AND analyzer_version = ?
                    ORDER BY updated_at DESC
                    """,
                    (*chunk, mods_str, str(analyzer_version)),
                )
                for row in cur.fetchall():
                    bid = int(row["difficulty_id"])
                    if bid not in out:
                        out[bid] = _row_to_record(row)
        return out

    def analyzed_diff_ids(self, mods: str = "NM", analyzer_version: str = ANALYZER_VERSION) -> set[int]:
        mods_str = canonical_mods_str(mods)[0] if mods != "NM" else "NM"
        with self._connect() as conn:
            cur = conn.execute(
                "SELECT DISTINCT difficulty_id FROM beatmap_features WHERE mods = ? AND analyzer_version = ?",
                (mods_str, str(analyzer_version)),
            )
            return {int(row[0]) for row in cur.fetchall()}

    def put(self, record: dict) -> None:
        attrs = record.get("attributes") or {}
        now = float(record.get("updated_at") or time.time())
        clf = record.get("classifier")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO beatmap_features (
                    difficulty_id, content_revision, mods, analyzer_version,
                    set_id, stars, bpm_effective, ar_effective, cs_effective, od_effective, drain_time_s,
                    features_json, patterns_json, attributes_json, classifier_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(difficulty_id, content_revision, mods, analyzer_version) DO UPDATE SET
                    set_id = excluded.set_id,
                    stars = excluded.stars,
                    bpm_effective = excluded.bpm_effective,
                    ar_effective = excluded.ar_effective,
                    cs_effective = excluded.cs_effective,
                    od_effective = excluded.od_effective,
                    drain_time_s = excluded.drain_time_s,
                    features_json = excluded.features_json,
                    patterns_json = excluded.patterns_json,
                    attributes_json = excluded.attributes_json,
                    classifier_json = excluded.classifier_json,
                    updated_at = excluded.updated_at
                """,
                (
                    int(record["difficulty_id"]),
                    str(record["content_revision"]),
                    str(record["mods"]),
                    str(record["analyzer_version"]),
                    int(record.get("set_id") or 0),
                    float(attrs.get("stars") or 0.0),
                    float(attrs.get("bpm") or 0.0),
                    float(attrs.get("ar") or 0.0),
                    float(attrs.get("cs") or 0.0),
                    float(attrs.get("od") or 0.0),
                    float(attrs.get("drain_time_s") or 0.0),
                    json.dumps(record.get("features") or {}, separators=(",", ":")),
                    json.dumps(record.get("patterns") or {}, separators=(",", ":")),
                    json.dumps(attrs, separators=(",", ":")),
                    json.dumps(clf, separators=(",", ":")) if clf is not None else None,
                    now,
                ),
            )

    def put_many(self, records: list[dict]) -> None:
        if not records:
            return
        with self._connect() as conn:
            for record in records:
                attrs = record.get("attributes") or {}
                now = float(record.get("updated_at") or time.time())
                clf = record.get("classifier")
                conn.execute(
                    """
                    INSERT INTO beatmap_features (
                        difficulty_id, content_revision, mods, analyzer_version,
                        set_id, stars, bpm_effective, ar_effective, cs_effective, od_effective, drain_time_s,
                        features_json, patterns_json, attributes_json, classifier_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(difficulty_id, content_revision, mods, analyzer_version) DO UPDATE SET
                        set_id = excluded.set_id,
                        stars = excluded.stars,
                        bpm_effective = excluded.bpm_effective,
                        ar_effective = excluded.ar_effective,
                        cs_effective = excluded.cs_effective,
                        od_effective = excluded.od_effective,
                        drain_time_s = excluded.drain_time_s,
                        features_json = excluded.features_json,
                        patterns_json = excluded.patterns_json,
                        attributes_json = excluded.attributes_json,
                        classifier_json = excluded.classifier_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        int(record["difficulty_id"]),
                        str(record["content_revision"]),
                        str(record["mods"]),
                        str(record["analyzer_version"]),
                        int(record.get("set_id") or 0),
                        float(attrs.get("stars") or 0.0),
                        float(attrs.get("bpm") or 0.0),
                        float(attrs.get("ar") or 0.0),
                        float(attrs.get("cs") or 0.0),
                        float(attrs.get("od") or 0.0),
                        float(attrs.get("drain_time_s") or 0.0),
                        json.dumps(record.get("features") or {}, separators=(",", ":")),
                        json.dumps(record.get("patterns") or {}, separators=(",", ":")),
                        json.dumps(attrs, separators=(",", ":")),
                        json.dumps(clf, separators=(",", ":")) if clf is not None else None,
                        now,
                    ),
                )

    def query_candidates(
        self,
        *,
        mods: str = "NM",
        sr: tuple[float | None, float | None] | None = None,
        bpm: tuple[float | None, float | None] | None = None,
        ar: tuple[float | None, float | None] | None = None,
        analyzer_version: str = ANALYZER_VERSION,
        limit: int = 5000,
    ) -> list[dict]:
        mods_str = canonical_mods_str(mods)[0] if mods != "NM" else "NM"
        clauses = ["mods = ?", "analyzer_version = ?"]
        params: list = [mods_str, str(analyzer_version)]

        for col, rng in (("stars", sr), ("bpm_effective", bpm), ("ar_effective", ar)):
            if not rng:
                continue
            lo, hi = rng
            if lo is not None:
                clauses.append(f"{col} >= ?")
                params.append(float(lo))
            if hi is not None:
                clauses.append(f"{col} <= ?")
                params.append(float(hi))

        where = " AND ".join(clauses)
        params.append(int(limit))
        seen: set[int] = set()
        out: list[dict] = []
        with self._connect() as conn:
            cur = conn.execute(
                f"""
                SELECT * FROM beatmap_features
                WHERE {where}
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                params,
            )
            for row in cur.fetchall():
                bid = int(row["difficulty_id"])
                if bid in seen:
                    continue
                seen.add(bid)
                out.append(_row_to_record(row))
        return out

    def stats(self, analyzer_version: str = ANALYZER_VERSION) -> dict:
        with self._connect() as conn:
            total_rows = int(conn.execute("SELECT COUNT(*) FROM beatmap_features").fetchone()[0])
            current_rows = int(
                conn.execute(
                    "SELECT COUNT(*) FROM beatmap_features WHERE analyzer_version = ?",
                    (str(analyzer_version),),
                ).fetchone()[0]
            )
            profiles = int(conn.execute("SELECT COUNT(*) FROM player_profiles").fetchone()[0])
            return {
                "total_rows": total_rows,
                "current_version_rows": current_rows,
                "saved_profiles": profiles,
                "db_bytes": self.path.stat().st_size if self.path.exists() else 0,
            }

    # ---------- saved player profiles
    def save_profile(
        self,
        *,
        name: str,
        played_diffs: list[dict],
        summary: dict,
        user_id: int = 0,
        source_kind: str = "player",
        country: str = "",
        avatar: str = "",
        history_mode: str = "playcount_only",
        profile_id: str | None = None,
    ) -> dict:
        pid = profile_id or f"{source_kind}_{int(user_id or 0)}_{uuid.uuid4().hex[:8]}"
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO player_profiles (
                    profile_id, name, user_id, source_kind, country, avatar,
                    saved_at, history_mode, played_diffs_json, summary_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_id) DO UPDATE SET
                    name = excluded.name,
                    user_id = excluded.user_id,
                    source_kind = excluded.source_kind,
                    country = excluded.country,
                    avatar = excluded.avatar,
                    saved_at = excluded.saved_at,
                    history_mode = excluded.history_mode,
                    played_diffs_json = excluded.played_diffs_json,
                    summary_json = excluded.summary_json
                """,
                (
                    pid,
                    str(name or "Player"),
                    int(user_id or 0),
                    str(source_kind or "player"),
                    str(country or ""),
                    str(avatar or ""),
                    now,
                    str(history_mode or "playcount_only"),
                    json.dumps(played_diffs, ensure_ascii=False, separators=(",", ":")),
                    json.dumps(summary, ensure_ascii=False, separators=(",", ":")),
                ),
            )
        return {
            "profile_id": pid,
            "name": str(name or "Player"),
            "user_id": int(user_id or 0),
            "source_kind": str(source_kind or "player"),
            "country": str(country or ""),
            "avatar": str(avatar or ""),
            "saved_at": now,
            "history_mode": str(history_mode or "playcount_only"),
            "played_diffs": played_diffs,
            "summary": summary,
        }

    def get_profile(self, profile_id: str) -> dict | None:
        with self._connect() as conn:
            cur = conn.execute(
                "SELECT * FROM player_profiles WHERE profile_id = ?",
                (str(profile_id),),
            )
            row = cur.fetchone()
            if row is None:
                return None
            return {
                "profile_id": str(row["profile_id"]),
                "name": str(row["name"]),
                "user_id": int(row["user_id"]),
                "source_kind": str(row["source_kind"]),
                "country": str(row["country"]),
                "avatar": str(row["avatar"]),
                "saved_at": float(row["saved_at"]),
                "history_mode": str(row["history_mode"]),
                "played_diffs": json.loads(row["played_diffs_json"]),
                "summary": json.loads(row["summary_json"]),
            }

    def list_profiles(self) -> list[dict]:
        with self._connect() as conn:
            cur = conn.execute(
                "SELECT profile_id, name, user_id, source_kind, country, avatar, saved_at, history_mode, played_diffs_json, summary_json FROM player_profiles ORDER BY saved_at DESC"
            )
            out: list[dict] = []
            for row in cur.fetchall():
                diffs = json.loads(row["played_diffs_json"])
                out.append({
                    "profile_id": str(row["profile_id"]),
                    "name": str(row["name"]),
                    "user_id": int(row["user_id"]),
                    "source_kind": str(row["source_kind"]),
                    "country": str(row["country"]),
                    "avatar": str(row["avatar"]),
                    "saved_at": float(row["saved_at"]),
                    "history_mode": str(row["history_mode"]),
                    "diff_count": len(diffs),
                    "summary": json.loads(row["summary_json"]),
                })
            return out

    def delete_profile(self, profile_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM player_profiles WHERE profile_id = ?", (str(profile_id),))
            return cur.rowcount > 0

    def get_mod_stars(self, difficulty_ids: list[int] | set[int], mods: str) -> dict[int, float]:
        ids = sorted({int(x) for x in difficulty_ids if x})
        if not ids:
            return {}
        mods_key = str(mods or "NM")
        out: dict[int, float] = {}
        chunk_size = 500
        with self._connect() as conn:
            for idx in range(0, len(ids), chunk_size):
                chunk = ids[idx:idx + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                cur = conn.execute(
                    f"SELECT difficulty_id, stars FROM mod_stars WHERE mods = ? AND difficulty_id IN ({placeholders})",
                    (mods_key, *chunk),
                )
                for row in cur.fetchall():
                    out[int(row["difficulty_id"])] = round(float(row["stars"]), 2)
        return out

    def get_all_mod_stars(self, mods: str) -> dict[int, float]:
        mods_key = str(mods or "NM")
        if mods_key == "NM":
            return {}
        with self._connect() as conn:
            cur = conn.execute(
                "SELECT difficulty_id, stars FROM mod_stars WHERE mods = ?",
                (mods_key,),
            )
            return {int(row[0]): round(float(row[1]), 2) for row in cur.fetchall()}

    def put_mod_stars(self, entries: list[tuple[int, str, float]]) -> None:
        if not entries:
            return
        now = time.time()
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO mod_stars (difficulty_id, mods, stars, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(difficulty_id, mods) DO UPDATE SET
                    stars = excluded.stars,
                    updated_at = excluded.updated_at
                """,
                [(int(bid), str(m), round(float(sr), 2), now) for bid, m, sr in entries if bid],
            )


def get_or_extract(
    store: AnalysisStore | None,
    raw_bytes: bytes | None,
    *,
    difficulty_id: int,
    set_id: int = 0,
    mods=None,
    bm=None,
    da=None,
    ba=None,
    st=None,
    analyzer_version: str = ANALYZER_VERSION,
) -> tuple[dict | None, bool]:
    """Return (record, cache_hit) using versioned (difficulty_id, content_revision, mods, analyzer_version)."""
    if not raw_bytes or b"osu file format" not in raw_bytes[:256]:
        return None, False
    bid = int(difficulty_id or 0)
    mods_str = canonical_mods_str(mods)[0]
    rev = content_revision(raw_bytes)
    if store is not None and bid > 0:
        cached = store.get(bid, rev, mods=mods_str, analyzer_version=analyzer_version)
        if cached is not None:
            return cached, True

    rec = extract_beatmap_features(
        raw_bytes,
        difficulty_id=bid,
        set_id=set_id,
        mods=mods,
        bm=bm,
        da=da,
        ba=ba,
        st=st,
    )
    if rec is None:
        return None, False
    if store is not None and bid > 0:
        store.put(rec)
    return rec, False
