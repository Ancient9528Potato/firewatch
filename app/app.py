"""
FireWatch Alberta — Flask backend
Serves pre-computed data.json and runs AI skill calls via Claude API.
"""
import json
import os
import math
import datetime
from pathlib import Path
from flask import Flask, jsonify, request, send_from_directory, abort

app = Flask(__name__, static_folder="static")

# ── Data ────────────────────────────────────────────────────────────────────
DATA_PATH = Path(__file__).parent / "data" / "data.json"

def load_data():
    with open(DATA_PATH) as f:
        return json.load(f)

DATA = load_data()

# ── Override log ─────────────────────────────────────────────────────────────
LOG_PATH = Path(__file__).parent / "data" / "override_log.jsonl"

def append_override(entry: dict):
    entry["timestamp"] = datetime.datetime.utcnow().isoformat() + "Z"
    with open(LOG_PATH, "a") as f:
        f.write(json.dumps(entry) + "\n")

def read_log():
    if not LOG_PATH.exists():
        return []
    lines = []
    with open(LOG_PATH) as f:
        for line in f:
            line = line.strip()
            if line:
                lines.append(json.loads(line))
    return lines

# ── Skill helpers ─────────────────────────────────────────────────────────────

LEVER_RULES = json.loads((Path(__file__).parent / "skills" / "lever_rules.json").read_text())
SCORING_RULES = json.loads((Path(__file__).parent / "skills" / "scoring_rules.json").read_text())

def classify_lever(region_data):
    lp = region_data["lightning_pct"]
    hp = region_data["human_pct"]
    if lp >= 55:
        return "detection"
    if hp >= 75:
        return "prevention"
    return "both"

def lever_label(lever):
    labels = {
        "detection": "Detection & suppression reach",
        "prevention": "Prevention (bans, education, restrictions)",
        "both": "Both prevention AND detection/suppression",
    }
    return labels[lever]

def escape_years(region_name, region_data):
    mean_h = region_data["mean_h"]
    threshold = mean_h * LEVER_RULES["escape_year_threshold_multiplier"]
    return [
        {"year": y, "ha": round(ha)}
        for y, ha in region_data["annual_ha"].items()
        if ha >= threshold
    ]

def confidence_tier(fill_pct):
    if fill_pct >= 90:
        return "A"
    if fill_pct >= 60:
        return "B"
    if fill_pct >= 30:
        return "C"
    return "D"

def confidence_label(tier):
    return {"A": "High", "B": "Moderate", "C": "Provisional", "D": "Cannot assess"}[tier]

# ── year-benchmark skill ──────────────────────────────────────────────────────

def year_benchmark(region_name, year=None):
    """
    Compares a region's recent 3-year mean vs its 20-yr mean.
    Returns count ratio, ha ratio, flag classes.
    """
    rd = DATA["regions"][region_name]
    ratio_c = rd["ratio_c"]
    ratio_h = rd["ratio_h"]
    thresh = DATA["meta"]["threshold"]

    def flag_class(ratio):
        if ratio >= thresh:
            return "above"
        if ratio <= 0.7:
            return "below"
        return "near"

    result = {
        "region": region_name,
        "ratio_c": ratio_c,
        "ratio_h": ratio_h,
        "flag_c": flag_class(ratio_c),
        "flag_h": flag_class(ratio_h),
        "mean_c": rd["mean_c"],
        "mean_h": rd["mean_h"],
        "rec_c": rd["rec_c"],
        "rec_h": rd["rec_h"],
        "threshold": thresh,
        "baseline": DATA["meta"]["baseline"],
        "recent": DATA["meta"]["recent"],
    }
    if year:
        annual_c = rd["annual_count"].get(str(year))
        annual_h = rd["annual_ha"].get(str(year))
        result["year"] = year
        result["year_count"] = annual_c
        result["year_ha"] = annual_h
    return result

# ── explain-flag skill ────────────────────────────────────────────────────────

