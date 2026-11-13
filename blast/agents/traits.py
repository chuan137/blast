"""The role -> RoleTraits mapping that ``add`` and ``report_item`` validate items against.

One place for the built-in roles, so the scheduler (``Scheduler.roles``) and an agent's
``blast bb report`` (a separate process that cannot ask the scheduler) agree on which roles
exist, which write, which direct, and which models each allows:

    explorer, implementer, reviewer   the step roles (core.plans.DEFAULT_STEP_ROLES)
    planner                           directs ``planned`` tasks
    human                             a question or task for a person; never started
"""
from __future__ import annotations

from typing import Dict, Iterable, Optional

from ..core.items import HUMAN_ROLE, RoleTraits
from ..core.plans import DEFAULT_STEP_ROLES, PLAN_ROLES_ENV
from . import PLANNER

# Set in a director run's environment: the worker roles the server actually runs, comma-separated.
AVAILABLE_ROLES_ENV = PLAN_ROLES_ENV


def default_role_traits(available: Optional[Iterable[str]] = None) -> Dict[str, RoleTraits]:
    """The built-in roles and their traits. ``available`` limits the step roles to those named
    (a server that runs only some workers); the planner and ``human`` are always included."""
    keep = None if available is None else set(available)
    out: Dict[str, RoleTraits] = {name: RoleTraits(writes=r.writes, models=frozenset(r.models))
                                  for name, r in DEFAULT_STEP_ROLES.items() if keep is None or name in keep}
    out[PLANNER] = RoleTraits(directs="planned")
    out[HUMAN_ROLE] = RoleTraits()
    return out


__all__ = ["AVAILABLE_ROLES_ENV", "default_role_traits"]
