"""The harness handlers take the fleet's director names from the caller; these bind the coding fleet's."""
from blast.core import items as _items
from blast.harness import handlers as _h

CODING = {"role": "planner", "director_roles": ("planner", "chair")}


def reconcile_idle(task, why=None, **kw):
    return _h.reconcile_idle(task, why, **{**CODING, **kw})


def reconcile_stops(task, running=(), **kw):
    return _h.reconcile_stops(task, running, **{**CODING, **kw})


def wake_reasons(task, role=None, **kw):
    return _h.wake_reasons(task, role, **{"director_roles": CODING["director_roles"], **kw})


def drained_waiting(task, running=(), **kw):
    return _items.drained_waiting(task, running, **{"director_roles": CODING["director_roles"], **kw})
