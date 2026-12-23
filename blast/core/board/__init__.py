"""Blackboard subsystem — board storage, tasks, items and agent runs.

All public names are re-exported from _bb_src so that existing imports of
``blast.core.blackboard`` continue to work via ``blast.core.board``.
"""
from ._bb_src import (  # noqa: F401
    # module-level helpers
    Summary,
    Task,
    _ITEM_TOKEN,
    _REF_TOKEN,
    _SENTENCE_END,
    _as_next,
    _fmt_change,
    _reply_refs,
    _require_reason,
    _require_summary,
    apply_tag_change,
    entry_text,
    event_text,
    headline,
    mount_approval,
    normalize_tags,
    # main class
    BlackboardMixin,
    # re-exported from items (tests import ItemRejected via blackboard)
    ItemRejected,
)
