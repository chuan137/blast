PLIST  := com.blast.embed
AGENTS := $(HOME)/Library/LaunchAgents
UID_   := $(shell id -u)

.PHONY: embed-install embed-uninstall dev dev-bg dev-stop

WATCH_PID := .watch.pid
WATCH_LOG := /tmp/blast-watch.log

# 1) Embed service on the Mac host (Apple GPU), as a launchd agent; safe to re-run
embed-install:
	cp scripts/$(PLIST).plist $(AGENTS)/
	-launchctl bootout gui/$(UID_)/$(PLIST) 2>/dev/null
	launchctl bootstrap gui/$(UID_) $(AGENTS)/$(PLIST).plist
	@echo "embed service: http://127.0.0.1:8766  (logs: /tmp/blast-embed.log)"

embed-uninstall:
	-launchctl bootout gui/$(UID_)/$(PLIST)
	rm -f $(AGENTS)/$(PLIST).plist

# 2) Build the dashboard image, start it and watch ./blast for edits (Ctrl-C stops)
dev:
	docker compose up --build --watch

# Same, in the background: containers detached, watcher as a daemon (log: $(WATCH_LOG))
dev-bg:
	docker compose up -d --build
	@if [ -f $(WATCH_PID) ] && kill -0 $$(cat $(WATCH_PID)) 2>/dev/null; then echo "watcher already running"; \
	else nohup docker compose watch --no-up > $(WATCH_LOG) 2>&1 & echo $$! > $(WATCH_PID); echo "watching (pid $$(cat $(WATCH_PID)), log $(WATCH_LOG))"; fi

dev-stop:
	-@[ -f $(WATCH_PID) ] && kill $$(cat $(WATCH_PID)) 2>/dev/null; rm -f $(WATCH_PID)
	docker compose down
