"""SecretProviderPort keeping secrets out of code, logs, and prompts."""

from __future__ import annotations

from typing import Protocol


class SecretProviderPort(Protocol):
    def get_secret(self, name: str) -> str: ...

    def get_bytes(self, name: str) -> bytes: ...
