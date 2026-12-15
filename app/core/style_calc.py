"""Approximate osu!standard mapping-style analyzer (Aim / Streams / Technical) and persistent cache."""
from __future__ import annotations

import gzip
import json
import math
import threading
from pathlib import Path

import rosu_pp_py as rosu

from .paths import data_dir

STYLE_KEYS = ("aim", "stream", "tech", "hybrid")

_SNAP_TARGETS = (
    (1, 0.125),
    (2, 0.1667),
    (3, 0.25),
    (4, 0.3333),
    (5, 0.5),
    (6, 0.6667),
    (7, 0.75),
    (8, 1.0),
    (9, 1.5),
    (10, 2.0),
)


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if x < lo else (hi if x > hi else x)


def _normalize_triple(a: float, s: float, t: float) -> list[int]:
    """Normalize three non-negative weights into ints summing to exactly 100."""
    vals = [max(0.0, float(a)), max(0.0, float(s)), max(0.0, float(t))]
    tot = sum(vals)
    if tot <= 0:
        return [34, 33, 33]
    scaled = [v / tot * 100.0 for v in vals]
    ints = [int(round(v)) for v in scaled]
    diff = 100 - sum(ints)
    if diff != 0:
        idx = max(range(3), key=lambda i: scaled[i])
        ints[idx] = max(0, ints[idx] + diff)
    # Guard against rare negative remainder adjustment
    if sum(ints) != 100:
        idx = max(range(3), key=lambda i: ints[i])
        ints[idx] += 100 - sum(ints)
    return ints


def dominant_style(aim: int, stream: int, tech: int) -> str:
    """Determine dominant style label ('aim', 'stream', 'tech', or 'hybrid')."""
    ranked = sorted(
        (("aim", int(aim)), ("stream", int(stream)), ("tech", int(tech))),
        key=lambda x: x[1],
        reverse=True,
    )
    top_key, top_val = ranked[0]
    _, second_val = ranked[1]
    if top_val >= 45 and (top_val - second_val) >= 8:
        return top_key
    return "hybrid"


def style_dict(triple: list[int] | tuple[int, int, int] | None) -> dict | None:
    """Convert a [aim, stream, tech] triple into a validated dict with dominant label."""
    if not isinstance(triple, (list, tuple)) or len(triple) != 3:
        return None
    try:
        vals = [float(triple[0]), float(triple[1]), float(triple[2])]
    except (TypeError, ValueError):
        return None
    if any(math.isnan(v) or math.isinf(v) for v in vals):
        return None
    a, s, t = _normalize_triple(vals[0], vals[1], vals[2])
    return {"aim": a, "stream": s, "tech": t, "dom": dominant_style(a, s, t)}


def style_matches(triple: list[int] | tuple[int, int, int] | None, wanted_styles: set[str], min_pct: int = 45) -> bool:
    """Return True if a style triple matches any selected style filter."""
    if not wanted_styles:
        return True
    if not isinstance(triple, (list, tuple)) or len(triple) != 3:
        return False
    try:
        a, s, t = int(triple[0]), int(triple[1]), int(triple[2])
    except (TypeError, ValueError):
        return False
    if "aim" in wanted_styles and a >= min_pct:
        return True
    if "stream" in wanted_styles and s >= min_pct:
        return True
    if "tech" in wanted_styles and t >= min_pct:
        return True
    if "hybrid" in wanted_styles and dominant_style(a, s, t) == "hybrid":
        return True
    return False


def player_archetype(aim: int, stream: int, tech: int) -> str:
    """Classify an aggregated player profile (aim, stream, tech) into an archetype key."""
    if aim >= 48 and aim - max(stream, tech) >= 10:
        return "aim"
    if stream >= 46 and stream - max(aim, tech) >= 10:
        return "stream"
    if tech >= 45 or (tech >= 40 and tech >= max(aim, stream) - 2):
        return "tech"
    if aim >= 38 and stream >= 35 and tech < 28:
        return "aim_stream"
    if aim >= 38 and tech >= 28 and stream < 32:
        return "aim_tech"
    if stream >= 35 and tech >= 28 and aim < 35:
        return "stream_tech"
    return "allround"


