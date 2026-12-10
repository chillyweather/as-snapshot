"""The fast identity normalizers equal their plain definitions (#1341).

The normalizers in ``autoscout.identity`` skip accent folding for ASCII text,
fold only the non-ASCII runs otherwise, and keep the results for short
strings. Each must still return exactly what the plain definition returns,
for short strings (the cached path) and long ones (the uncached path).
"""

from __future__ import annotations

import re
import unicodedata

from hypothesis import given
from hypothesis import settings
from hypothesis import strategies as st

from autoscout import identity

_MIXED = st.text(
    alphabet=st.one_of(
        st.sampled_from(list("abcXYZ ,.;:：-_/&'\t()é́̈ﬁＡ１한가ﾊﾟǅİẞⅫ①²…\xa0")),
        st.characters(),
    ),
)


def _plain_identity_text(value: str) -> str:
    return re.sub(r"[^\w]+", " ", value.lower(), flags=re.UNICODE).strip()


def _plain_author_identity(value: str) -> str:
    accent_free = "".join(
        character for character in unicodedata.normalize("NFKD", value) if not unicodedata.combining(character)
    )
    return _plain_identity_text(accent_free)


def _plain_work_title(value: str) -> str:
    return _plain_identity_text(re.split(r"[:：]", value, maxsplit=1)[0])


@settings(max_examples=200)
@given(_MIXED)
def test_fast_normalizers_equal_the_plain_definitions(value: str) -> None:
    for text in (value, value * (1 + 600 // max(len(value), 1))):
        for _ in range(2):  # the second call reads the cache
            assert identity.normalize_identity_text(text) == _plain_identity_text(text)
            assert identity.normalize_author_identity(text) == _plain_author_identity(text)
            assert identity.normalize_work_title(text) == _plain_work_title(text)
