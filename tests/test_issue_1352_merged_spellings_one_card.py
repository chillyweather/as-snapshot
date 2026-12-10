"""Issue #1352: a book the alias table names one book is one Candidate.

Two sources report one book under two spellings, «48 Laws of Power» and
«The 48 Laws of Power», neither with an ISBN. An editor-confirmed merge sends
both identity keys to one durable Candidate ID. The run builds one Candidate
from both mentions, which reconciles with the book's record and takes its
identity key. The review card of a stored run that still holds two rows of the
record is issue #1358.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from autoscout.candidate_identity import empty_alias_table
from autoscout.identity import normalized_identity_key
from autoscout.identity import pick_canonical_mention
from autoscout.pipeline import _group_mentions_by_identity
from autoscout.pipeline import apply_update_delta_labels
from autoscout.pipeline import build_scouting_candidates
from autoscout.pipeline import suppress_candidates_without_material_change

RUN_DATE = "2026-12-07"
AUTHOR = "Robert Greene"
CANONICAL_TITLE = "The 48 Laws of Power"
ALIAS_TITLE = "48 Laws of Power"
CANONICAL_KEY = normalized_identity_key({"title": CANONICAL_TITLE, "primary_authors": [AUTHOR]})
ALIAS_KEY = normalized_identity_key({"title": ALIAS_TITLE, "primary_authors": [AUTHOR]})
SURVIVOR_ID = "candidate-survivor48laws"
RETIRED_ID = "candidate-retired48laws"
EDITOR_NOTE = "Слишком известная книга, права давно проданы."


def _mention(title: str, source_name: str, source_family: str) -> dict[str, Any]:
    return {
        "title": title,
        "primary_authors": [AUTHOR],
        "isbn": "",
        "source_name": source_name,
        "source_family": source_family,
        "source_url": f"https://example.test/{source_name.replace(' ', '-').lower()}",
        "source_check_date": RUN_DATE,
        "signal_strength": "top ranking",
        "evidence_note": "Rank 12.",
        "candidate_category": "adult nonfiction",
    }


def _mentions() -> list[dict[str, Any]]:
    return [
        _mention(ALIAS_TITLE, "Audible Business", "audiobook ranking"),
        _mention(CANONICAL_TITLE, "Amazon Charts Nonfiction", "bestseller/ranking"),
    ]


def _merged_alias_table() -> dict[str, Any]:
    """The table an editor-confirmed merge leaves: the alias key's ID redirects to the survivor."""
    return {
        "version": 2,
        "aliases": {CANONICAL_KEY: SURVIVOR_ID, ALIAS_KEY: RETIRED_ID},
        "candidates": {
            SURVIVOR_ID: {
                "candidate_id": SURVIVOR_ID,
                "canonical_identity_key": CANONICAL_KEY,
                "title": CANONICAL_TITLE,
                "primary_authors": [AUTHOR],
            },
            RETIRED_ID: {
                "candidate_id": RETIRED_ID,
                "canonical_identity_key": ALIAS_KEY,
                "title": ALIAS_TITLE,
                "primary_authors": [AUTHOR],
            },
        },
        "redirects": {RETIRED_ID: SURVIVOR_ID},
        "durable_merges": [
            {
                "canonical_identity_key": CANONICAL_KEY,
                "survivor_candidate_id": SURVIVOR_ID,
                "retired_candidate_ids": [RETIRED_ID],
            }
        ],
    }


def _verification() -> dict[str, Any]:
    return {"check_coverage": "not_run", "checked_at": "2026-11-21", "confidence": "low", "providers": []}


def _rejected_record() -> dict[str, Any]:
    """The book's merged record: rejected, both families, a stored Russian-edition state."""
    return {
        "identity_key": CANONICAL_KEY,
        "candidate_id": SURVIVOR_ID,
        "title": CANONICAL_TITLE,
        "primary_authors": [AUTHOR],
        "candidate_category": "adult nonfiction",
        "editor_status": "reject",
        "editor_note": EDITOR_NOTE,
        "first_seen_date": "2026-06-10",
        "last_seen_date": "2026-12-06",
        "last_material_change_date": "2026-11-12",
        "independent_signal_families": ["audiobook ranking", "bestseller/ranking"],
        "independent_signal_count": 2,
        "primary_signal_strength": "top ranking",
        "priority_label": "B",
        "russian_edition_status": "unclear",
        "russian_edition_note": "No provider was checked.",
        "russian_edition_verification": _verification(),
        "visible_risk_status": "",
    }


