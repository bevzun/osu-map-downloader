"""Versioned, mod-aware structural beatmap feature extractor (BAE v2).

Retains attribution to MIT-licensed reference concepts documented in THIRD_PARTY_NOTICES.md.
Uses only Python stdlib + rosu-pp-py so zero heavy ML dependencies are required at runtime.
"""
from __future__ import annotations

import hashlib
import math
import re
import statistics
import threading
from typing import Callable

import rosu_pp_py as rosu

from .pp_calc import normalize_mods
from .style_calc import analyze_osu_style

ANALYZER_VERSION = "bae-v2.0"

_SNAP_TARGETS = (
    ("1/8", 0.125),
    ("1/6", 0.1667),
    ("1/4", 0.25),
    ("1/3", 0.3333),
    ("1/2", 0.5),
    ("2/3", 0.6667),
    ("3/4", 0.75),
    ("1/1", 1.0),
    ("3/2", 1.5),
    ("2/1", 2.0),
)

# (feature_name, group, default_center, default_scale)
# Values are read strictly by name in feature_vector() to prevent positional drift.
FEATURE_SPEC: tuple[tuple[str, str, float, float], ...] = (
    # Difficulty & strain distribution
    ("stars", "difficulty", 5.2, 1.8),
    ("aim_strain_p50", "difficulty", 1.8, 0.8),
    ("aim_strain_p90", "difficulty", 2.8, 1.2),
    ("speed_strain_p50", "difficulty", 1.5, 0.7),
    ("speed_strain_p90", "difficulty", 2.4, 1.1),
    ("aim_speed_ratio", "difficulty", 0.55, 0.15),
    ("drain_time_s", "difficulty", 120.0, 75.0),
    ("note_density", "difficulty", 4.5, 2.2),
    # Mod-adjusted beatmap attributes
    ("bpm_effective", "attributes", 180.0, 40.0),
    ("ar_effective", "attributes", 9.2, 0.9),
    ("cs_effective", "attributes", 4.0, 0.6),
    ("od_effective", "attributes", 8.5, 1.0),
    ("slider_ratio", "attributes", 0.35, 0.18),
    ("slider_velocity_p90", "attributes", 2.0, 0.9),
    # Objective geometric & run patterns
    ("jump_density", "patterns", 0.35, 0.22),
    ("double_density", "patterns", 0.04, 0.04),
    ("triple_density", "patterns", 0.03, 0.03),
    ("burst_density", "patterns", 0.02, 0.025),
    ("stream_density", "patterns", 0.01, 0.018),
    ("max_stream_len", "patterns", 8.0, 12.0),
    ("stream_note_ratio", "patterns", 0.15, 0.22),
    ("jump_spacing_norm_p50", "patterns", 1.8, 0.9),
    ("jump_spacing_norm_p90", "patterns", 3.1, 1.3),
    ("stream_spacing_norm_p50", "patterns", 0.9, 0.6),
    ("spacing_cv", "patterns", 0.65, 0.35),
    # Rhythm & angular structure
    ("odd_snap_ratio", "rhythm", 0.08, 0.12),
    ("rhythm_change_ratio", "rhythm", 0.25, 0.16),
    ("sharp_angle_ratio", "rhythm", 0.32, 0.20),
    ("angle_median_deg", "rhythm", 75.0, 38.0),
    ("bpm_change_density", "rhythm", 0.02, 0.05),
    ("sv_change_density", "rhythm", 0.08, 0.15),
    ("complex_slider_ratio", "rhythm", 0.12, 0.14),
)

FEATURE_NAMES: tuple[str, ...] = tuple(spec[0] for spec in FEATURE_SPEC)
GROUP_NAMES: tuple[str, ...] = ("difficulty", "attributes", "patterns", "rhythm")
PATTERN_KEYS: tuple[str, ...] = ("jumps", "doubles_triples", "bursts", "streams", "tech")
FEATURE_META: dict[str, tuple[str, float, float]] = {
    name: (group, center, scale) for name, group, center, scale in FEATURE_SPEC
}

_BEATMAP_ID_RE = re.compile(rb"^BeatmapID:\s*(\d+)\s*$", re.M)
_BEATMAPSET_ID_RE = re.compile(rb"^BeatmapSetID:\s*(\d+)\s*$", re.M)

_classifier_lock = threading.Lock()
_optional_classifier: Callable[[bytes, dict, str], dict | None] | None = None


