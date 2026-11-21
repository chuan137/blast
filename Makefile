PLIST  := com.blast.embed
AGENTS := $(HOME)/Library/LaunchAgents
UID_   := $(shell id -u)

.PHONY: embed-install embed-uninstall dev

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
