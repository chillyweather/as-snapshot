"""The report of the Reason Catalogue command (Issue #1351): one content, as JSON and as Markdown.

``build_report`` turns the Note Labels and the run record into the report's
content; ``render_report`` prints that same content as Markdown, so the two
can never disagree. Only ``autoscout.reason_catalogue`` imports this module.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

STATUSES = ("reject", "already_known", "interested", "maybe_watch", "needs_deeper_analysis")
PERIODS = ("development", "held_out", "undated")
GROUPS = ("rejection", "interest")
EXAMPLES_PER_REASON = 5
OUTCOMES = ("reasons", "no_reason", "unclear", "failure")


def period_names(boundary: str) -> dict[str, str]:
    return {
        "development": f"development (decided before {boundary})",
        "held_out": f"held-out (decided on or after {boundary})",
        "undated": "undated (no decision date)",
    }


def _listed(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "candidate_id": record["candidate_id"],
        "decision_date": record["decision_date"],
        "period": record["period"],
        "editor_status": record["editor_status"],
        "note": record["note"],
        "cause": record.get("cause"),
    }


def _examples(records: list[dict[str, Any]]) -> list[str]:
    """Up to five distinct notes verbatim, the first in Candidate ID order: a fixed choice."""
    examples: list[str] = []
    for record in sorted(records, key=lambda item: (item["candidate_id"], item["decision_date"] or "")):
        if record["note"] not in examples:
            examples.append(record["note"])
        if len(examples) == EXAMPLES_PER_REASON:
            break
    return examples


def _reason_entry(reason: dict[str, Any], records: list[dict[str, Any]]) -> dict[str, Any]:
    statuses = Counter(record["editor_status"] for record in records)
    periods = Counter(record["period"] for record in records)
    return {
        "id": reason["id"],
        "name_en": reason["name_en"],
        "name_ru": reason["name_ru"],
        "definition": reason["definition"],
        "total": len(records),
        "by_status": {status: statuses.get(status, 0) for status in STATUSES},
        "by_period": {period: periods.get(period, 0) for period in PERIODS},
        "examples": _examples(records),
    }


def build_report(records: list[dict[str, Any]], run_info: dict[str, Any]) -> dict[str, Any]:
    """The report's content from the Note Labels and the run record."""
    boundary = str(run_info.get("held_out_from") or "")
    reasons = (run_info.get("catalogue") or {}).get("reasons") or []
    by_reason: dict[str, list[dict[str, Any]]] = {reason["id"]: [] for reason in reasons}
    for record in records:
        if record["outcome"] == "reasons":
            for reason in record["reasons"]:
                by_reason.setdefault(reason["id"], []).append(record)
    groups = {
        group: [_reason_entry(reason, by_reason[reason["id"]]) for reason in reasons if reason["group"] == group]
        for group in GROUPS
    }
    outcomes = Counter(record["outcome"] for record in records)
    return {
        "periods": {"held_out_from": boundary, "names": period_names(boundary)},
        "groups": groups,
        "outcomes": {**{outcome: outcomes.get(outcome, 0) for outcome in OUTCOMES}, "total": len(records)},
        "not_labelled": run_info.get("not_labelled", 0),
        "unclear": [_listed(record) for record in records if record["outcome"] == "unclear"],
        "failures": [_listed(record) for record in records if record["outcome"] == "failure"],
        "no_reason": [_listed(record) for record in records if record["outcome"] == "no_reason"],
        "cache": run_info.get("cache") or {},
        "recheck": run_info.get("recheck"),
        "spend": run_info.get("spend") or {},
        "versions": {
            "corpus": run_info.get("corpus") or {},
            "catalogue_version": (run_info.get("catalogue") or {}).get("version"),
            "prompt_version": run_info.get("prompt_version"),
            "model_pin": run_info.get("model_pin") or {},
        },
    }


def _quote(text: str) -> str:
    return "> " + "\n> ".join(str(text).splitlines() or [""])


def _counts(title: str, counts: dict[str, int], names: dict[str, str] | None = None) -> str:
    parts = [f"{(names or {}).get(key, key)} {value}" for key, value in counts.items()]
    return f"- {title}: " + ", ".join(parts)


def _render_reason(entry: dict[str, Any], names: dict[str, str]) -> list[str]:
    lines = [
        f"### {entry['id']}: {entry['name_en']} / {entry['name_ru']}",
        "",
        entry["definition"],
        "",
        f"- Total: {entry['total']}",
        _counts("By status", entry["by_status"]),
        _counts("By period", entry["by_period"], names),
        "",
    ]
    if entry["examples"]:
        lines += ["Examples:", ""]
        for example in entry["examples"]:
            lines += [_quote(example), ""]
    return lines


def _render_listed(title: str, items: list[dict[str, Any]], names: dict[str, str], with_cause: bool) -> list[str]:
    lines = [f"## {title} ({len(items)})", ""]
    for item in items:
        date = item["decision_date"] or "no date"
        cause = f", cause {item['cause']}" if with_cause else ""
        lines += [f"- {item['candidate_id']}, {date}, {names[item['period']]}, {item['editor_status']}{cause}:", ""]
        lines += [_quote(item["note"]), ""]
    return lines


def _render_figures(title: str, figures: dict[str, Any] | None) -> list[str]:
    if not figures:
        return [f"## {title}", "", "None.", ""]
    return [f"## {title}", "", *[f"- {key}: {figures[key]}" for key in sorted(figures)], ""]


def render_report(report: dict[str, Any]) -> str:
    """The report as Markdown, from the same content as the JSON."""
    names = report["periods"]["names"]
    outcomes = report["outcomes"]
    lines = [
        "# Reason Catalogue report",
        "",
        f"Periods: {', '.join(names[period] for period in PERIODS)}.",
        "",
        f"- Notes labelled: {outcomes['total']}",
        *[f"- Outcome {outcome}: {outcomes[outcome]}" for outcome in OUTCOMES],
        f"- Not labelled (no note or a bare refusal): {report['not_labelled']}",
        "",
    ]
    for group, title in (("rejection", "Reasons for rejection"), ("interest", "Reasons for interest")):
        lines += [f"## {title}", ""]
        for entry in report["groups"][group]:
            lines += _render_reason(entry, names)
    lines += _render_listed("Unclear notes", report["unclear"], names, True)
    lines += _render_listed("Failures", report["failures"], names, True)
    lines += _render_listed("Notes that fit no reason", report["no_reason"], names, False)
    lines += _render_figures("Cache", report["cache"])
    lines += _render_figures("Recheck", report["recheck"])
    lines += _render_figures("Spend", report["spend"])
    versions = report["versions"]
    lines += [
        "## Versions",
        "",
        f"- Corpus: {versions['corpus'].get('directory')}, source commit {versions['corpus'].get('source_commit')}, "
        f"records {versions['corpus'].get('records_sha256')}",
        f"- Catalogue: {versions['catalogue_version']}",
        f"- Prompt: {versions['prompt_version']}",
        "- Model pin: " + ", ".join(f"{key} {value}" for key, value in sorted(versions["model_pin"].items())),
        "",
    ]
    return "\n".join(lines)
