"""Contributor roles and title suffixes a ranking source declares (Issue #1277, ADR 0025).

Some lists print contributor roles inside the author field (``황현필 저``,
``林 真理子【著】``) and the series name at the end of the title.  A
``ranking-table`` source may declare how those values are written, and the
row parser applies the declaration once, so every consumer of a row reads the
same clean values.

Nothing is inferred.  A role is matched as a whole word against three declared
lists: author roles are kept, ignored roles are dropped, and an excluded role
drops the row.  A role in no list, or a field the declared format does not
cover, is an error of that row and is never guessed.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from autoscout.ranking_identity import RANKING_IDENTITY_URL_TEMPLATE_FIELD
from autoscout.ranking_identity import ranking_identity_declared
from autoscout.ranking_request import RANKING_REQUEST_METHOD_FIELD
from autoscout.ranking_request import ranking_request_from_source
from autoscout.ranking_response import RANKING_RESPONSE_HTML_FIELD
from autoscout.ranking_response import ranking_response_field

RANKING_AUTHOR_ROLE_FORMAT_FIELD = "ranking_author_role_format"
RANKING_AUTHOR_ROLES_FIELD = "ranking_author_roles"
RANKING_AUTHOR_IGNORED_ROLES_FIELD = "ranking_author_ignored_roles"
RANKING_AUTHOR_EXCLUDED_ROLES_FIELD = "ranking_author_excluded_roles"
RANKING_TITLE_SUFFIXES_FIELD = "ranking_title_suffixes"

TRAILING_WORD = "trailing-word"
LENTICULAR_BRACKET = "lenticular-bracket"
RANKING_AUTHOR_ROLE_FORMATS: tuple[str, ...] = (TRAILING_WORD, LENTICULAR_BRACKET)

_ROLE_LIST_FIELDS = (
    RANKING_AUTHOR_ROLES_FIELD,
    RANKING_AUTHOR_IGNORED_ROLES_FIELD,
    RANKING_AUTHOR_EXCLUDED_ROLES_FIELD,
)
RANKING_CONTRIBUTOR_FIELDS: tuple[str, ...] = (
    RANKING_AUTHOR_ROLE_FORMAT_FIELD,
    *_ROLE_LIST_FIELDS,
    RANKING_TITLE_SUFFIXES_FIELD,
)

# Class names the extractor's copy of the page uses for its heading and clean rows.
RANKING_MODEL_INPUT_CLASSES = frozenset(
    {"heading", "ranking-row", "rank", "title", "author", "identifier", "detail-link"}
)
# The clean author display; grounding compares the ordered names joined with it.
AUTHOR_SEPARATOR = " / "

_MAX_REPORTED_ROLE_CHARS = 40
_TRAILING_WORD_NAME_SEPARATOR_RE = re.compile(r"[,，、]")
_FOREIGN_FORM_RE = re.compile(r"〈[^〈〉]*〉|＜[^＜＞]*＞")
# Dropped only where it ends a name, so the name stays one run of printed text.
_ENDING_FOREIGN_FORMS_RE = re.compile(rf"(?:(?:{_FOREIGN_FORM_RE.pattern})\s*)+(?=[【/／]|\Z)")
_LENTICULAR_ROLE_RE = re.compile(r"【([^【】]*)】")
# One name with the roles printed directly after it, up to a separator outside the brackets.
_LENTICULAR_SEGMENT_RE = re.compile(r"(?P<name>[^/／【】]*)(?P<roles>(?:【[^【】]*】\s*)*)(?P<end>[/／]|$)")


@dataclass(frozen=True)
class RowContributors:
    """What one raw author field states under a source's declarations."""

    author: str = ""
    excluded: bool = False
    error: str = ""


