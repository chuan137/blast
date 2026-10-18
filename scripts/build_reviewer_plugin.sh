#!/usr/bin/env bash
# Build the blast-reviewer Claude Code plugin.
#
#   scripts/build_reviewer_plugin.sh          -> dist/blast-reviewer/ and dist/blast-reviewer-<version>.zip
#   scripts/build_reviewer_plugin.sh --check  validate the source only, write nothing
#
# Source: blast/reviewer/plugin/ (shipped inside the Python package, which uses it
# directly by default; the build is for distributing the plugin on its own).
#
# The version comes from pyproject.toml, so the plugin always matches the blast
# it drives. Load the result with either form:
#   claude --plugin-dir dist/blast-reviewer ...
#   claude --plugin-dir dist/blast-reviewer-<version>.zip ...
# or point the reviewer at it: BLAST_REVIEWER_PLUGIN=dist/blast-reviewer-<version>.zip
# (without that, `python -m blast.reviewer` uses blast/reviewer/plugin straight from the package).
set -euo pipefail
cd "$(dirname "$0")/.."

NAME=blast-reviewer
SRC=blast/reviewer/plugin
OUT=dist/$NAME
CHECK_ONLY=0
[[ "${1:-}" == "--check" ]] && CHECK_ONLY=1

PY=${PYTHON:-python3}
command -v "$PY" >/dev/null || { echo "build: $PY not found" >&2; exit 1; }

VERSION=$("$PY" - <<'PY'
import re, pathlib
m = re.search(r'(?m)^version\s*=\s*"([^"]+)"', pathlib.Path("pyproject.toml").read_text())
print(m.group(1) if m else "0.0.0")
PY
)

# --- validate the source --------------------------------------------------
"$PY" - "$SRC" "$NAME" <<'PY'
import json, pathlib, re, sys
src, name = pathlib.Path(sys.argv[1]), sys.argv[2]
errors = []

def load(rel):
    p = src / rel
    try:
        return json.loads(p.read_text())
    except FileNotFoundError:
        errors.append(f"missing {p}")
    except json.JSONDecodeError as e:
        errors.append(f"{p}: invalid JSON ({e})")

manifest = load(".claude-plugin/plugin.json") or {}
if manifest.get("name") != name:
    errors.append(f"plugin.json name {manifest.get('name')!r} != {name!r}")

hooks = (load("hooks/hooks.json") or {}).get("hooks", {})
for event, groups in hooks.items():
    for g in groups:
        for h in g.get("hooks", []):
            if h.get("type") != "command" or not h.get("command"):
                errors.append(f"hooks.json {event}: hook needs type=command and a command")

skills = sorted((src / "skills").glob("*/SKILL.md"))
if not skills:
    errors.append("no skills/*/SKILL.md")
for s in skills:
    fm = re.match(r"---\n(.*?)\n---\n", s.read_text(), re.S)
    meta = dict(re.findall(r"(?m)^(\w+):\s*(.+)$", fm.group(1))) if fm else {}
    if meta.get("name") != s.parent.name:
        errors.append(f"{s}: frontmatter name {meta.get('name')!r} != directory {s.parent.name!r}")
    if not meta.get("description"):
        errors.append(f"{s}: frontmatter needs a description")

# the Stop hook runs `python -m blast.reviewer hook-stop`
for mod in ("blast/reviewer/__main__.py", "blast/reviewer/hook.py"):
    if not pathlib.Path(mod).exists():
        errors.append(f"{mod} missing (the Stop hook runs it)")

if errors:
    print("build: invalid plugin source:\n  " + "\n  ".join(errors), file=sys.stderr)
    sys.exit(1)
print(f"source ok: {len(skills)} skill(s), hooks: {', '.join(hooks) or 'none'}")
PY

if command -v claude >/dev/null 2>&1; then
  claude plugin validate "$SRC" >/dev/null && echo "claude plugin validate: ok"
fi

[[ $CHECK_ONLY == 1 ]] && exit 0

# --- assemble -------------------------------------------------------------
rm -rf "$OUT"
mkdir -p dist
cp -R "$SRC" "$OUT"
find "$OUT" \( -name .DS_Store -o -name __pycache__ \) -prune -exec rm -rf {} +

"$PY" - "$OUT/.claude-plugin/plugin.json" "$VERSION" <<'PY'
import json, sys
path, version = sys.argv[1], sys.argv[2]
m = json.load(open(path))
m["version"] = version
open(path, "w").write(json.dumps(m, indent=2) + "\n")
PY

ZIP=dist/$NAME-$VERSION.zip
rm -f "$ZIP"
# plugin files at the archive root, as --plugin-dir <zip> expects
"$PY" - "$OUT" "$ZIP" <<'PY'
import pathlib, sys, zipfile
root, dest = pathlib.Path(sys.argv[1]), sys.argv[2]
with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
    for p in sorted(root.rglob("*")):
        if p.is_file():
            z.write(p, p.relative_to(root).as_posix())
PY

echo "built $OUT (v$VERSION)"
echo "built $ZIP"
