"""A PM deals email that cannot be read is read again on later passes (Issue #1227)."""

from __future__ import annotations

import imaplib
import json
from datetime import timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest

from autoscout.doctor import pm_status_line
from autoscout.pm_deal_email import REJECT_NO_PLAIN_TEXT
from autoscout.pm_deal_email import REJECT_UNREADABLE_TEXT
from autoscout.pm_mailbox import PmMailboxError
from autoscout.pm_mailbox import PmSource
from autoscout.pm_precollection import REASON_NO_DEALS_PARSED
from autoscout.pm_precollection import STOP_MAX_MESSAGES
from autoscout.pm_precollection import STOP_RETRY_FETCH
from autoscout.pm_precollection import STOP_TIME_BUDGET
from autoscout.pm_precollection import last_pass_status
from autoscout.pm_precollection import run_pass
from autoscout.pm_precollection import weekly_outcome
from autoscout.pm_precollection import weekly_source_problem
from tests.pm_deal_fixtures import DAILY_DEALS_SUBJECT
from tests.pm_deal_fixtures import LUNCH_SUBJECT
from tests.pm_deal_fixtures import deal_text
from tests.pm_deal_fixtures import message
from tests.test_issue_946_weekly_pm_pass import SOURCE_NAME
from tests.test_issue_946_weekly_pm_pass import _stage
from tests.test_issue_946_weekly_pm_pass import _weekly_config
from tests.test_pm_precollection import CREDENTIALS
from tests.test_pm_precollection import NOW
from tests.test_pm_precollection import FakeMailbox
from tests.test_pm_precollection import _config
from tests.test_pm_precollection import _read

# A deals email that decodes but carries no deal.
NO_DEAL_TEXT = "Here are the most recent deals.\n\n**Manage Your Information**\n"


def _good(uid: int) -> bytes:
    return message(deal_text(f"THE BOOK NUMBER {uid}"), message_id=f"<deal-{uid}@example.com>")


def _undecodable(uid: int) -> bytes:
    broken = _good(uid).replace(b'charset="utf-8"', b'charset="x-no-such-charset"')
    assert broken != _good(uid)
    return broken


def _html_only(uid: int) -> bytes:
    mail = EmailMessage()
    mail["From"] = "Publishers Lunch <daily@publisherslunch.com>"
    mail["Subject"] = DAILY_DEALS_SUBJECT
    mail["Message-ID"] = f"<deal-{uid}@example.com>"
    mail.set_content("<html><body><p>Synthetic HTML only.</p></body></html>", subtype="html")
    return mail.as_bytes()


def _pass(
    tmp_path: Path, mailbox: FakeMailbox, *, now: Any = NOW, allowance: Any = None, **config: Any
) -> dict[str, Any]:
    def opener(source: PmSource, user: str, password: str) -> FakeMailbox:
        return mailbox

    return run_pass(
        _config(tmp_path, **config),
        now=now,
        opener=opener,
        environ=CREDENTIALS,
        key_file=tmp_path / "missing.env",
        allowance=allowance,
    )


def _awaiting(tmp_path: Path) -> list[dict[str, Any]]:
    return _read(tmp_path, "watermark.json").get("awaiting_retry", [])


def _three_with_the_middle_unreadable(tmp_path: Path) -> tuple[FakeMailbox, dict[str, Any]]:
    mailbox = FakeMailbox()
    mailbox.add(1, _good(1), subject=DAILY_DEALS_SUBJECT)
    mailbox.add(2, _undecodable(2), subject=DAILY_DEALS_SUBJECT)
    mailbox.add(3, _good(3), subject=DAILY_DEALS_SUBJECT)
    return mailbox, _pass(tmp_path, mailbox)


def _make_readable(mailbox: FakeMailbox, uid: int) -> None:
    sender, subject, sent, _ = mailbox.messages[uid]
    mailbox.messages[uid] = (sender, subject, sent, _good(uid))


