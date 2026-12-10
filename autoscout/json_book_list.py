"""A book list published as a static JSON array of records, read by code (Issue #1337).

The source declares where the list is (an index JSON array and, optionally, a
detail JSON object keyed by one index field), which fields carry the title,
the author, the tags and the ISBN-13, the tags a book must carry and the tags
that exclude it, and how many records and books the list must hold at least.
Filtering, field mapping, the join and the count guards are done here, by code;
no model chooses or filters a book, and the extraction of a capture is built
from its validated rows (``extraction_entries``).

Only the declared fields of each record are kept, and of the detail file only
the records of the books that qualify: review prose, reviewer names, images
and links never reach a capture, a replay fixture or any state. The raw bodies
are not kept either, only their digests and sizes.

Every book's evidence URL is the configured page a reader opens, the source
``url``: the JSON files name no page of their own for a book.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from typing import TYPE_CHECKING
from typing import Any
from typing import NoReturn
from urllib.parse import SplitResult
from urllib.parse import urlsplit

from autoscout import elapsed_time
from autoscout.author_spans import marked_byline_primary
from autoscout.capture_bounds import capture_serialization_limit
from autoscout.http_decoding import MAX_RESPONSE_BYTES
from autoscout.title_evidence import clean_title

if TYPE_CHECKING:
    from datetime import date

    from autoscout.source_feasibility import FeasibilityVerdict

FAMILY = "json-book-list"
EVIDENCE_FIELD = "json_book_list_evidence"

INDEX_URL_FIELD = "json_book_list_index_url"
DETAIL_URL_FIELD = "json_book_list_detail_url"
JOIN_KEY_FIELD = "json_book_list_join_key"
FIELDS_FIELD = "json_book_list_fields"
INCLUDE_TAGS_FIELD = "json_book_list_include_tags"
EXCLUDE_TAGS_FIELD = "json_book_list_exclude_tags"
MIN_RECORDS_FIELD = "json_book_list_min_records"
MIN_BOOKS_FIELD = "json_book_list_min_books"
MAX_RESPONSE_BYTES_FIELD = "json_book_list_max_response_bytes"
REQUEST_DELAY_FIELD = "json_book_list_request_delay_seconds"
DECLARATION_FIELDS = (
    INDEX_URL_FIELD,
    DETAIL_URL_FIELD,
    JOIN_KEY_FIELD,
    FIELDS_FIELD,
    INCLUDE_TAGS_FIELD,
    EXCLUDE_TAGS_FIELD,
    MIN_RECORDS_FIELD,
    MIN_BOOKS_FIELD,
    MAX_RESPONSE_BYTES_FIELD,
    REQUEST_DELAY_FIELD,
)

# The logical fields a declaration maps, each to "index.<name>" or "detail.<name>".
MAPPED_FIELDS = ("title", "author", "tags", "isbn13")
# A response is bounded by the shared probe bound at most; a source without a declaration keeps the
# live capture's default bound.
DEFAULT_MAX_RESPONSE_BYTES = 750_000
MAX_RECORDS = 10_000
MAX_REQUEST_DELAY_SECONDS = 60
# Field names that hold prose, reviewers or media in book-list files. A declaration may not map one,
# so a review can never be kept as a title or an author.
_PROSE_FIELD_NAMES = frozenset(
    {"text", "reviewers", "reviewer", "review", "description", "summary", "excerpt", "image", "links", "cover"}
)
_FIELD_PATH_RE = re.compile(r"(?P<file>index|detail)\.(?P<name>[A-Za-z0-9_]+)")
_ISBN13_RE = re.compile(r"97[89][0-9]{10}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")

EVIDENCE_NOTE = "Book listed in the captured JSON book list under the declared tags; metadata only."
DEFAULT_SIGNAL_STRENGTH = "major media list"

# Everything a mention of this source may carry: the row's identity, the configured signal fields, a
# metadata-only note, and the non-authoritative search helpers.
_MENTION_FIELDS = frozenset(
    {
        "title",
        "primary_authors",
        "isbn",
        "source_url",
        "evidence_url",
        "source_check_date",
        "signal_type",
        "signal_strength",
        "evidence_note",
        "candidate_category",
        "english_title",
        "english_title_type",
        "english_title_provenance",
        "search_translation",
        "author_transliteration_note",
    }
)


class JsonBookListError(ValueError):
    """A named refusal that callers can report without repairing evidence."""

    def __init__(self, reason_code: str, message: str):
        super().__init__(message)
        self.reason_code = reason_code


def _fail(code: str, message: str) -> NoReturn:
    raise JsonBookListError(code, message)


def _declaration_error(message: str) -> NoReturn:
    _fail("json_book_list_declaration", f"JSON book list declaration: {message}")


def _split_url(value: str, label: str) -> SplitResult:
    """Split *value*, refusing by name a URL that does not parse or carries an invalid port."""
    try:
        parts = urlsplit(value)
        parts.port  # noqa: B018 - reading the port is what rejects a malformed one
    except ValueError:
        _declaration_error(f"{label} is not a well-formed URL")
    return parts


def _https_on_host(value: Any, host: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        _declaration_error(f"{label} must be a nonblank https URL")
    parts = _split_url(value, label)
    if parts.scheme != "https" or not parts.netloc or parts.fragment or parts.username or parts.password:
        _declaration_error(f"{label} must be an https URL without a fragment")
    if parts.hostname != host:
        _declaration_error(f"{label} must be on the host of the source URL, {host}")
    return value


def _bounded_int(source: Mapping[str, Any], field: str, floor: int, ceiling: int) -> int:
    value = source.get(field)
    if type(value) is not int or not floor <= value <= ceiling:
        _declaration_error(f"{field} must be an integer from {floor} to {ceiling}")
    return value


def _tags(source: Mapping[str, Any], field: str, *, required: bool) -> tuple[str, ...]:
    value = source.get(field, [] if not required else None)
    if not isinstance(value, list) or any(not isinstance(tag, str) or not tag.strip() for tag in value):
        _declaration_error(f"{field} must be a list of nonblank tags")
    if required and not value:
        _declaration_error(f"{field} must name at least one tag")
    if len(set(value)) != len(value):
        _declaration_error(f"{field} repeats a tag")
    return tuple(value)


def validate_declaration(source: Mapping[str, Any]) -> None:
    """Refuse a declaration that is incomplete, out of bounds, or able to keep prose."""
    url = source.get("url")
    parts = _split_url(url, "the source URL") if isinstance(url, str) else None
    host = parts.hostname if parts is not None else None
    if parts is None or not host or parts.scheme != "https":
        _declaration_error("the source URL must be an https page")
    _https_on_host(source.get(INDEX_URL_FIELD), host, INDEX_URL_FIELD)
    detail_declared = DETAIL_URL_FIELD in source
    if detail_declared:
        _https_on_host(source.get(DETAIL_URL_FIELD), host, DETAIL_URL_FIELD)
        join_key = source.get(JOIN_KEY_FIELD)
        if not isinstance(join_key, str) or not re.fullmatch(r"[A-Za-z0-9_]+", join_key):
            _declaration_error(f"{JOIN_KEY_FIELD} must name one index field")
        if join_key.casefold() in _PROSE_FIELD_NAMES:
            _declaration_error(f"{JOIN_KEY_FIELD} may not be the prose or media field {join_key!r}")
        _bounded_int(source, REQUEST_DELAY_FIELD, 1, MAX_REQUEST_DELAY_SECONDS)
    elif JOIN_KEY_FIELD in source or REQUEST_DELAY_FIELD in source:
        _declaration_error(f"{JOIN_KEY_FIELD} and {REQUEST_DELAY_FIELD} belong only beside {DETAIL_URL_FIELD}")
    fields = source.get(FIELDS_FIELD)
    if not isinstance(fields, Mapping) or set(fields) != set(MAPPED_FIELDS):
        _declaration_error(f"{FIELDS_FIELD} must map exactly {', '.join(MAPPED_FIELDS)}")
    for logical in MAPPED_FIELDS:
        path = fields[logical]
        match = _FIELD_PATH_RE.fullmatch(path) if isinstance(path, str) else None
        if match is None:
            _declaration_error(f"{FIELDS_FIELD}.{logical} must read index.<field> or detail.<field>")
        if match["file"] == "detail" and not detail_declared:
            _declaration_error(f"{FIELDS_FIELD}.{logical} reads the detail file, which is not declared")
        if match["name"].casefold() in _PROSE_FIELD_NAMES:
            _declaration_error(f"{FIELDS_FIELD}.{logical} may not read the prose or media field {match['name']!r}")
    if _field_path(source, "tags")[0] != "index":
        _declaration_error(f"{FIELDS_FIELD}.tags must read the index file, where every record is filtered")
    include = _tags(source, INCLUDE_TAGS_FIELD, required=True)
    exclude = _tags(source, EXCLUDE_TAGS_FIELD, required=False)
    if set(include) & set(exclude):
        _declaration_error("a tag is both included and excluded")
    minimum_records = _bounded_int(source, MIN_RECORDS_FIELD, 1, MAX_RECORDS)
    _bounded_int(source, MIN_BOOKS_FIELD, 1, minimum_records)
    if MAX_RESPONSE_BYTES_FIELD in source:
        _bounded_int(source, MAX_RESPONSE_BYTES_FIELD, 1, MAX_RESPONSE_BYTES)


def _field_path(source: Mapping[str, Any], logical: str) -> tuple[str, str]:
    match = _FIELD_PATH_RE.fullmatch(source[FIELDS_FIELD][logical])
    assert match is not None
    return match["file"], match["name"]


def _declared_kinds(source: Mapping[str, Any], file: str) -> dict[str, tuple[str, ...]]:
    """The declared fields of *file*, each with the kinds of value it must hold: key, tags or text."""
    kinds: dict[str, list[str]] = {}
    if file == "index" and DETAIL_URL_FIELD in source:
        kinds[source[JOIN_KEY_FIELD]] = ["key"]
    for logical in MAPPED_FIELDS:
        path_file, name = _field_path(source, logical)
        if path_file == file:
            kinds.setdefault(name, []).append("tags" if logical == "tags" else "text")
    return {name: tuple(kind) for name, kind in kinds.items()}


def _declared_names(source: Mapping[str, Any], file: str) -> tuple[str, ...]:
    return tuple(_declared_kinds(source, file))


def max_response_bytes(source: Mapping[str, Any]) -> int:
    """The declared bound of one response; the live capture's default when none is declared."""
    value = source.get(MAX_RESPONSE_BYTES_FIELD, DEFAULT_MAX_RESPONSE_BYTES)
    return value if type(value) is int and 0 < value <= MAX_RESPONSE_BYTES else DEFAULT_MAX_RESPONSE_BYTES


