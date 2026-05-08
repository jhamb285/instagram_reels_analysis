from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from statistics import mean, median


RECOMMENDED_MIX = {
    "tutorial": 25,
    "education": 20,
    "entertainment": 15,
    "lifestyle": 10,
    "product": 10,
    "comedy": 5,
    "food": 5,
    "travel": 5,
    "other": 5,
}

INDUSTRY_BENCHMARKS = {
    "face_presence": 60,
    "cta_present": 70,
    "educational_content": 40,
    "before_after": 3,
    "testimonial": 0,
}


def _parse_content_dna(analysis: dict) -> dict:
    text = analysis.get("sections", {}).get("content_dna", {}).get("text", "")
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group())
        except json.JSONDecodeError:
            pass
    return {}


def _parse_audit_scores(analysis: dict) -> dict[str, float]:
    text = analysis.get("sections", {}).get("audit", {}).get("text", "")
    scores: dict[str, float] = {}
    patterns = [
        (r"[Hh]ook[^:]*?[:]\s*(\d+(?:\.\d+)?)", "hook"),
        (r"[Vv]alue\s*[Dd]elivery[^:]*?[:]\s*(\d+(?:\.\d+)?)", "value_delivery"),
        (r"[Pp]acing[^:]*?[:]\s*(\d+(?:\.\d+)?)", "pacing"),
        (r"[Vv]isual\s*[Aa]ppeal[^:]*?[:]\s*(\d+(?:\.\d+)?)", "visual_appeal"),
        (r"[Ss]hare(?:ability)?[^:]*?[:]\s*(\d+(?:\.\d+)?)", "shareability"),
        (r"[Rr]eplay[^:]*?[:]\s*(\d+(?:\.\d+)?)", "replay_value"),
    ]
    for pattern, key in patterns:
        m = re.search(pattern, text)
        if m:
            try:
                scores[key] = float(m.group(1))
            except ValueError:
                pass
    return scores


def _parse_quality_scores(analysis: dict) -> dict[str, float]:
    text = analysis.get("sections", {}).get("quality", {}).get("text", "")
    scores: dict[str, float] = {}
    patterns = [
        (r"[Ff]raming[^:]*?[:]\s*(\d+(?:\.\d+)?)", "framing"),
        (r"[Ll]ighting[^:]*?[:]\s*(\d+(?:\.\d+)?)", "lighting"),
        (r"[Cc]olor[^:]*?[:]\s*(\d+(?:\.\d+)?)", "color"),
        (r"[Ss]tability[^:]*?[:]\s*(\d+(?:\.\d+)?)", "stability"),
        (r"[Tt]ransition[^:]*?[:]\s*(\d+(?:\.\d+)?)", "transitions"),
    ]
    for pattern, key in patterns:
        m = re.search(pattern, text)
        if m:
            try:
                scores[key] = float(m.group(1))
            except ValueError:
                pass
    return scores