def test_an_unreadable_email_among_readable_ones_is_retried_and_its_deals_collected_once(tmp_path: Path) -> None:
    mailbox, first = _three_with_the_middle_unreadable(tmp_path)

    assert first["status"] == "collected"
    assert first["deals_new"] == 2
    assert first["messages_unreadable"] == {REJECT_UNREADABLE_TEXT: 1}
    assert first["messages_awaiting_retry"] == 1
    watermark = _read(tmp_path, "watermark.json")
    assert watermark["last_uid"] == 3
    assert [
        (entry["uid"], entry["reason_code"], entry["newsletter_kind"]) for entry in watermark["awaiting_retry"]
    ] == [(2, REJECT_UNREADABLE_TEXT, "daily_deals")]

    _make_readable(mailbox, 2)
    mailbox.fetched.clear()
    second = _pass(tmp_path, mailbox)

    assert mailbox.fetched == [2]
    assert second["status"] == "collected"
    assert (second["messages_retried"], second["messages_recovered"], second["messages_awaiting_retry"]) == (1, 1, 0)
    assert second["deals_new"] == 1
    assert second["deals_in_result"] == 3
    assert "awaiting_retry" not in _read(tmp_path, "watermark.json")
    assert _read(tmp_path, "watermark.json")["last_uid"] == 3
    result = _read(tmp_path, "collection.json")
    assert sorted(entry["message_id"] for entry in result["messages"]) == [
        "<deal-1@example.com>",
        "<deal-2@example.com>",
        "<deal-3@example.com>",
    ]

    third = _pass(tmp_path, mailbox)

    assert third["messages_read"] == 0
    assert third["deals_new"] == 0
    assert third["deals_in_result"] == 3


def test_an_email_still_unreadable_stays_and_a_pass_of_only_that_retry_is_collected(tmp_path: Path) -> None:
    mailbox, _ = _three_with_the_middle_unreadable(tmp_path)
    before = _awaiting(tmp_path)
    sender, subject, sent, _ = mailbox.messages[2]
    mailbox.messages[2] = (sender, subject, sent, _html_only(2))

    second = _pass(tmp_path, mailbox)

    assert second["status"] == "collected"
    assert (second["messages_retried"], second["messages_recovered"], second["messages_awaiting_retry"]) == (1, 0, 1)
    assert second["deals_in_result"] == 2
    after = _awaiting(tmp_path)
    # The reason is the latest one; the email keeps its date.
    assert after == [{**before[0], "reason_code": REJECT_NO_PLAIN_TEXT}]
    assert _read(tmp_path, "attempt.json")["status"] == "collected"


def test_a_pass_cut_short_by_the_message_limit_keeps_the_retry_it_did_not_reach(tmp_path: Path) -> None:
    mailbox = FakeMailbox()
    mailbox.add(1, _good(1), subject=DAILY_DEALS_SUBJECT)
    mailbox.add(2, _undecodable(2), subject=DAILY_DEALS_SUBJECT)
    mailbox.add(3, _good(3), subject=DAILY_DEALS_SUBJECT)
    mailbox.add(4, _undecodable(4), subject=DAILY_DEALS_SUBJECT)
    _pass(tmp_path, mailbox)
    before = _awaiting(tmp_path)
    assert [entry["uid"] for entry in before] == [2, 4]
    _make_readable(mailbox, 4)
    mailbox.add(5, _good(5), subject=DAILY_DEALS_SUBJECT)
    mailbox.fetched.clear()

    cut = _pass(tmp_path, mailbox, max_messages_per_pass=2)

    # The new email first, then the retries in UID order, until the limit.
    assert mailbox.fetched == [5, 2]
    assert cut["status"] == "partial"
    assert cut["stop_reason"] == STOP_MAX_MESSAGES
    assert _awaiting(tmp_path) == before
    assert _read(tmp_path, "watermark.json")["last_uid"] == 5

    mailbox.fetched.clear()
    _pass(tmp_path, mailbox)

    assert mailbox.fetched == [2, 4]
    assert [entry["uid"] for entry in _awaiting(tmp_path)] == [2]
    assert _read(tmp_path, "watermark.json")["last_uid"] == 5


