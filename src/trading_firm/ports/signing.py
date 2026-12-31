"""Signature verification port — OrderGate holds only the public key verifier."""

from __future__ import annotations

from typing import Protocol


class SignatureVerifierPort(Protocol):
    """Verifies detached asymmetric signatures (e.g. Ed25519) using a public key only."""

    def verify(self, message: bytes, signature_hex: str) -> bool: ...