def classify_player_style(samples: list[tuple[list[int] | tuple[int, int, int], float]], total_count: int) -> dict | None:
    """Aggregate weighted [aim, stream, tech] map samples into a player playstyle summary."""
    if total_count <= 0 and not samples:
        return None
    if not samples:
        return {
            "aim": 0,
            "stream": 0,
            "tech": 0,
            "dom": "hybrid",
            "archetype": "none",
            "analyzed": 0,
            "total": int(total_count),
        }
    sa = ss = st = 0.0
    valid = 0
    for triple, weight in samples:
        sd = style_dict(triple)
        if sd is None:
            continue
        w = max(0.01, float(weight))
        sa += sd["aim"] * w
        ss += sd["stream"] * w
        st += sd["tech"] * w
        valid += 1
    if valid == 0:
        return {
            "aim": 0,
            "stream": 0,
            "tech": 0,
            "dom": "hybrid",
            "archetype": "none",
            "analyzed": 0,
            "total": int(total_count),
        }
    a, s, tc = _normalize_triple(sa, ss, st)
    return {
        "aim": a,
        "stream": s,
        "tech": tc,
        "dom": dominant_style(a, s, tc),
        "archetype": player_archetype(a, s, tc),
        "analyzed": valid,
        "total": int(max(total_count, valid)),
    }


