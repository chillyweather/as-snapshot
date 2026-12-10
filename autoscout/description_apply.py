"""Apply one Content Description to one book after a weekly run: ``apply-description`` (#749).

The editor gives a text, or asks the agent to find one. The command resolves
exactly one book, previews what storing the text changes, and stores it only
when the confirmed call carries the preview's digest. It never searches,
calls a model or rewords the text.

The plan is computed by one pure function, ``build_plan``, for the preview
and for the apply, and is computed again inside the store transaction that
writes it. Candidate History, the latest candidates, the current candidates,
the run's copy of history, ``hidden-by-rule.json`` and the feedback marker
land together or not at all (``publish_files_with_state``). The derived
reports and the review are recomputed after that; both are idempotent, so
repeating the confirmed command after an interruption finishes the work
without writing canonical state again.

Only the one book is judged. Every other book keeps its record and its row.
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from contextlib import redirect_stdout
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from dataclasses import field
from datetime import date
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from autoscout.autobiographical_context import autobiographical_subject_context_warning
from autoscout.book_numbers import BookNumbers
from autoscout.config import resolve_weekly_portfolio_or_raise
from autoscout.content_description import DESCRIPTION_BACKFILLED_PROVENANCE
from autoscout.content_description import DESCRIPTION_BELOW_DEPTH_STATUS
from autoscout.content_description import DESCRIPTION_EDITOR_CORRECTED_PROVENANCE
from autoscout.content_description import MAX_RETAINED_EVIDENCE_URL_LENGTH
from autoscout.content_description import MAX_RETAINED_EVIDENCE_URLS
from autoscout.content_description import REPLACED_DESCRIPTION_FIELDS
from autoscout.content_description import current_english_description
from autoscout.content_description import has_nonfallback_description
from autoscout.content_description import validate_content_description
from autoscout.content_description import write_operator_description
from autoscout.description_depth import assess_description_depth
from autoscout.description_diagnostics import record_final_description_facts
from autoscout.description_projection import project_history_descriptions
from autoscout.description_projection import rows_of_record
from autoscout.editorial_taste_profile import PreparedRule
from autoscout.editorial_taste_profile import active_hard_rules
from autoscout.editorial_taste_profile import active_soft_preferences
from autoscout.editorial_taste_profile import editorial_taste_profile_effects
from autoscout.editorial_taste_profile import recorded_soft_preference_effects
from autoscout.editorial_taste_profile import rule_matchable_candidate
from autoscout.feedback_finalization import FeedbackMarkerSeal
from autoscout.feedback_finalization import feedback_marker_path
from autoscout.fit_scores import read_fit_scores
from autoscout.git_envelope import weekly_run_in_progress
from autoscout.hidden_card_categories import CategoryHide
from autoscout.json_io import read_json
from autoscout.json_io import serialize_json
from autoscout.pipeline import refresh_derived_reports
from autoscout.post_enrichment import hide_by_hard_rules
from autoscout.post_enrichment import judge_soft_preferences
from autoscout.post_enrichment import rescreen_visible_risk
from autoscout.probable_duplicates import load_dismissals
from autoscout.reporting import readiness_config
from autoscout.review_hiding import HIDDEN_BY_HARD_RULE
from autoscout.review_hiding import category_hides_from_config
from autoscout.review_hiding import withdrawn_source_names_from_config
from autoscout.review_rendering import assemble_cumulative_review
from autoscout.review_rendering import current_review_candidates
from autoscout.review_rendering import exclusions_by_identity
from autoscout.review_rendering import historical_review_candidate
from autoscout.review_rendering import linked_decision_finder
from autoscout.review_rendering import render_review
from autoscout.review_row_resolution import AMBIGUOUS
from autoscout.review_row_resolution import NOT_FOUND
from autoscout.review_row_resolution import RESOLVED
from autoscout.review_row_resolution import ReturnedRow
from autoscout.review_row_resolution import ReviewRowResolver
from autoscout.safe_artifacts import SafeArtifactError
from autoscout.safe_artifacts import SafeArtifactRecoveryError
from autoscout.safe_artifacts import bundle_write_lock
from autoscout.safe_artifacts import publish_bundle
from autoscout.source_probe import valid_http_url
from autoscout.source_trial import trial_sources_from_config
from autoscout.state_publication import publish_files_with_state
from autoscout.state_store import Collection
from autoscout.state_store import StateStore
from autoscout.state_store import StateStoreError
from autoscout.state_store import exports_into
from autoscout.state_store import open_state_store
from autoscout.visible_risk_coverage import SCREENED
from autoscout.visible_risk_coverage import VISIBLE_RISK_SCREEN_COVERAGE_FIELD
from autoscout.visible_risk_coverage import recorded_coverage
from autoscout.weekly_report import RUN_HISTORY_COPY
from autoscout.weekly_report import WeeklyReportStore
from autoscout.weekly_report import WeeklyReportTransactionInProgress

APPLIED_EXIT = 0
REFUSED_EXIT = 1
INPUT_ERROR_EXIT = 2
PREVIEW_EXIT = 3
SAVED_NOT_REFRESHED_EXIT = 5
RUN_IN_PROGRESS_EXIT = 6
#: The exit codes of a confirmed call whose description is stored.
SAVED_EXITS = frozenset({APPLIED_EXIT, SAVED_NOT_REFRESHED_EXIT})

ORIGIN_EDITOR = "editor"
ORIGIN_AGENT = "agent"
_PROVENANCE_OF_ORIGIN = {
    ORIGIN_EDITOR: DESCRIPTION_EDITOR_CORRECTED_PROVENANCE,
    ORIGIN_AGENT: DESCRIPTION_BACKFILLED_PROVENANCE,
}
ORIGINS = tuple(_PROVENANCE_OF_ORIGIN)

REFRESH_NOW = "applied_with_the_description"
REFRESH_LATER = "waits_until_the_book_returns"
_DIGEST_VERSION = 1


class ApplyRefused(Exception):
    """The request is refused and nothing is written."""

    def __init__(self, exit_code: int, reason_code: str, error: str, **details: Any) -> None:
        super().__init__(error)
        self.exit_code = exit_code
        self.payload = {"status": "refused", "reason_code": reason_code, "error": error, **details}


@dataclass(frozen=True)
class ApplyRequest:
    """What the caller asks for, as given."""

    identity_key: str
    number: str
    origin: str
    text_file: Path
    source_urls: tuple[str, ...] = ()


@dataclass(frozen=True)
class CheckedRequest:
    """The same request with its text validated; ``text`` is exactly what is stored."""

    identity_key: str
    number: str
    provenance: str
    text: str
    source_urls: tuple[str, ...]
    text_normalised: bool


@dataclass(frozen=True)
class ApplyPaths:
    state_dir: Path
    output_dir: Path
    config_path: Path | None


def _checked_urls(urls: Sequence[str]) -> tuple[str, ...]:
    checked: dict[str, None] = {}
    for url in urls:
        if not valid_http_url(url) or "@" in urlsplit(url).netloc or not url.isprintable():
            raise ApplyRefused(INPUT_ERROR_EXIT, "source_url_invalid", "a source must be an http(s) URL", url=url)
        if len(url) > MAX_RETAINED_EVIDENCE_URL_LENGTH:
            raise ApplyRefused(
                INPUT_ERROR_EXIT,
                "source_url_invalid",
                f"a source URL may hold at most {MAX_RETAINED_EVIDENCE_URL_LENGTH} characters",
                url=url,
            )
        checked[url] = None
    if len(checked) > MAX_RETAINED_EVIDENCE_URLS:
        raise ApplyRefused(
            INPUT_ERROR_EXIT, "too_many_source_urls", f"at most {MAX_RETAINED_EVIDENCE_URLS} sources can be stored"
        )
    return tuple(checked)


def check_request(request: ApplyRequest) -> CheckedRequest:
    """Validate the request without reading state; :class:`ApplyRefused` names what is wrong."""
    provenance = _PROVENANCE_OF_ORIGIN.get(request.origin)
    if provenance is None:
        raise ApplyRefused(INPUT_ERROR_EXIT, "origin_invalid", "--origin must be editor or agent")
    if bool(request.identity_key.strip()) == bool(request.number.strip()):
        raise ApplyRefused(INPUT_ERROR_EXIT, "book_not_named", "name the book by --identity-key or by --number")
    urls = _checked_urls(request.source_urls)
    if request.origin == ORIGIN_AGENT and not urls:
        raise ApplyRefused(
            INPUT_ERROR_EXIT, "source_url_required", "a text the agent found needs at least one --source-url"
        )
    try:
        text = request.text_file.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as error:
        raise ApplyRefused(INPUT_ERROR_EXIT, "text_file_unreadable", str(error)) from error
    validated, reason = validate_content_description(text)
    if validated is None:
        raise ApplyRefused(INPUT_ERROR_EXIT, "text_invalid", str(reason))
    if not has_nonfallback_description(validated):
        raise ApplyRefused(INPUT_ERROR_EXIT, "text_is_placeholder", "the placeholder is never stored as a description")
    return CheckedRequest(
        request.identity_key.strip(),
        request.number.strip(),
        provenance,
        validated,
        urls,
        validated != text.strip(),
    )


@dataclass(frozen=True)
class ReviewInputs:
    """What else the review reads to draw a book's cards and to withhold them."""

    #: Excluded Candidate History and the run's exclusions, in the renderer's order.
    excluded_history: list[Any]
    current_exclusions: list[Any]
    suppressed: list[Any]
    editor_rows: list[dict[str, str]]
    withdrawn_sources: frozenset[str]
    category_hides: tuple[CategoryHide, ...]
    dismissals: list[dict[str, Any]]


