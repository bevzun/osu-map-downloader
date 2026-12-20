# Changelog

Language: [Українська](CHANGELOG.md) · **English** · [Русский](CHANGELOG.ru.md)

All notable changes to **osu! Map Downloader** are documented in this file.

---

## [v0.4.9] — 2026-12-20

### Fixed
- **osu!direct downloads (`osu://dl/...`):**
  - Switched URI scheme to `osu://dl/<set_id>` (falling back to `osu://b/<beatmap_id>` only when `set_id <= 0`) so osu! stable triggers an actual beatmapset download instead of just focusing the game window.
  - Fixed 64-bit Win32 `HANDLE` types in `is_osu_running()`, shortened the osu!direct timeout to `25 s`, and switch the rest of the queue to mirrors after `2` consecutive timeouts.
- **Download freeze after Cancel → Restart:**
  - When the primary mirror (`osu.direct`) is on a rate-limit cooldown (`429`), restarting a download now skips immediately to fallback mirrors (`nerinyan` → `beatconnect` → `sayobot`) instead of silently blocking for 60 seconds.
  - Cancel now immediately closes the active HTTP response, resets the paused flag, and waits briefly for the stopped thread so rapid Cancel → Start always succeeds cleanly.

---

## [v0.4.8] — 2026-12-20

### Added
- **Optional osu!direct (`osu://b/...`) downloads:**
  - Added a **«Download via osu!direct»** toggle for osu!supporter users: when osu! is running and the `osu://` protocol is registered, the downloader triggers `osu://b/<beatmap_id>` in-game and watches `Songs/` for the imported map.
  - Automatic fallback to community mirrors whenever osu! is closed, the protocol is unavailable, or a map times out (after 3 consecutive timeouts, the rest of the queue switches automatically to mirrors).
  - Shows a one-click **`⬇ osu!direct`** button on downloadable map cards when the toggle is enabled.

---

## [v0.4.7] — 2026-12-16

### Added
- **«My maps» full local osu! library tab (`osu!.db` + `Songs/`):**
  - Instead of showing only the overlap with the loaded pack, **My maps** now browses **all maps installed on your PC** (fast `osu!.db` parser supporting both `0x0C`/`0x0D` star formats plus `.osu`/`.osz` fallback, including local/unsubmitted maps).
  - Shows a live parenthetical comparison against the active player/pack — `(in pack A of B)`, an **`in pack`** badge, and a one-click **`Only from pack (N)`** toggle.
  - All filters (stars, length, mods, BPM/AR, patterns, style, search), local PP calculation, collections export, and `▶ In osu!` work directly across your local library.
- **Numeric map length range inputs (marathons > 10 min):**
  - Added **`min – max min`** inputs below the **Map length** slider accepting minutes (`15`, `1.5`, `30`) or `mm:ss` / `h:mm:ss` (`12:30`, `1:05:00`) with exact bounds well beyond 10 minutes.

---

## [v0.4.6] — 2026-12-16

### Added
- **Quick jump to installed maps in osu! (stable):**
  - Added a **`▶ In osu!`** button on already-downloaded map cards (and a compact **`▶`** button on each expanded difficulty).
  - Clicking copies the map title (or `title + diff`) to the clipboard and focuses the running **osu! (stable)** window (or launches `osu!.exe` if not running, skipping osu!lazer) — press `Ctrl+V` in Song Select to jump straight to the map.

---

## [v0.4.5] — 2026-12-16

### Fixed
- **Zero-console GUI auto-updater via `wscript.exe` (`apply_update.vbs`):**
  - Replaced `cmd.exe` + `powershell.exe` handoff with a pure GUI-subsystem Windows Script Host runner (`wscript.exe //B //Nologo`, UTF-16 encoded for full Unicode/Cyrillic path support), eliminating flashing or stuck dark console windows during self-updates.
  - Stripped inherited `NUITKA_*` onefile environment variables and set clean working directories so the newly updated `.exe` relaunches reliably (`updates\last_update.log` diagnostics, tightened `1.5s` shutdown watchdog).

