"""Money rules that must hold for any input, not just the chosen examples.

The first group is pure (the settlement reducer and the signature check); the
second drives the real API and PostgreSQL with generated payments and refunds.
"""

import hashlib
import hmac
import string
from uuid import uuid4

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from platform_payment.webhook_ledger import (
    Intent,
    SignatureError,
    State,
    reduce,
    validate_event,
    verify_signature,
)

from .billing_support import OWN, event, signed

AMOUNTS = st.integers(min_value=1, max_value=999_999_999)
CURRENCIES = st.sampled_from(["usd", "eur", "gbp", "thb", "jpy", "aud", "cad", "sgd"])
STATUSES = st.sampled_from(["pending", "failed", "succeeded"])
NOW = 1_800_000_000


def fold(state, deliveries, amount, currency):
    for event_id, status in deliveries:
        value = {"id": event_id, "provider_object_id": "pi", "amount": amount, "currency": currency, "status": status}
        state = reduce(state, value, event_id + status)
    return state


@settings(max_examples=500, deadline=None)
@given(AMOUNTS, CURRENCIES, st.lists(STATUSES, min_size=1, max_size=8), st.data())
def test_any_order_and_any_redelivery_settle_the_same_once(amount, currency, statuses, data):
    events = [(f"evt_{number}", status) for number, status in enumerate(statuses)]
    repeats = data.draw(st.lists(st.sampled_from(events), max_size=8))
    stream = data.draw(st.permutations(events + repeats))
    opened = State({"pi": Intent(amount, currency)})

    state = fold(opened, stream, amount, currency)

    expected = "succeeded" if "succeeded" in statuses else "failed" if "failed" in statuses else "pending"
    assert state.intents["pi"].status == expected
    assert [(e.amount, e.currency) for e in state.entries.values()] == (
        [(amount, currency)] if expected == "succeeded" else []
    )
    for entry in state.entries.values():
        assert sorted(direction for _account, direction in entry.legs) == ["credit", "debit"]
    assert fold(state, stream, amount, currency) == state


@settings(max_examples=300, deadline=None)
@given(AMOUNTS, AMOUNTS, CURRENCIES)
def test_an_event_for_another_amount_settles_nothing(amount, other, currency):
    if amount == other:
        other = amount % 999_999_999 + 1
    opened = State({"pi": Intent(amount, currency)})
    with pytest.raises(ValueError, match="mismatch"):
        fold(opened, [("evt", "succeeded")], other, currency)


@settings(max_examples=300, deadline=None)
@given(st.one_of(st.none(), st.booleans(), st.floats(), st.text(max_size=12)), STATUSES)
def test_a_payment_amount_that_is_not_an_integer_is_refused(amount, status):
    with pytest.raises(ValueError):
        validate_event({"id": "evt", "provider_object_id": "pi", "amount": amount, "status": status})


@settings(max_examples=400, deadline=None)
@given(
    st.binary(min_size=1, max_size=200),
    st.text(alphabet=string.ascii_letters + string.digits, min_size=1, max_size=40),
    st.data(),
)
def test_only_the_untouched_body_passes_the_signature(payload, signing, data):
    digest = hmac.new(signing.encode(), f"{NOW}.".encode() + payload, hashlib.sha256).hexdigest()
    header = f"t={NOW},v1={digest}"
    verify_signature(payload, header, signing, NOW)

    position = data.draw(st.integers(0, len(payload) - 1))
    changed = bytearray(payload)
    changed[position] ^= data.draw(st.integers(1, 255))
    age = data.draw(st.integers(301, 10**6))
    for body, key, now in ((bytes(changed), signing, NOW), (payload, signing + "x", NOW), (payload, signing, NOW + age)):
        with pytest.raises(SignatureError):
            verify_signature(body, header, key, now)


DB = settings(deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])


