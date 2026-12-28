PLIST  := com.blast.server
AGENTS := $(HOME)/Library/LaunchAgents
UID_   := $(shell id -u)

.PHONY: install uninstall

# 1) The whole server on the Mac host (dashboard + embedding on the GPU + agents), as a launchd agent that
#    restarts itself when blast/*.py changes. Safe to re-run.
install:
	cp scripts/$(PLIST).plist $(AGENTS)/
	@launchctl bootout gui/$(UID_)/$(PLIST) 2>/dev/null || true
	@sleep 2   # bootout returns before the old instance is gone; bootstrap right away fails with error 5
	launchctl bootstrap gui/$(UID_) $(AGENTS)/$(PLIST).plist
	@echo "blast server: http://127.0.0.1:8765  (logs: /tmp/blast-server.log)"

restart:
	@launchctl bootout gui/$(UID_)/$(PLIST) 2>/dev/null || true
	@sleep 2
	launchctl bootstrap gui/$(UID_) $(AGENTS)/$(PLIST).plist
	@echo "blast server restarted: http://127.0.0.1:8765"

uninstall:
	-launchctl bootout gui/$(UID_)/$(PLIST)
	rm -f $(AGENTS)/$(PLIST).plist
