"""Load test of the payment API on this machine, with a throwaway database.

    python load/load_payments.py [--seconds 60] [--callers 40]

PLATFORM_TEST_DSN names a disposable local fixture-admin PostgreSQL. Real
uvicorn, real PostgreSQL, real token verification (a key made for this run) and
an in-process stand-in for the provider: nothing leaves the machine. Callers
create payments, ask twice, settle them with repeated webhooks, refund and read.
Exits 1 when any request fails, when p95 is over the limit, when the books do not
match what the callers were told, or when nothing was run. Not part of CI.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import multiprocessing
import os
import random
import socket
import statistics
import sys
import threading
import time
import uuid
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "src"), str(Path(__file__).resolve().parents[1])]

import httpx
import jwt
import uvicorn
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from platform_backend_core import Database, MigrationRunner, TokenVerifier
from platform_backend_core.testing import temporary_database

from platform_payment import MIGRATIONS, create_app
from runtime_tests.billing_support import BillingProvider

ISSUER, AUDIENCE = "https://load.invalid", "platform-payment-load"
SCOPES = "payments:read payments:write payments:refund"


class Tally:
    def __init__(self):
        self.lock = threading.Lock()
        self.times: list[float] = []
        self.errors: list[str] = []
        self.paid = 0
        self.refunded = 0

    def call(self, client, method, url, expect, **kwargs):
        started = time.perf_counter()
        try:
            answer = client.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            with self.lock:
                self.errors.append(f"{method} {url}: {type(exc).__name__}")
            return None
        with self.lock:
            self.times.append(time.perf_counter() - started)
            if answer.status_code != expect:
                self.errors.append(f"{method} {url}: {answer.status_code} {answer.text[:120]}")
                return None
        return answer.json()


def deliver(tally, client, value):
    body = json.dumps(value, sort_keys=True).encode()
    signature = hmac.new(b"synthetic-signing-secret", body, hashlib.sha256).hexdigest()
    return tally.call(
        client, "POST", "/v1/webhooks/provider", 200, content=body, headers={"Stripe-Signature": signature}
    )


def caller(tally, base, bearer, until):
    with httpx.Client(base_url=base, timeout=30, headers={"Authorization": f"Bearer {bearer}"}) as client:
        while time.monotonic() < until:
            amount = random.randint(100, 100_000)
            headers = {"Idempotency-Key": uuid.uuid4().hex}
            body = {"amount": amount, "currency": "usd"}
            item = tally.call(client, "POST", "/v1/payment-intents", 201, json=body, headers=headers)
            if item is None:
                continue
            again = tally.call(client, "POST", "/v1/payment-intents", 200, json=body, headers=headers)
            if again is not None and again["id"] != item["id"]:
                tally.errors.append("the same key gave two payments")
            event = {
                "id": "evt_" + item["id"],
                "provider_object_id": item["provider_object_id"],
                "status": "succeeded",
                "amount": amount,
                "currency": "usd",
            }
            if deliver(tally, client, event) is None:
                continue
            with tally.lock:
                tally.paid += amount
            deliver(tally, client, event)  # redelivery
            read = tally.call(client, "GET", f"/v1/payment-intents/{item['id']}", 200)
            if read is not None and read["status"] != "succeeded":
                tally.errors.append(f"a settled payment reads {read['status']}")
            tally.call(client, "GET", "/v1/payment-intents?limit=20", 200)
            if random.random() < 0.3:
                part = random.randint(1, amount)
                record = tally.call(
                    client,
                    "POST",
                    f"/v1/payment-intents/{item['id']}/refunds",
                    201,
                    json={"amount": part},
                    headers={"Idempotency-Key": uuid.uuid4().hex},
                )
                if record is None:
                    continue
                told = {
                    "kind": "refund",
                    "id": "evt_" + record["id"],
                    "created": int(time.time()),
                    "provider_object_id": record["provider_object_id"],
                    "status": "succeeded",
                    "amount": part,
                    "currency": "usd",
                }
                if deliver(tally, client, told) is not None:
                    with tally.lock:
                        tally.refunded += part
                    deliver(tally, client, told)


def serve(dsn, public, port):
    """The API in its own process, as deployed: the callers do not share its interpreter."""
    database = Database(dsn, max_size=8)  # the deployed default
    verifier = TokenVerifier(issuer=ISSUER, audience=AUDIENCE, public_key=public)
    app = create_app(database, verifier, provider=BillingProvider())
    uvicorn.run(app, host="127.0.0.1", port=port, access_log=False, log_level="error")


def wait_until_listening(server, port):
    """Any HTTP answer means the server is up."""
    until = time.monotonic() + 60
    while time.monotonic() < until and server.is_alive():
        try:
            httpx.get(f"http://127.0.0.1:{port}/", timeout=2)
            return
        except httpx.HTTPError:
            time.sleep(0.1)
    raise RuntimeError("the API did not start")


def books(database, workspace):
    """Revenue, refunds and debits minus credits (which must be zero) over the whole ledger."""
    with database.transaction(workspace) as conn:
        return conn.execute(
            "SELECT coalesce(sum(amount) FILTER (WHERE account='payment_revenue'),0),"
            " coalesce(sum(amount) FILTER (WHERE account='payment_refunds'),0),"
            " coalesce(sum(CASE direction WHEN 'debit' THEN amount ELSE -amount END),0)"
            " FROM payment_ledger_entries"
        ).fetchone()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seconds", type=float, default=60)
    parser.add_argument("--callers", type=int, default=40)
    parser.add_argument("--p95-ms", type=float, default=500)
    args = parser.parse_args()
    admin = os.environ.get("PLATFORM_TEST_DSN")
    if not admin:
        parser.error("PLATFORM_TEST_DSN: a disposable local fixture-admin database is required")

    signer = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    public = signer.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    workspace, now = uuid.uuid4(), int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": str(uuid.uuid4()),
        "ws": str(workspace),
        "scope": SCOPES,
        "iat": now,
        "exp": now + 3600,
        "jti": uuid.uuid4().hex,
    }
    bearer = jwt.encode(claims, signer, algorithm="RS256")
    with temporary_database(admin, prefix="load_payment_") as isolated:
        MigrationRunner(isolated.admin_dsn, namespace="platform_payment").apply(MIGRATIONS)
        isolated.grant_schema()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        server = multiprocessing.get_context("spawn").Process(
            target=serve, args=(isolated.runtime_dsn, public, port), daemon=True
        )
        server.start()
        wait_until_listening(server, port)

        tally = Tally()
        started = time.monotonic()
        workers = [
            threading.Thread(target=caller, args=(tally, f"http://127.0.0.1:{port}", bearer, started + args.seconds))
            for _ in range(args.callers)
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        elapsed = time.monotonic() - started
        server.terminate()  # uvicorn shuts down cleanly and the app closes its pool
        server.join(20)
        database = Database(isolated.runtime_dsn, max_size=1)
        revenue, refunds, balance = books(database, workspace)
        database.close()

    count = len(tally.times)
    p95 = statistics.quantiles(tally.times, n=20)[-1] * 1000 if count > 1 else float("inf")
    print(f"requests={count} errors={len(tally.errors)} seconds={elapsed:.1f} rps={count / elapsed:.0f}")
    print(f"p95={p95:.0f}ms (limit {args.p95_ms:.0f}ms) callers={args.callers}")
    print(f"revenue={revenue} told={tally.paid} refunds={refunds} told={tally.refunded} debits-credits={balance}")
    for line in sorted(set(tally.errors))[:10]:
        print("error:", line)
    wrong = (revenue, refunds, balance) != (tally.paid, tally.refunded, 0)
    failed = bool(tally.errors) or wrong or not tally.paid or p95 > args.p95_ms
    print("FAIL" if failed else "PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
