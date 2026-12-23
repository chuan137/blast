"""Blackboard subsystem — board storage, tasks, items and agent runs."""
from ._types import Summary, Task, _ITEM_TOKEN, _REF_TOKEN, _SENTENCE_END  # noqa: F401
from ._text import (  # noqa: F401
    _as_next, _fmt_change, _reply_refs, _require_reason, _require_summary,
    apply_tag_change, entry_text, event_text, headline, mount_approval, normalize_tags,
)
from ._fold import write_locked_many  # noqa: F401  (monkeypatch target used by tests)
from .mixin import BlackboardMixin  # noqa: F401
from ..items import ItemRejected  # noqa: F401  (re-exported; tests import via blackboard)
