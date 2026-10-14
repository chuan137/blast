"""Demo: push a few events and run a filtered semantic query.

    uv run python examples/demo.py
"""
import tempfile

from blast import BlastEngine

with tempfile.TemporaryDirectory() as home:
    blast = BlastEngine(root_dir=home)

    print("1. Pushing events from different workspaces and tasks...")
    blast.push_event(
        summary="NPU driver crashes if tensor dimension is not a multiple of 64 bytes.",
        category="constraint",
        author="worker-vision",
        workspace="/workspaces/industrial-ai",
        repo="vision-driver",
        task_id="task-quantize",
    )
    blast.push_event(
        summary="Internal gRPC server binds to port 8443 by default.",
        category="config",
        author="worker-backend",
        workspace="/workspaces/cloud-backend",
        repo="api-gateway",
        task_id="task-deploy",
    )
    blast.push_event(
        summary="Camera frame acquisition timeout increased to 15000us.",
        category="observation",
        author="worker-vision",
        workspace="/workspaces/industrial-ai",
        repo="vision-driver",
        task_id="task-camera-init",
    )

    print("\n2. Querying semantic memory with metadata filtering...")
    results = blast.query_events(
        query_text="tensor memory alignment issues and buffer padding",
        filter_repo="vision-driver",
        top_k=2,
    )
    for r in results:
        print(f"[Sim: {r['similarity']:.4f}] Task: {r['metadata']['task_id']} | {r['summary']}")