def _compute_reel_scores(row: sqlite3.Row) -> dict:
    cat = json.loads(row["categorization"] or "{}")
    analysis = json.loads(row["analysis_json"] or "{}")
    dna = _parse_content_dna(analysis)
    audit = _parse_audit_scores(analysis)
    quality = _parse_quality_scores(analysis)

    vis = cat.get("visual_quality") or 3
    hk = cat.get("hook_rating") or 3
    has_face = cat.get("has_face", False)
    has_cta = cat.get("has_call_to_action", False)
    category = cat.get("content_category", "") or "other"
    pacing = cat.get("pacing", "") or "medium"

    cta_data = dna.get("cta", {})
    virality = dna.get("virality_signals", {})
    hook_data = dna.get("hook", {})
    formula = dna.get("content_formula", {})

    trust = 0.0
    if has_face:
        trust += 2.0
    if has_cta or cta_data.get("has_cta"):
        trust += 1.5
    if category in ("tutorial", "education"):
        trust += 1.0
    trust = min(5.0, max(1.0, trust))

    conv = 0.0
    if has_cta:
        conv += 2.0
    if cta_data.get("has_cta"):
        conv += 1.5
    cta_type = cta_data.get("cta_type", "none")
    if cta_type and cta_type != "none":
        conv += 1.0
    conv = min(5.0, max(1.0, conv))

    clarity = 3.0
    if pacing == "fast":
        clarity = 3.5
    elif pacing == "medium":
        clarity = 3.0
    elif pacing == "slow":
        clarity = 2.5
    prod = formula.get("production_level", "")
    if prod == "professional":
        clarity += 1.0
    elif prod == "polished":
        clarity += 0.5
    clarity = min(5.0, max(1.0, clarity))

    eng = 2.0
    if virality.get("save_worthy"):
        eng += 1.0
    share = virality.get("share_trigger", "none")
    if share and share != "none":
        eng += 1.0
    if virality.get("comment_bait"):
        eng += 0.5
    eng = min(5.0, max(1.0, eng))

    dur = 3.0
    duration = row["duration_seconds"] or 0
    if 15 <= duration <= 30:
        dur = 4.5
    elif 30 < duration <= 60:
        dur = 4.0
    elif duration < 15:
        dur = 3.0
    elif duration > 60:
        dur = 2.5

    dims = {
        "vis": round(vis, 1),
        "hk": round(hk, 1),
        "tr": round(trust, 1),
        "cv": round(conv, 1),
        "cl": round(clarity, 1),
        "eng": round(eng, 1),
        "dur": round(dur, 1),
    }

    raw_total = sum(dims.values())
    creative_score = round(raw_total * 40 / 35, 1)
    creative_score = min(40.0, creative_score)

    hook_type = hook_data.get("type", "unknown")
    hook_text = hook_data.get("text", "") or (row["hook_text"] if row["hook_text"] else "") or ""

    tags = []
    if has_face:
        tags.append("Face")
    if has_cta or cta_data.get("has_cta"):
        tags.append("CTA")
    if category == "tutorial":
        tags.append("Tutorial")
    if virality.get("save_worthy"):
        tags.append("Save-worthy")

    priority = "Strong"
    if creative_score < 20:
        priority = "Urgent"
    elif creative_score < 28:
        priority = "Improve"

    strengths = []
    if vis >= 4:
        strengths.append("Strong visuals")
    if hk >= 4:
        strengths.append("Good hook")
    if trust >= 3.5:
        strengths.append("Trust signals present")
    if conv >= 3.5:
        strengths.append("Clear conversion path")

    weaknesses = []
    if vis < 3:
        weaknesses.append("Weak visuals")
    if hk < 3:
        weaknesses.append("Weak hook")
    if trust < 2:
        weaknesses.append("Low trust signals")
    if conv < 2:
        weaknesses.append("No CTA")

    return {
        "id": row["id"],
        "display_name": row["display_name"] or row["shortcode"],
        "shortcode": row["shortcode"],
        "url": row["url"],
        "hook_text": hook_text,
        "content_category": category,
        "content_pillar": dna.get("content_pillar", "unknown"),
        "date": (row["analyzed_at"] or row["created_at"] or ""),
        "duration_seconds": duration,
        "creative_score": creative_score,
        "dimensions": dims,
        "has_face": has_face,
        "has_cta": has_cta or cta_data.get("has_cta", False),
        "pacing": pacing,
        "hook_type": hook_type,
        "cta_type": cta_type,
        "tags": tags,
        "priority": priority,
        "strengths": "; ".join(strengths) if strengths else "No standout strengths",
        "weaknesses": weaknesses,
        "summary": "; ".join(strengths[:2]) if strengths else "Needs improvement across dimensions",
        "audit_scores": audit,
        "quality_scores": quality,
        "content_dna": dna,
    }