def _parse_osu_features(raw_bytes: bytes, clock_rate: float, cs: float, sm: float) -> dict | None:
    """Extract rhythm, spacing, stream/burst run, and slider complexity features from .osu bytes."""
    text = raw_bytes.decode("utf-8", errors="ignore")
    sec = ""
    uninh: list[tuple[float, float]] = []
    inh: list[tuple[float, float]] = []
    objs: list[tuple[float, float, float, float, float, bool, str, int, int, float]] = []

    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("//"):
            continue
        if s.startswith("[") and s.endswith("]"):
            sec = s[1:-1].lower()
            continue
        if sec == "timingpoints":
            p = s.split(",")
            if len(p) < 2:
                continue
            try:
                t = float(p[0])
                bl = float(p[1])
                un = int(p[6]) if len(p) > 6 else (1 if bl > 0 else 0)
            except ValueError:
                continue
            if un == 1 and bl > 0:
                uninh.append((t, bl))
            elif bl < 0:
                inh.append((t, _clamp(-100.0 / bl, 0.1, 10.0)))
        elif sec == "hitobjects":
            p = s.split(",")
            if len(p) < 4:
                continue
            try:
                x = float(p[0])
                y = float(p[1])
                t = float(p[2])
                tp = int(p[3])
            except ValueError:
                continue
            if tp & 8:  # spinner
                continue
            is_sl = bool(tp & 2)
            end_x, end_y = x, y
            ctype = "L"
            n_anc = 0
            slides = 1
            plen = 0.0
            if is_sl and len(p) >= 8:
                cparts = p[5].split("|")
                ctype = cparts[0] if cparts else "L"
                n_anc = max(0, len(cparts) - 1)
                try:
                    slides = max(1, int(p[6]))
                    plen = max(0.0, float(p[7]))
                except ValueError:
                    pass
                if slides % 2 == 1 and len(cparts) >= 2 and ":" in cparts[-1]:
                    xy = cparts[-1].split(":", 1)
                    try:
                        end_x = float(xy[0])
                        end_y = float(xy[1])
                    except ValueError:
                        end_x, end_y = x, y
            objs.append((x, y, end_x, end_y, t, is_sl, ctype, n_anc, slides, plen))

    if len(objs) < 5:
        return None

    uninh.sort(key=lambda item: item[0])
    inh.sort(key=lambda item: item[0])
    objs.sort(key=lambda item: item[4])
    if not uninh:
        uninh = [(0.0, 333.333)]

    bpm_changes = sum(
        1 for i in range(1, len(uninh))
        if abs(uninh[i][1] - uninh[i - 1][1]) / max(1.0, uninh[i - 1][1]) > 0.04
    )
    sv_changes = sum(
        1 for i in range(1, len(inh))
        if abs(inh[i][1] - inh[i - 1][1]) / max(0.1, inh[i - 1][1]) > 0.15
    )

    radius = max(12.0, 54.4 - 4.48 * cs)
    n = len(objs)

    # Precompute local beat_length & SV at each object with O(N + T) advancing pointers
    local_bl: list[float] = [uninh[0][1]] * n
    complex_sl = 0
    u_idx = 0
    i_idx = 0
    cur_bl = uninh[0][1]
    cur_sv = 1.0
    n_uninh = len(uninh)
    n_inh = len(inh)

    for idx, (_x, _y, _ex, _ey, t, is_sl, ctype, n_anc, slides, plen) in enumerate(objs):
        while u_idx + 1 < n_uninh and uninh[u_idx + 1][0] <= t + 1.0:
            u_idx += 1
            cur_bl = uninh[u_idx][1]
        while i_idx < n_inh and inh[i_idx][0] <= t + 1.0:
            cur_sv = inh[i_idx][1]
            i_idx += 1
        local_bl[idx] = cur_bl

        if is_sl:
            vel = sm * cur_sv
            dur = (plen / (100.0 * vel)) * cur_bl if vel > 0 else cur_bl
            is_curved = ctype in ("B", "P", "C") and n_anc >= 2
            is_repeat = slides >= 2
            is_fast = vel >= 2.2 or (dur < cur_bl * 0.42 and plen > 45.0)
            if is_curved or is_repeat or is_fast:
                complex_sl += 1

    stream_objs = 0.0
    stream_time = 0.0
    burst_objs = 0.0
    burst_time = 0.0
    double_count = 0
    jump_steps = 0.0
    jump_time = 0.0
    active_time = 0.0
    odd_rhythm = 0
    rhythm_changes = 0
    valid_steps = 0
    prev_snap: int | None = None

    run_steps = 0
    run_speed_sum = 0.0
    run_time = 0.0

    def flush_run():
        nonlocal stream_objs, stream_time, burst_objs, burst_time, double_count
        nonlocal run_steps, run_speed_sum, run_time
        if run_steps >= 1:
            avg_sw = run_speed_sum / run_steps
            objs_in_run = run_steps + 1
            if objs_in_run >= 5:
                stream_objs += objs_in_run * avg_sw * (1.15 if objs_in_run >= 9 else 1.0)
                stream_time += run_time * avg_sw
            elif objs_in_run >= 3:
                burst_objs += objs_in_run * avg_sw
                burst_time += run_time * avg_sw
            else:
                double_count += 1
        run_steps = 0
        run_speed_sum = 0.0
        run_time = 0.0

    for i in range(1, n):
        _x0, _y0, ex0, ey0, t0 = objs[i - 1][:5]
        x1, y1, _ex1, _ey1, t1 = objs[i][:5]
        dt = t1 - t0
        if dt <= 1.0 or dt > 1200.0:
            flush_run()
            prev_snap = None
            continue

        bl = local_bl[i - 1]
        ratio = dt / max(1.0, bl)
        dt_eff = dt / clock_rate
        dist = math.hypot(x1 - ex0, y1 - ey0)
        ndist = dist / (2.0 * radius)
        valid_steps += 1
        active_time += dt_eff

        snap: int | None = None
        for code, val in _SNAP_TARGETS:
            if abs(ratio - val) <= max(0.035, val * 0.10):
                snap = code
                break

        if snap in (1, 2, 4, 6, 7) or (snap is None and ratio < 2.2):
            odd_rhythm += 1
        if prev_snap is not None and snap != prev_snap:
            if not ({prev_snap, snap} <= {5, 8}):
                rhythm_changes += 1
        prev_snap = snap

        if ratio <= 0.34 and dt_eff <= 128.0:
            sw = _clamp((132.0 - dt_eff) / 48.0, 0.15, 1.0)
            run_steps += 1
            run_speed_sum += sw
            run_time += dt_eff
        else:
            flush_run()
            if 0.38 <= ratio <= 0.75 and ndist >= 1.35:
                jw = _clamp((ndist - 1.1) / 2.2, 0.2, 1.4)
                jump_steps += jw
                jump_time += dt_eff * _clamp((ndist - 1.0) / 1.8, 0.35, 1.25)

    flush_run()

    vs = max(1, valid_steps)
    at = max(1.0, active_time)
    stream_frac = (
        0.5 * _clamp((stream_objs + 0.45 * burst_objs) / n, 0.0, 1.1)
        + 0.5 * _clamp((stream_time + 0.45 * burst_time) / at * 1.15, 0.0, 1.1)
    )
    jump_frac = (
        0.5 * _clamp(jump_steps / vs, 0.0, 1.1)
        + 0.5 * _clamp(jump_time / at * 1.15, 0.0, 1.1)
    )

    return {
        "n": n,
        "stream_frac": stream_frac,
        "jump_frac": jump_frac,
        "odd_frac": odd_rhythm / vs,
        "rchange_frac": rhythm_changes / vs,
        "double_frac": double_count / vs,
        "csl_ratio": complex_sl / n,
        "bpm_changes": bpm_changes,
        "sv_changes": sv_changes,
    }


