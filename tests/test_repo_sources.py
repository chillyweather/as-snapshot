"""The source scans' prefilter skips only files that cannot hold what they look for (#1341)."""

from __future__ import annotations

import ast

import pytest

from tests.repo_sources import may_hold_string
from tests.repo_sources import may_name

NEEDLE = "candidate-history.json"

# Each source holds NEEDLE in a string value although its text does not.
HIDDEN_IN_A_VALUE = [
    'PATH = "candidate-" "history.json"\n',
    'PATH = ("candidate-history"  # the file\n    ".json")\n',
    "PATH = 'candidate-hist' '' \"ory.json\"\n",
    'PATH = "candidate-" \\\n    f"history.json"\n',
    'PATH = """candidate-history""" ".json"\n',
    'PATH = "candidate-history\\\n.json"\n',
    'PATH = "candidate\\x2dhistory.json"\n',
    'PATH = "candidate-hi\\u0073tory.json"\n',
    'PATH = "candidate-h\\151story.json"\n',
    'PATH = "candidate-history\\N{FULL STOP}json"\n',
    # A literal of nothing but a continuation between the two parts.
    'PATH = "candidate-" "\\\n" "history.json"\n',
    "PATH = 'candidate-' r'' f'\\\n\\\n' \"history.json\"\n",
    'PATH = "candidate-" """\\\n""" "history.json"\n',
    'PATH = "candidate-" "\\\r\n" "history.json"\n',
    'PATH = "candidate-" "\\\r" "history.json"\n',
    # Continuations in a row, and one at the end or the start of a literal.
    'PATH = "candidate-\\\n\\\nhistory.json"\n',
    'PATH = "candidate-\\\n" "history.json"\n',
    'PATH = "candidate-" "\\\nhistory.json"\n',
    'PATH = "candidate-" \\\r "history.json"\n',
]


def _holds(source: str, needle: str) -> bool:
    return any(
        isinstance(node, ast.Constant) and isinstance(node.value, str) and needle in node.value
        for node in ast.walk(ast.parse(source))
    )


@pytest.mark.parametrize("source", HIDDEN_IN_A_VALUE)
def test_a_value_the_text_does_not_spell_is_still_scanned(source: str) -> None:
    assert NEEDLE not in source and _holds(source, NEEDLE)

    assert may_hold_string(source, NEEDLE)


def test_a_file_without_the_value_is_skipped() -> None:
    source = 'PATH = "candidate-visibility.json"\nOTHER = "history" + ".json"\nx = "\\n"\n'
    assert not _holds(source, NEEDLE)

    assert not may_hold_string(source, NEEDLE)


# Each source holds "x-api-key" in a value's casefold although its casefolded text does not.
HIDDEN_IN_A_CASEFOLD = [
    'KEY = "X-API" "-KEY"\n',
    'KEY = "X-API-\\N{KELVIN SIGN}EY"\n',
    'KEY = "X-\\x41PI-KEY"\n',
    'KEY = "X-API-\\U0000004bEY"\n',
]


@pytest.mark.parametrize("source", HIDDEN_IN_A_CASEFOLD)
def test_a_casefolded_value_the_text_does_not_spell_is_still_scanned(source: str) -> None:
    folded = [
        node.value.casefold()
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    assert "x-api-key" not in source.casefold() and any("x-api-key" in value for value in folded)

    assert may_hold_string(source, "X-API-KEY", casefold=True)
    assert not may_hold_string('KEY = "X-API-LOCK"\n', "x-api-key", casefold=True)


def test_a_normalised_identifier_is_found() -> None:
    assert may_name("x = ＦＩＬＥ_ＮＡＭＥ\n", "FILE_NAME")
    assert ast.parse("x = ＦＩＬＥ_ＮＡＭＥ\n").body[0].value.id == "FILE_NAME"
    assert not may_name("x = FILE_NAMES\n", "FILE_NAME_X")


@pytest.mark.parametrize(
    "source",
    ['# \\UFFFFFFFF is no character\nPATH = "candidate-" "history.json"\n', 'PATTERN = r"\\U00110000"\n'],
)
def test_an_escape_outside_unicode_leaves_the_answer_to_the_parse(source: str) -> None:
    ast.parse(source)

    assert may_hold_string(source, NEEDLE)


def test_a_needle_whose_next_character_could_continue_a_junction_is_left_to_the_parse() -> None:
    # After the junction the literal opens with 'b', which the search reads as
    # a quote, a string prefix and a quote: more of the junction.
    source = 'X = "a" "\'b\'"\n'
    assert _holds(source, "a'b'")

    assert may_hold_string(source, "a'b'")


# Python 3.14 joins adjacent template literals as it joins other literals, so
# t"candidate-" t"history.json" holds NEEDLE. The suite runs on a Python that
# cannot parse a t-string, so the prefilter's answer is what is tested.
@pytest.mark.parametrize(
    "source",
    [
        'PATH = t"candidate-" t"history.json"\n',
        'PATH = "candidate-" T"history.json"\n',
        "PATH = tr'candidate-' Rt'history.json'\n",
        'PATH = rT"candidate-" tR"" TR"history.json"\n',
    ],
)
def test_a_template_string_prefix_does_not_hide_a_junction(source: str) -> None:
    assert NEEDLE not in source

    assert may_hold_string(source, NEEDLE)