def compute_analytics(db: sqlite3.Connection) -> dict:
    rows = db.execute(
        "SELECT * FROM reels WHERE status IN ('analyzed', 'extracted') ORDER BY created_at"
    ).fetchall()

    if not rows:
        return {"error": "No analyzed reels found", "total_reels": 0}

    scored = [_compute_reel_scores(r) for r in rows]
    total = len(scored)

    scores = [s["creative_score"] for s in scored]
    avg_score = round(mean(scores), 1)
    top_score = max(scores)
    median_score = round(median(scores), 1)

    dim_keys = ["vis", "hk", "tr", "cv", "cl", "eng", "dur"]
    dim_avgs = {}
    for dk in dim_keys:
        vals = [s["dimensions"][dk] for s in scored]
        dim_avgs[dk] = round(mean(vals), 1)

    face_rate = round(sum(1 for s in scored if s["has_face"]) / total * 100, 1)
    cta_rate = round(sum(1 for s in scored if s["has_cta"]) / total * 100, 1)
    educational_rate = round(
        sum(1 for s in scored if s["content_category"] in ("tutorial", "education")) / total * 100, 1
    )

    dates = [s["date"][:10] for s in scored if s["date"]]
    if len(dates) >= 2:
        from datetime import datetime
        try:
            first = datetime.fromisoformat(dates[0])
            last = datetime.fromisoformat(dates[-1])
            weeks = max(1, (last - first).days / 7)
            posting_freq = round(total / weeks, 1)
        except (ValueError, TypeError):
            posting_freq = 0.0
    else:
        posting_freq = 0.0

    dim_labels = {
        "vis": "Visual Quality",
        "hk": "Hook Strength",
        "cl": "Clarity",
        "tr": "Trust Signals",
        "cv": "Conversion",
    }
    content_strength = {dim_labels[k]: round(dim_avgs[k] / 5 * 100) for k in dim_labels}

    score_trend = []
    for s in scored:
        if s["date"]:
            score_trend.append({"date": s["date"][:10], "score": s["creative_score"], "name": s["display_name"]})

    reels_score = round(avg_score / 40 * 100)

    overview_key_findings = _generate_key_findings(scored, avg_score, dim_avgs, face_rate, cta_rate, posting_freq)

    category_counts = Counter(s["content_category"] for s in scored)
    current_mix = {k: round(v / total * 100, 1) for k, v in category_counts.most_common()}

    pillar_counts = Counter(s["content_pillar"] for s in scored)
    current_pillars = {k: round(v / total * 100, 1) for k, v in pillar_counts.most_common()}

    mix_insights = _generate_mix_insights(current_mix, total)

    trust_data = _compute_trust_signals(scored)

    hook_data = _compute_hook_dna(scored)

    intel = _compute_creative_intelligence(scored, avg_score)

    weakness_counts = Counter()
    for s in scored:
        for w in s["weaknesses"]:
            weakness_counts[w] += 1
    most_common_weakness = weakness_counts.most_common(1)[0][0] if weakness_counts else "None"
    urgent_count = sum(1 for s in scored if s["priority"] == "Urgent")

    planning = _compute_planning(scored, current_mix, avg_score, dim_avgs)

    return {
        "total_reels": total,
        "overview": {
            "reels_score": reels_score,
            "avg_creative_score": avg_score,
            "avg_creative_score_max": 40,
            "median_score": median_score,
            "top_score": top_score,
            "hook_strength_score": round(dim_avgs["hk"] / 5 * 100),
            "conversion_strength": round(dim_avgs["cv"] / 5 * 100),
            "posting_frequency": posting_freq,
            "face_presence": face_rate,
            "content_strength_profile": content_strength,
            "dimension_averages": dim_avgs,
            "score_trend": score_trend,
            "key_findings": overview_key_findings,
        },
        "creative_mix": {
            "current_mix": current_mix,
            "current_pillars": current_pillars,
            "recommended_mix": RECOMMENDED_MIX,
            "total_reels": total,
            "insights": mix_insights,
        },
        "trust_signals": trust_data,
        "hook_dna": hook_data,
        "creative_intelligence": intel,
        "creative_audit": {
            "avg_score": avg_score,
            "top_score": top_score,
            "most_common_weakness": most_common_weakness,
            "urgent_fix_count": urgent_count,
            "reels": scored,
        },
        "planning": planning,
    }