---

## [v0.4.4] — 2026-12-16

### Added
- **Numeric star-rating range inputs (`min – max ★`):**
  - Added two compact numeric inputs directly below the **Difficulty (stars)** dual slider for precise decimal bounds (e.g. `5.25 – 11.5★`).
  - Full bidirectional sync between numeric inputs and slider thumbs, plus exact upper-bound filtering **above `10★`** (useful with `DT`).

---

## [v0.4.3] — 2026-12-16

### Fixed
- **Silent non-blocking auto-updater (`apply_update.cmd`):**
  - Fixed the updater hanging on a visible `find "<PID>"` console window by removing `DETACHED_PROCESS`, `tasklist | find`, and `timeout`, switching to silent `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP` + `SW_HIDE` + `DEVNULL` stdio with retryable `move /Y` and clean self-deletion.
  - Added a guaranteed exit watchdog (`os._exit(0)` after `2s`) in `install_update()` so the old `.exe` handle always releases promptly.

---

## [v0.4.2] — 2026-12-16

### Improved (Low-End PC Performance)
- **Stale query cancellation & single-flight filter coalescing:**
  - Rapid slider dragging and filter/mod toggling no longer queue up sequential intermediate searches — pending changes coalesce into the latest query only, aborting superseded Python scans mid-flight.
  - `settings.json` saves are debounced out of the hot path, initial list page size is `30` cards for faster DOM rendering, and background status refreshes pause during active filter interaction.
- **In-memory compact index & single-pass `Library.query()`:**
  - Added an immutable-snapshot RAM cache (`get_compact_index`, `pattern_mask` column, cached `mod_stars`) eliminating repeated SQLite queries and thousands of `json.loads()` calls per filter change.
  - Unified filtering and coverage counting into a single traversal of `sets` with cached lowercase search text (`_hay`).
- **Non-blocking mod SR updates & CPU-aware background throttling:**
  - Removed blocking thread `join()` in `calc_visible_sr()` and cached the `Songs/` directory index.
  - Local background indexers scale workers to CPU core count and yield briefly while the user is actively changing filters.

---

## [v0.4.1] — 2026-12-15

### Added & Improved
- **“To download” | “Already have” tabs & live download queue:**
  - Beatmaps already present in `Songs/` are always skipped when downloading and moved to a dedicated **“Already have”** tab.
  - Searching, filtering, and browsing run in parallel while downloading — newly filtered maps can be queued immediately with **“+ Add to queue”**, and the download log is collapsible.
- **Mod-recalculated star rating & length before expanding cards:**
  - Selecting a global mod (`NM / HD / HR / DT / EZ / HT / FL`) recalculates star ratings and map lengths directly on collapsed cards (instant estimate refined live by exact `rosu-pp-py`), and star-rating filters, length filters, and sorting apply to those mod values.
- **Single NM analysis powers all mods:**
  - Analyzing maps once in NM automatically computes exact effective **BPM** and **AR** across `HD / HR / DT / EZ / HT / FL` and mod combinations without re-analyzing per mod.
- **Faster pattern analysis & pre-baked starter index:**
  - Dual-host `.osu` fetching (`osu.direct` + `osu.ppy.sh`), multi-threaded worker pool, SQLite WAL with batched writes, primary-diff-first pass, and an actionable **“Analyze new”** prompt under pattern filters.
  - Pre-baked NM pattern index for **6,623** beatmapsets included in the built-in pack.

---

## [v0.4.0] — 2026-12-15