def analyze_osu_style(
    raw_bytes: bytes | None,
    *,
    bm=None,
    da=None,
    ba=None,
    st=None,
    mod_bits: int = 0,
) -> list[int] | None:
    """Return [aim_pct, stream_pct, tech_pct] summing to 100 for osu!standard, or None."""
    if not raw_bytes or b"osu file format" not in raw_bytes[:256]:
        return None
    try:
        if bm is None:
            bm = rosu.Beatmap(bytes=raw_bytes)
        if bm.is_suspicious() or bm.mode != rosu.GameMode.Osu:
            return None

        if da is None:
            da = rosu.Difficulty(mods=mod_bits, lazer=False).calculate(bm)
        if ba is None:
            ba = rosu.BeatmapAttributesBuilder(map=bm, mods=mod_bits).build()
        if st is None:
            st = rosu.Difficulty(mods=mod_bits, lazer=False).strains(bm)

        clock = float(getattr(ba, "clock_rate", 1.0) or 1.0)
        if clock <= 0:
            clock = 1.0
        cs = float(getattr(ba, "cs", 4.0) or 4.0)
        ar = float(getattr(ba, "ar", 9.0) or 9.0)
        sm = float(getattr(bm, "slider_multiplier", 1.4) or 1.4)

        feat = _parse_osu_features(raw_bytes, clock, cs, sm)
        if feat is None:
            return None

        aim = float(getattr(da, "aim", 0.0) or 0.0)
        speed = float(getattr(da, "speed", 0.0) or 0.0)
        sl_fac = _clamp(
            float(da.slider_factor if getattr(da, "slider_factor", None) is not None else 1.0),
            0.35,
            1.0,
        )
        aim_pure = aim * sl_fac
        aim_twsf = float(getattr(da, "aim_top_weighted_slider_factor", 0.0) or 0.0)
        spd_nc = float(getattr(da, "speed_note_count", 0.0) or 0.0)
        stars = float(getattr(da, "stars", 0.0) or 0.0)

        tot_as = max(0.01, aim_pure + speed)
        rosu_aim_share = _clamp((aim_pure / tot_as - 0.30) / 0.42, 0.0, 1.0)
        rosu_spd_share = _clamp((speed / tot_as - 0.32) / 0.38, 0.0, 1.0)

        s_aim = getattr(st, "aim_no_sliders", None) or getattr(st, "aim", None) or []
        s_spd = getattr(st, "speed", None) or []
        sec_aim_dom, sec_spd_dom, sec_active = 0, 0, 0
        if s_aim and s_spd:
            thr_a = max(s_aim) * 0.25
            thr_s = max(s_spd) * 0.25
            for a_val, sp_val in zip(s_aim, s_spd):
                if a_val < thr_a and sp_val < thr_s:
                    continue
                sec_active += 1
                if a_val > sp_val * 1.15:
                    sec_aim_dom += 1
                elif sp_val > a_val * 0.95:
                    sec_spd_dom += 1
        strain_aim_share = sec_aim_dom / max(1, sec_active)
        strain_spd_share = sec_spd_dom / max(1, sec_active)

        n = feat["n"]
        stream_frac = feat["stream_frac"]
        jump_frac = feat["jump_frac"]

        rosu_sl_tech = _clamp((1.0 - sl_fac) / 0.22, 0.0, 1.3) + _clamp((aim_twsf - 0.7) / 2.2, 0.0, 0.8)
        osu_sl_tech = _clamp(feat["csl_ratio"] / 0.38, 0.0, 1.2)
        rhythm_tech = (
            _clamp(feat["odd_frac"] / 0.20, 0.0, 1.3) * 0.72
            + _clamp(feat["rchange_frac"] / 0.34, 0.0, 1.3) * 0.65
            + _clamp(feat["double_frac"] / 0.12, 0.0, 0.7) * 0.35
        )
        sv_tech = (
            _clamp(feat["sv_changes"] / max(4.0, n / 25.0), 0.0, 0.6)
            + _clamp(feat["bpm_changes"] / 4.0, 0.0, 0.4)
        )
        exp_ar = min(9.2, 5.2 + stars * 0.65)
        read_tech = _clamp((exp_ar - ar) / 2.5, 0.0, 0.45) if stars >= 3.8 else 0.0

        raw_aim = 0.08 + 0.50 * rosu_aim_share + 0.40 * _clamp(jump_frac, 0.0, 1.0) + 0.18 * strain_aim_share
        raw_stream = (
            0.06
            + 0.42 * rosu_spd_share
            + 0.52 * _clamp(stream_frac, 0.0, 1.0)
            + 0.18 * strain_spd_share
            + 0.08 * _clamp(spd_nc / max(1.0, n), 0.0, 1.0) * _clamp(stream_frac * 2.0, 0.0, 1.0)
        )
        raw_tech = (
            0.05
            + 0.44 * rosu_sl_tech
            + 0.34 * osu_sl_tech
            + 0.48 * rhythm_tech
            + 0.20 * sv_tech
            + 0.18 * read_tech
        )

        return _normalize_triple(raw_aim, raw_stream, raw_tech)
    except Exception:
        return None


