"""Weighted normalized similarity, player preference-vs-skill analysis, profile comparison, and training specs."""
from __future__ import annotations

import math

from .beatmap_features import ANALYZER_VERSION, FEATURE_META, FEATURE_NAMES, FEATURE_SPEC, GROUP_NAMES, canonical_mods_str

DEFAULT_GROUP_WEIGHTS: dict[str, float] = {
    "difficulty": 0.28,
    "attributes": 0.22,
    "patterns": 0.32,
    "rhythm": 0.18,
}

TRAINING_FOCUSES = ("all", "jumps", "doubles_triples", "bursts", "streams", "tech", "high_ar", "challenge")


def _clamp(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else (hi if x > hi else x)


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


def normalize_weights(weights: dict | None = None) -> dict[str, float]:
    """Normalize feature-group weights cleanly so they sum to 1.0."""
    raw = weights or {}
    vals = {g: max(0.0, float(raw.get(g, DEFAULT_GROUP_WEIGHTS[g]) or 0.0)) for g in GROUP_NAMES}
    tot = sum(vals.values())
    if tot <= 0.0:
        return dict(DEFAULT_GROUP_WEIGHTS)
    return {g: vals[g] / tot for g in GROUP_NAMES}


class FeatureScaler:
    """Bounded robust feature scaler (domain defaults or fitted p5-p95 range, clipped to +/-5)."""

    def __init__(self, clip: float = 5.0):
        self.clip = float(clip)
        self.centers: dict[str, float] = {name: center for name, _g, center, _s in FEATURE_SPEC}
        self.scales: dict[str, float] = {name: max(1e-4, scale) for name, _g, _c, scale in FEATURE_SPEC}

    def fit(self, records: list[dict]) -> "FeatureScaler":
        if len(records) < 5:
            return self
        for name, _g, default_c, default_s in FEATURE_SPEC:
            vals = sorted(float((r.get("features") or {}).get(name, default_c) or 0.0) for r in records)
            med = _quantile(vals, 0.50)
            span = _quantile(vals, 0.95) - _quantile(vals, 0.05)
            self.centers[name] = med
            # Prevent degenerate near-zero scale on constant dimensions
            self.scales[name] = max(default_s * 0.25, span / 2.0) if span > 1e-6 else default_s
        return self

    def transform(self, features: dict[str, float]) -> dict[str, float]:
        out: dict[str, float] = {}
        c_lim = self.clip
        for name in FEATURE_NAMES:
            v = float(features.get(name, self.centers[name]) or 0.0)
            z = (v - self.centers[name]) / self.scales[name]
            out[name] = _clamp(z, -c_lim, c_lim)
        return out


_DEFAULT_SCALER = FeatureScaler()


def _extract_feature_map(item: dict) -> dict[str, float]:
    if "features" in item and isinstance(item["features"], dict):
        return item["features"]
    return item


def similarity_score(
    rec_a: dict,
    rec_b: dict,
    *,
    weights: dict | None = None,
    scaler: FeatureScaler | None = None,
) -> dict:
    """Compute weighted normalized structural similarity in (0, 1] with per-group breakdown & reasons."""
    sc = scaler or _DEFAULT_SCALER
    w = normalize_weights(weights)
    za = sc.transform(_extract_feature_map(rec_a))
    zb = sc.transform(_extract_feature_map(rec_b))

    group_sq: dict[str, list[float]] = {g: [] for g in GROUP_NAMES}
    diffs_named: list[tuple[float, str, float, float]] = []

    fa = _extract_feature_map(rec_a)
    fb = _extract_feature_map(rec_b)

    for name in FEATURE_NAMES:
        grp = FEATURE_META[name][0]
        dz = zb[name] - za[name]
        group_sq[grp].append(dz * dz)
        if abs(dz) >= 0.05:
            diffs_named.append((abs(dz), name, float(fa.get(name, 0.0) or 0.0), float(fb.get(name, 0.0) or 0.0)))

    group_dists: dict[str, float] = {}
    group_sims: dict[str, float] = {}
    weighted_sq = 0.0
    for g in GROUP_NAMES:
        sq_list = group_sq[g]
        rms = math.sqrt(sum(sq_list) / max(1, len(sq_list)))
        group_dists[g] = rms
        group_sims[g] = round(math.exp(-0.55 * rms), 4)
        weighted_sq += w[g] * (rms * rms)

    total_dist = math.sqrt(max(0.0, weighted_sq))
    score = round(math.exp(-0.55 * total_dist), 4)

    diffs_named.sort(reverse=True)
    reasons = [
        {
            "feature": name,
            "a": round(va, 3),
            "b": round(vb, 3),
            "z_diff": round(abs_dz, 3),
        }
        for abs_dz, name, va, vb in diffs_named[:4]
    ]

    return {
        "score": score,
        "distance": round(total_dist, 4),
        "groups": group_sims,
        "reasons": reasons,
    }


def _weighted_feature_centroid(items: list[tuple[dict, float]]) -> dict[str, float]:
    if not items:
        return {}
    sums = {name: 0.0 for name in FEATURE_NAMES}
    tot_w = 0.0
    for rec, weight in items:
        f = _extract_feature_map(rec)
        w = max(0.01, float(weight))
        tot_w += w
        for name in FEATURE_NAMES:
            sums[name] += float(f.get(name, 0.0) or 0.0) * w
    if tot_w <= 0.0:
        return {}
    return {name: round(sums[name] / tot_w, 4) for name in FEATURE_NAMES}


def _weighted_quantile(pairs: list[tuple[float, float]], q: float) -> float:
    if not pairs:
        return 0.0
    ordered = sorted(pairs, key=lambda x: x[0])
    tot = sum(max(0.01, w) for _v, w in ordered)
    target = _clamp(q, 0.0, 1.0) * tot
    acc = 0.0
    for val, w in ordered:
        acc += max(0.01, w)
        if acc >= target:
            return float(val)
    return float(ordered[-1][0])


def build_player_analysis(
    played_diffs: list[dict],
    features_by_diff: dict[int, dict],
    *,
    history_mode: str = "playcount_only",
    mods: str = "NM",
) -> dict:
    """Separate player preferences (playcount-weighted) from demonstrated skills (upper capability slice)."""
    mods_str = canonical_mods_str(mods)[0] if mods != "NM" else "NM"
    osu_diffs = [d for d in played_diffs if int(d.get("m", 0) or 0) == 0]
    analyzed_rows: list[tuple[dict, dict, float]] = []

    for d in osu_diffs:
        bid = int(d.get("id") or 0)
        rec = features_by_diff.get(bid)
        if rec is None:
            continue
        plays = max(1, int(d.get("p") or 1))
        weight = math.log1p(plays)
        analyzed_rows.append((d, rec, weight))

    total_osu = len(osu_diffs)
    analyzed_n = len(analyzed_rows)
    cov_pct = round((analyzed_n / total_osu * 100.0), 1) if total_osu > 0 else 0.0
    if analyzed_n >= 30 and cov_pct >= 50.0:
        confidence = "high"
    elif analyzed_n >= 8 and cov_pct >= 20.0:
        confidence = "medium"
    else:
        confidence = "low"

    warnings: list[str] = []
    if history_mode == "playcount_only":
        warnings.append("incomplete_playcount_only_history")
    if analyzed_n == 0:
        warnings.append("no_analyzed_maps")
    elif analyzed_n < 5 or cov_pct < 20.0:
        warnings.append("low_analysis_coverage")

    coverage = {
        "total_diffs": len(played_diffs),
        "total_osu_diffs": total_osu,
        "analyzed_osu_diffs": analyzed_n,
        "coverage_pct": cov_pct,
        "confidence": confidence,
        "mods": mods_str,
        "analyzer_version": ANALYZER_VERSION,
    }
    limitations = {
        "history_mode": history_mode,
        "skills_inferred_from_playcount": history_mode == "playcount_only",
        "warnings": warnings,
    }

    if analyzed_n == 0:
        return {
            "preferences": None,
            "skills": None,
            "coverage": coverage,
            "limitations": limitations,
        }

    # --- Preferences: playcount-weighted distribution across all analyzed maps
    sr_w = [(float(rec["features"]["stars"]), w) for _d, rec, w in analyzed_rows]
    bpm_w = [(float(rec["features"]["bpm_effective"]), w) for _d, rec, w in analyzed_rows]
    ar_w = [(float(rec["features"]["ar_effective"]), w) for _d, rec, w in analyzed_rows]
    cs_w = [(float(rec["features"]["cs_effective"]), w) for _d, rec, w in analyzed_rows]
    len_w = [(float(rec["features"]["drain_time_s"]), w) for _d, rec, w in analyzed_rows]

    pref_centroid = _weighted_feature_centroid([(rec, w) for _d, rec, w in analyzed_rows])
    jump_pref = pref_centroid.get("jump_density", 0.0)
    stream_pref = pref_centroid.get("stream_density", 0.0) + 0.5 * pref_centroid.get("burst_density", 0.0)
    tech_pref = 0.5 * pref_centroid.get("odd_snap_ratio", 0.0) + 0.5 * pref_centroid.get("complex_slider_ratio", 0.0)
    tot_pat = max(1e-5, jump_pref + stream_pref + tech_pref)

    pref_patterns = {
        "jumps_pct": round(jump_pref / tot_pat * 100.0, 1),
        "streams_pct": round(stream_pref / tot_pat * 100.0, 1),
        "tech_pct": round(tech_pref / tot_pat * 100.0, 1),
    }

    top_played = sorted(analyzed_rows, key=lambda x: (-int(x[0].get("p") or 0), -float(x[1]["features"]["stars"])))[:5]
    preferences = {
        "preferred_sr": round(_weighted_quantile(sr_w, 0.50), 2),
        "sr_p25": round(_weighted_quantile(sr_w, 0.25), 2),
        "sr_p75": round(_weighted_quantile(sr_w, 0.75), 2),
        "preferred_bpm": round(_weighted_quantile(bpm_w, 0.50), 1),
        "preferred_ar": round(_weighted_quantile(ar_w, 0.50), 2),
        "preferred_cs": round(_weighted_quantile(cs_w, 0.50), 2),
        "preferred_len_s": round(_weighted_quantile(len_w, 0.50), 1),
        "pattern_affinity": pref_patterns,
        "feature_centroid": pref_centroid,
        "most_played": [
            {
                "difficulty_id": int(d.get("id") or 0),
                "set_id": int(d.get("set_id") or rec.get("set_id") or 0),
                "title": d.get("title", ""),
                "artist": d.get("artist", ""),
                "version": d.get("v", ""),
                "plays": int(d.get("p") or 0),
                "stars": round(float(rec["features"]["stars"]), 2),
                "bpm": round(float(rec["features"]["bpm_effective"]), 1),
            }
            for d, rec, _w in top_played
        ],
    }

    # --- Skills: upper-percentile slice (top 20% by stars, at least 1 map, capped smoothly)
    by_sr_desc = sorted(analyzed_rows, key=lambda x: float(x[1]["features"]["stars"]), reverse=True)
    slice_n = max(1, min(len(by_sr_desc), max(3 if len(by_sr_desc) >= 6 else 1, math.ceil(len(by_sr_desc) * 0.20))))
    top_slice = by_sr_desc[:slice_n]

    all_srs = sorted(float(rec["features"]["stars"]) for _d, rec, _w in analyzed_rows)
    slice_srs = [float(rec["features"]["stars"]) for _d, rec, _w in top_slice]
    slice_ars = sorted(float(rec["features"]["ar_effective"]) for _d, rec, _w in top_slice)
    slice_bpms = sorted(float(rec["features"]["bpm_effective"]) for _d, rec, _w in top_slice)
    slice_jump_sp = sorted(float(rec["features"]["jump_spacing_norm_p90"]) for _d, rec, _w in top_slice)
    stream_bpms = sorted(
        float(rec["features"]["bpm_effective"])
        for _d, rec, _w in analyzed_rows
        if (rec["patterns"].get("streams", 0) > 0 or rec["patterns"].get("bursts", 0) >= 3)
    )
    longest_stream = max(int(rec["patterns"].get("longest_stream", 0)) for _d, rec, _w in analyzed_rows)
    tech_scores = sorted(
        float(rec["features"]["odd_snap_ratio"]) + float(rec["features"]["complex_slider_ratio"])
        for _d, rec, _w in top_slice
    )

    skill_centroid = _weighted_feature_centroid([(rec, 1.0) for _d, rec, _w in top_slice])
    skills = {
        "sr_ceiling_p90": round(_quantile(all_srs, 0.90), 2),
        "sr_max": round(all_srs[-1], 2),
        "top_slice_sr_avg": round(sum(slice_srs) / len(slice_srs), 2),
        "bpm_capability": round(_quantile(slice_bpms, 0.90), 1),
        "stream_bpm_capability": round(_quantile(stream_bpms, 0.90), 1) if stream_bpms else 0.0,
        "ar_capability": round(_quantile(slice_ars, 0.90), 2),
        "jump_spacing_capability": round(_quantile(slice_jump_sp, 0.90), 2),
        "longest_stream_seen": longest_stream,
        "rhythm_tech_ceiling": round(_quantile(tech_scores, 0.90), 3),
        "top_slice_count": slice_n,
        "feature_centroid": skill_centroid,
        "top_benchmarks": [
            {
                "difficulty_id": int(d.get("id") or 0),
                "set_id": int(d.get("set_id") or rec.get("set_id") or 0),
                "title": d.get("title", ""),
                "artist": d.get("artist", ""),
                "version": d.get("v", ""),
                "plays": int(d.get("p") or 0),
                "stars": round(float(rec["features"]["stars"]), 2),
                "bpm": round(float(rec["features"]["bpm_effective"]), 1),
            }
            for d, rec, _w in top_slice[:5]
        ],
    }

    return {
        "preferences": preferences,
        "skills": skills,
        "coverage": coverage,
        "limitations": limitations,
    }


def matches_training_focus(record: dict, focus: str = "all") -> bool:
    """Filter analyzed records for targeted training goals."""
    f = str(focus or "all").lower()
    if f in ("", "all"):
        return True
    feat = record.get("features") or {}
    pat = record.get("patterns") or {}
    if f == "jumps":
        return float(feat.get("jump_density", 0.0)) >= 0.22 and int(pat.get("jumps", 0)) >= 12
    if f == "doubles_triples":
        return (int(pat.get("doubles", 0)) + int(pat.get("triples", 0))) >= 4
    if f == "bursts":
        return (int(pat.get("bursts", 0)) + int(pat.get("triples", 0))) >= 3
    if f == "streams":
        return int(pat.get("streams", 0)) >= 1 or int(pat.get("longest_stream", 0)) >= 9
    if f == "tech":
        return (float(feat.get("odd_snap_ratio", 0.0)) + float(feat.get("complex_slider_ratio", 0.0))) >= 0.25
    if f == "high_ar":
        return float(feat.get("ar_effective", 0.0)) >= 9.5
    if f == "challenge":
        return float(feat.get("stars", 0.0)) >= 5.5
    return True


def _passes_numeric_filters(record: dict, filters: dict | None) -> bool:
    if not filters:
        return True
    attrs = record.get("attributes") or {}
    sr = float(attrs.get("stars", 0.0) or 0.0)
    bpm = float(attrs.get("bpm", 0.0) or 0.0)
    ar = float(attrs.get("ar", 0.0) or 0.0)

    def _in_rng(val: float, rng) -> bool:
        if not rng or not isinstance(rng, (list, tuple)):
            return True
        lo, hi = (list(rng) + [None, None])[:2]
        if lo is not None and val < float(lo):
            return False
        if hi is not None and val > float(hi):
            return False
        return True

    if not _in_rng(sr, filters.get("sr")):
        return False
    if not _in_rng(bpm, filters.get("bpm")):
        return False
    if not _in_rng(ar, filters.get("ar")):
        return False
    focus = filters.get("focus")
    if focus and not matches_training_focus(record, str(focus)):
        return False
    return True


def find_similar_maps(
    seed_record: dict,
    candidates: list[dict],
    *,
    meta_by_diff: dict[int, dict] | None = None,
    filters: dict | None = None,
    weights: dict | None = None,
    limit: int = 25,
    exclude_same_set: bool = True,
) -> list[dict]:
    """Rank analyzed candidate difficulties by weighted normalized similarity to seed_record."""
    seed_bid = int(seed_record.get("difficulty_id") or 0)
    seed_sid = int(seed_record.get("set_id") or 0)
    pool = [seed_record] + [c for c in candidates if int(c.get("difficulty_id") or 0) != seed_bid]
    scaler = FeatureScaler().fit(pool)

    scored: list[dict] = []
    meta_map = meta_by_diff or {}
    for cand in candidates:
        cbid = int(cand.get("difficulty_id") or 0)
        csid = int(cand.get("set_id") or 0)
        if seed_bid > 0 and cbid == seed_bid:
            continue
        if exclude_same_set and seed_sid > 0 and csid == seed_sid:
            continue
        if not _passes_numeric_filters(cand, filters):
            continue
        sim = similarity_score(seed_record, cand, weights=weights, scaler=scaler)
        meta = meta_map.get(cbid) or {}
        attrs = cand.get("attributes") or {}
        pat = cand.get("patterns") or {}
        scored.append({
            "difficulty_id": cbid,
            "set_id": csid or int(meta.get("set_id") or 0),
            "version": meta.get("v", ""),
            "title": meta.get("title", ""),
            "artist": meta.get("artist", ""),
            "creator": meta.get("creator", ""),
            "mods": cand.get("mods", "NM"),
            "stars": round(float(attrs.get("stars", 0.0) or 0.0), 2),
            "bpm": round(float(attrs.get("bpm", 0.0) or 0.0), 1),
            "ar": round(float(attrs.get("ar", 0.0) or 0.0), 2),
            "cs": round(float(attrs.get("cs", 0.0) or 0.0), 2),
            "drain_time_s": round(float(attrs.get("drain_time_s", 0.0) or 0.0), 1),
            "similarity": sim["score"],
            "distance": sim["distance"],
            "groups": sim["groups"],
            "reasons": sim["reasons"],
            "patterns": pat,
        })

    scored.sort(key=lambda x: (-x["similarity"], x["difficulty_id"]))
    return scored[: max(1, int(limit))]


def compare_profiles(
    profile_a: dict,
    profile_b: dict,
    store,
    *,
    mods: str = "NM",
    filters: dict | None = None,
    weights: dict | None = None,
    limit: int = 40,
) -> dict:
    """Compare two played difficulty sets and recommend maps present in B but absent from A."""
    mods_str = canonical_mods_str(mods)[0] if mods != "NM" else "NM"
    diffs_a = list(profile_a.get("played_diffs") or [])
    diffs_b = list(profile_b.get("played_diffs") or [])

    map_a = {int(d["id"]): d for d in diffs_a if d.get("id")}
    map_b = {int(d["id"]): d for d in diffs_b if d.get("id")}

    ids_a = set(map_a)
    ids_b = set(map_b)
    shared_ids = sorted(ids_a & ids_b)
    only_a_ids = sorted(ids_a - ids_b)
    only_b_ids = sorted(ids_b - ids_a)
    union_n = len(ids_a | ids_b)
    jaccard = round(len(shared_ids) / union_n, 4) if union_n > 0 else 0.0

    all_ids = sorted(ids_a | ids_b)
    features_map = store.get_many_latest(all_ids, mods=mods_str, analyzer_version=ANALYZER_VERSION)

    analysis_a = build_player_analysis(
        diffs_a,
        features_map,
        history_mode=str(profile_a.get("history_mode") or "playcount_only"),
        mods=mods_str,
    )
    analysis_b = build_player_analysis(
        diffs_b,
        features_map,
        history_mode=str(profile_b.get("history_mode") or "playcount_only"),
        mods=mods_str,
    )

    deltas: dict = {}
    if analysis_a.get("preferences") and analysis_b.get("preferences"):
        pa, pb = analysis_a["preferences"], analysis_b["preferences"]
        sa, sb = analysis_a["skills"], analysis_b["skills"]
        deltas = {
            "preferred_sr_diff": round(pb["preferred_sr"] - pa["preferred_sr"], 2),
            "sr_ceiling_diff": round(sb["sr_ceiling_p90"] - sa["sr_ceiling_p90"], 2),
            "preferred_bpm_diff": round(pb["preferred_bpm"] - pa["preferred_bpm"], 1),
            "preferred_ar_diff": round(pb["preferred_ar"] - pa["preferred_ar"], 2),
            "jumps_pct_diff": round(pb["pattern_affinity"]["jumps_pct"] - pa["pattern_affinity"]["jumps_pct"], 1),
            "streams_pct_diff": round(pb["pattern_affinity"]["streams_pct"] - pa["pattern_affinity"]["streams_pct"], 1),
            "tech_pct_diff": round(pb["pattern_affinity"]["tech_pct"] - pa["pattern_affinity"]["tech_pct"], 1),
        }

    # Build target vector for recommendations from A (preferences or skills)
    f_cfg = dict(filters or {})
    target_mode = str(f_cfg.get("target") or "preferences").lower()
    target_block = analysis_a.get("skills" if target_mode == "skills" else "preferences")
    target_centroid = (target_block or {}).get("feature_centroid") or None

    b_analyzed_only_b = [features_map[bid] for bid in only_b_ids if bid in features_map]
    a_analyzed = [features_map[bid] for bid in ids_a if bid in features_map]
    scaler = FeatureScaler().fit(a_analyzed + b_analyzed_only_b)

    recommendations: list[dict] = []
    fallback_ranking = False

    if target_centroid:
        target_rec = {"features": target_centroid}
        for rec in b_analyzed_only_b:
            if not _passes_numeric_filters(rec, f_cfg):
                continue
            bid = int(rec["difficulty_id"])
            meta = map_b.get(bid) or {}
            sim = similarity_score(target_rec, rec, weights=weights, scaler=scaler)
            attrs = rec.get("attributes") or {}
            recommendations.append({
                "difficulty_id": bid,
                "set_id": int(meta.get("set_id") or rec.get("set_id") or 0),
                "version": meta.get("v", ""),
                "title": meta.get("title", ""),
                "artist": meta.get("artist", ""),
                "creator": meta.get("creator", ""),
                "plays_b": int(meta.get("p") or 0),
                "mods": rec.get("mods", mods_str),
                "stars": round(float(attrs.get("stars", 0.0) or 0.0), 2),
                "bpm": round(float(attrs.get("bpm", 0.0) or 0.0), 1),
                "ar": round(float(attrs.get("ar", 0.0) or 0.0), 2),
                "cs": round(float(attrs.get("cs", 0.0) or 0.0), 2),
                "drain_time_s": round(float(attrs.get("drain_time_s", 0.0) or 0.0), 1),
                "similarity": sim["score"],
                "groups": sim["groups"],
                "reasons": sim["reasons"],
                "patterns": rec.get("patterns") or {},
            })
        recommendations.sort(key=lambda x: (-x["similarity"], -x["plays_b"], x["difficulty_id"]))
    else:
        # Honest degraded ranking when profile A lacks locally analyzed BAE v2 vectors
        fallback_ranking = True
        a_srs = sorted(float(d.get("sr") or 0.0) for d in diffs_a if int(d.get("m", 0) or 0) == 0 and d.get("sr"))
        ref_sr = _quantile(a_srs, 0.50) if a_srs else 5.0
        for rec in b_analyzed_only_b:
            if not _passes_numeric_filters(rec, f_cfg):
                continue
            bid = int(rec["difficulty_id"])
            meta = map_b.get(bid) or {}
            attrs = rec.get("attributes") or {}
            sr = float(attrs.get("stars", 0.0) or 0.0)
            sim_est = round(math.exp(-0.5 * abs(sr - ref_sr)), 4)
            recommendations.append({
                "difficulty_id": bid,
                "set_id": int(meta.get("set_id") or rec.get("set_id") or 0),
                "version": meta.get("v", ""),
                "title": meta.get("title", ""),
                "artist": meta.get("artist", ""),
                "creator": meta.get("creator", ""),
                "plays_b": int(meta.get("p") or 0),
                "mods": rec.get("mods", mods_str),
                "stars": round(sr, 2),
                "bpm": round(float(attrs.get("bpm", 0.0) or 0.0), 1),
                "ar": round(float(attrs.get("ar", 0.0) or 0.0), 2),
                "cs": round(float(attrs.get("cs", 0.0) or 0.0), 2),
                "drain_time_s": round(float(attrs.get("drain_time_s", 0.0) or 0.0), 1),
                "similarity": sim_est,
                "groups": {},
                "reasons": [],
                "patterns": rec.get("patterns") or {},
            })
        recommendations.sort(key=lambda x: (-x["similarity"], -x["plays_b"], x["difficulty_id"]))

    return {
        "mods": mods_str,
        "target_mode": target_mode,
        "fallback_ranking": fallback_ranking,
        "overlap": {
            "count_a": len(ids_a),
            "count_b": len(ids_b),
            "shared": len(shared_ids),
            "only_a": len(only_a_ids),
            "only_b": len(only_b_ids),
            "jaccard": jaccard,
        },
        "profile_a": {"name": profile_a.get("name", "Player A"), "analysis": analysis_a},
        "profile_b": {"name": profile_b.get("name", "Player B"), "analysis": analysis_b},
        "deltas": deltas,
        "recommendations": recommendations[: max(1, int(limit))],
        "total_matching_only_b": len(recommendations),
        "unanalyzed_only_b": sum(1 for bid in only_b_ids if bid not in features_map and int((map_b[bid]).get("m", 0) or 0) == 0),
    }


def build_training_specs(items: list[dict]) -> dict[int, dict]:
    """Build {set_id: {'ids': set[int], 'versions': set[str]}} compatible with update_osu_collection()."""
    specs: dict[int, dict] = {}
    for item in items or []:
        sid = int(item.get("set_id") or 0)
        bid = int(item.get("difficulty_id") or item.get("id") or 0)
        ver = str(item.get("version") or item.get("v") or "").strip().lower()
        if not sid or not bid:
            continue
        bucket = specs.setdefault(sid, {"ids": set(), "versions": set()})
        bucket["ids"].add(bid)
        if ver:
            bucket["versions"].add(ver)
    return specs
