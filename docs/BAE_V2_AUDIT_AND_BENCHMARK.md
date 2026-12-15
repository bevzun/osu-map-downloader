# BAE v2 Repository Audit, Architecture & Benchmark Report

Related issue: **#1 — BAE v2 — Antigravity implementation task**
Branch: `feature/advanced-map-analysis`

---

## 1. Repository Audit Summary

### Existing Modules Reviewed
- **`app/core/style_calc.py` (547 lines):**
  - Implements legacy osu!standard playstyle heuristic (`analyze_osu_style`) returning normalized `[aim, stream, tech]` percentages using `rosu-pp-py` difficulty/strains plus custom rhythm/slider heuristics.
  - Persistent store `StyleCache` (`styles_cache.json.gz`) is keyed solely by integer `beatmap_id`, so it cannot store multiple mod variants (`NM`, `DT`, `HR`, `HT`, `EZ`), does not track `.osu` `content_revision`, and has no `analyzer_version`.
- **`app/core/pp_calc.py` (336 lines):**
  - Thread-safe `PPCalculator` resolving `.osu` files (`_osu_cache`, `%APPDATA%/osu_cache`, local `Songs/`, mirror-first `osu.direct` -> `osu.ppy.sh/osu/`) and calculating `rosu-pp-py` SR/PP for `95/98/99/100%` across `VALID_MODS = ("HD", "HR", "DT", "EZ", "HT", "FL")`.
- **`app/core/library.py` (764 lines):**
  - `Library` manages either the bundled author list (`8,471` beatmapsets in `default_list.json.gz`) or any loaded osu! player's sets, filtering by `modes`, `sr`, `len`, `statuses`, `min_plays`, `search`, `video`, `skip_have`, `played_only`, and legacy `styles` / `style_min`, plus `collection_specs()` for `collection.db`.
- **`app/core/osu_api.py` (116 lines):**
  - Uses osu! API v2 `GET /users/{user_id}/beatmapsets/most_played` (`scope=public`), which returns beatmap + beatmapset summaries and playcount (`count`) only.
  - **Critical limitation:** `most_played` does **not** return accuracy, grades/ranks, mods used, pass/fail status, or score timestamps. Therefore, player "skill" cannot be measured as verified FC/rank performance from API `most_played` alone; upper-percentile difficulty capability must be clearly marked as inferred from playcount history rather than verified scores.
- **`tools/analyze_styles.py` (168 lines):**
  - Batch offline pre-computation tool writing legacy `[aim, stream, tech]` triples into `default_list.json.gz`.
- **`requirements.txt` & Packaging (`tools/build_exe.py`):**
  - Runtime dependencies are minimal: `pywebview>=6.0`, `requests>=2.31`, `rosu-pp-py>=4.0` (producing a `~12.9 MB` Nuitka `--onefile` `.exe`). Adding heavy ML stacks (`tensorflow`, `torch`, `onnxruntime`, `scikit-learn`) would inflate the executable by hundreds of MBs without user/owner approval.

---

## 2. Reference Repositories Audit

| Repository | License | Primary Stack / Deps | Audit Conclusion |
|---|---|---|---|
| `Ayreth/OsuMapMatcher` | **MIT** (2026 Ayreth) | Python (`rosu-pp-py`, `numpy`, optional `sklearn`/`usearch`) | Architectural primary inspiration: fixed named `FEATURE_SPEC`, mod-aware extraction, bounded robust scaling (`±5`), group-weighted distance, human-readable comparison explanations. |
| `Raregendary/SimpleBeatmapAnalyzer` | **MIT** (2023 Raregendary) | Rust (`rosu-pp`) | Architectural inspiration for objective 1/4-beat pattern counts (`doubles`, `triples`, `bursts`, `streams`, `deathstreams`, `longest_stream`) and edge-to-edge normalized spacing. |
| `AliKhairy/osu-beatmap-classifier` | **MIT** (2025 Ali Khairy) | Python (`tensorflow`, `scikit-learn`, `tf2onnx`, `onnx`) | Heavy ML deps not bundled; exposed via an optional classifier hook in `beatmap_features.py`. |
| `HaikonCF/BeatInsight` | `NOASSERTION` | C# | Research-only pending explicit license review; zero code copied. |
| `OliBomby/Mapperatorinator` | **MIT** | Python / PyTorch | Heavy spectrogram AI generation framework; research-only, zero code copied. |

---

## 3. Architecture Decisions (BAE v2)
- **Zero new runtime dependencies:** All feature extraction, bounded robust normalization, similarity scoring, SQLite persistence (`sqlite3`), and player preference-vs-skill analytics use Python 3.12 stdlib + the already-bundled `rosu-pp-py>=4.0`.
- **Dependency & package size impact:** **0 new pip packages (`+0 MB` third-party bloat)**. Runtime storage grows only in `%APPDATA%/OsuMapDownloader/analysis_v2.sqlite` as users analyze maps locally.
- **Versioned mod-aware SQLite cache (`analysis_v2.sqlite`):** Composite primary key `(difficulty_id, content_revision, mods, analyzer_version)` guarantees clean cache invalidation when any beatmap `.osu` file changes, a different mod combination is requested, or `ANALYZER_VERSION` bumps.
- **Preservation guarantee:** Existing PP calculation, downloading, mod toggles, `collection.db` export, updater, auth, and legacy `[aim, stream, tech]` style badges/filters remain intact.

---

## 4. Benchmark Results (`legacy` vs `BAE v2`)
*Pending execution of `tools/benchmark_bae.py` in Step 6.*