def _build(alias_table: dict[str, Any] | None, history: list[dict[str, Any]] | None = None) -> list[Any]:
    candidates, _exclusions = build_scouting_candidates(
        _mentions(),
        RUN_DATE,
        candidate_history=history,
        candidate_identity_aliases=alias_table,
    )
    return candidates


# ── Grouping ──────────────────────────────────────────────────────────────


def test_two_spellings_a_confirmed_merge_names_one_book_are_one_candidate() -> None:
    candidates = _build(_merged_alias_table())

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.get("candidate_id") == SURVIVOR_ID
    assert {evidence["source_name"] for evidence in candidate.get("source_evidence")} == {
        "Audible Business",
        "Amazon Charts Nonfiction",
    }
    assert sorted(candidate.get("independent_signal_families")) == ["audiobook ranking", "bestseller/ranking"]
    assert candidate.get("independent_signal_count") == 2


def test_the_fold_does_not_depend_on_the_order_of_the_mentions() -> None:
    forward = _group_mentions_by_identity(_mentions(), RUN_DATE, _merged_alias_table())[1]
    backward = _group_mentions_by_identity(list(reversed(_mentions())), RUN_DATE, _merged_alias_table())[1]

    assert [len(group) for group in forward] == [2]
    assert [len(group) for group in backward] == [2]
    assert _build(_merged_alias_table())[0].identity_key() == (
        build_scouting_candidates(
            list(reversed(_mentions())), RUN_DATE, candidate_identity_aliases=_merged_alias_table()
        )[0][0].identity_key()
    )


def test_without_a_stored_alias_the_two_spellings_stay_two_candidates() -> None:
    assert len(_build(None)) == 2
    assert len(_build(empty_alias_table())) == 2


def test_an_alias_stored_for_one_spelling_only_joins_nothing() -> None:
    table = _merged_alias_table()
    del table["aliases"][ALIAS_KEY]

    assert len(_group_mentions_by_identity(_mentions(), RUN_DATE, table)[1]) == 2


def test_rows_that_match_one_record_without_a_stored_alias_are_neither_folded_nor_reconciled() -> None:
    """The rule of ``_reconcile_with_history`` for several rows of one record stands without a stored alias."""
    record = {**_rejected_record(), "isbn": "9780670881468"}
    by_isbn = {**_mention("Power: The 48 Laws", "Audible Business", "audiobook ranking"), "isbn": "9780670881468"}
    by_isbn["primary_authors"] = ["Joost Elffers"]
    by_authors = {**_mention(CANONICAL_TITLE, "Amazon Charts Nonfiction", "bestseller/ranking")}
    by_authors["primary_authors"] = [AUTHOR, "Joost Elffers Studio"]
    table = empty_alias_table()

    assert len(_group_mentions_by_identity([by_isbn, by_authors], RUN_DATE, table)[1]) == 2
    candidates, _exclusions = build_scouting_candidates(
        [by_isbn, by_authors], RUN_DATE, candidate_history=[record], candidate_identity_aliases=table
    )

    keys = sorted(candidate.identity_key() for candidate in candidates)
    assert keys == sorted(normalized_identity_key(mention) for mention in (by_isbn, by_authors))
    assert CANONICAL_KEY not in keys


# ── Second night ──────────────────────────────────────────────────────────


def test_a_rejected_book_under_two_merged_spellings_with_nothing_new_is_suppressed() -> None:
    history = [_rejected_record()]
    table = _merged_alias_table()

    candidates = _build(table, deepcopy(history))
    assert len(candidates) == 1
    candidate = candidates[0]
    # It reconciled with the record as any one-to-one match does.
    assert candidate.identity_key() == CANONICAL_KEY
    assert candidate.get("title") == CANONICAL_TITLE
    assert candidate.get("primary_authors") == [AUTHOR]
    assert candidate.get("russian_edition_status") == "unclear"
    assert candidate.get("russian_edition_verification") == _verification()

    kept, suppressed = suppress_candidates_without_material_change(candidates, history, table)
    assert kept == []
    assert [(row["identity_key"], row["editor_status"]) for row in suppressed] == [(CANONICAL_KEY, "reject")]

    apply_update_delta_labels(candidates, history, table)
    assert candidate.get("update_delta") == "unchanged"


# ── Grouping guard and the durable ID a group carries ───────────────────────

ISBN = "9780670881468"
OTHER_ID = "candidate-otherbook0000001"


