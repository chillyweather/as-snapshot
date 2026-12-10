"""The undecided tab as one continuous list ordered by the fit score (issue #1106).

The timeline is written once, under its dates. With the order by fit score
on, the page also carries one empty table and a script that moves the
undecided cards into it when the undecided tab opens. The script's behaviour
is checked in a headless browser when one is installed and can start.
"""

from __future__ import annotations

import json
import os
import re
import select
import shutil
import signal
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from autoscout.html_review import FLAT_UNDECIDED_HEADING
from autoscout.html_review import build_html_review

RUN_DATE = "2026-11-12"
OLDER = "2026-11-10"
OLDEST = "2026-11-01"


def _row(idx: int, title: str, added: str, fit: float | None, status: str = "", **fields: Any) -> dict[str, Any]:
    return {
        "idx": idx,
        "title": title,
        "authors": f"Author {idx}",
        "priority": "C",
        "signal_count": 1,
        "first_seen_date": added,
        "update_delta": "unchanged",
        "editor_status": status,
        "fit_score": fit,
        **fields,
    }


def _rows() -> list[dict[str, Any]]:
    """Six books over three dates, numbered in the order the timeline lists them inside a date."""
    return [
        _row(1, "Newer Mid", RUN_DATE, 2.0),
        _row(2, "Newer Decided", RUN_DATE, 1.5, "reject"),
        _row(3, "Newer Unscored", RUN_DATE, None),
        _row(4, "Older Top", OLDER, 3.5),
        _row(5, "Oldest Unscored", OLDEST, None),
        _row(6, "Oldest Low", OLDEST, 0.5),
    ]


def _summary(**overrides: Any) -> dict[str, Any]:
    summary = {"delta_counts": {}, "total_count": 6, "run_date": RUN_DATE, "ordered_by_fit": True}
    summary.update(overrides)
    return summary


def _flat_section(html: str) -> str | None:
    match = re.search(r'<section class="group" data-group="flat">.*?</section>', html, re.S)
    return match.group(0) if match else None


def _panel(html: str, key: str) -> str:
    """One tab panel, from its opening tag; a browser adds classes and attributes to that tag."""
    start = html.rindex("<section", 0, html.index(f'id="tab-{key}"'))
    following = html.find('<section class="tab-panel', start + 1)
    return html[start : following if following != -1 else html.index("<footer>")]


class MarkupTests:
    def test_the_timeline_starts_with_one_empty_table_for_the_undecided_books(self) -> None:
        html = build_html_review(_rows(), _summary())

        section = _flat_section(html)
        assert section is not None
        assert f'<h2>{FLAT_UNDECIDED_HEADING} <span class="count count--undecided">(5)</span></h2>' in section
        assert "<details" not in section
        assert 'data-key="fit"' in section
        timeline = _panel(html, "all")
        assert timeline.index('data-group="flat"') < timeline.index('data-group="date"')
        assert html.count('data-group="flat"]') > 0 and html.count("<script>") == 2

    def test_every_card_is_still_written_once_under_its_date(self) -> None:
        html = build_html_review(_rows(), _summary())

        timeline = _panel(html, "all")
        assert timeline.count("<details") == 6
        assert [day for day in re.findall(r'data-group="date" data-date="([^"]*)"', timeline)] == [
            RUN_DATE,
            OLDER,
            OLDEST,
        ]

    @pytest.mark.parametrize(
        ("rows", "summary"),
        [
            (_rows(), _summary(ordered_by_fit=False)),
            ([{**row, "fit_score": None} for row in _rows()], _summary()),
            # With no decided book the page has no undecided tab: "all" is that list.
            ([{**row, "editor_status": ""} for row in _rows()], _summary()),
        ],
        ids=["order off", "no scores", "no undecided tab"],
    )
    def test_without_the_order_a_score_or_the_tab_the_page_has_no_such_table(
        self, rows: list[dict[str, Any]], summary: dict[str, Any]
    ) -> None:
        html = build_html_review(rows, summary)

        assert _flat_section(html) is None
        assert 'data-group="flat"' not in html
        assert html.count("<script>") == 1

    def test_the_other_tabs_are_the_same_with_and_without_it(self) -> None:
        rows = [*_rows(), _row(7, "Rights Lead", RUN_DATE, None, rights_lead_only=True)]
        rows[0] = {**rows[0], "update_delta": "upgraded", "last_material_change_date": RUN_DATE}
        with_list = build_html_review(rows, _summary(total_count=7))
        without = build_html_review(rows, _summary(total_count=7, ordered_by_fit=False))

        for key in ("updated", "leads"):
            assert _panel(with_list, key) == _panel(without, key), key
        flat = _flat_section(with_list)
        assert flat is not None
        assert _panel(with_list, "all").replace(flat, "") == _panel(without, "all")


# ── In a browser ──────────────────────────────────────────────────────────

