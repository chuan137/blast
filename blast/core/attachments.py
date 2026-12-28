"""Files attached to a task's ``refs/``: the name check, the save, the sidecar meta and the type.

An attachment ``refs/<task>/shot.png`` has its meta beside it in ``shot.png.meta.json``. The HTTP
upload and ``blast bb ref --attach`` both save through here. A file's type comes from its name alone,
never from what an uploader claims."""
from __future__ import annotations

import json
import mimetypes
from pathlib import Path
from typing import Any, Dict, Tuple

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_DESCRIPTION_CHARS = 2000
META_SUFFIX = ".meta.json"
_MAX_META_BYTES = 64 * 1024
_MAX_NAME_BYTES = 200  # leaves room for "-<n>" and META_SUFFIX in a 255-byte file name

IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
               ".gif": "image/gif", ".svg": "image/svg+xml"}
_TEXT_SUFFIXES = frozenset(
    ".md .markdown .diff .patch .log .txt .json .jsonl .csv .tsv .py .js .mjs .ts .tsx .jsx .toml .ini .cfg "
    ".yml .yaml .sh .bash .zsh .html .xml .css .sql .go .rs .java .rb .c .h .cpp .hpp".split())


def check_name(name: str) -> str:
    """``name`` if it is a plain, visible file name that is not a meta sidecar; ValueError otherwise."""
    if (not name or name.startswith(".") or Path(name).name != name or "\\" in name or not name.isprintable()
            or name.lower().endswith(META_SUFFIX) or len(name.encode()) > _MAX_NAME_BYTES):
        raise ValueError(f"invalid attachment filename: {name!r}")
    return name


def meta_path(path: Path) -> Path:
    return path.with_name(path.name + META_SUFFIX)


def classify(path: Path) -> Tuple[str, str]:
    """``(kind, mime type)`` by suffix: kind is image, text or binary (any unknown suffix)."""
    suffix = path.suffix.lower()
    if suffix in IMAGE_TYPES:
        return "image", IMAGE_TYPES[suffix]
    guessed = mimetypes.guess_type(path.name)[0]
    if suffix in _TEXT_SUFFIXES:
        return "text", guessed or "text/plain"
    return "binary", guessed or "application/octet-stream"


def read_meta(path: Path) -> Dict[str, str]:
    """The text fields of ``path``'s sidecar; {} when it has none or it cannot be read."""
    side = meta_path(path)
    try:
        if side.is_symlink() or not side.is_file() or side.stat().st_size > _MAX_META_BYTES:
            return {}
        data = json.loads(side.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, str)}


def describe(path: Path) -> Dict[str, Any]:
    """kind, mime_type, size, description and original_name of a file, without reading its content."""
    kind, mime = classify(path)
    meta = read_meta(path)
    return {"kind": kind, "mime_type": mime, "size": path.stat().st_size,
            "description": meta.get("description", ""), "original_name": meta.get("original_name") or path.name}


def save(refs_dir: Path, name: str, data: bytes, description: str = "") -> Dict[str, Any]:
    """Create ``refs_dir/name`` and its sidecar, never over an existing file: a taken name becomes
    ``name-2.ext``. A failed save leaves neither. ValueError for a refused name, size or directory."""
    check_name(name)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError(f"attachments must be at most {MAX_FILE_BYTES // (1024 * 1024)} MiB")
    description = "".join(c for c in " ".join(description.split()) if c.isprintable())
    if len(description) > MAX_DESCRIPTION_CHARS:
        raise ValueError(f"description must be at most {MAX_DESCRIPTION_CHARS} characters")
    if refs_dir.is_symlink():
        raise ValueError(f"refusing linked refs directory for {refs_dir.parent.name}")
    refs_dir.mkdir(parents=True, exist_ok=True)
    stem, suffix = Path(name).stem, Path(name).suffix
    n = 1
    while True:
        target = refs_dir / (name if n == 1 else f"{stem}-{n}{suffix}")
        n += 1
        if meta_path(target).exists() or meta_path(target).is_symlink():
            continue
        try:
            stream = target.open("xb")
        except FileExistsError:
            continue
        created = [target]
        try:
            with stream:
                stream.write(data)
            meta = {"mime_type": classify(target)[1], "original_name": name, "description": description,
                    "size": len(data)}
            with meta_path(target).open("x", encoding="utf-8") as side:
                created.append(meta_path(target))
                json.dump(meta, side, ensure_ascii=False)
        except BaseException:
            for path in created:
                path.unlink(missing_ok=True)
            raise
        return {"filename": target.name, "kind": classify(target)[0], **meta}
