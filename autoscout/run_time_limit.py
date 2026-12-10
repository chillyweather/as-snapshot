"""The longest a weekly run may take while each part stays within its own limit (#1162, #1181).

The scheduled units' ``TimeoutStartSec`` (``deploy/server/autoscout-run.service``)
is set above this figure, 11 hours 28 minutes: the stage budgets, and over up
to three starts (two restarts on new code or a new environment) the code
gate and the Git network commands before the stages, then the two
finalizations' fetch and push, each at its own limit.

The Russian-edition stage (#1181) is not in the figure. Inside the weekly
run it takes only what is left of it, after the time the stages after it
may need, so it never adds to the worst case. Nor is the Ourhouse catalogue
pass after it (#1240): it takes at most its own deadline out of what is left
after the editorial-fit stage and publication, and the Russian-edition stage
leaves it that time.
"""

from __future__ import annotations

# A run starts at most three times: the first start and two restarts.
RUN_STARTS = 3
# Before the stages, each start makes the preflight's fetch and the update's fetch and pull.
GIT_NETWORK_COMMANDS_PER_START = 3
# The run finalizes twice, each time with a fetch and a push.
FINALIZATIONS = 2
GIT_NETWORK_COMMANDS_PER_FINALIZATION = 2


def stage_budgets_seconds() -> float:
    """Every stage budget of one run: sources, then descriptions, adjudication and the other stages."""
    from autoscout import description_adjudication
    from autoscout import description_stage_limits
    from autoscout import editorial_fit_shadow
    from autoscout import isbn_completion
    from autoscout import original_edition_completion
    from autoscout import pm_logline_description
    from autoscout import runtime_budget
    from autoscout import work_age

    return float(
        runtime_budget.WEEKLY_OPERATION_CEILING_SECONDS
        + isbn_completion.STAGE_BUDGET_SECONDS
        + description_stage_limits.GROUNDED_BUDGET_CEILING_SECONDS
        + description_adjudication.ADJUDICATION_STAGE_BUDGET_SECONDS
        + pm_logline_description.STAGE_BUDGET_SECONDS
        + original_edition_completion.STAGE_BUDGET_SECONDS
        + work_age.STAGE_BUDGET_SECONDS
        + editorial_fit_shadow.DEFAULT_STAGE_BUDGET_SECONDS
    )


def start_seconds() -> float:
    """What one start may spend before its stages: the code gate's install and check, and its Git commands."""
    from autoscout import code_gate
    from autoscout import git_envelope

    return float(
        code_gate.INSTALL_TIMEOUT_SECONDS
        + code_gate.CHECK_TIMEOUT_SECONDS
        + GIT_NETWORK_COMMANDS_PER_START * git_envelope.GIT_NETWORK_TIMEOUT_SECONDS
    )


def publication_seconds() -> float:
    """What the finalizations' Git network commands may spend."""
    from autoscout import git_envelope

    return float(FINALIZATIONS * GIT_NETWORK_COMMANDS_PER_FINALIZATION * git_envelope.GIT_NETWORK_TIMEOUT_SECONDS)


def worst_case_seconds() -> float:
    """The longest a run may take while every part stays within its limit: 11 hours 28 minutes."""
    return stage_budgets_seconds() + RUN_STARTS * start_seconds() + publication_seconds()


def _late_reserve_seconds() -> float:
    """The editorial-fit stage's budget and publication: what the run may need after the Housedb catalogue pass."""
    from autoscout import editorial_fit_shadow

    return float(editorial_fit_shadow.DEFAULT_STAGE_BUDGET_SECONDS) + publication_seconds()


def _housedb_catalogue_overhead_seconds() -> float:
    """What the catalogue pass may spend besides its lookups: its tunnel window's start and stop, its access check."""
    from autoscout import housedb_check
    from autoscout import housedb_tunnel

    return float(housedb_tunnel.window_worst_case_seconds() + housedb_check.CHECK_DEADLINE_SECONDS)


def housedb_catalogue_budget_seconds() -> float:
    """The most the Ourhouse catalogue pass may spend (#1240): its window, its access check and its lookups' deadline."""
    from autoscout import housedb_catalogue_stage

    return _housedb_catalogue_overhead_seconds() + float(housedb_catalogue_stage.CATALOGUE_DEADLINE_SECONDS)


def russian_edition_reserve_seconds(*, catalogue_eligible: bool = False) -> float:
    """The time the stages after the Russian-edition stage may need.

    The editorial-fit stage's budget and publication, and the Ourhouse
    catalogue pass's budget (#1240) when that pass will run (Housedb configured
    on the machine, not a resumed operation): a pass that skips takes no time.
    The refresh and the review have no budget of their own and are not in the
    worst case either.
    """
    catalogue = housedb_catalogue_budget_seconds() if catalogue_eligible else 0.0
    return catalogue + _late_reserve_seconds()


def russian_edition_seconds_left(elapsed_this_start: float, *, catalogue_eligible: bool = False) -> float:
    """What the Russian-edition stage may spend, *elapsed_this_start* seconds into the run's current start.

    The current start is the run's last: the earlier starts may have spent
    their share before the stages, counted at its limit. What is left of the
    worst case after this start's elapsed time and the reserve for the
    stages after it is the stage's; never below zero.
    """
    earlier_starts = (RUN_STARTS - 1) * start_seconds()
    left = (
        worst_case_seconds()
        - earlier_starts
        - max(0.0, elapsed_this_start)
        - russian_edition_reserve_seconds(catalogue_eligible=catalogue_eligible)
    )
    return max(0.0, left)


def housedb_catalogue_seconds_left(elapsed_this_start: float) -> float:
    """What the catalogue pass's lookups may spend, *elapsed_this_start* seconds into the run's current start.

    What is left of the worst case after this start's elapsed time, the
    reserve for the stages after the pass, and the pass's own tunnel start
    and stop and access check; never below zero.
    """
    earlier_starts = (RUN_STARTS - 1) * start_seconds()
    left = (
        worst_case_seconds()
        - earlier_starts
        - max(0.0, elapsed_this_start)
        - _late_reserve_seconds()
        - _housedb_catalogue_overhead_seconds()
    )
    return max(0.0, left)


__all__ = [
    "FINALIZATIONS",
    "GIT_NETWORK_COMMANDS_PER_FINALIZATION",
    "GIT_NETWORK_COMMANDS_PER_START",
    "RUN_STARTS",
    "housedb_catalogue_budget_seconds",
    "housedb_catalogue_seconds_left",
    "publication_seconds",
    "russian_edition_reserve_seconds",
    "russian_edition_seconds_left",
    "stage_budgets_seconds",
    "start_seconds",
    "worst_case_seconds",
]