def capture_max_response_bytes(source: Mapping[str, Any]) -> int:
    """The response bound a capture of this source is written under: the declared bound of each file it reads.

    The capture keeps the reduced records of the index and of the detail
    file, beside the validated rows, so its bound grows with the files the
    declaration names, never with the single-page default.
    """
    files = 2 if DETAIL_URL_FIELD in source else 1
    return files * max_response_bytes(source)


# Room kept under the written limit for what a writer adds beside the retained fields: names, URLs, dates.
CAPTURE_METADATA_RESERVE_BYTES = 16_384


def _check_capture_size(bundle: Mapping[str, Any], source: Mapping[str, Any]) -> None:
    """Refuse a list whose retained fields would not fit the capture written for it.

    The fields are measured as the writers serialize them, so a list the
    probe accepts is never refused when its capture is written.
    """
    retained = {"contract_family": FAMILY, EVIDENCE_FIELD: bundle, "text": model_text(bundle, source)}
    size = len(json.dumps(retained, indent=2, ensure_ascii=False).encode("utf-8"))
    limit = capture_serialization_limit(capture_max_response_bytes(source)) - CAPTURE_METADATA_RESERVE_BYTES
    if size > limit:
        _fail(
            "json_book_list_capture_bounds",
            f"JSON book list capture would hold {size} bytes, more than the {limit} its declared "
            f"{MAX_RESPONSE_BYTES_FIELD} allows",
        )


