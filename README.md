# blast

File-backed shared memory and task queue for multi-agent workflows.

- **Events**: append-only JSONL log of observations with metadata
  (workspace, repo, task, author) and a sentence embedding. Queries filter on
  metadata, then rank by cosine similarity.
- **Tasks**: append-only task log with atomic claims (`flock`), leases,
  dependencies and completion.

All state lives in `$BLAST_HOME` (default `~/.blast`).

## Setup

```bash
./setup.sh          # uv sync + download all-MiniLM-L6-v2 into the HF cache
uv run pytest       # ~1s; real-model tests run only if the model is cached
```

## Usage

```python
from blast import BlastEngine

blast = BlastEngine()
blast.push_event("NPU needs 64-byte aligned tensors", category="constraint", repo="vision-driver")
blast.query_events("tensor padding", filter_repo="vision-driver", top_k=3)

blast.register_task("quantize", "Quantize the model", dependencies=["export"])
task = blast.claim_task("worker-1", lease_secs=300)
blast.complete_task(task["task_id"], "worker-1", {"artifact": "model.rknn"})
```

## Embedding server

Loading the model costs a few seconds per process. For many short-lived
agents, run one server that keeps the model in memory:

```bash
uv run blast-embed-server            # http://127.0.0.1:8765, localhost only
```

`BlastEngine()` picks the backend automatically:

| `BLAST_EMBED_URL` | Backend |
|---|---|
| unset | the server on 127.0.0.1:8765 if it is running, else in-process |
| `local` | always in-process |
| `http://host:port` | always that server; errors if it is down |

Task operations never load a model.

HTTP API (usable from any language):

```
GET  /health -> {"status": "ok", "model": "all-MiniLM-L6-v2", "dim": 384}
POST /embed  {"texts": ["..."]} -> {"model": ..., "dim": 384, "embeddings": [[...]]}
```

Every event stores the model id it was embedded with; queries skip events from
a different model, so switching models never mixes incompatible vectors.