@dataclass(frozen=True)
class RankingContributorDeclaration:
    """A source's validated contributor-role and title-suffix declarations."""

    role_format: str = ""
    author_roles: frozenset[str] = frozenset()
    ignored_roles: frozenset[str] = frozenset()
    excluded_roles: frozenset[str] = frozenset()
    title_suffixes: tuple[str, ...] = ()

    @classmethod
    def from_source(cls, source: Mapping[str, Any]) -> RankingContributorDeclaration:
        """Read the declarations; an unusable one raises ``ValueError``."""
        role_format = source.get(RANKING_AUTHOR_ROLE_FORMAT_FIELD) or ""
        if not isinstance(role_format, str) or role_format not in ("", *RANKING_AUTHOR_ROLE_FORMATS):
            raise ValueError(
                f"{RANKING_AUTHOR_ROLE_FORMAT_FIELD} must be one of: {', '.join(RANKING_AUTHOR_ROLE_FORMATS)}"
            )
        roles = {field: _declared_values(source, field) for field in _ROLE_LIST_FIELDS}
        if not role_format:
            declared = [field for field, values in roles.items() if values]
            if declared:
                raise ValueError(f"{', '.join(declared)} requires {RANKING_AUTHOR_ROLE_FORMAT_FIELD}")
        elif not roles[RANKING_AUTHOR_ROLES_FIELD]:
            raise ValueError(f"{RANKING_AUTHOR_ROLE_FORMAT_FIELD} requires at least one {RANKING_AUTHOR_ROLES_FIELD}")
        every_role = [role for values in roles.values() for role in values]
        if len(set(every_role)) != len(every_role):
            raise ValueError("ranking author roles must not repeat within or across the role lists")
        # A declared role the format can never read would look like coverage and match nothing.
        unreadable = r"[\s/]" if role_format == TRAILING_WORD else r"[【】]"
        for role in every_role:
            if re.search(unreadable, role):
                raise ValueError(f"ranking author role {role!r} is not one whole role word of {role_format}")
        return cls(
            role_format=role_format,
            author_roles=frozenset(roles[RANKING_AUTHOR_ROLES_FIELD]),
            ignored_roles=frozenset(roles[RANKING_AUTHOR_IGNORED_ROLES_FIELD]),
            excluded_roles=frozenset(roles[RANKING_AUTHOR_EXCLUDED_ROLES_FIELD]),
            title_suffixes=tuple(sorted(_declared_values(source, RANKING_TITLE_SUFFIXES_FIELD), key=len, reverse=True)),
        )

    def contributors(self, raw_author: str, *, author_optional: bool = False) -> RowContributors:
        """Return the clean author display, exclusion or error of one raw author field.

        An empty field states no contributor; whether a row may carry no author
        stays the ``ranking_author_optional`` decision.
        """
        if not self.role_format or not raw_author.strip():
            return RowContributors(author=raw_author)
        read = self._trailing_word_groups if self.role_format == TRAILING_WORD else self._lenticular_groups
        groups, printed_roles, error = read(raw_author)
        # Excluded wins over every error: the row is out either way.
        if any(role in self.excluded_roles for role in printed_roles):
            return RowContributors(excluded=True)
        if error:
            return RowContributors(error=error)
        names = [name for role, role_names in groups if role in self.author_roles for name in role_names]
        if not names and not author_optional:
            return RowContributors(error="no contributor with an author role")
        return RowContributors(author=AUTHOR_SEPARATOR.join(names))

    def title(self, title: str) -> str:
        """Return *title* without one declared suffix at its end, after whitespace."""
        for suffix in self.title_suffixes:
            if title.endswith(f" {suffix}"):
                stem = title[: -len(suffix)].rstrip()
                if stem:
                    return stem
        return title

    def _unknown_role_error(self, role: str) -> str:
        if role in self.author_roles or role in self.ignored_roles or role in self.excluded_roles:
            return ""
        return f"unknown contributor role '{role[:_MAX_REPORTED_ROLE_CHARS]}'"

    def _trailing_word_groups(self, raw: str) -> tuple[list[tuple[str, list[str]]], list[str], str]:
        groups: list[tuple[str, list[str]]] = []
        printed_roles: list[str] = []
        error = ""
        for group in raw.split("/"):
            *words, role = group.split() or [""]
            printed_roles.append(role)
            names = [name.strip() for name in _TRAILING_WORD_NAME_SEPARATOR_RE.split(" ".join(words))]
            error = error or (self._unknown_role_error(role) if role else "a contributor group is empty")
            if not error and not all(names):
                error = f"contributor role '{role}' has no name"
            groups.append((role, names))
        return groups, printed_roles, error

    def _lenticular_groups(self, raw: str) -> tuple[list[tuple[str, list[str]]], list[str], str]:
        text = _ENDING_FOREIGN_FORMS_RE.sub(" ", raw)
        # A bracket inside a foreign form is not a role, wherever the form stands.
        printed_roles = [_words(role) for role in _LENTICULAR_ROLE_RE.findall(_FOREIGN_FORM_RE.sub(" ", raw))]
        groups: list[tuple[str, list[str]]] = []
        # Names printed without their own role, waiting for the next role of the field.
        waiting: list[str] = []
        position = 0
        while True:
            segment = _LENTICULAR_SEGMENT_RE.match(text, position)
            if segment is None:
                return groups, printed_roles, "contributor brackets cannot be read"
            name = _words(segment["name"])
            if not name or re.search(r"[〈〉＜＞]", name):
                return groups, printed_roles, "a contributor name is missing or cannot be read"
            waiting.append(name)
            roles = [_words(role) for role in _LENTICULAR_ROLE_RE.findall(segment["roles"])]
            if len(roles) > 1:
                return groups, printed_roles, "a contributor name has more than one role"
            if roles:
                error = self._unknown_role_error(roles[0])
                if error:
                    return groups, printed_roles, error
                groups.append((roles[0], waiting))
                waiting = []
            if not segment["end"]:
                break
            position = segment.end()
        if waiting and printed_roles:
            return groups, printed_roles, "a contributor name follows the last role"
        if waiting:
            # A field that prints no role at all names authors.
            groups.append((next(iter(self.author_roles)), waiting))
        return groups, printed_roles, ""


