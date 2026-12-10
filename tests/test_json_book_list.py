"""The JSON book list contract (Issue #1337): declared files, fields and tags, read and filtered by code."""

from __future__ import annotations

import copy
import hashlib
import json
from datetime import date
from typing import Any

import pytest

from autoscout import json_book_list
from autoscout.json_book_list import EVIDENCE_FIELD
from autoscout.json_book_list import FAMILY
from autoscout.json_book_list import JsonBookListError
from autoscout.json_book_list import capture
from autoscout.json_book_list import extraction_entries
from autoscout.json_book_list import feasibility
from autoscout.json_book_list import mention_violation
from autoscout.json_book_list import page_data
from autoscout.json_book_list import validate_bundle
from autoscout.json_book_list import validate_declaration
from tests.door_fakes import DoorSeam

PAGE_URL = "https://lists.example.test/best/#tags=nonfiction&year=2026"
INDEX_URL = "https://lists.example.test/best/2026.json"
DETAIL_URL = "https://lists.example.test/best/2026-detail.json"
REFERENCE = date(2026, 12, 6)
PROSE = "A sweeping review sentence that must never be kept."
REVIEWER = "Jane Critic"
SOURCE: dict[str, Any] = {
    "name": "Example Best Books 2026",
    "url": PAGE_URL,
    "contract_family": FAMILY,
    "language": "en",
    "signal_family": "media/curated list",
    "expected_signal_strength": "major media list",
    "eligible_candidate_category": "adult nonfiction",
    "json_book_list_index_url": INDEX_URL,
    "json_book_list_detail_url": DETAIL_URL,
    "json_book_list_join_key": "id",
    "json_book_list_fields": {
        "title": "index.title",
        "author": "index.author",
        "tags": "index.tags",
        "isbn13": "detail.isbn13",
    },
    "json_book_list_include_tags": ["nonfiction"],
    "json_book_list_exclude_tags": ["kids’ books", "comics & graphic novels"],
    "json_book_list_min_records": 6,
    "json_book_list_min_books": 2,
    "json_book_list_max_response_bytes": 1_000_000,
    "json_book_list_request_delay_seconds": 3,
}


def _isbn(stem: str) -> str:
    digits = "978" + stem
    check = (10 - sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(digits)) % 10) % 10
    return digits + str(check)


BOOKS = [
    (1, "The River Atlas", "Ana Ruiz", ["nonfiction", "history"]),
    (2, "A Novel of Rain", "Bo Lin", ["fiction"]),
    (3, "Small Machines", "Cy Ode and Di Park", ["nonfiction", "science"]),
    (4, "Lunchbox Facts", "Ed Fox", ["nonfiction", "kids’ books"]),
    (5, "Drawn Lives", "Fay Gil", ["nonfiction", "comics & graphic novels"]),
    (6, "Kitchen Years", "Gus Hart with Ivy Jones", ["nonfiction", "biography & memoir"]),
    (7, "Nonfiction Capitalized", "Hal Ito", ["Nonfiction"]),
]


def index_body(books=BOOKS) -> str:
    return json.dumps(
        [
            {"id": key, "title": title, "author": author, "tags": tags, "cover": f"{key}.jpg", "dimensions": {"w": 1}}
            for key, title, author, tags in books
        ]
    )


def detail_body(books=BOOKS) -> str:
    return json.dumps(
        {
            str(key): {
                "id": key,
                "title": title,
                "author": author,
                "tags": tags,
                "isbn13": _isbn(f"0000000{key:02d}"),
                "isbn10": "0000000000",
                "reviewers": [REVIEWER],
                "text": f"<p>{PROSE}</p>",
                "image": "cover.jpg",
                "links": [{"url": "https://www.example.test/review"}],
            }
            for key, title, author, tags in books
        }
    )


def fetcher(index=None, detail=None, **overrides):
    requests: list[str] = []
    bodies = {INDEX_URL: index if index is not None else index_body(), DETAIL_URL: detail or detail_body()}

    def fetch(url):
        requests.append(url)
        response = {"status": 200, "body": bodies[url], "resolved_url": url}
        response.update(overrides.get(url, {}))
        return response

    return fetch, requests


PROSE_KEYS = {"text", "reviewers", "image", "links", "cover", "dimensions", "isbn10"}


def keys_of(value: Any) -> set[str]:
    """Every object key anywhere inside *value*."""
    if isinstance(value, dict):
        return set(value).union(*(keys_of(item) for item in value.values()))
    if isinstance(value, list):
        return set().union(*(keys_of(item) for item in value))
    return set()


def captured(source=None, **kwargs):
    fetch, requests = fetcher(**kwargs)
    pauses: list[float] = []
    return capture(source or SOURCE, REFERENCE, fetch, pauses.append), requests, pauses


def test_capture_requests_index_then_detail_the_declared_delay_apart():
    bundle, requests, pauses = captured()
    assert requests == [INDEX_URL, DETAIL_URL]
    assert pauses == [3.0]
    assert bundle["index"]["record_count"] == 7
    assert bundle["detail"]["record_count"] == 7
    assert bundle["index"]["sha256"] == hashlib.sha256(index_body().encode()).hexdigest()


def test_tag_filter_is_exact_include_all_and_exclude_any():
    bundle, _, _ = captured()
    rows = validate_bundle(bundle, SOURCE)
    # Fiction, kids' and comics books are out, and "Nonfiction" is not the declared tag "nonfiction".
    assert [row["title"] for row in rows] == ["The River Atlas", "Small Machines", "Kitchen Years"]
    two_tags = {**SOURCE, "json_book_list_include_tags": ["nonfiction", "science"], "json_book_list_min_books": 1}
    assert [row["title"] for row in validate_bundle(captured(two_tags)[0], two_tags)] == ["Small Machines"]
    # A straight apostrophe is another tag than the curly one the list prints.
    straight = {**SOURCE, "json_book_list_exclude_tags": ["kids' books"]}
    assert "Lunchbox Facts" in [row["title"] for row in validate_bundle(captured(straight)[0], straight)]


def test_rows_carry_primary_authors_isbn_and_the_page_as_evidence():
    bundle, _, _ = captured()
    rows = validate_bundle(bundle, SOURCE)
    assert [row["primary_authors"] for row in rows] == [["Ana Ruiz"], ["Cy Ode", "Di Park"], ["Gus Hart"]]
    assert [row["isbn"] for row in rows] == [_isbn("000000001"), _isbn("000000003"), _isbn("000000006")]
    assert {row["evidence_url"] for row in rows} == {PAGE_URL}


