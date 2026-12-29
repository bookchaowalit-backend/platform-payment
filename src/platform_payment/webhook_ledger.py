"""Pure settlement rules for payment webhooks: no I/O, no clock, standard library only.

``JOURNALS`` and ``status_advances`` are the rules the runtime applies in
``ledger.py`` and ``payment_events.py``. ``receive`` and ``reduce`` fold deliveries
into an in-memory ledger with those rules, so the "webhook idempotency" gate can be
tested without PostgreSQL or a provider. The HTTP runtime does not call them: it
verifies with the Stripe SDK and dedupes in PostgreSQL.
"""

import hashlib
import hmac
import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

JOURNALS = {
    "payment_succeeded": (
        ("provider_clearing", "debit"),
        ("payment_revenue", "credit"),
    ),
    "refund_succeeded": (
        ("payment_refunds", "debit"),
        ("provider_clearing", "credit"),
    ),
}
TOLERANCE_SECONDS = 300


def status_advances(current: str, incoming: str) -> bool:
    """``succeeded`` is final; ``failed`` yields only to ``succeeded``."""
    return current != "succeeded" and (incoming == "succeeded" or current != "failed")


class SignatureError(ValueError):
    """The delivery is not authentic; it must not reach the reducer."""


@dataclass(frozen=True)
class Intent:
    amount: int
    currency: str
    status: str = "pending"


@dataclass(frozen=True)
class Entry:
    """One balanced journal; every leg carries the same amount."""

    source_kind: str
    amount: int
    currency: str
    legs: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class State:
    intents: Mapping[str, Intent]  # by provider object id
    inbox: Mapping[str, str] = field(default_factory=dict)  # event id -> payload fingerprint
    entries: Mapping[str, Entry] = field(default_factory=dict)  # by provider object id


def verify_signature(payload: bytes, header: str | None, secret: str, now: int) -> None:
    """Check a ``t=...,v1=...`` header: HMAC-SHA256 over ``t.raw_body``, 300 s tolerance."""
    if not secret:
        raise ValueError("webhook secret required")
    pairs = [part.strip().partition("=") for part in (header or "").split(",")]
    stamps = [value for key, _, value in pairs if key == "t"]
    signatures = [value for key, _, value in pairs if key == "v1"]
    if len(stamps) != 1 or not (stamps[0].isascii() and stamps[0].isdigit()) or not signatures:
        raise SignatureError("missing or malformed signature")
    expected = hmac.new(secret.encode(), stamps[0].encode() + b"." + payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected.encode(), value.encode()) for value in signatures):
        raise SignatureError("signature mismatch")
    if abs(now - int(stamps[0])) > TOLERANCE_SECONDS:
        raise SignatureError("timestamp outside tolerance")


def reduce(state: State, event: Mapping[str, Any], fingerprint: str) -> State:
    """Apply one verified, normalized payment event (the shape ``verify_event`` returns)."""
    event_id, object_id = event["id"], event["provider_object_id"]
    intent = state.intents[object_id]
    if (event["amount"], event["currency"]) != (intent.amount, intent.currency):
        raise ValueError("provider amount or currency mismatch")
    if event_id in state.inbox:
        if state.inbox[event_id] != fingerprint:
            raise ValueError("provider event identity conflict")
        return state
    status = event["status"]
    intents, entries = state.intents, state.entries
    if status_advances(intent.status, status):
        intents = {**intents, object_id: replace(intent, status=status)}
    if status == "succeeded" and object_id not in entries:
        kind = "payment_succeeded"
        entries = {**entries, object_id: Entry(kind, intent.amount, intent.currency, JOURNALS[kind])}
    return State(intents, {**state.inbox, event_id: fingerprint}, entries)


def receive(state: State, payload: bytes, header: str | None, *, secret: str, now: int) -> State:
    """Verify the raw body first; only an authentic delivery is parsed and reduced."""
    verify_signature(payload, header, secret, now)
    return reduce(state, json.loads(payload), hashlib.sha256(payload).hexdigest())
