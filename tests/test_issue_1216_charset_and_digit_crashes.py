"""#1216: an unknown charset header and non-ASCII digits fail cleanly instead of raising."""

import pytest
from hypothesis import given
from hypothesis import settings
from hypothesis import strategies as st

from autoscout.http_decoding import decode_bounded_http_body
from autoscout.http_decoding import stream_http_text
from autoscout.isbn_completion import isbn13
from autoscout.original_edition import _year
from autoscout.probable_duplicates import _comparable_isbn
from autoscout.pw_issue_parser import valid_isbn
from autoscout.source_collectors.agent_fetch import _bounded_response_text
from autoscout.source_collectors.base import CollectorRunError

# No example database: the run stays deterministic and leaves nothing in the checkout.
PROPERTY = settings(derandomize=True, database=None, max_examples=200, deadline=None)

BODY = "<p>café, Привет</p>".encode()


class WholeResponse:
    def __init__(self, body: bytes, charset: str) -> None:
        self.headers = {"Content-Type": f"text/html; charset={charset}"}
        self._body = body

    def read(self, count: int) -> bytes:
        return self._body[:count]


class SlicedResponse(WholeResponse):
    def read1(self, count: int) -> bytes:
        piece, self._body = self._body[:count], self._body[count:]
        return piece


def test_an_unknown_charset_is_read_as_utf8():
    decoded = decode_bounded_http_body(WholeResponse(BODY, "x-bogus"), 1000)

    assert decoded.text == BODY.decode("utf-8")
    assert not decoded.decode_failure and not decoded.truncated


def test_a_codec_that_is_not_a_text_encoding_is_read_as_utf8_on_both_paths():
    decoded = decode_bounded_http_body(WholeResponse(BODY, "rot13"), 1000)
    pieces: list[str] = []
    streamed = stream_http_text(SlicedResponse(BODY, "rot13"), 1000, pieces.append)

    assert decoded.text == "".join(pieces) == BODY.decode("utf-8")
    assert not streamed.decode_failure


def test_a_codec_that_refuses_replacement_fails_cleanly_on_both_paths():
    decoded = decode_bounded_http_body(WholeResponse(BODY, "idna"), 1000)
    streamed = stream_http_text(SlicedResponse(BODY, "idna"), 1000, lambda _text: None)

    assert decoded.decode_failure.startswith("undecodable text")
    assert streamed.decode_failure.startswith("undecodable text")
    assert decoded.text == ""


def test_a_known_charset_is_still_used():
    decoded = decode_bounded_http_body(WholeResponse("Привет".encode("cp1251"), "windows-1251"), 1000)

    assert decoded.text == "Привет"


# 67 bytes fit a 100-byte bound; read as UTF-8 each 0xFF becomes U+FFFD (3 bytes), 187 bytes of text.
SWELLING_BODY = b"<p>" + b"\xff" * 60 + b"</p>"


def test_a_utf8_fallback_that_outgrows_the_bound_is_reported_truncated():
    decoded = decode_bounded_http_body(WholeResponse(SWELLING_BODY, "x-bogus"), 100)

    assert decoded.truncated
    assert decoded.byte_count <= 100 and not decoded.text.endswith("</p>")


def test_agent_fetch_refuses_a_page_clipped_after_the_utf8_fallback():
    with pytest.raises(CollectorRunError, match="exceeds the response-size limit"):
        _bounded_response_text(WholeResponse(SWELLING_BODY, "x-bogus"), 100)


def test_a_known_charset_body_clipped_in_text_is_reported_as_before():
    # Unchanged from main: an uncompressed body in a known charset whose text
    # outgrows the bound is clipped but not reported truncated (see PR #1220).
    decoded = decode_bounded_http_body(WholeResponse(SWELLING_BODY, "latin-1"), 100)

    assert not decoded.truncated
    assert decoded.byte_count <= 100 and not decoded.text.endswith("</p>")


@PROPERTY
@given(charset=st.text(max_size=20), body=st.binary(max_size=64))
def test_no_declared_charset_makes_either_decoder_raise(charset, body):
    decoded = decode_bounded_http_body(WholeResponse(body, charset), 1000)
    stream_http_text(SlicedResponse(body, charset), 1000, lambda _text: None)

    # A non-empty body may decode to no text at all (a lone BOM), so only the type is certain.
    assert isinstance(decoded.text, str)


