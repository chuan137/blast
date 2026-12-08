"""Close and wake wording of a custom fleet whose director is ``lead`` comes from the task's fleet metadata."""
import json
import os
import shutil
import subprocess

import pytest

from test_fleet_roles_js import PRELUDE, _lead_task

pytestmark = pytest.mark.integration


def _run(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    res = subprocess.run([node, "--input-type=module", "-e", PRELUDE + script],
                         env={**os.environ, "TZ": "UTC"}, capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def _running(task):
    return {**task, "run": "running", "scheduler": True, "fleet_roles": {
        "lead": {"label": "Lead", "verdict_field": ""}, "scout": {"label": "scout", "verdict_field": ""}}}


def test_close_asks_the_custom_director_and_honours_the_fleet_close_mode():
    out = _run(f"const t = {json.dumps(_running(_lead_task()))};\n"
               "const d = {...t, close_mode: 'direct'};\n"
               "console.log(JSON.stringify({mode: closeMode(t), req: closeRequest(t, 'p', false).mode,\n"
               "  direct: closeMode(d), label: label('lead', t), verdict: verdictField('scout', t)}));\n")
    assert out == {"mode": "lead", "req": "lead", "direct": "direct", "label": "Lead", "verdict": ""}


def test_directors_of_two_tasks_do_not_leak_into_each_other():
    out = _run(f"const a = {json.dumps(_lead_task())};\n"
               "const b = {id: 't9', items: [{key: 'planner', role: 'planner'}]};\n"
               "itemsOf(a); itemsOf(b);\n"
               "console.log(JSON.stringify({a: isDirectorItem(a.items[0], a), b: isDirectorItem(b.items[0], b),\n"
               "  cross: isDirectorItem(b.items[0], a)}));\n")
    assert out == {"a": True, "b": True, "cross": False}


def test_waking_a_role_less_branch_names_the_custom_director():
    task = _lead_task()
    task["items"].append({**task["items"][1], "key": "br", "role": None, "parent": None, "state": "waiting"})
    out = _run(f"const t = {json.dumps(task)};\n"
               "console.log(JSON.stringify(branchReplyTargets(t, 'br').filter(x => x.key === 'br')));\n")
    assert out == [{"key": "br", "role": "lead", "title": "Wake lead for this branch"}]