def test_a_pass_cut_short_by_its_time_allowance_keeps_every_retry(tmp_path: Path) -> None:
    mailbox, _ = _three_with_the_middle_unreadable(tmp_path)
    before = _read(tmp_path, "watermark.json")
    _make_readable(mailbox, 2)
    mailbox.add(4, _good(4), subject=DAILY_DEALS_SUBJECT)
    mailbox.fetched.clear()

    cut = _pass(tmp_path, mailbox, allowance=lambda: 0.0)

    assert mailbox.fetched == []
    assert cut["status"] == "partial"
    assert cut["stop_reason"] == STOP_TIME_BUDGET
    assert cut["messages_awaiting_retry"] == 1
    assert _read(tmp_path, "watermark.json") == before

    _pass(tmp_path, mailbox)

    assert mailbox.fetched == [4, 2]
    assert _awaiting(tmp_path) == []


def test_new_emails_are_read_before_retries_that_fill_the_message_limit(tmp_path: Path) -> None:
    mailbox = FakeMailbox()
    mailbox.add(1, _good(1), subject=DAILY_DEALS_SUBJECT)
    for uid in range(2, 32):
        mailbox.add(uid, _undecodable(uid), subject=DAILY_DEALS_SUBJECT)
    _pass(tmp_path, mailbox, max_messages_per_pass=31)
    assert len(_awaiting(tmp_path)) == 30
    mailbox.add(40, _good(40), subject=DAILY_DEALS_SUBJECT)
    mailbox.add(41, _good(41), subject=DAILY_DEALS_SUBJECT)
    mailbox.fetched.clear()

    summary = _pass(tmp_path, mailbox, max_messages_per_pass=30)

    assert mailbox.fetched[:2] == [40, 41]
    assert summary["deals_new"] == 2
    assert summary["status"] == "partial"
    assert summary["messages_retried"] == 28
    assert len(_awaiting(tmp_path)) == 30
    assert _read(tmp_path, "watermark.json")["last_uid"] == 41


def test_a_new_email_not_reached_is_read_on_the_next_pass(tmp_path: Path) -> None:
    mailbox, _ = _three_with_the_middle_unreadable(tmp_path)
    mailbox.add(4, _good(4), subject=DAILY_DEALS_SUBJECT)
    mailbox.add(5, _good(5), subject=DAILY_DEALS_SUBJECT)
    mailbox.fetched.clear()

    _pass(tmp_path, mailbox, max_messages_per_pass=1)

    assert mailbox.fetched == [4]
    assert _read(tmp_path, "watermark.json")["last_uid"] == 4
    mailbox.fetched.clear()
    _pass(tmp_path, mailbox)
    assert mailbox.fetched == [5, 2]


def test_reading_a_retry_never_moves_the_watermark_backwards(tmp_path: Path) -> None:
    mailbox = FakeMailbox()
    mailbox.add(1, _good(1), subject=DAILY_DEALS_SUBJECT)
    mailbox.add(2, _undecodable(2), subject=DAILY_DEALS_SUBJECT)
    mailbox.add(3, _good(3), subject=DAILY_DEALS_SUBJECT)
    mailbox.add(4, message(subject=LUNCH_SUBJECT), subject=LUNCH_SUBJECT)
    _pass(tmp_path, mailbox)
    assert _read(tmp_path, "watermark.json")["last_uid"] == 4

    still = _pass(tmp_path, mailbox)

    assert still["messages_retried"] == 1
    assert _read(tmp_path, "watermark.json")["last_uid"] == 4

    mailbox.add(5, message(subject=LUNCH_SUBJECT), subject=LUNCH_SUBJECT)
    with_a_skipped_one = _pass(tmp_path, mailbox)

    assert with_a_skipped_one["messages_skipped_by_rule"] == 1
    assert _read(tmp_path, "watermark.json")["last_uid"] == 5

    _make_readable(mailbox, 2)
    recovered = _pass(tmp_path, mailbox)

    assert recovered["messages_recovered"] == 1
    assert _read(tmp_path, "watermark.json") == {"uidvalidity": 7, "last_uid": 5}


