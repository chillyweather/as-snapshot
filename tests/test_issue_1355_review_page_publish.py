"""The render publishes a copy of the production review into the served folder (#1355)."""

from __future__ import annotations

import os
import re
from pathlib import Path
from pathlib import PurePosixPath
from typing import Any

import pytest
from state_store_support import seed_state

from autoscout import review_page
from autoscout.__main__ import main
from autoscout.candidate_identity import candidate_id_for
from autoscout.json_io import write_json
from autoscout.repository_root import repository_root
from autoscout.review_page import PUBLISHED_PAGE_NAME
from autoscout.review_page import publish_review_page
from autoscout.weekly_report import WeeklyReportStore

RUN_DATE = "2026-12-05"
PAGE = "<!doctype html><title>Обзор</title><p>Ёлка и её тайны</p>\n"


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The served folder and the source link, both under *tmp_path*; the folder is not made."""
    folder = tmp_path / "share" / "autoscout-review"
    monkeypatch.setattr(review_page, "REVIEW_PAGE_DIR", folder)
    monkeypatch.setattr(review_page, "REVIEW_SOURCE_LINK", tmp_path / "share" / "autoscout-review-source")
    (tmp_path / "share").mkdir()
    return folder


def _review(tmp_path: Path, name: str = "run") -> Path:
    review = tmp_path / name / "weekly-review.html"
    review.parent.mkdir(parents=True, exist_ok=True)
    review.write_text(PAGE, encoding="utf-8")
    return review


def _link_to(target: Path) -> None:
    Path(review_page.REVIEW_SOURCE_LINK).symlink_to(target)


def _leftovers(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.parent.iterdir() if path.name.endswith(".tmp"))


def test_the_published_review_is_copied_to_the_served_index(served: Path, tmp_path: Path) -> None:
    review = _review(tmp_path)
    _link_to(review)

    assert publish_review_page(review, PAGE) is True

    index = served / PUBLISHED_PAGE_NAME
    assert not index.is_symlink()
    assert index.read_text(encoding="utf-8") == PAGE
    assert (served.stat().st_mode & 0o777, index.stat().st_mode & 0o777) == (0o700, 0o600)
    assert _leftovers(served) == []


def test_a_link_through_another_link_still_names_the_review(served: Path, tmp_path: Path) -> None:
    review = _review(tmp_path)
    (tmp_path / "current").symlink_to(review.parent, target_is_directory=True)
    _link_to(tmp_path / "current" / "weekly-review.html")

    assert publish_review_page(review, PAGE) is True


@pytest.mark.parametrize("link", ["missing", "dangling", "other file"])
def test_a_render_the_source_link_does_not_name_publishes_nothing(served: Path, tmp_path: Path, link: str) -> None:
    review = _review(tmp_path)
    if link == "dangling":
        _link_to(tmp_path / "gone" / "weekly-review.html")
    elif link == "other file":
        _link_to(_review(tmp_path, "production"))

    assert publish_review_page(review, PAGE) is False
    assert not served.exists()


def test_an_existing_page_is_left_alone_when_the_render_is_not_published(served: Path, tmp_path: Path) -> None:
    served.mkdir()
    (served / PUBLISHED_PAGE_NAME).write_text("previous", encoding="utf-8")
    _link_to(_review(tmp_path, "production"))

    assert publish_review_page(_review(tmp_path), PAGE) is False
    assert (served / PUBLISHED_PAGE_NAME).read_text(encoding="utf-8") == "previous"


def test_the_old_symlink_index_is_replaced_by_a_copy_and_its_target_is_untouched(served: Path, tmp_path: Path) -> None:
    """The one-time migration from the folder that held a link to the review."""
    review = _review(tmp_path)
    old_target = tmp_path / "old-target.html"
    old_target.write_text("old target", encoding="utf-8")
    served.mkdir()
    (served / PUBLISHED_PAGE_NAME).symlink_to(old_target)
    _link_to(review)

    assert publish_review_page(review, PAGE) is True

    index = served / PUBLISHED_PAGE_NAME
    assert not index.is_symlink() and index.read_text(encoding="utf-8") == PAGE
    assert old_target.read_text(encoding="utf-8") == "old target"


def test_the_temporary_file_is_never_in_the_served_folder(
    served: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    review = _review(tmp_path)
    _link_to(review)
    moves: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def recording_replace(source: Any, destination: Any) -> None:
        moves.append((Path(source), Path(destination)))
        real_replace(source, destination)

    monkeypatch.setattr(review_page.os, "replace", recording_replace)

    assert publish_review_page(review, PAGE) is True
    assert [destination for _, destination in moves] == [served / PUBLISHED_PAGE_NAME]
    assert all(source.parent != served for source, _ in moves)
    assert sorted(path.name for path in served.iterdir()) == [PUBLISHED_PAGE_NAME]


def _failing_publish(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail only the move onto the served page; every other replace works."""
    real_replace = os.replace

    def replace(source: Any, destination: Any) -> None:
        if Path(destination).name == PUBLISHED_PAGE_NAME:
            raise OSError("disk full")
        real_replace(source, destination)

    monkeypatch.setattr(review_page.os, "replace", replace)