def register_classifier(fn: Callable[[bytes, dict, str], dict | None] | None) -> None:
    """Register or clear an optional lightweight classifier callback (not bundled by default)."""
    global _optional_classifier
    with _classifier_lock:
        _optional_classifier = fn


def get_classifier() -> Callable[[bytes, dict, str], dict | None] | None:
    with _classifier_lock:
        return _optional_classifier


def content_revision(raw_bytes: bytes) -> str:
    """Deterministic SHA-256 content revision digest for raw .osu file bytes."""
    return hashlib.sha256(raw_bytes).hexdigest()


def canonical_mods_str(mods=None) -> tuple[str, list[str], int]:
    """Return canonical mod string ('NM' or e.g. 'HDHRDT'), acronym list, and bitmask."""
    norm_mods, mod_bits = normalize_mods(mods)
    return ("".join(norm_mods) if norm_mods else "NM"), norm_mods, mod_bits


def adjust_bpm_ar_for_mods(bpm_nm: float, ar_nm: float, mods=None) -> tuple[float, float]:
    """Convert NM (BPM, AR) to mod-adjusted effective (BPM, AR) using exact osu! preempt rules."""
    _, norm_mods, _ = canonical_mods_str(mods)
    clock = 1.5 if "DT" in norm_mods else (0.75 if "HT" in norm_mods else 1.0)
    bpm_eff = round(float(bpm_nm or 0.0) * clock, 1)
    ar_base = float(ar_nm or 0.0)
    if "HR" in norm_mods:
        ar_base = min(10.0, ar_base * 1.4)
    elif "EZ" in norm_mods:
        ar_base = max(0.0, ar_base * 0.5)
    preempt = (1800.0 - 120.0 * ar_base) if ar_base < 5.0 else (1950.0 - 150.0 * ar_base)
    preempt_eff = preempt / clock
    ar_eff = (1800.0 - preempt_eff) / 120.0 if preempt_eff > 1200.0 else (1950.0 - preempt_eff) / 150.0
    return bpm_eff, round(ar_eff, 2)


def feature_vector(features: dict[str, float]) -> list[float]:
    """Read feature values strictly by FEATURE_NAMES order."""
    return [float(features.get(name, 0.0) or 0.0) for name in FEATURE_NAMES]


