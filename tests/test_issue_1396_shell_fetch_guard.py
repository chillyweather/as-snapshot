"""The agent hook that stops curl, wget and the like to a Host Policy host (#1396).

The decision (``autoscout/shell_fetch_guard.py``) reads a shell command's
text, finds each network program in command position and looks the hosts of
its arguments up in the Host Policy, with the loader the Web Door uses. The
hook entry point is run as Claude Code and Codex run it: the tool call as JSON
on stdin, exit 2 with the reason on stderr to stop it. Nothing here sends a
request.
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.request import Request

import pytest

from autoscout import shell_fetch_guard
from autoscout import web_door
from autoscout.host_policy import committed_policy
from autoscout.host_policy import load_policy
from autoscout.shell_fetch_guard import PROBE_COMMAND
from autoscout.shell_fetch_guard import READ_PAGE_COMMAND
from autoscout.shell_fetch_guard import decide
from autoscout.shell_fetch_guard import decide_argv

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK = REPO_ROOT / "scripts" / "agent-hooks" / "stop-host-policy-fetch"
HOOK_IN_SETTINGS = "scripts/agent-hooks/stop-host-policy-fetch"


def _stopped(command: str) -> list[tuple[str, str]]:
    return [(stop.host, stop.entry.id) for stop in decide(command, committed_policy()).stops]


# ── Verdicts ──────────────────────────────────────────────────────────────

REFUSED_HOSTS = [
    ("curl https://www.npr.org/books", ("www.npr.org", "npr-www")),
    ("curl -s npr.org", ("npr.org", "npr-www")),
    ("wget -q -O - https://www.aladin.co.kr/shop/x", ("www.aladin.co.kr", "aladin")),
    ("curl https://ourhousebook.ru/catalog/", ("ourhousebook.ru", "ourhousebook")),
    (
        "http GET https://www.publishersmarketplace.com/deals",
        ("www.publishersmarketplace.com", "publishers-marketplace"),
    ),
]

ALLOWED_ENTRIES = [
    # Amazon's national sites, through the entry's label.
    ("curl https://www.amazon.com/dp/1", ("www.amazon.com", "amazon")),
    ("curl https://www.amazon.de/dp/1", ("www.amazon.de", "amazon")),
    ("curl https://www.amazon.co.jp/gp/bestsellers", ("www.amazon.co.jp", "amazon")),
    ("curl -sSL amazon.com.be/dp/1", ("amazon.com.be", "amazon")),
    # Exact hosts: apps.npr.org has its own entry beside the refused www.npr.org.
    ("curl https://apps.npr.org/best-books/2026.json", ("apps.npr.org", "npr-apps")),
    ("curl https://www.kirkusreviews.com/book-reviews/x/", ("www.kirkusreviews.com", "kirkus")),
    ("curl https://www.todostuslibros.com/", ("www.todostuslibros.com", "todostuslibros")),
    # Options with values are skipped, bare hosts read as curl reads them.
    ("curl -H 'Accept: text/html' -o page.html kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("curl -A agent -sSLo out.html https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("curl -opage.html https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("curl --url https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("curl --url=https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("curl -- https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("wget --header 'Host: example.com' -O x.html kirkusreviews.com", ("kirkusreviews.com", "kirkus")),
    ("http GET kirkusreviews.com/x Accept:text/html", ("kirkusreviews.com", "kirkus")),
    ("xh --timeout 5 https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("aria2c -d /tmp -o x.html https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("lynx -dump https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("curl https://KirkusReviews.COM./x", ("kirkusreviews.com", "kirkus")),
    # Wrappers and a full path.
    ("/usr/bin/curl https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("sudo -u nobody curl https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("sudo -- curl https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("env -i HOME=/tmp curl https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("LANG=C curl https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("timeout -s KILL 10 curl https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("nice -n 5 nohup stdbuf -oL curl https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("time -p command curl https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("echo x | xargs -I{} curl https://kirkusreviews.com/{}", ("kirkusreviews.com", "kirkus")),
    ("2>/dev/null curl -s https://kirkusreviews.com/x > page.html", ("kirkusreviews.com", "kirkus")),
    ("'curl' https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("c\\url https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    # Lists, pipes, subshells and substitutions.
    ("cd /tmp; curl https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("true && curl https://kirkusreviews.com/x || echo failed", ("kirkusreviews.com", "kirkus")),
    ("curl -s https://kirkusreviews.com/x | grep title", ("kirkusreviews.com", "kirkus")),
    ("ls\ncurl https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("cu\\\nrl https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("echo issue#1396; curl https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("cat <<-EOF > notes.md\n\tnote\n\tEOF\ncurl https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("(cd /tmp && curl https://kirkusreviews.com/x)", ("kirkusreviews.com", "kirkus")),
    ("{ curl https://kirkusreviews.com/x; }", ("kirkusreviews.com", "kirkus")),
    ("if curl -sf https://kirkusreviews.com/x; then echo up; fi", ("kirkusreviews.com", "kirkus")),
    ("echo $(curl -s https://kirkusreviews.com/x)", ("kirkusreviews.com", "kirkus")),
    ('echo "title: $(curl -s https://kirkusreviews.com/x | head -1)"', ("kirkusreviews.com", "kirkus")),
    ("echo `curl -s https://kirkusreviews.com/x`", ("kirkusreviews.com", "kirkus")),
    ("diff <(curl -s https://kirkusreviews.com/x) old.html", ("kirkusreviews.com", "kirkus")),
    ("bash -c 'curl https://kirkusreviews.com/x'", ("kirkusreviews.com", "kirkus")),
    ("bash -lc 'cd /tmp && curl https://kirkusreviews.com/x'", ("kirkusreviews.com", "kirkus")),
    ('sh -c "wget https://kirkusreviews.com/x"', ("kirkusreviews.com", "kirkus")),
    ("bash -o pipefail -c 'curl https://kirkusreviews.com/x | head'", ("kirkusreviews.com", "kirkus")),
    ("bash <<'EOF'\ncurl https://kirkusreviews.com/x\nEOF", ("kirkusreviews.com", "kirkus")),
    ("eval 'curl https://kirkusreviews.com/x'", ("kirkusreviews.com", "kirkus")),
    ("function f { curl https://kirkusreviews.com/x; }; f", ("kirkusreviews.com", "kirkus")),
    ("http --follow get https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("uv run --with httpx curl https://kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("parallel -j2 curl -s ::: https://kirkusreviews.com/a", ("kirkusreviews.com", "kirkus")),
    # A user name before the host, which the door refuses, is read past.
    ("curl https://user@kirkusreviews.com/x", ("kirkusreviews.com", "kirkus")),
    ("curl https://user:secret@kirkusreviews.com:443/x", ("kirkusreviews.com", "kirkus")),
    # Variables the command line gives a value, and hosts whose labels the Host Policy names around an expansion.
    ("U=https://www.kirkusreviews.com/x; sleep 1; curl -s $U", ("www.kirkusreviews.com", "kirkus")),
    ('export U=https://www.kirkusreviews.com/x && curl -s "${U}"', ("www.kirkusreviews.com", "kirkus")),
    ('for u in https://example.com/a https://ourhousebook.ru/b; do curl -s "$u"; done', ("ourhousebook.ru", "ourhousebook")),
    (
        'for h in example.com www.kirkusreviews.com; do curl "https://$h/robots.txt"; done',
        ("www.kirkusreviews.com", "kirkus"),
    ),
    ("for h in example.com\ndo\n  curl -s https://$h/x\ndone\nh=www.npr.org", ("www.npr.org", "npr-www")),
    (
        'urls=(https://example.com/a https://catalogo.bne.es/x); for u in "${urls[@]}"; do curl "$u"; done',
        ("catalogo.bne.es", "bne"),
    ),
    ('base=https://www.kirkusreviews.com; page=$base/x; curl -s "$page"', ("www.kirkusreviews.com", "kirkus")),
    ("bash -c 'for u in https://www.kirkusreviews.com/a; do curl \"$u\"; done'", ("www.kirkusreviews.com", "kirkus")),
    ('curl -s "https://www.amazon.$tld/robots.txt"', ("www.amazon.$tld", "amazon")),
    ('curl -s "https://www.amazon.${tld}/robots.txt"', ("www.amazon.${tld}", "amazon")),
    ('curl -s "https://$sub.npr.org/x"', ("$sub.npr.org", "npr-www")),
]

# A command that only mentions a host in text, a host without an entry, and the door-backed commands.
NOT_STOPPED = [
    # Loops and variables: a host with no entry, a variable never handed to a network program, local files,
    # the door-backed command, and values the command line does not show.
    'for h in example.com books.example; do curl -s "https://$h/robots.txt"; done',
    'for u in https://www.npr.org/a https://www.amazon.de/b; do echo "$u"; grep -c "$u" log.txt; done',
    'for f in *.html; do lynx -dump "$f"; done',
    'for u in https://www.amazon.com/dp/1 https://www.npr.org/x; do ./scripts/read-page "$u"; done',
    'u=$(grep -o "https://[^ ]*" notes.md | head -1); curl -s "$u"',
    'curl -s "$(cat url.txt)"',
    'while read -r u; do curl -s "$u"; done < urls.txt',
    'curl -s "$BASE/x"',
    "curl -s 'https://www.amazon.$tld/x'",  # single quotes: the shell does not expand it, no such host
    # Local files named like a host.
    "curl -sL https://example.com -o amazon.html && lynx -dump amazon.html",
    "w3m -dump amazon.co.uk.html",
    "lynx -dump www.npr.org.txt",
    # A comment.
    "# note; curl https://www.npr.org/x",
    "curl https://example.com/page",
    "wget https://openlibrary.example/x",
    "curl https://127.0.0.1:8080/health",
    'echo "see https://www.amazon.com/dp/1"',
    "echo curl https://www.npr.org",
    "grep kirkusreviews.com notes.md",
    'rg "curl .*amazon" autoscout/',
    'git commit -m "Stop curl https://amazon.com in agent sessions"',
    'gh issue create --title x --body "The agent ran curl https://www.npr.org/books twice"',
    "cat <<EOF > notes.md\ncurl https://www.npr.org/books\nwget https://www.amazon.de\nEOF",
    "cat <<-'EOF'\n\tcurl https://www.npr.org\n\tEOF\necho done",
    "python3 - <<'PY'\nprint('curl https://www.amazon.com')\nPY",
    "printf '%s\\n' 'curl https://www.amazon.com' >> notes.md",
    "# curl https://www.npr.org\nls",
    "ls # then curl https://www.npr.org",
    "command -v curl",
    "which curl wget",
    "man curl",
    "curl --version",
    "curl -o amazon.html https://example.com/",
    "curl -H 'Host: www.amazon.com' https://example.com/",
    "curl --resolve www.npr.org:443:1.2.3.4 https://example.com/",
    "curl --connect-to www.npr.org:443:example.com:443 https://example.com/",
    "curl https://example.com/ > amazon.html 2>&1",
    "curl https://example.com/ <<< www.npr.org",
    "wget -i urls.txt",
    "xargs -n1 curl < urls.txt",
    "bash scripts/fetch.sh https://www.amazon.com",
    "ssh run-server 'ls /srv'",
    f"{READ_PAGE_COMMAND} https://www.amazon.com/dp/1",
    f"{READ_PAGE_COMMAND} https://www.npr.org/books --out page.html",
    f"{PROBE_COMMAND} https://www.kirkusreviews.com/x",
    "curl ftp://www.npr.org/file",
    "wget amazon",  # a word without a dot is not read as a web host
    "for url in https://www.npr.org; do echo $url; done",
]


@pytest.mark.parametrize(("command", "expected"), REFUSED_HOSTS + ALLOWED_ENTRIES)
def test_a_network_program_to_a_host_with_an_entry_is_stopped(command: str, expected: tuple[str, str]) -> None:
    assert _stopped(command) == [expected]


@pytest.mark.parametrize("command", NOT_STOPPED)
def test_a_command_that_reaches_no_host_with_an_entry_runs(command: str) -> None:
    verdict = decide(command, committed_policy())
    assert not verdict.stopped
    assert verdict.message() == ""


# The Amazon incident of 2026-12-04 (session c5edc442, 10:55Z), as recorded: ten requests to five national sites.
AMAZON_INCIDENT = (
    "S=/tmp/claude-1000/-home-dima-workspace-auto-scout/c5edc442-fefd-4369-a898-a7c442c35b14/scratchpad; mkdir -p $S/amzn-mp; cd $S/amzn-mp\\n"
    'UA="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"\\n'
    'for pair in "de:de-DE,de;q=0.9" "fr:fr-FR,fr;q=0.9" "es:es-ES,es;q=0.9" "co.jp:ja-JP,ja;q=0.9" "co.uk:en-GB,en;q=0.9"; do\\n'
    "  tld=${pair%%:*}; lang=${pair#*:}\\n"
    '  curl -sS -m 30 --compressed -A "$UA" -o "robots-$tld.txt" -w "robots $tld %{http_code} %{size_download}\\n" "https://www.amazon.$tld/robots.txt"\\n'
    "  sleep 10\\n"
    '  curl -sS -m 30 --compressed -A "$UA" -H "Accept-Language: $lang" -H "Accept: text/html,application/xhtml+xml" -o "books-$tld.html" -w "books $tld %{http_code} %{size_download} %{url_effective}\\n" "https://www.amazon.$tld/gp/bestsellers/books/"\\n'
    "  sleep 10\\n"
    "done"
)


def test_the_recorded_amazon_incident_is_stopped() -> None:
    verdict = decide(AMAZON_INCIDENT, committed_policy())
    assert {stop.entry.id for stop in verdict.stops} == {"amazon"}
    assert "run server" in verdict.message()


def test_a_value_the_line_gives_makes_every_host_it_names_count() -> None:
    command = 'for h in www.npr.org example.com www.amazon.de; do curl -s "https://$h/"; done'
    assert _stopped(command) == [("www.npr.org", "npr-www"), ("www.amazon.de", "amazon")]


def test_braces_are_expanded_as_the_shell_and_curl_expand_them() -> None:
    command = "curl -s 'https://www.amazon.{com,de}/dp/1' https://{www,apps}.npr.org/x"
    assert _stopped(command) == [
        ("www.amazon.com", "amazon"),
        ("www.amazon.de", "amazon"),
        ("www.npr.org", "npr-www"),
        ("apps.npr.org", "npr-apps"),
    ]


def test_a_stop_through_an_expansion_names_no_url_to_copy() -> None:
    message = decide('curl -s "https://www.amazon.$tld/x"', committed_policy()).message()
    assert "$tld" in message
    assert f"{READ_PAGE_COMMAND} 'https://www.amazon.$tld" not in message


def test_every_host_of_a_command_is_named() -> None:
    command = "curl https://www.npr.org/a https://example.com/ && wget https://www.amazon.de/b"
    assert _stopped(command) == [("www.npr.org", "npr-www"), ("www.amazon.de", "amazon")]


def test_a_refused_host_is_stopped_with_its_basis_and_not_pointed_at_the_door() -> None:
    entry = committed_policy().entry_for_host("www.npr.org")
    assert entry is not None and entry.refused
    message = decide("curl https://www.npr.org/books", committed_policy()).message()
    assert entry.basis in message
    assert repr(entry.id) in message
    assert READ_PAGE_COMMAND not in message
    assert "any other way" in message  # the agent is told not to fetch it by other means


def test_an_allowed_host_is_pointed_at_the_read_command_and_the_probe() -> None:
    entry = committed_policy().entry_for_host("www.kirkusreviews.com")
    assert entry is not None and not entry.run_server_only
    message = decide("curl -s www.kirkusreviews.com/x", committed_policy()).message()
    assert f"{READ_PAGE_COMMAND} 'https://www.kirkusreviews.com/x'" in message
    assert f"{PROBE_COMMAND} 'https://www.kirkusreviews.com/x'" in message
    assert entry.basis in message
    assert "run server" not in message


def test_a_run_server_only_entry_is_pointed_at_the_run_server() -> None:
    entry = committed_policy().entry_for_host("www.amazon.com")
    assert entry is not None and entry.run_server_only
    message = decide("curl https://www.amazon.com/dp/1", committed_policy()).message()
    assert f"{READ_PAGE_COMMAND} 'https://www.amazon.com/dp/1'" in message
    assert "run server" in message


def test_one_host_named_twice_gets_one_paragraph() -> None:
    message = decide("curl https://www.npr.org/a; curl https://www.npr.org/b", committed_policy()).message()
    assert message.count("Stopped:") == 1


# ── A command that cannot be read as shell ─────────────────────────────────


@pytest.mark.parametrize(
    "command",
    [
        "curl 'https://www.npr.org/books",
        'curl "https://www.amazon.com/dp/1',
        "curl $(echo https://www.kirkusreviews.com",
        "echo `curl https://www.kirkusreviews.com",
        "curl ${HOST https://www.kirkusreviews.com",
    ],
)
def test_an_unreadable_command_naming_a_program_and_a_host_with_an_entry_is_stopped(command: str) -> None:
    verdict = decide(command, committed_policy())
    assert verdict.unparseable
    assert verdict.stopped
    assert READ_PAGE_COMMAND in verdict.message() or "refuses AutoScout" in verdict.message()
    assert verdict.message().startswith("AutoScout could not read this command as shell")


@pytest.mark.parametrize(
    "command",
    [
        "echo 'it is www.npr.org",  # no network program
        "curl 'https://example.com/x",  # no host with an entry
        "echo 'see the curling results on www.npr.org",  # no program as a word
    ],
)
def test_an_unreadable_command_without_both_runs(command: str) -> None:
    assert not decide(command, committed_policy()).stopped


def test_an_unreadable_command_is_read_in_one_pass_however_long() -> None:
    """A long unbroken word does not make the fallback scan quadratic: a host after 200,000 characters is found."""
    command = 'curl "x ' + "a" * 200_000 + " https://www.npr.org/x"
    verdict = decide(command, committed_policy())
    assert verdict.unparseable
    assert [stop.entry.id for stop in verdict.stops] == ["npr-www"]


def test_substitutions_nested_too_deep_are_read_as_text() -> None:
    command = "echo " + "$(" * 1000 + "curl https://www.npr.org/x" + ")" * 1000
    verdict = decide(command, committed_policy())
    assert verdict.unparseable
    assert [stop.entry.id for stop in verdict.stops] == ["npr-www"]


# ── Values after a keyword, values the shell splits, arrays (round 2 of #1396) ──

AFTER_A_KEYWORD = [
    (
        'for isbn in 978 979; do url="https://www.todostuslibros.com/isbn/$isbn"; curl -s "$url" | head; done',
        "todostuslibros",
    ),
    ('for i in 1 2; do U=https://www.npr.org/$i; curl -s "$U"; done', "npr-www"),
    ('for i in 1 2; do for h in www.npr.org example.org; do curl "https://$h/$i"; done; done', "npr-www"),
    ('if true; then U=https://www.npr.org/x; curl "$U"; fi', "npr-www"),
    ('{ U=https://www.npr.org/x; curl "$U"; }', "npr-www"),
    ('f() { U=https://www.npr.org/x; curl "$U"; }; f', "npr-www"),
    ('function f { U=https://www.npr.org/x; curl "$U"; }; f', "npr-www"),
    ('time for u in https://www.npr.org/x; do curl "$u"; done', "npr-www"),
    ('time -p for u in https://www.npr.org/x; do curl "$u"; done', "npr-www"),
]


@pytest.mark.parametrize(("command", "entry"), AFTER_A_KEYWORD)
def test_an_assignment_or_loop_after_a_keyword_on_one_line_gives_its_values(command: str, entry: str) -> None:
    verdict = decide(command, committed_policy())
    assert {stop.entry.id for stop in verdict.stops} == {entry}
    assert not (verdict.unparseable or verdict.too_many)
    assert all(not stop.possible for stop in verdict.stops)


@pytest.mark.parametrize(
    "command",
    [
        'TLDS="com de"; for t in $TLDS; do curl "https://www.amazon.$t/"; done',
        'T="com de"; curl "https://www.amazon.$T/"',
    ],
)
def test_a_value_the_shell_splits_counts_word_by_word(command: str) -> None:
    hosts = {stop.host for stop in decide(command, committed_policy()).stops if not stop.possible}
    assert {"www.amazon.com", "www.amazon.de"} <= hosts


def test_a_value_that_makes_no_host_is_looked_up_as_the_target_written() -> None:
    """``www.amazon.[`` is no host; the literal labels around the value still are."""
    verdict = decide('T="["; curl "https://www.amazon.$T/"', committed_policy())
    assert [(stop.host, stop.entry.id) for stop in verdict.stops] == [("www.amazon.$T", "amazon")]


@pytest.mark.parametrize(
    "command",
    [
        "files=($(curl -s https://www.npr.org/list))",
        "arr=(`curl -s https://www.npr.org/list`)",
        "x=( $(wget -qO- https://www.npr.org/) )",
        "declare -a x=($(curl -s https://www.npr.org/list))",
    ],
)
def test_a_fetch_inside_an_array_assignment_is_read(command: str) -> None:
    assert {entry for _, entry in _stopped(command)} == {"npr-www"}


def test_an_arrays_own_words_are_values_not_commands() -> None:
    assert _stopped('urls=(curl https://www.npr.org/x); echo "${urls[@]}"') == []


# ── The caps ──


def _example_urls(count: int) -> str:
    return " ".join(f"https://ex{index}.example/x" for index in range(count))


def test_up_to_the_cap_every_value_is_read_one_by_one() -> None:
    cap = shell_fetch_guard._MAX_CANDIDATES
    verdict = decide(f'for u in {_example_urls(cap - 1)} https://www.npr.org/x; do curl "$u"; done', committed_policy())
    assert [stop.entry.id for stop in verdict.stops] == ["npr-www"]
    assert not verdict.too_many


@pytest.mark.parametrize(
    "command",
    [
        f'for u in {_example_urls(64)} https://www.npr.org/x; do curl "$u"; done',
        "curl https://{" + ",".join(f"h{index}.example" for index in range(200)) + ",www.npr.org}/x",
        "curl " + " ".join(f"https://e{index}.example/" for index in range(1100)) + " https://www.npr.org/x",
    ],
    ids=["loop-past-the-cap", "braces-past-the-cap", "targets-past-the-cap"],
)
def test_past_a_cap_the_command_is_read_as_text(command: str) -> None:
    verdict = decide(command, committed_policy())
    assert verdict.too_many
    assert [stop.entry.id for stop in verdict.stops] == ["npr-www"]
    assert "more URLs than AutoScout reads one by one" in verdict.message()


def test_a_word_with_several_expansions_and_brace_groups_is_read_one_by_one() -> None:
    verdict = decide('A=x; curl "https://{www,apps}.npr.org/{a,b}/{c,d}/$A/$A/$A"', committed_policy())
    assert not verdict.too_many
    assert {stop.host for stop in verdict.stops} == {"www.npr.org", "apps.npr.org"}


def test_past_a_cap_a_command_naming_no_host_with_an_entry_runs() -> None:
    verdict = decide(f'for u in {_example_urls(200)}; do curl "$u"; done', committed_policy())
    assert not verdict.stopped


class _Counted:
    def __init__(self, function: object) -> None:
        self.function = function
        self.calls = 0

    def __call__(self, *args: object, **kwargs: object) -> object:
        self.calls += 1
        return self.function(*args, **kwargs)  # type: ignore[operator]


@pytest.mark.parametrize(
    ("command", "counted"),
    [
        ("curl " + "{a,b}" * 20 + ".example", "_brace_words"),
        ("curl " + "{a,b}" * 31 + ".www.npr.org", "_brace_words"),
        ("for u in " + " ".join(f"$u$u{index}" for index in range(300)) + '; do curl "$u"; done', "_texts"),
        (
            "for h in "
            + " ".join(f"v{index}.example" for index in range(300))
            + "; do curl "
            + " ".join(f"https://$h/{index}" for index in range(300))
            + "; done",
            "_texts",
        ),
    ],
    ids=["braces", "braces-to-a-host", "values-reading-themselves", "many-targets-many-values"],
)
def test_the_work_is_bounded_while_values_are_made(command: str, counted: str, monkeypatch) -> None:
    """Each text is made only when it is asked for: the work stops at the cap, not after making them all."""
    counter = _Counted(getattr(shell_fetch_guard, counted))
    monkeypatch.setattr(shell_fetch_guard, counted, counter)
    decide(command, committed_policy())
    bound = (shell_fetch_guard._MAX_CHECKS + shell_fetch_guard._MAX_CANDIDATES + 1) * (
        shell_fetch_guard._MAX_EXPANSIONS + 1
    )
    assert 0 < counter.calls <= bound


# ── A host not written out in full ──


def test_a_host_not_written_in_full_names_every_entry_it_may_be_in() -> None:
    verdict = decide('curl "https://$sub.npr.org/x"', committed_policy())
    (stop,) = verdict.stops
    assert {entry.id for entry in stop.possible} == {"npr-www", "npr-apps"}
    message = verdict.message()
    assert "not written out in full" in message
    assert "'npr-www', refuses AutoScout" in message
    assert "'npr-apps', read through the Web Door" in message
    assert "This host refuses AutoScout" not in message


def test_a_host_written_in_full_is_not_called_partial() -> None:
    (stop,) = decide("curl https://www.npr.org/x", committed_policy()).stops
    assert stop.possible == ()
    assert "not written out in full" not in decide("curl https://www.npr.org/x", committed_policy()).message()


# ── Forms the mutants showed untested ──


@pytest.mark.parametrize(
    "command",
    [
        "curl www.npr.org/robots.txt",
        'curl "$P://www.npr.org/x"',
        'U=https://www.npr.org/x; bash -c "curl $U"',
        'U=https://example.org; U+=https://www.npr.org/x; curl "$U"',
        'URL=https://www.kirkusreviews.com/x; ./scripts/read-page "$URL"; URL=https://example.org/y; curl "$URL"',
    ],
)
def test_more_forms_that_reach_a_host_with_an_entry(command: str) -> None:
    assert _stopped(command)


def test_substitutions_nested_within_the_cap_are_read_as_shell() -> None:
    depth = 50
    command = "echo " + "$(" * depth + "curl https://www.npr.org/x" + ")" * depth
    verdict = decide(command, committed_policy())
    assert not verdict.unparseable
    assert [stop.entry.id for stop in verdict.stops] == ["npr-www"]


def test_a_command_given_as_an_argument_vector_is_read_as_one() -> None:
    policy = committed_policy()
    assert decide_argv(["curl", "-s", "https://www.npr.org/x"], policy).stopped
    assert decide_argv(["bash", "-lc", "curl https://www.npr.org/x"], policy).stopped
    assert not decide_argv(["echo", "curl https://www.npr.org/x"], policy).stopped


# ── The same loader as the door ────────────────────────────────────────────

_TEMPORARY_ENTRY = {
    "id": "guard-test",
    "hosts": ["guard-test.example"],
    "access": "refused",
    "min_delay_seconds": 0,
    "basis": "A temporary entry of the #1396 test.",
}


def _temporary_policy(directory: Path) -> Path:
    document = json.loads((REPO_ROOT / "configs" / "host-policy.json").read_text(encoding="utf-8"))
    document["entries"].append(_TEMPORARY_ENTRY)
    path = directory / "configs" / "host-policy.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def test_the_hook_and_the_door_change_together_with_the_table(tmp_path: Path, monkeypatch) -> None:
    url = "https://guard-test.example/page"
    committed = committed_policy()
    changed = load_policy(_temporary_policy(tmp_path))

    assert not decide(f"curl {url}", committed).stopped
    assert decide(f"curl {url}", changed).stopped

    def unreachable(request: Request, timeout: float, handlers=()):
        raise AssertionError("the door sent a request")

    monkeypatch.setattr(web_door, "transport", unreachable)
    with pytest.raises(web_door.HostRefused) as refused:
        web_door.WebDoor(changed).send(Request(url), owner=object(), wait=lambda seconds: None, timeout=1)
    assert refused.value.entry_id == _TEMPORARY_ENTRY["id"]


def test_the_hook_reads_the_table_of_its_checkout(tmp_path: Path) -> None:
    """The hook module loads the table through the repository root, as the door's committed table is found."""
    _temporary_policy(tmp_path)
    call = json.dumps({"tool_name": "Bash", "tool_input": {"command": "curl https://guard-test.example/"}})
    result = _run_module(call, {"AUTOSCOUT_REPOSITORY_ROOT": str(tmp_path)})
    assert result.returncode == shell_fetch_guard.STOP_EXIT_CODE
    assert _TEMPORARY_ENTRY["basis"] in result.stderr


def test_the_hook_module_names_no_host_of_the_table() -> None:
    """The table is the one list of hosts: the guard's code holds none of its names."""
    names = {name for entry in committed_policy().entries for name in (*entry.hosts, *entry.domains, *entry.labels)}
    tree = ast.parse(Path(shell_fetch_guard.__file__).read_text(encoding="utf-8"))
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef)
        and node.body
        and isinstance(node.body[0], ast.Expr)
    }
    constants = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
    ]
    named = {name for name in names for text in constants if name in text.casefold().replace("-", " ").split()}
    named |= {name for name in names if "." in name and any(name in text.casefold() for text in constants)}
    assert not named