def explain_flag(region_name):
    rd = DATA["regions"][region_name]
    bm = year_benchmark(region_name)
    lever = classify_lever(rd)
    escapes = escape_years(region_name, rd)
    escapes_sorted = sorted(escapes, key=lambda x: -x["ha"])[:5]

    ac_fill = 100 - rd["ac_null"]
    tc_fill = 100 - rd["tc_null"]

    triggered = []
    if bm["flag_h"] == "above":
        triggered.append(f"hectares ratio {bm['ratio_h']:.2f}× (recent 3-yr mean {round(rd['rec_h']):,} ha vs 20-yr mean {round(rd['mean_h']):,} ha)")
    if bm["flag_c"] == "above":
        triggered.append(f"fire count ratio {bm['ratio_c']:.2f}× (recent mean {round(rd['rec_c'])}/yr vs 20-yr mean {round(rd['mean_c'])}/yr)")

    narrative_parts = []

    # 1. Flag verdict
    if triggered:
        narrative_parts.append(
            f"**Flag:** {region_name} is above the {bm['threshold']}× norm threshold on "
            + " and ".join(triggered) + "."
        )
    else:
        narrative_parts.append(
            f"**Status:** {region_name} is near or below its 20-yr norms "
            f"(count {bm['ratio_c']:.2f}×, hectares {bm['ratio_h']:.2f}×)."
        )

    # 2. Escape years
    if escapes_sorted:
        esc_str = ", ".join(f"{e['year']} ({e['ha']:,} ha)" for e in escapes_sorted)
        narrative_parts.append(
            f"**Escape years** (≥2× region mean of {round(rd['mean_h']):,} ha): {esc_str}."
        )
    else:
        narrative_parts.append("No escape years (years ≥2× region mean ha) on record.")

    # 3. Cause mix + lever
    human_def = "Human-related = all causes except Lightning, Undetermined, Under Investigation, Restart."
    narrative_parts.append(
        f"**Cause mix:** Lightning {rd['lightning_pct']}% ({round(rd['lightning_pct']*rd['count']/100):,}), "
        f"Human-related {rd['human_pct']}% ({round(rd['human_pct']*rd['count']/100):,}) of {rd['count']:,} fires. "
        f"{human_def} "
        f"**Planning lever:** {lever_label(lever)}."
    )

    # 4. Cause-detail null shares
    narrative_parts.append(
        f"**Data quality:** ACTIVITY_CLASS {ac_fill:.1f}% filled "
        f"(confidence tier {confidence_tier(ac_fill)}: {confidence_label(confidence_tier(ac_fill))}); "
        f"TRUE_CAUSE {tc_fill:.1f}% filled "
        f"(tier {confidence_tier(tc_fill)}: {confidence_label(confidence_tier(tc_fill))})."
        + (" Note: fill below 50% — limited reliability." if ac_fill < 50 or tc_fill < 50 else "")
    )

    # 5. Response time
    lag_note = (
        f"**Response time:** Median REPORTED → FIRE_FIGHTING_START lag {rd['lag_med']} hr "
        f"(on {rd['lag_cov']:.1f}% of fires with the field filled"
        + (" — coverage below 50%, estimate has limited reliability" if rd['lag_cov'] < 50 else "")
        + ")."
    )
    narrative_parts.append(lag_note)

    # Footer
    narrative_parts.append(LEVER_RULES["human_in_the_loop_footer"])

    return {
        "region": region_name,
        "benchmark": bm,
        "lever": lever,
        "lever_label": lever_label(lever),
        "escape_years": escapes_sorted,
        "narrative": "\n\n".join(narrative_parts),
        "ac_fill_pct": round(ac_fill, 1),
        "tc_fill_pct": round(tc_fill, 1),
        "scope": DATA["meta"]["scope"],
    }

# ── recommendation skill ──────────────────────────────────────────────────────