def _generate_key_findings(scored, avg_score, dim_avgs, face_rate, cta_rate, posting_freq):
    findings = []

    if avg_score < 25:
        findings.append({
            "text": f"Average creative score of {avg_score}/40 is below the performance threshold. Focus on visual quality, hook strength, and CTA.",
            "severity": "urgent",
        })
    elif avg_score < 32:
        findings.append({
            "text": f"Average creative score of {avg_score}/40 shows room for improvement. Address weakest dimensions first.",
            "severity": "gap",
        })
    else:
        findings.append({
            "text": f"Average creative score of {avg_score}/40 indicates strong content performance.",
            "severity": "strength",
        })

    if face_rate < 50:
        findings.append({
            "text": f"Face presence is {face_rate}% vs industry avg {INDUSTRY_BENCHMARKS['face_presence']}%. Adding a face to reels boosts trust and engagement.",
            "severity": "gap",
        })
    elif face_rate >= 60:
        findings.append({
            "text": f"Face presence at {face_rate}% is strong. Personal connection drives higher retention.",
            "severity": "strength",
        })

    if cta_rate < 50:
        findings.append({
            "text": f"Only {cta_rate}% of reels have a clear CTA. Every reel without a CTA is a missed conversion opportunity.",
            "severity": "gap",
        })

    if posting_freq > 0 and posting_freq < 2:
        findings.append({
            "text": f"Posting frequency of {posting_freq} reels/week is below the 3+ threshold for consistent algorithm distribution.",
            "severity": "gap",
        })
    elif posting_freq >= 3:
        findings.append({
            "text": f"Posting frequency of {posting_freq} reels/week meets the consistency threshold for algorithm reach.",
            "severity": "strength",
        })

    weakest_dim = min(dim_avgs, key=dim_avgs.get)
    strongest_dim = max(dim_avgs, key=dim_avgs.get)
    dim_names = {"vis": "Visual Quality", "hk": "Hook Strength", "cl": "Clarity", "tr": "Trust Signals", "cv": "Conversion", "eng": "Engagement", "dur": "Duration Fit"}

    findings.append({
        "text": f"{dim_names.get(strongest_dim, strongest_dim)} averages {dim_avgs[strongest_dim]}/5 — this is your strongest dimension.",
        "severity": "strength",
    })

    if dim_avgs[weakest_dim] < 3:
        findings.append({
            "text": f"{dim_names.get(weakest_dim, weakest_dim)} at {dim_avgs[weakest_dim]}/5 is your biggest gap. Improving this dimension will have the highest impact on your overall score.",
            "severity": "urgent",
        })

    return findings


def _generate_mix_insights(current_mix, total):
    insights = []
    for category, recommended_pct in RECOMMENDED_MIX.items():
        current_pct = current_mix.get(category, 0)
        diff = current_pct - recommended_pct
        if diff > 15:
            insights.append({
                "text": f"{category.title()} dominates at {current_pct}% — over-indexed vs recommended {recommended_pct}%. Diversify your content mix.",
                "severity": "gap",
            })
        elif current_pct == 0 and recommended_pct >= 15:
            insights.append({
                "text": f"{category.title()} has 0% representation vs recommended {recommended_pct}%. This is a significant content gap.",
                "severity": "urgent",
            })
        elif current_pct == 0 and recommended_pct >= 5:
            insights.append({
                "text": f"{category.title()} is under-represented at 0% vs recommended {recommended_pct}%. A quick win for content variety.",
                "severity": "opportunity",
            })

    unique_categories = sum(1 for v in current_mix.values() if v > 0)
    if unique_categories <= 2:
        insights.append({
            "text": f"Your content mix relies on just {unique_categories} format(s). Expanding variety improves reach and reduces audience fatigue.",
            "severity": "gap",
        })

    return insights


