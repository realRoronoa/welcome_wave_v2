"""Year-boundary accounting and channel-scoped audio credentials."""
from datetime import date

import pytest

from app.adapters import workplace_store as ws
from app.api import workplace
from app.services import allowances, bill_forensics
from tests.test_workplace_readiness import client  # noqa: F401 - shared isolated demo fixture


FIXTURES = (client,)


def test_wallet_amounts_use_inr_and_indian_grouping():
    assert workplace._inr(123456789) == "₹12,34,567.89"
    parsed = bill_forensics._extract_financial_fields(
        "Acme India\nGSTIN 29ABCDE1234F1Z5\nInvoice INV-123\nTotal Paid INR 99,999.50\nGST: INR 18,000.00",
        "receipt.txt",
    )
    assert parsed["currency"] == "INR"
    assert parsed["amount_cents"] == 9_999_950


def test_wallet_flags_foreign_currency_instead_of_treating_it_as_inr():
    result = bill_forensics.analyze_bill(b"Vendor\nTotal paid $250.00", "text/plain", "receipt.txt")
    assert result["analysis"]["extracted"]["currency"] == "FOREIGN"
    assert result["analysis"]["verdict"] == "review_needed"
    assert result["amount_cents"] == 25_000


def test_wallet_never_mixes_preserved_usd_history_into_inr_totals():
    rows = [
        {"category": "equipment", "amount_cents": 25_000, "currency": "USD", "status": "paid", "incurred_on": "2026-03-01"},
        {"category": "equipment", "amount_cents": 10_000, "currency": "INR", "status": "paid", "incurred_on": "2026-03-02"},
    ]
    summary = workplace._wallet_summary_for(rows, ws.DEFAULT_REIMBURSEMENT_LIMITS, 2026)
    assert summary["paid_cents"] == 10_000

def test_cross_year_leave_is_split_by_business_days():
    row = {"start_date": "2026-12-30", "end_date": "2027-01-05", "half_day": False}
    assert allowances.leave_in_year(row, 2026) == 2
    assert allowances.leave_in_year(row, 2027) == 3
    assert allowances.leave_in_year(row, 2025) == 0
    assert allowances.allocations(date(2026, 12, 30), date(2027, 1, 5)) == {2026: 2, 2027: 3}


def test_half_day_leap_year_and_maximum_year():
    assert allowances.leave_in_year({"start_date": "2028-02-29", "end_date": "2028-02-29", "half_day": True}, 2028) == 0.5
    assert allowances.business_days(date.max, date.max) == 1
    assert allowances.business_days(date(2026, 12, 12), date(2026, 12, 13)) == 0


def test_leave_resets_without_erasing_history_or_carrying_unused_days():
    rows = [{"start_date": "2026-12-30", "end_date": "2027-01-05", "half_day": False,
             "leave_type": "annual", "days": 5, "status": "approved"}]
    policies = ws.DEFAULT_LEAVE_POLICIES
    prev = workplace._leave_balances_for(rows, policies, 2026)[0]
    nxt = workplace._leave_balances_for(rows, policies, 2027)[0]
    empty = workplace._leave_balances_for(rows, policies, 2028)[0]
    assert prev["used_days"] == 2 and prev["remaining_days"] == 18
    assert nxt["used_days"] == 3 and nxt["remaining_days"] == 17
    assert empty["used_days"] == 0 and empty["remaining_days"] == 20
    assert rows[0]["days"] == 5


def test_each_year_is_checked_before_accepting_new_year_leave():
    policies = {**ws.DEFAULT_LEAVE_POLICIES, "annual": {**ws.DEFAULT_LEAVE_POLICIES["annual"], "annual_days": 2}}
    with pytest.raises(workplace.HTTPException) as exc:
        workplace._check_yearly_leave([], policies, "annual", date(2026, 12, 30), date(2027, 1, 5), False)
    assert exc.value.status_code == 409 and "2027" in exc.value.detail["message"]


def test_reimbursements_charge_the_receipt_year():
    rows = [{"category": "equipment", "amount_cents": 150_000, "status": "paid", "incurred_on": "2026-12-31"}]
    assert workplace._wallet_summary_for(rows, ws.DEFAULT_REIMBURSEMENT_LIMITS, 2026)["approved_cents"] == 150_000
    assert workplace._wallet_summary_for(rows, ws.DEFAULT_REIMBURSEMENT_LIMITS, 2027)["approved_cents"] == 0
    assert workplace._wallet_summary_for(rows, ws.DEFAULT_REIMBURSEMENT_LIMITS, 2027)["remaining_cents"] == 300_000


@pytest.mark.parametrize("endpoint", ["leave/summary", "reimbursements/summary"])
def test_year_selection_is_explicit_and_validated(client, endpoint):
    headers = {"X-Demo-User": "u-vijay"}
    r = client.get(f"/api/{endpoint}?project_id=proj-demo&year=2028", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["allowance_year"] == 2028
    assert r.json()["rollover_policy"] == "calendar_year_no_carryover"
    assert client.get(f"/api/{endpoint}?project_id=proj-demo&year=10000", headers=headers).status_code == 422
    assert client.get(f"/api/{endpoint}?project_id=proj-demo&year=0", headers=headers).status_code == 422


def test_huddle_credentials_are_scoped_and_do_not_publish_presence(client, monkeypatch):
    headers = {"X-Demo-User": "u-vijay"}
    channels = client.get("/api/team-chat/channels?project_id=proj-demo", headers=headers).json()["channels"]
    channel = next(c for c in channels if c["kind"] == "team")
    c = client.app.state.container
    c.settings.agora_app_id = "a" * 32
    c.settings.agora_app_certificate = "b" * 32
    issued = []
    monkeypatch.setattr(workplace.platform, "client_token", lambda settings, room, uid: issued.append((room, uid)) or "signed-test-token")
    path = f"/api/team-chat/channels/{channel['id']}/huddle"
    before = ws.get_huddle(c.store, channel["id"])
    first = client.post(path, json={"action": "connect"}, headers=headers)
    assert first.status_code == 200, first.text
    data = first.json()
    assert data["token"] == "signed-test-token" and data["channel"].startswith("wwhud_")
    assert "certificate" not in str(data).lower()
    assert 0 < data["uid"] < 2**32
    second = client.post(path, json={"action": "connect"}, headers=headers).json()
    assert second["channel"] == data["channel"] and second["uid"] == data["uid"]
    assert ws.get_huddle(c.store, channel["id"]) == before
    assert client.post(path, json={"action": "connect"}, headers={"X-Demo-User": "u-arjun"}).status_code == 403
    assert client.post(path, json={"action": "connect"}).status_code == 401


def test_huddle_does_not_pretend_audio_works_without_provider_credentials(client):
    headers = {"X-Demo-User": "u-vijay"}
    channel = client.get("/api/team-chat/channels?project_id=proj-demo", headers=headers).json()["channels"][0]
    r = client.post(f"/api/team-chat/channels/{channel['id']}/huddle", json={"action": "connect"}, headers=headers)
    assert r.status_code == 503
