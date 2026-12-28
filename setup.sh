#!/usr/bin/env bash
# Create the development .venv with uv (blast editable + dev deps) and pre-download the embedding model.
# This is the development setup: then `make dev` and `uv run pytest` use the working tree.
# For a production deployment run `make install` instead.
set -euo pipefail
cd "$(dirname "$0")"

command -v uv >/dev/null || { echo "uv not found: brew install uv  (or: curl -LsSf https://astral.sh/uv/install.sh | sh)"; exit 1; }

uv sync   # creates .venv from uv.lock; installs the project editable + the dev group

# Pre-fetch all-MiniLM-L6-v2 (~90MB) into the Hugging Face cache and sanity-check it
uv run python - <<'PY'
from sentence_transformers import SentenceTransformer
m = SentenceTransformer("all-MiniLM-L6-v2")
v = m.encode("hello", normalize_embeddings=True)
print(f"model ok: dim={len(v)} norm={float((v**2).sum())**0.5:.3f}")
PY

echo "Done. Develop with: make dev and uv run pytest. Deploy to production with: make install (again after each update)."
