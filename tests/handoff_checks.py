"""Shared checks for the handoff note (``refs/<task>/handoff-<stem>.md``, t217 handoff-note plan).

The file name is the spec's fixed interface: ``file_stem`` of the item key, so ``impl/review`` becomes
``impl+review``. Tests read the note's four parts by position (done, unresolved and blocked, refs to read
first, next step), never by their heading wording."""
import re
from typing import Any, Dict, List

# A Markdown heading, or a line that is only a bold label.
_HEADING = re.compile(r"^(?:#{1,6}[ \t]+\S.*|\*\*[^*\n]+\*\*:?)[ \t]*$", re.MULTILINE)


def note_path(engine, stem: str, task: str = "t1"):
    return engine.refs_dir(task) / f"handoff-{stem}.md"


def parts(text: str) -> List[str]:
    """The bodies of the note's last four headed sections, in file order: done, unresolved and blocked,
    refs to read first, next step. Fails the caller when there are fewer than four headed sections."""
    marks = list(_HEADING.finditer(text))
    bodies = [text[m.end():(marks[i + 1].start() if i + 1 < len(marks) else len(text))].strip()
              for i, m in enumerate(marks)]
    assert len(bodies) >= 4, f"expected four headed parts, found {len(bodies)}:\n{text}"
    return bodies[-4:]


def priorities(text: str) -> Dict[str, str]:
    """{ref value: priority} of the note's ref lines, in file order; a ref listed twice fails the caller."""
    rows = re.findall(r"^- (P[1-3]) `([^`]+)`", text, re.MULTILINE)
    assert len({v for _, v in rows}) == len(rows), f"a ref is listed twice:\n{text}"
    return {v: p for p, v in rows}


def record_id(state: Dict[str, Any], action: str, item: str = None) -> str:
    """The id of the latest record of ``action`` (for ``item`` when given) on the task's board."""
    rows = [e for e in state["entries"] if e.get("action") == action and (item is None or e.get("item") == item)]
    return rows[-1]["id"]