_BROWSER = next(
    (path for name in ("chromium", "chromium-browser", "google-chrome") if (path := shutil.which(name))), None
)
needs_browser = pytest.mark.skipif(_BROWSER is None, reason="no headless Chromium on this machine")


class _Browser:
    """One headless Chromium for the module, driven over the DevTools pipe (#1341).

    Every page opens in a browser context of its own, as fresh as the profile
    each test's ``--dump-dom`` start used to get, and is read like ``--dump-dom``
    reads it: after a virtual time budget of three seconds, which runs the
    page's timers.
    """

    def __init__(self, path: str, profile: Path, temporary: Path) -> None:
        commands, self._commands = os.pipe()
        self._replies, replies = os.pipe()
        devnull = os.open(os.devnull, os.O_RDWR)
        argv = [path, "--headless", "--no-sandbox", "--disable-gpu", f"--user-data-dir={profile}"]
        try:
            self._pid = os.posix_spawn(
                path,
                [*argv, "--remote-debugging-pipe", "about:blank"],
                {**os.environ, "TMPDIR": str(temporary)},
                file_actions=[
                    (os.POSIX_SPAWN_DUP2, commands, 3),
                    (os.POSIX_SPAWN_DUP2, replies, 4),
                    *((os.POSIX_SPAWN_DUP2, devnull, stream) for stream in (0, 1, 2)),
                ],
            )
        finally:
            for descriptor in (commands, replies, devnull):
                os.close(descriptor)
        self._sent = 0
        self._buffer = b""
        self._events: list[dict[str, Any]] = []

    def dom(self, url: str) -> str:
        """The DOM of *url* after the virtual time budget, in a fresh browser context."""
        context = self._call("Target.createBrowserContext")["browserContextId"]
        target = self._call("Target.createTarget", {"url": "about:blank", "browserContextId": context})["targetId"]
        session = self._call("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
        self._call("Emulation.setVirtualTimePolicy", {"policy": "pause"}, session)
        self._call("Page.navigate", {"url": url}, session)
        budget = {"policy": "pauseIfNetworkFetchesPending", "budget": 3000}
        self._call("Emulation.setVirtualTimePolicy", budget, session)
        self._event("Emulation.virtualTimeBudgetExpired", session)
        outer = {"expression": "document.documentElement.outerHTML", "returnByValue": True}
        dom = self._call("Runtime.evaluate", outer, session)["result"]["value"]
        self._call("Target.disposeBrowserContext", {"browserContextId": context})
        self._events = [event for event in self._events if event.get("sessionId") != session]
        return str(dom)

    def close(self) -> None:
        try:
            self._call("Browser.close")
        except OSError:
            os.kill(self._pid, signal.SIGKILL)
        finally:
            os.close(self._commands)
            os.close(self._replies)
            os.waitpid(self._pid, 0)

    def _call(self, method: str, params: dict[str, Any] | None = None, session: str = "") -> dict[str, Any]:
        self._sent += 1
        message: dict[str, Any] = {"id": self._sent, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        os.write(self._commands, json.dumps(message).encode("utf-8") + b"\0")
        while True:
            reply = self._read()
            if reply.get("id") == self._sent:
                if "error" in reply:
                    raise OSError(f"{method}: {reply['error']}")
                return dict(reply["result"])
            self._events.append(reply)

    def _event(self, method: str, session: str) -> None:
        while True:
            for index, event in enumerate(self._events):
                if event.get("method") == method and event.get("sessionId") == session:
                    del self._events[index]
                    return
            self._events.append(self._read())

    def _read(self) -> dict[str, Any]:
        deadline = time.monotonic() + 120
        while b"\0" not in self._buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self._replies], [], [], remaining)[0]:
                raise OSError("the browser did not answer within 120 seconds")
            chunk = os.read(self._replies, 1 << 16)
            if not chunk:
                raise OSError("the browser closed its pipe")
            self._buffer += chunk
        raw, self._buffer = self._buffer.split(b"\0", 1)
        return dict(json.loads(raw))


# Chromium puts its singleton socket at $TMPDIR/.org.chromium.Chromium.XXXXXX/SingletonSocket,
# and a Unix socket path has 107 bytes at most; longer, it stops at its start.
_SOCKET_PATH_MAX = 107 - len("/.org.chromium.Chromium.XXXXXX/SingletonSocket")


def _browser_temporary_directory() -> Path:
    """A temporary directory for the browser, short enough for its socket, that the run removes (#1119).

    An xdist worker's own temporary directory is made inside the controller's
    (``tests/conftest.py``), so under the gate's own (``mktemp -d``) it is too
    long for the socket; the controller's directory is shorter by one level,
    and is removed when the run ends, with everything in it.
    """
    own = Path(tempfile.gettempdir())
    run = own.parent if os.environ.get("PYTEST_XDIST_WORKER") else own
    return Path(tempfile.mkdtemp(prefix="b", dir=run))