def _compute_trust_signals(scored):
    total = len(scored)
    face_count = sum(1 for s in scored if s["has_face"])
    cta_count = sum(1 for s in scored if s["has_cta"])
    edu_count = sum(1 for s in scored if s["content_category"] in ("tutorial", "education"))

    face_rate = round(face_count / total * 100, 1)
    cta_rate = round(cta_count / total * 100, 1)
    edu_rate = round(edu_count / total * 100, 1)

    signals = {
        "face_presence": {"rate": face_rate, "industry_avg": INDUSTRY_BENCHMARKS["face_presence"], "count": face_count},
        "cta_present": {"rate": cta_rate, "industry_avg": INDUSTRY_BENCHMARKS["cta_present"], "count": cta_count},
        "educational_content": {"rate": edu_rate, "industry_avg": INDUSTRY_BENCHMARKS["educational_content"], "count": edu_count},
    }

    trust_score = round((face_rate * 0.3 + cta_rate * 0.3 + edu_rate * 0.4), 1)

    signal_impact = []
    for signal_name, signal_key in [("Face Present", "has_face"), ("CTA Present", "has_cta")]:
        with_signal = [s["creative_score"] for s in scored if s.get(signal_key)]
        without_signal = [s["creative_score"] for s in scored if not s.get(signal_key)]
        avg_with = round(mean(with_signal), 1) if with_signal else 0
        avg_without = round(mean(without_signal), 1) if without_signal else 0
        signal_impact.append({
            "signal": signal_name,
            "avg_with": avg_with,
            "avg_without": avg_without,
            "lift": round(avg_with - avg_without, 1),
        })

    combos = Counter()
    for s in scored:
        key_parts = []
        if s["has_face"]:
            key_parts.append("Face")
        if s["has_cta"]:
            key_parts.append("CTA")
        if s["content_category"] in ("tutorial", "education"):
            key_parts.append("Educational")
        combo_key = " + ".join(sorted(key_parts)) if key_parts else "No signals"
        combos[combo_key] += 1

    combo_scores = defaultdict(list)
    for s in scored:
        key_parts = []
        if s["has_face"]:
            key_parts.append("Face")
        if s["has_cta"]:
            key_parts.append("CTA")
        if s["content_category"] in ("tutorial", "education"):
            key_parts.append("Educational")
        combo_key = " + ".join(sorted(key_parts)) if key_parts else "No signals"
        combo_scores[combo_key].append(s["creative_score"])

    signal_combinations = []
    for combo, count in combos.most_common():
        avg = round(mean(combo_scores[combo]), 1)
        signal_combinations.append({"combo": combo, "count": count, "avg_score": avg})

    insights = []
    if face_rate < INDUSTRY_BENCHMARKS["face_presence"]:
        diff = INDUSTRY_BENCHMARKS["face_presence"] - face_rate
        insights.append({
            "text": f"Face presence at {face_rate}% is {diff}pp below industry average. Adding a face to reels builds immediate trust.",
            "severity": "opportunity",
        })
    if cta_rate < INDUSTRY_BENCHMARKS["cta_present"]:
        insights.append({
            "text": f"CTA inclusion at {cta_rate}% — every reel without a CTA is a missed conversion opportunity.",
            "severity": "gap",
        })
    if edu_rate < 20:
        insights.append({
            "text": f"Educational content at {edu_rate}% is low. Educational reels build authority and drive saves.",
            "severity": "opportunity",
        })

    return {
        "trust_score": trust_score,
        "signals": signals,
        "signal_impact": signal_impact,
        "signal_combinations": signal_combinations,
        "insights": insights,
    }