def test_a_renumbered_folder_empties_the_retry_list(tmp_path: Path) -> None:
    _, _ = _three_with_the_middle_unreadable(tmp_path)
    assert [entry["uid"] for entry in _awaiting(tmp_path)] == [2]
    # The server renumbered the folder: UID 2 now names a readable email, the unreadable one is UID 5.
    renumbered = FakeMailbox(uidvalidity=8)
    renumbered.add(2, _good(1), subject=DAILY_DEALS_SUBJECT)
    renumbered.add(3, _good(3), subject=DAILY_DEALS_SUBJECT)
    renumbered.add(5, _undecodable(2), subject=DAILY_DEALS_SUBJECT)

    summary = _pass(tmp_path, renumbered)

    assert (summary["messages_retried"], summary["messages_recovered"]) == (0, 0)
    assert summary["deals_new"] == 0
    assert [entry["uid"] for entry in _awaiting(tmp_path)] == [5]
    assert _read(tmp_path, "watermark.json")["uidvalidity"] == 8


def test_an_entry_that_passed_the_maximum_age_is_given_up(tmp_path: Path) -> None:
    mailbox, _ = _three_with_the_middle_unreadable(tmp_path)
    del mailbox.messages[2]

    summary = _pass(tmp_path, mailbox, now=NOW + timedelta(days=20))

    assert summary["messages_given_up"] == {REJECT_UNREADABLE_TEXT: 1}
    assert summary["messages_awaiting_retry"] == 0
    assert "awaiting_retry" not in _read(tmp_path, "watermark.json")


def test_an_entry_the_search_returns_but_past_the_maximum_age_is_given_up(tmp_path: Path) -> None:
    _, _ = _three_with_the_middle_unreadable(tmp_path)
    mailbox = FakeMailbox()
    mailbox.add(2, _undecodable(2), subject=DAILY_DEALS_SUBJECT)

    summary = _pass(tmp_path, mailbox, now=NOW + timedelta(days=20))

    assert mailbox.fetched == []
    assert summary["messages_given_up"] == {REJECT_UNREADABLE_TEXT: 1}
    assert _awaiting(tmp_path) == []


def test_an_entry_the_search_stops_returning_while_young_is_given_up_too(tmp_path: Path) -> None:
    mailbox, _ = _three_with_the_middle_unreadable(tmp_path)
    del mailbox.messages[2]

    summary = _pass(tmp_path, mailbox)

    assert summary["messages_given_up"] == {REJECT_UNREADABLE_TEXT: 1}
    assert summary["messages_awaiting_retry"] == 0
    assert _awaiting(tmp_path) == []


class _RetryFetchFails(FakeMailbox):
    """A folder whose listed UIDs fail to fetch with the given error."""

    def __init__(self, failing: dict[int, BaseException]) -> None:
        super().__init__()
        self.failing = failing

    def fetch(self, uid: int) -> bytes:
        if uid in self.failing:
            raise self.failing[uid]
        return super().fetch(uid)


@pytest.mark.parametrize(
    "error",
    [TimeoutError(), OSError("reset"), imaplib.IMAP4.error("bye"), PmMailboxError("pm_imap_error", "no body")],
)
def test_a_failed_retry_fetch_keeps_the_new_emails_read_before_it(tmp_path: Path, error: BaseException) -> None:
    mailbox, _ = _three_with_the_middle_unreadable(tmp_path)
    before = _awaiting(tmp_path)
    failing = _RetryFetchFails({2: error})
    failing.messages = dict(mailbox.messages)
    failing.add(4, _good(4), subject=DAILY_DEALS_SUBJECT)
    failing.add(5, _good(5), subject=DAILY_DEALS_SUBJECT)

    summary = _pass(tmp_path, failing)

    assert failing.fetched == [4, 5]
    assert failing.closed == 1
    assert summary["status"] == "partial"
    assert summary["stop_reason"] == STOP_RETRY_FETCH
    assert summary["deals_new"] == 2
    assert _awaiting(tmp_path) == before
    assert _read(tmp_path, "watermark.json")["last_uid"] == 5
    problem = weekly_source_problem(summary, SOURCE_NAME)
    assert problem is not None and STOP_RETRY_FETCH in problem["reason"]


