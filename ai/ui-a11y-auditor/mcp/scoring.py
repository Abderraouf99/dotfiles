"""Deterministic WCAG 2.1/2.2 POUR Accessibility Scoring Engine (0-100).

Shared across Web (CDP/BiDi) and Flutter (DevTools/VM Service) audits so
scores, principle breakdowns, severity weights, and conformance ratings
are consistent regardless of UI technology.
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple


PRINCIPLE_WEIGHTS: Dict[str, float] = {
    "perceivable": 0.30,
    "operable": 0.30,
    "understandable": 0.20,
    "robust": 0.20,
}

# (base_penalty_first_instance, per_extra_instance_penalty, max_penalty_per_rule)
SEVERITY_PENALTIES: Dict[str, Tuple[float, float, float]] = {
    "critical": (25.0, 3.0, 45.0),
    "serious": (15.0, 2.0, 30.0),
    "moderate": (8.0, 1.0, 18.0),
    "minor": (3.0, 0.5, 8.0),
}

SEVERITY_ORDER = {"critical": 0, "serious": 1, "moderate": 2, "minor": 3}


def normalize_principle(value: str) -> str:
    v = (value or "").strip().lower()
    if v in PRINCIPLE_WEIGHTS:
        return v
    if v.startswith("p"):
        return "perceivable"
    if v.startswith("o"):
        return "operable"
    if v.startswith("u"):
        return "understandable"
    return "robust"


def normalize_severity(value: str) -> str:
    v = (value or "").strip().lower()
    if v in SEVERITY_PENALTIES:
        return v
    mapping = {
        "high": "serious",
        "medium": "moderate",
        "low": "minor",
        "blocker": "critical",
        "error": "serious",
        "warning": "moderate",
        "info": "minor",
    }
    return mapping.get(v, "moderate")


def compute_accessibility_score(
    findings: List[Dict[str, Any]],
    passed_checks: int = 0,
    platform: str = "unknown",
) -> Dict[str, Any]:
    """Compute a 0-100 weighted WCAG POUR score from structured accessibility findings.

    Each finding should contain:
      - rule_id: str (unique rule identifier for diminishing-returns grouping)
      - principle: perceivable | operable | understandable | robust
      - severity: critical | serious | moderate | minor
      - wcag: str (e.g. "1.4.3 Contrast (Minimum) (AA)")
      - message: str
      - count: optional int (defaults to 1)
    """
    grouped: Dict[Tuple[str, str], Dict[str, Any]] = {}
    severity_counts = {"critical": 0, "serious": 0, "moderate": 0, "minor": 0}
    has_level_a_critical = False

    for f in findings:
        principle = normalize_principle(str(f.get("principle", "robust")))
        severity = normalize_severity(str(f.get("severity", "moderate")))
        rule_id = str(f.get("rule_id") or f.get("id") or f.get("message", "unknown"))
        count = max(1, int(f.get("count", 1)))
        wcag = str(f.get("wcag", ""))

        severity_counts[severity] += count
        if severity == "critical" and ("(A)" in wcag or "Level A" in wcag or not wcag):
            has_level_a_critical = True

        key = (principle, rule_id)
        if key not in grouped:
            grouped[key] = {"severity": severity, "count": count}
        else:
            grouped[key]["count"] += count
            if SEVERITY_ORDER[severity] < SEVERITY_ORDER[grouped[key]["severity"]]:
                grouped[key]["severity"] = severity

    principle_penalties: Dict[str, float] = {k: 0.0 for k in PRINCIPLE_WEIGHTS}
    for (principle, _rule_id), info in grouped.items():
        base, extra, cap = SEVERITY_PENALTIES[info["severity"]]
        pen = min(cap, base + extra * max(0, info["count"] - 1))
        principle_penalties[principle] += pen

    principle_scores: Dict[str, int] = {
        p: max(0, int(round(100.0 - principle_penalties[p])))
        for p in PRINCIPLE_WEIGHTS
    }

    overall = int(
        round(
            sum(principle_scores[p] * w for p, w in PRINCIPLE_WEIGHTS.items())
        )
    )
    overall = max(0, min(100, overall))

    if has_level_a_critical:
        conformance = "Fails WCAG 2.1/2.2 Level A (critical blocker present)"
        grade = "D" if overall >= 55 else "F"
    elif overall >= 95 and severity_counts["serious"] == 0:
        conformance = "Strong WCAG 2.1/2.2 AA"
        grade = "A+"
    elif overall >= 90 and severity_counts["critical"] == 0:
        conformance = "Good WCAG 2.1/2.2 AA"
        grade = "A"
    elif overall >= 80:
        conformance = "Mostly Conformant (minor AA gaps)"
        grade = "B"
    elif overall >= 65:
        conformance = "Partially Conformant (moderate A/AA violations)"
        grade = "C"
    elif overall >= 50:
        conformance = "Needs Significant Work"
        grade = "D"
    else:
        conformance = "Poor / Severe Accessibility Barriers"
        grade = "F"

    return {
        "platform": platform,
        "overall_score": overall,
        "grade": grade,
        "conformance": conformance,
        "principle_scores": principle_scores,
        "principle_weights": PRINCIPLE_WEIGHTS,
        "severity_counts": severity_counts,
        "total_issues": sum(severity_counts.values()),
        "unique_rules_violated": len(grouped),
        "passed_checks": passed_checks,
    }
