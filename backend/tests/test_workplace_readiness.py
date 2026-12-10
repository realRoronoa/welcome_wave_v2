"""Regressions found during the release readiness audit."""
from datetime import date, timedelta

import pytest

from app.adapters import workplace_store as ws
from app.api import workplace
from app.config import get_settings
from app.main import create_app
from fastapi.testclient import TestClient


@pytest.fixture
def client():
    get_settings.cache_clear()
    with TestClient(create_app()) as client:
        yield client
    get_settings.cache_clear()


def weekday():
    day = date.today() + timedelta(days=70)
    while day.weekday() != 0:
        day += timedelta(days=1)
    return day


def create(client, uid="u-vijay", **overrides):
    store = client.app.state.container.store
    return ws.create_leave_request(store, **{
        "org_id": store.get_user(uid).org_id, "project_id": "proj-demo", "user_id": uid,
        "leave_type": "annual", "start_date": weekday(), "end_date": weekday(),
        "half_day": False, "days": 1, **overrides,
    })


def approve(client, req):
    return client.post(f"/api/leave/requests/{req['id']}/decide", json={"status": "approved"},
                       headers={"X-Demo-User": "u-priya"})


def test_notice_and_handover_validation(client):
    store = client.app.state.container.store
    org = store.get_user("u-vijay").org_id
    ws.upsert_leave_policy(store, org, "annual", annual_days=20, max_consecutive_days=10, min_notice_days=30)
    day = date.today() + timedelta(days=2)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    body = {"project_id": "proj-demo", "leave_type": "annual", "start_date": day.isoformat(), "end_date": day.isoformat()}
    headers = {"X-Demo-User": "u-vijay"}
    response = client.post("/api/leave/requests", json=body, headers=headers)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "insufficient_notice"
    body.update(start_date=weekday().isoformat(), end_date=(weekday() + timedelta(days=2)).isoformat(), handover_to="   ")
    response = client.post("/api/leave/requests", json=body, headers=headers)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "handover_required"
    buddy = store.get_user("u-ravi")
    store.add_user(buddy.model_copy(update={"status": "deactivated"}), "proj-demo")
    body["handover_to"] = buddy.id
    assert client.post("/api/leave/requests", json=body, headers=headers).status_code == 422
    # Sick leave does not require advance notice.
    body.update(leave_type="sick", start_date=day.isoformat(), end_date=day.isoformat(), handover_to=None)
    response = client.post("/api/leave/requests", json=body, headers={"X-Demo-User": "u-meera"})
    assert response.status_code == 200, response.text


def test_approval_rechecks_squad_capacity(client, monkeypatch):
    monkeypatch.setattr(workplace, "_user_team_id", lambda *args: "qa-squad")
    monkeypatch.setattr(workplace, "_team_member_ids", lambda *args: {"u-vijay", "u-ravi"})
    first, second = create(client), create(client, "u-ravi")
    assert approve(client, first).status_code == 200
    response = approve(client, second)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "team_capacity_conflict"
    assert ws.get_leave_request(client.app.state.container.store, second["id"])["status"] == "pending"


def test_reapproval_rechecks_balance_and_overlap(client):
    req = create(client, leave_type="personal", status="declined")
    store = client.app.state.container.store
    org = store.get_user("u-vijay").org_id
    ws.upsert_leave_policy(store, org, "personal", annual_days=0, max_consecutive_days=3, min_notice_days=1)
    response = approve(client, req)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "insufficient_balance"
    ws.upsert_leave_policy(store, org, "personal", annual_days=5, max_consecutive_days=3, min_notice_days=1)
    create(client)
    response = approve(client, req)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "overlapping_leave"


def test_business_days_including_maximum_date():
    assert workplace._business_days_between(date.max, date.max, False) == 1
    assert workplace._business_days_between(date(2026, 12, 7), date(2026, 12, 13), False) == 5
    assert workplace._business_days_between(date(2026, 12, 7), date(2026, 12, 7), True) == 0.5


def test_invalid_wallet_policy_does_not_partially_write(client):
    store = client.app.state.container.store
    org = store.get_user("u-admin").org_id
    before = ws.get_reimbursement_policies(store, org)
    response = client.patch("/api/reimbursements/policies", json={"limits": {"equipment": 100, "travel": -1}},
                            headers={"X-Demo-User": "u-admin"})
    assert response.status_code == 422
    assert ws.get_reimbursement_policies(store, org) == before


def test_legacy_usd_claim_cannot_be_paid_against_inr_caps(client):
    store = client.app.state.container.store
    org = store.get_user("u-vijay").org_id
    claim = ws.create_claim(store, org_id=org, project_id="proj-demo", user_id="u-vijay", category="equipment",
                            merchant="QA", description="QA receipt", amount_cents=100, currency="USD", incurred_on=date.today(),
                            receipt_uri="", receipt_name="qa.txt", receipt_mime="text/plain", status="rejected")
    ws.upsert_reimbursement_policy(store, org, "equipment", 0)
    response = client.post(f"/api/reimbursements/{claim['id']}/decide", json={"status": "paid"},
                           headers={"X-Demo-User": "u-priya"})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "legacy_currency"
    assert ws.get_claim(store, claim["id"])["status"] == "rejected"


def test_legacy_usd_caps_stay_separate_when_inr_caps_are_saved(client):
    store = client.app.state.container.store
    org = store.get_user("u-admin").org_id
    ws.upsert_reimbursement_policy(store, org, "equipment", 210_000)
    ws._mem(store)["reimbursement_policies"][(org, "equipment")]["currency"] = "USD"
    assert ws.get_legacy_reimbursement_policies(store, org)["equipment"] == 210_000
    assert ws.get_reimbursement_policies(store, org)["equipment"] == 150_000
    ws.upsert_reimbursement_policy(store, org, "equipment", 175_000)
    assert ws.get_reimbursement_policies(store, org)["equipment"] == 175_000
    assert ws.get_legacy_reimbursement_policies(store, org)["equipment"] == 210_000


def test_leave_roster_includes_mentor_and_excludes_deactivated_people():
    from types import SimpleNamespace

    users = {uid: SimpleNamespace(status=status) for uid, status in [("hire", "active"), ("mentor", "active")]}
    ob = SimpleNamespace(id="ob", new_hire_id="hire", status="active")
    program = SimpleNamespace(team_id="team", mentor_id="mentor")
    context = SimpleNamespace(
        store=SimpleNamespace(onboardings=lambda _: [ob], get_user=users.get, is_member=lambda project, uid: uid in users),
        lifecycle=SimpleNamespace(get_program=lambda _: program),
    )
    assert workplace._user_team_id(context, "project", "mentor") == "team"
    assert workplace._team_member_ids(context, "project", "team") == {"hire", "mentor"}
    users["mentor"].status = "deactivated"
    assert workplace._team_member_ids(context, "project", "team") == {"hire"}
