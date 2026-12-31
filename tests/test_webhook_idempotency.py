"""Offline evidence for the "webhook idempotency" gate: signed fixtures through the pure reducer."""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import itertools
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = json.loads((ROOT / "fixtures" / "webhook-idempotency.json").read_text(encoding="utf-8"))
INTENT = FIXTURES["intent"]
SECRET = "offline-fixture-secret"
NOW = 1_800_000_000


def _load(name: str, relative: str):
    # Loaded by path: importing the package would need its third-party dependencies.
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolves the defining module
    spec.loader.exec_module(module)
    return module


ledger = _load("offline_webhook_ledger", "src/platform_payment/webhook_ledger.py")


def sign(payload: bytes, *, at: int = NOW, secret: str = SECRET) -> str:
    digest = hmac.new(secret.encode(), f"{at}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={at},v1={digest}"


def delivery(name: str, **changes) -> tuple[bytes, str | None]:
    fixture = FIXTURES["deliveries"][name]
    payload = json.dumps({**fixture["event"], **changes}).encode()
    return payload, sign(payload) if fixture["signed"] else None


def opened():
    return ledger.State({INTENT["provider_object_id"]: ledger.Intent(INTENT["amount"], INTENT["currency"])})


def deliver(*deliveries, state=None):
    state = opened() if state is None else state
    for payload, header in deliveries:
        state = ledger.receive(state, payload, header, secret=SECRET, now=NOW)
    return state


class WebhookIdempotencyTests(unittest.TestCase):
    def assert_settled_once(self, state) -> None:
        self.assertEqual([intent.status for intent in state.intents.values()], ["succeeded"])
        self.assertEqual(len(state.entries), 1)
        (entry,) = state.entries.values()
        self.assertEqual((entry.amount, entry.currency), (INTENT["amount"], INTENT["currency"]))
        self.assertEqual(sorted(direction for _, direction in entry.legs), ["credit", "debit"])

    def test_duplicate_event_id_posts_exactly_one_entry(self) -> None:
        once = deliver(delivery("succeeded"))
        self.assert_settled_once(once)
        self.assertEqual(deliver(delivery("succeeded"), delivery("succeeded"), state=once), once)

    def test_second_success_event_for_the_same_payment_posts_nothing(self) -> None:
        state = deliver(delivery("succeeded"), delivery("succeeded", id="evt_fixture_other"))
        self.assertEqual(len(state.inbox), 2)
        self.assert_settled_once(state)

    def test_out_of_order_and_duplicated_deliveries_converge(self) -> None:
        names = ("processing", "failed", "succeeded")
        expected = deliver(*map(delivery, names))
        self.assert_settled_once(expected)
        for order in set(itertools.permutations(names * 2)):
            with self.subTest(order=order):
                self.assertEqual(deliver(*map(delivery, order)), expected)

    def test_unsettled_payment_converges_without_an_entry(self) -> None:
        for order in itertools.permutations(("processing", "failed")):
            with self.subTest(order=order):
                state = deliver(*map(delivery, order))
                self.assertEqual([intent.status for intent in state.intents.values()], ["failed"])
                self.assertEqual(state.entries, {})

    def test_unauthentic_delivery_is_rejected_before_reduction(self) -> None:
        payload, header = delivery("unsigned")
        self.assertIsNone(header)
        cases = {
            "unsigned": header,
            "malformed": "v1=abc",
            "wrong secret": sign(payload, secret="other"),
            "other body": sign(payload + b" "),
            "stale": sign(payload, at=NOW - 301),
        }
        for name, candidate in cases.items():
            with self.subTest(case=name), mock.patch.object(ledger, "reduce") as reducer:
                with self.assertRaises(ledger.SignatureError):
                    deliver((payload, candidate))
                reducer.assert_not_called()

    def test_timestamp_bounds_match_the_stripe_sdk(self) -> None:
        payload, _ = delivery("succeeded")
        for at in (NOW - 300, NOW + 301):
            with self.subTest(at=at):
                self.assert_settled_once(deliver((payload, sign(payload, at=at))))

    def test_malformed_signed_delivery_is_rejected_before_reduction(self) -> None:
        cases: list[dict[str, object]] = [
            {"id": ""},
            {"id": None},
            {"id": "e" * 256},
            {"provider_object_id": ""},
            {"amount": float(INTENT["amount"])},
            {"amount": True},
            {"status": "unknown"},
            {"status": ["succeeded"]},
            {"kind": "refund"},
            {"kind": []},
            {"kind": {}},
        ]
        payloads = [delivery("succeeded", **changes)[0] for changes in cases] + [b"[]", b"not json"]
        for payload in payloads:
            with self.subTest(payload=payload), mock.patch.object(ledger, "reduce") as reducer:
                state = opened()
                with self.assertRaises(ValueError) as caught:
                    deliver((payload, sign(payload)), state=state)
                self.assertNotIsInstance(caught.exception, ledger.SignatureError)
                reducer.assert_not_called()
                self.assertEqual(state, opened())

    def test_conflicting_deliveries_are_refused(self) -> None:
        settled = deliver(delivery("succeeded"))
        with self.assertRaisesRegex(ValueError, "identity conflict"):
            deliver(delivery("succeeded", status="failed"), state=settled)
        with self.assertRaisesRegex(ValueError, "amount or currency mismatch"):
            deliver(delivery("succeeded", amount=INTENT["amount"] + 1))


if __name__ == "__main__":
    unittest.main()