# ── The hook as the agent harness runs it ───────────────────────────────────


def _run_hook(stdin: str, env: dict[str, str] | None = None, *, hook: Path = HOOK) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(hook)], input=stdin, capture_output=True, text=True, check=False, cwd="/", env=env, timeout=60
    )


def _run_module(stdin: str, extra_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT), **extra_env}
    return subprocess.run(
        [sys.executable, "-m", "autoscout.shell_fetch_guard"],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
        cwd="/",
        env=env,
        timeout=60,
    )


def _bash_call(command: object) -> str:
    return json.dumps(
        {
            "session_id": "s",
            "transcript_path": "/dev/null",
            "cwd": "/",
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": command, "description": "test"},
        }
    )


def test_the_hook_stops_a_curl_to_a_refused_host_with_exit_2_and_the_basis() -> None:
    entry = committed_policy().entry_for_host("www.npr.org")
    assert entry is not None
    result = _run_hook(_bash_call("curl -s https://www.npr.org/books"))
    assert result.returncode == 2
    assert entry.basis in result.stderr
    assert result.stdout == ""


def test_the_hook_stops_an_argument_vector_too() -> None:
    result = _run_hook(_bash_call(["bash", "-lc", "wget https://www.kirkusreviews.com/x"]))
    assert result.returncode == 2
    assert READ_PAGE_COMMAND in result.stderr