def compute_recommendations():
    regions = DATA["regions"]
    cap = SCORING_RULES["composite_score_formula"]["ratio_cap"]

    # Collect raw values
    rows = []
    for name, rd in regions.items():
        lever = classify_lever(rd)
        lm = SCORING_RULES["lever_modifier"][lever]
        rows.append({
            "region": name,
            "ratio_h": min(rd["ratio_h"], cap),
            "ratio_c": min(rd["ratio_c"], cap),
            "lag_med": rd["lag_med"],
            "lag_cov": rd["lag_cov"],
            "lever": lever,
            "lever_label": lever_label(lever),
            "deployment_lm": lm["deployment_multiplier"],
            "prevention_lm": lm["prevention_multiplier"],
            "lightning_pct": rd["lightning_pct"],
            "human_pct": rd["human_pct"],
            "flag_h": rd["flag_h"],
            "flag_c": rd["flag_c"],
        })

    # Normalise to [0,1] across regions
    def norm(vals):
        mn, mx = min(vals), max(vals)
        if mx == mn:
            return [0.5] * len(vals)
        return [(v - mn) / (mx - mn) for v in vals]

    rh_norm = norm([r["ratio_h"] for r in rows])
    rc_norm = norm([r["ratio_c"] for r in rows])
    lag_norm = norm([r["lag_med"] for r in rows])

    w = SCORING_RULES["dimensions"]
    for i, r in enumerate(rows):
        lag_contrib = lag_norm[i]
        if r["lag_cov"] < 50:
            lag_contrib *= SCORING_RULES["dimensions"]["response_lag"]["low_coverage_penalty"]

        base = rh_norm[i] * w["hectares_ratio"]["weight"] + rc_norm[i] * w["count_ratio"]["weight"]
        lever_base = (rh_norm[i] * 0.5 + lag_contrib * 0.5)  # lever dimension input

        r["deployment_score"] = round(
            base + lever_base * w["cause_lever"]["weight"] * r["deployment_lm"]
            + lag_contrib * w["response_lag"]["weight"],
            3,
        )
        r["prevention_score"] = round(
            base + lever_base * w["cause_lever"]["weight"] * r["prevention_lm"]
            + lag_contrib * w["response_lag"]["weight"],
            3,
        )

    deployment = sorted(rows, key=lambda x: -x["deployment_score"])
    prevention = sorted(rows, key=lambda x: -x["prevention_score"])

    return {
        "deployment": deployment,
        "prevention": prevention,
        "disclosure": SCORING_RULES["disclosure"],
        "weights": {k: v["weight"] for k, v in w.items()},
    }

# ── cross-region-pattern skill ────────────────────────────────────────────────

def cross_region_pattern(region_a, region_b):
    rda = DATA["regions"][region_a]
    rdb = DATA["regions"][region_b]
    mean_h_a = rda["mean_h"]
    mean_h_b = rdb["mean_h"]
    thresh = DATA["meta"]["threshold"]

    years = sorted(rda["annual_ha"].keys())
    spike_a = set(y for y in years if rda["annual_ha"][y] >= mean_h_a * thresh)
    spike_b = set(y for y in years if rdb["annual_ha"][y] >= mean_h_b * thresh)
    co_spikes = sorted(spike_a & spike_b)

    # Base rate under independence
    p_a = len(spike_a) / len(years)
    p_b = len(spike_b) / len(years)
    expected_co = p_a * p_b * len(years)
    observed_co = len(co_spikes)

    strong = observed_co >= 2 and observed_co >= expected_co * 1.5

    return {
        "region_a": region_a,
        "region_b": region_b,
        "spike_years_a": sorted(spike_a),
        "spike_years_b": sorted(spike_b),
        "co_spike_years": co_spikes,
        "observed_co": observed_co,
        "expected_co": round(expected_co, 1),
        "strong_pattern": strong,
        "interpretation": (
            f"{region_a} and {region_b} co-spiked in {len(co_spikes)} years ({', '.join(co_spikes)}). "
            + (
                f"Observed co-spikes ({observed_co}) exceed the {expected_co:.1f} expected under independence — "
                "pattern is strong enough to flag for the Director."
                if strong else
                f"Observed co-spikes ({observed_co}) are near the {expected_co:.1f} expected under independence — "
                "likely coincidence rather than a shared driver."
            )
        ),
        "note": "Co-spike = region annual ha ≥ 1.3× its own 20-yr mean. No causal claim — use 'associated with'.",
    }

# ── anomaly-characterization skill ───────────────────────────────────────────