def _compute_hook_dna(scored):
    total = len(scored)
    hook_scores = [s["dimensions"]["hk"] for s in scored]
    avg_hook = round(mean(hook_scores), 1)

    type_data = defaultdict(lambda: {"count": 0, "scores": []})
    for s in scored:
        ht = s["hook_type"]
        type_data[ht]["count"] += 1
        type_data[ht]["scores"].append(s["dimensions"]["hk"])

    hook_types = []
    for ht, data in sorted(type_data.items(), key=lambda x: mean(x[1]["scores"]), reverse=True):
        avg = round(mean(data["scores"]), 1)
        hook_types.append({
            "type": ht,
            "count": data["count"],
            "percentage": round(data["count"] / total * 100, 1),
            "avg_score": avg,
        })

    best_hook_type = hook_types[0]["type"] if hook_types else "unknown"

    hook_combos = defaultdict(lambda: {"count": 0, "scores": []})
    for s in scored:
        key = f"{s['hook_type']} + {s['content_category']}"
        hook_combos[key]["count"] += 1
        hook_combos[key]["scores"].append(s["creative_score"])

    top_combos = []
    for combo, data in sorted(hook_combos.items(), key=lambda x: mean(x[1]["scores"]), reverse=True):
        avg = round(mean(data["scores"]), 1)
        pct = round(data["count"] / total * 100, 1)
        perf = "high performing" if avg >= 30 else "moderate" if avg >= 22 else "low performing"
        top_combos.append({"combo": combo, "count": data["count"], "percentage": pct, "avg_score": avg, "performance": perf})

    insights = []
    if best_hook_type != "unknown":
        best_data = type_data[best_hook_type]
        insights.append({
            "text": f'Your best hook type is "{best_hook_type}", averaging {mean(best_data["scores"]):.1f}/5 across {best_data["count"]} reels ({best_data["count"]/total*100:.0f}% of total).',
            "severity": "best_combination",
        })

    insights.append({
        "text": f"Your average hook score across {total} reels is {avg_hook}/5. Focus on opening with a visible result or question.",
        "severity": "general_tip",
    })

    top_intent = max(type_data.items(), key=lambda x: mean(x[1]["scores"]), default=None)
    if top_intent:
        insights.append({
            "text": f'The top-scoring hook type is "{top_intent[0]}" at {mean(top_intent[1]["scores"]):.1f}/5. Use this as your default opening strategy.',
            "severity": "top_pattern",
        })

    return {
        "avg_hook_score": avg_hook,
        "avg_hook_score_max": 5,
        "hook_types": hook_types,
        "best_hook_type": best_hook_type,
        "top_combos": top_combos[:5],
        "insights": insights,
    }


def _compute_creative_intelligence(scored, avg_score):
    high_threshold = max(29, avg_score + 3)
    low_threshold = min(20, avg_score - 5)

    high_performers = [s for s in scored if s["creative_score"] >= high_threshold]
    weak_performers = [s for s in scored if s["creative_score"] <= low_threshold]

    def extract_patterns(group):
        if not group:
            return []
        patterns = []

        vis_avg = mean(s["dimensions"]["vis"] for s in group)
        if vis_avg >= 4:
            patterns.append({
                "letter": "V", "label": "Strong visual production", "category": "Visual",
                "description": f"Average {vis_avg:.1f}/5 visual quality. Clean framing and good lighting dominate these performers.",
                "avg_score": round(mean(s["creative_score"] for s in group), 1),
            })

        face_pct = sum(1 for s in group if s["has_face"]) / len(group) * 100
        if face_pct > 50:
            patterns.append({
                "letter": "F", "label": "Face/person on camera", "category": "Trust",
                "description": f"{face_pct:.0f}% feature a face. Human presence is a consistent performance driver.",
                "avg_score": round(mean(s["creative_score"] for s in group), 1),
            })

        hk_avg = mean(s["dimensions"]["hk"] for s in group)
        if hk_avg >= 3.5:
            patterns.append({
                "letter": "H", "label": "Curiosity or result in frame 1", "category": "Hook",
                "description": f"Hook strength averages {hk_avg:.1f}/5. Opening with a visible result or question drives retention.",
                "avg_score": round(mean(s["creative_score"] for s in group), 1),
            })

        cta_pct = sum(1 for s in group if s["has_cta"]) / len(group) * 100
        if cta_pct > 50:
            patterns.append({
                "letter": "C", "label": "Clear call-to-action present", "category": "Conversion",
                "description": f"{cta_pct:.0f}% include a CTA. A follow prompt or link drives measurably higher engagement.",
                "avg_score": round(mean(s["creative_score"] for s in group), 1),
            })

        return patterns

    high_patterns = extract_patterns(high_performers)
    weak_patterns = extract_patterns(weak_performers)

    if not weak_patterns and weak_performers:
        weak_patterns = [
            {
                "letter": "H", "label": "Weak opening hook", "category": "Hook",
                "description": f"Hook strength averages {mean(s['dimensions']['hk'] for s in weak_performers):.1f}/5. Opening with a result or question in frame 1 can double retention.",
                "avg_score": round(mean(s["creative_score"] for s in weak_performers), 1),
            },
            {
                "letter": "V", "label": "Below-average visual quality", "category": "Visual",
                "description": f"Visual quality scores {mean(s['dimensions']['vis'] for s in weak_performers):.1f}/5. Improve lighting and framing.",
                "avg_score": round(mean(s["creative_score"] for s in weak_performers), 1),
            },
        ]

    total = len(scored)
    face_rate = round(sum(1 for s in scored if s["has_face"]) / total * 100, 1)
    cta_rate = round(sum(1 for s in scored if s["has_cta"]) / total * 100, 1)
    edu_rate = round(sum(1 for s in scored if s["content_category"] in ("tutorial", "education")) / total * 100, 1)

    signal_summary = {
        "face_presence_rate": face_rate,
        "cta_rate": cta_rate,
        "educational_rate": edu_rate,
        "avg_score": round(mean(s["creative_score"] for s in scored), 1),
        "avg_score_efficiency": round(mean(s["creative_score"] for s in scored) / 40 * 100, 1),
    }

    opportunities = _generate_opportunities(scored, face_rate, cta_rate, edu_rate)

    ai_insights = _generate_ai_insights(scored, avg_score)

    return {
        "high_threshold": high_threshold,
        "low_threshold": low_threshold,
        "high_performing": {
            "count": len(high_performers),
            "patterns": high_patterns,
        },
        "weak": {
            "count": len(weak_performers),
            "patterns": weak_patterns,
        },
        "signal_summary": signal_summary,
        "opportunities": opportunities,
        "ai_insights": ai_insights,
    }


