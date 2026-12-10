"""Issue #1215: the author display normalisation is idempotent.

A merged Candidate History record stores ``normalize_author_display`` output
(issue #444), and identity comparison normalises that stored value again. A
second pass must therefore return the first result unchanged, or the stored
book stops matching its own raw mention.

The first pass swaps around the first comma as it always did, and turns the
commas left after the swap into spaces, so identity text, the surname that
catalogue matching reads (the last word) and records stored by the earlier
normaliser all stay as they were (review of PR #1219).
"""

from __future__ import annotations

from hypothesis import HealthCheck
from hypothesis import given
from hypothesis import settings
from hypothesis import strategies as st

from autoscout.candidate_identity import resolve_history_match
from autoscout.identity import mentions_are_identity_match
from autoscout.identity import normalize_author_display
from autoscout.identity import normalize_identity_text
from autoscout.identity import normalized_identity_key
from autoscout.isbn_completion import _surname
from autoscout.original_edition import title_and_author_agree

DETERMINISTIC = settings(
    derandomize=True,
    database=None,
    max_examples=300,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

WORDS = st.sampled_from(
    [
        "Rowling",
        "J. K.",
        "Henry",
        "Ford",
        "MÉROT",
        "Anne-Marie",
        "de Liz",
        "Толстой",
        "Лев",
        "Николаевич",
        "村上",
        "春樹",
        "محمد",
        "Ωμηρος",
        "O'Brien",
        "X. Y.",
        "III",
        "1965-",
        "1900-1980",
        "(ed.)",
        "editor",
        "translator",
        "Hrsg.",
        "M.",
        "Mme",
        "Mlle",
        "Dr.",
        "Dr. med.",
        "Dr.med",
        "Pr.",
        "Prof.",
        "MD",
        "M.D.",
        "PhD",
        "Ph.D.",
        "Jr",
        "Jr.",
        "Sr",
        "Sr.",
    ]
)
GLUE = st.sampled_from([" ", "  ", ", ", ",", " , ", " / ", "; ", ".", "\t", " ", " - ", ""])


@st.composite
def author_like(draw: st.DrawFn) -> str:
    words = draw(st.lists(WORDS, min_size=1, max_size=6))
    text = words[0]
    for word in words[1:]:
        text += draw(GLUE) + word
    return (
        draw(st.sampled_from(["", " ", ",", ";", "\t"]))
        + text
        + draw(st.sampled_from(["", " ", ",", "; ", ".", " ,\t;"]))
    )


NAME_WORDS = st.sampled_from(["Smith", "Jane", "Rowling", "Толстой", "Лев", "MÉROT", "村上", "de Liz"])
WRAPPER_PREFIXES = st.sampled_from(
    ["M.", "M", "Mme", "Mme.", "Mlle", "Dr", "Dr.", "Pr.", "Prof.", "Prof", "Dr. med.", "Dr.med.", "Dr med", "Dr.med"]
)
WRAPPER_JOINS = st.sampled_from([" ", "\t", "\u00a0", ",", ", ", ",\t", " ,", ".", ""])


@st.composite
def wrapped_surname_first(draw: st.DrawFn) -> str:
    """Stacked wrappers, joined by commas, tabs or no-break spaces, before a ``Surname, Given`` name."""
    text = ""
    for prefix in draw(st.lists(WRAPPER_PREFIXES, min_size=1, max_size=4)):
        text += prefix + draw(WRAPPER_JOINS)
    surname, given_name = draw(st.lists(NAME_WORDS, min_size=2, max_size=2))
    text += surname + draw(st.sampled_from([",", ", ", ",\t", " ,\u00a0"])) + given_name
    return text + draw(st.sampled_from(["", ",", " MD", ", Jr.", "\tPhD", ", 1965-"]))


@st.composite
def given_and_surname(draw: st.DrawFn) -> tuple[str, str]:
    name_words = st.sampled_from(
        ["Rowling", "Mel", "Robbins", "Толстой", "Лев", "Anne-Marie", "MÉROT", "村上", "春樹", "de Liz"]
    )
    given_name = " ".join(draw(st.lists(name_words, min_size=1, max_size=3)))
    surname = " ".join(draw(st.lists(name_words, min_size=1, max_size=2)))
    return given_name, surname


@DETERMINISTIC
@given(author_like())
def test_author_display_normalisation_is_idempotent_for_author_like_names(raw: str) -> None:
    once = normalize_author_display(raw)
    assert normalize_author_display(once) == once


@settings(DETERMINISTIC, max_examples=600)
@given(wrapped_surname_first())
def test_author_display_normalisation_is_idempotent_for_wrapped_surname_first_names(raw: str) -> None:
    once = normalize_author_display(raw)
    assert normalize_author_display(once) == once


# The German ``Dr. med.`` allowlist (issue #451) matches its exact spellings,
# so whitespace inside it has always changed the result; those tokens are left
# out. Every other wrapper and every join must be whitespace-blind.
WHITESPACE_BLIND_TOKENS = st.sampled_from(
    [
        *["Smith", "Jane", "Rowling", "J. K.", "Ford", "III", "Толстой", "Лев", "MÉROT", "村上", "de Liz", "1965-"],
        *["M.", "M", "Mme", "Mlle.", "Dr", "Dr.", "Pr.", "Prof.", "MD", "M.D.", "PhD", "Jr.", "Sr"],
    ]
)
JOINS = st.sampled_from([" ", ", ", ",", " , ", " / ", "; ", ".", ""])
WHITESPACE_RUNS = st.sampled_from([" ", "  ", "\t", "\u00a0", " \t", "\u00a0\u00a0", "\t\t"])


@st.composite
def name_and_whitespace_variant(draw: st.DrawFn) -> tuple[str, str]:
    tokens = draw(st.lists(WHITESPACE_BLIND_TOKENS, min_size=1, max_size=6))
    joins = [draw(JOINS) for _ in tokens]
    name = "".join(token + join for token, join in zip(tokens, joins, strict=True))
    variant = "".join(
        token + "".join(draw(WHITESPACE_RUNS) if ch == " " else ch for ch in join)
        for token, join in zip(tokens, joins, strict=True)
    )
    return name, variant


@settings(DETERMINISTIC, max_examples=600)
@given(name_and_whitespace_variant())
def test_whitespace_between_tokens_does_not_change_identity_text(pair: tuple[str, str]) -> None:
    name, variant = pair
    assert normalize_identity_text(normalize_author_display(name)) == normalize_identity_text(
        normalize_author_display(variant)
    )


def test_stacked_wrappers_match_whatever_the_whitespace() -> None:
    # Review of PR #1219: collapse whitespace before a newly exposed wrapper is
    # rechecked, or ``Dr.<tab>med.`` loses ``Dr.`` alone and keeps ``med.``.
    spaced = normalize_author_display("Smith, M. Dr. med. Jane")
    tabbed = normalize_author_display("Smith, M. Dr.\tmed. Jane")
    assert spaced == tabbed == "Jane Smith"


def test_wrapper_recognised_only_after_whitespace_collapse_is_idempotent() -> None:
    # Review of PR #1219: ``Dr.med.<tab>`` becomes a supported prefix only
    # after whitespace collapse, and stripping it removes a comma.
    # The first pass swaps around the first comma as before the change, so the
    # identity text stays ``smith jane dr med dr``.
    raw = "Dr.med.\tDr., Smith, Jane"
    once = normalize_author_display(raw)
    assert once == "Smith Jane Dr.med. Dr."
    assert normalize_author_display(once) == once


@DETERMINISTIC
@given(st.text())
def test_author_display_normalisation_is_idempotent_for_any_text(raw: str) -> None:
    once = normalize_author_display(raw)
    assert normalize_author_display(once) == once


@DETERMINISTIC
@given(given_and_surname())
def test_one_comma_name_without_wrappers_becomes_given_then_surname(names: tuple[str, str]) -> None:
    given_name, surname = names
    assert normalize_author_display(f"{surname}, {given_name}") == f"{given_name} {surname}"


def test_name_with_two_commas_swaps_at_the_first_comma_and_drops_the_rest() -> None:
    assert normalize_author_display("Rowling, J. K., 1965-") == "J. K. 1965- Rowling"
    assert normalize_author_display("Ford, Henry, III") == "Henry III Ford"
    assert normalize_author_display("Iraki, Juma / Oksvold, Ronny") == "Juma / Oksvold Ronny Iraki"
    assert normalize_author_display("Suskind, Dana, MD") == "Dana Suskind"


def test_stored_normalised_author_still_matches_the_raw_mention() -> None:
    raw_author = "Rowling, J. K., 1965-"
    raw = {"title": "Harry Potter", "primary_authors": [raw_author]}
    stored = {"title": "Harry Potter", "primary_authors": [normalize_author_display(raw_author)]}

    assert mentions_are_identity_match(raw, stored)
    assert normalized_identity_key(raw) == normalized_identity_key(stored)


def test_isbn_completion_reads_the_surname_of_a_name_with_two_commas() -> None:
    assert _surname("Ford, Henry, III") == "ford"


def test_original_edition_accepts_the_same_author_for_a_name_with_two_commas() -> None:
    assert title_and_author_agree(["My Life and Work"], ["Henry Ford"], "My Life and Work", ["Ford, Henry, III"])


def test_a_record_stored_by_the_earlier_normaliser_is_matched_by_a_fresh_sighting() -> None:
    """``Smith, M., III`` was stored as ``, III Smith`` by a pre-#1215 merge."""
    history_record = {
        "identity_key": "a quiet book|iii smith",
        "title": "A Quiet Book",
        "primary_authors": [", III Smith"],
    }
    new_sighting = {"title": "A Quiet Book", "primary_authors": ["Smith, M., III"]}
    new_sighting["identity_key"] = normalized_identity_key(new_sighting)

    assert new_sighting["identity_key"] == history_record["identity_key"]
    assert normalize_author_display(", III Smith") == ", III Smith"
    match, _candidate_id = resolve_history_match(new_sighting, [history_record], {})
    assert match is history_record