def test_capture_keeps_no_review_prose_reviewers_or_media():
    bundle, _, _ = captured()
    page = page_data(bundle, SOURCE)
    serialized = json.dumps(page, ensure_ascii=False)
    assert PROSE not in serialized and REVIEWER not in serialized
    assert not keys_of(page[EVIDENCE_FIELD]) & PROSE_KEYS
    # The detail file is kept only for the books that qualify, and only its declared field.
    assert set(bundle["detail"]["records"]) == {"1", "3", "6"}
    assert all(set(record) == {"isbn13"} for record in bundle["detail"]["records"].values())
    assert all(set(record) == {"id", "title", "author", "tags"} for record in bundle["index"]["records"])


def test_probe_capture_draft_and_replay_fixture_keep_no_prose(door_seam: DoorSeam, tmp_path, monkeypatch):
    import autoscout.source_probe as probe
    from autoscout.replay_fixtures import build_replay_fixture_pair

    class Clock(date):
        @classmethod
        def today(cls):
            return REFERENCE

    class Response:
        status = 200

        def __init__(self, url, body):
            self.headers = {"Content-Type": "application/json"}
            self.url = url
            self.body = body.encode()
            self.offset = 0

        def read(self, count=-1):
            count = len(self.body) if count is None or count < 0 else count
            piece = self.body[self.offset : self.offset + count]
            self.offset += len(piece)
            return piece

        def geturl(self):
            return self.url

        def close(self):
            pass

    observed = []

    def opener(request, **_kwargs):
        observed.append((request.get_method(), request.full_url))
        return Response(request.full_url, {INDEX_URL: index_body(), DETAIL_URL: detail_body()}[request.full_url])

    monkeypatch.setattr(probe, "date", Clock)
    monkeypatch.setattr(json_book_list, "default_pause", lambda seconds: None)
    metadata = {key: value for key, value in SOURCE.items() if key.startswith("json_book_list_")}
    door_seam.opener(opener)
    report, code = probe.run_source_candidate_probe(
        [PAGE_URL],
        [SOURCE["name"]],
        ["media/curated list"],
        contract_families=[FAMILY],
        contract_metadata=[metadata],
        keep_captures=tmp_path / "captures",
        ledger_path=tmp_path / "ledger.json",
        feasibility_dir=tmp_path / "drafts",
    )
    assert code == 0, report
    # The page a reader opens is never requested: only the two declared files are.
    assert observed == [("GET", INDEX_URL), ("GET", DETAIL_URL)]
    retained_text = next((tmp_path / "captures").glob("*.json")).read_text()
    retained = json.loads(retained_text)
    assert feasibility(retained, {**SOURCE, **retained.get("contract_metadata", {})}).accepted
    written = retained_text + "".join(path.read_text() for path in (tmp_path / "drafts").rglob("*") if path.is_file())
    written += (tmp_path / "ledger.json").read_text()
    assert PROSE not in written and REVIEWER not in written
    assert not keys_of(retained[EVIDENCE_FIELD]) & PROSE_KEYS

    samples = feasibility(retained, SOURCE).samples
    helpers = {
        "version": 1,
        "source_url": PAGE_URL,
        "language": "en",
        "entries": [
            {
                "title": sample.title,
                "author": sample.author,
                "evidence_url": sample.url,
                "english_title": sample.title,
                "search_translation": f"Поиск книги {i}",
                "author_transliteration_note": f"Автор книги {i}",
            }
            for i, sample in enumerate(samples, 1)
        ],
    }
    pair = build_replay_fixture_pair(
        PAGE_URL,
        "example-best-books-2026",
        retained,
        signal_strength="major media list",
        candidate_category="adult nonfiction",
        language="en",
        helper_metadata=helpers,
    )
    assert pair.entry_count == 3
    assert [mention["primary_authors"] for mention in pair.extraction["mentions"]] == [
        ["Ana Ruiz"],
        ["Cy Ode", "Di Park"],
        ["Gus Hart"],
    ]
    fixture_text = pair.page_bytes.decode() + pair.extraction_bytes.decode()
    assert PROSE not in fixture_text and REVIEWER not in fixture_text
    assert not keys_of(pair.page[EVIDENCE_FIELD]) & PROSE_KEYS
    assert not keys_of(pair.extraction) & PROSE_KEYS

    from autoscout.source_collectors.agent_mentions import agent_extraction_mentions_from_response

    mentions, dropped = agent_extraction_mentions_from_response(pair.page, pair.extraction, SOURCE, "2026-12-06")
    assert len(mentions) == 3 and not dropped


DECLARATION_REFUSALS = [
    ({"json_book_list_index_url": "http://lists.example.test/best/2026.json"}, "https URL"),
    ({"json_book_list_index_url": "https://elsewhere.example.test/2026.json"}, "host of the source URL"),
    ({"json_book_list_detail_url": "https://lists.example.test/d.json#x"}, "without a fragment"),
    ({"json_book_list_join_key": ""}, "join_key"),
    ({"json_book_list_request_delay_seconds": 0}, "request_delay_seconds"),
    ({"json_book_list_fields": {"title": "index.title", "author": "index.author", "tags": "index.tags"}}, "map"),
    (
        {"json_book_list_fields": {**SOURCE["json_book_list_fields"], "title": "detail.text"}},
        "prose or media field",
    ),
    (
        {"json_book_list_fields": {**SOURCE["json_book_list_fields"], "author": "detail.reviewers"}},
        "prose or media field",
    ),
    ({"json_book_list_fields": {**SOURCE["json_book_list_fields"], "tags": "detail.tags"}}, "tags must read"),
    ({"json_book_list_include_tags": []}, "at least one tag"),
    ({"json_book_list_exclude_tags": ["nonfiction"]}, "both included and excluded"),
    ({"json_book_list_min_books": 7}, "min_books"),
    ({"json_book_list_max_response_bytes": 1_000_001}, "max_response_bytes"),
]


