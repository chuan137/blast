import shutil
from pathlib import Path
from blast import BlastEngine

# Use local test directory
test_home = Path("./test_blast_home")
if test_home.exists():
    shutil.rmtree(test_home)

blast = BlastEngine(root_dir=str(test_home))

print("1. Pushing events from different workspaces and tasks...")

# Event 1: In repo A
blast.push_event(
    summary="NPU driver crashes if tensor dimension is not a multiple of 64 bytes.",
    category="constraint",
    author="worker-vision",
    workspace="/workspaces/industrial-ai",
    repo="vision-driver",
    task_id="task-quantize",
)

# Event 2: In repo B (different workspace)
blast.push_event(
    summary="Internal gRPC server binds to port 8443 by default.",
    category="config",
    author="worker-backend",
    workspace="/workspaces/cloud-backend",
    repo="api-gateway",
    task_id="task-deploy",
)

# Event 3: In repo A, different task
blast.push_event(
    summary="Camera frame acquisition timeout increased to 15000us.",
    category="observation",
    author="worker-vision",
    workspace="/workspaces/industrial-ai",
    repo="vision-driver",
    task_id="task-camera-init",
)

print("\n2. Querying semantic memory with metadata filtering...")

# Query 1: Filtered to repo "vision-driver", query about tensor alignment
results = blast.query_events(
    query_text="tensor memory alignment issues and buffer padding",
    filter_repo="vision-driver",
    top_k=2,
)

for r in results:
    print(f"[Sim: {r['similarity']:.4f}] Task: {r['metadata']['task_id']} | {r['summary']}")