def test_a_failed_publish_raises_and_keeps_the_previous_page(
    served: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    review = _review(tmp_path)
    _link_to(review)
    served.mkdir()
    (served / PUBLISHED_PAGE_NAME).write_text("previous", encoding="utf-8")
    _failing_publish(monkeypatch)

    with pytest.raises(OSError, match="disk full"):
        publish_review_page(review, PAGE)

    assert (served / PUBLISHED_PAGE_NAME).read_text(encoding="utf-8") == "previous"
    assert sorted(path.name for path in served.iterdir()) == [PUBLISHED_PAGE_NAME]
    assert _leftovers(served) == []


# --- Through the render command ------------------------------------------------------


def _seed_run(tmp_path: Path, title: str = "Ёлка и её тайны") -> tuple[Path, Path]:
    state_dir = tmp_path / "state"
    output_dir = tmp_path / "run"
    state_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    key = "ёлка|пётр зёрнов"
    record = {
        "candidate_id": candidate_id_for(key),
        "identity_key": key,
        "title": title,
        "primary_authors": ["Пётр Зёрнов"],
        "editor_status": "",
        "editor_note": "",
        "first_seen_date": RUN_DATE,
        "last_seen_date": RUN_DATE,
    }
    write_json(
        output_dir / "scouting-candidates.json",
        [
            {
                "candidate_id": record["candidate_id"],
                "identity_key": key,
                "title": title,
                "primary_authors": record["primary_authors"],
                "update_delta": "new",
                "priority_label": "A",
                "independent_signal_count": 2,
                "source_evidence": [{"source_name": "Source", "source_url": "https://example.test/book"}],
            }
        ],
    )
    seed_state(state_dir, candidate_history=[record])
    write_json(
        output_dir / "run-summary.json", {"run_date": RUN_DATE, "operation_id": "op-1", "editor_facing_count": 1}
    )
    return state_dir, output_dir


def _render(state_dir: Path, output_dir: Path) -> int:
    return main(["render-review", "--output-dir", str(output_dir), "--state-dir", str(state_dir)])


def test_each_render_of_the_published_review_publishes_it(
    served: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir, output_dir = _seed_run(tmp_path)
    review = output_dir / "weekly-review.html"
    _link_to(review)

    assert _render(state_dir, output_dir) == 0
    assert "review_page_published=yes" in capsys.readouterr().out.splitlines()
    index = served / PUBLISHED_PAGE_NAME
    assert index.read_bytes() == review.read_bytes()
    assert "Ёлка и её тайны" in index.read_text(encoding="utf-8")

    _seed_run(tmp_path, title="Новая книга")
    assert _render(state_dir, output_dir) == 0
    assert index.read_bytes() == review.read_bytes()
    assert "Новая книга" in index.read_text(encoding="utf-8")


def test_a_render_without_the_source_link_publishes_nothing(
    served: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir, output_dir = _seed_run(tmp_path)

    assert _render(state_dir, output_dir) == 0
    assert "review_page_published=yes" not in capsys.readouterr().out
    assert (output_dir / "weekly-review.html").is_file()
    assert not served.exists()


def test_a_failed_publish_fails_the_render_and_keeps_the_previous_page(
    served: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir, output_dir = _seed_run(tmp_path)
    review = output_dir / "weekly-review.html"
    _link_to(review)
    assert _render(state_dir, output_dir) == 0
    index = served / PUBLISHED_PAGE_NAME
    previous = index.read_bytes()
    _seed_run(tmp_path, title="Новая книга")
    with monkeypatch.context() as patch:
        _failing_publish(patch)
        with pytest.raises(OSError, match="disk full"):
            _render(state_dir, output_dir)

    # Only the served copy is old: the run's review is the new one, complete and readable.
    assert index.read_bytes() == previous
    assert sorted(path.name for path in served.iterdir()) == [PUBLISHED_PAGE_NAME]
    assert WeeklyReportStore(output_dir).transaction_in_progress() is False
    assert "Новая книга" in review.read_text(encoding="utf-8")
    assert "Новая книга" not in index.read_text(encoding="utf-8")

    capsys.readouterr()
    assert _render(state_dir, output_dir) == 0
    assert "review_page_published=yes" in capsys.readouterr().out.splitlines()
    assert index.read_bytes() == review.read_bytes()
    assert "Новая книга" in index.read_text(encoding="utf-8")


# --- The deployed units serve the folder the render publishes into -------------------


def _relative_to_home(path: Path) -> PurePosixPath:
    return PurePosixPath(path.relative_to(Path.home()).as_posix())


def test_the_public_units_bound_folder_is_the_folder_the_render_publishes_into() -> None:
    service = (repository_root() / "deploy" / "server" / "autoscout-review-public.service").read_text(encoding="utf-8")
    bound = re.findall(r"^BindReadOnlyPaths=%h/(\S+)$", service, flags=re.MULTILINE)
    assert str(_relative_to_home(review_page.REVIEW_PAGE_DIR)) in bound


def test_the_caddyfile_root_is_the_folder_the_render_publishes_into() -> None:
    caddyfile = (repository_root() / "deploy" / "server" / "autoscout-review-public.Caddyfile").read_text(
        encoding="utf-8"
    )
    match = re.search(r"^\s*root \* (/home/[^/\s]+)/(\S+)$", caddyfile, flags=re.MULTILINE)
    assert match is not None
    assert PurePosixPath(match.group(2)) == _relative_to_home(review_page.REVIEW_PAGE_DIR)