@pytest.fixture(scope="module")
def browser(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Browser]:
    assert _BROWSER is not None
    temporary = _browser_temporary_directory()
    if len(os.fsencode(temporary)) > _SOCKET_PATH_MAX:
        shutil.rmtree(temporary)
        pytest.skip(f"the temporary directory {temporary} is too long for headless Chromium's socket")
    try:
        started = _Browser(_BROWSER, tmp_path_factory.mktemp("browser-profile"), temporary)
    except OSError:
        shutil.rmtree(temporary)
        pytest.skip("headless Chromium did not start on this machine")
    # A browser that cannot run here (a sandbox, no display server) spawns and
    # then closes its pipe, so it must answer once before the tests use it.
    # Only this start may skip: every later error fails the test that met it.
    try:
        started._call("Browser.getVersion")
    except OSError:
        started.close()
        shutil.rmtree(temporary)
        pytest.skip("headless Chromium did not start on this machine")
    yield started
    started.close()
    shutil.rmtree(temporary)


def _dom(browser: _Browser, tmp_path: Path, html: str, tab: str, then_click: str = "") -> str:
    """The page's DOM after it opened on *tab* and, optionally, the editor clicked the tab *then_click*."""
    if then_click:
        click = (
            "<script>setTimeout(function () {"
            f"document.querySelector('.tabbar .tab[data-tab=\"{then_click}\"]').click();"
            "}, 200);</script></body>"
        )
        html = html.replace("</body>", click)
    tmp_path.mkdir(parents=True, exist_ok=True)
    page = tmp_path / "review.html"
    page.write_text(html, encoding="utf-8")
    return browser.dom(f"{page.as_uri()}#tab-{tab}")


def _titles(markup: str) -> list[str]:
    return re.findall(r'<span class="title">(.*?)</span>', markup)


def _date_sections(dom: str) -> list[tuple[str, list[str]]]:
    sections = re.findall(r'<section class="group" data-group="date" data-date="([^"]*)"(.*?)</section>', dom, re.S)
    return [(day, _titles(body)) for day, body in sections]


@needs_browser
class BrowserTests:
    def test_the_undecided_tab_is_one_list_by_score_then_the_unscored_newest_first(
        self, browser: _Browser, tmp_path: Path
    ) -> None:
        dom = _dom(browser, tmp_path, build_html_review(_rows(), _summary()), "undecided")

        timeline = _panel(dom, "all")
        flat = _flat_section(timeline)
        assert flat is not None
        assert _titles(flat) == ["Older Top", "Newer Mid", "Oldest Low", "Newer Unscored", "Oldest Unscored"]
        assert 'data-flat="1"' in timeline[: timeline.index(">")]
        # The decided book stays under its date, where the filter hides it.
        assert _date_sections(timeline) == [(RUN_DATE, ["Newer Decided"]), (OLDER, []), (OLDEST, [])]

    def test_priority_d_books_close_the_undecided_list_whatever_their_score(
        self, browser: _Browser, tmp_path: Path
    ) -> None:
        rows = [
            *_rows(),
            _row(7, "Newer Risky Top", RUN_DATE, 4.0, priority="D"),
            _row(8, "Older Risky Unscored", OLDER, None, priority="D"),
            _row(9, "Oldest Risky Low", OLDEST, 1.0, priority="D"),
        ]

        flat = _flat_section(_panel(_dom(browser, tmp_path, build_html_review(rows, _summary()), "undecided"), "all"))

        assert flat is not None
        assert _titles(flat) == [
            "Older Top",
            "Newer Mid",
            "Oldest Low",
            "Newer Unscored",
            "Oldest Unscored",
            "Newer Risky Top",
            "Oldest Risky Low",
            "Older Risky Unscored",
        ]

    def test_opening_the_timeline_again_puts_every_book_back_under_its_date(
        self, browser: _Browser, tmp_path: Path
    ) -> None:
        html = build_html_review(_rows(), _summary())

        timeline = _panel(_dom(browser, tmp_path, html, "undecided", then_click="all"), "all")

        assert "data-flat" not in timeline[: timeline.index(">")]
        flat = _flat_section(timeline)
        assert flat is not None and _titles(flat) == []
        assert _date_sections(timeline) == [
            (RUN_DATE, ["Newer Mid", "Newer Decided", "Newer Unscored"]),
            (OLDER, ["Older Top"]),
            (OLDEST, ["Oldest Unscored", "Oldest Low"]),
        ]

    def test_the_timeline_and_an_old_decided_tab_link_never_use_the_list(
        self, browser: _Browser, tmp_path: Path
    ) -> None:
        html = build_html_review(_rows(), _summary())

        # The "decided" tab is gone (2026-11-19); a saved link to it opens the full timeline.
        for tab in ("all", "decided"):
            timeline = _panel(_dom(browser, tmp_path / tab, html, tab), "all")
            flat = _flat_section(timeline)
            assert flat is not None and _titles(flat) == [], tab
            assert sum(len(titles) for _day, titles in _date_sections(timeline)) == 6, tab
