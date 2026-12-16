"""A bounded Markdown front matter summary shared by report writers and ref readers."""
import json
import re
from typing import Optional

import yaml

HEADER_CHARS = 2048
SUMMARY_CHARS = 200


def ref_header(text: str, *, strict: bool = False) -> Optional[str]:
    """Validate newly authored headers. Old and externally written files remain readable."""
    sample = text[:HEADER_CHARS].replace("\r\n", "\n")
    if not sample.startswith("---\n"):
        return None
    end = re.search(r"(?m)^---[ \t]*$", sample[4:])
    content = sample[4:4 + end.start()] if end else sample[4:]
    if not re.search(r"(?m)^(title|description)\s*:", content):
        return None
    try:
        if not end:
            raise ValueError(f"close ref header with --- within {HEADER_CHARS} characters")
        # Inspect scalar nodes only. Never construct objects or expand nested aliases.
        node = yaml.compose(content, Loader=yaml.BaseLoader)
        fields = {}
        if isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                if isinstance(key, yaml.ScalarNode) and key.value in ("title", "description"):
                    if key.value in fields or not isinstance(value, yaml.ScalarNode):
                        raise ValueError(f"expected a single text value for {key.value}")
                    fields[key.value] = " ".join(value.value.split())
        if not fields.get("title") or not fields.get("description"):
            raise ValueError("ref header needs a nonempty title and description")
        summary = f"{fields['title']} — {fields['description']}"
        if len(summary) > SUMMARY_CHARS:
            raise ValueError(f"ref header title — description exceeds {SUMMARY_CHARS} characters")
        return summary
    except (yaml.YAMLError, RecursionError, ValueError) as exc:
        if strict:
            if isinstance(exc, ValueError):
                raise
            raise ValueError("invalid YAML in ref header") from exc
        return None


def document(title: str, description: str, body: str) -> str:
    """Quote generated scalar values so punctuation cannot change the YAML structure."""
    label = json.dumps(title, ensure_ascii=False)
    detail = json.dumps(description, ensure_ascii=False)
    return f"---\ntitle: {label}\ndescription: {detail}\n---\n\n{body}"
