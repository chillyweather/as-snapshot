"""What a Content Description changes for a candidate, as pure functions.

A description that arrives after the pipeline ran can conclude a ``partial``
Visible Risk screen (issue #714), match an active Hard Rule, and match a Soft
Preference (issue #747). The weekly post-enrichment refresh judges every
current candidate this way, and ``apply-description`` (#749) judges the one
book it changes, in its preview and in its apply. All of them compute the
changes here, so they cannot disagree; nothing here reads or writes a file.
"""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass
from dataclasses import field
from typing import Any

from autoscout.editorial_taste_profile import SOFT_PREFERENCE_RESULT_FIELDS
from autoscout.editorial_taste_profile import hide_candidates_by_rules
from autoscout.editorial_taste_profile import reapply_soft_preferences
from autoscout.scouting_candidates import VISIBLE_RISK_RESULT_FIELDS
from autoscout.scouting_candidates import ScoutingCandidate

VISIBLE_RISK_CHANGE_REASON = "Visible Risk status changed"


@dataclass(frozen=True)
class RiskRescreen:
    """The candidates after the rescreen, and what changed by identity key.

    *result_fields* reach every copy of a candidate, *labels* (the Material
    Change label) the candidate snapshots only, and *history_fields* Candidate
    History only.
    """

    candidates: list[dict[str, Any]]
    result_fields: dict[str, dict[str, Any]] = field(default_factory=dict)
    labels: dict[str, dict[str, Any]] = field(default_factory=dict)
    history_fields: dict[str, dict[str, Any]] = field(default_factory=dict)


def rescreen_visible_risk(
    candidates: Sequence[Mapping[str, Any]], stored_statuses: Mapping[str, str], run_date: str = ""
) -> RiskRescreen:
    """Screen the ``partial`` candidates again and label a concluded status that differs from the stored one.

    *stored_statuses* is the Candidate History verdict by identity key, the
    previous run's. A concluded status that differs from it is the Material
    Change the pipeline could not label.
    """
    result = RiskRescreen([])
    for candidate in candidates:
        entity = ScoutingCandidate(deepcopy(dict(candidate)))
        if entity.rescreen_visible_risk():
            identity_key = entity.identity_key()
            result.result_fields[identity_key] = {name: entity.data.get(name) for name in VISIBLE_RISK_RESULT_FIELDS}
            stored = stored_statuses.get(identity_key, "")
            current = str(entity.data.get("visible_risk_status", ""))
            if stored and current and current != stored and entity.data.get("update_delta") != "new":
                reasons = [str(reason) for reason in entity.data.get("material_change_reasons") or []]
                if VISIBLE_RISK_CHANGE_REASON not in reasons:
                    reasons.append(VISIBLE_RISK_CHANGE_REASON)
                entity.data["material_change_reasons"] = reasons
                if entity.data.get("update_delta") != "upgraded":
                    entity.data["update_delta"] = "changed"
                result.labels[identity_key] = {
                    "material_change_reasons": reasons,
                    "update_delta": entity.data["update_delta"],
                }
                if run_date:
                    result.history_fields[identity_key] = {"last_material_change_date": run_date}
        result.candidates.append(entity.data)
    return result


@dataclass(frozen=True)
class HardRuleHides:
    """The candidates no Hard Rule matches, the hidden records, and the Candidate History marks by identity key."""

    remaining: list[dict[str, Any]]
    hidden: list[dict[str, Any]]
    history_marks: dict[str, dict[str, Any]]


def hide_by_hard_rules(candidates: Sequence[dict[str, Any]], profile: dict[str, Any], run_date: str) -> HardRuleHides:
    """Split *candidates* into those an active Hard Rule matches and the rest."""
    _visible, hidden = hide_candidates_by_rules(
        [ScoutingCandidate(deepcopy(dict(candidate))) for candidate in candidates], profile
    )
    hidden_keys = {str(record["identity_key"]) for record in hidden}
    return HardRuleHides(
        [candidate for candidate in candidates if str(candidate.get("identity_key", "")) not in hidden_keys],
        hidden,
        {
            str(record["identity_key"]): {
                "hidden_by_rule_id": str(record["hidden_by_rule_id"]),
                "hidden_by_rule_reason": str(record["reason"]),
                "last_hidden_by_rule_date": run_date,
            }
            for record in hidden
        },
    )


@dataclass(frozen=True)
class SoftPreferenceResult:
    """The candidates after the Soft Preferences, the changed fields by identity key, and the per-entry effects."""

    candidates: list[dict[str, Any]]
    result_fields: dict[str, dict[str, Any]]
    effects: dict[str, dict[str, int]]


def judge_soft_preferences(candidates: Sequence[dict[str, Any]], profile: dict[str, Any]) -> SoftPreferenceResult:
    """Judge *candidates* against the Soft Preferences again, never on top of an earlier nudge."""
    entities = [ScoutingCandidate(deepcopy(dict(candidate))) for candidate in candidates]
    effects = reapply_soft_preferences(entities, profile)
    changed: dict[str, dict[str, Any]] = {}
    updated: list[dict[str, Any]] = []
    for candidate, entity in zip(candidates, entities, strict=True):
        result = {name: entity.data.get(name) or "" for name in SOFT_PREFERENCE_RESULT_FIELDS}
        if result == {name: candidate.get(name) or "" for name in SOFT_PREFERENCE_RESULT_FIELDS}:
            updated.append(candidate)
            continue
        changed[entity.identity_key()] = result
        updated.append({**candidate, **result})
    return SoftPreferenceResult(updated, changed, effects)