@dataclass(frozen=True)
class ApplyInputs:
    """Everything the outcome can depend on, read once."""

    history: list[dict[str, Any]]
    latest: list[dict[str, Any]]
    aliases: dict[str, Any]
    profile: dict[str, Any]
    visibility: list[Any]
    current: list[dict[str, Any]] | None
    run_date: str
    review: ReviewInputs


def _read_records(path: Path) -> list[dict[str, Any]] | None:
    value: list[dict[str, Any]] | None = read_json(path, default=None)
    if value is not None and not _is_records(value):
        raise ValueError(f"{path.name} must be a list of records")
    return value


def _is_records(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(record, dict) for record in value)


def _read_review_inputs(store: StateStore, paths: ApplyPaths) -> ReviewInputs:
    """Read them as the renderer does.

    A configuration or a dismissals file that cannot be used withholds nothing
    here: ``check_refresh_inputs`` refuses it before anything is stored.
    """
    withdrawn_sources: frozenset[str] = frozenset()
    category_hides: tuple[CategoryHide, ...] = ()
    dismissals: list[dict[str, Any]] = []
    with suppress(OSError, ValueError, TypeError, AttributeError):
        if paths.config_path is not None:
            withdrawn_sources = withdrawn_source_names_from_config(paths.config_path)
            category_hides = category_hides_from_config(paths.config_path)
    with suppress(OSError, ValueError):
        dismissals = load_dismissals(paths.state_dir)
    excluded_history = store.read(Collection.EXCLUDED_CANDIDATE_HISTORY)
    snapshot = WeeklyReportStore(paths.output_dir).snapshot("renderable")
    current_exclusions = snapshot.json("internal-exclusions.json", [])
    suppressed = snapshot.json("suppressed-candidates.json", [])
    editor_rows = snapshot.csv("editor-facing.csv", [])
    return ReviewInputs(
        excluded_history if isinstance(excluded_history, list) else [],
        current_exclusions if isinstance(current_exclusions, list) else [],
        suppressed if isinstance(suppressed, list) else [],
        editor_rows if isinstance(editor_rows, list) else [],
        withdrawn_sources,
        category_hides,
        dismissals,
    )


