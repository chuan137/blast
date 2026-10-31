#!/usr/bin/env bash
# Reset the blast demo to its starting state:
#   - ~/blast-demo/repo  : a fresh git repo with the buggy slugify + its failing tests
#   - ~/blast-demo/home  : an empty blast home with project "demo" and the auto task t1
#
#   scripts/reset_demo.sh            # reset (refuses while blast-server is running)
#   scripts/reset_demo.sh --force    # reset even if a server is running (stop it first!)
#   DEMO_DIR=/some/where scripts/reset_demo.sh
#
# Then:  cd ~/blast-demo/repo && uv run --project ~/Claude/blast blast-server --port 8766
set -euo pipefail

BLAST_SRC="$(cd "$(dirname "$0")/.." && pwd)"
DEMO="${DEMO_DIR:-$HOME/blast-demo}"
HOME_DIR="$DEMO/home"
REPO="$DEMO/repo"
PROJECT=demo
BLAST=(uv run --quiet --project "$BLAST_SRC" blast --home "$HOME_DIR")

if [[ "${1:-}" != "--force" ]] && pgrep -f "blast-server|blast.server" >/dev/null; then
  echo "blast-server is running: stop it first (or pass --force)." >&2
  exit 1
fi

# Sanity: only ever delete inside a directory that is clearly a blast demo.
case "$DEMO" in
  ""|"/"|"$HOME") echo "refusing to reset '$DEMO'" >&2; exit 1 ;;
esac

echo "== resetting $DEMO"
rm -rf "$HOME_DIR" "$REPO"
mkdir -p "$HOME_DIR" "$REPO"

# -- repo: the bug is a per-character substitution (double dashes, dashes at the ends)
cat > "$REPO/slug.py" <<'PY'
import re
def slugify(text):
    text = text.strip().lower()
    return re.sub(r"[^a-z0-9]", "-", text)
PY
cat > "$REPO/test_slug.py" <<'PY'
from slug import slugify
def test_spaces():
    assert slugify("Hello  World") == "hello-world"
def test_punct():
    assert slugify("Hi, there!") == "hi-there"
PY
printf '__pycache__/\n.pytest_cache/\n' > "$REPO/.gitignore"
git -C "$REPO" init -q
git -C "$REPO" add -A
git -C "$REPO" -c user.name=demo -c user.email=demo@example.com commit -q -m init

# -- blast home: project + the task the planner picks up
"${BLAST[@]}" project init "$PROJECT" --root "$REPO" --repo repo >/dev/null
"${BLAST[@]}" bb declare "Why slugify gives double dashes" \
  --project "$PROJECT" \
  --target "Explain why test_slug.py fails and state the exact fix; do not change the code" \
  --budget 3 --tag auto --auto --max-cost 2 >/dev/null

echo "== done. task board:"
"${BLAST[@]}" bb ls --project "$PROJECT" 2>/dev/null || true
echo
echo "start:  cd $REPO && uv run --project $BLAST_SRC blast-server --port 8766"