def _generate_opportunities(scored, face_rate, cta_rate, edu_rate):
    opportunities = []

    if face_rate < 50:
        opportunities.append({
            "title": "Face-to-camera reels",
            "description": f"Only {face_rate}% of reels feature a face. Face-present content drives higher trust and engagement. No scripting required.",
            "impact": "High impact",
            "effort": "Low effort",
            "current_rate": face_rate,
        })

    if edu_rate < 30:
        opportunities.append({
            "title": "Educational content series",
            "description": f"Educational content at {edu_rate}%. Explainer reels build authority and drive saves — top performers use 25%+ educational content.",
            "impact": "High impact",
            "effort": "Medium effort",
            "current_rate": edu_rate,
        })

    if cta_rate < 70:
        opportunities.append({
            "title": "CTA upgrade across all reels",
            "description": f"CTA inclusion at {cta_rate}%. Adding a clear CTA to every reel costs nothing and can double follower conversion.",
            "impact": "High impact",
            "effort": "Very low effort",
            "current_rate": cta_rate,
        })

    hook_scores = [s["dimensions"]["hk"] for s in scored]
    if mean(hook_scores) < 4:
        opportunities.append({
            "title": "Hook A/B test sprint",
            "description": f"Average hook score {mean(hook_scores):.1f}/5. Run 3 reels with different hook styles (question, shocking stat, result) over 2 weeks to identify what drives retention.",
            "impact": "High impact",
            "effort": "Low effort",
            "current_rate": None,
        })

    vis_scores = [s["dimensions"]["vis"] for s in scored]
    if mean(vis_scores) < 4:
        opportunities.append({
            "title": "Visual quality upgrade",
            "description": f"Visual quality averages {mean(vis_scores):.1f}/5. A single high-production showcase reel builds reusable B-roll and ambient trust.",
            "impact": "Medium impact",
            "effort": "Medium effort",
            "current_rate": None,
        })

    return opportunities


