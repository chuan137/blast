"""The role -> RoleTraits mapping that ``add`` and ``report_item`` validate items against.

One place for the built-in roles, so the scheduler (``Scheduler.roles``) and an agent's
``blast bb report`` (a separate process that cannot ask the scheduler) agree on which roles
exist, which write, which direct, and which models each allows:

    explorer, implementer, reviewer   the worker roles (core.items.DEFAULT_STEP_ROLES)
    planner                           directs ``planned`` tasks
    human                             a question or task for a person; never started
"""
from __future__ import annotations

from pathlib import Path
from typing import Dict, Iterable, Optional

from ..core.fleet import FleetDef, load_project_fleet
from ..core.items import DEFAULT_STEP_ROLES, HUMAN_ROLE, PLAN_ROLES_ENV, RoleTraits
from . import PLANNER

# Set in a director run's environment: the worker roles the server actually runs, comma-separated.
AVAILABLE_ROLES_ENV = PLAN_ROLES_ENV


def default_role_traits(available: Optional[Iterable[str]] = None) -> Dict[str, RoleTraits]:
    """The built-in roles and their traits. ``available`` limits the worker roles to those named
    (a server that runs only some workers); the planner and ``human`` are always included."""
    keep = None if available is None else set(available)
    out: Dict[str, RoleTraits] = {name: RoleTraits(writes=r.writes, models=frozenset(r.models), freeze_diff=r.freeze_diff)
                                  for name, r in DEFAULT_STEP_ROLES.items() if keep is None or name in keep}
    out[PLANNER] = RoleTraits(directs="planned")
    out[HUMAN_ROLE] = RoleTraits()
    return out


def fleet_role_traits(fleet: FleetDef, available: Optional[Iterable[str]] = None) -> Dict[str, RoleTraits]:
    """Role -> ``RoleTraits`` from ``fleet``, optionally filtered to ``available`` worker roles."""
    return fleet.role_traits(available)


def project_role_traits(home: Optional[Path] = None, project_id: Optional[str] = None, *,
                        available: Optional[Iterable[str]] = None) -> Dict[str, RoleTraits]:
    """Role -> ``RoleTraits`` for ``project_id`` in ``home`` (default: built-in ``coding`` fleet)."""
    return load_project_fleet(home, project_id).role_traits(available)


__all__ = ["AVAILABLE_ROLES_ENV", "default_role_traits", "fleet_role_traits", "project_role_traits"]
