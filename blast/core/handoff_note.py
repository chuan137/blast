"""Helpers for identifying legacy handoff note filenames in ``refs/<task>/``."""
from __future__ import annotations

import hashlib
import re


def file_stem(key: str) -> str:
    """The file name stem of item ``key``, one per key, also where the file system ignores case.
    A lower-case key stays readable (``/`` becomes ``+``); any other carries a hash after ``=``."""
    if len(key) <= 80 and re.fullmatch(r"[a-z0-9._@/-]+", key):
        return key.replace("/", "+")
    slug = re.sub(r"[^a-z0-9._-]", "_", key.lower())[:80]
    return f"{slug}={hashlib.sha256(key.encode()).hexdigest()[:12]}"


def is_note_file(name: str) -> bool:
    """Whether ``name``, relative to a task's refs directory, is a legacy handoff note."""
    return name.startswith("handoff-") and name.endswith(".md") and "/" not in name