def _generate_ai_insights(scored, avg_score):
    insights = []

    high_performers = [s for s in scored if s["creative_score"] >= avg_score + 3]
    if high_performers:
        common_traits = []
        if mean(s["dimensions"]["vis"] for s in high_performers) >= 4:
            common_traits.append("strong visuals")
        if mean(s["dimensions"]["hk"] for s in high_performers) >= 4:
            common_traits.append("strong hook")
        if sum(1 for s in high_performers if s["has_cta"]) / len(high_performers) > 0.5:
            common_traits.append("clear CTA")
        if common_traits:
            insights.append({
                "category": "Content Pattern",
                "text": f"Your highest-scoring reels share these traits: {', '.join(common_traits)}. Applying this structure consistently could lift your average from {avg_score} to ~{min(40, avg_score + 5)}/40.",
            })

    hook_type_scores = defaultdict(list)
    for s in scored:
        hook_type_scores[s["hook_type"]].append(s["creative_score"])
    best_hook = max(hook_type_scores.items(), key=lambda x: mean(x[1]), default=None)
    if best_hook:
        insights.append({
            "category": "Hook Analysis",
            "text": f'Hook strength averages {mean(s["dimensions"]["hk"] for s in scored):.1f}/5. Your top hook type is "{best_hook[0]}" — use it as the default opening format.',
        })

    trust_gap = []
    face_rate = sum(1 for s in scored if s["has_face"]) / len(scored) * 100
    cta_rate = sum(1 for s in scored if s["has_cta"]) / len(scored) * 100
    if face_rate < 50:
        trust_gap.append(f"face presence {face_rate:.0f}%")
    if cta_rate < 60:
        trust_gap.append(f"CTA rate {cta_rate:.0f}%")
    if trust_gap:
        insights.append({
            "category": "Trust Gap",
            "text": f"Trust signal audit: {', '.join(trust_gap)}. Closing these gaps would add an estimated +3-5 pts to your average score.",
        })

    category_scores = defaultdict(list)
    for s in scored:
        category_scores[s["content_category"]].append(s["creative_score"])
    best_cat = max(category_scores.items(), key=lambda x: mean(x[1]), default=None)
    if best_cat:
        insights.append({
            "category": "Creative Mix",
            "text": f'Your best-performing content category is "{best_cat[0]}" averaging {mean(best_cat[1]):.1f}/40 and making up {len(best_cat[1])/len(scored)*100:.0f}% of your reels.',
        })

    return insights


def _compute_planning(scored, current_mix, avg_score, dim_avgs):
    recommended = {}
    for cat in set(list(current_mix.keys()) + list(RECOMMENDED_MIX.keys())):
        current = current_mix.get(cat, 0)
        target = RECOMMENDED_MIX.get(cat, 0)
        diff = target - current
        recommended[cat] = {"current": current, "target": target, "diff_pp": round(diff, 1)}

    projected_avg = min(40, avg_score + 5.5)
    projected_hook = min(5, dim_avgs["hk"] + 0.8)
    projected_trust = min(100, dim_avgs["tr"] / 5 * 100 + 18)

    projected_impact = {
        "avg_score": {"current": avg_score, "projected": round(projected_avg, 1)},
        "hook_avg": {"current": dim_avgs["hk"], "projected": round(projected_hook, 1)},
        "trust_score": {"current": round(dim_avgs["tr"] / 5 * 100, 1), "projected": round(projected_trust, 1)},
        "projected_lift": round(projected_avg - avg_score, 1),
    }

    content_ideas = []
    if sum(1 for s in scored if s["has_face"]) / len(scored) < 0.5:
        content_ideas.append({
            "type": "Face-to-camera",
            "title": "Personal story or tip",
            "hook": '"Here\'s what nobody tells you about..."',
            "estimated_score": "~33/40",
            "difficulty": "Low",
        })
    content_ideas.append({
        "type": "Educational",
        "title": "How-to explainer reel",
        "hook": '"3 things you need to know about..."',
        "estimated_score": "~31/40",
        "difficulty": "Very low",
    })
    content_ideas.append({
        "type": "Before/After",
        "title": "Transformation showcase",
        "hook": '"Watch this transformation..."',
        "estimated_score": "~30/40",
        "difficulty": "Low",
    })

    return {
        "recommended_mix": recommended,
        "projected_impact": projected_impact,
        "content_ideas": content_ideas,
    }