@settings(DB, max_examples=200)
@given(
    AMOUNTS,
    CURRENCIES,
    st.text(alphabet=string.ascii_letters + string.digits + "-_.:", min_size=1, max_size=90),
)
def test_one_idempotency_key_makes_one_payment(billing, amount, currency, suffix):
    c, _db, _ws, provider, _dsn = billing
    headers = {**OWN, "Idempotency-Key": uuid4().hex + suffix}
    body = {"amount": amount, "currency": currency}
    before = provider.calls

    first = c.post("/v1/payment-intents", json=body, headers=headers)
    again = c.post("/v1/payment-intents", json=body, headers=headers)
    other = c.post("/v1/payment-intents", json={**body, "amount": amount % 999_999_999 + 1}, headers=headers)

    assert (first.status_code, again.status_code, other.status_code) == (201, 200, 409), first.text
    assert again.json() == first.json()
    assert (first.json()["amount"], first.json()["currency"]) == (amount, currency)
    assert provider.calls == before + 1


@st.composite
def refund_history(draw):
    """A paid amount and what happens to it: refunds asked, settled, retried, redelivered."""
    paid = draw(st.integers(2, 999_999_999))
    steps = draw(
        st.lists(
            st.tuples(
                st.sampled_from(["ask", "ask", "succeeded", "failed", "retry"]),
                st.integers(0, 7),
                st.integers(1, 4),
            ),
            min_size=1,
            max_size=10,
        )
    )
    return paid, steps


@settings(DB, max_examples=150)
@given(refund_history())
def test_refunds_never_exceed_the_payment_and_the_books_balance(billing, history):
    paid, steps = history
    c, db, ws, _provider, _dsn = billing
    headers = {**OWN, "Idempotency-Key": uuid4().hex}
    item = c.post("/v1/payment-intents", json={"amount": paid, "currency": "usd"}, headers=headers).json()
    assert event(c, item["provider_object_id"], amount=paid).status_code == 200

    asked: list[dict] = []  # accepted refunds, with what has happened to each
    for kind, pick, quarter in steps:
        reserved = sum(r["amount"] for r in asked if r["state"] == "open")
        refunded = sum(r["amount"] for r in asked if r["state"] == "succeeded")
        if kind == "ask":
            # A quarter to all of the paid amount, so both fitting and too large come up.
            amount = max(1, paid * quarter // 4)
            retry_id = uuid4().hex
            answer = c.post(
                f"/v1/payment-intents/{item['id']}/refunds",
                json={"amount": amount},
                headers={**OWN, "Idempotency-Key": retry_id},
            )
            if amount > paid - refunded - reserved:
                assert answer.status_code == 409, answer.text
            else:
                assert answer.status_code == 201, answer.text
                asked.append({"retry_id": retry_id, "amount": amount, "state": "open", "body": answer.json()})
        elif asked:
            record = asked[pick % len(asked)]
            if kind == "retry":
                again = c.post(
                    f"/v1/payment-intents/{item['id']}/refunds",
                    json={"amount": record["amount"]},
                    headers={**OWN, "Idempotency-Key": record["retry_id"]},
                )
                assert again.status_code == 200, again.text
                assert again.json()["id"] == record["body"]["id"]
            else:
                object_id = record["body"]["provider_object_id"]
                told = signed(
                    c,
                    kind="refund",
                    object_id=object_id,
                    status=kind,
                    amount=record["amount"],
                    currency="usd",
                    event_id=f"evt_{kind}_{object_id}",
                )
                assert told.status_code == 200, told.text
                if record["state"] == "open":  # the first final answer wins
                    record["state"] = kind

    reserved = sum(r["amount"] for r in asked if r["state"] == "open")
    refunded = sum(r["amount"] for r in asked if r["state"] == "succeeded")
    with db.transaction(ws) as conn:
        row = conn.execute(
            "SELECT refunded_minor,reserved_refund_minor FROM payment_intents WHERE id=%s", (item["id"],)
        ).fetchone()
        legs = conn.execute(
            "SELECT account,direction,sum(amount) FROM payment_ledger_entries WHERE intent_id=%s"
            " GROUP BY account,direction",
            (item["id"],),
        ).fetchall()
    assert row == (refunded, reserved)
    assert refunded + reserved <= paid
    total = {(account, direction): amount for account, direction, amount in legs}
    assert total.get(("payment_revenue", "credit")) == paid
    assert total.get(("payment_refunds", "debit"), 0) == refunded
    assert total[("provider_clearing", "debit")] - total.get(("provider_clearing", "credit"), 0) == paid - refunded