def read_inputs(store: StateStore, paths: ApplyPaths) -> ApplyInputs:
    """Read the state and the run's files; :class:`ApplyRefused` when one is unusable."""
    report = WeeklyReportStore(paths.output_dir)
    try:
        history = store.read(Collection.CANDIDATE_HISTORY)
        latest = store.read(Collection.LATEST_SCOUTING_CANDIDATES)
        visibility = store.read(Collection.CANDIDATE_VISIBILITY)
        if not (_is_records(history) and _is_records(latest) and isinstance(visibility, list)):
            raise ValueError("a canonical collection is not a list of records")
        run_summary = read_json(report.path("run-summary.json"), default={})
        return ApplyInputs(
            history,
            latest,
            store.read(Collection.CANDIDATE_IDENTITY_ALIASES),
            store.read(Collection.EDITORIAL_PROFILE),
            visibility,
            _read_records(report.path("scouting-candidates.json")),
            str(run_summary.get("run_date", "") or "") if isinstance(run_summary, dict) else "",
            _read_review_inputs(store, paths),
        )
    except (OSError, ValueError) as error:
        raise ApplyRefused(INPUT_ERROR_EXIT, "state_unreadable", str(error)) from error


def check_run_files(output_dir: Path, *, report_held: bool) -> None:
    """Refuse a report the renderer would refuse, so a text is not stored that no repeat could show.

    A report another command is writing says nothing about its files, and the
    publication refuses it itself; with *report_held* the transaction in
    progress is this command's own.
    """
    snapshot = WeeklyReportStore(output_dir).snapshot("renderable")
    if not report_held and (snapshot.transaction_in_progress or snapshot.read_inconsistent):
        return
    unusable = (*snapshot.missing, *snapshot.malformed, *snapshot.date_inconsistent)
    if unusable:
        raise ApplyRefused(
            INPUT_ERROR_EXIT, "run_file_unreadable", "the review cannot be rendered from: " + ", ".join(unusable)
        )


def check_refresh_inputs(paths: ApplyPaths) -> None:
    """Refuse a configuration or a dismissals file that the refresh or the renderer cannot use, for the same reason.

    Without a configuration both do without it.
    """
    try:
        load_dismissals(paths.state_dir)
    except (OSError, ValueError) as error:
        raise ApplyRefused(INPUT_ERROR_EXIT, "state_unreadable", str(error)) from error
    if paths.config_path is None:
        return
    try:
        withdrawn_source_names_from_config(paths.config_path)
        category_hides_from_config(paths.config_path)
        trial_sources_from_config(paths.config_path)
        config = resolve_weekly_portfolio_or_raise(read_json(paths.config_path), paths.config_path)
        readiness_config(config)
        if not _is_records(config.get("sources", [])):
            raise ValueError("config 'sources' must be a list of objects")
    except (OSError, ValueError, TypeError, AttributeError) as error:
        raise ApplyRefused(INPUT_ERROR_EXIT, "config_unusable", f"{paths.config_path}: {error}") from error


def _resolve_book(inputs: ApplyInputs, request: CheckedRequest) -> tuple[int, dict[str, Any]]:
    """The position of the one book the request names in Candidate History, and how it was found."""
    resolver = ReviewRowResolver(inputs.history, inputs.aliases)
    # A value is an identity key (or an alias of one) first, and a durable ID
    # only when no key matches it.
    tries = (
        ({"#": request.number},)
        if request.number
        else ({"identity_key": request.identity_key}, {"candidate_id": request.identity_key})
    )
    result: dict[str, Any] = {"status": NOT_FOUND}
    for lookup in tries:
        result = resolver.resolve(ReturnedRow.from_mapping(lookup), 1)
        if result["status"] != NOT_FOUND:
            break
    if result["status"] == RESOLVED:
        candidate = result["candidate"]
        positions = [
            position
            for position, record in enumerate(inputs.history)
            if str(record.get("identity_key", "")) == candidate["identity_key"]
            or (candidate["candidate_id"] and str(record.get("candidate_id", "")) == candidate["candidate_id"])
        ]
        if len(positions) == 1:
            if not candidate["identity_key"].strip():
                raise ApplyRefused(REFUSED_EXIT, "book_without_identity_key", "the book has no identity key")
            return positions[0], result
        result = {"status": AMBIGUOUS, "alternatives": [candidate]}
    if result["status"] == AMBIGUOUS:
        raise ApplyRefused(
            REFUSED_EXIT,
            "book_ambiguous",
            "more than one book matches",
            alternatives=result.get("alternatives", []),
        )
    raise ApplyRefused(REFUSED_EXIT, "book_not_found", "no book in Candidate History matches")


def _one_row(
    rows: Sequence[Any], record: dict[str, Any], inputs: ApplyInputs, label: str
) -> tuple[int | None, dict[str, Any] | None]:
    positions = rows_of_record(record, rows, inputs.history, inputs.aliases)
    if len(positions) > 1:
        raise ApplyRefused(REFUSED_EXIT, "book_ambiguous", f"the {label} candidates hold the book more than once")
    return (positions[0], rows[positions[0]]) if positions else (None, None)