@pytest.mark.parametrize(("change", "message"), DECLARATION_REFUSALS)
def test_declaration_refusals(change, message):
    with pytest.raises(JsonBookListError, match=message) as refused:
        validate_declaration({**SOURCE, **change})
    assert refused.value.reason_code == "json_book_list_declaration"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("json_book_list_index_url", "https://lists.example.test[/best/2026.json"),
        ("json_book_list_detail_url", "https://lists.example.test:99999/best/2026-detail.json"),
        ("json_book_list_index_url", "https://lists.example.test:port/best/2026.json"),
        ("url", "https://lists.example.test]/best/"),
        ("url", "https://lists.example.test:0x50/best/"),
    ],
)
def test_a_malformed_url_or_port_is_a_declaration_refusal_naming_the_field(field, value):
    with pytest.raises(JsonBookListError) as refused:
        validate_declaration({**SOURCE, field: value})
    assert refused.value.reason_code == "json_book_list_declaration"
    assert ("the source URL" if field == "url" else field) in str(refused.value)
    from autoscout.config import _validate_source

    assert any("not a well-formed URL" in error for error in _validate_source({**SOURCE, field: value}, 0, "source"))


def test_detail_fields_need_a_declared_detail_file():
    without_detail = {
        key: value
        for key, value in SOURCE.items()
        if key not in {"json_book_list_detail_url", "json_book_list_join_key", "json_book_list_request_delay_seconds"}
    }
    with pytest.raises(JsonBookListError, match="detail file, which is not declared"):
        validate_declaration(without_detail)
    with pytest.raises(JsonBookListError, match="belong only beside"):
        validate_declaration({**without_detail, "json_book_list_join_key": "id"})


def _refusal(**kwargs) -> JsonBookListError:
    with pytest.raises(JsonBookListError) as refused:
        captured(**kwargs)
    return refused.value


def test_a_body_that_is_not_json_is_refused_by_name():
    assert _refusal(index="<html>not json</html>").reason_code == "json_book_list_not_json"
    assert _refusal(detail="{not json").reason_code == "json_book_list_not_json"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"index": json.dumps({"books": []})},
        {"index": json.dumps(["a record that is not an object"])},
        {"detail": json.dumps([{"id": 1}])},
        {"detail": json.dumps({"1": "not an object", "3": {}, "6": {}})},
        {"index": index_body([(1, "The River Atlas", "Ana Ruiz", "nonfiction"), *BOOKS[1:]])},
        {"index": index_body([(1, "The River Atlas", ["Ana Ruiz"], ["nonfiction"]), *BOOKS[1:]])},
    ],
)
def test_a_wrong_shape_is_refused_by_name(kwargs):
    assert _refusal(**kwargs).reason_code == "json_book_list_shape"


def test_a_missing_declared_field_is_refused_by_name():
    records = json.loads(index_body())
    del records[4]["author"]
    assert _refusal(index=json.dumps(records)).reason_code == "json_book_list_missing_field"
    details = json.loads(detail_body())
    del details["3"]["isbn13"]
    assert _refusal(detail=json.dumps(details)).reason_code == "json_book_list_missing_field"
    blank = json.loads(index_body())
    blank[0]["title"] = "  "
    assert _refusal(index=json.dumps(blank)).reason_code == "json_book_list_missing_field"


def test_a_detail_join_that_misses_an_id_is_refused_by_name():
    details = json.loads(detail_body())
    del details["6"]
    refusal = _refusal(detail=json.dumps(details))
    assert refusal.reason_code == "json_book_list_detail_join"
    assert "'6'" in str(refusal)
    # A book that does not qualify needs no detail record.
    del details["2"]
    details["6"] = json.loads(detail_body())["6"]
    assert validate_bundle(captured(detail=json.dumps(details))[0], SOURCE)


def test_a_short_index_or_a_short_filtered_list_is_refused_by_name():
    refusal = _refusal(index=index_body(BOOKS[:5]))
    assert refusal.reason_code == "json_book_list_short" and "5 records" in str(refusal)
    strict = {**SOURCE, "json_book_list_min_books": 4}
    with pytest.raises(JsonBookListError, match="3 qualifying books, fewer than the declared 4") as refused:
        captured(strict)
    assert refused.value.reason_code == "json_book_list_short"


def test_an_invalid_or_repeated_isbn_is_refused_by_name():
    details = json.loads(detail_body())
    details["3"]["isbn13"] = "9780000000000"
    assert _refusal(detail=json.dumps(details)).reason_code == "json_book_list_isbn"
    details["3"]["isbn13"] = details["1"]["isbn13"]
    assert _refusal(detail=json.dumps(details)).reason_code == "json_book_list_isbn"


@pytest.mark.parametrize(
    ("override", "reason_code"),
    [
        ({"status": 404}, "json_book_list_http"),
        ({"truncated": True}, "json_book_list_response_bounds"),
        ({"resolved_url": "https://lists.example.test/moved.json"}, "json_book_list_wrong_target"),
    ],
)
def test_a_failed_response_stops_before_the_next_request(override, reason_code):
    fetch, requests = fetcher(**{INDEX_URL: override})
    with pytest.raises(JsonBookListError) as refused:
        capture(SOURCE, REFERENCE, fetch, lambda seconds: None)
    assert refused.value.reason_code == reason_code
    assert requests == [INDEX_URL]


def test_a_response_over_the_declared_bound_is_refused():
    small = {**SOURCE, "json_book_list_max_response_bytes": 1000}
    with pytest.raises(JsonBookListError) as refused:
        captured(small, detail=detail_body())
    assert refused.value.reason_code == "json_book_list_response_bounds"


def test_tampered_bundles_are_refused_on_replay():
    bundle, _, _ = captured()
    extra = copy.deepcopy(bundle)
    extra["detail"]["records"]["2"] = {"isbn13": _isbn("000000002")}
    with pytest.raises(JsonBookListError, match="does not qualify"):
        validate_bundle(extra, SOURCE)
    with_prose = copy.deepcopy(bundle)
    with_prose["detail"]["records"]["1"]["text"] = PROSE
    with pytest.raises(JsonBookListError, match="declared fields"):
        validate_bundle(with_prose, SOURCE)
    shrunk = copy.deepcopy(bundle)
    shrunk["index"]["records"].pop()
    with pytest.raises(JsonBookListError, match="declared fields"):
        validate_bundle(shrunk, SOURCE)
    moved = copy.deepcopy(bundle)
    moved["source_url"] = "https://lists.example.test/other"
    with pytest.raises(JsonBookListError, match="identity"):
        validate_bundle(moved, SOURCE)


def test_code_builds_the_extraction_and_each_mention_is_grounded():
    bundle, _, _ = captured()
    page = page_data(bundle, SOURCE)
    entries = extraction_entries(page, SOURCE)
    assert [entry["title"] for entry in entries] == ["The River Atlas", "Small Machines", "Kitchen Years"]
    assert all(mention_violation(entry, page, SOURCE) == "" for entry in entries)
    assert mention_violation({**entries[0], "isbn": entries[1]["isbn"]}, page, SOURCE)
    assert mention_violation({**entries[0], "content_description": "Прозa"}, page, SOURCE)
    assert mention_violation({**entries[0], "primary_authors": ["Somebody Else"]}, page, SOURCE)