def anomaly_characterization(year):
    year_str = str(year)
    prov = DATA["province"]
    prov_ha = prov["annual_ha"].get(year_str, 0)
    prov_count = prov["annual_count"].get(year_str, 0)
    mean_annual_ha = sum(prov["annual_ha"].values()) / len(prov["annual_ha"])
    mean_annual_count = sum(prov["annual_count"].values()) / len(prov["annual_count"])

    driver_regions = []
    ambient_regions = []
    for name, rd in DATA["regions"].items():
        ya_ha = rd["annual_ha"].get(year_str, 0)
        if ya_ha >= rd["mean_h"] * 2:
            driver_regions.append({"region": name, "ha": round(ya_ha), "ratio": round(ya_ha / rd["mean_h"], 1)})
        elif ya_ha >= rd["mean_h"]:
            ambient_regions.append({"region": name, "ha": round(ya_ha)})

    driver_regions.sort(key=lambda x: -x["ha"])

    ratio_h = prov_ha / mean_annual_ha if mean_annual_ha else 0
    ratio_c = prov_count / mean_annual_count if mean_annual_count else 0

    return {
        "year": year,
        "province_ha": round(prov_ha),
        "province_count": prov_count,
        "ratio_h": round(ratio_h, 2),
        "ratio_c": round(ratio_c, 2),
        "driver_regions": driver_regions,
        "ambient_regions": ambient_regions,
        "characterization": (
            f"**{year} anomaly.** Province-wide: {prov_count:,} fires, {round(prov_ha/1e6, 2):.2f}M ha "
            f"({ratio_h:.1f}× ha norm, {ratio_c:.2f}× count norm). "
            f"Driver regions (≥2× own mean ha): "
            + (", ".join(f"{r['region']} ({r['ha']:,} ha, {r['ratio']}× mean)" for r in driver_regions) or "none")
            + ". The crisis is "
            + ("in area burned, not fire count." if ratio_h > 2 * ratio_c else "in fire count.")
        ),
        "note": "FPA-only. Mutual Aid excluded. No causal claim — 'associated with' only.",
    }

# ── confidence-qualification skill ───────────────────────────────────────────

def confidence_qualification(region_name):
    rd = DATA["regions"][region_name]
    ac_fill = 100 - rd["ac_null"]
    tc_fill = 100 - rd["tc_null"]
    lag_cov = rd["lag_cov"]

    findings = [
        {
            "field": "ACTIVITY_CLASS",
            "fill_pct": round(ac_fill, 1),
            "tier": confidence_tier(ac_fill),
            "label": confidence_label(confidence_tier(ac_fill)),
            "note": "Cause-activity breakdown" + (" — limited reliability (below 50%)" if ac_fill < 50 else ""),
        },
        {
            "field": "TRUE_CAUSE",
            "fill_pct": round(tc_fill, 1),
            "tier": confidence_tier(tc_fill),
            "label": confidence_label(confidence_tier(tc_fill)),
            "note": "True cause detail" + (" — limited reliability (below 50%)" if tc_fill < 50 else ""),
        },
        {
            "field": "Response time (lag)",
            "fill_pct": round(lag_cov, 1),
            "tier": confidence_tier(lag_cov),
            "label": confidence_label(confidence_tier(lag_cov)),
            "note": "REPORTED→FIRE_FIGHTING_START" + (" — limited reliability" if lag_cov < 50 else ""),
        },
    ]
    return {
        "region": region_name,
        "findings": findings,
        "overall_note": (
            "GENERAL_CAUSE and fire size metrics (count, ha, median, p90) are fully populated and carry "
            "high confidence. Cause-detail fields (ACTIVITY_CLASS, TRUE_CAUSE) and response-time coverage "
            "vary by region — see tiers above."
        ),
    }

# ── narrative-claim skill ─────────────────────────────────────────────────────

