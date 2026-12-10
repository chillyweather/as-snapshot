"""Where the editor's review page is served from on the run server, and its publication (#1355).

``deploy/server/autoscout-review.service`` serves this directory over HTTP
(``python3 -m http.server --directory %h/.local/share/autoscout-review``), and
the sandboxed public Caddy service serves the same folder; ``docs/operator/review-page.md``
sets it up. Its only file is ``index.html``, a published copy of the production
review. Anything else put in it would be published, so code that writes private
files refuses this directory (the Housedb rights-request cache, #1241).

The source link, outside the served folder, names the review file that is
published: every render of that file writes a copy of it to ``index.html``.
A copy, not a link, because the public service's sandbox sees only the served
folder, and the render replaces the review file with a new one each time.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

# ``%h/.local/share/autoscout-review`` in the review services: the home of the user they run as.
REVIEW_PAGE_DIR = Path.home() / ".local" / "share" / "autoscout-review"

# A symlink to the production run's ``weekly-review.html``; outside the served folder, so it is never published.
REVIEW_SOURCE_LINK = Path.home() / ".local" / "share" / "autoscout-review-source"

PUBLISHED_PAGE_NAME = "index.html"


def is_published_review(review_html: Path) -> bool:
    """Whether the source link resolves to *review_html*: a missing, dangling or other link means no."""
    link = Path(REVIEW_SOURCE_LINK).expanduser()
    try:
        source = link.resolve(strict=True)
        rendered = Path(review_html).resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    return source == rendered


def publish_review_page(review_html: Path, page_text: str) -> bool:
    """Copy *page_text*, the render of *review_html*, to the served ``index.html`` when it is the published review.

    The copy is written beside the served folder and moved into it in one step,
    so a reader sees the previous complete page or the new one and never a
    partial one, and the temporary file is never served. A failure raises and
    leaves the previous page in place.
    """
    if not is_published_review(review_html):
        return False
    served = Path(REVIEW_PAGE_DIR).expanduser()
    served.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp_name = ""
    try:
        with tempfile.NamedTemporaryFile(
            dir=served.parent, prefix=f".{served.name}.", suffix=".tmp", delete=False
        ) as handle:
            temp_name = handle.name
            handle.write(page_text.encode("utf-8"))
        # Replaces a regular file or a symlink named index.html, never the link's target.
        os.replace(temp_name, served / PUBLISHED_PAGE_NAME)
    finally:
        if temp_name and os.path.lexists(temp_name):
            os.unlink(temp_name)
    return True