@pytest.mark.parametrize(
    ("display", "expected"),
    [
        ("Ana Ruiz", ["Ana Ruiz"]),
        ("Cy Ode and Di Park", ["Cy Ode", "Di Park"]),
        ("Cy Ode, Di Park and Em Quay", ["Cy Ode", "Di Park", "Em Quay"]),
        ("Cy Ode, Di Park, and Em Quay", ["Cy Ode", "Di Park", "Em Quay"]),
        ("Cy Ode & Di Park", ["Cy Ode", "Di Park"]),
        ("Gus Hart with Ivy Jones", ["Gus Hart"]),
        ("Rosa Montero; translated by Lindsey Ford", ["Rosa Montero"]),
        ("Edited by Kim Lu", ["Kim Lu"]),
        # Real NPR Books We Love 2026 author strings (#1337).
        ("Darby Saxbe, Ph.D.", ["Darby Saxbe"]),
        ("Trisha Pasricha, MD, MPH", ["Trisha Pasricha"]),
        ("James Martin, SJ", ["James Martin"]),
        (
            "Gisèle Pelicot, with Judith Perrignon, translated by Natasha Lehrer and Ruth Diver",
            ["Gisèle Pelicot"],
        ),
        ("Laura Fernández, translated by Alexis Almeida", ["Laura Fernández"]),
        ("Joey Clift, illustrated by Julie Fiveash", ["Joey Clift"]),
        ("Edited by Samantha Paige Rosen", ["Samantha Paige Rosen"]),
        ("Soumaya Keynes and Chad P. Bown", ["Soumaya Keynes", "Chad P. Bown"]),
        ("Lucille Clifton, edited by Kazim Ali", ["Lucille Clifton"]),
        ("A.A. Milne, adapted by Kevan Chandler and Joe Sutphin", ["A.A. Milne"]),
        ("Brian Landry and Peter Harris, edited by Emery Whalen", ["Brian Landry", "Peter Harris"]),
    ],
)
def test_primary_authors_are_cut_where_a_byline_cuts_them(display, expected):
    assert json_book_list.primary_authors(display) == expected


def test_live_capture_reads_both_files_under_the_declared_bound(tmp_path, monkeypatch):
    import autoscout.source_collectors.agent_fetch as agent

    monkeypatch.setattr(json_book_list, "default_pause", lambda seconds: None)
    seen = []

    def fetch(source, url, **kwargs):
        seen.append((url, source["max_response_bytes"]))
        assert kwargs["unwrap_response"] is False and kwargs["strict_status"] is True
        return ({INDEX_URL: index_body(), DETAIL_URL: detail_body()}[url], False, url)

    monkeypatch.setattr(agent, "_fetch_bounded_page", fetch)
    page, debug = agent.fetch_agent_source_page(tmp_path / "config.json", tmp_path, SOURCE, reference_date=REFERENCE)
    assert seen == [(INDEX_URL, 1_000_000), (DETAIL_URL, 1_000_000)]
    assert page[EVIDENCE_FIELD] == captured()[0]
    assert debug["json_book_list_index_records"] == 7


def test_live_extraction_asks_no_model(tmp_path):
    from autoscout.source_collectors.agent_backends import live_agent_extraction_response

    page = page_data(captured()[0], SOURCE)
    # No extraction backend is configured: a model call would fail the source.
    data, debug = live_agent_extraction_response(tmp_path / "config.json", SOURCE, page)
    assert debug["extraction_backend"] == "code" and "backend_mode" not in debug
    assert data["mentions"] == extraction_entries(page, SOURCE)


def test_weekly_extraction_writes_the_artifact_without_a_model(tmp_path, monkeypatch):
    from autoscout.codex_recovery import CodexCliExtractionAgent
    from autoscout.codex_recovery import ExtractionStatus
    from autoscout.observed_extraction import validate_extraction_artifact
    from autoscout.source_collectors.contract import extraction_contract
    from autoscout.source_metadata import portable_source_metadata

    page = page_data(captured()[0], SOURCE)
    capture_path = tmp_path / "capture.json"
    capture_path.write_text(json.dumps(page))
    item = {
        "source_name": SOURCE["name"],
        "source_url": PAGE_URL,
        "operation_id": "operation-1",
        "capture_sha256": hashlib.sha256(capture_path.read_bytes()).hexdigest(),
        "source_metadata": portable_source_metadata(SOURCE),
        "extraction_contract": extraction_contract(SOURCE, capture_file="capture.json"),
    }

    def no_model(*_args, **_kwargs):
        raise AssertionError("the model was asked")

    monkeypatch.setattr(CodexCliExtractionAgent, "_run_batch_call", no_model)
    agent = CodexCliExtractionAgent(timeout_seconds=5)
    artifact = tmp_path / "extraction.json"
    attempt = agent.extract(item, capture_path, artifact)
    assert attempt.status is ExtractionStatus.PRODUCED, attempt.diagnostic
    written = json.loads(artifact.read_text())
    assert written["entries"] == extraction_entries(page, SOURCE)
    observation = validate_extraction_artifact(artifact, {**item, **SOURCE}, capture_path)
    assert observation.valid, observation.diagnostic_class


def test_weekly_extraction_of_a_refused_capture_writes_nothing(tmp_path):
    from autoscout.codex_recovery import CodexCliExtractionAgent
    from autoscout.codex_recovery import ExtractionStatus
    from autoscout.source_metadata import portable_source_metadata

    page = page_data(captured()[0], SOURCE)
    page[EVIDENCE_FIELD]["index"]["records"] = page[EVIDENCE_FIELD]["index"]["records"][:3]
    page[EVIDENCE_FIELD]["index"]["record_count"] = 3
    capture_path = tmp_path / "capture.json"
    capture_path.write_text(json.dumps(page))
    item = {"source_name": SOURCE["name"], "source_url": PAGE_URL, "source_metadata": portable_source_metadata(SOURCE)}
    attempt = CodexCliExtractionAgent(timeout_seconds=5).extract(item, capture_path, tmp_path / "extraction.json")
    assert attempt.status is ExtractionStatus.INVALID_OUTPUT
    assert attempt.diagnostic == "json_book_list_short"
    assert not (tmp_path / "extraction.json").exists()