def _clamp(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else (hi if x > hi else x)


def _safe_float(val, default: float = 0.0) -> float:
    try:
        f = float(val)
        return default if (math.isnan(f) or math.isinf(f)) else f
    except Exception:
        return default


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = _clamp(q, 0.0, 1.0) * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def _strain_p50_p90(series) -> tuple[float, float]:
    if not series:
        return 0.0, 0.0
    vals = sorted(float(x) for x in series if _safe_float(x, -1.0) > 0.0)
    if not vals:
        return 0.0, 0.0
    return _quantile(vals, 0.50), _quantile(vals, 0.90)


def _parse_and_measure_geometry(
    raw_bytes: bytes,
    *,
    clock_rate: float,
    cs_eff: float,
    slider_multiplier: float,
    hr_flip: bool,
) -> dict | None:
    text = raw_bytes.decode("utf-8", errors="ignore")
    sec = ""
    uninh: list[tuple[float, float]] = []
    inh: list[tuple[float, float]] = []
    # (x, y, end_x, end_y, t, is_sl, ctype, n_anc, slides, plen)
    objs: list[tuple[float, float, float, float, float, bool, str, int, int, float]] = []
    slider_count = 0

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
            if hr_flip:
                y = 384.0 - y
            is_sl = bool(tp & 2)
            if is_sl:
                slider_count += 1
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
                        if hr_flip:
                            end_y = 384.0 - end_y
                    except ValueError:
                        end_x, end_y = x, y
            objs.append((x, y, end_x, end_y, t, is_sl, ctype, n_anc, slides, plen))

    if len(objs) < 8:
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

    radius = max(12.0, 54.4 - 4.48 * cs_eff)
    diameter = 2.0 * radius
    n = len(objs)

    local_bl: list[float] = [uninh[0][1]] * n
    sv_values: list[float] = []
    bpm_counts: dict[float, int] = {}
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
        eff_bpm_local = round((60000.0 / max(1.0, cur_bl)) * clock_rate, 1)
        bpm_counts[eff_bpm_local] = bpm_counts.get(eff_bpm_local, 0) + 1

        if is_sl:
            vel = slider_multiplier * cur_sv * clock_rate
            sv_values.append(vel)
            dur = (plen / (100.0 * max(0.05, slider_multiplier * cur_sv))) * cur_bl
            is_curved = ctype in ("B", "P", "C") and n_anc >= 2
            is_repeat = slides >= 2
            is_fast = (slider_multiplier * cur_sv) >= 2.2 or (dur < cur_bl * 0.42 and plen > 45.0)
            if is_curved or is_repeat or is_fast:
                complex_sl += 1

    # Objective counters
    jumps = 0
    doubles = 0
    triples = 0
    bursts = 0
    streams = 0
    deathstreams = 0
    longest_stream = 0
    stream_notes = 0  # notes in 5+ note runs

    jump_px: list[float] = []
    jump_norm: list[float] = []
    stream_px: list[float] = []
    stream_norm: list[float] = []
    all_norm: list[float] = []
    angles_deg: list[float] = []
    sharp_angles = 0

    snap_1_4 = 0
    snap_1_2 = 0
    snap_1_3 = 0
    odd_snaps = 0
    rhythm_changes = 0
    valid_steps = 0
    active_time_ms = 0.0
    prev_snap: str | None = None

    run_steps = 0
    run_px_list: list[float] = []
    run_norm_list: list[float] = []

    def flush_run():
        nonlocal doubles, triples, bursts, streams, deathstreams, longest_stream, stream_notes
        nonlocal run_steps, run_px_list, run_norm_list
        if run_steps >= 1:
            objs_in_run = run_steps + 1
            if objs_in_run == 2:
                doubles += 1
            elif objs_in_run == 3:
                triples += 1
            elif objs_in_run <= 8:
                bursts += 1
            else:
                streams += 1
                if objs_in_run >= 24:
                    deathstreams += 1
            if objs_in_run > longest_stream:
                longest_stream = objs_in_run
            if objs_in_run >= 5:
                stream_notes += objs_in_run
            if objs_in_run >= 4:
                stream_px.extend(run_px_list)
                stream_norm.extend(run_norm_list)
        run_steps = 0
        run_px_list = []
        run_norm_list = []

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
        ndist = dist / diameter
        valid_steps += 1
        active_time_ms += dt_eff
        all_norm.append(ndist)

        snap: str | None = None
        for code, target in _SNAP_TARGETS:
            if abs(ratio - target) <= max(0.035, target * 0.10):
                snap = code
                break

        if snap in ("1/4", "1/8"):
            snap_1_4 += 1
        elif snap in ("1/2", "1/1", "3/2", "2/1"):
            snap_1_2 += 1
        elif snap in ("1/3", "1/6", "2/3"):
            snap_1_3 += 1

        if snap in ("1/8", "1/6", "1/3", "2/3", "3/4") or (snap is None and ratio < 2.2):
            odd_snaps += 1
        if prev_snap is not None and snap != prev_snap:
            if not ({prev_snap, snap} <= {"1/2", "1/1"}):
                rhythm_changes += 1
        prev_snap = snap

        # Turning angle (using 3 consecutive hitobject centers)
        if i >= 2 and objs[i - 1][4] - objs[i - 2][4] <= 1200.0:
            px0, py0 = objs[i - 2][0], objs[i - 2][1]
            vx1, vy1 = objs[i - 1][0] - px0, objs[i - 1][1] - py0
            vx2, vy2 = x1 - objs[i - 1][0], y1 - objs[i - 1][1]
            mag1 = math.hypot(vx1, vy1)
            mag2 = math.hypot(vx2, vy2)
            if mag1 > 1.0 and mag2 > 1.0:
                cos_t = _clamp((vx1 * vx2 + vy1 * vy2) / (mag1 * mag2), -1.0, 1.0)
                turn_deg = math.degrees(math.acos(cos_t))
                angles_deg.append(turn_deg)
                if turn_deg >= 105.0:
                    sharp_angles += 1

        # 1/4-beat / 1/3-beat fast consecutive run detection
        if 0.08 <= ratio <= 0.36 and dt_eff <= 220.0:
            run_steps += 1
            run_px_list.append(dist)
            run_norm_list.append(ndist)
        else:
            flush_run()
            if 0.38 <= ratio <= 0.78 and ndist >= 1.35:
                jumps += 1
                jump_px.append(dist)
                jump_norm.append(ndist)

    flush_run()

    drain_time_s = max(1.0, active_time_ms / 1000.0)
    vs = max(1, valid_steps)

    all_norm_mean = statistics.fmean(all_norm) if all_norm else 0.0
    all_norm_std = statistics.pstdev(all_norm) if len(all_norm) >= 2 else 0.0
    spacing_cv = (all_norm_std / all_norm_mean) if all_norm_mean > 0.05 else 0.0

    bpm_keys = sorted(bpm_counts)
    bpm_dominant = max(bpm_counts.items(), key=lambda kv: (kv[1], kv[0]))[0] if bpm_counts else 180.0
    bpm_min = bpm_keys[0] if bpm_keys else bpm_dominant
    bpm_max = bpm_keys[-1] if bpm_keys else bpm_dominant

    sv_sorted = sorted(sv_values)
    jump_px_sorted = sorted(jump_px)
    jump_norm_sorted = sorted(jump_norm)
    stream_px_sorted = sorted(stream_px)
    stream_norm_sorted = sorted(stream_norm)
    angles_sorted = sorted(angles_deg)

    return {
        "n": n,
        "valid_steps": valid_steps,
        "drain_time_s": round(drain_time_s, 2),
        "note_density": round(n / drain_time_s, 3),
        "slider_ratio": round(slider_count / n, 4),
        "complex_slider_ratio": round(complex_sl / max(1, slider_count), 4) if slider_count else 0.0,
        "slider_velocity_p90": round(_quantile(sv_sorted, 0.90), 3),
        "bpm_dominant": float(bpm_dominant),
        "bpm_min": float(bpm_min),
        "bpm_max": float(bpm_max),
        "bpm_changes": bpm_changes,
        "sv_changes": sv_changes,
        "jumps": jumps,
        "doubles": doubles,
        "triples": triples,
        "bursts": bursts,
        "streams": streams,
        "deathstreams": deathstreams,
        "longest_stream": longest_stream,
        "stream_notes": stream_notes,
        "jump_spacing_px_p50": round(_quantile(jump_px_sorted, 0.50), 1),
        "jump_spacing_px_p90": round(_quantile(jump_px_sorted, 0.90), 1),
        "jump_spacing_norm_p50": round(_quantile(jump_norm_sorted, 0.50), 3),
        "jump_spacing_norm_p90": round(_quantile(jump_norm_sorted, 0.90), 3),
        "stream_spacing_px_p50": round(_quantile(stream_px_sorted, 0.50), 1),
        "stream_spacing_norm_p50": round(_quantile(stream_norm_sorted, 0.50), 3),
        "spacing_cv": round(spacing_cv, 3),
        "snap_1_4_ratio": round(snap_1_4 / vs, 4),
        "snap_1_2_ratio": round(snap_1_2 / vs, 4),
        "snap_1_3_ratio": round(snap_1_3 / vs, 4),
        "odd_snap_ratio": round(odd_snaps / vs, 4),
        "rhythm_change_ratio": round(rhythm_changes / vs, 4),
        "sharp_angle_ratio": round(sharp_angles / max(1, len(angles_sorted)), 4) if angles_sorted else 0.0,
        "angle_median_deg": round(_quantile(angles_sorted, 0.50), 1),
    }


def extract_beatmap_features(
    raw_bytes: bytes | None,
    *,
    difficulty_id: int = 0,
    set_id: int = 0,
    mods=None,
    bm=None,
    da=None,
    ba=None,
    st=None,
) -> dict | None:
    """Extract versioned, mod-aware structural features + objective pattern counts for osu!standard."""
    if not raw_bytes or b"osu file format" not in raw_bytes[:256]:
        return None
    mods_str, norm_mods, mod_bits = canonical_mods_str(mods)
    rev = content_revision(raw_bytes)
    head = raw_bytes[:4096]
    if not difficulty_id:
        m_id = _BEATMAP_ID_RE.search(head)
        if m_id:
            difficulty_id = int(m_id.group(1))
    if not set_id:
        m_sid = _BEATMAPSET_ID_RE.search(head)
        if m_sid:
            set_id = int(m_sid.group(1))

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

        clock = _safe_float(getattr(ba, "clock_rate", 1.0), 1.0)
        if clock <= 0.0:
            clock = 1.0
        cs_eff = _safe_float(getattr(ba, "cs", 4.0), 4.0)
        ar_eff = _safe_float(getattr(ba, "ar", 9.0), 9.0)
        od_eff = _safe_float(getattr(ba, "od", 8.0), 8.0)
        hp_eff = _safe_float(getattr(ba, "hp", 5.0), 5.0)
        sm = _safe_float(getattr(bm, "slider_multiplier", 1.4), 1.4)
        hr_flip = "HR" in norm_mods

        geom = _parse_and_measure_geometry(
            raw_bytes,
            clock_rate=clock,
            cs_eff=cs_eff,
            slider_multiplier=sm,
            hr_flip=hr_flip,
        )
        if geom is None:
            return None

        stars = round(_safe_float(getattr(da, "stars", 0.0), 0.0), 3)
        aim_p50, aim_p90 = _strain_p50_p90(getattr(st, "aim_no_sliders", None) or getattr(st, "aim", None))
        spd_p50, spd_p90 = _strain_p50_p90(getattr(st, "speed", None))
        aim_attr = _safe_float(getattr(da, "aim", 0.0), 0.0)
        spd_attr = _safe_float(getattr(da, "speed", 0.0), 0.0)
        aim_speed_ratio = round(aim_attr / max(0.01, aim_attr + spd_attr), 4)

        n = geom["n"]
        vs = max(1, geom["valid_steps"])
        drain_s = geom["drain_time_s"]

        features = {
            "stars": stars,
            "aim_strain_p50": round(aim_p50, 4),
            "aim_strain_p90": round(aim_p90, 4),
            "speed_strain_p50": round(spd_p50, 4),
            "speed_strain_p90": round(spd_p90, 4),
            "aim_speed_ratio": aim_speed_ratio,
            "drain_time_s": drain_s,
            "note_density": geom["note_density"],
            "bpm_effective": round(geom["bpm_dominant"], 2),
            "ar_effective": round(ar_eff, 2),
            "cs_effective": round(cs_eff, 2),
            "od_effective": round(od_eff, 2),
            "slider_ratio": geom["slider_ratio"],
            "slider_velocity_p90": geom["slider_velocity_p90"],
            "jump_density": round(geom["jumps"] / vs, 4),
            "double_density": round(geom["doubles"] / vs, 4),
            "triple_density": round(geom["triples"] / vs, 4),
            "burst_density": round(geom["bursts"] / vs, 4),
            "stream_density": round(geom["streams"] / vs, 4),
            "max_stream_len": float(geom["longest_stream"]),
            "stream_note_ratio": round(geom["stream_notes"] / n, 4),
            "jump_spacing_norm_p50": geom["jump_spacing_norm_p50"],
            "jump_spacing_norm_p90": geom["jump_spacing_norm_p90"],
            "stream_spacing_norm_p50": geom["stream_spacing_norm_p50"],
            "spacing_cv": geom["spacing_cv"],
            "odd_snap_ratio": geom["odd_snap_ratio"],
            "rhythm_change_ratio": geom["rhythm_change_ratio"],
            "sharp_angle_ratio": geom["sharp_angle_ratio"],
            "angle_median_deg": geom["angle_median_deg"],
            "bpm_change_density": round(geom["bpm_changes"] / max(1.0, drain_s / 60.0), 4),
            "sv_change_density": round(geom["sv_changes"] / max(1, n), 4),
            "complex_slider_ratio": geom["complex_slider_ratio"],
        }

        patterns = {
            "jumps": geom["jumps"],
            "doubles": geom["doubles"],
            "triples": geom["triples"],
            "bursts": geom["bursts"],
            "streams": geom["streams"],
            "deathstreams": geom["deathstreams"],
            "longest_stream": geom["longest_stream"],
            "stream_notes": geom["stream_notes"],
            "jump_spacing_px_p50": geom["jump_spacing_px_p50"],
            "jump_spacing_px_p90": geom["jump_spacing_px_p90"],
            "jump_spacing_norm_p50": geom["jump_spacing_norm_p50"],
            "jump_spacing_norm_p90": geom["jump_spacing_norm_p90"],
            "stream_spacing_px_p50": geom["stream_spacing_px_p50"],
            "stream_spacing_norm_p50": geom["stream_spacing_norm_p50"],
            "spacing_cv": geom["spacing_cv"],
            "snap_1_4_ratio": geom["snap_1_4_ratio"],
            "snap_1_2_ratio": geom["snap_1_2_ratio"],
            "snap_1_3_ratio": geom["snap_1_3_ratio"],
            "odd_snap_ratio": geom["odd_snap_ratio"],
            "rhythm_change_ratio": geom["rhythm_change_ratio"],
            "sharp_angle_ratio": geom["sharp_angle_ratio"],
            "angle_median_deg": geom["angle_median_deg"],
            "bpm_changes": geom["bpm_changes"],
            "sv_changes": geom["sv_changes"],
            "bpm_min": geom["bpm_min"],
            "bpm_max": geom["bpm_max"],
        }

        attributes = {
            "stars": stars,
            "bpm": round(geom["bpm_dominant"], 1),
            "ar": round(ar_eff, 2),
            "cs": round(cs_eff, 2),
            "od": round(od_eff, 2),
            "hp": round(hp_eff, 2),
            "clock_rate": round(clock, 3),
            "drain_time_s": drain_s,
            "hit_objects": n,
        }

        clf_out = None
        clf = get_classifier()
        if clf is not None:
            try:
                clf_out = clf(raw_bytes, features, mods_str)
            except Exception:
                clf_out = None

        return {
            "difficulty_id": int(difficulty_id or 0),
            "set_id": int(set_id or 0),
            "content_revision": rev,
            "mods": mods_str,
            "analyzer_version": ANALYZER_VERSION,
            "features": features,
            "patterns": patterns,
            "attributes": attributes,
            "classifier": clf_out,
        }
    except Exception:
        return None


def matches_patterns(record: dict | None, wanted: set[str]) -> bool:
    """Return True if an analyzed BAE record matches any selected objective pattern filter."""
    if not wanted:
        return True
    if not isinstance(record, dict):
        return False
    feat = record.get("features") or {}
    pat = record.get("patterns") or {}
    if "jumps" in wanted and float(feat.get("jump_density", 0.0) or 0.0) >= 0.22 and int(pat.get("jumps", 0) or 0) >= 12:
        return True
    if "doubles_triples" in wanted and (int(pat.get("doubles", 0) or 0) + int(pat.get("triples", 0) or 0)) >= 4:
        return True
    if "bursts" in wanted and (int(pat.get("bursts", 0) or 0) + int(pat.get("triples", 0) or 0)) >= 3:
        return True
    if "streams" in wanted and (int(pat.get("streams", 0) or 0) >= 1 or int(pat.get("longest_stream", 0) or 0) >= 9):
        return True
    if "tech" in wanted and (float(feat.get("odd_snap_ratio", 0.0) or 0.0) + float(feat.get("complex_slider_ratio", 0.0) or 0.0)) >= 0.25:
        return True
    return False


def pack_bae_filter(record: dict | None) -> list | None:
    """Pack a BAE record into compact [bpm, ar, pattern_bitmask] for fast NM filtering."""
    if not isinstance(record, dict):
        return None
    attrs = record.get("attributes") or {}
    mask = 0
    for idx, key in enumerate(PATTERN_KEYS):
        if matches_patterns(record, {key}):
            mask |= 1 << idx
    return [
        round(float(attrs.get("bpm", 0.0) or 0.0), 1),
        round(float(attrs.get("ar", 0.0) or 0.0), 2),
        int(mask),
    ]


def matches_patterns_compact(bf: list | tuple | None, wanted: set[str]) -> bool:
    """Bit-exact equivalent of matches_patterns() using a compact [bpm, ar, mask] triple."""
    if not wanted:
        return True
    if not isinstance(bf, (list, tuple)) or len(bf) < 3:
        return False
    try:
        mask = int(bf[2])
    except (TypeError, ValueError):
        return False
    for idx, key in enumerate(PATTERN_KEYS):
        if key in wanted and (mask & (1 << idx)):
            return True
    return False


def extract_features_and_style(
    raw_bytes: bytes | None,
    *,
    difficulty_id: int = 0,
    set_id: int = 0,
    mods="NM",
    compute_style: bool = False,
) -> tuple[dict | None, list[int] | None]:
    """Parse rosu Beatmap/Difficulty/strains once and return (bae_record, style_triple)."""
    if not raw_bytes or b"osu file format" not in raw_bytes[:256]:
        return None, None
    mods_str, _, mod_bits = canonical_mods_str(mods)
    try:
        bm = rosu.Beatmap(bytes=raw_bytes)
        if bm.is_suspicious() or bm.mode != rosu.GameMode.Osu:
            return None, None
        diff_calc = rosu.Difficulty(mods=mod_bits, lazer=False)
        da = diff_calc.calculate(bm)
        ba = rosu.BeatmapAttributesBuilder(map=bm, mods=mod_bits).build()
        st = diff_calc.strains(bm)
    except Exception:
        return None, None

    rec = extract_beatmap_features(
        raw_bytes,
        difficulty_id=difficulty_id,
        set_id=set_id,
        mods=mods_str,
        bm=bm,
        da=da,
        ba=ba,
        st=st,
    )
    style = None
    if compute_style and mods_str == "NM":
        style = analyze_osu_style(raw_bytes, bm=bm, da=da, ba=ba, st=st, mod_bits=mod_bits)
    return rec, style
