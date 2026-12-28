PLIST  := com.blast.server
AGENTS := $(HOME)/Library/LaunchAgents
UID_   := $(shell id -u)

.PHONY: install uninstall

SERVICE   := gui/$(UID_)/$(PLIST)
STOP_WAIT := 150

# 1) The whole server on the Mac host (dashboard + embedding on the GPU + agents), as a launchd agent that
#    runs the installed copy of this repo. Run it again after any change to code, data/ or static/. Safe to
#    re-run. A failed install stops here and leaves the running server alone.
#    bootout can return before the old instance is gone (bootstrap then fails with error 5), so wait for both
#    the service and its process to disappear.
install:
	rm -rf build   # setuptools would pack files deleted since the last build from here
	uv tool install --force --reinstall-package blast .
	test -x "$$(plutil -extract ProgramArguments.0 raw scripts/$(PLIST).plist)"
	cp scripts/$(PLIST).plist $(AGENTS)/
	@pid=$$(launchctl print $(SERVICE) 2>/dev/null | awk '$$1 == "pid" {print $$3; exit}'); \
	launchctl bootout $(SERVICE) 2>/dev/null || true; \
	n=0; while launchctl print $(SERVICE) >/dev/null 2>&1 || { [ -n "$$pid" ] && kill -0 $$pid 2>/dev/null; }; do \
		n=$$((n + 1)); \
		[ $$n -le $(STOP_WAIT) ] || { echo "old server still running after $(STOP_WAIT)s" >&2; exit 1; }; \
		sleep 1; \
	done
	launchctl bootstrap gui/$(UID_) $(AGENTS)/$(PLIST).plist
	@echo "blast server: http://127.0.0.1:8765  (logs: /tmp/blast-server.log)"

uninstall:
	-launchctl bootout gui/$(UID_)/$(PLIST)
	rm -f $(AGENTS)/$(PLIST).plist