def test_a_failed_fetch_of_a_new_email_still_fails_the_pass(tmp_path: Path) -> None:
    mailbox, _ = _three_with_the_middle_unreadable(tmp_path)
    watermark = _read(tmp_path, "watermark.json")
    failing = _RetryFetchFails({4: TimeoutError()})
    failing.messages = dict(mailbox.messages)
    failing.add(4, _good(4), subject=DAILY_DEALS_SUBJECT)

    with pytest.raises(PmMailboxError):
        _pass(tmp_path, failing)

    assert failing.closed == 1
    assert _read(tmp_path, "watermark.json") == watermark


def test_the_weekly_outcome_counts_new_emails_and_recovered_deals(tmp_path: Path) -> None:
    mailbox, _ = _three_with_the_middle_unreadable(tmp_path)

    only_a_failing_retry = _pass(tmp_path, mailbox)
    assert only_a_failing_retry["messages_read"] == 1
    assert only_a_failing_retry["messages_new"] == 0
    assert weekly_outcome(only_a_failing_retry) == "no_new_messages"

    mailbox.add(4, _good(1), subject=DAILY_DEALS_SUBJECT)
    a_new_email_with_known_deals = _pass(tmp_path, mailbox)
    assert a_new_email_with_known_deals["messages_new"] == 1
    assert weekly_outcome(a_new_email_with_known_deals) == "no_new_deals"

    _make_readable(mailbox, 2)
    only_a_recovered_retry = _pass(tmp_path, mailbox)
    assert only_a_recovered_retry["messages_new"] == 0
    assert weekly_outcome(only_a_recovered_retry) == "new_deals"


def test_new_emails_that_all_fail_are_still_pm_no_deals_parsed_and_write_nothing(tmp_path: Path) -> None:
    mailbox, _ = _three_with_the_middle_unreadable(tmp_path)
    watermark = _read(tmp_path, "watermark.json")
    result = _read(tmp_path, "collection.json")
    mailbox.add(4, _undecodable(4), subject=DAILY_DEALS_SUBJECT)
    mailbox.add(5, _html_only(5), subject=DAILY_DEALS_SUBJECT)

    with pytest.raises(PmMailboxError) as raised:
        _pass(tmp_path, mailbox)

    assert raised.value.reason_code == REASON_NO_DEALS_PARSED
    assert _read(tmp_path, "watermark.json") == watermark
    assert _read(tmp_path, "collection.json") == result


def test_a_recovered_retry_does_not_hide_new_emails_with_no_deal(tmp_path: Path) -> None:
    mailbox, _ = _three_with_the_middle_unreadable(tmp_path)
    watermark = _read(tmp_path, "watermark.json")
    result = _read(tmp_path, "collection.json")
    _make_readable(mailbox, 2)
    mailbox.add(4, message(NO_DEAL_TEXT, message_id="<empty-4@example.com>"), subject=DAILY_DEALS_SUBJECT)

    with pytest.raises(PmMailboxError) as raised:
        _pass(tmp_path, mailbox)

    assert raised.value.reason_code == REASON_NO_DEALS_PARSED
    assert _read(tmp_path, "watermark.json") == watermark
    assert [entry["uid"] for entry in _awaiting(tmp_path)] == [2]
    assert _read(tmp_path, "collection.json") == result


def test_a_retry_that_decodes_with_no_deal_leaves_the_list(tmp_path: Path) -> None:
    mailbox, _ = _three_with_the_middle_unreadable(tmp_path)
    sender, subject, sent, _ = mailbox.messages[2]
    mailbox.messages[2] = (sender, subject, sent, message(NO_DEAL_TEXT, message_id="<empty-2@example.com>"))

    summary = _pass(tmp_path, mailbox)

    assert summary["status"] == "collected"
    assert (summary["messages_retried"], summary["messages_recovered"]) == (1, 1)
    assert summary["deals_parsed"] == 0
    assert _awaiting(tmp_path) == []


def test_a_first_pass_whose_emails_all_fail_writes_nothing(tmp_path: Path) -> None:
    mailbox = FakeMailbox()
    mailbox.add(1, _undecodable(1), subject=DAILY_DEALS_SUBJECT)

    with pytest.raises(PmMailboxError) as raised:
        _pass(tmp_path, mailbox)

    assert raised.value.reason_code == REASON_NO_DEALS_PARSED
    assert not (tmp_path / "data" / "pm" / "watermark.json").exists()
    assert not (tmp_path / "data" / "pm" / "collection.json").exists()


