from __future__ import annotations

from typing import Mapping
from .identity import ExternalIdentity, display_name, email, header, username


def extract(headers: Mapping[str, str], user_header: str) -> ExternalIdentity | None:
    raw_name = header(headers, "Remote-User")
    name = username(raw_name)
    if not name:
        return None
    return ExternalIdentity(
        provider="authelia",
        subject=raw_name,
        username=name,
        email=email(headers, "Remote-Email"),
        display_name=display_name(headers, "Remote-Name"),
    )