def signal_type(source: Mapping[str, Any]) -> str:
    return str(source.get("signal_family") or source.get("family") or "media/curated list").strip()


def signal_strength(source: Mapping[str, Any]) -> str:
    return str(source.get("expected_signal_strength", "")).strip() or DEFAULT_SIGNAL_STRENGTH


def candidate_category(source: Mapping[str, Any]) -> str:
    return str(source.get("eligible_candidate_category", "")).strip() or "adult nonfiction"


def detected_heading(source: Mapping[str, Any]) -> str:
    """What the source reads, named from its declaration: the JSON file and the tags a book must carry.

    A JSON file has no heading, so the page identity is the file and the filter it is read with.
    """
    return f"{source[INDEX_URL_FIELD]} [{' + '.join(source[INCLUDE_TAGS_FIELD])}]"


def validate_heading(source: Mapping[str, Any], *, required: bool = False) -> None:
    """Refuse a configured ``expected_page_heading`` that does not name the declared file and tags.

    A configured source must carry one (*required*); a probe candidate, whose
    heading is still to be written from this declaration, carries none.
    """
    if not required and "expected_page_heading" not in source:
        return
    expected = detected_heading(source)
    if source.get("expected_page_heading") != expected:
        _fail(
            "json_book_list_page_heading",
            f"JSON book list expected_page_heading must be {expected!r}, the declared index file and tags",
        )