def narrative_claim(region_name):
    """
    Produces a Director-ready brief for a region.
    Reasons visibly from data; states where strong vs speculative.
    """
    rd = DATA["regions"][region_name]
    bm = year_benchmark(region_name)
    lever = classify_lever(rd)
    escapes = sorted(escape_years(region_name, rd), key=lambda x: -x["ha"])
    conf = confidence_qualification(region_name)

    strong_points = []
    speculative_points = []

    # Strong: fire count and ha are fully populated
    strong_points.append(
        f"{region_name} recorded {rd['count']:,} fires 2006–2025 "
        f"({rd['pct']}% of the FPA total of {DATA['province']['total_fires']:,}). "
        f"Recent 3-yr mean: {round(rd['rec_h']):,} ha/yr vs 20-yr mean {round(rd['mean_h']):,} ha/yr "
        f"(ratio {bm['ratio_h']:.2f}×)."
    )

    if escapes:
        strong_points.append(
            "Escape years (≥2× region mean ha): "
            + ", ".join(f"{e['year']} ({e['ha']:,} ha)" for e in escapes[:4])
            + "."
        )

    strong_points.append(
        f"Fire size: median {rd['median_ha']} ha, 90th percentile {rd['p90_ha']} ha, "
        f"total {round(rd['total_ha']/1e6, 2):.2f}M ha (FPA-only)."
    )

    strong_points.append(
        f"Cause mix (GENERAL_CAUSE, fully populated): Lightning {rd['lightning_pct']}%, "
        f"Human-related {rd['human_pct']}%. "
        f"Human-related = all causes except Lightning, Undetermined, Under Investigation, Restart. "
        f"Planning lever: **{lever_label(lever)}**."
    )

    # Speculative: cause-detail fields with low fill
    ac_fill = 100 - rd["ac_null"]
    tc_fill = 100 - rd["tc_null"]
    if ac_fill < 60 or tc_fill < 60:
        speculative_points.append(
            f"Activity-level and true-cause detail are partially available "
            f"(ACTIVITY_CLASS {ac_fill:.0f}% filled, TRUE_CAUSE {tc_fill:.0f}% filled) — "
            "any breakdown of those fields is provisional."
        )

    if rd["lag_cov"] < 70:
        speculative_points.append(
            f"Response-time estimate (median {rd['lag_med']} hr) covers only {rd['lag_cov']:.0f}% of fires — treat as indicative."
        )

    narrative = "### " + region_name + " — Director Brief\n\n"
    narrative += "**What the data shows (high confidence):**\n"
    for pt in strong_points:
        narrative += f"- {pt}\n"

    if speculative_points:
        narrative += "\n**Where reasoning is speculative (provisional):**\n"
        for pt in speculative_points:
            narrative += f"- {pt}\n"

    narrative += (
        "\n**Analyst decision:** This brief surfaces the signal. "
        "The deployment / prevention recommendation is the analyst's call to make and own. "
        "Any override of a flag must be logged with reason. "
        "FPA-only scope; cost and forecast out of scope."
    )

    return {
        "region": region_name,
        "narrative": narrative,
        "strong_points": strong_points,
        "speculative_points": speculative_points,
    }

# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return send_from_directory("static", "index.html")

@app.route("/api/data")
def api_data():
    return jsonify(DATA)

@app.route("/api/benchmark/<region>")
def api_benchmark(region):
    if region not in DATA["regions"]:
        abort(404, f"Region '{region}' not found")
    year = request.args.get("year")
    return jsonify(year_benchmark(region, year))

@app.route("/api/explain/<region>")
def api_explain(region):
    if region not in DATA["regions"]:
        abort(404)
    return jsonify(explain_flag(region))

@app.route("/api/recommend")
def api_recommend():
    return jsonify(compute_recommendations())

@app.route("/api/cross-region")
def api_cross_region():
    a = request.args.get("a")
    b = request.args.get("b")
    if not a or not b or a not in DATA["regions"] or b not in DATA["regions"]:
        abort(400, "Provide valid ?a=RegionA&b=RegionB")
    return jsonify(cross_region_pattern(a, b))

@app.route("/api/anomaly/<int:year>")
def api_anomaly(year):
    if str(year) not in DATA["province"]["annual_ha"]:
        abort(404, f"Year {year} not in dataset")
    return jsonify(anomaly_characterization(year))

@app.route("/api/confidence/<region>")
def api_confidence(region):
    if region not in DATA["regions"]:
        abort(404)
    return jsonify(confidence_qualification(region))

@app.route("/api/narrative/<region>")
def api_narrative(region):
    if region not in DATA["regions"]:
        abort(404)
    return jsonify(narrative_claim(region))

@app.route("/api/override-log", methods=["GET"])
def api_get_log():
    return jsonify(read_log())

@app.route("/api/override-log", methods=["POST"])
def api_post_log():
    body = request.get_json(force=True)
    required = ["analyst", "session", "original_flag", "changed_field", "reason"]
    missing = [f for f in required if not body.get(f)]
    if missing:
        abort(400, f"Missing fields: {', '.join(missing)}")
    if len(body.get("reason", "")) < 10:
        abort(400, "reason must be at least 10 characters")
    append_override(body)
    return jsonify({"status": "logged"}), 201

if __name__ == "__main__":
    app.run(debug=True, port=5000)
