"""The Host Policy table: validation, host resolution, the committed configs against it, Stage 0 (#1388)."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from autoscout import host_policy
from autoscout.host_policy import HostPolicyError
from autoscout.host_policy import committed_policy
from autoscout.host_policy import load_policy
from autoscout.host_policy import parse_policy
from autoscout.host_policy import url_host
from autoscout.json_book_list import REQUEST_DELAY_FIELD as JSON_BOOK_LIST_DELAY_FIELD
from autoscout.list_page_run import LIST_PAGE_REQUEST_DELAY_FIELD
from autoscout.operator_notice import failed_run_reason
from autoscout.source_collection import PRECOLLECTED_CAPTURES
from autoscout.source_collectors.base import contract_family
from autoscout.toolchain_preflight import HOST_POLICY_INVALID
from autoscout.weekly_workflow import run_weekly_workflow

ROOT = Path(__file__).resolve().parents[1]
CONFIGS = ROOT / "configs"

ENTRY: dict[str, Any] = {
    "id": "example",
    "hosts": ["www.example.test"],
    "access": "allowed",
    "min_delay_seconds": 2,
    "basis": "the example site's robots file",
}


def _document(*entries: dict[str, Any]) -> dict[str, Any]:
    return {"format_version": 1, "entries": [copy.deepcopy(entry) for entry in entries]}


def _with(**changes: Any) -> dict[str, Any]:
    entry = {**ENTRY, **changes}
    return {key: value for key, value in entry.items() if value is not None}


# ── Validation ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("entry", "field"),
    [
        (_with(basis=None), "basis"),
        (_with(basis="  "), "basis"),
        (_with(owner="someone"), "owner"),
        (_with(access="maybe"), "access"),
        (_with(min_delay_seconds=-1), "min_delay_seconds"),
        (_with(min_delay_seconds="10"), "min_delay_seconds"),
        (_with(min_delay_seconds=True), "min_delay_seconds"),
        (_with(min_delay_seconds=None), "min_delay_seconds"),
        (_with(hosts=None), "hosts"),
        (_with(hosts=[]), "hosts"),
        (_with(hosts=["https://www.example.test/"]), "hosts"),
        (_with(labels=["amazon.com"]), "labels"),
        (_with(access="refused", allowed_paths=["/"]), "allowed_paths"),
        (_with(allowed_paths=["/books/("]), "allowed_paths"),
        (_with(allowed_paths=[]), "allowed_paths"),
        (_with(cap={"requests": 0, "window_seconds": 60}), "cap.requests"),
        (_with(cap={"requests": 4}), "cap"),
        (_with(cap={"requests": 4, "window_seconds": 0}), "cap.window_seconds"),
        (_with(run_server_only="yes"), "run_server_only"),
        (_with(robots={"read_on": "yesterday", "says": "Crawl-delay: 10"}), "robots.read_on"),
        (_with(robots={"read_on": "2026-11-19"}), "robots"),
    ],
)
def test_an_entry_that_does_not_validate_is_named_with_its_field(entry: dict[str, Any], field: str) -> None:
    with pytest.raises(HostPolicyError) as invalid:
        parse_policy(_document(entry))

    assert "'example'" in str(invalid.value) and field in str(invalid.value)


@pytest.mark.parametrize("entry_id", ["Example", "has space", "", 7, "x" * 41])
def test_an_entry_id_must_be_short_kebab_case(entry_id: Any) -> None:
    with pytest.raises(HostPolicyError, match="id"):
        parse_policy(_document(_with(id=entry_id)))


@pytest.mark.parametrize(
    ("second", "claim"),
    [
        (_with(id="other"), "www.example.test"),
        (_with(id="example"), "example"),
        (_with(id="other", hosts=None, domains=["example.test"]), None),
    ],
)
def test_two_entries_that_claim_the_same_id_or_host_fail(second: dict[str, Any], claim: str | None) -> None:
    first = _with(domains=["example.test"]) if claim is None else ENTRY
    with pytest.raises(HostPolicyError) as overlap:
        parse_policy(_document(first, second))

    assert "already claimed" in str(overlap.value)


def test_two_entries_that_claim_the_same_label_fail() -> None:
    with pytest.raises(HostPolicyError, match="already claimed"):
        parse_policy(_document(_with(hosts=None, labels=["shop"]), _with(id="other", hosts=None, labels=["shop"])))


@pytest.mark.parametrize(
    "document",
    [[], {"entries": [ENTRY]}, {"format_version": 1, "entries": []}, {"format_version": 1, "entries": [ENTRY], "x": 1}],
)
def test_a_document_without_its_shape_fails(document: Any) -> None:
    with pytest.raises(HostPolicyError):
        parse_policy(document)


def test_a_missing_or_unreadable_file_fails_by_name(tmp_path: Path) -> None:
    with pytest.raises(HostPolicyError, match="host-policy.json is missing"):
        load_policy(tmp_path / "host-policy.json")
    (tmp_path / "broken.json").write_text("{", encoding="utf-8")
    with pytest.raises(HostPolicyError, match="broken.json cannot be read"):
        load_policy(tmp_path / "broken.json")


def test_a_key_given_twice_in_the_file_fails(tmp_path: Path) -> None:
    policy_file = tmp_path / "host-policy.json"
    entry = json.dumps(_with(access="refused"))[:-1] + ', "access": "allowed"}'
    policy_file.write_text('{"format_version": 1, "entries": [' + entry + "]}", encoding="utf-8")

    with pytest.raises(HostPolicyError, match="'access' twice"):
        load_policy(policy_file)


@pytest.mark.parametrize("field", ["cap", "robots", "allowed_paths", "run_server_only", "labels"])
def test_an_explicit_null_fails(field: str) -> None:
    with pytest.raises(HostPolicyError, match=f"{field} must not be null"):
        parse_policy(_document({**ENTRY, field: None}))


@pytest.mark.parametrize(("host", "entry_id"), [("www.shop.test", "test-label"), ("test.shop.example", "shop-label")])
def test_the_label_nearest_the_right_end_wins(host: str, entry_id: str) -> None:
    policy = parse_policy(
        _document(
            _with(id="shop-label", hosts=None, labels=["shop"]), _with(id="test-label", hosts=None, labels=["test"])
        )
    )

    entry = policy.entry_for_host(host)

    assert entry is not None and entry.id == entry_id


# ── Resolution ───────────────────────────────────────────────────────────


def _resolving_policy() -> host_policy.HostPolicy:
    return parse_policy(
        _document(
            _with(id="exact", hosts=["shop.books.example.test"]),
            _with(id="short-domain", hosts=None, domains=["example.test"]),
            _with(id="long-domain", hosts=None, domains=["books.example.test"]),
            _with(id="label", hosts=None, labels=["shop"]),
        )
    )


@pytest.mark.parametrize(
    ("url", "entry_id"),
    [
        ("https://shop.books.example.test/x", "exact"),
        ("https://SHOP.Books.Example.Test.:8443/x", "exact"),
        ("https://www.books.example.test/x", "long-domain"),
        ("https://books.example.test/x", "long-domain"),
        ("https://shop.example.test/x", "short-domain"),
        ("https://www.shop.co.test/x", "label"),
        ("https://shop.test/x", "label"),
        ("https://shopping.test/x", None),
        ("https://notexample.test/x", None),
        ("http://127.0.0.1/x", None),
    ],
)
def test_a_host_resolves_to_its_exact_entry_then_the_longest_domain_then_a_label(
    url: str, entry_id: str | None
) -> None:
    entry = _resolving_policy().entry_for_url(url)

    assert (entry.id if entry is not None else None) == entry_id


def test_the_committed_table_holds_the_run_server_only_flags_and_the_amazon_cap() -> None:
    amazon = committed_policy().entry_for_url("https://www.amazon.com/")
    reader = committed_policy().entry_for_url("https://reader.publishersweekly.com/")

    assert amazon is not None and amazon.run_server_only and amazon.cap is not None
    assert reader is not None and reader.run_server_only
    assert committed_policy().entry_for_url("https://www.publishersweekly.com/pw/nielsen/top100.html") is None


# ── The committed source configs against the table ───────────────────────

# The delay fields a source declares for the requests it sends.
DELAY_FIELDS = ("kirkus_request_delay_seconds", LIST_PAGE_REQUEST_DELAY_FIELD, JSON_BOOK_LIST_DELAY_FIELD)
_REGEX_METACHARACTERS = re.compile(r"[\[\](){}?*+^$|]")


def _fetches_its_urls(source: dict[str, Any]) -> bool:
    """Whether a capture of *source* requests its URLs."""
    if source.get("active") is False:
        return False  # an inactive source is never collected
    if contract_family(source) in PRECOLLECTED_CAPTURES:
        return False  # read from its pass's own result (mail), never from its website (#945)
    if source.get("extraction_method") == "recorded" or any(key.startswith("recorded_mentions_file") for key in source):
        return False  # its mentions are recorded in a file; nothing is fetched
    return not source.get("source_page_fixture_file")  # its page is a committed fixture


def _fixed_part(value: str, key: str) -> tuple[str, bool]:
    """The part of a configured URL that is fixed, and whether that is the whole URL.

    A ``*_pattern`` is a regular expression: its escapes are undone and it is
    cut at its first metacharacter. A template is cut at its first ``{``.
    """
    if key.endswith("_pattern"):
        unescaped = re.sub(r"\\(.)", r"\1", value)
        cut = _REGEX_METACHARACTERS.search(unescaped, len("https://"))
        return (unescaped[: cut.start()], False) if cut else (unescaped, False)
    if "{" in value:
        return value[: value.index("{")], False
    return value, True


def _configured_urls(value: Any, key: str = "") -> Iterator[tuple[str, bool]]:
    """Every URL *value* configures, at any depth, with whether it is whole (not a template's fixed part)."""
    if isinstance(value, dict):
        for child_key, child in value.items():
            if not str(child_key).startswith("fixture"):  # fixture rows are test data, never fetched
                yield from _configured_urls(child, str(child_key))
    elif isinstance(value, list):
        for child in value:
            yield from _configured_urls(child, key)
    elif isinstance(value, str) and value.startswith(("http://", "https://")):
        yield _fixed_part(value, key)


def _fetching_sources(document: Any) -> Iterator[tuple[str, list[tuple[str, bool]], dict[str, float]]]:
    """Every (source, configured URLs, declared delays) a config would request."""
    if not isinstance(document, dict):
        return
    for source in document.get("sources") or []:
        if isinstance(source, dict) and _fetches_its_urls(source):
            delays = {field: source[field] for field in DELAY_FIELDS if isinstance(source.get(field), int | float)}
            yield str(source.get("name")), list(_configured_urls(source)), delays
    for check in document.get("russian_edition_checks") or []:
        if isinstance(check, dict) and not any(key.startswith(("fixture", "recorded")) for key in check):
            yield str(check.get("name") or check.get("retailer")), list(_configured_urls(check)), {}
    marketplaces = document.get("marketplaces")
    if isinstance(marketplaces, dict) and isinstance(document.get("pause_seconds"), int | float):
        yield "Amazon list pass", list(_configured_urls(marketplaces)), {"pause_seconds": document["pause_seconds"]}


def host_policy_problems(config_name: str, document: Any, policy: host_policy.HostPolicy) -> list[str]:
    """Every way the sources of one config break the Host Policy, each naming the source and the entry."""
    problems = []
    for name, urls, delays in _fetching_sources(document):
        for url, whole in urls:
            entry = policy.entry_for_url(url)
            if entry is None:
                continue
            if entry.refused:
                problems.append(f"{config_name}: {name} fetches {url_host(url)}, refused by entry {entry.id!r}")
            elif whole and not entry.allows_path(urlsplit(url).path):
                problems.append(f"{config_name}: {name} fetches {url}, a path entry {entry.id!r} does not allow")
            problems.extend(
                f"{config_name}: {name} declares {field} {delay}, below entry {entry.id!r}'s "
                f"min_delay_seconds {entry.min_delay_seconds:g}"
                for field, delay in delays.items()
                if delay < entry.min_delay_seconds
            )
    return list(dict.fromkeys(problems))


def _committed_configs() -> Iterator[tuple[str, Any]]:
    for path in sorted(CONFIGS.glob("*.json")):
        yield path.name, json.loads(path.read_text(encoding="utf-8"))


def test_the_configs_hold_sources_to_check() -> None:
    names = {name for _config, document in _committed_configs() for name, _urls, _delays in _fetching_sources(document)}
    urls = {
        url
        for _config, document in _committed_configs()
        for _name, found, _d in _fetching_sources(document)
        for url, _whole in found
    }

    assert {"Kirkus Best Nonfiction 2026", "NPR Books We Love 2026", "Amazon list pass"} <= names
    assert "https://www.kirkusreviews.com/best-of/" in urls  # a template's fixed part, nested in annual_edition
    assert "https://www.yes24.com/product/goods/" in urls  # a ranking_detail_url_pattern's fixed part


def test_no_committed_source_fetches_a_refused_host_or_declares_less_than_its_entrys_delay() -> None:
    problems = [
        problem
        for config, document in _committed_configs()
        for problem in host_policy_problems(config, document, committed_policy())
    ]

    assert not problems, "Source configs that break the Host Policy:\n" + "\n".join(problems)


def test_the_checker_names_the_source_and_the_entry_it_breaks() -> None:
    document = {
        "sources": [
            {
                "name": "Nested NPR",
                "url": "https://example.test/",
                "annual_edition": {"next_edition_url": "https://www.npr.org/{year}/books"},
            },
            {"name": "Listed Aladin", "url": "https://example.test/", "evidence_urls": ["https://www.aladin.co.kr/x"]},
            {
                "name": "Pattern PM",
                "url": "https://example.test/",
                "ranking_detail_url_pattern": "https://www\\.publishersmarketplace\\.com/deal/[0-9]+",
            },
            {"name": "Hasty Kirkus", "url": "https://www.kirkusreviews.com/x", "list_page_request_delay_seconds": 2},
            {"name": "Search Portal", "url": "https://www.todostuslibros.com/busquedas"},
            {"name": "Retired NPR", "url": "https://www.npr.org/", "active": False},
            {
                "name": "Mail PM",
                "url": "https://www.publishersmarketplace.com/deals/",
                "contract_family": "pm-deal-email",
            },
            {"name": "Recorded NPR", "url": "https://www.npr.org/", "extraction_method": "recorded"},
            {"name": "Fixture NPR", "url": "https://www.npr.org/", "source_page_fixture_file": "x.json"},
        ]
    }

    problems = host_policy_problems("synthetic.json", document, committed_policy())

    assert len(problems) == 5
    for source, entry in [
        ("Nested NPR", "npr-www"),
        ("Listed Aladin", "aladin"),
        ("Pattern PM", "publishers-marketplace"),
        ("Hasty Kirkus", "kirkus"),
        ("Search Portal", "todostuslibros"),
    ]:
        assert any(source in problem and repr(entry) in problem for problem in problems), (source, problems)


# ── Stage 0 ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("broken", ["missing", "not-json", "no-basis"])
def test_a_host_policy_that_does_not_validate_stops_the_run_at_stage_zero(
    broken: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_issue_541_stage_zero_preflight import _healthy_codex_probe
    from tests.test_issue_541_stage_zero_preflight import _healthy_discovery_probe
    from tests.test_issue_541_stage_zero_preflight import _write_capture_fixture
    from tests.test_issue_541_stage_zero_preflight import _write_codex_fixture_config
    from tests.test_issue_541_stage_zero_preflight import deterministic_adapters

    policy_file = tmp_path / "host-policy.json"
    if broken == "not-json":
        policy_file.write_text("{", encoding="utf-8")
    elif broken == "no-basis":
        policy_file.write_text(json.dumps(_document(_with(basis=None))), encoding="utf-8")
    monkeypatch.setattr(host_policy, "POLICY_PATH", policy_file)
    config = _write_codex_fixture_config(tmp_path)
    output = tmp_path / "run"
    output.mkdir()
    _write_capture_fixture(tmp_path)
    codex_probes: list[str] = []
    captures: list[str] = []

    def codex_probe() -> dict[str, Any]:
        codex_probes.append("probed")
        return _healthy_codex_probe()

    adapters = deterministic_adapters()
    adapters.stage_zero_codex_probe = codex_probe
    adapters.stage_zero_discovery_probe = _healthy_discovery_probe
    adapters.capture.prepare = lambda *_args, **_kw: captures.append("called")  # type: ignore[method-assign]

    result = run_weekly_workflow(config, output, adapters=adapters)

    preflight = result.run_summary["toolchain_preflight"]
    assert result.failed_stage == "toolchain-preflight"
    assert preflight["overall_status"] == "fail"
    assert preflight["host_policy"]["reason_code"] == HOST_POLICY_INVALID
    assert failed_run_reason(result) == HOST_POLICY_INVALID
    assert codex_probes == [] and captures == []
    assert json.loads((output / "run-summary.json").read_text(encoding="utf-8"))["toolchain_preflight"] == preflight
    logged = [entry for entry in result.log if entry.get("stage") == "toolchain-preflight"]
    assert logged and logged[0]["detail"]["host_policy"]["reason_code"] == HOST_POLICY_INVALID
    assert str(tmp_path) not in json.dumps(preflight)


def test_the_doctor_refuses_a_resume_on_the_host_policy_stage_zero_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The doctor must not offer a resume that Stage 0 would stop on a broken Host Policy."""
    from autoscout.doctor import DiagnosisClass
    from autoscout.doctor import diagnose
    from tests.test_issue_1245_doctor_codex_gate import NO_CODEX
    from tests.test_issue_1245_doctor_codex_gate import _interrupted
    from tests.test_issue_1245_doctor_codex_gate import _never
    from tests.test_issue_1245_doctor_codex_gate import _pin_file
    from tests.test_issue_1245_doctor_codex_gate import _seams

    config, output = _interrupted(tmp_path)
    healthy = diagnose(config, output, seams=_seams(_pin_file(tmp_path, NO_CODEX), codex_probe=_never))
    monkeypatch.setattr(host_policy, "POLICY_PATH", tmp_path / "missing.json")

    report = diagnose(config, output, seams=_seams(_pin_file(tmp_path, NO_CODEX), codex_probe=_never))

    assert healthy.diagnosis is DiagnosisClass.RESUMABLE_OPERATION
    assert report.diagnosis is DiagnosisClass.TOOL_INCOMPATIBLE
    assert report.facts["error"] == HOST_POLICY_INVALID
    assert str(tmp_path) not in json.dumps(report.facts, default=str)
