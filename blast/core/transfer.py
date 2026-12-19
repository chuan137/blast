"""Derive handoffs from durable messages. No second mutable item state."""
from collections import defaultdict

from .items import directors_of, flow_gates, folded, is_container, is_director_item, stored_state


def _root_of(items, key, directors):
    seen = set()
    while key in items and key not in seen:
        seen.add(key)
        parent = items[key].get("parent")
        if parent not in items:
            break
        parent_item = items[parent]
        # (t195) Check container FIRST: a director turn with children IS the thread root.
        # is_container is now director-role + has-children (no flow_id requirement), so a
        # planner@n that dispatched children qualifies and we jump up to it.
        if is_container(parent_item, items, directors):
            key = parent  # parent is a container — it IS the thread root
            break
        if is_director_item(parent_item, directors):
            break  # parent is a director turn with no children — stay at current key
        key = parent
    return key


def thread_root(task, key, items=None):
    """The root of ``key``'s thread: the one scope rule shared by wakes and work changes."""
    return _root_of(folded(task) if items is None else items, key, directors_of(task))


def _recipient(items, key):
    return ((items.get(key) or {}).get("delegated_for") or {}).get("item") or key


def _targets(why):
    return [s["key"] for group in ("stops", "blocked") for s in why.get(group) or ()
            if isinstance(s, dict) and s.get("key")] + list(why.get("dead_ends") or ())


def review_targets(task, items, key):
    """What the review ``key`` is about, for flow gates and legacy delegates alike: ``(scope, targets)``."""
    gate = next((g for g in flow_gates(task.get("entries") or ()) if g["reviewer"] == key), None)
    if gate:
        return gate["scope"], list(gate["targets"])
    return "step", [_recipient(items, key)]


def project(task, items=None):
    """Project one decision onto all recipients, keeping parallel siblings independent."""
    if items is None:
        items = folded(task)
    directors = directors_of(task)
    decisions, pins, active = {}, {}, {}
    scopes = defaultdict(list)
    issues = defaultdict(dict)
    records = {}
    delegated = {}
    gates = flow_gates(task.get("entries") or ())
    cards = {g["card"]: g for g in gates}
    fixing = {}
    for key, it in items.items():
        why = it.get("wake") or it.get("why") or {}
        roots = [why.get("scope"), *(why.get("scopes") or ()), *_targets(why)]
        scopes[key] = list(dict.fromkeys(_root_of(items, k, directors) for k in roots if k in items))
    for row in task.get("entries") or ():
        key, act = row.get("item"), row.get("action")
        rid = row.get("id")
        records[rid] = row
        if act == "FLOW_LOOP":
            fixing[(row.get("flow_id"), row.get("gate_key"))] = row.get("fix") or []
        if key not in items:
            continue
        if act == "DELEGATE" and row.get("delegated_for"):
            delegated[key] = row["delegated_for"]["item"]
        target = delegated.get(key, key)
        if act == "REPORT":
            retry = row.get("retry") or ()
            for dest in retry:
                if dest in items:
                    decisions[dest] = row
                    root = _root_of(items, dest, directors)
                    if root not in scopes[key]:
                        scopes[key].append(root)
            for dest, states in (row.get("dispositions") or {}).items():
                issues[dest].update(states)
            if row.get("findings_for"):  # a flow review: each finding stays with its targets
                for dest in row["findings_for"]:
                    if row["verdict"] == "fail":
                        issues[dest][rid] = "still_open"
                    elif row["verdict"] == "pass":
                        for issue, state in issues[dest].items():
                            if state == "still_open" and records[issue]["item"] == key:
                                issues[dest][issue] = "verified"
            elif row.get("verdict") == "pass":
                settled = {s["item"] for s in row.get("settle") or () if s.get("item")}
                for dest in settled | {target}:
                    for issue, state in issues[dest].items():
                        if state == "still_open" and records[issue]["item"] == key:
                            issues[dest][issue] = "verified"
            elif row.get("verdict") in ("fail", "max", "stop"):
                issues[target][rid] = "still_open"
            pins.pop(key, None)
        elif act == "RETRY" and not row.get("comment"):
            # a retry of a gate's card is the ruling for the items it reopens
            gate = cards.get(key)
            reopened = row.get("targets") or (gate and fixing.get((gate["flow_id"], gate["gate_key"]))) or []
            for dest in [key, *reopened]:
                if row.get("prompt"):
                    decisions[dest] = row
                pins[dest] = list(row.get("pins") or ())
        elif act == "HUMAN_REPLY" and not any(row.get(k) for k in ("open", "agent", "reject")):
            decisions[target] = row
        elif act in ("YIELD", "BLOCKED"):
            pins.pop(key, None)
    for key, it in items.items():
        dest = _recipient(items, key)
        if dest != key and stored_state(it) in ("open", "running"):
            active[dest] = key
        if stored_state(it) in ("open", "running"):
            for dest in _targets(it.get("wake") or it.get("why") or {}):
                if (items.get(dest) or {}).get("review_state") == "planner":
                    active[dest] = key
    result = {}
    for key, it in items.items():
        target = _recipient(items, key)
        ruling = decisions.get(target)
        states = issues[target]
        _, targets = review_targets(task, items, key)
        if targets != [target]:  # a flow reviewer reads every target's findings and the latest ruling
            states = {rid: s for t in targets for rid, s in issues[t].items()}
            order = list(records)
            ruling = max((decisions[t] for t in (*targets, key) if t in decisions),
                         key=lambda r: order.index(r.get("id")), default=None)
        recipient = active.get(key, key)
        owner = items[recipient].get("role")
        if it.get("review_state") in ("human", "planner") and key not in active:
            owner, recipient = it["review_state"], None
        if stored_state(it) in ("done", "dropped"):
            owner, recipient = None, None
        result[key] = dict(owner=owner, recipient=recipient, target=target,
                           ruling=ruling, ruling_id=(ruling or {}).get("id"),
                           open=[records[i] for i, state in reversed(states.items()) if state == "still_open"],
                           dispositions=dict(states), pins=pins.get(key, []), scopes=scopes[key])
    return result