### Added
- **Mod-aware beatmap filtering (BAE v2):**
  - Filter beatmaps by effective **BPM** and **AR** under active mods (`NM` / `DT` / `HT` / `HR` / `EZ`).
  - Filter by objective beatmap patterns (**Jumps**, **Doubles / Triples**, **Bursts**, **Streams**, **Tech / Rhythm**).
  - Local background scanner indexing your installed `Songs/` into a versioned SQLite cache (`analysis_v2.sqlite`, zero network requests) plus an on-demand **“Analyze maps”** action.
  - Objective pattern badges (`jumps`, `2×`, `3×`, `bursts`, `streams`, `max`, `spacing`) inside expanded osu!standard beatmap rows.
- **Documentation:** Added interface preview screenshots and Telegram feedback channel link (`t.me/bevzun_osu`) to [`README.md`](README.md).

---

## [v0.3.3] — 2026-12-15

### Added
- **Strict per-language update notifications and changelogs:**
  - The floating update banner now displays release bullets **strictly in the selected app language** (`UA` / `EN` / `RU`), never falling back to another language or unlocalized summary text.
  - Clicking **“What's new”** or **“Changelog”** opens the dedicated translated changelog for the active language: [`CHANGELOG.md`](CHANGELOG.md) (Ukrainian), [`CHANGELOG.en.md`](CHANGELOG.en.md) (English), or [`CHANGELOG.ru.md`](CHANGELOG.ru.md) (Russian).

---

## [v0.3.2] — 2026-12-15

### Added
- Added **Russian UI language (`RU`)** (Ukrainian `UA` remains the default) with accurate East Slavic pluralization (`сет / сета / сетов`).
- Added `<!-- short-ru -->` release-note block support in the in-app updater toast.

---

## [v0.3.1] — 2026-12-15

### Added
- Dedicated full [`CHANGELOG.md`](CHANGELOG.md) history on GitHub + **“Changelog”** button under **Settings → About**.
- Concise structured release bullets directly inside the floating update banner so you can review changes before clicking **“Update now”**.
- Renamed the update banner button from “On GitHub” to **“What's new”**.

---

## [v0.3.0] — 2026-12-15

### Added
- **In-app update notifications & one-click self-updater:**
  - Automatic `releases/latest` check on startup (can be disabled in Settings).
  - **“Update now”**: downloads release archive with live progress bar, verifies **SHA-256**, atomically replaces `OsuMapDownloader.exe`, and restarts automatically.
  - Opt-out controls: **“Skip this version”**, dismiss until next launch (`✕`), and manual **“Check for updates”**.

---

## [v0.2.0] — 2026-12-15

### Added
- **osu! collections (`collection.db`):**
  - **“★ To collection”** modal to create or update collections (choose **only played / matching diffs** or all diffs in each set, plus merge or replace modes).
  - **“Auto-add to osu! collection”** toggle to update `collection.db` automatically after downloads finish.
  - Automatic `collection.db.bak` / `collection.db.orig.bak` backups and running `osu!.exe` detection.
- **osu! mirror-first `.osu` policy:**
  - `.osu` beatmap files for PP and style analysis are fetched from `osu.direct` first, falling back to `osu.ppy.sh` (`≤ 60 req/min`).

---

## [v0.1.0] — 2026-12-15

### Added
- Initial public Windows x64 release of **osu! Map Downloader** (compiled **Nuitka** binary with minified obfuscated web bundle, licensed *All Rights Reserved*).
- Built-in **8,471** beatmapsets played by `bevzun` with zero API setup + load any osu! player's played maps using your personal osu! OAuth key (encrypted via Windows DPAPI).
- Rich filters, **“Only played difficulties”** toggle, calibrated size estimation + HTTP `HEAD` refinement, multi-mirror downloading (`osu.direct → nerinyan → beatconnect → sayobot`).
- Expandable beatmap cards with local PP calculator (`rosu-pp-py` for `95/98/99/100%`) and mod toggles (`NM/HD/HR/DT/EZ/HT/FL`).
- Map style analyzer (`Aim / Streams / Technical / Hybrid`) and player playstyle badge next to username.