class StyleCache:
    """Persistent map of beatmap_id -> [aim_pct, stream_pct, tech_pct] in %APPDATA%."""

    def __init__(self, path: Path | None = None):
        self.path = path if path is not None else (data_dir() / "styles_cache.json.gz")
        self.styles: dict[int, list[int]] = {}
        self.lock = threading.Lock()
        self._save_lock = threading.Lock()
        self.dirty = False
        try:
            with gzip.open(self.path, "rt", encoding="utf-8") as f:
                js = json.load(f)
            for k, v in (js.get("styles") or {}).items():
                sd = style_dict(v)
                if sd is not None:
                    self.styles[int(k)] = [sd["aim"], sd["stream"], sd["tech"]]
        except Exception:
            pass

    def get(self, beatmap_id: int) -> list[int] | None:
        with self.lock:
            v = self.styles.get(int(beatmap_id))
            return list(v) if v is not None else None

    def put(self, beatmap_id: int, triple: list[int] | tuple[int, int, int]):
        sd = style_dict(triple)
        if sd is None:
            return
        norm = [sd["aim"], sd["stream"], sd["tech"]]
        with self.lock:
            self.styles[int(beatmap_id)] = norm
            self.dirty = True

    def absorb(self, sets: list[dict]):
        """Pre-fill styles from a bundled set list without overwriting fresher entries."""
        with self.lock:
            for s in sets:
                for d in s.get("diffs") or []:
                    bid = d.get("id")
                    st = d.get("st")
                    if bid and st and int(bid) not in self.styles:
                        sd = style_dict(st)
                        if sd is not None:
                            self.styles[int(bid)] = [sd["aim"], sd["stream"], sd["tech"]]

    def save(self, force: bool = False):
        with self._save_lock:
            with self.lock:
                if not (self.dirty or force):
                    return
                snap = {"styles": {str(k): v for k, v in self.styles.items()}}
                self.dirty = False
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            with gzip.open(tmp, "wt", encoding="utf-8") as f:
                json.dump(snap, f, ensure_ascii=False, separators=(",", ":"))
            tmp.replace(self.path)