def for_work(task, key, items, gits, last_start=-1):
    from .board_diff import message_diff

    cards = project(task, items)
    card = cards.get(key)
    if card is None:
        return {}
    why = items[key].get("wake") or items[key].get("why") or {}
    targets = [cards[k] for k in dict.fromkeys(_targets(why)) if k in cards and k != key]
    if targets:
        card = {**card, "open": [issue for c in targets for issue in c["open"]],
                "dispositions": {rid: status for c in targets for rid, status in c["dispositions"].items()}}
    directors = directors_of(task)
    root = _root_of(items, key, directors)
    roots = set(card["scopes"] or [root])
    members = {k for k in items if _root_of(items, k, directors) in roots or roots.intersection(cards[k]["scopes"])}
    shelf = []
    latest = set()
    for rec in reversed(task.get("entries") or ()):
        k = rec.get("item")
        if k not in members or rec.get("action") not in ("REPORT", "HUMAN_REPLY", "BLOCKED", "YIELD"):
            continue
        entry = {name: rec[name] for name in ("item", "summary", "form", "refs") if name in rec}
        entry["report"] = rec.get("id")
        if rec["action"] == "REPORT" and k not in latest and k in gits:
            entry["git"] = gits[k]
            latest.add(k)
        shelf.append(entry)
    result = {**card, "shelf": shelf, "scope": next(iter(roots)) if len(roots) == 1 else None}
    if last_start >= 0:
        entries = task["entries"]
        before = next((r["id"] for r in reversed(entries[:last_start]) if r.get("kind") == "msg"), None)
        after = next((r["id"] for r in reversed(entries[last_start:]) if r.get("kind") == "msg"), None)
        if before and after:
            # Include direct dependencies across branches, never unrelated siblings of those dependencies.
            relevant = members.union(items[key].get("after") or ())
            result["changes"] = message_diff(task, f"{before}..{after}", members=relevant)
    return result