@pytest.mark.parametrize(
    "stdin",
    [
        _bash_call("curl https://example.com/"),
        _bash_call("git status"),
        json.dumps({"tool_name": "Read", "tool_input": {"file_path": "/etc/hosts"}}),
        json.dumps({"tool_name": "WebFetch", "tool_input": {"url": "https://www.npr.org/books"}}),
        json.dumps({"tool_name": "Task", "tool_input": {"command": "curl https://www.npr.org/books"}}),
        json.dumps({"tool_name": "Bash", "tool_input": {}}),
        json.dumps({"tool_name": "Bash", "tool_input": "curl https://www.npr.org"}),
        json.dumps(["curl https://www.npr.org"]),
        "not json at all",
        "",
    ],
)
def test_the_hook_lets_anything_else_run(stdin: str) -> None:
    result = _run_hook(stdin)
    assert result.returncode == 0
    assert result.stderr == ""


def test_a_host_policy_that_cannot_be_loaded_lets_the_command_run_with_a_warning(tmp_path: Path) -> None:
    result = _run_module(_bash_call("curl https://www.npr.org/books"), {"AUTOSCOUT_REPOSITORY_ROOT": str(tmp_path)})
    assert result.returncode == 0
    assert "could not be loaded" in result.stderr


@pytest.mark.parametrize(
    "stdin",
    [
        b'{"tool_name": "Bash", "tool_input": {"command": "curl \xff\xfe https://www.npr.org/x"}}',
        ('{"tool_name": "Bash", "tool_input": {"command": "echo ' + "$(" * 1000 + ')"}}').encode(),
    ],
)
def test_an_unexpected_failure_lets_the_command_run_with_one_warning(stdin: bytes, monkeypatch) -> None:
    def broken(payload: str, policy: object) -> tuple[int, str]:
        raise RecursionError("maximum recursion depth exceeded")

    result = subprocess.run(
        [sys.executable, "-m", "autoscout.shell_fetch_guard"],
        input=stdin,
        capture_output=True,
        check=False,
        cwd="/",
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        timeout=60,
    )
    assert result.returncode == 0
    assert result.stderr.decode().count("\n") <= 1
    monkeypatch.setattr(shell_fetch_guard, "hook", broken)
    monkeypatch.setattr(sys, "stdin", type("In", (), {"buffer": __import__("io").BytesIO(stdin)})())
    assert shell_fetch_guard.main() == shell_fetch_guard.ALLOW_EXIT_CODE


