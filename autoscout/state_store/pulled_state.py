"""Bring state a pulled commit changed into the SQLite database before a run uses it (#1331).

The run server's database is the State Store; Git keeps its JSON export. A
commit made anywhere else (source onboarding in a worktree, a fix on another
machine) can change the exported files. After the run pulls it, the files no
longer carry the digest the database recorded at its last export, and the
export at the end of the run refuses to write over them: the run is lost
after hours of work (2026-12-05).

The run therefore looks before it opens its store. When the files are as
the last export left them, nothing happens. When they changed since, the
database is rebuilt from them only if that provably loses nothing:

- the database has not changed since that export, so it holds exactly the
  state the export wrote;
- the canonical files are byte-identical to HEAD, so they hold only
  committed state, no hand edit; and
- the digest recorded at that export equals the canonical state of a recent
  commit HEAD descends from, so the export was committed and everything
  after it in the files is commits that came later.

Anything else is refused with a reason, before the run collects anything,
and the doctor names the action as it does today. A rebuild is the same one
``./scripts/state-database rebuild --overwrite`` makes.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from autoscout.state_store import EXPORT_CHANGED_OUTSIDE
from autoscout.state_store import SQLITE_BACKEND
from autoscout.state_store import BackendSelection
from autoscout.state_store import StateStoreError
from autoscout.state_store import inspect_state_store
from autoscout.state_store import rebuild_from_json
from autoscout.state_store import state_database_path
from autoscout.state_store.committed_state import COMMITTED
from autoscout.state_store.committed_state import canonical_digest_at
from autoscout.state_store.committed_state import state_commits
from autoscout.state_store.committed_state import state_files_against_head
from autoscout.state_store.json_backend import stored_state_digest

# Nothing to import: the files are as the last export left them, or the store is not SQLite.
NOT_NEEDED = "not_needed"
# The database was rebuilt from the committed files.
IMPORTED = "imported"
# The files changed since the last export, and a rebuild might lose something.
REFUSED = "refused"

# The database changed after its last export: the run that changed it did not save its state.
REASON_DATABASE_CHANGED = "state_import_database_changed"
# The canonical files differ from HEAD: a hand edit, or uncommitted leftovers.
REASON_FILES_NOT_COMMITTED = "state_import_files_not_committed"
# No recent commit holds the state the database last exported: it may never have been committed.
REASON_EXPORT_NOT_IN_HISTORY = "state_import_export_not_in_history"
# The rebuild failed.
REASON_IMPORT_FAILED = "state_import_failed"

# How many of the newest commits that changed the state directory are searched for the exported state.
COMMITS_SEARCHED = 30


@dataclass(frozen=True)
class PulledStateImport:
    """What the look at the state directory did."""

    status: str
    reason: str = ""
    # The commit whose state the database held, shortened; set when imported.
    exported_commit: str = ""
    # How many commits after it changed the state directory; set when imported.
    commits_imported: int = 0

    def to_dict(self) -> dict[str, Any]:
        detail: dict[str, Any] = {"status": self.status}
        if self.reason:
            detail["reason"] = self.reason
        if self.status == IMPORTED:
            detail["exported_commit"] = self.exported_commit
            detail["commits_imported"] = self.commits_imported
        return detail


def import_pulled_state(state_dir: Path, selection: BackendSelection) -> PulledStateImport:
    """Rebuild the database of *state_dir* from its committed files when that loses nothing.

    *selection* is the backend the run resolved for *state_dir*. Only a
    SQLite store with a recorded export is looked at.
    """
    from autoscout.state_store.sqlite_backend import SqliteStateStore

    if selection.backend != SQLITE_BACKEND:
        return PulledStateImport(NOT_NEEDED)
    try:
        store = SqliteStateStore(state_dir, selection, state_database_path(state_dir, selection))
        recorded = store.recorded_export_digest()
        # The cheap look first: files as the last export left them need nothing (the usual night).
        if recorded is None or stored_state_digest(state_dir) == recorded:
            return PulledStateImport(NOT_NEEDED)
    except (StateStoreError, OSError, ValueError):
        # The run's own store opening reports an unusable database or directory as it does today.
        return PulledStateImport(NOT_NEEDED)
    inspection = inspect_state_store(state_dir, selection)
    if inspection.problem or inspection.export_status != EXPORT_CHANGED_OUTSIDE:
        # A problem is the run's own store opening's to report, as before; any other status needs no import.
        return PulledStateImport(NOT_NEEDED)
    if inspection.change_seq is None or inspection.change_seq != inspection.export_change_seq:
        return PulledStateImport(REFUSED, REASON_DATABASE_CHANGED)
    if state_files_against_head(state_dir).relation != COMMITTED:
        return PulledStateImport(REFUSED, REASON_FILES_NOT_COMMITTED)
    commits = state_commits(state_dir, COMMITS_SEARCHED) or []
    position = next(
        (index for index, commit in enumerate(commits) if canonical_digest_at(state_dir, commit) == recorded), None
    )
    if position is None:
        return PulledStateImport(REFUSED, REASON_EXPORT_NOT_IN_HISTORY)
    try:
        rebuild_from_json(state_dir, overwrite=True, selection=selection, require_canonical=True)
    except (StateStoreError, OSError):
        return PulledStateImport(REFUSED, REASON_IMPORT_FAILED)
    return PulledStateImport(IMPORTED, exported_commit=commits[position][:12], commits_imported=position)