def test_capture_allowance_covers_the_second_request_and_its_delay():
    from autoscout.runtime_budget import capture_source_allowance_for

    assert capture_source_allowance_for(SOURCE, 10.0) == 10.0 + 10.0 + 3.0
    index_only = {
        key: value
        for key, value in SOURCE.items()
        if key not in {"json_book_list_detail_url", "json_book_list_join_key", "json_book_list_request_delay_seconds"}
    }
    assert capture_source_allowance_for(index_only, 10.0) == 10.0


def test_codex_capture_keeps_the_reduced_bundle_and_counts_its_books(tmp_path, monkeypatch):
    from autoscout.extraction_completeness import capture_listing_row_count
    from autoscout.source_collectors.base import capture_content_evidence
    from autoscout.source_collectors.base import validate_extraction_page_identity

    page = page_data(captured()[0], SOURCE)
    assert capture_listing_row_count(SOURCE, page) == 3
    assert capture_content_evidence(page)["capture_content_bytes"] == len(page["text"].encode())
    assert validate_extraction_page_identity(SOURCE, page, collector_kind="codex-capture", run_date="2026-12-06") == {}
    from autoscout.source_collectors.base import CollectorRunError

    with pytest.raises(CollectorRunError):
        validate_extraction_page_identity(SOURCE, page, collector_kind="codex-capture", run_date="2026-12-07")


def test_config_refuses_an_invalid_declaration():
    from autoscout.config import _validate_source

    assert not [error for error in _validate_source(SOURCE, 0, "source") if "json_book_list" in error]
    errors = _validate_source({**SOURCE, "json_book_list_min_books": 0}, 0, "source")
    assert any("json_book_list_min_books" in error for error in errors)


# Review round 1 of #1337 -----------------------------------------------------


def _redirect(request, **_kwargs):
    from email.message import Message
    from urllib.error import HTTPError

    headers = Message()
    headers["Location"] = "https://elsewhere.example.test/moved.json"
    raise HTTPError(request.full_url, 302, "Found", headers, None)


def test_a_live_redirect_is_a_wrong_target_and_is_never_followed(tmp_path, monkeypatch):
    import autoscout.source_collectors.agent_fetch as agent
    from autoscout import web_door
    from autoscout.source_collectors.base import CollectorRunError

    sent = []

    def no_redirect(request, timeout, handlers=()):
        sent.append(request.full_url)
        return _redirect(request)

    # The Web Door's transport, which follows no redirect, is recorded instead of sent.
    monkeypatch.setattr(web_door, "transport", no_redirect)
    with pytest.raises(CollectorRunError) as refused:
        agent.fetch_agent_source_page(tmp_path / "config.json", tmp_path, SOURCE, reference_date=REFERENCE)
    assert refused.value.debug_metadata["safe_failure_status"] == "json_book_list_wrong_target"
    assert "answered a redirect (HTTP 302)" in str(refused.value)
    assert sent == [INDEX_URL]


def _probe(tmp_path, monkeypatch, answer, **declaration):
    """Probe SOURCE; *answer* serves each request the Web Door's transport sends, as every probe request goes (#1393)."""
    import autoscout.source_probe as probe
    from autoscout import web_door

    sent = []

    def no_redirect(request, timeout, handlers=()):
        sent.append(("no-redirect", request.full_url))
        return answer(request)

    class Clock(date):
        @classmethod
        def today(cls):
            return REFERENCE

    monkeypatch.setattr(probe, "date", Clock)
    monkeypatch.setattr(json_book_list, "default_pause", lambda seconds: None)
    monkeypatch.setattr(web_door, "transport", no_redirect)
    metadata = {key: value for key, value in {**SOURCE, **declaration}.items() if key.startswith("json_book_list_")}
    report, _code = probe.run_source_candidate_probe(
        [PAGE_URL],
        [SOURCE["name"]],
        ["media/curated list"],
        contract_families=[FAMILY],
        contract_metadata=[metadata],
        ledger_path=tmp_path / "ledger.json",
    )
    (result,) = report["candidates"]
    return result, sent


def test_a_probe_redirect_is_a_wrong_target_and_is_never_followed(tmp_path, monkeypatch):
    result, sent = _probe(tmp_path, monkeypatch, _redirect)
    assert result["reason_code"] == "json_book_list_wrong_target"
    assert sent == [("no-redirect", INDEX_URL)]


class _JsonResponse:
    status = 200

    def __init__(self, url, body):
        self.headers = {"Content-Type": "application/json"}
        self.url = url
        self.body = body.encode()
        self.offset = 0

    def read(self, count=-1):
        count = len(self.body) if count is None or count < 0 else count
        piece = self.body[self.offset : self.offset + count]
        self.offset += len(piece)
        return piece

    def geturl(self):
        return self.url

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def _refuse(status):
    from email.message import Message
    from urllib.error import HTTPError

    def answer(request):
        raise HTTPError(request.full_url, status, "Refused", Message(), None)

    return answer


@pytest.mark.parametrize("status", [401, 403, 429])
def test_a_probe_refused_on_the_index_keeps_its_status_and_names_the_first_request(tmp_path, monkeypatch, status):
    result, sent = _probe(tmp_path, monkeypatch, _refuse(status))
    assert result["reason_code"] == "json_book_list_http"
    assert result["get_status"] == status
    assert result["http_evidence"]["get"]["status"] == status
    assert result["client_refusal"]["refused_on_first_request"] is True
    assert sent == [("no-redirect", INDEX_URL)]


def test_a_probe_refused_on_the_detail_file_says_the_index_got_through(tmp_path, monkeypatch):
    def answer(request):
        if request.full_url == INDEX_URL:
            return _JsonResponse(INDEX_URL, index_body())
        return _refuse(429)(request)

    result, sent = _probe(tmp_path, monkeypatch, answer)
    assert result["reason_code"] == "json_book_list_http"
    assert result["get_status"] == 429
    assert result["client_refusal"]["refused_on_first_request"] is False
    assert sent == [("no-redirect", INDEX_URL), ("no-redirect", DETAIL_URL)]


