from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class ExternalIdentity:
    provider: str
    subject: str
    username: str
    email: str | None = None
    display_name: str | None = None


def header(headers: Mapping[str, str], name: str, limit: int = 256) -> str:
    value = str(headers.get(name) or "").strip()
    if len(value) > limit or any(ord(char) < 32 or ord(char) == 127 for char in value):
        return ""
    return value


def username(value: str) -> str:
    value = value.strip()
    if not value or "," in value:
        return ""
    if "@" in value:
        value = value.split("@", 1)[0]
    clean = "".join(char for char in value if char.isalnum() or char in {".", "_", "-"}).strip("._-")
    return clean[:80]


def email(headers: Mapping[str, str], name: str) -> str | None:
    value = header(headers, name, 254)
    return value if value.count("@") == 1 and " " not in value and "," not in value else None


def display_name(headers: Mapping[str, str], name: str) -> str | None:
    return header(headers, name, 200) or None