@dataclass(frozen=True)
class RowRefresh:
    """The book's current row with the new text, after the refreshes of the weekly run.

    ``row`` is the row as judged, also when a Hard Rule now hides the book.
    ``history_fields`` go to Candidate History and ``row_fields`` to a
    candidate snapshot, beside the description itself.
    """

    row: dict[str, Any]
    hidden: dict[str, Any] | None
    labels: dict[str, Any]
    row_fields: dict[str, Any]
    history_fields: dict[str, Any]


def refresh_row(row: dict[str, Any], stored_risk_status: str, profile: dict[str, Any], run_date: str) -> RowRefresh:
    """Judge one row with its new text as the weekly refresh does: Visible Risk, Hard Rules, Soft Preferences."""
    key = str(row.get("identity_key", ""))
    risk = rescreen_visible_risk([row], {key: stored_risk_status}, run_date)
    judged = risk.candidates[0] if risk.result_fields else row
    results = dict(risk.result_fields.get(key, {}))
    labels = dict(risk.labels.get(key, {}))
    history_fields = {**results, **risk.history_fields.get(key, {})}
    hides = hide_by_hard_rules([judged], profile, run_date)
    if hides.hidden:
        history_fields.update(hides.history_marks[key])
        return RowRefresh(judged, hides.hidden[0], labels, {**results, **labels}, history_fields)
    soft = judge_soft_preferences([judged], profile)
    soft_fields = soft.result_fields.get(key, {})
    return RowRefresh(
        soft.candidates[0],
        None,
        labels,
        {**results, **labels, **soft_fields},
        {**history_fields, **soft_fields},
    )


@dataclass(frozen=True)
class ApplyPlan:
    """What applying the request does, computed without writing anything."""

    record_position: int
    record_after: dict[str, Any]
    #: Fields set on every copy of the history record; ``REPLACED_DESCRIPTION_FIELDS`` are removed.
    history_fields: dict[str, Any]
    current_after: list[Any] | None
    latest_after: list[Any] | None
    hidden: dict[str, Any] | None
    already_applied: bool
    digest: str
    preview: dict[str, Any] = field(default_factory=dict)


def _provenance(record: Mapping[str, Any]) -> dict[str, Any]:
    value = record.get("description_provenance")
    return dict(value) if isinstance(value, Mapping) else {"provenance": str(value or "")}


def _is_stored(record: Mapping[str, Any], request: CheckedRequest) -> bool:
    provenance = _provenance(record)
    return (
        record.get("content_description") == request.text
        and provenance.get("provenance") == request.provenance
        and provenance.get("content_description") == request.text
        and list(provenance.get("evidence_basis") or []) == list(request.source_urls)
    )


def _rule_summary(hidden: Mapping[str, Any] | None) -> dict[str, str] | None:
    if hidden is None:
        return None
    return {"id": str(hidden["hidden_by_rule_id"]), "reason": str(hidden["reason"])}


def _risk(record: Mapping[str, Any]) -> dict[str, str]:
    return {
        "status": str(record.get("visible_risk_status") or ""),
        "category": str(record.get("visible_risk_category") or ""),
        "comment": str(record.get("visible_risk_comment") or ""),
        "coverage": recorded_coverage(record.get(VISIBLE_RISK_SCREEN_COVERAGE_FIELD)),
    }


def _change(before: Any, after: Any) -> dict[str, Any]:
    return {"before": before, "after": after, "changes": before != after}


def _review_cards(row: dict[str, Any] | None, record: dict[str, Any], review: ReviewInputs) -> list[dict[str, Any]]:
    """The candidates the renderer judges for the book, shown or withheld: its current row, and its record under another key or alone."""
    identity_key = str(record.get("identity_key", "")).strip()
    cards = current_review_candidates([row] if row is not None else [])
    if all(str(card.get("identity_key", "")) != identity_key for card in cards):
        exclusions = exclusions_by_identity(review.excluded_history, review.current_exclusions)
        historical = historical_review_candidate(record, exclusions.get(identity_key))
        cards += [historical] if historical is not None else []
    return cards


@dataclass(frozen=True)
class ReviewOutcome:
    """Whether the review shows a card of the book, and the Hard Rule that alone keeps its cards out."""

    shown: bool
    hidden_by: dict[str, str] | None


def _review_outcome(
    row: dict[str, Any] | None,
    record: dict[str, Any],
    inputs: ApplyInputs,
    decided_editions_of: Callable[[Mapping[str, Any]], Sequence[Mapping[str, Any]]],
) -> ReviewOutcome:
    """Let the review itself decide on the book's cards, with every filter it has.

    A book another filter withholds as well has no card for a rule to hide,
    so the review is assembled without the rules too.
    """
    record_key = str(record.get("identity_key", "")).strip()
    keys = {record_key} | ({str(row.get("identity_key", ""))} if row is not None else set())
    # A row under another key is judged with the decision of that key's record, as the renderer judges it.
    others = [
        other
        for other in inputs.history
        if (key := str(other.get("identity_key", "")).strip()) in keys and key != record_key
    ]

    def assembled(rules: list[dict[str, Any]]) -> tuple[bool, list[dict[str, Any]]]:
        rows, summary = assemble_cumulative_review(
            [row] if row is not None else [],
            [*others, record],
            inputs.review.editor_rows,
            visibility_records=inputs.visibility,
            suppressed_candidates=inputs.review.suppressed,
            current_exclusions=inputs.review.current_exclusions,
            excluded_candidate_history=inputs.review.excluded_history,
            hard_rules=rules,
            withdrawn_sources=inputs.review.withdrawn_sources,
            category_hides=inputs.review.category_hides,
            decided_editions_of=decided_editions_of,
            aliases=inputs.aliases,
        )
        hidden = [
            card
            for card in summary["review_hidden_cards"]
            if card["hidden_by"] == HIDDEN_BY_HARD_RULE and card["identity_key"] in keys
        ]
        return any(card["identity_key"] in keys for card in rows), hidden

    shown, hidden = assembled(active_hard_rules(inputs.profile))
    hidden_by = _rule_summary(hidden[0]) if hidden and not shown and assembled([])[0] else None
    return ReviewOutcome(shown, hidden_by)


