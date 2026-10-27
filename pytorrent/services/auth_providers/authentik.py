from __future__ import annotations

from typing import Mapping
from .identity import ExternalIdentity, display_name, email, header, username


def extract(headers: Mapping[str, str], user_header: str) -> ExternalIdentity | None:
    name = username(header(headers, "X-authentik-username"))
    uid = header(headers, "X-authentik-uid")
    if not name or not uid or "," in uid or any(char.isspace() for char in uid):
        return None
    return ExternalIdentity(
        provider="authentik",
        subject=uid,
        username=name,
        email=email(headers, "X-authentik-email"),
        display_name=display_name(headers, "X-authentik-name"),
    )