def test_without_a_python_interpreter_the_hook_lets_the_command_run(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    (checkout / "scripts" / "agent-hooks").mkdir(parents=True)
    copy = checkout / "scripts" / "agent-hooks" / HOOK.name
    shutil.copy2(HOOK, copy)
    tools = tmp_path / "bin"
    tools.mkdir()
    for tool in ("dirname",):
        found = shutil.which(tool)
        assert found is not None
        (tools / tool).symlink_to(found)
    bash = shutil.which("bash")
    assert bash is not None
    result = subprocess.run(
        [bash, str(copy)],
        input=_bash_call("curl https://www.npr.org/books"),
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": str(tools)},
        timeout=60,
    )
    assert result.returncode == 0
    assert "no Python interpreter" in result.stderr


# ── Where the hook is registered ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("settings", "needs_root"),
    [(".claude/settings.json", "$CLAUDE_PROJECT_DIR"), (".codex/hooks.json", "git rev-parse --show-toplevel")],
)
def test_the_committed_settings_register_the_hook_before_every_bash_command(settings: str, needs_root: str) -> None:
    document = json.loads((REPO_ROOT / settings).read_text(encoding="utf-8"))
    commands = [
        hook["command"]
        for matcher in document["hooks"]["PreToolUse"]
        if matcher.get("matcher") == "Bash"
        for hook in matcher["hooks"]
        if hook.get("type") == "command"
    ]
    assert any(HOOK_IN_SETTINGS in command and needs_root in command for command in commands)
    assert os.access(HOOK, os.X_OK)
    ignored = subprocess.run(["git", "check-ignore", "-q", settings], cwd=REPO_ROOT, check=False)
    assert ignored.returncode == 1, f"{settings} is ignored by Git, so a checkout would not have the hook"
