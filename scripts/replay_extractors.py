"""Score both extractors against Claude's own transcripts (main + subagents/), replaying into a temp bus.

    uv run python scripts/replay_extractors.py [--projects DIR] [--sessions DIR]

Never touches ~/.blast/bus, cursors or events.jsonl: captures are read only and the old extractor
publishes into a throwaway bus. Sessions without a finished transcript prompt (a live session whose
prompts were injected by /loop, which carry no promptSource) are listed apart and left out of TOTAL."""
import argparse
import collections
import glob
import json
import os
import re
import tempfile

from blast.bus import LocalBus
from blast.extract.extractor import Extractor

n = lambda s: " ".join((s or "").split())
CMD = re.compile(r"\s*(?:<command-message>.*?</command-message>\s*)?<command-name>\s*/?(.*?)</command-name>\s*"
                 r"(?:<command-message>.*?</command-message>\s*)?(?:<command-args>(.*?)</command-args>\s*)?", re.S)


def truth(projects, sid):
    users, queued, subs, typed = [], set(), [], []  # subs: each subagent's first message (the parent's task); typed: main-transcript prompts
    for f in [projects + sid + ".jsonl"] + glob.glob(projects + sid + "/subagents/agent-*.jsonl"):
        sub = "/subagents/" in f
        for line in open(f):
            r = json.loads(line)
            c = (r.get("message") or {}).get("content")
            if r.get("type") == "user" and not r.get("isMeta") and (sub or r.get("promptSource") in ("typed", "suggestion_accepted", "queued")):
                if isinstance(c, list) and any(b.get("type") == "tool_result" for b in c):
                    continue
                t = c if isinstance(c, str) else " ".join(b.get("text", "") for b in c if b.get("type") == "text")
                if t.strip():
                    m = CMD.fullmatch(t.strip())
                    u = n(f"/{m.group(1).strip()} {(m.group(2) or '').strip()}") if m else n(t)
                    users.append(u)
                    if not sub:
                        typed.append(u)
                    if sub and not any(x[0] == f for x in subs):
                        subs.append((f, u))
            elif r.get("type") == "attachment" and r["attachment"].get("type") == "queued_command":
                queued.add(n(r["attachment"]["prompt"]))
    return users, queued, [u for _, u in subs], typed


def labels(T, S, U, TY):
    """Label checks on extracted turns T, given the subagent tasks S, all prompts U and the main-transcript typed prompts TY:
    (subagent tasks no turn marks as parent_task, main-labelled turns that are tasks, typed prompts labelled subagent or parent_task)."""
    tasks = collections.Counter(n(t["user"]) for t in T if t.get("parent_task"))
    bad = [s_ for s_ in S if not (tasks[s_] > 0 and tasks.__setitem__(s_, tasks[s_] - 1) is None)]
    wrong = [n(t["user"]) for t in T if t.get("user") and t.get("source") == "main" and n(t["user"]) in S and S.count(n(t["user"])) and n(t["user"]) not in [u for u in U if u not in S]]
    typed_sub = [n(t["user"]) for t in T if t.get("user") and (t.get("source") == "subagent" or t.get("parent_task")) and n(t["user"]) in TY and n(t["user"]) not in S]
    return bad, wrong, typed_sub


def both(path):
    """One replay through the wired Extractor into a throwaway bus: turns split by their `extractor` field."""
    out = {"turns": [], "textstream": []}
    with tempfile.TemporaryDirectory() as tmp:
        bus = LocalBus(tmp)
        Extractor(bus, session_id="run", agent="claude", textstream=True).replay(path)
        for e in bus.read("extract")[0]:
            if e.type == "turn.extracted":
                out[e.data["extractor"]].append(e.data)
    return out


def session_of(t, fallback):
    return t.get("session_id") or fallback


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--projects", default=os.path.expanduser("~/.claude/projects/-Users-D067954-Claude-blast/"))
    ap.add_argument("--sessions", default=os.path.expanduser("~/.blast/sessions/"))
    a = ap.parse_args()
    by = {"textstream": collections.defaultdict(list), "turns": collections.defaultdict(list)}
    for d in sorted(os.listdir(a.sessions)):
        f = a.sessions + d + "/capture.jsonl"
        if os.path.exists(f):
            for name, turns in both(f).items():
                for t in turns:
                    by[name][session_of(t, d)].append(t)
    out, tot, live = [], {k: collections.Counter() for k in by}, []
    for name, groups in by.items():
        out.append(f"== extractor {name}")
        for sid, T in sorted(groups.items()):
            if not os.path.exists(a.projects + sid + ".jsonl"):
                continue
            U, Q, S, TY = truth(a.projects, sid)
            pool, miss = [n(t["user"]) for t in T if t.get("user")], []
            for u in U:
                pool.remove(u) if u in pool else miss.append(u)
            extra = [e for e in pool if e not in Q]
            bad, wrong, typed_sub = labels(T, S, U, TY)
            loop = [e for e in extra if e.startswith("/loop ")]  # fired by the running /loop itself: no promptSource in the transcript
            extra = [e for e in extra if e not in loop]
            row = f"{sid[:8]} truth={len(U)} turns={len(T)} missing={len(miss)} extra={len(extra)} loop_prompts={len(loop)} parent_task_bad={len(bad)} source_bad={len(wrong)} typed_as_subagent={len(typed_sub)}"
            if not U:  # no typed/queued/accepted prompt in the transcript: a live /loop session
                live.append((name, row, extra))
                continue
            tot[name].update(sessions=1, prompts=len(U), missing=len(miss), extra=len(extra), loop_prompts=len(loop), parent_task_bad=len(bad), source_bad=len(wrong), typed_as_subagent=len(typed_sub))
            out.append(row)
            out += [f"   MISSING: {m[:120]!r}" for m in miss] + [f"   EXTRA: {e[:120]!r}" for e in extra] + [f"   LOOP:  {e[:120]!r}" for e in loop] + [f"   PARENT_TASK NOT MARKED: {b[:100]!r}" for b in bad] + [f"   TYPED LABELLED SUBAGENT: {b[:100]!r}" for b in typed_sub]
        out.append(f"TOTAL {name} {dict(tot[name])}")
    out.append("== left out of TOTAL (transcript has no typed, queued or accepted prompts)")
    out += [f"{name}: {row}" + "".join(f"\n   EXTRA: {e[:100]!r}" for e in extra) for name, row, extra in live]
    print("\n".join(out))


if __name__ == "__main__":
    main()
