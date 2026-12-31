# ADR-0001: Hexagonal Architecture (Ports & Adapters) and Pure Decimal Domain

- **Status**: Accepted (Phase 1 Hardening)
- **Date**: 2026-12-31

## Decision
Isolate core trading governance (`domain/`) from all infrastructure, frameworks, databases, LLM SDKs, and wall-clock globals behind small `typing.Protocol` interfaces (`ports/`). Enforce this boundary automatically with `tests/test_architecture.py` and `mypy --strict`. Use `Decimal` exclusively for all money, prices, weights, percentages, and fee rates.

## Consequences
- Every rule in `domain/` is deterministic via an injected `ClockPort` and runs in fast isolated unit/property tests.
- Swapping SQLite → PostgreSQL, file anchor → S3 Object Lock, or PaperBroker → live broker requires only a new adapter in `adapters/`.
