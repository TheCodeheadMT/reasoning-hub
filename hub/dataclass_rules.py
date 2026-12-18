"""The data rule: which class a request has, and where that class may go.

Everything here is plain code. Open-Jev can only raise a class, never lower one.
"""

import json
import re
import unicodedata
from enum import IntEnum


class DataClass(IntEnum):
    PUBLIC = 0
    INTERNAL = 1
    PII = 2
    CUI = 3

    @property
    def label(self) -> str:
        return self.name.lower()

    @classmethod
    def parse(cls, value: str) -> "DataClass":
        try:
            return cls[value.strip().upper()]
        except KeyError:
            raise ValueError(f"unknown data class {value!r}; use public, internal, pii or cui") from None


class PolicyError(Exception):
    """The data rule forbids this request."""


# These lean toward false alarms: a false alarm only keeps a request local.
_PATTERNS = [
    (DataClass.CUI, "cui_marking", re.compile(r"\bCUI//|\bCUI\b|controlled unclassified information", re.I)),
    (DataClass.PII, "ssn", re.compile(r"(?<!\d)\d{3}[-. ]?\d{2}[-. ]?\d{4}(?!\d)")),
    (DataClass.PII, "phone_or_id", re.compile(r"(?<!\d)(?:\+?1[-. ]?)?\(?\d{3}\)?[-. ]{0,2}\d{3}[-. ]?\d{4}(?!\d)")),
    (DataClass.PII, "email", re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")),
]


def normalize(text: str) -> str:
    """Undo look-alike characters that would hide a number or address from the patterns."""
    out = []
    for char in unicodedata.normalize("NFKC", text):
        category = unicodedata.category(char)
        if category == "Cf":  # zero-width and other invisible characters
            continue
        out.append("-" if category == "Pd" else " " if category == "Zs" else char)
    return "".join(out)


def detect(text: str) -> tuple[DataClass, str]:
    text = normalize(text)
    for data_class, name, pattern in _PATTERNS:
        if pattern.search(text):
            return data_class, name
    return DataClass.PUBLIC, "none"


def _content_text(content) -> tuple[str, bool]:
    """Return the text of a message and whether it holds anything we cannot read."""
    if content is None:
        return "", False
    if isinstance(content, str):
        return content, False
    parts, opaque = [], False
    for part in content:
        if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
            parts.append(part["text"])
        else:
            opaque = True
    return "".join(parts), opaque


def render(body: dict) -> tuple[str, bool]:
    """Flatten everything that would be sent to a model, plus whether part of it is unreadable."""
    lines, opaque = [], False
    for message in body["messages"]:
        text, hidden = _content_text(message.get("content"))
        opaque |= hidden
        lines.append(f"{message.get('role')}: {text}")
        extra = {k: v for k, v in message.items() if k not in ("role", "content")}
        if extra:
            lines.append(json.dumps(extra, ensure_ascii=False))
    for key in ("tools", "tool_choice", "response_format", "stop"):
        if body.get(key) is not None:
            lines.append(json.dumps(body[key], ensure_ascii=False))
    return "\n".join(lines), opaque


def classify(declared: DataClass, body: dict) -> tuple[DataClass, str]:
    text, opaque = render(body)
    found, reason = detect(text)
    if opaque and found < DataClass.PII:
        found, reason = DataClass.PII, "unreadable_content"
    return (found, reason) if found > declared else (declared, "declared")


def require_external_allowed(data_class: DataClass, body: dict) -> None:
    """Last check before data leaves. It trusts nothing decided earlier and rescans the body."""
    if classify(data_class, body)[0] is not DataClass.PUBLIC:
        raise PolicyError("only public data may go to an external model")
