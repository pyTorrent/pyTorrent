from __future__ import annotations

from typing import Mapping
from . import authelia, authentik, proxy, tinyauth
from .identity import ExternalIdentity


PROVIDERS = {
    "tinyauth": tinyauth.extract,
    "authelia": authelia.extract,
    "authentik": authentik.extract,
    "proxy": proxy.extract,
}


def extract_identity(provider: str, headers: Mapping[str, str], user_header: str) -> ExternalIdentity | None:
    adapter = PROVIDERS.get(provider)
    return adapter(headers, user_header) if adapter else None
