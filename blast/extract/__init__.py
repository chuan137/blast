"""Extractor: capture an agent's model traffic and publish it on the bus as agent turns.

Modules:
    apis        read Anthropic / OpenAI requests and replies (streams or JSON)
    turns       ``TurnAssembler``: per-conversation, model calls -> condensed agent turns
    extractor   ``Extractor``: capture (live or replayed logs) -> bus events
    proxy       stdlib capture proxy and ``wrap`` (run an agent through it)

Events go to the ``extract`` channel; ``turn.extracted`` is what blast.pipeline consumes.
Design: docs/design/extract-pipeline.md.
"""
from .apis import Message, Part, Response, parse_response, request_messages, response_text
from .extractor import CHANNEL, Extractor
from .proxy import CaptureProxy, new_session_id, serve, start_proxy, wrap
from .turns import Turn, TurnAssembler

__all__ = ["CHANNEL", "CaptureProxy", "Extractor", "Message", "Part", "Response", "Turn", "TurnAssembler",
           "new_session_id", "parse_response", "request_messages", "response_text", "serve", "start_proxy",
           "wrap"]