@pytest.mark.parametrize(("observation", "extra"), [("index", "body"), ("detail", "body"), ("detail", "headers")])
def test_an_observation_with_any_key_outside_the_exact_set_is_refused_and_never_copied(observation, extra):
    from autoscout.json_book_list import retained_capture_fields

    bundle, _, _ = captured()
    page = page_data(bundle, SOURCE)
    tampered = copy.deepcopy(bundle)
    tampered[observation][extra] = f"<p>{PROSE}</p>"
    with pytest.raises(JsonBookListError, match="observation is invalid"):
        validate_bundle(tampered, SOURCE)
    with pytest.raises(JsonBookListError):
        retained_capture_fields({**page, EVIDENCE_FIELD: tampered}, SOURCE)
    with pytest.raises(JsonBookListError):
        page_data(tampered, SOURCE)


def test_the_replay_fixture_generator_refuses_an_observation_with_a_raw_body():
    from autoscout.replay_fixtures import ReplayFixtureError
    from autoscout.replay_fixtures import build_replay_fixture_pair
    from autoscout.source_probe import _samples

    page = page_data(captured()[0], SOURCE)
    verdict = feasibility(page, SOURCE)
    helpers = {
        "version": 1,
        "source_url": PAGE_URL,
        "language": "en",
        "entries": [
            {
                "title": sample.title,
                "author": sample.author,
                "evidence_url": sample.url,
                "english_title": sample.title,
                "search_translation": f"Поиск книги {i}",
                "author_transliteration_note": f"Автор книги {i}",
            }
            for i, sample in enumerate(verdict.samples, 1)
        ],
    }

    def build(evidence):
        # A retained probe capture, as the probe writes it.
        retained = {
            **page,
            EVIDENCE_FIELD: evidence,
            "collection_mode": "source-candidate-probe",
            "name": SOURCE["name"],
            "source_name": SOURCE["name"],
            "signal_family": "media/curated list",
            "resolved_url": INDEX_URL,
            "detected_heading": verdict.detected_heading,
            "bounded_entry_count": verdict.bounded_entry_count,
            "raw_row_count": verdict.raw_row_count,
            "samples": _samples(verdict),
            "contract_metadata": {key: value for key, value in SOURCE.items() if key.startswith("json_book_list_")},
        }
        return build_replay_fixture_pair(
            PAGE_URL,
            "example-best-books-2026",
            retained,
            signal_strength="major media list",
            candidate_category="adult nonfiction",
            language="en",
            helper_metadata=helpers,
        )

    assert build(copy.deepcopy(page[EVIDENCE_FIELD])).entry_count == 3
    tampered = copy.deepcopy(page[EVIDENCE_FIELD])
    tampered["index"]["body"] = f"<p>{PROSE}</p>"
    with pytest.raises(ReplayFixtureError, match="observation is invalid"):
        build(tampered)


def test_a_capture_is_validated_once_for_all_its_mentions(monkeypatch):
    page = page_data(captured()[0], SOURCE)
    entries = extraction_entries(page, SOURCE)
    calls = []
    original = json_book_list.validate_bundle

    def counted(bundle, source):
        calls.append(bundle)
        return original(bundle, source)

    monkeypatch.setattr(json_book_list, "validate_bundle", counted)
    assert [mention_violation(entry, page, SOURCE) for entry in entries] == ["", "", ""]
    assert mention_violation({**entries[0], "isbn": entries[1]["isbn"]}, page, SOURCE)
    assert mention_violation({**entries[0], "isbn": ["not", "a", "string"]}, page, SOURCE)
    assert len(calls) == 1

    # Another capture object is validated in full, with the same strictness.
    tampered = copy.deepcopy(page)
    tampered[EVIDENCE_FIELD]["index"]["records"].pop()
    assert "declared fields" in mention_violation(entries[0], tampered, SOURCE)
    # So is the same capture under another declaration.
    stricter = {**SOURCE, "json_book_list_min_books": 4}
    assert "fewer than the declared 4" in mention_violation(entries[0], page, stricter)
    assert len(calls) == 3


# Review round 2 of #1337 -----------------------------------------------------


@pytest.mark.parametrize("field", ["title", "author"])
def test_a_tag_excluded_record_with_a_nested_value_is_refused_before_anything_is_kept(field):
    records = json.loads(index_body())
    # Book 2 is fiction: the tags exclude it, so only a check before the filter can see this value.
    records[1][field] = {"review": PROSE, "reviewers": [REVIEWER]}
    refusal = _refusal(index=json.dumps(records))
    assert refusal.reason_code == "json_book_list_shape"
    assert PROSE not in str(refusal)
    bundle, _, _ = captured()
    tampered = copy.deepcopy(bundle)
    tampered["index"]["records"][1][field] = {"review": PROSE}
    with pytest.raises(JsonBookListError) as refused:
        validate_bundle(tampered, SOURCE)
    assert refused.value.reason_code == "json_book_list_shape"


def test_an_excluded_record_with_a_join_key_that_is_an_object_is_refused():
    records = json.loads(index_body())
    records[1]["id"] = {"text": PROSE}
    assert _refusal(index=json.dumps(records)).reason_code == "json_book_list_shape"


def test_a_detail_value_that_is_not_a_string_is_refused_on_replay():
    bundle, _, _ = captured()
    tampered = copy.deepcopy(bundle)
    tampered["detail"]["records"]["1"]["isbn13"] = {"isbn": tampered["detail"]["records"]["1"]["isbn13"], "text": PROSE}
    with pytest.raises(JsonBookListError) as refused:
        validate_bundle(tampered, SOURCE)
    assert refused.value.reason_code == "json_book_list_shape"


@pytest.mark.parametrize("join_key", ["text", "Reviewers", "links", "image"])
def test_the_join_key_may_not_name_a_prose_or_media_field(join_key):
    with pytest.raises(JsonBookListError, match="prose or media field") as refused:
        validate_declaration({**SOURCE, "json_book_list_join_key": join_key})
    assert refused.value.reason_code == "json_book_list_declaration"


@pytest.mark.parametrize(
    ("observation", "field", "value"),
    [
        ("index", "body_bytes", -1),
        ("index", "body_bytes", 0),
        ("detail", "body_bytes", 1_000_001),
        ("detail", "record_count", 0),
        ("detail", "record_count", 2),
        ("index", "record_count", 6),
        ("index", "record_count", 8),
    ],
)
def test_an_observation_with_impossible_sizes_or_counts_is_refused(observation, field, value):
    bundle, _, _ = captured()
    assert len(bundle["detail"]["records"]) == 3
    tampered = copy.deepcopy(bundle)
    tampered[observation][field] = value
    with pytest.raises(JsonBookListError) as refused:
        validate_bundle(tampered, SOURCE)
    assert refused.value.reason_code == "json_book_list_evidence_identity"
    # The declared bound applies, not only the shared one.
    small = {**SOURCE, "json_book_list_max_response_bytes": bundle["index"]["body_bytes"]}
    assert validate_bundle(bundle, {**small, "json_book_list_max_response_bytes": bundle["detail"]["body_bytes"]})
    with pytest.raises(JsonBookListError, match="detail observation is invalid"):
        validate_bundle(bundle, small)


