PLIST  := com.blast.server
AGENTS := $(HOME)/Library/LaunchAgents
UID_   := $(shell id -u)

.PHONY: dev install restart uninstall

SERVICE   := gui/$(UID_)/$(PLIST)
STOP_WAIT := 150

# bootout can return before the old instance is gone (bootstrap then fails with error 5), so wait for both
# the service and its process to disappear. The server gets BLAST_STOP_GRACE to finish its live runs.
define stop_service
	@pid=$$(launchctl print $(SERVICE) 2>/dev/null | awk '$$1 == "pid" {print $$3; exit}'); \
	launchctl bootout $(SERVICE) 2>/dev/null || true; \
	n=0; while launchctl print $(SERVICE) >/dev/null 2>&1 || { [ -n "$$pid" ] && kill -0 $$pid 2>/dev/null; }; do \
		n=$$((n + 1)); \
		[ $$n -le $(STOP_WAIT) ] || { echo "old server still running after $(STOP_WAIT)s" >&2; exit 1; }; \
		sleep 1; \
	done
endef

# Development: the server in the foreground from the editable .venv, restarted when a .py file under blast/
# changes. It shares port 8765 and the blast home with the production server, so only one of them can run.
# Override for a second, throwaway server: BLAST_HOME=/tmp/h make dev PORT=18765 ARGS="--no-agents --no-embed"
PORT := 8765
ARGS :=

dev:
	@python3 -c 'import socket, sys; sys.exit(socket.socket().connect_ex(("127.0.0.1", $(PORT))) == 0)' || \
		{ echo "port $(PORT) is in use: stop the production server first (make uninstall), then run make dev" >&2; exit 1; }
	BLAST_STOP_GRACE=90 BLAST_PROGRESS_INTERVAL=180 uv run --with watchfiles watchfiles --filter python \
		--sigint-timeout 120 'blast-server --host 0.0.0.0 --port $(PORT) --learn $(ARGS)' blast

# Production. 1) The whole server on the Mac host (dashboard + embedding on the GPU + agents), as a launchd agent that
#    runs the installed copy of this repo. Run it again to deploy an update. Safe to
#    re-run. A failed install stops here and leaves the running server alone.
install:
	rm -rf build   # setuptools would pack files deleted since the last build from here
	uv tool install --force --reinstall-package blast .
	test -x "$$(plutil -extract ProgramArguments.0 raw scripts/$(PLIST).plist)"
	cp scripts/$(PLIST).plist $(AGENTS)/
	$(stop_service)
	launchctl bootstrap gui/$(UID_) $(AGENTS)/$(PLIST).plist
	@echo "blast server: http://127.0.0.1:8765  (logs: /tmp/blast-server.log)"

restart:
	$(stop_service)
	launchctl bootstrap gui/$(UID_) $(AGENTS)/$(PLIST).plist
	@echo "blast server restarted: http://127.0.0.1:8765"

uninstall:
	-launchctl bootout gui/$(UID_)/$(PLIST)
	rm -f $(AGENTS)/$(PLIST).plist
