"""The evidence gate of ``blast bb report``: test claims against the ``blast bb test run`` results it cites.

A report is refused only when both sides are structured and contradict each other: a ``*_stats`` field that is
nothing but counts, ``exit N`` or "all passed", and the one result file the report cites. Anything else
(free text, several results, an unreadable file, no ref at all) gets a warning and is written as it is.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .forms import ARTIFACT_REF_RE

_MAX_RESULT_BYTES = 1024 * 1024
_CITED = re.compile(r"refs/t\d+/(?:tests/[0-9a-f]+|[\w.@+-]+\.tests)\.json")
_CLAIM = re.compile(
    r"\d+\s*(?:tests? )?(?:passed|failed)\b|\d+\s*个?(?:过|通过|失败)|\ball (?:\d+ )?(?:tests? )?pass(?:ed)?\b"
    r"|\btests? (?:all )?pass(?:ed)?\b|全部通过|测试(?:全部|都)?通过", re.I)
_ALL_PASSED = r"all(?: (?P<total>\d+))?(?: tests?)? pass(?:ed)?|tests? all pass(?:ed)?|(?:全部|所有)(?:测试)?(?:都)?通过|测试全部通过"
_WORDS = {"passed": "passed", "通过": "passed", "过": "passed", "failed": "failed", "失败": "failed",
          "skipped": "skipped", "跳过": "skipped"}
_COUNT = re.compile(r"(\d+)\s*个?\s*(passed|failed|skipped|通过|过|失败|跳过)", re.I)
_EXIT = re.compile(r"(?:exit(?: code)?|退出(?:码)?)\s*[=:]?\s*(\d+)", re.I)


def structured_claim(text: str) -> Optional[Dict[str, Any]]:
    """``{passed, failed, skipped, exit_code, all_passed}`` (those claimed) when every part of ``text`` is a
    count, an exit code or "all passed"; None for anything with other words in it."""
    claim: Dict[str, Any] = {}
    parts = [p.strip() for p in re.split(r"[,;，、；]", text.strip().rstrip(".。")) if p.strip()]
    for part in parts:
        count, code, everything = _COUNT.fullmatch(part), _EXIT.fullmatch(part), re.fullmatch(_ALL_PASSED, part, re.I)
        if count:
            said = {_WORDS[count[2].lower()]: int(count[1])}
        elif code:
            said = {"exit_code": int(code[1])}
        elif everything:  # "all 13 tests passed" claims the count too
            total = everything["total"]
            said = {"all_passed": True, **({"passed": int(total)} if total else {})}
        else:
            return None
        for key, value in said.items():
            if claim.setdefault(key, value) != value:
                return None  # two batches in one line: not one result's counts
    return claim or None


def contradictions(claim: Mapping[str, Any], result: Mapping[str, Any]) -> List[str]:
    """What ``claim`` says that the test result says otherwise; a count the run did not parse says nothing."""
    out = []
    for key, value in claim.items():
        if key == "all_passed":
            if (result.get("failed") or 0) > 0 or result.get("exit_code") != 0:
                out.append(f"claims all passed, the result has failed={result.get('failed')}, "
                           f"exit={result.get('exit_code')}")
        elif result.get(key) is not None and result[key] != value:
            out.append(f"claims {key}={value}, the result has {key}={result[key]}")
    return out


def _result(engine: Any, ref: str) -> Optional[Mapping[str, Any]]:
    try:
        path = engine.resolve_ref_path(ref)
        if path.stat().st_size > _MAX_RESULT_BYTES:
            return None
        res = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RuntimeError):
        return None
    if not isinstance(res, dict) or type(res.get("exit_code")) is not int:
        return None
    counts = (res.get(key) for key in ("passed", "failed", "skipped"))
    return res if all(n is None or type(n) is int for n in counts) else None


def check(engine: Any, summary: Mapping[str, Any], claimed: Mapping[str, Any], form: Mapping[str, Any],
          refs: Sequence[Mapping[str, Any]] = ()) -> Tuple[Optional[str], List[str]]:
    """``(conflict, warnings)`` of a report. ``claimed``: the fields the author wrote; ``form``: those
    plus what the harness filled in (their refs count as cited); ``refs``: the ``--ref`` values."""
    texts = [v for v in form.values() if isinstance(v, str)]
    texts += [str(r.get("value")) for r in refs if isinstance(r, Mapping)]
    cited = list(dict.fromkeys(m for text in texts for m in _CITED.findall(text)))
    stats = {k: v for k, v in claimed.items() if k.endswith("_stats") and isinstance(v, str)}
    said = [str(summary.get("title") or ""), *map(str, summary.get("points") or ()), *stats.values(),
            str(claimed.get("tests") or "")]
    claims = any(_CLAIM.search(text) for text in said) or any(structured_claim(v) for v in stats.values())
    if not claims:
        return None, []
    if not cited:
        return None, ["the report claims test results but cites no tests ref: record the run with "
                      "`blast bb test run` and cite it as `tests: refs/<task>/<key>.tests.json`"]
    # The ``tests:`` line of the tests field names the run the stats summarise; other cited files may be baselines.
    own = [ref for name, ref in ARTIFACT_REF_RE.findall(str(form.get("tests") or "")) if name == "tests"]
    bound = list(dict.fromkeys(own)) or cited
    results = {ref: _result(engine, ref) for ref in bound}
    warnings = [f"cannot read the test result {ref} (missing or malformed): the claim was not checked" for ref, r in results.items() if r is None]
    for field, text in stats.items():
        claim = structured_claim(text)
        if claim is None:
            if re.search(_ALL_PASSED, text, re.I) and any(r and contradictions({"all_passed": True}, r)
                                                          for r in results.values()):
                warnings.append(f"`{field}` says all passed, but a cited test result has failures")
            continue
        found = [f"{ref}: {what}" for ref, r in results.items() if r for what in contradictions(claim, r)]
        if not found:
            continue
        if len(bound) == 1:
            return (f"`{field}` contradicts the cited test result ({'; '.join(found)}). Nothing was written: "
                    f"correct `{field}` or cite the run it describes."), warnings
        warnings.append(f"`{field}` may contradict a cited result, not checked against {len(bound)} results: "
                        + "; ".join(found))
    return None, warnings
