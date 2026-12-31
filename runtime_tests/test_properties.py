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

from platform_payment.ledger import post
from platform_payment.webhook_ledger import (
    Intent,
    SignatureError,
    State,
    reduce,
    status_advances,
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


# --- boundaries that mutation testing showed nothing asserted -------------------


@pytest.mark.parametrize("current,incoming,advances", [
    ("pending", "pending", True), ("pending", "failed", True), ("pending", "succeeded", True),
    ("failed", "pending", False), ("failed", "failed", False), ("failed", "succeeded", True),
    ("succeeded", "pending", False), ("succeeded", "failed", False), ("succeeded", "succeeded", False),
])
def test_succeeded_is_final_and_failed_yields_only_to_it(current, incoming, advances):
    assert status_advances(current, incoming) is advances


@pytest.mark.parametrize("key", ["id", "provider_object_id"])
@pytest.mark.parametrize("length,accepted", [(0, False), (1, True), (255, True), (256, False)])
def test_event_identifiers_hold_one_to_255_characters(key, length, accepted):
    value = {"id": "e", "provider_object_id": "o", "amount": 1, "status": "pending", key: "x" * length}
    if accepted:
        validate_event(value)
    else:
        with pytest.raises(ValueError):
            validate_event(value)


def stamp_header(stamp, payload=b"{}", key="synthetic"):
    mac = hmac.new(key.encode(), stamp.encode() + b"." + payload, hashlib.sha256).hexdigest()
    return f"t={stamp},v1={mac}"


@given(extra=st.lists(st.tuples(st.sampled_from(["a", "s", "u", "v", "v0", "v2", "w", "z"]),
                                st.sampled_from(["1", "abc", ""])), max_size=4))
def test_unknown_schemes_in_the_signature_header_are_ignored(extra):
    parts = [f"{key}={value}" for key, value in extra]
    verify_signature(b"{}", ",".join([*parts, stamp_header("1000"), *parts]), "synthetic", 1000)


@pytest.mark.parametrize("header", [
    "t=1000",  # no signature at all
    "v1=00",  # no timestamp
    stamp_header("1000") + ",t=1000",  # two timestamps
    stamp_header("10x0"),  # correctly signed but not a number
    stamp_header("\u0661\u0660\u0660\u0660"),  # digits that are not ASCII
])
def test_a_malformed_signature_header_is_refused_as_a_signature_error(header):
    with pytest.raises(SignatureError):
        verify_signature(b"{}", header, "synthetic", 1000)


@pytest.mark.parametrize("first,second", [("a", "b"), ("b", "a")])
def test_one_event_id_with_two_payloads_is_a_conflict(first, second):
    state = State({"o": Intent(100, "usd")})
    event = {"id": "e", "provider_object_id": "o", "amount": 100, "currency": "usd", "status": "succeeded"}
    state = reduce(state, event, first)
    assert reduce(state, event, first) is state
    with pytest.raises(ValueError):
        reduce(state, event, second)


class Recorder:
    def __init__(self):
        self.statements = []

    def execute(self, query, params):
        self.statements.append(params)


@pytest.mark.parametrize("amount", [-1, 0, 1.0, True, "1", None])
def test_the_ledger_posts_nothing_but_positive_integers(amount):
    conn = Recorder()
    with pytest.raises(ValueError):
        post(conn, workspace="w", source_kind="payment_succeeded", source_id="s", intent_id="i",
             amount=amount, currency="usd")
    assert conn.statements == []


@pytest.mark.parametrize("amount", [1, 2])
def test_the_smallest_amounts_are_posted_as_two_equal_legs(amount):
    conn = Recorder()
    post(conn, workspace="w", source_kind="payment_succeeded", source_id="s", intent_id="i",
         amount=amount, currency="usd")
    [params] = conn.statements
    assert [params[4:8], params[12:16]] == [["provider_clearing", "debit", amount, "usd"],
                                           ["payment_revenue", "credit", amount, "usd"]]


def settled(c, amount):
    headers = {**OWN, "Idempotency-Key": uuid4().hex}
    item = c.post("/v1/payment-intents", json={"amount": amount, "currency": "usd"}, headers=headers).json()
    assert event(c, item["provider_object_id"], amount=amount).status_code == 200
    return item


def ask(c, item, amount, key=None):
    return c.post(
        f"/v1/payment-intents/{item['id']}/refunds",
        json={"amount": amount},
        headers={**OWN, "Idempotency-Key": uuid4().hex if key is None else key},
    )


def test_refund_amounts_and_keys_are_accepted_exactly_inside_their_bounds(billing):
    c = billing[0]
    item = settled(c, 999_999_999)
    assert ask(c, item, 0).status_code == 422
    assert ask(c, item, 1_000_000_000).status_code == 422
    for key, expected in (("", 422), ("k" * 129, 422), ("k", 201), ("k" * 128, 201)):
        assert ask(c, item, 1, key).status_code == expected, len(key)
    assert ask(c, settled(c, 999_999_999), 999_999_999).status_code == 201


def test_only_a_succeeded_payment_is_refundable(billing):
    c = billing[0]
    headers = {**OWN, "Idempotency-Key": uuid4().hex}
    item = c.post("/v1/payment-intents", json={"amount": 100, "currency": "usd"}, headers=headers).json()
    assert ask(c, item, 1).status_code == 409
    assert event(c, item["provider_object_id"], amount=100, status="failed").status_code == 200
    assert ask(c, item, 1).status_code == 409


def test_the_refund_list_is_paged_within_its_bounds(billing):
    c = billing[0]
    item = settled(c, 100)
    for _ in range(51):
        assert ask(c, item, 1).status_code == 201
    url = f"/v1/payment-intents/{item['id']}/refunds"

    def page(query):
        return c.get(url + query, headers=OWN)

    assert len(page("").json()) == 50
    assert len(page("?limit=1").json()) == 1
    assert len(page("?limit=100").json()) == 51
    assert len(page("?offset=50").json()) == 1
    assert page("?offset=10000").json() == []
    assert page("").json() == page("?offset=0").json()
    for query in ("?limit=0", "?limit=101", "?offset=-1", "?offset=10001"):
        assert page(query).status_code == 422, query


@pytest.mark.parametrize("fields,status_code", [
    ({"amount": 39}, 409), ({"amount": 41}, 409), ({"currency": "aud"}, 409), ({"currency": "zar"}, 409),
    ({"amount": 40.0}, 400), ({"status": "reversed"}, 400), ({"payment_id": "aaa_other"}, 409),
    ({"payment_id": "zzz_other"}, 409),
])
def test_a_refund_event_that_does_not_match_changes_nothing(billing, fields, status_code):
    c, db, ws, _provider, _dsn = billing
    item = settled(c, 100)
    record = ask(c, item, 40).json()
    value = {"status": "succeeded", "amount": 40, "currency": "usd", **fields}
    answer = signed(c, kind="refund", object_id=record["provider_object_id"], **value)
    assert answer.status_code == status_code, answer.text
    with db.transaction(ws) as conn:
        row = conn.execute(
            "SELECT refunded_minor,reserved_refund_minor FROM payment_intents WHERE id=%s", (item["id"],)
        ).fetchone()
    assert tuple(row) == (0, 40)


@pytest.mark.parametrize("amount,currency", [(99, "usd"), (101, "usd"), (100, "aud"), (100, "zar")])
def test_a_payment_event_that_does_not_match_settles_nothing(billing, amount, currency):
    c = billing[0]
    headers = {**OWN, "Idempotency-Key": uuid4().hex}
    item = c.post("/v1/payment-intents", json={"amount": 100, "currency": "usd"}, headers=headers).json()
    answer = event(c, item["provider_object_id"], amount=amount, currency=currency)
    assert answer.status_code == 409, answer.text
    assert c.get(f"/v1/payment-intents/{item['id']}", headers=OWN).json()["status"] != "succeeded"