# A contributor marked after the primary author, as in "Edited by A" or "A; illustrated by B".
_EDITED_BY_RE = re.compile(r"^\s*edited\s+by\s+", flags=re.IGNORECASE)
# A comma before a lower-case contributor role ("A, translated by B", "A, with B").
_CONTRIBUTOR_ROLE_RE = re.compile(r",\s*(?:with\s|(?:[a-z]+\s+)+by\s).*$")
_AUTHOR_LIST_RE = re.compile(r"\s*(?:,\s*and\s+|,\s*&\s*|\s+and\s+|\s*&\s*|,\s*)", flags=re.IGNORECASE)
# A degree or religious order after a name ("Darby Saxbe, Ph.D.", "James Martin, SJ") names nobody.
_CREDENTIALS = frozenset({"md", "phd", "mph", "sj", "psyd", "jd", "edd", "rn", "mba", "dds", "lcsw"})
# A generational suffix stays with the name before it.
_GENERATIONAL = frozenset({"jr", "sr", "ii", "iii", "iv"})


def _token(value: str) -> str:
    return re.sub(r"[\s.]", "", value).casefold()


def primary_authors(display: str) -> list[str]:
    """Split a list's author display into its primary authors.

    The display is cut where a marked byline's primary part ends
    (``autoscout.author_spans``): at a semicolon, a dash, a parenthesis, or a
    "with" before a contributor's name; and at a comma before a lower-case
    contributor role ("translated by", "illustrated by", "with"). An editor
    named "edited by" is the primary author. The rest is split at commas,
    "and" and "&"; a credential segment is dropped and a generational suffix
    stays with the name before it. A display that yields no name is refused by
    the caller.
    """
    text = " ".join(display.split())
    text = _EDITED_BY_RE.sub("", text)
    text = _CONTRIBUTOR_ROLE_RE.sub("", text)
    primary = marked_byline_primary(f"by {text}") or ""
    names: list[str] = []
    for part in _AUTHOR_LIST_RE.split(primary):
        name = part.strip(" ,;:")
        token = _token(name)
        if not token or token in _CREDENTIALS:
            continue
        if token in _GENERATIONAL and names:
            names[-1] = f"{names[-1]}, {name}"
            continue
        names.append(name.rstrip("."))
    return names


def _body(response: Mapping[str, Any], url: str, bound: int) -> str:
    status = response.get("status")
    if type(status) is int and 300 <= status < 400:
        # A redirect is never followed: it points at a file this declaration never named.
        _fail("json_book_list_wrong_target", f"JSON book list request to {url} answered a redirect (HTTP {status})")
    if status != 200:
        _fail("json_book_list_http", f"JSON book list request to {url} did not return HTTP 200")
    body = response.get("body")
    if response.get("truncated") or not isinstance(body, str) or len(body.encode("utf-8")) > bound:
        _fail(
            "json_book_list_response_bounds",
            f"JSON book list response from {url} is missing, truncated or larger than {bound} bytes",
        )
    if response.get("resolved_url") != url:
        _fail("json_book_list_wrong_target", f"JSON book list request to {url} resolved to another URL")
    return body


def _parse(body: str, url: str) -> Any:
    try:
        return json.loads(body)
    except ValueError:
        _fail("json_book_list_not_json", f"JSON book list response from {url} is not JSON")


def _record_value(record: Mapping[str, Any], name: str, where: str) -> Any:
    if name not in record:
        _fail("json_book_list_missing_field", f"JSON book list {where} lacks the declared field {name!r}")
    return record[name]


def _join_value(value: Any, where: str) -> str:
    if type(value) is int or (isinstance(value, str) and value.strip() and value == value.strip()):
        return str(value)
    _fail("json_book_list_shape", f"JSON book list {where} has a join key that is not an integer or a string")


def _checked_fields(record: Mapping[str, Any], kinds: Mapping[str, Sequence[str]], where: str) -> dict[str, Any]:
    """The declared fields of *record*, each checked to be its declared kind of scalar or list of strings.

    Every record is checked, a book the tags exclude too, so no object or
    other nested value (a review under a title, say) is ever kept.
    """
    kept: dict[str, Any] = {}
    for name, name_kinds in kinds.items():
        value = _record_value(record, name, where)
        for kind in name_kinds:
            if kind == "key":
                _join_value(value, where)
            elif kind == "tags":
                _tag_list(value, where)
            elif not isinstance(value, str):
                _fail("json_book_list_shape", f"JSON book list {where} has a {name!r} that is not a string")
        kept[name] = value
    return kept


