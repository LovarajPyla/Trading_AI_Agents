"""Environment-backed secret provider keeping values out of code, repr, and logs."""

from __future__ import annotations

import os
import secrets


class MissingSecretError(RuntimeError):
    """Raised when a required secret environment variable is absent."""


class EnvSecretProvider:
    """Reads secrets exclusively from environment variables."""

    def __init__(self, *, allow_dev_ephemeral: bool = False) -> None:
        self._allow_dev_ephemeral = allow_dev_ephemeral
        self._ephemeral_cache: dict[str, str] = {}

    def get_secret(self, name: str) -> str:
        val = os.environ.get(name, "").strip()
        if val:
            return val
        if self._allow_dev_ephemeral:
            if name not in self._ephemeral_cache:
                self._ephemeral_cache[name] = secrets.token_hex(32)
            return self._ephemeral_cache[name]
        raise MissingSecretError(f"Required secret environment variable '{name}' is not set")

    def get_bytes(self, name: str) -> bytes:
        raw = self.get_secret(name)
        return raw.encode("utf-8")

    def known_secret_values(self) -> list[str]:
        """Return currently loaded non-empty secret values for logger redaction only."""
        vals = list(self._ephemeral_cache.values())
        for k in (
            "OWNER_SIGNING_KEY",
            "OWNER_APPROVAL_KEY",
            "ACTOR_SIGNING_KEY",
            "AUDIT_SIGNING_KEY",
            "ANTHROPIC_API_KEY",
            "OPENAI_API_KEY",
            "GEMINI_API_KEY",
            "BROKER_API_KEY",
            "BROKER_API_SECRET",
            "TRADING_FIRM_OWNER_TOKEN",
        ):
            v = os.environ.get(k, "").strip()
            if v:
                vals.append(v)
        return vals

    def __repr__(self) -> str:
        return f"EnvSecretProvider(allow_dev_ephemeral={self._allow_dev_ephemeral})"