HEADING = f"{INDEX_URL} [nonfiction]"


@pytest.mark.parametrize(
    "change",
    [
        {"json_book_list_index_url": "https://lists.example.test/best/2027.json"},
        {"json_book_list_include_tags": ["nonfiction", "history"]},
        {"expected_page_heading": "Example Best Books 2026"},
    ],
)
def test_a_capture_read_under_a_heading_its_declaration_does_not_name_is_refused(change):
    from autoscout.json_book_list import validate_page_identity

    page = page_data(captured()[0], SOURCE)
    configured = {**SOURCE, "expected_page_heading": HEADING}
    validate_page_identity(page, configured)
    changed = {**configured, **change}
    with pytest.raises(JsonBookListError) as refused:
        validate_page_identity(page, changed)
    assert refused.value.reason_code == "json_book_list_page_heading"
    with pytest.raises(JsonBookListError) as heading:
        json_book_list.validate_heading(changed)
    assert heading.value.reason_code == "json_book_list_page_heading"
    assert feasibility(page, changed).reason_code == "json_book_list_page_heading"


def test_config_needs_the_heading_the_declaration_names():
    from autoscout.config import _validate_source

    assert not [
        error
        for error in _validate_source({**SOURCE, "expected_page_heading": HEADING}, 0, "source")
        if "expected_page_heading" in error
    ]
    for source in (
        SOURCE,
        {**SOURCE, "expected_page_heading": "https://lists.example.test/best/2025.json [nonfiction]"},
    ):
        assert any("expected_page_heading must be" in error for error in _validate_source(source, 0, "source"))


def test_a_probe_reads_each_file_under_the_declared_bound_not_the_shared_one(tmp_path, monkeypatch):
    responses = {}

    def answer(request):
        body = index_body() if request.full_url == INDEX_URL else detail_body()
        responses[request.full_url] = _JsonResponse(request.full_url, body)
        return responses[request.full_url]

    bound = len(index_body().encode())
    assert len(detail_body().encode()) > bound + 1
    result, sent = _probe(tmp_path, monkeypatch, answer, json_book_list_max_response_bytes=bound)
    assert sent == [("no-redirect", INDEX_URL), ("no-redirect", DETAIL_URL)]
    assert result["reason_code"] == "json_book_list_response_bounds"
    # The detail body is read no further than one byte past the declared bound.
    assert responses[DETAIL_URL].offset <= bound + 1


# Review round 3 of #1337 -----------------------------------------------------


def _live(monkeypatch, bodies):
    """Fetch SOURCE as a live run does, with the Web Door's transport, which follows no redirect, answering *bodies*."""
    from autoscout import web_door

    monkeypatch.setattr(json_book_list, "default_pause", lambda seconds: None)
    monkeypatch.setattr(
        web_door,
        "transport",
        lambda request, timeout, handlers=(): _JsonResponse(request.full_url, bodies[request.full_url]),
    )


def test_access_denied_in_a_review_of_the_detail_file_is_no_block_page(tmp_path, monkeypatch):
    import autoscout.source_collectors.agent_fetch as agent
    from autoscout.source_collectors.base import CollectorRunError

    details = json.loads(detail_body())
    details["1"]["text"] = "<p>Access Denied is the title of her last chapter.</p>"
    _live(monkeypatch, {INDEX_URL: index_body(), DETAIL_URL: json.dumps(details)})
    page, _debug = agent.fetch_agent_source_page(tmp_path / "config.json", tmp_path, SOURCE, reference_date=REFERENCE)
    assert [row["title"] for row in validate_bundle(page[EVIDENCE_FIELD], SOURCE)] == [
        "The River Atlas",
        "Small Machines",
        "Kitchen Years",
    ]
    assert "Access Denied" not in json.dumps(page)
    # A block page served in place of the JSON file is still a block page.
    _live(monkeypatch, {INDEX_URL: "<html><title>Access Denied</title></html>", DETAIL_URL: detail_body()})
    with pytest.raises(CollectorRunError) as blocked:
        agent.fetch_agent_source_page(tmp_path / "config.json", tmp_path, SOURCE, reference_date=REFERENCE)
    assert blocked.value.debug_metadata["safe_failure_status"] == "source_blocked"


def _imported(tmp_path, page, entries, *, operation_id="weekly-operation-1", **source_fields):
    """Import an extraction artifact of *page* holding *entries*, as run-mvp does after finalize-codex-run."""
    from autoscout.source_collectors.codex_extraction import CodexExtractionCollector

    capture_path = tmp_path / "capture.json"
    capture_path.write_text(json.dumps(page), encoding="utf-8")
    artifact = {
        "source_name": SOURCE["name"],
        "source_url": PAGE_URL,
        "operation_id": operation_id,
        "capture_sha256": hashlib.sha256(capture_path.read_bytes()).hexdigest(),
        "entries": entries,
    }
    (tmp_path / "extraction.json").write_text(json.dumps(artifact), encoding="utf-8")
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    source = {
        **SOURCE,
        "expected_page_heading": HEADING,
        "extraction_method": "codex-extraction-replay",
        "source_page_fixture_file": "capture.json",
        "extraction_response_file": "extraction.json",
        "codex_artifact_dir": ".",
        **source_fields,
    }
    return CodexExtractionCollector().collect(tmp_path / "config.json", tmp_path / "out", source, "2026-12-06")


def test_a_title_or_author_with_an_entity_is_kept_under_one_normalisation(tmp_path):
    books = [
        (1, "War &amp; Peace:  A History", "Ana Ruiz &amp; Bo Lin", ["nonfiction"]),
        *BOOKS[1:],
    ]
    fetch, _requests = fetcher(index=index_body(books), detail=detail_body(books))
    page = page_data(capture(SOURCE, REFERENCE, fetch, lambda seconds: None), SOURCE)
    entries = extraction_entries(page, SOURCE)
    assert (entries[0]["title"], entries[0]["primary_authors"]) == ("War & Peace: A History", ["Ana Ruiz", "Bo Lin"])
    result = _imported(tmp_path, page, entries)
    assert [mention["title"] for mention in result.mentions] == [
        "War & Peace: A History",
        "Small Machines",
        "Kitchen Years",
    ]
    assert result.mentions[0]["primary_authors"] == ["Ana Ruiz", "Bo Lin"]


