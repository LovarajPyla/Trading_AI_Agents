"""Ed25519 signature verifier (server/OrderGate) and local owner-side signer helper.

Security boundary:
- ``Ed25519SignatureVerifier`` holds ONLY the 32-byte raw public key; it cannot sign.
- ``Ed25519OwnerSigner`` is for local owner-side tooling/CLI/tests ONLY and must NEVER
  be injected into ``OrderGate``, ``CEOAgent``, or any department agent.
"""

from __future__ import annotations

import base64
import os
from datetime import datetime

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
    load_pem_public_key,
)

from trading_firm.domain.auth import approval_signing_bytes, compute_order_digest
from trading_firm.domain.types import ApprovedOrder, OrderRequest


class Ed25519SignatureVerifier:
    """Public-key-only Ed25519 verifier implementing ``SignatureVerifierPort``."""

    def __init__(self, public_key: Ed25519PublicKey) -> None:
        self._public_key = public_key

    @classmethod
    def from_raw_bytes(cls, raw: bytes) -> Ed25519SignatureVerifier:
        return cls(Ed25519PublicKey.from_public_bytes(raw))

    @classmethod
    def from_base64(cls, b64: str) -> Ed25519SignatureVerifier:
        cleaned = b64.strip()
        if cleaned.startswith("-----BEGIN"):
            key = load_pem_public_key(cleaned.encode("utf-8"))
            if not isinstance(key, Ed25519PublicKey):
                raise ValueError("PEM public key is not an Ed25519 key")
            return cls(key)
        raw = base64.b64decode(cleaned)
        return cls.from_raw_bytes(raw)

    @classmethod
    def from_env(cls, env_var: str = "TRADING_FIRM_OWNER_PUBLIC_KEY") -> Ed25519SignatureVerifier | None:
        val = os.environ.get(env_var, "").strip()
        if not val:
            return None
        return cls.from_base64(val)

    def public_key_bytes(self) -> bytes:
        return self._public_key.public_bytes(Encoding.Raw, PublicFormat.Raw)

    def public_key_base64(self) -> str:
        return base64.b64encode(self.public_key_bytes()).decode("ascii")

    def verify(self, message: bytes, signature_hex: str) -> bool:
        try:
            sig = bytes.fromhex(signature_hex)
            self._public_key.verify(sig, message)
            return True
        except (ValueError, InvalidSignature):
            return False


class Ed25519OwnerSigner:
    """Local owner-side Ed25519 signer (private key stays strictly on owner's device)."""

    def __init__(self, private_key: Ed25519PrivateKey) -> None:
        self._private_key = private_key

    @classmethod
    def generate(cls) -> Ed25519OwnerSigner:
        return cls(Ed25519PrivateKey.generate())

    @classmethod
    def from_base64(cls, b64: str) -> Ed25519OwnerSigner:
        raw = base64.b64decode(b64.strip())
        return cls(Ed25519PrivateKey.from_private_bytes(raw))

    def private_key_base64(self) -> str:
        raw = self._private_key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
        return base64.b64encode(raw).decode("ascii")

    def public_key_base64(self) -> str:
        raw = self._private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        return base64.b64encode(raw).decode("ascii")

    def verifier(self) -> Ed25519SignatureVerifier:
        return Ed25519SignatureVerifier(self._private_key.public_key())

    def sign_bytes(self, message: bytes) -> str:
        return self._private_key.sign(message).hex()

    def sign_approval(
        self,
        *,
        approval_id: str,
        order: OrderRequest,
        owner_id: str,
        approved_at: datetime,
        expires_at: datetime,
        mode: str = "paper",
        account: str = "paper_default",
        valid_from: datetime | None = None,
    ) -> ApprovedOrder:
        if not approval_id or not owner_id:
            raise ValueError("approval_id and owner_id must be non-empty")
        effective_from = valid_from if valid_from is not None else approved_at
        if expires_at <= effective_from:
            raise ValueError("expires_at must be after valid_from")
        digest = compute_order_digest(order)
        msg = approval_signing_bytes(
            approval_id=approval_id,
            order_digest=digest,
            mode=mode,
            account=account,
            approved_by=owner_id,
            approved_at=approved_at,
            valid_from=effective_from,
            expires_at=expires_at,
        )
        sig = self.sign_bytes(msg)
        return ApprovedOrder(
            approval_id=approval_id,
            order=order,
            order_digest=digest,
            approved_by=owner_id,
            approved_at=approved_at,
            expires_at=expires_at,
            owner_signature=sig,
            mode=mode,
            account=account,
            valid_from=effective_from,
        )