def _two_book_table() -> dict[str, Any]:
    """Keys of two books: the canonical spelling under one ID, the other two spellings under another."""
    table = _merged_alias_table()
    table["redirects"] = {}
    table["durable_merges"] = []
    table["aliases"] = {CANONICAL_KEY: SURVIVOR_ID, ALIAS_KEY: OTHER_ID, THIRD_KEY: OTHER_ID}
    return table


THIRD_TITLE = "48 Laws Abridged"
THIRD_KEY = normalized_identity_key({"title": THIRD_TITLE, "primary_authors": [AUTHOR]})


def _with_isbn(mention: dict[str, Any]) -> dict[str, Any]:
    return {**mention, "isbn": ISBN}


def test_a_group_the_table_gives_two_ids_pulls_in_no_further_group_whatever_the_order() -> None:
    """A (ID X) and B (ID Y) share an ISBN; C (ID Y) stands apart: C joins neither."""
    a = _with_isbn(_mention(CANONICAL_TITLE, "Amazon Charts Nonfiction", "bestseller/ranking"))
    b = _with_isbn(_mention(ALIAS_TITLE, "Audible Business", "audiobook ranking"))
    c = _mention(THIRD_TITLE, "Kirkus", "media/curated list")
    c["primary_authors"] = ["Robert Greene Jr."]
    table = _two_book_table()
    table["aliases"][normalized_identity_key(c)] = OTHER_ID

    for mentions in ([a, b, c], [c, b, a], [b, c, a], [c, a, b]):
        groups = _group_mentions_by_identity(deepcopy(mentions), RUN_DATE, table)[1]
        assert sorted(sorted(mention["source_name"] for mention in group) for group in groups) == [
            ["Amazon Charts Nonfiction", "Audible Business"],
            ["Kirkus"],
        ]


def test_two_spellings_under_one_id_and_an_unstored_mention_fold_whatever_the_order() -> None:
    third = _mention("The 48 Laws Of Power", "Kirkus", "media/curated list")
    for mentions in (
        [*_mentions(), third],
        [third, *reversed(_mentions())],
        [_mentions()[1], third, _mentions()[0]],
    ):
        groups = _group_mentions_by_identity(deepcopy(mentions), RUN_DATE, _merged_alias_table())[1]
        assert sorted(len(group) for group in groups) == [3]


def _three_spellings() -> list[dict[str, Any]]:
    """Two stored spellings, and an unstored third that an ISBN joins and that wins the canonical pick."""
    return [
        _with_isbn(_mention(CANONICAL_TITLE, "Amazon Charts Nonfiction", "bestseller/ranking")),
        _mention(ALIAS_TITLE, "Audible Business", "audiobook ranking"),
        _with_isbn(_mention(THIRD_TITLE, "Amazon Charts Nonfiction", "bestseller/ranking")),
    ]


def test_the_durable_id_a_group_was_joined_by_outlives_an_unstored_canonical_mention() -> None:
    table = _merged_alias_table()
    history = [_rejected_record()]
    assert THIRD_KEY not in table["aliases"]
    assert "isbn" not in history[0]

    candidates, _exclusions = build_scouting_candidates(
        _three_spellings(), RUN_DATE, candidate_history=deepcopy(history), candidate_identity_aliases=table
    )

    # The unstored spelling gives the Candidate its title.
    groups = _group_mentions_by_identity(_three_spellings(), RUN_DATE, table)[1]
    assert [normalized_identity_key(pick_canonical_mention(group)) for group in groups] == [THIRD_KEY]
    assert len(candidates) == 1
    candidate = candidates[0]
    assert len(candidate.get("source_evidence")) == 3
    assert candidate.identity_key() == CANONICAL_KEY
    assert candidate.get("candidate_id") == SURVIVOR_ID
    kept, suppressed = suppress_candidates_without_material_change(candidates, history, table)
    assert kept == []
    assert [(row["identity_key"], row["editor_status"]) for row in suppressed] == [(CANONICAL_KEY, "reject")]


def test_a_group_the_table_gives_two_ids_carries_none() -> None:
    table = _two_book_table()
    del table["aliases"][THIRD_KEY]
    mentions = [
        _with_isbn(_mention(CANONICAL_TITLE, "Amazon Charts Nonfiction", "bestseller/ranking")),
        _with_isbn(_mention(ALIAS_TITLE, "Audible Business", "audiobook ranking")),
        _with_isbn(_mention(THIRD_TITLE, "Kirkus", "media/curated list")),
    ]

    candidates, _exclusions = build_scouting_candidates(mentions, RUN_DATE, candidate_identity_aliases=table)

    assert len(candidates) == 1
    assert candidates[0].identity_key() == THIRD_KEY
    assert candidates[0].get("candidate_id") not in {SURVIVOR_ID, OTHER_ID}


