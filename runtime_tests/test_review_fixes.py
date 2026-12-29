"""Review fixes: injected providers must declare test mode; unbound payment events stop retrying."""
import pytest
from fastapi.testclient import TestClient

from platform_payment import create_app, event_router

from .test_api import event, runtime  # noqa: F401 - runtime is a fixture


class Undeclared:
    name = "fixture"


def test_injected_provider_must_declare_test_mode(monkeypatch):
    for name in ("PAYMENT_STRIPE_API_KEY", "STRIPE_SECRET_KEY", "STRIPE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValueError, match="live Stripe mode refused"):
        create_app(object(), object(), provider=Undeclared())  # type: ignore[arg-type]  # incomplete on purpose


def test_unbound_payment_event_is_retried_then_ignored(runtime):  # noqa: F811
    c, _db, _ws, _provider = runtime
    for _ in range(2):
        assert event(c, "pi_unbound_checkout").status_code == 409
    third = event(c, "pi_unbound_checkout")
    assert third.status_code == 200 and third.json() == {"accepted": True, "ignored": True}
    again = event(c, "pi_unbound_checkout")
    assert again.status_code == 200 and again.json()["ignored"] is True


@pytest.mark.parametrize(
    ("changes", "status"),
    [({}, 200), ({"kind": []}, 400), ({"kind": {}}, 400), ({"amount": 1.0}, 400), ({"id": ""}, 400)],
)
def test_malformed_verified_event_is_a_400_before_staging(monkeypatch, changes, status):
    normalized = {"id": "evt", "provider_object_id": "pi", "status": "succeeded", "amount": 1, "currency": "thb"}

    class Provider:
        name = "fixture"
        livemode = False

        def verify_event(self, payload, signature):
            return {**normalized, **changes}

    staged = []

    def apply_verified(database, provider, event, fingerprint):
        staged.append(event)
        return {"accepted": True}

    monkeypatch.setattr(event_router, "apply_verified", apply_verified)
    app = create_app(object(), object(), provider=Provider())  # type: ignore[arg-type]  # webhook route only
    response = TestClient(app).post("/v1/webhooks/provider", content=b"{}")
    assert response.status_code == status
    assert len(staged) == (status == 200)