def _index_records(data: Any, source: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Keep the declared fields of every index record, checked for shape; nothing else of the file."""
    if not isinstance(data, list):
        _fail("json_book_list_shape", "JSON book list index is not a JSON array")
    kinds = _declared_kinds(source, "index")
    records: list[dict[str, Any]] = []
    for position, record in enumerate(data, 1):
        where = f"index record {position}"
        if not isinstance(record, Mapping):
            _fail("json_book_list_shape", f"JSON book list {where} is not an object")
        records.append(_checked_fields(record, kinds, where))
    return records


def _detail_records(data: Any, keys: list[str], source: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Keep the declared fields of the detail records of the qualifying books, and nothing else."""
    if not isinstance(data, Mapping):
        _fail("json_book_list_shape", "JSON book list detail file is not a JSON object keyed by the join key")
    kinds = _declared_kinds(source, "detail")
    kept: dict[str, dict[str, Any]] = {}
    for key in keys:
        record = data.get(key)
        if record is None:
            _fail("json_book_list_detail_join", f"JSON book list detail file has no record for index key {key!r}")
        if not isinstance(record, Mapping):
            _fail("json_book_list_shape", f"JSON book list detail record {key!r} is not an object")
        kept[key] = _checked_fields(record, kinds, f"detail record {key!r}")
    return kept


def _tag_list(value: Any, where: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(tag, str) for tag in value):
        _fail("json_book_list_shape", f"JSON book list {where} has tags that are not a list of strings")
    return value


def _qualifies(tags: list[str], source: Mapping[str, Any]) -> bool:
    """All included tags present and no excluded tag, each compared exactly as declared."""
    return set(source[INCLUDE_TAGS_FIELD]) <= set(tags) and not set(source.get(EXCLUDE_TAGS_FIELD, [])) & set(tags)


def _qualifying(records: Sequence[Mapping[str, Any]], source: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    """The qualifying index records in list order, each with its join key (its position without a detail file)."""
    tags_name = _field_path(source, "tags")[1]
    join_key = source.get(JOIN_KEY_FIELD)
    kept = []
    for position, record in enumerate(records, 1):
        where = f"index record {position}"
        if _qualifies(_tag_list(record[tags_name], where), source):
            kept.append((_join_value(record[join_key], where) if join_key else str(position), record))
    return kept


def _observation(url: str, body: str, record_count: int, records: Any) -> dict[str, Any]:
    return {
        "url": url,
        "status": 200,
        "body_bytes": len(body.encode("utf-8")),
        "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        "record_count": record_count,
        "records": records,
    }


def default_pause(seconds: float) -> None:
    """Wait the declared delay, on the run's clock (#1369)."""
    elapsed_time.sleep(seconds)


def capture(
    source: Mapping[str, Any],
    reference: date,
    fetch: Callable[[str], Mapping[str, Any]],
    pause: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """One index GET and, when declared, one detail GET the declared delay later; never retry.

    Each body is checked and reduced to the declared fields before anything
    is kept, so prose in the file never leaves this function.
    """
    validate_declaration(source)
    bound = max_response_bytes(source)
    index_url = source[INDEX_URL_FIELD]
    index_body = _body(fetch(index_url), index_url, bound)
    index_data = _parse(index_body, index_url)
    records = _index_records(index_data, source)
    bundle: dict[str, Any] = {
        "version": 1,
        "source_url": source["url"],
        "reference_date": reference.isoformat(),
        "index": _observation(index_url, index_body, len(records), records),
    }
    del index_body, index_data
    if DETAIL_URL_FIELD in source:
        keys = [key for key, _record in _qualifying(records, source)]
        detail_url = source[DETAIL_URL_FIELD]
        (pause or default_pause)(float(source[REQUEST_DELAY_FIELD]))
        detail_body = _body(fetch(detail_url), detail_url, bound)
        detail_data = _parse(detail_body, detail_url)
        if not isinstance(detail_data, Mapping):
            _fail("json_book_list_shape", "JSON book list detail file is not a JSON object keyed by the join key")
        bundle["detail"] = _observation(
            detail_url, detail_body, len(detail_data), _detail_records(detail_data, keys, source)
        )
        del detail_body, detail_data
    validate_bundle(bundle, source)
    _check_capture_size(bundle, source)
    return bundle


# The keys a retained file observation holds, and nothing else: a raw body beside them could carry review text.
_OBSERVATION_KEYS = ("url", "status", "body_bytes", "sha256", "record_count", "records")


def _checked_observation(observed: Any, url: str, label: str, bound: int) -> Mapping[str, Any]:
    """An observation of exactly the allowed keys, of a nonempty body within *bound* bytes."""
    if (
        not isinstance(observed, Mapping)
        or set(observed) != set(_OBSERVATION_KEYS)
        or observed.get("url") != url
        or observed.get("status") != 200
        or type(observed.get("body_bytes")) is not int
        or type(observed.get("record_count")) is not int
        or not 0 < observed["body_bytes"] <= bound
        or observed["record_count"] < 0
        or not isinstance(observed.get("sha256"), str)
        or _SHA256_RE.fullmatch(observed["sha256"]) is None
    ):
        _fail("json_book_list_evidence_identity", f"JSON book list {label} observation is invalid")
    return observed


def _isbn13(value: Any, where: str) -> str:
    if (
        not isinstance(value, str)
        or _ISBN13_RE.fullmatch(value) is None
        or sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(value)) % 10
    ):
        _fail("json_book_list_isbn", f"JSON book list {where} has no valid ISBN-13")
    return value


def _nonblank(value: Any, label: str, where: str) -> str:
    """The value as every later step normalises a title: entities unescaped, whitespace collapsed.

    It is normalised once, here, so the row, the extraction built from it and
    the mention the collector keeps carry the same text (Issue #1337).
    """
    if not isinstance(value, str):
        _fail("json_book_list_shape", f"JSON book list {where} has a {label} that is not a string")
    text = clean_title(value)
    if not text:
        _fail("json_book_list_missing_field", f"JSON book list {where} has a blank {label}")
    return text


def validate_bundle(bundle: Mapping[str, Any], source: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Revalidate a retained bundle and return the qualifying books in list order.

    The bundle keeps the declared fields of every index record, so the filter,
    the join and both count guards run again on every replay.
    """
    validate_declaration(source)
    if not isinstance(bundle, Mapping):
        _fail("json_book_list_evidence_identity", "JSON book list bundle must be an object")
    if (
        type(bundle.get("version")) is not int
        or bundle["version"] != 1
        or bundle.get("source_url") != source["url"]
        or not isinstance(bundle.get("reference_date"), str)
        or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", bundle["reference_date"])
    ):
        _fail("json_book_list_evidence_identity", "JSON book list bundle identity or reference date is invalid")
    allowed_keys = {"version", "source_url", "reference_date", "index"}
    if DETAIL_URL_FIELD in source:
        allowed_keys.add("detail")
    if set(bundle) != allowed_keys:
        _fail("json_book_list_evidence_identity", "JSON book list bundle does not hold exactly the declared files")
    bound = max_response_bytes(source)
    index = _checked_observation(bundle["index"], source[INDEX_URL_FIELD], "index", bound)
    records = index.get("records")
    index_names = set(_declared_names(source, "index"))
    if (
        not isinstance(records, list)
        or len(records) != index["record_count"]
        or any(not isinstance(record, Mapping) or set(record) != index_names for record in records)
    ):
        _fail("json_book_list_evidence_identity", "JSON book list index records do not hold the declared fields")
    index_kinds = _declared_kinds(source, "index")
    for position, record in enumerate(records, 1):
        _checked_fields(record, index_kinds, f"index record {position}")
    if len(records) < source[MIN_RECORDS_FIELD]:
        _fail(
            "json_book_list_short",
            f"JSON book list index holds {len(records)} records, fewer than the declared {source[MIN_RECORDS_FIELD]}",
        )
    qualifying = _qualifying(records, source)
    keys = [key for key, _record in qualifying]
    if len(set(keys)) != len(keys):
        _fail("json_book_list_shape", "JSON book list index repeats a join key among the qualifying books")
    details: Mapping[str, Any] = {}
    if DETAIL_URL_FIELD in source:
        detail = _checked_observation(bundle["detail"], source[DETAIL_URL_FIELD], "detail", bound)
        details = detail.get("records")  # type: ignore[assignment]
        detail_names = set(_declared_names(source, "detail"))
        if (
            not isinstance(details, Mapping)
            or len(details) > detail["record_count"]
            or any(not isinstance(value, Mapping) or set(value) != detail_names for value in details.values())
        ):
            _fail("json_book_list_evidence_identity", "JSON book list detail records do not hold the declared fields")
        detail_kinds = _declared_kinds(source, "detail")
        for key, value in details.items():
            _checked_fields(value, detail_kinds, f"detail record {key!r}")
        missing = [key for key in keys if key not in details]
        if missing:
            _fail(
                "json_book_list_detail_join", f"JSON book list detail file has no record for index key {missing[0]!r}"
            )
        if set(details) - set(keys):
            _fail(
                "json_book_list_evidence_identity",
                "JSON book list keeps a detail record of a book that does not qualify",
            )
    rows: list[dict[str, Any]] = []
    seen_isbns: set[str] = set()
    for key, record in qualifying:
        files = {"index": record, "detail": details.get(key, {})}
        where = f"record {key!r}"

        def read(logical: str, files: Mapping[str, Mapping[str, Any]] = files) -> Any:
            file, name = _field_path(source, logical)
            return files[file][name]

        title = _nonblank(read("title"), "title", where)
        author = _nonblank(read("author"), "author", where)
        authors = primary_authors(author)
        if not authors:
            _fail("json_book_list_missing_field", f"JSON book list {where} names no primary author")
        isbn = _isbn13(read("isbn13"), where)
        if isbn in seen_isbns:
            _fail("json_book_list_isbn", f"JSON book list repeats ISBN {isbn}")
        seen_isbns.add(isbn)
        rows.append(
            {
                "record_key": key,
                "title": title,
                "author": author,
                "primary_authors": authors,
                "isbn": isbn,
                "evidence_url": source["url"],
            }
        )
    if len(rows) < source[MIN_BOOKS_FIELD]:
        _fail(
            "json_book_list_short",
            f"JSON book list holds {len(rows)} qualifying books, fewer than the declared {source[MIN_BOOKS_FIELD]}",
        )
    return rows


def retained_bundle(bundle: Mapping[str, Any], source: Mapping[str, Any]) -> dict[str, Any]:
    """A validated copy of *bundle* holding only the keys a retained capture may keep.

    ``validate_bundle`` already refuses any other key; the copy is built key
    by key so nothing outside the allowed set can travel with it.
    """
    validate_bundle(bundle, source)
    kept: dict[str, Any] = {key: bundle[key] for key in ("version", "source_url", "reference_date")}
    for name in ("index", "detail"):
        if name in bundle:
            observed = bundle[name]
            kept[name] = {key: copy.deepcopy(observed[key]) for key in _OBSERVATION_KEYS}
    return kept


def model_text(bundle: Mapping[str, Any], source: Mapping[str, Any]) -> str:
    """The validated qualifying books as an extractor would read them.

    Each book's evidence URL is the configured page, the same for every book
    and kept once as the capture's ``source_page``, so it is not repeated per
    row: a long list's capture would otherwise hold it thousands of times.
    """
    fields = ("title", "primary_authors", "isbn")
    return json.dumps(
        [{field: row[field] for field in fields} for row in validate_bundle(bundle, source)], ensure_ascii=False
    )


def page_data(bundle: Mapping[str, Any], source: Mapping[str, Any]) -> dict[str, Any]:
    kept = retained_bundle(bundle, source)
    return {
        "source_page": source["url"],
        "source_url": source["url"],
        "html": "",
        "reference_date": kept["reference_date"],
        EVIDENCE_FIELD: kept,
        "text": model_text(kept, source),
        "contract_family": FAMILY,
    }


def retained_capture_fields(page: Mapping[str, Any], source: Mapping[str, Any]) -> dict[str, Any]:
    """The fields a saved capture keeps: the reduced bundle, and the rows rebuilt from it."""
    kept = retained_bundle(page.get(EVIDENCE_FIELD, {}), source)
    return {"contract_family": FAMILY, EVIDENCE_FIELD: kept, "text": model_text(kept, source)}


def validate_page_identity(page: Mapping[str, Any], source: Mapping[str, Any], active_run_date: str = "") -> None:
    """Refuse a capture whose identity or reference date disagrees with its bundle."""
    bundle = page.get(EVIDENCE_FIELD, {})
    validate_heading(source)
    validate_bundle(bundle, source)
    if page.get("source_page") != source["url"] or page.get("reference_date") != bundle["reference_date"]:
        _fail("json_book_list_evidence_identity", "JSON book list capture identity disagrees with its bundle")
    if active_run_date and bundle["reference_date"] != active_run_date:
        _fail("json_book_list_evidence_identity", "JSON book list reference date disagrees with active operation")


def evidence_url_grounded(page: Mapping[str, Any], evidence_url: str) -> bool:
    """True when the URL is the configured page the retained bundle was read for."""
    bundle = page.get(EVIDENCE_FIELD)
    return (
        page.get("contract_family") == FAMILY
        and isinstance(bundle, Mapping)
        and evidence_url == bundle.get("source_url") == page.get("source_page")
    )


def extraction_entries(page: Mapping[str, Any], source: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The extraction of a capture, built by code from its validated rows: one mention per book.

    This is the family's whole extraction step; no model reads the rows.
    """
    rows = validate_bundle(page.get(EVIDENCE_FIELD, {}), source)
    return [
        {
            "title": row["title"],
            "primary_authors": list(row["primary_authors"]),
            "isbn": row["isbn"],
            "source_url": source["url"],
            "evidence_url": row["evidence_url"],
            "signal_type": signal_type(source),
            "signal_strength": signal_strength(source),
            "evidence_note": EVIDENCE_NOTE,
            "candidate_category": candidate_category(source),
        }
        for row in rows
    ]


# The bundle validated last, the declaration it was validated under, and its rows by ISBN.
_validated: tuple[Any, str, dict[str, dict[str, Any]]] | None = None


def _rows_by_isbn(bundle: Any, source: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The qualifying rows of *bundle* by ISBN, validated once per bundle object and declaration.

    A run checks every mention of one capture against the same bundle, so it
    is validated for the first mention only, not once per mention. The cache
    holds that bundle object itself, so its identity can never be reused by
    another object; any other bundle, or another declaration, is validated in
    full. ISBNs are distinct in a valid bundle, so one ISBN names one row.
    """
    global _validated
    declaration = json.dumps(
        {name: source.get(name) for name in ("url", *DECLARATION_FIELDS)}, sort_keys=True, default=str
    )
    cached = _validated
    if cached is not None and cached[0] is bundle and cached[1] == declaration:
        return cached[2]
    rows = {row["isbn"]: row for row in validate_bundle(bundle, source)}
    _validated = (bundle, declaration, rows)
    return rows


def mention_violation(entry: Mapping[str, Any], page: Mapping[str, Any], source: Mapping[str, Any]) -> str:
    """Refuse a mention that is not exactly one qualifying captured book as code builds it.

    Every field code builds is compared exactly: the row's title, primary
    authors and ISBN, the configured URLs and signal fields, and the fixed
    metadata-only ``evidence_note``, so no review text can travel in a note.
    """
    try:
        rows = _rows_by_isbn(page.get(EVIDENCE_FIELD, {}), source)
    except JsonBookListError as exc:
        return str(exc)
    prohibited = sorted(set(entry) - _MENTION_FIELDS)
    if prohibited:
        return f"JSON book list mention contains fields the rows do not support: {', '.join(prohibited)}"
    isbn = entry.get("isbn")
    row = rows.get(isbn) if isinstance(isbn, str) else None
    if (
        row is not None
        and entry.get("title") == row["title"]
        and entry.get("primary_authors") == row["primary_authors"]
        and entry.get("source_url") == source["url"]
        and entry.get("evidence_url") == row["evidence_url"]
        and entry.get("signal_type") == signal_type(source)
        and entry.get("signal_strength") == signal_strength(source)
        and entry.get("candidate_category") == candidate_category(source)
        and entry.get("evidence_note") == EVIDENCE_NOTE
    ):
        return ""
    return "JSON book list mention does not agree with a qualifying captured book"


def artifact_violation(
    entries: Any, page: Mapping[str, Any], source: Mapping[str, Any], *, representative: bool = False
) -> str:
    """Why *entries* may not be accepted as the extraction of *page*, or "" when they may.

    The family's one acceptance rule, for every path that accepts an
    extraction of it: one built live, a new weekly artifact, a reused one,
    one imported by the replay collector and a replay fixture. The entries
    that pass ``mention_violation`` are the ones a collector keeps; they must
    be every qualifying book exactly once. A replay fixture
    (*representative*) keeps a few representative books instead: every
    entry must pass and no book may repeat. A capture that does not validate
    raises ``JsonBookListError``.
    """
    rows = _rows_by_isbn(page.get(EVIDENCE_FIELD, {}), source)
    if not isinstance(entries, list):
        return "JSON book list extraction entries are not a list"
    kept = [entry for entry in entries if isinstance(entry, Mapping) and not mention_violation(entry, page, source)]
    isbns = sorted(str(entry["isbn"]) for entry in kept)
    if representative:
        if not entries or len(kept) != len(entries) or len(set(isbns)) != len(isbns):
            return "JSON book list replay fixture must hold distinct books, each exactly as captured"
        return ""
    if isbns != sorted(rows):
        return (
            f"JSON book list extraction keeps {len(kept)} of its {len(entries)} entries for the "
            f"{len(rows)} qualifying books; it must keep every book exactly once"
        )
    return ""


def feasibility(evidence: Mapping[str, Any], source: Mapping[str, Any]) -> FeasibilityVerdict:
    from autoscout.source_feasibility import EntrySample
    from autoscout.source_feasibility import FeasibilityVerdict

    try:
        validate_page_identity(evidence, source)
        bundle = evidence[EVIDENCE_FIELD]
        rows = validate_bundle(bundle, source)
    except JsonBookListError as exc:
        return FeasibilityVerdict(False, str(exc), reason_code=exc.reason_code, contract_family=FAMILY)
    return FeasibilityVerdict(
        True,
        "bounded JSON book list accepted",
        reason_code="ok",
        contract_family=FAMILY,
        detected_heading=detected_heading(source),
        bounded_entry_count=len(rows),
        raw_row_count=bundle["index"]["record_count"],
        samples=tuple(
            EntrySample(
                row["title"],
                " / ".join(row["primary_authors"]),
                row["evidence_url"],
                identifier=row["isbn"],
                category=candidate_category(source),
            )
            for row in rows[:3]
        ),
    )
