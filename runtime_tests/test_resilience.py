"""The database or the provider fails: a clean error, nothing half written, nothing lost."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from uuid import uuid4

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from platform_backend_core import Database
from psycopg.conninfo import make_conninfo

from platform_payment import create_app
from platform_payment.pending_webhooks import replay

from .billing_support import BODY, CATALOG, OWN, event, paid, refund, signed
from .stripe_keys import fixture_key

CLEAN_500 = {"detail": "internal server error"}


def admin_dsn(runtime_dsn):
    """The fixture-admin connection to the same throwaway database (without SET ROLE)."""
    return make_conninfo(runtime_dsn, options="")


TRIGGERS = {
    "payment_effects": (
        "CREATE TRIGGER fault BEFORE INSERT ON payment_effects FOR EACH ROW EXECUTE FUNCTION public.fault()"
    ),
    "payment_ledger_entries": (
        "CREATE TRIGGER fault BEFORE INSERT ON payment_ledger_entries FOR EACH ROW EXECUTE FUNCTION public.fault()"
    ),
    "payment_outbox": (
        "CREATE TRIGGER fault BEFORE INSERT ON payment_outbox FOR EACH ROW EXECUTE FUNCTION public.fault()"
    ),
    "payment_bindings": (
        "CREATE TRIGGER fault BEFORE INSERT ON payment_bindings FOR EACH ROW EXECUTE FUNCTION public.fault()"
    ),
}


@contextmanager
def fault(runtime_dsn, table, body):
    """Run ``body`` (PL/pgSQL) as ``table`` is written: in the middle of the transaction."""
    with psycopg.connect(admin_dsn(runtime_dsn), autocommit=True) as admin:
        admin.execute(
            "CREATE FUNCTION public.fault() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER AS "
            f"$$ BEGIN {body}; RETURN NEW; END $$"
        )
        admin.execute(TRIGGERS[table])
    try:
        yield
    finally:
        with psycopg.connect(admin_dsn(runtime_dsn), autocommit=True) as admin:
            admin.execute("DROP FUNCTION public.fault() CASCADE")


FAULTS = {
    "the connection is cut": "PERFORM pg_terminate_backend(pg_backend_pid())",
    "the disk is full": "RAISE EXCEPTION 'No space left on device' USING ERRCODE = 'disk_full'",
    "the statement is cancelled": "RAISE EXCEPTION 'canceling statement' USING ERRCODE = 'query_canceled'",
}


def settlement(db, ws, intent_id):
    """Everything one settlement writes."""
    with db.transaction(ws) as conn:
        return conn.execute(
            "SELECT (SELECT status FROM payment_intents WHERE id=%(id)s),"
            " (SELECT count(*) FROM payment_webhook_inbox WHERE intent_id=%(id)s),"
            " (SELECT count(*) FROM payment_effects WHERE intent_id=%(id)s),"
            " (SELECT count(*) FROM payment_ledger_entries WHERE intent_id=%(id)s),"
            " (SELECT count(*) FROM payment_outbox WHERE message_key=%(id)s::text)",
            {"id": intent_id},
        ).fetchone()


UNTOUCHED = ("pending", 0, 0, 0, 0)
SETTLED = ("succeeded", 1, 1, 2, 1)


def created(c):
    answer = c.post("/v1/payment-intents", json=BODY, headers=OWN)
    assert answer.status_code == 201, answer.text
    return answer.json()


@contextmanager
def another_api(dsn, verifier, provider, **limits):
    database = Database(dsn, max_size=2, **limits)
    with TestClient(create_app(database, verifier, provider=provider)) as client:
        yield client


def test_without_a_database_nothing_reaches_the_provider(billing, monkeypatch):
    c, _db, _ws, provider, dsn = billing
    item = created(c)
    calls = provider.calls
    monkeypatch.setenv("PAYMENT_PLAN_CATALOG_JSON", json.dumps(CATALOG))
    gone = make_conninfo(dsn, host="127.0.0.1", port="1")
    with another_api(gone, c.app.state.verifier, provider, timeout=1, connect_timeout=1) as down:
        started = time.monotonic()
        create = down.post("/v1/payment-intents", json=BODY, headers={**OWN, "Idempotency-Key": "while-down"})
        told = event(down, item["provider_object_id"])
        ready = down.get("/readyz")
    assert (create.status_code, create.json()) == (500, CLEAN_500)
    # 500 makes the provider deliver the event again later.
    assert (told.status_code, told.json()) == (500, CLEAN_500)
    assert ready.status_code == 503
    assert time.monotonic() - started < 15
    assert provider.calls == calls
    assert event(c, item["provider_object_id"]).status_code == 200


@pytest.mark.parametrize("table", ["payment_effects", "payment_ledger_entries", "payment_outbox"])
@pytest.mark.parametrize("body", FAULTS.values(), ids=FAULTS.keys())
def test_a_settlement_that_fails_half_way_writes_nothing_and_is_applied_on_redelivery(billing, table, body):
    c, db, ws, _provider, dsn = billing
    item = created(c)
    with fault(dsn, table, body):
        failed = event(c, item["provider_object_id"])
    assert (failed.status_code, failed.json()) == (500, CLEAN_500)
    assert settlement(db, ws, item["id"]) == UNTOUCHED

    again = event(c, item["provider_object_id"])
    assert again.status_code == 200, again.text
    assert settlement(db, ws, item["id"]) == SETTLED


def test_a_verified_event_is_kept_and_replayed_when_the_provider_does_not_return(billing):
    c, db, ws, provider, dsn = billing
    item = created(c)
    with fault(dsn, "payment_ledger_entries", FAULTS["the connection is cut"]):
        assert event(c, item["provider_object_id"]).status_code == 500
    assert replay(db, provider) == {"applied": 1, "pending": 0}
    assert settlement(db, ws, item["id"]) == SETTLED
    assert replay(db, provider) == {"applied": 0, "pending": 0}


def test_a_slow_database_times_out_cleanly(billing, monkeypatch):
    c, db, ws, provider, dsn = billing
    item = created(c)
    monkeypatch.setenv("PAYMENT_PLAN_CATALOG_JSON", json.dumps(CATALOG))
    with another_api(dsn, c.app.state.verifier, provider, statement_timeout_ms=300) as slow:
        with psycopg.connect(admin_dsn(dsn)) as admin:
            admin.execute("SELECT 1 FROM payment_intents WHERE id=%s FOR UPDATE", (item["id"],))
            started = time.monotonic()
            held = event(slow, item["provider_object_id"])
            waited = time.monotonic() - started
            admin.rollback()
        assert (held.status_code, held.json()) == (500, CLEAN_500)
        assert waited < 5
        assert settlement(db, ws, item["id"]) == UNTOUCHED
        assert event(slow, item["provider_object_id"]).status_code == 200
    assert settlement(db, ws, item["id"]) == SETTLED


def test_the_database_fails_after_the_provider_accepted(billing):
    """The intent stays owned by its key; no second provider object is ever asked for."""
    c, _db, _ws, provider, dsn = billing
    headers = {**OWN, "Idempotency-Key": "lost-answer"}
    with fault(dsn, "payment_bindings", FAULTS["the connection is cut"]):
        failed = c.post("/v1/payment-intents", json=BODY, headers=headers)
    assert (failed.status_code, failed.json()) == (500, CLEAN_500)
    assert provider.calls == 1

    retry = c.post("/v1/payment-intents", json=BODY, headers=headers)
    assert (retry.status_code, retry.json()["status"]) == (202, "creating")
    identifier = retry.json()["id"]
    early = c.post(f"/v1/payment-intents/{identifier}/reconcile", headers=OWN)
    assert early.status_code == 202, early.text

    with psycopg.connect(admin_dsn(dsn)) as admin:  # the 60 second lease runs out
        admin.execute("UPDATE payment_intents SET lease_until=now()-interval '1 second' WHERE id=%s", (identifier,))
    healed = c.post(f"/v1/payment-intents/{identifier}/reconcile", headers=OWN)
    assert (healed.status_code, healed.json()["status"]) == (200, "pending"), healed.text
    assert healed.json()["provider_object_id"] == "pi_" + identifier
    assert provider.calls == 1


def test_the_same_event_delivered_many_times_at_once_settles_once(billing):
    c, db, ws, _provider, _dsn = billing
    item = created(c)
    with ThreadPoolExecutor(max_workers=12) as pool:
        answers = list(pool.map(lambda _: event(c, item["provider_object_id"]), range(24)))
    assert [a.status_code for a in answers] == [200] * 24
    assert sum(not a.json()["duplicate"] for a in answers) == 1
    assert settlement(db, ws, item["id"]) == SETTLED


@pytest.mark.parametrize("answer", [{}, {"id": None}, {"id": 7}, {"id": ""}, {"id": "x" * 256}])
def test_a_refund_with_an_unreadable_provider_answer_keeps_the_money_reserved(billing, monkeypatch, answer):
    c, _db, _ws, provider, _dsn = billing
    item = paid(c)
    with monkeypatch.context() as patch:
        patch.setattr(provider, "create_refund", lambda **_: answer)
        unclear = refund(c, item, 1500, key="unclear")
    assert (unclear.status_code, unclear.json()["status"]) == (202, "unknown"), unclear.text
    # It may have happened at the provider, so the same money cannot be asked for again.
    assert refund(c, item, 1, key="second").status_code == 409
    healed = c.post(f"/v1/refunds/{unclear.json()['id']}/reconcile", headers=OWN)
    assert healed.status_code == 200, healed.text
    told = signed(
        c,
        kind="refund",
        object_id=healed.json()["provider_object_id"],
        status="succeeded",
        amount=1500,
        currency="usd",
    )
    assert told.status_code == 200, told.text


@pytest.mark.parametrize("error", [httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError])
@pytest.mark.parametrize("path", ["/v1/payment-intents", "/v1/checkout"])
def test_stripe_not_answering_is_recorded_as_unknown(billing, monkeypatch, error, path):
    """The real Stripe adapter and SDK, with only the network cut."""
    from platform_payment.adapters import StripeProvider

    c, _db, _ws, _provider, dsn = billing
    sent = []
    original = httpx.Client.request

    def only_stripe(client, method, url, **kwargs):
        if "api.stripe.com" not in str(url):
            return original(client, method, url, **kwargs)  # the test client keeps working
        sent.append(kwargs["headers"]["Idempotency-Key"])
        raise error("synthetic outage")

    stripe_adapter = StripeProvider(
        api_key=fixture_key(),
        webhook_secret="synthetic-webhook",
        success_url="https://example.invalid/success",
        cancel_url="https://example.invalid/cancel",
    )
    monkeypatch.setenv("PAYMENT_PLAN_CATALOG_JSON", json.dumps(CATALOG))
    with another_api(dsn, c.app.state.verifier, stripe_adapter) as api:
        monkeypatch.setattr(httpx.Client, "request", only_stripe)
        answer = api.post(path, json=BODY, headers={**OWN, "Idempotency-Key": f"outage-{uuid4().hex}"})
    assert (answer.status_code, answer.json()["status"]) == (202, "unknown"), answer.text
    assert answer.json()["provider_object_id"] is None
    assert sent and len(set(sent)) == 1  # the SDK's own retry reuses the key