def test_a_body_of_only_a_bom_decodes_to_empty_text_without_failure():
    decoded = decode_bounded_http_body(WholeResponse(b"\xef\xbb\xbf", "utf-8-sig"), 1000)

    assert decoded.text == ""
    assert not decoded.decode_failure


# ── ISBN digits ─────────────────────────────────────────────────────────

# Decimal digits of several scripts, superscripts and other numeric characters
# that str.isdigit() accepts, beside the ASCII digits and ISBN furniture.
UNICODE_DIGITS = "0123456789٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹०१२३४५६७८९০১২৩৪৫৬৭৮৯０１２３４５６７８９²³¹⁰⁴⁵⁶⁷⁸⁹₀₁₂①②⑩𝟎𝟏𝟗"
DIGITISH = st.text(alphabet=UNICODE_DIGITS + "Xx-  ‐", min_size=0, max_size=20)
ANY_TEXT = st.one_of(st.text(max_size=20), DIGITISH, DIGITISH.map(lambda tail: "978" + tail))
ASCII_DIGIT = st.sampled_from("0123456789")


def reference_isbn13_check(first_twelve: str) -> str:
    return str((10 - sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(first_twelve)) % 10) % 10)


def reference_isbn10_check(first_nine: str) -> str:
    return "0123456789X"[(11 - sum((10 - i) * int(d) for i, d in enumerate(first_nine)) % 11) % 11]


def separated(value: str, separators: list[str]) -> str:
    return (
        "".join(character + separator for character, separator in zip(value, separators, strict=False))
        + value[len(separators) :]
    )


SEPARATORS = st.lists(st.sampled_from(["", "", "-", " "]), max_size=13)


@PROPERTY
@given(ANY_TEXT)
def test_isbn_helpers_never_raise(value):
    isbn13(value)
    valid_isbn(value)
    _comparable_isbn(value)


@PROPERTY
@given(ANY_TEXT)
def test_an_isbn13_result_is_thirteen_ascii_digits_with_a_valid_check_digit(value):
    result = isbn13(value)

    if result:
        assert len(result) == 13 and all(character in "0123456789" for character in result)
        assert result[-1] == reference_isbn13_check(result[:12])


@PROPERTY
@given(body=st.lists(ASCII_DIGIT, min_size=9, max_size=9).map("".join), separators=SEPARATORS, lower=st.booleans())
def test_a_valid_isbn10_becomes_its_978_isbn13(body, separators, lower):
    isbn10 = body + reference_isbn10_check(body)
    printed = separated(isbn10.lower() if lower else isbn10, separators)

    assert isbn13(printed) == "978" + body + reference_isbn13_check("978" + body)


@PROPERTY
@given(
    prefix=st.sampled_from(["978", "979"]),
    body=st.lists(ASCII_DIGIT, min_size=9, max_size=9).map("".join),
    separators=SEPARATORS,
)
def test_a_valid_isbn13_is_returned_unchanged(prefix, body, separators):
    value = prefix + body + reference_isbn13_check(prefix + body)

    assert isbn13(separated(value, separators)) == value
    assert valid_isbn(value)


def test_superscript_and_other_script_digits_are_not_an_isbn():
    assert isbn13("978" + "²" * 10) == ""
    assert valid_isbn("978" + "²" * 10) is False
    assert isbn13("٠٣٠٦٤٠٦١٥٢") == ""
    assert isbn13("978٠٣٠٦٤٠٦١٥٧") == ""
    assert valid_isbn("978٠٣٠٦٤٠٦١٥٧") is False
    assert isbn13("0306406152") == "9780306406157"


def test_a_superscript_year_is_no_year():
    assert _year("²⁰²⁴") is None
    assert _year("٢٠٢٤") == 2024  # int() reads any decimal digit, as before
    assert _year(" 2024 ") == 2024


def test_a_superscript_stored_isbn_is_compared_as_it_stands():
    assert _comparable_isbn("²" * 10) == "²" * 10
    assert _comparable_isbn("030640615²") == "030640615²"
    assert _comparable_isbn("0-306-40615-2") == "9780306406157"