def _validated(tmp_path, page, entries):
    """How a new artifact (its diagnostic) and a reused one (the resume check) judge *entries*."""
    from autoscout.codex_recovery import ProductionCodexAdapter
    from autoscout.observed_extraction import validate_extraction_artifact

    capture_path = tmp_path / "capture.json"
    capture_path.write_text(json.dumps(page), encoding="utf-8")
    item = {
        **SOURCE,
        "expected_page_heading": HEADING,
        "source_name": SOURCE["name"],
        "source_url": PAGE_URL,
        "operation_id": "weekly-operation-1",
        "capture_sha256": hashlib.sha256(capture_path.read_bytes()).hexdigest(),
    }
    artifact = tmp_path / "extraction.json"
    envelope = {key: item[key] for key in ("source_name", "source_url", "operation_id", "capture_sha256")}
    artifact.write_text(json.dumps({**envelope, "entries": entries}), encoding="utf-8")
    observation = validate_extraction_artifact(artifact, item, capture_path)
    reused = ProductionCodexAdapter.validate_extraction_artifact(artifact, item, capture_path)
    return observation.valid, observation.diagnostic_class, reused


def test_an_evidence_note_other_than_the_fixed_note_is_refused(tmp_path):
    page = page_data(captured()[0], SOURCE)
    entries = extraction_entries(page, SOURCE)
    assert _validated(tmp_path, page, entries) == (True, None, True)
    with_review = [{**entries[0], "evidence_note": PROSE}, *entries[1:]]
    assert mention_violation(with_review[0], page, SOURCE)
    assert _validated(tmp_path, page, with_review) == (False, "incomplete_extraction", False)


def test_an_imported_weekly_artifact_must_hold_every_book(tmp_path):
    from autoscout.source_collectors.base import CollectorRunError

    page = page_data(captured()[0], SOURCE)
    entries = extraction_entries(page, SOURCE)
    assert len(_imported(tmp_path, page, entries).mentions) == 3
    for partial in (entries[:1], entries[:2], [*entries[:2], entries[0]]):
        with pytest.raises(CollectorRunError) as refused:
            _imported(tmp_path, page, partial)
        assert refused.value.debug_metadata["safe_failure_status"] == "incomplete_extraction"
    # A committed replay fixture keeps representative books ...
    fixture_id = "replay-fixture:example-best-books-2026:0123abcd"
    assert len(_imported(tmp_path, page, entries[:2], operation_id=fixture_id).mentions) == 2
    # ... but only outside a finalize-codex-run import, and each exactly as captured.
    with pytest.raises(CollectorRunError):
        _imported(tmp_path, page, entries[:2], operation_id=fixture_id, artifact_freshness={"binding": "this-run"})
    with pytest.raises(CollectorRunError):
        _imported(tmp_path, page, [entries[0], {**entries[1], "evidence_note": PROSE}], operation_id=fixture_id)
    with pytest.raises(CollectorRunError):
        _imported(tmp_path, page, [entries[0], entries[0]], operation_id=fixture_id)


def test_every_path_that_accepts_an_extraction_asks_the_one_rule(tmp_path, monkeypatch):
    """The live extraction, a new and a reused weekly artifact, an import and a fixture share one rule."""
    from autoscout.source_collectors.agent_backends import live_agent_extraction_response

    page = page_data(captured()[0], SOURCE)
    entries = extraction_entries(page, SOURCE)
    calls = []
    original = json_book_list.artifact_violation

    def counted(*args, **kwargs):
        calls.append(kwargs.get("representative", False))
        return original(*args, **kwargs)

    import dataclasses

    import autoscout.source_collectors.row_families as row_families

    family = dataclasses.replace(row_families.JSON_BOOK_LIST, artifact_violation=counted)
    monkeypatch.setitem(row_families.ROW_FAMILIES, FAMILY, family)
    live_agent_extraction_response(tmp_path / "config.json", SOURCE, page)
    _validated(tmp_path, page, entries)
    _imported(tmp_path, page, entries)
    assert calls == [False, False, False, False]


def _long_list(count=3000):
    books = [
        (key, f"A Considered History of Volume {key}: Notes", f"Author {key} and Writer {key}", ["nonfiction"])
        for key in range(1, count + 1)
    ]
    index = json.dumps([{"id": key, "title": t, "author": a, "tags": tags} for key, t, a, tags in books])
    detail = json.dumps({str(key): {"isbn13": _isbn(f"{key:09d}")} for key, _t, _a, _tags in books})
    return index, detail


@pytest.mark.parametrize("declared_bound", ["largest file", 1_000_000])
def test_a_list_the_probe_accepts_is_never_refused_for_its_capture_size(tmp_path, monkeypatch, declared_bound):
    from autoscout.capture_bounds import CaptureWriteError
    from autoscout.source_collectors.base import capture_live_response

    index, detail = _long_list()
    bound = max(len(index.encode()), len(detail.encode())) if declared_bound == "largest file" else declared_bound
    declaration = {"json_book_list_max_response_bytes": bound, "json_book_list_min_records": 3000}
    bodies = {INDEX_URL: index, DETAIL_URL: detail}
    result, _sent = _probe(
        tmp_path, monkeypatch, lambda request: _JsonResponse(request.full_url, bodies[request.full_url]), **declaration
    )
    source = {**SOURCE, **declaration, "capture_live_response_file": "capture.json"}
    fetch, _requests = fetcher(index=index, detail=detail)
    try:
        page = page_data(capture(source, REFERENCE, fetch, lambda seconds: None), source)
    except JsonBookListError as exc:
        # Refused by name before anything is written, and by the probe the same way.
        assert exc.reason_code == "json_book_list_capture_bounds"
        assert result["reason_code"] == "json_book_list_capture_bounds"
        return
    assert result["reason_code"] == "ok", result
    try:
        capture_live_response(tmp_path / "config.json", tmp_path, source, page)
    except CaptureWriteError as exc:  # pragma: no cover - the failure this test guards against
        pytest.fail(f"the probe accepted a list whose capture cannot be written: {exc}")
    written = (tmp_path / "capture.json").read_bytes()
    assert len(written) > 1_125_000  # over the single-page write limit it was refused under
    assert json.loads(written)[EVIDENCE_FIELD]["index"]["record_count"] == 3000
