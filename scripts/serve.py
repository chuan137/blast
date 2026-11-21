"""Run blast-server and restart it when a .py file changes, once the files have been quiet for
RESTART_DELAY seconds (so saving several files, or a branch switch, restarts it once).

Used by scripts/com.blast.server.plist; set BLAST_WATCH_DIR / BLAST_RESTART_DELAY to override."""
import os
import sys

from watchfiles import PythonFilter, run_process

DELAY_MS = int(float(os.environ.get("BLAST_RESTART_DELAY", "5")) * 1000)

if __name__ == "__main__":
    cmd = " ".join(sys.argv[1:]) or "blast-server --host 127.0.0.1 --port 8765"
    run_process(os.environ.get("BLAST_WATCH_DIR", "blast"), target=cmd, target_type="command",
                watch_filter=PythonFilter(),
                step=DELAY_MS,              # quiet time after the last change before restarting
                debounce=max(DELAY_MS * 6, 30000))  # but never wait longer than this for a burst