def _words(value: str) -> str:
    return " ".join(value.split())


def _declared_values(source: Mapping[str, Any], field: str) -> list[str]:
    raw = source.get(field)
    if raw is None or raw == []:
        return []
    if not isinstance(raw, list) or any(not isinstance(value, str) or not value.strip() for value in raw):
        raise ValueError(f"{field} must contain non-empty strings")
    values = [_words(value) for value in raw]
    if len(set(values)) != len(values):
        raise ValueError(f"{field} must not repeat a value")
    return values


def ranking_contributors_declared(source: Mapping[str, Any]) -> bool:
    """Return whether this source declares roles or title suffixes."""
    return any(source.get(field) not in (None, "", []) for field in RANKING_CONTRIBUTOR_FIELDS)


def validate_ranking_contributor_declaration(source: Mapping[str, Any]) -> str:
    """Return the declaration error of the role and suffix fields, if any."""
    try:
        declaration = RankingContributorDeclaration.from_source(source)
    except ValueError as exc:
        return str(exc)
    # The values are read from declared row fields, so without them the declaration cleans nothing.
    if declaration.role_format:
        for field in ("ranking_row_selector", "ranking_author_selector"):
            if not str(source.get(field, "")).strip():
                return f"{RANKING_AUTHOR_ROLE_FORMAT_FIELD} requires {field}"
    if declaration.title_suffixes:
        for field in ("ranking_row_selector", "ranking_title_selector"):
            if not str(source.get(field, "")).strip():
                return f"{RANKING_TITLE_SUFFIXES_FIELD} requires {field}"
    if ranking_contributors_declared(source):
        conflict = _raw_row_route_field(source)
        if conflict:
            return f"ranking contributor roles and title suffixes cannot be combined with {conflict}"
        colliding = _colliding_reporting_date_classes(source)
        if colliding:
            return (
                "ranking contributor roles and title suffixes cannot be combined with a "
                f"ranking_reporting_date_selector that uses the class names of the clean rows: {', '.join(colliding)}"
            )
    return ""


def _colliding_reporting_date_classes(source: Mapping[str, Any]) -> list[str]:
    """Return the reporting-date classes the extractor could not tell from the clean rows, if any."""
    selector = str(source.get("ranking_reporting_date_selector") or "")
    classes = [part.strip().removeprefix(".") for part in selector.split(">")]
    return [name for name in classes if name.casefold() in RANKING_MODEL_INPUT_CLASSES]


def _raw_row_route_field(source: Mapping[str, Any]) -> str:
    """Return the declared field that shows the extractor raw rows, or containers the clean rows lack, if any."""
    if ranking_request_from_source(source).is_post:
        return f"{RANKING_REQUEST_METHOD_FIELD} POST"
    if ranking_response_field(source):
        return RANKING_RESPONSE_HTML_FIELD
    if ranking_identity_declared(source):
        return RANKING_IDENTITY_URL_TEMPLATE_FIELD
    return "entry_scope_selector" if str(source.get("entry_scope_selector") or "").strip() else ""


def foreign_ranking_contributor_error(source: Mapping[str, Any]) -> str:
    """Return the error of a role or suffix declared where no ranking row is read, if any."""
    family = str(source.get("contract_family", "")).strip().casefold()
    if family == "ranking-table":
        return ""
    if not family and source.get("metadata_ranking_table") is True:
        # The ranking contract check reaches a legacy table only through its row selector.
        row_selector = str(source.get("ranking_row_selector", "")).strip()
        return "" if row_selector else validate_ranking_contributor_declaration(source)
    declared = [field for field in RANKING_CONTRIBUTOR_FIELDS if source.get(field) not in (None, "", [])]
    return f"{', '.join(declared)} requires the ranking-table contract" if declared else ""