def _effects(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    review_before: ReviewOutcome,
    review_after: ReviewOutcome,
    refresh: RowRefresh | None,
) -> dict[str, Any]:
    """What changes besides the text, between the book's row (or record) and the review before and after it."""
    # A rule hides nothing of a book the review did not show.
    reported = review_before.shown or review_before.hidden_by is not None
    return {
        "refreshes": REFRESH_NOW if refresh is not None else REFRESH_LATER,
        "visible_risk": _change(_risk(before), _risk(after)),
        "priority": _change(str(before.get("priority_label") or ""), str(after.get("priority_label") or "")),
        "profile_notes": _change(
            str(before.get("editorial_profile_notes") or ""), str(after.get("editorial_profile_notes") or "")
        ),
        "removed_from_current_candidates": _change(None, _rule_summary(refresh.hidden if refresh else None)),
        # The review judges the Hard Rules on every render, so a match hides
        # the card of a book that is not in the current candidates as well.
        "hidden_by_hard_rule": _change(review_before.hidden_by, review_after.hidden_by if reported else None),
        "has_review_card": _change(review_before.shown, review_after.shown),
        "update_label": dict(refresh.labels) if refresh is not None else {},
    }


def _used_profile_entries(profile: dict[str, Any], states: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The active entries that match one of *states*, the book with its old or its new text."""
    subjects = [rule_matchable_candidate(state) for state in states]
    return [
        entry
        for entry in (*active_hard_rules(profile), *active_soft_preferences(profile))
        if any(PreparedRule.of(entry).explain(subject) for subject in subjects)
    ]


def _digest(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _text_summary(record: Mapping[str, Any]) -> dict[str, Any]:
    provenance = _provenance(record)
    return {
        "text": str(record.get("content_description") or ""),
        "provenance": str(provenance.get("provenance") or ""),
        "applied_date": str(provenance.get("applied_date") or ""),
        "sources": list(provenance.get("evidence_basis") or []),
    }


def _stale(record: Mapping[str, Any], before: Mapping[str, Any], new_text: str, fit_score: float | None) -> list[dict]:
    """What was made from the replaced text and is only reported (the operator's decision 3 in #749)."""
    if str(record.get("content_description") or "") == new_text:
        return []
    stale: list[dict[str, Any]] = []
    if current_english_description(record):
        stale.append({"what": "english_description", "effect": "reads as absent"})
    if fit_score is not None:
        stale.append({"what": "fit_score", "score": fit_score, "effect": "kept, made from the previous text"})
    coverage = before.get(VISIBLE_RISK_SCREEN_COVERAGE_FIELD)
    if recorded_coverage(coverage) == SCREENED:
        stale.append(
            {
                "what": "visible_risk_screen",
                "status": str(before.get("visible_risk_status") or ""),
                "effect": "kept, not screened again with the new text",
            }
        )
    return stale


def build_plan(inputs: ApplyInputs, request: CheckedRequest, output_dir: Path, today: str) -> ApplyPlan:
    """Compute what applying *request* does; nothing is read from or written to the store here.

    *today* is only the day stamped on the new provenance, so it is not part
    of the digest and a confirmation after midnight still applies.
    """
    position, resolution = _resolve_book(inputs, request)
    record = inputs.history[position]
    provenance = _provenance(record).get("provenance")
    if (
        request.provenance != DESCRIPTION_EDITOR_CORRECTED_PROVENANCE
        and provenance == DESCRIPTION_EDITOR_CORRECTED_PROVENANCE
    ):
        raise ApplyRefused(
            REFUSED_EXIT, "editor_text_protected", "a text the editor wrote is replaced only by the editor's own text"
        )
    current_position, current_row = _one_row(inputs.current or [], record, inputs, "current")
    latest_position, latest_row = _one_row(inputs.latest, record, inputs, "latest")
    already_applied = _is_stored(record, request)

    record_after = deepcopy(record)
    write_operator_description(record_after, request.text, request.provenance, list(request.source_urls), today)
    history_fields = {name: deepcopy(record_after[name]) for name in ("content_description", "description_provenance")}
    history_after = [*inputs.history]
    history_after[position] = record_after

    def projected(row: dict[str, Any]) -> dict[str, Any]:
        rows, _summary = project_history_descriptions(history_after, [row], inputs.aliases)
        return rows[0]

    refresh: RowRefresh | None = None
    current_after: list[Any] | None = None
    if current_row is not None and current_position is not None:
        assert inputs.current is not None
        refresh = refresh_row(
            projected(current_row),
            str(record.get("visible_risk_status", "") or ""),
            inputs.profile,
            inputs.run_date,
        )
        history_fields.update(deepcopy(refresh.history_fields))
        record_after.update(deepcopy(refresh.history_fields))
        current_after = [*inputs.current]
        current_after[current_position : current_position + 1] = [] if refresh.hidden else [refresh.row]
    latest_after: list[Any] | None = None
    if latest_row is not None and latest_position is not None:
        latest_after = [*inputs.latest]
        row_fields = deepcopy(refresh.row_fields) if refresh else {}
        latest_after[latest_position : latest_position + 1] = (
            [] if refresh and refresh.hidden else [{**projected(latest_row), **row_fields}]
        )

    before: Mapping[str, Any] = current_row if current_row is not None else record
    after: Mapping[str, Any] = refresh.row if refresh is not None else record_after
    cards_before = _review_cards(current_row, record, inputs.review)
    row_after = None if refresh is None or refresh.hidden else refresh.row
    cards_after = _review_cards(row_after, record_after, inputs.review)
    # Pairing compares the whole history, so it waits for a card that could be withheld by it; it reads no text.
    linked = cache(lambda: linked_decision_finder(inputs.history, inputs.aliases, inputs.review.dismissals))

    def review_outcome(row: dict[str, Any] | None, book_record: dict[str, Any]) -> ReviewOutcome:
        return _review_outcome(row, book_record, inputs, lambda card: linked()(card))

    effects = _effects(
        before, after, review_outcome(current_row, record), review_outcome(row_after, record_after), refresh
    )
    digest = _digest(
        {
            "version": _DIGEST_VERSION,
            "request": {
                "provenance": request.provenance,
                "text": request.text,
                "source_urls": request.source_urls,
            },
            "record": record,
            "current_row": current_row,
            "latest_row": latest_row,
            "run_date": inputs.run_date,
            "profile_entries": _used_profile_entries(inputs.profile, [before, after, *cards_before, *cards_after]),
            "effects": effects,
        }
    )
    plan = ApplyPlan(
        position,
        record_after,
        history_fields,
        current_after,
        latest_after,
        refresh.hidden if refresh else None,
        already_applied,
        digest,
    )
    identity = str(record.get("identity_key", "")).strip()
    plan.preview.update(
        {
            "book": {
                "title": str(record.get("title", "")),
                "authors": list(rule_matchable_candidate(record).data["primary_authors"]),
                "number": BookNumbers.of(inputs.aliases).of_record(record),
                "candidate_id": str(record.get("candidate_id", "")),
                "identity_key": identity,
                "matched_by": str(resolution["matched_by"]),
                "resolution_warnings": list(resolution["warnings"]),
                "in_current_candidates": current_row is not None,
                "hidden_by_editor": any(
                    isinstance(item, Mapping)
                    and str(item.get("identity_key", "")).strip() == identity
                    and str(item.get("visibility", "")).strip().lower() == "hidden"
                    for item in inputs.visibility
                ),
            },
            "old": _text_summary(record),
            "new": {
                "text": request.text,
                "provenance": request.provenance,
                "sources": list(request.source_urls),
                "text_normalised": request.text_normalised,
            },
            "already_applied": already_applied,
            "digest": digest,
        }
    )
    if not already_applied:
        fit_score = read_fit_scores(output_dir, inputs.aliases).score_for(record)
        plan.preview.update(
            {
                # The review warns on the card it shows.
                "warnings": _warnings(
                    record,
                    cards_before[0] if cards_before else before,
                    cards_after[0] if cards_after else after,
                    request,
                ),
                "effects": effects,
                "stale": _stale(record, before, request.text, fit_score),
            }
        )
    return plan


def _warnings(
    record: Mapping[str, Any], before: Mapping[str, Any], after: Mapping[str, Any], request: CheckedRequest
) -> list[dict[str, Any]]:
    warnings: list[dict[str, Any]] = []
    depth = assess_description_depth(request.text)
    if not depth["meets_floor"]:
        warnings.append({"warning": "below_depth_floor", "label": DESCRIPTION_BELOW_DEPTH_STATUS, **depth})
    if _provenance(record).get("provenance") == DESCRIPTION_EDITOR_CORRECTED_PROVENANCE:
        warnings.append({"warning": "replaces_editor_text"})
    # The review asks for the public role of a memoir's subject in the
    # opening sentence; it judges the new text the same way.
    context_warning = autobiographical_subject_context_warning({**record, **after}, content_description=request.text)
    if context_warning:
        warnings.append(
            {
                "warning": "autobiographical_subject_context",
                "label": context_warning,
                "shown_before": bool(autobiographical_subject_context_warning({**record, **before})),
            }
        )
    return warnings


def _run_files(output_dir: Path) -> dict[str, Path]:
    report = WeeklyReportStore(output_dir)
    return {
        "current": report.path("scouting-candidates.json"),
        "history_copy": report.path(RUN_HISTORY_COPY),
        "hidden_by_rule": report.path("hidden-by-rule.json"),
        "marker": feedback_marker_path(output_dir),
    }


def _bundle(
    plan: ApplyPlan, inputs: ApplyInputs, files: dict[str, Path], history_copy: list[dict[str, Any]] | None
) -> dict[Path, str]:
    """The run files the plan changes, with their new contents; the marker is added by the caller."""
    contents: dict[Path, str] = {}
    if plan.current_after is not None:
        contents[files["current"]] = serialize_json(plan.current_after)
    if history_copy is not None:
        identity = str(inputs.history[plan.record_position].get("identity_key", ""))
        for record in history_copy:
            if str(record.get("identity_key", "")) == identity:
                record.update(deepcopy(plan.history_fields))
                for name in REPLACED_DESCRIPTION_FIELDS:
                    record.pop(name, None)
        contents[files["history_copy"]] = serialize_json(history_copy)
    if plan.hidden is not None:
        hidden_by_rule = _read_records(files["hidden_by_rule"]) or []
        contents[files["hidden_by_rule"]] = serialize_json([*hidden_by_rule, plan.hidden])
    return contents


class _WeeklyRunStarted(Exception):
    """A weekly run started while the command waited; nothing was written."""


def _refuse_during_weekly_run(state_dir: Path) -> None:
    if weekly_run_in_progress(state_dir):
        raise _WeeklyRunStarted


@contextmanager
def _report_held(output_dir: Path) -> Iterator[None]:
    """Hold the report transaction feedback finalization, the completions and the weekly stages take.

    An exception that left the files whole closes the transaction before it
    is raised, because a marker left behind refuses every later command. Only
    files that could not be put back keep it.
    """
    failure: Exception | None = None
    try:
        with WeeklyReportStore(output_dir).transaction("apply-description"):
            try:
                yield
            except SafeArtifactRecoveryError:
                raise
            except Exception as error:
                failure = error
    except WeeklyReportTransactionInProgress as error:
        raise ApplyRefused(
            REFUSED_EXIT, "weekly_report_transaction_in_progress", "the report is being written; repeat the command"
        ) from error
    if failure is not None:
        raise failure


def _publish(store: StateStore, paths: ApplyPaths, request: CheckedRequest, digest: str) -> ApplyPlan:
    """Write the plan to every copy of the book, or refuse and write nothing; the caller holds the report.

    The plan is computed first outside the store transaction, so a refused
    call creates nothing, and again inside it, so a state another command
    wrote in between is never overwritten.
    """
    files = _run_files(paths.output_dir)
    today = date.today().isoformat()

    def confirmed_plan() -> tuple[ApplyInputs, ApplyPlan]:
        inputs = read_inputs(store, paths)
        plan = build_plan(inputs, request, paths.output_dir, today)
        if not plan.already_applied:
            check_refresh_inputs(paths)
        # The stored text is what the editor confirmed, so there is nothing
        # to compare: repeating the command writes no canonical state.
        if not plan.already_applied and plan.digest != digest:
            raise ApplyRefused(
                REFUSED_EXIT,
                "digest_mismatch",
                "the book, its review state or the request is not what the preview showed: preview again",
            )
        return inputs, plan

    _inputs, plan = confirmed_plan()
    if plan.already_applied:
        return plan
    check_run_files(paths.output_dir, report_held=True)
    contents: dict[Path, str] = {}
    applied = [plan]

    def write_state() -> None:
        inputs, planned = confirmed_plan()
        if planned.already_applied:
            raise ApplyRefused(REFUSED_EXIT, "state_changed", "the same text was stored meanwhile: repeat")
        seal = FeedbackMarkerSeal(paths.output_dir, store)
        # A history file in a report directory another backend exports its state to is the export (#1074).
        try:
            copy = None if exports_into(store, paths.output_dir) else _read_records(files["history_copy"])
            contents.update(_bundle(planned, inputs, files, copy))
        except ValueError as error:
            raise ApplyRefused(INPUT_ERROR_EXIT, "run_file_unreadable", str(error)) from error
        # Only this book's record is written, so another record a command without the report transaction
        # changed meanwhile is kept.
        if str(planned.record_after.get("candidate_id") or "").strip():
            store.upsert_candidate(planned.record_after)
        else:
            history = [*inputs.history]
            history[planned.record_position] = planned.record_after
            store.replace(Collection.CANDIDATE_HISTORY, history)
        if planned.latest_after is not None:
            store.replace(Collection.LATEST_SCOUTING_CANDIDATES, planned.latest_after)
        candidates = planned.current_after if planned.current_after is not None else inputs.current
        marker = seal.resealed(candidates) if candidates is not None else None
        if marker is not None:
            contents[files["marker"]] = serialize_json(marker)
        applied[0] = planned

    def publish_files() -> None:
        if contents:
            publish_bundle(list(contents), list(contents.values()))

    publish_files_with_state(store, write_state, publish_files, list(files.values()))
    return applied[0]


def _with_every_hard_rule(recorded: Any, profile: dict[str, Any]) -> list[Any]:
    """The run's recorded entry effects, and an empty one for each Hard Rule added after the run.

    The run judged no book by such a rule, so its counts start at nothing and
    grow with the books an apply hides.
    """
    effects = recorded if isinstance(recorded, list) else []
    known = {str(effect.get("id", "")) for effect in effects if isinstance(effect, dict)}
    unjudged = editorial_taste_profile_effects([], profile, [], {})
    return [*effects, *(effect for effect in unjudged if effect["kind"] == "hard_rule" and effect["id"] not in known)]


def _unreported_hides(run_summary: Mapping[str, Any], hidden_by_rule: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The hidden records the run summary's Hard Rule effects do not count yet.

    Their counts come from the candidates before hiding, which are gone, so
    each rule is owed what ``hidden-by-rule.json`` holds beyond its recorded
    count. A repeat finds nothing owed.
    """
    effects = run_summary.get("editorial_taste_profile_effects")
    owed: list[dict[str, Any]] = []
    for effect in effects if isinstance(effects, list) else []:
        if not isinstance(effect, dict) or effect.get("kind") != "hard_rule":
            continue
        records = [
            record for record in hidden_by_rule if str(record.get("hidden_by_rule_id", "")) == str(effect.get("id", ""))
        ]
        owed.extend(records[int(effect.get("hidden_count", 0) or 0) :])
    return owed


def refresh_reports(store: StateStore, output_dir: Path, config_path: Path | None) -> str:
    """Recompute the reports that depend on the current candidates; "ok" or why it was skipped."""
    report = WeeklyReportStore(output_dir)
    run_summary = read_json(report.path("run-summary.json"), default=None)
    candidates = _read_records(report.path("scouting-candidates.json"))
    if config_path is None:
        return "skipped: no weekly configuration"
    if not isinstance(run_summary, dict) or candidates is None:
        return "skipped: no weekly report"
    profile = store.read(Collection.EDITORIAL_PROFILE)
    hidden_by_rule = _read_records(report.path("hidden-by-rule.json")) or []
    run_summary["editorial_taste_profile_effects"] = _with_every_hard_rule(
        run_summary.get("editorial_taste_profile_effects"), profile
    )
    review_coverage = deepcopy(run_summary.get("description_coverage"))
    result = refresh_derived_reports(
        config_path,
        output_dir,
        store,
        run_summary,
        candidates,
        profile,
        _unreported_hides(run_summary, hidden_by_rule),
        recorded_soft_preference_effects(candidates, profile),
    )
    # A completed run's summary states the rendered review's coverage, not that of the current candidates
    # alone; ``record_review_facts`` renews it once the review is rendered.
    if isinstance(review_coverage, dict):
        run_summary["description_coverage"] = review_coverage
        report.write_json("run-summary.json", run_summary)
    return str(result.get("status", ""))


def record_review_facts(store: StateStore, output_dir: Path) -> None:
    """Put the rendered review's description coverage into the run summary, as the weekly completion does."""
    report = WeeklyReportStore(output_dir)
    run_summary = read_json(report.path("run-summary.json"), default=None)
    if not isinstance(run_summary, dict):
        return
    coverage = read_json(report.path("description-coverage.json"), default={})
    record_final_description_facts(run_summary, coverage, store.read(Collection.CANDIDATE_HISTORY))
    report.write_json("run-summary.json", run_summary)


def _attempt(outcome: dict[str, Any], name: str, reason_code: str, step: Callable[[], Any]) -> None:
    """Run one step after the description is saved; its failure is an outcome of the call, never an exception."""
    try:
        # stdout carries one JSON object; what a step prints goes to stderr.
        with redirect_stdout(sys.stderr):
            outcome[name] = step()
    except (Exception, SystemExit) as error:
        outcome[name] = f"failed: {type(error).__name__}: {error}"
        outcome["reason_code"] = outcome["reason_code"] or reason_code


def _render(store: StateStore, paths: ApplyPaths) -> str:
    code = render_review(paths.output_dir, paths.state_dir, config_path=paths.config_path, state_store=store)
    if code != 0:
        raise RuntimeError(f"render-review ended with {code}")
    with _report_held(paths.output_dir):
        record_review_facts(store, paths.output_dir)
    return "ok"


def _apply(store: StateStore, paths: ApplyPaths, request: CheckedRequest, digest: str) -> tuple[ApplyPlan, dict]:
    """Publish, refresh and render; the plan applied and the outcome of the two steps after it."""
    outcome: dict[str, Any] = {"reason_code": ""}
    # A weekly run holds the report during its stages; the answer is then the run, not the report.
    _refuse_during_weekly_run(paths.state_dir)
    # The refresh reads and rewrites the run's files too, so it runs before another command can write them.
    with _report_held(paths.output_dir):
        _refuse_during_weekly_run(paths.state_dir)
        plan = _publish(store, paths, request, digest)
        _attempt(
            outcome,
            "derived_reports",
            "derived_refresh_failed",
            lambda: refresh_reports(store, paths.output_dir, paths.config_path),
        )
    # The renderer takes the report transaction itself.
    _attempt(outcome, "review", "render_failed", lambda: _render(store, paths))
    return plan, outcome


def _print(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _run(request: ApplyRequest, paths: ApplyPaths, confirmed_by_editor: bool, digest: str) -> int:
    checked = check_request(request)
    if confirmed_by_editor and not digest:
        raise ApplyRefused(
            INPUT_ERROR_EXIT, "digest_required", "--confirmed-by-editor needs --digest with the preview's digest"
        )
    for label, directory in (("state", paths.state_dir), ("output", paths.output_dir)):
        if not directory.is_dir():
            raise ApplyRefused(INPUT_ERROR_EXIT, "directory_not_found", f"{label} directory not found: {directory}")
    store = open_state_store(paths.state_dir)
    if not confirmed_by_editor:
        plan = build_plan(read_inputs(store, paths), checked, paths.output_dir, date.today().isoformat())
        # A weekly run rewrites the report file by file; its half-written report never blocks a preview.
        if not plan.already_applied:
            check_refresh_inputs(paths)
            if not weekly_run_in_progress(paths.state_dir):
                check_run_files(paths.output_dir, report_held=False)
        _print({"status": "preview", "confirmation_required": not plan.already_applied, **plan.preview})
        return PREVIEW_EXIT
    # One apply at a time from its write to its rendered review, so a slower one never overwrites the reports
    # and the review of a later one. Taken before every lock the steps take, and by this command only.
    with bundle_write_lock(paths.output_dir / "apply-description"):
        plan, outcome = _apply(store, paths, checked, digest)
    _print(
        {
            "status": "already_applied" if plan.already_applied else "applied",
            "confirmation_required": False,
            "description_saved": True,
            **outcome,
            **plan.preview,
        }
    )
    return SAVED_NOT_REFRESHED_EXIT if outcome["reason_code"] else APPLIED_EXIT


def apply_description(
    request: ApplyRequest, paths: ApplyPaths, *, confirmed_by_editor: bool = False, digest: str = ""
) -> int:
    """Preview (exit 3) or, confirmed with the preview's digest, apply one description to one book.

    0 the description is stored and the review rendered (or it was stored
    already); 1 refused, 2 an input error, 6 a weekly run started (nothing is
    printed, the command line says it as for every command): nothing was
    written; 5 the description is stored but a refresh or the render failed,
    and repeating the same confirmed command finishes it.
    """
    try:
        return _run(request, paths, confirmed_by_editor, digest.strip())
    except ApplyRefused as refused:
        _print({**refused.payload, "description_saved": False})
        return refused.exit_code
    except _WeeklyRunStarted:
        return RUN_IN_PROGRESS_EXIT
    except StateStoreError:
        raise  # the command line reports it, as for every command
    except (OSError, SafeArtifactError) as error:
        # Only the publication raises this: the files are back as they were and no state was written. When
        # they could not be put back, the report transaction stays open and refuses every later command.
        not_restored = isinstance(error, SafeArtifactRecoveryError)
        _print(
            {
                "status": "failed",
                "reason_code": "publish_not_restored" if not_restored else "publish_failed",
                "error": str(error),
                "description_saved": False,
            }
        )
        return REFUSED_EXIT