@pytest.mark.parametrize("stored", [None, "not a list", [{"uid": "2"}, 7]])
def test_a_watermark_without_a_valid_retry_list_reads_as_an_empty_one(tmp_path: Path, stored: Any) -> None:
    mailbox = FakeMailbox()
    mailbox.add(1, _good(1), subject=DAILY_DEALS_SUBJECT)
    _pass(tmp_path, mailbox)
    watermark: dict[str, Any] = {"uidvalidity": 7, "last_uid": 1}
    if stored is not None:
        watermark["awaiting_retry"] = stored
    (tmp_path / "data" / "pm" / "watermark.json").write_text(json.dumps(watermark), encoding="utf-8")
    mailbox.add(2, _good(2), subject=DAILY_DEALS_SUBJECT)
    mailbox.fetched.clear()

    summary = _pass(tmp_path, mailbox)

    assert mailbox.fetched == [2]
    assert summary["messages_retried"] == 0
    assert _read(tmp_path, "watermark.json") == {"uidvalidity": 7, "last_uid": 2}


def test_the_weekly_completion_names_pm_while_emails_await_a_retry(tmp_path: Path) -> None:
    mailbox = FakeMailbox()
    mailbox.add(1, _good(1), subject=DAILY_DEALS_SUBJECT)
    mailbox.add(2, _undecodable(2), subject=DAILY_DEALS_SUBJECT)

    report = _stage(tmp_path, mailbox)

    assert report["messages_awaiting_retry"] == 1
    problem = weekly_source_problem(report, SOURCE_NAME)
    assert problem is not None
    assert problem["source_name"] == SOURCE_NAME
    assert problem["status"] == "incomplete"
    assert "1 PM deals email(s)" in problem["reason"]
    assert "THE BOOK NUMBER" not in problem["reason"]
    assert DAILY_DEALS_SUBJECT not in problem["reason"]


def test_given_up_and_cut_short_share_one_named_problem() -> None:
    report = {
        "status": "partial",
        "stop_reason": STOP_TIME_BUDGET,
        "messages_awaiting_retry": 2,
        "messages_given_up": {REJECT_UNREADABLE_TEXT: 1, REJECT_NO_PLAIN_TEXT: 2},
    }

    problem = weekly_source_problem(report, SOURCE_NAME)

    assert problem is not None
    assert problem["status"] == "incomplete"
    assert STOP_TIME_BUDGET in problem["reason"]
    assert "2 PM deals email(s) could not be read;" in problem["reason"]
    assert "3 PM deals email(s) could not be read and are no longer retried" in problem["reason"]
    given_up_only = weekly_source_problem(
        {"status": "collected", "messages_awaiting_retry": 0, "messages_given_up": {REJECT_UNREADABLE_TEXT: 1}},
        SOURCE_NAME,
    )
    assert given_up_only is not None and given_up_only["status"] == "incomplete"
    assert (
        weekly_source_problem(
            {"status": "collected", "messages_awaiting_retry": 0, "messages_given_up": {}}, SOURCE_NAME
        )
        is None
    )


def test_the_doctor_shows_the_count_of_emails_awaiting_a_retry(tmp_path: Path) -> None:
    mailbox = FakeMailbox()
    mailbox.add(1, _good(1), subject=DAILY_DEALS_SUBJECT)
    mailbox.add(2, _undecodable(2), subject=DAILY_DEALS_SUBJECT)
    mailbox.add(3, _html_only(3), subject=DAILY_DEALS_SUBJECT)
    _stage(tmp_path, mailbox)

    status = last_pass_status(_weekly_config(tmp_path))

    assert status is not None
    assert status["messages_awaiting_retry"] == 2
    line = pm_status_line(status)
    without = pm_status_line({**status, "messages_awaiting_retry": 0})
    assert line.startswith(without)
    assert "2" in line.removeprefix(without)
    assert "THE BOOK NUMBER" not in line