# ── A Candidate History key keeps its own ID ────────────────────────────────

HISTORY_ID = "candidate-historyonly00001"


def _history_key_table() -> dict[str, Any]:
    """The alias table holds the canonical spelling under OTHER_ID and nothing for the alias spelling."""
    return {
        "version": 2,
        "aliases": {CANONICAL_KEY: OTHER_ID, THIRD_KEY: OTHER_ID},
        "candidates": {
            OTHER_ID: {
                "candidate_id": OTHER_ID,
                "canonical_identity_key": CANONICAL_KEY,
                "title": CANONICAL_TITLE,
                "primary_authors": [AUTHOR],
            }
        },
        "redirects": {},
        "durable_merges": [],
    }


def _history_under_two_ids() -> list[dict[str, Any]]:
    """Candidate History holds the canonical spelling under OTHER_ID and the alias spelling under its own ID."""
    return [
        {**_rejected_record(), "candidate_id": OTHER_ID},
        {
            **_rejected_record(),
            "identity_key": ALIAS_KEY,
            "candidate_id": HISTORY_ID,
            "title": ALIAS_TITLE,
            "editor_status": "revisit",
            "editor_note": "",
        },
    ]


def test_an_isbn_never_rebinds_a_history_key_to_another_id() -> None:
    """An ISBN joins a key only Candidate History holds to a key the alias table sends elsewhere."""
    table = _history_key_table()
    del table["aliases"][THIRD_KEY]
    mentions = [_with_isbn(mention) for mention in _mentions()]
    assert normalized_identity_key(pick_canonical_mention(mentions)) == ALIAS_KEY

    candidates, _exclusions = build_scouting_candidates(
        mentions, RUN_DATE, candidate_history=_history_under_two_ids(), candidate_identity_aliases=table
    )

    assert len(candidates) == 1
    assert candidates[0].identity_key() == ALIAS_KEY
    assert candidates[0].get("candidate_id") == HISTORY_ID
    assert table["aliases"][ALIAS_KEY] == HISTORY_ID
    assert table["aliases"][CANONICAL_KEY] == OTHER_ID


def test_a_group_holding_a_history_key_joins_no_group_of_another_id() -> None:
    """The ISBN group of the two spellings has two stored IDs; a third mention under OTHER_ID stays apart.

    The third mention then reconciles with OTHER_ID's record and takes its key.
    """
    table = _history_key_table()
    third = _mention(THIRD_TITLE, "Kirkus", "media/curated list")
    third["primary_authors"] = ["Robert Greene Jr."]
    table["aliases"][normalized_identity_key(third)] = OTHER_ID
    mentions = [*(_with_isbn(mention) for mention in _mentions()), third]

    for ordered in (mentions, list(reversed(mentions))):
        candidates, _exclusions = build_scouting_candidates(
            deepcopy(ordered),
            RUN_DATE,
            candidate_history=_history_under_two_ids(),
            candidate_identity_aliases=deepcopy(table),
        )
        by_key = {candidate.identity_key(): candidate for candidate in candidates}
        assert {key: candidate.get("candidate_id") for key, candidate in by_key.items()} == {
            ALIAS_KEY: HISTORY_ID,
            CANONICAL_KEY: OTHER_ID,
        }
        assert {evidence["source_name"] for evidence in by_key[CANONICAL_KEY].get("source_evidence")} == {"Kirkus"}

    candidates, _exclusions = build_scouting_candidates(
        mentions, RUN_DATE, candidate_history=_history_under_two_ids(), candidate_identity_aliases=table
    )
    assert table["aliases"][ALIAS_KEY] == HISTORY_ID


def test_a_legacy_history_record_without_an_id_keeps_its_key_under_its_own_id() -> None:
    """A record without a ``candidate_id`` holds its key under the ID derived from it, never under OTHER_ID."""
    table = _history_key_table()
    del table["aliases"][THIRD_KEY]
    legacy = {key: value for key, value in _history_under_two_ids()[1].items() if key != "candidate_id"}
    mentions = [_with_isbn(mention) for mention in _mentions()]

    candidates, _exclusions = build_scouting_candidates(
        mentions, RUN_DATE, candidate_history=[legacy], candidate_identity_aliases=table
    )

    assert len(candidates) == 1
    assert candidates[0].identity_key() == ALIAS_KEY
    assert candidates[0].get("candidate_id") != OTHER_ID
    assert table["aliases"].get(ALIAS_KEY) != OTHER_ID
