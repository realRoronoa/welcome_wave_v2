"""Dual-mode persistence (Postgres + MemoryStore) for Reimbursements, Leave, and Team Chat."""
from __future__ import annotations

import json
import threading
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal

DEFAULT_REIMBURSEMENT_LIMITS: dict[str, int] = {
    "equipment": 150_000,  # ₹1,500.00 — ergonomic setup, monitor, keyboard, headset
    "learning": 80_000,    # ₹800.00   — books, courses, certifications, conferences
    "workspace": 50_000,   # ₹500.00   — internet stipend, co-working day passes
    "travel": 20_000,      # ₹200.00   — team offsites, transit, working meals
}

DEFAULT_LEAVE_POLICIES: dict[str, dict] = {
    "annual": {"leave_type": "annual", "annual_days": 20.0, "max_consecutive_days": 10, "min_notice_days": 2},
    "sick": {"leave_type": "sick", "annual_days": 10.0, "max_consecutive_days": 10, "min_notice_days": 0},
    "personal": {"leave_type": "personal", "annual_days": 5.0, "max_consecutive_days": 3, "min_notice_days": 1},
}

_lock = threading.RLock()

_MEM_TABLES = (
    "reimbursement_policies",
    "reimbursement_claims",
    "leave_policies",
    "leave_requests",
    "team_channels",
    "team_messages",
    "team_channel_reads",
    "team_message_bookmarks",
    "team_huddles",
)


@contextmanager
def workplace_writing(store, org_id: str):
    """Serialize policy checks and their writes across API processes, without serializing different organisations."""
    if is_postgres(store):
        with store.writing():
            store.run("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))", key="workplace:" + org_id)
            yield
    else:
        with _lock:
            yield


def _now() -> datetime:
    return datetime.now(timezone.utc)


def is_postgres(store) -> bool:
    from sqlalchemy.engine import Engine

    return isinstance(getattr(store, "engine", None), Engine)


def _is_uuid(value) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def _inner(store):
    return store.__dict__.get("_store", store)


def _mem(store) -> dict[str, dict]:
    state = _inner(store).__dict__.setdefault("workplace_rows", {})
    for key in _MEM_TABLES:
        state.setdefault(key, {})
    return state


def _announce(store, topic: str, org_id: str, project_id: str | None = None) -> None:
    hub = store.__dict__.get("_hub")
    if hub is not None:
        hub.publish({"o": str(org_id), "t": topic, "p": str(project_id) if project_id else None})


def _user_meta(store, user_id: str | None) -> tuple[str | None, str | None]:
    if not user_id:
        return None, None
    u = store.get_user(str(user_id))
    return (u.name, u.role) if u else (None, None)


def _clean_val(v):
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, date):
        return v.isoformat()
    return v


def _clean(row: dict) -> dict:
    return {k: _clean_val(v) for k, v in row.items()}


def _as_json_obj(v, default=None):
    if v is None:
        return default
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return default
    return v


# ---------------------------------------------------------------- Reimbursements
def get_reimbursement_policies(store, org_id: str) -> dict[str, int]:
    out = dict(DEFAULT_REIMBURSEMENT_LIMITS)
    if is_postgres(store):
        if not _is_uuid(org_id):
            return out
        for r in store.rows("SELECT category, annual_limit_cents, currency FROM reimbursement_policies WHERE org_id = CAST(:o AS uuid)", o=org_id):
            if str(r["currency"]) == "INR":
                out[str(r["category"])] = int(r["annual_limit_cents"])
        return out
    with _lock:
        for (o, cat), row in _mem(store)["reimbursement_policies"].items():
            if o == org_id and row.get("currency", "INR") == "INR":
                out[cat] = int(row["annual_limit_cents"])
    return out


def get_legacy_reimbursement_policies(store, org_id: str) -> dict[str, int]:
    """Return old USD caps for display only; they never enter INR budget calculations."""
    if is_postgres(store):
        if not _is_uuid(org_id):
            return {}
        return {
            str(r["category"]): int(r["amount_cents"])
            for r in store.rows(
                """SELECT category, CASE WHEN currency = 'USD' THEN annual_limit_cents ELSE legacy_usd_limit_cents END AS amount_cents
                   FROM reimbursement_policies WHERE org_id = CAST(:o AS uuid)
                     AND (currency = 'USD' OR legacy_usd_limit_cents IS NOT NULL)""",
                o=org_id,
            )
        }
    with _lock:
        return {
            cat: int(row.get("legacy_usd_limit_cents") if row.get("currency", "INR") == "INR" else row["annual_limit_cents"])
            for (o, cat), row in _mem(store)["reimbursement_policies"].items()
            if o == org_id and (row.get("currency", "INR") == "USD" or row.get("legacy_usd_limit_cents") is not None)
        }


def upsert_reimbursement_policy(store, org_id: str, category: str, annual_limit_cents: int) -> dict[str, int]:
    if is_postgres(store):
        store.run(
            """INSERT INTO reimbursement_policies (org_id, category, annual_limit_cents, currency, updated_at)
               VALUES (CAST(:o AS uuid), :c, :l, 'INR', now())
               ON CONFLICT (org_id, category) DO UPDATE SET
                 legacy_usd_limit_cents = CASE WHEN reimbursement_policies.currency = 'USD'
                   THEN reimbursement_policies.annual_limit_cents ELSE reimbursement_policies.legacy_usd_limit_cents END,
                 annual_limit_cents = EXCLUDED.annual_limit_cents, currency = 'INR', updated_at = now()""",
            o=org_id, c=category, l=int(annual_limit_cents),
        )
    else:
        with _lock:
            existing = _mem(store)["reimbursement_policies"].get((org_id, category), {})
            legacy_usd = (
                int(existing["annual_limit_cents"])
                if existing.get("currency") == "USD"
                else existing.get("legacy_usd_limit_cents")
            )
            _mem(store)["reimbursement_policies"][(org_id, category)] = {
                "org_id": org_id,
                "category": category,
                "annual_limit_cents": int(annual_limit_cents),
                "currency": "INR",
                "legacy_usd_limit_cents": legacy_usd,
                "updated_at": _now(),
            }
        _announce(store, "wallet", org_id)
    return get_reimbursement_policies(store, org_id)


_CLAIM_PG_COLS = """
    c.id, c.org_id, c.project_id, c.user_id, c.category, c.merchant, c.description,
    c.amount_cents, c.currency, c.incurred_on, c.receipt_uri, c.receipt_name, c.receipt_mime,
    c.receipt_hash, c.ai_analysis,
    c.status, c.reviewer_id, c.review_note, c.reviewed_at, c.created_at,
    (SELECT u.name FROM users u WHERE u.id = c.user_id) AS user_name,
    (SELECT CAST(u.role AS text) FROM users u WHERE u.id = c.user_id) AS user_role,
    (SELECT r.name FROM users r WHERE r.id = c.reviewer_id) AS reviewer_name
"""


def _shape_claim_mem(store, r: dict) -> dict:
    uname, urole = _user_meta(store, r.get("user_id"))
    rname, _ = _user_meta(store, r.get("reviewer_id"))
    return _clean({
        **r,
        "receipt_hash": r.get("receipt_hash") or "",
        "ai_analysis": _as_json_obj(r.get("ai_analysis"), None),
        "user_name": uname,
        "user_role": urole,
        "reviewer_name": rname,
    })


def list_claims(store, org_id: str, project_id: str, *, user_id: str | None = None) -> list[dict]:
    if is_postgres(store):
        if not _is_uuid(project_id) or (user_id and not _is_uuid(user_id)):
            return []
        rows = store.rows(
            f"""SELECT {_CLAIM_PG_COLS} FROM reimbursement_claims c
                WHERE c.project_id = CAST(:p AS uuid)
                  AND (CAST(:u AS uuid) IS NULL OR c.user_id = CAST(:u AS uuid))
                ORDER BY c.created_at DESC, c.id""",
            p=project_id, u=user_id,
        )
        return [_clean({**r, "ai_analysis": _as_json_obj(r.get("ai_analysis"), None)}) for r in rows]
    with _lock:
        rows = [
            dict(r)
            for r in _mem(store)["reimbursement_claims"].values()
            if r["org_id"] == org_id and r["project_id"] == project_id and (user_id is None or r["user_id"] == user_id)
        ]
    rows.sort(key=lambda r: (r["created_at"], r["id"]), reverse=True)
    return [_shape_claim_mem(store, r) for r in rows]


def get_claim(store, claim_id: str) -> dict | None:
    if is_postgres(store):
        if not _is_uuid(claim_id):
            return None
        row = store.one(f"SELECT {_CLAIM_PG_COLS} FROM reimbursement_claims c WHERE c.id = CAST(:i AS uuid)", i=claim_id)
        return _clean({**row, "ai_analysis": _as_json_obj(row.get("ai_analysis"), None)}) if row else None
    with _lock:
        r = _mem(store)["reimbursement_claims"].get(claim_id)
        r = dict(r) if r else None
    return _shape_claim_mem(store, r) if r else None


def create_claim(
    store,
    *,
    claim_id: str | None = None,
    org_id: str,
    project_id: str,
    user_id: str,
    category: str,
    merchant: str,
    description: str,
    amount_cents: int,
    currency: str = "INR",
    incurred_on: date,
    receipt_uri: str,
    receipt_name: str,
    receipt_mime: str,
    receipt_hash: str = "",
    ai_analysis: dict | None = None,
    status: str = "pending",
    reviewer_id: str | None = None,
    review_note: str = "",
    reviewed_at: datetime | None = None,
    created_at: datetime | None = None,
) -> dict:
    cid = claim_id or str(uuid.uuid4())
    at = created_at or _now()
    if is_postgres(store):
        store.run(
            """INSERT INTO reimbursement_claims (
                   id, org_id, project_id, user_id, category, merchant, description,
                   amount_cents, currency, incurred_on, receipt_uri, receipt_name, receipt_mime,
                   receipt_hash, ai_analysis,
                   status, reviewer_id, review_note, reviewed_at, created_at
               ) VALUES (
                   CAST(:id AS uuid), CAST(:o AS uuid), CAST(:p AS uuid), CAST(:u AS uuid),
                   :cat, :m, :d, :amt, :cur, :dt, :uri, :rname, :rmime,
                   :rhash, CAST(:ai AS jsonb),
                   :st, CAST(:rev AS uuid), :note, :rev_at, :at
               ) ON CONFLICT (id) DO NOTHING""",
            id=cid, o=org_id, p=project_id, u=user_id, cat=category, m=merchant, d=description,
            amt=int(amount_cents), cur=currency, dt=incurred_on, uri=receipt_uri, rname=receipt_name,
            rmime=receipt_mime, rhash=receipt_hash, ai=json.dumps(ai_analysis) if ai_analysis is not None else None,
            st=status, rev=reviewer_id, note=review_note, rev_at=reviewed_at, at=at,
        )
        return get_claim(store, cid) or {}
    with _lock:
        row = {
            "id": cid, "org_id": org_id, "project_id": project_id, "user_id": user_id,
            "category": category, "merchant": merchant, "description": description,
            "amount_cents": int(amount_cents), "currency": currency, "incurred_on": incurred_on,
            "receipt_uri": receipt_uri, "receipt_name": receipt_name, "receipt_mime": receipt_mime,
            "receipt_hash": receipt_hash, "ai_analysis": ai_analysis,
            "status": status, "reviewer_id": reviewer_id, "review_note": review_note,
            "reviewed_at": reviewed_at, "created_at": at,
        }
        _mem(store)["reimbursement_claims"].setdefault(cid, row)
    _announce(store, "wallet", org_id, project_id)
    return get_claim(store, cid) or {}


def update_claim_analysis(store, claim_id: str, *, ai_analysis: dict, receipt_hash: str | None = None) -> dict | None:
    if is_postgres(store):
        if not _is_uuid(claim_id):
            return None
        store.run(
            """UPDATE reimbursement_claims
               SET ai_analysis = CAST(:ai AS jsonb),
                   receipt_hash = COALESCE(NULLIF(:rh, ''), receipt_hash)
               WHERE id = CAST(:i AS uuid)""",
            ai=json.dumps(ai_analysis), rh=receipt_hash or "", i=claim_id,
        )
        return get_claim(store, claim_id)
    with _lock:
        r = _mem(store)["reimbursement_claims"].get(claim_id)
        if not r:
            return None
        r["ai_analysis"] = ai_analysis
        if receipt_hash:
            r["receipt_hash"] = receipt_hash
        org_id, project_id = r["org_id"], r["project_id"]
    _announce(store, "wallet", org_id, project_id)
    return get_claim(store, claim_id)


def decide_claim(store, claim_id: str, *, status: str, reviewer_id: str, review_note: str = "") -> dict | None:
    if is_postgres(store):
        if not _is_uuid(claim_id):
            return None
        store.run(
            """UPDATE reimbursement_claims
               SET status = :st, reviewer_id = CAST(:r AS uuid), review_note = :n, reviewed_at = now()
               WHERE id = CAST(:i AS uuid)""",
            st=status, r=reviewer_id, n=review_note, i=claim_id,
        )
        return get_claim(store, claim_id)
    with _lock:
        r = _mem(store)["reimbursement_claims"].get(claim_id)
        if not r:
            return None
        r.update(status=status, reviewer_id=reviewer_id, review_note=review_note, reviewed_at=_now())
        org_id, project_id = r["org_id"], r["project_id"]
    _announce(store, "wallet", org_id, project_id)
    return get_claim(store, claim_id)


def delete_claim(store, claim_id: str) -> dict | None:
    existing = get_claim(store, claim_id)
    if not existing:
        return None
    if is_postgres(store):
        if not _is_uuid(claim_id):
            return None
        store.run("DELETE FROM reimbursement_claims WHERE id = CAST(:i AS uuid)", i=claim_id)
        return existing
    with _lock:
        r = _mem(store)["reimbursement_claims"].pop(claim_id, None)
        if not r:
            return None
        org_id, project_id = r["org_id"], r["project_id"]
    _announce(store, "wallet", org_id, project_id)
    return existing


# ---------------------------------------------------------------- Leave / Time off
def get_leave_policies(store, org_id: str) -> dict[str, dict]:
    out = {k: dict(v) for k, v in DEFAULT_LEAVE_POLICIES.items()}
    if is_postgres(store):
        if not _is_uuid(org_id):
            return out
        for r in store.rows(
            "SELECT leave_type, annual_days, max_consecutive_days, min_notice_days FROM leave_policies WHERE org_id = CAST(:o AS uuid)",
            o=org_id,
        ):
            lt = str(r["leave_type"])
            out[lt] = {
                "leave_type": lt,
                "annual_days": float(r["annual_days"]),
                "max_consecutive_days": int(r["max_consecutive_days"]),
                "min_notice_days": int(r["min_notice_days"]),
            }
        return out
    with _lock:
        for (o, lt), row in _mem(store)["leave_policies"].items():
            if o == org_id:
                out[lt] = {
                    "leave_type": lt,
                    "annual_days": float(row["annual_days"]),
                    "max_consecutive_days": int(row["max_consecutive_days"]),
                    "min_notice_days": int(row["min_notice_days"]),
                }
    return out


def upsert_leave_policy(
    store,
    org_id: str,
    leave_type: str,
    *,
    annual_days: float,
    max_consecutive_days: int,
    min_notice_days: int = 0,
) -> dict[str, dict]:
    if is_postgres(store):
        store.run(
            """INSERT INTO leave_policies (org_id, leave_type, annual_days, max_consecutive_days, min_notice_days, updated_at)
               VALUES (CAST(:o AS uuid), :lt, :ad, :mc, :mn, now())
               ON CONFLICT (org_id, leave_type) DO UPDATE
               SET annual_days = EXCLUDED.annual_days,
                   max_consecutive_days = EXCLUDED.max_consecutive_days,
                   min_notice_days = EXCLUDED.min_notice_days,
                   updated_at = now()""",
            o=org_id, lt=leave_type, ad=round(float(annual_days), 1), mc=int(max_consecutive_days), mn=int(min_notice_days),
        )
    else:
        with _lock:
            _mem(store)["leave_policies"][(org_id, leave_type)] = {
                "org_id": org_id,
                "leave_type": leave_type,
                "annual_days": round(float(annual_days), 1),
                "max_consecutive_days": int(max_consecutive_days),
                "min_notice_days": int(min_notice_days),
                "updated_at": _now(),
            }
        _announce(store, "leave", org_id)
    return get_leave_policies(store, org_id)


_LEAVE_PG_COLS = """
    l.id, l.org_id, l.project_id, l.user_id, l.leave_type, l.start_date, l.end_date,
    l.half_day, l.days, l.reason, l.handover_to, l.handover_notes, l.status, l.reviewer_id, l.review_note,
    l.reviewed_at, l.created_at,
    (SELECT u.name FROM users u WHERE u.id = l.user_id) AS user_name,
    (SELECT CAST(u.role AS text) FROM users u WHERE u.id = l.user_id) AS user_role,
    (SELECT h.name FROM users h WHERE h.id = l.handover_to) AS handover_name,
    (SELECT r.name FROM users r WHERE r.id = l.reviewer_id) AS reviewer_name
"""


def _shape_leave_mem(store, r: dict) -> dict:
    uname, urole = _user_meta(store, r.get("user_id"))
    hname, _ = _user_meta(store, r.get("handover_to"))
    rname, _ = _user_meta(store, r.get("reviewer_id"))
    return _clean({
        **r,
        "handover_notes": r.get("handover_notes") or "",
        "user_name": uname,
        "user_role": urole,
        "handover_name": hname,
        "reviewer_name": rname,
    })


def list_leave_requests(store, org_id: str, project_id: str, *, user_id: str | None = None) -> list[dict]:
    if is_postgres(store):
        if not _is_uuid(project_id) or (user_id and not _is_uuid(user_id)):
            return []
        rows = store.rows(
            f"""SELECT {_LEAVE_PG_COLS} FROM leave_requests l
                WHERE l.project_id = CAST(:p AS uuid)
                  AND (CAST(:u AS uuid) IS NULL OR l.user_id = CAST(:u AS uuid))
                ORDER BY l.start_date DESC, l.created_at DESC""",
            p=project_id, u=user_id,
        )
        return [_clean(r) for r in rows]
    with _lock:
        rows = [
            dict(r)
            for r in _mem(store)["leave_requests"].values()
            if r["org_id"] == org_id and r["project_id"] == project_id and (user_id is None or r["user_id"] == user_id)
        ]
    rows.sort(key=lambda r: (r["start_date"], r["created_at"]), reverse=True)
    return [_shape_leave_mem(store, r) for r in rows]


def get_leave_request(store, leave_id: str) -> dict | None:
    if is_postgres(store):
        if not _is_uuid(leave_id):
            return None
        row = store.one(f"SELECT {_LEAVE_PG_COLS} FROM leave_requests l WHERE l.id = CAST(:i AS uuid)", i=leave_id)
        return _clean(row) if row else None
    with _lock:
        r = _mem(store)["leave_requests"].get(leave_id)
        r = dict(r) if r else None
    return _shape_leave_mem(store, r) if r else None


def create_leave_request(
    store,
    *,
    leave_id: str | None = None,
    org_id: str,
    project_id: str,
    user_id: str,
    leave_type: str,
    start_date: date,
    end_date: date,
    half_day: bool,
    days: float,
    reason: str = "",
    handover_to: str | None = None,
    handover_notes: str = "",
    status: str = "pending",
    reviewer_id: str | None = None,
    review_note: str = "",
    reviewed_at: datetime | None = None,
    created_at: datetime | None = None,
) -> dict:
    lid = leave_id or str(uuid.uuid4())
    at = created_at or _now()
    if is_postgres(store):
        store.run(
            """INSERT INTO leave_requests (
                   id, org_id, project_id, user_id, leave_type, start_date, end_date,
                   half_day, days, reason, handover_to, handover_notes, status, reviewer_id, review_note, reviewed_at, created_at
               ) VALUES (
                   CAST(:id AS uuid), CAST(:o AS uuid), CAST(:p AS uuid), CAST(:u AS uuid),
                   :lt, :s, :e, :hd, :d, :rsn, CAST(:ho AS uuid), :hnotes, :st, CAST(:rev AS uuid), :note, :rev_at, :at
               ) ON CONFLICT (id) DO NOTHING""",
            id=lid, o=org_id, p=project_id, u=user_id, lt=leave_type, s=start_date, e=end_date,
            hd=bool(half_day), d=round(float(days), 1), rsn=reason, ho=handover_to, hnotes=handover_notes,
            st=status, rev=reviewer_id, note=review_note, rev_at=reviewed_at, at=at,
        )
        return get_leave_request(store, lid) or {}
    with _lock:
        row = {
            "id": lid, "org_id": org_id, "project_id": project_id, "user_id": user_id,
            "leave_type": leave_type, "start_date": start_date, "end_date": end_date,
            "half_day": bool(half_day), "days": round(float(days), 1), "reason": reason,
            "handover_to": handover_to, "handover_notes": handover_notes, "status": status,
            "reviewer_id": reviewer_id, "review_note": review_note, "reviewed_at": reviewed_at, "created_at": at,
        }
        _mem(store)["leave_requests"].setdefault(lid, row)
    _announce(store, "leave", org_id, project_id)
    return get_leave_request(store, lid) or {}


def update_leave_status(
    store,
    leave_id: str,
    *,
    status: str,
    reviewer_id: str | None = None,
    review_note: str = "",
) -> dict | None:
    if is_postgres(store):
        if not _is_uuid(leave_id):
            return None
        store.run(
            """UPDATE leave_requests
               SET status = :st, reviewer_id = COALESCE(CAST(:r AS uuid), reviewer_id),
                   review_note = :n, reviewed_at = now()
               WHERE id = CAST(:i AS uuid)""",
            st=status, r=reviewer_id, n=review_note, i=leave_id,
        )
        return get_leave_request(store, leave_id)
    with _lock:
        r = _mem(store)["leave_requests"].get(leave_id)
        if not r:
            return None
        r.update(status=status, review_note=review_note, reviewed_at=_now())
        if reviewer_id is not None:
            r["reviewer_id"] = reviewer_id
        org_id, project_id = r["org_id"], r["project_id"]
    _announce(store, "leave", org_id, project_id)
    return get_leave_request(store, leave_id)


# ---------------------------------------------------------------- Team Chat
def list_channels(store, org_id: str, project_id: str) -> list[dict]:
    if is_postgres(store):
        if not _is_uuid(project_id):
            return []
        rows = store.rows(
            """SELECT id, org_id, project_id, team_id, kind, slug, name, topic, dm_key, dm_participants, created_by, created_at
               FROM team_channels WHERE project_id = CAST(:p AS uuid)
               ORDER BY CASE kind WHEN 'project' THEN 0 WHEN 'team' THEN 1 ELSE 2 END, created_at, name""",
            p=project_id,
        )
        return [_clean({**r, "dm_participants": list(r.get("dm_participants") or [])}) for r in rows]
    order = {"project": 0, "team": 1, "dm": 2}
    with _lock:
        rows = [
            dict(r)
            for r in _mem(store)["team_channels"].values()
            if r["org_id"] == org_id and r["project_id"] == project_id
        ]
    rows.sort(key=lambda r: (order.get(r["kind"], 9), r["created_at"], r["name"]))
    return [_clean({**r, "dm_participants": list(r.get("dm_participants") or [])}) for r in rows]


def get_channel(store, channel_id: str) -> dict | None:
    if is_postgres(store):
        if not _is_uuid(channel_id):
            return None
        r = store.one(
            """SELECT id, org_id, project_id, team_id, kind, slug, name, topic, dm_key, dm_participants, created_by, created_at
               FROM team_channels WHERE id = CAST(:i AS uuid)""",
            i=channel_id,
        )
        return _clean({**r, "dm_participants": list(r.get("dm_participants") or [])}) if r else None
    with _lock:
        r = _mem(store)["team_channels"].get(channel_id)
        r = dict(r) if r else None
    return _clean({**r, "dm_participants": list(r.get("dm_participants") or [])}) if r else None


def ensure_channel(
    store,
    *,
    channel_id: str | None = None,
    org_id: str,
    project_id: str,
    kind: str,
    slug: str,
    name: str,
    topic: str = "",
    team_id: str | None = None,
    dm_key: str | None = None,
    dm_participants: list[str] | None = None,
    created_by: str | None = None,
    created_at: datetime | None = None,
) -> dict:
    cid = channel_id or str(uuid.uuid4())
    at = created_at or _now()
    parts = [str(x) for x in (dm_participants or [])]
    if is_postgres(store):
        store.run(
            """INSERT INTO team_channels (
                   id, org_id, project_id, team_id, kind, slug, name, topic, dm_key, dm_participants, created_by, created_at
               ) VALUES (
                   CAST(:id AS uuid), CAST(:o AS uuid), CAST(:p AS uuid), CAST(:t AS uuid),
                   :k, :slug, :name, :topic, :dmk, :parts, CAST(:cb AS uuid), :at
               ) ON CONFLICT (project_id, slug) DO NOTHING""",
            id=cid, o=org_id, p=project_id, t=team_id, k=kind, slug=slug, name=name,
            topic=topic, dmk=dm_key, parts=parts, cb=created_by, at=at,
        )
        row = store.one(
            """SELECT id, org_id, project_id, team_id, kind, slug, name, topic, dm_key, dm_participants, created_by, created_at
               FROM team_channels WHERE project_id = CAST(:p AS uuid) AND slug = :slug""",
            p=project_id, slug=slug,
        )
        return _clean({**row, "dm_participants": list(row.get("dm_participants") or [])}) if row else {}
    with _lock:
        existing = next(
            (r for r in _mem(store)["team_channels"].values() if r["project_id"] == project_id and r["slug"] == slug),
            None,
        )
        if existing:
            return _clean({**existing, "dm_participants": list(existing.get("dm_participants") or [])})
        row = {
            "id": cid, "org_id": org_id, "project_id": project_id, "team_id": team_id,
            "kind": kind, "slug": slug, "name": name, "topic": topic,
            "dm_key": dm_key, "dm_participants": parts, "created_by": created_by, "created_at": at,
        }
        _mem(store)["team_channels"][cid] = row
    _announce(store, "teamchat", org_id, project_id)
    return _clean({**row, "dm_participants": parts})


_MSG_PG_COLS = """
    m.id, m.org_id, m.project_id, m.channel_id, m.sender_id, m.body, m.parent_id,
    m.attachment, m.reactions, m.pinned, m.edited_at, m.poll, m.metadata, m.created_at,
    (SELECT u.name FROM users u WHERE u.id = m.sender_id) AS sender_name,
    (SELECT CAST(u.role AS text) FROM users u WHERE u.id = m.sender_id) AS sender_role,
    (SELECT p.body FROM team_messages p WHERE p.id = m.parent_id) AS parent_body,
    (SELECT pu.name FROM team_messages p JOIN users pu ON pu.id = p.sender_id WHERE p.id = m.parent_id) AS parent_sender_name,
    (SELECT CAST(count(*) AS int) FROM team_messages r WHERE r.parent_id = m.id) AS reply_count
"""


def _shape_msg_mem(store, r: dict, msgs_by_id: dict[str, dict]) -> dict:
    sname, srole = _user_meta(store, r.get("sender_id"))
    parent = msgs_by_id.get(r["parent_id"]) if r.get("parent_id") else None
    pname = _user_meta(store, parent.get("sender_id"))[0] if parent else None
    rcount = sum(1 for other in msgs_by_id.values() if other.get("parent_id") == r["id"])
    return _clean({
        **r,
        "reactions": {k: list(v) for k, v in (r.get("reactions") or {}).items() if v},
        "poll": _as_json_obj(r.get("poll"), None),
        "metadata": _as_json_obj(r.get("metadata"), {}) or {},
        "edited_at": r.get("edited_at"),
        "sender_name": sname,
        "sender_role": srole,
        "parent_body": parent.get("body") if parent else None,
        "parent_sender_name": pname,
        "reply_count": rcount,
    })


def list_messages(store, channel_id: str, *, limit: int = 160) -> list[dict]:
    if is_postgres(store):
        if not _is_uuid(channel_id):
            return []
        rows = store.rows(
            f"""SELECT * FROM (
                    SELECT {_MSG_PG_COLS}
                    FROM team_messages m
                    WHERE m.channel_id = CAST(:c AS uuid)
                    ORDER BY m.created_at DESC, m.id DESC
                    LIMIT :lim
                ) recent ORDER BY recent.created_at ASC, recent.id ASC""",
            c=channel_id, lim=int(limit),
        )
        return [
            _clean({
                **r,
                "reactions": dict(r.get("reactions") or {}),
                "poll": _as_json_obj(r.get("poll"), None),
                "metadata": _as_json_obj(r.get("metadata"), {}) or {},
                "reply_count": int(r.get("reply_count") or 0),
            })
            for r in rows
        ]
    with _lock:
        all_msgs = _mem(store)["team_messages"]
        rows = [dict(r) for r in all_msgs.values() if r["channel_id"] == channel_id]
        rows.sort(key=lambda r: (r["created_at"], r["id"]))
        rows = rows[-limit:]
        return [_shape_msg_mem(store, r, all_msgs) for r in rows]


def get_message(store, message_id: str) -> dict | None:
    if is_postgres(store):
        if not _is_uuid(message_id):
            return None
        r = store.one(f"SELECT {_MSG_PG_COLS} FROM team_messages m WHERE m.id = CAST(:i AS uuid)", i=message_id)
        if not r:
            return None
        return _clean({
            **r,
            "reactions": dict(r.get("reactions") or {}),
            "poll": _as_json_obj(r.get("poll"), None),
            "metadata": _as_json_obj(r.get("metadata"), {}) or {},
            "reply_count": int(r.get("reply_count") or 0),
        })
    with _lock:
        all_msgs = _mem(store)["team_messages"]
        r = all_msgs.get(message_id)
        return _shape_msg_mem(store, dict(r), all_msgs) if r else None


def create_message(
    store,
    *,
    message_id: str | None = None,
    org_id: str,
    project_id: str,
    channel_id: str,
    sender_id: str,
    body: str,
    parent_id: str | None = None,
    attachment: dict | None = None,
    reactions: dict[str, list[str]] | None = None,
    pinned: bool = False,
    poll: dict | None = None,
    metadata: dict | None = None,
    created_at: datetime | None = None,
) -> dict:
    mid = message_id or str(uuid.uuid4())
    at = created_at or _now()
    rx = {k: list(v) for k, v in (reactions or {}).items() if v}
    meta = dict(metadata or {})
    if is_postgres(store):
        store.run(
            """INSERT INTO team_messages (
                   id, org_id, project_id, channel_id, sender_id, body, parent_id, attachment, reactions, pinned, poll, metadata, created_at
               ) VALUES (
                   CAST(:id AS uuid), CAST(:o AS uuid), CAST(:p AS uuid), CAST(:c AS uuid), CAST(:s AS uuid),
                   :body, CAST(:par AS uuid), CAST(:att AS jsonb), CAST(:rx AS jsonb), :pin,
                   CAST(:poll AS jsonb), CAST(:meta AS jsonb), :at
               ) ON CONFLICT (id) DO NOTHING""",
            id=mid, o=org_id, p=project_id, c=channel_id, s=sender_id, body=body,
            par=parent_id, att=json.dumps(attachment) if attachment is not None else None,
            rx=json.dumps(rx), pin=bool(pinned),
            poll=json.dumps(poll) if poll is not None else None,
            meta=json.dumps(meta), at=at,
        )
        return get_message(store, mid) or {}
    with _lock:
        row = {
            "id": mid, "org_id": org_id, "project_id": project_id, "channel_id": channel_id,
            "sender_id": sender_id, "body": body, "parent_id": parent_id,
            "attachment": attachment, "reactions": rx, "pinned": bool(pinned),
            "edited_at": None, "poll": poll, "metadata": meta, "created_at": at,
        }
        _mem(store)["team_messages"].setdefault(mid, row)
    _announce(store, "teamchat", org_id, project_id)
    return get_message(store, mid) or {}


def edit_message(store, message_id: str, *, body: str) -> dict | None:
    if is_postgres(store):
        if not _is_uuid(message_id):
            return None
        store.run(
            "UPDATE team_messages SET body = :b, edited_at = now() WHERE id = CAST(:i AS uuid)",
            b=body, i=message_id,
        )
        return get_message(store, message_id)
    with _lock:
        r = _mem(store)["team_messages"].get(message_id)
        if not r:
            return None
        r["body"] = body
        r["edited_at"] = _now()
        org_id, project_id = r["org_id"], r["project_id"]
    _announce(store, "teamchat", org_id, project_id)
    return get_message(store, message_id)


def delete_message(store, message_id: str) -> dict | None:
    existing = get_message(store, message_id)
    if not existing:
        return None
    if is_postgres(store):
        if not _is_uuid(message_id):
            return None
        store.run("DELETE FROM team_messages WHERE id = CAST(:i AS uuid)", i=message_id)
        return existing
    with _lock:
        r = _mem(store)["team_messages"].pop(message_id, None)
        if not r:
            return None
        # Clear any bookmarks referencing this message
        bms = _mem(store)["team_message_bookmarks"]
        for k in [k for k in bms if k[0] == message_id]:
            del bms[k]
        org_id, project_id = r["org_id"], r["project_id"]
    _announce(store, "teamchat", org_id, project_id)
    return existing


def vote_poll(store, message_id: str, option_id: str, user_id: str) -> dict | None:
    uid = str(user_id)

    def _apply_vote(poll: dict | None) -> dict | None:
        if not isinstance(poll, dict):
            return None
        opts = [dict(o) for o in (poll.get("options") or [])]
        if not any(str(o.get("id")) == option_id for o in opts):
            return None
        multiple = bool(poll.get("multiple", False))
        for o in opts:
            votes = [str(v) for v in (o.get("votes") or [])]
            if str(o.get("id")) == option_id:
                if uid in votes:
                    votes = [v for v in votes if v != uid]
                else:
                    votes = [*votes, uid]
            elif not multiple and uid in votes:
                votes = [v for v in votes if v != uid]
            o["votes"] = votes
        return {**poll, "options": opts}

    if is_postgres(store):
        if not _is_uuid(message_id):
            return None
        cur = store.one("SELECT poll FROM team_messages WHERE id = CAST(:i AS uuid)", i=message_id)
        if not cur:
            return None
        updated_poll = _apply_vote(_as_json_obj(cur.get("poll"), None))
        if updated_poll is None:
            return None
        store.run(
            "UPDATE team_messages SET poll = CAST(:p AS jsonb) WHERE id = CAST(:i AS uuid)",
            p=json.dumps(updated_poll), i=message_id,
        )
        return get_message(store, message_id)
    with _lock:
        r = _mem(store)["team_messages"].get(message_id)
        if not r:
            return None
        updated_poll = _apply_vote(_as_json_obj(r.get("poll"), None))
        if updated_poll is None:
            return None
        r["poll"] = updated_poll
        org_id, project_id = r["org_id"], r["project_id"]
    _announce(store, "teamchat", org_id, project_id)
    return get_message(store, message_id)


def toggle_reaction(store, message_id: str, emoji: str, user_id: str) -> dict | None:
    uid = str(user_id)
    if is_postgres(store):
        if not _is_uuid(message_id):
            return None
        cur = store.one("SELECT reactions FROM team_messages WHERE id = CAST(:i AS uuid)", i=message_id)
        if not cur:
            return None
        rx = {k: [str(x) for x in v] for k, v in dict(cur.get("reactions") or {}).items() if isinstance(v, list)}
        users = rx.get(emoji, [])
        if uid in users:
            users = [x for x in users if x != uid]
        else:
            users = [*users, uid]
        if users:
            rx[emoji] = users
        else:
            rx.pop(emoji, None)
        store.run(
            "UPDATE team_messages SET reactions = CAST(:rx AS jsonb) WHERE id = CAST(:i AS uuid)",
            rx=json.dumps(rx), i=message_id,
        )
        return get_message(store, message_id)
    with _lock:
        r = _mem(store)["team_messages"].get(message_id)
        if not r:
            return None
        rx = {k: list(v) for k, v in (r.get("reactions") or {}).items() if v}
        users = rx.get(emoji, [])
        if uid in users:
            users = [x for x in users if x != uid]
        else:
            users = [*users, uid]
        if users:
            rx[emoji] = users
        else:
            rx.pop(emoji, None)
        r["reactions"] = rx
        org_id, project_id = r["org_id"], r["project_id"]
    _announce(store, "teamchat", org_id, project_id)
    return get_message(store, message_id)


def set_pinned(store, message_id: str, pinned: bool) -> dict | None:
    if is_postgres(store):
        if not _is_uuid(message_id):
            return None
        store.run("UPDATE team_messages SET pinned = :pin WHERE id = CAST(:i AS uuid)", pin=bool(pinned), i=message_id)
        return get_message(store, message_id)
    with _lock:
        r = _mem(store)["team_messages"].get(message_id)
        if not r:
            return None
        r["pinned"] = bool(pinned)
        org_id, project_id = r["org_id"], r["project_id"]
    _announce(store, "teamchat", org_id, project_id)
    return get_message(store, message_id)


def toggle_bookmark(store, org_id: str, project_id: str, message_id: str, user_id: str) -> bool:
    if is_postgres(store):
        if not (_is_uuid(message_id) and _is_uuid(user_id)):
            return False
        cur = store.one(
            "SELECT 1 AS ok FROM team_message_bookmarks WHERE message_id = CAST(:m AS uuid) AND user_id = CAST(:u AS uuid)",
            m=message_id, u=user_id,
        )
        if cur:
            store.run(
                "DELETE FROM team_message_bookmarks WHERE message_id = CAST(:m AS uuid) AND user_id = CAST(:u AS uuid)",
                m=message_id, u=user_id,
            )
            return False
        store.run(
            """INSERT INTO team_message_bookmarks (org_id, project_id, message_id, user_id)
               VALUES (CAST(:o AS uuid), CAST(:p AS uuid), CAST(:m AS uuid), CAST(:u AS uuid))
               ON CONFLICT (message_id, user_id) DO NOTHING""",
            o=org_id, p=project_id, m=message_id, u=user_id,
        )
        return True
    with _lock:
        bms = _mem(store)["team_message_bookmarks"]
        key = (message_id, user_id)
        if key in bms:
            del bms[key]
            return False
        bms[key] = {
            "org_id": org_id, "project_id": project_id, "message_id": message_id,
            "user_id": user_id, "created_at": _now(),
        }
        return True


def list_bookmarked_ids(store, org_id: str, project_id: str, user_id: str) -> list[str]:
    if is_postgres(store):
        if not (_is_uuid(project_id) and _is_uuid(user_id)):
            return []
        rows = store.rows(
            "SELECT message_id FROM team_message_bookmarks WHERE project_id = CAST(:p AS uuid) AND user_id = CAST(:u AS uuid)",
            p=project_id, u=user_id,
        )
        return [str(r["message_id"]) for r in rows]
    with _lock:
        return [
            str(r["message_id"])
            for r in _mem(store)["team_message_bookmarks"].values()
            if r["org_id"] == org_id and r["project_id"] == project_id and r["user_id"] == user_id
        ]


def _live_huddle(row: dict) -> dict:
    now = _now()
    parts = []
    for person in _as_json_obj(row.get("participants"), []) or []:
        stamp = person.get("last_seen") or person.get("joined_at")
        if stamp:
            try:
                if (now - datetime.fromisoformat(stamp)).total_seconds() > 120:
                    continue
            except (ValueError, TypeError):
                continue
        parts.append(person)
    return _clean({**row, "participants": parts, "active": bool(parts)})


def list_huddles(store, org_id: str, project_id: str) -> dict[str, dict]:
    if is_postgres(store):
        if not _is_uuid(project_id):
            return {}
        rows = store.rows(
            """SELECT channel_id, org_id, project_id, title, started_by, participants, active, updated_at
               FROM team_huddles WHERE project_id = CAST(:p AS uuid) AND active = true""",
            p=project_id,
        )
        out: dict[str, dict] = {}
        for r in rows:
            parts = _as_json_obj(r.get("participants"), []) or []
            if parts:
                out[str(r["channel_id"])] = _live_huddle({**r, "participants": parts})
        return out
    with _lock:
        out = {}
        for cid, r in _mem(store)["team_huddles"].items():
            if r["org_id"] == org_id and r["project_id"] == project_id and r.get("active") and r.get("participants"):
                out[cid] = _live_huddle(r)
        return out


def get_huddle(store, channel_id: str) -> dict | None:
    if is_postgres(store):
        if not _is_uuid(channel_id):
            return None
        r = store.one(
            """SELECT channel_id, org_id, project_id, title, started_by, participants, active, updated_at
               FROM team_huddles WHERE channel_id = CAST(:c AS uuid)""",
            c=channel_id,
        )
        if not r:
            return None
        return _live_huddle(r)
    with _lock:
        r = _mem(store)["team_huddles"].get(channel_id)
        return _live_huddle(r) if r else None


def update_huddle_member(store, **values) -> dict:
    if is_postgres(store):
        with store.writing():
            store.run("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))", key="huddle:" + values["channel_id"])
            return _update_huddle_member(store, **values)
    with _lock:
        return _update_huddle_member(store, **values)


def _update_huddle_member(
    store,
    *,
    org_id: str,
    project_id: str,
    channel_id: str,
    user_id: str,
    user_name: str,
    user_role: str,
    action: str,
    title: str = "",
    muted: bool | None = None,
) -> dict:
    now = _now()
    cur = get_huddle(store, channel_id)
    parts: list[dict] = [dict(p) for p in ((cur or {}).get("participants") or [])]
    hud_title = (title.strip() if title else "") or (cur.get("title") if cur else "") or "Squad Huddle"
    started_by = (cur.get("started_by") if cur and cur.get("active") else None) or user_id

    existing = next((p for p in parts if str(p.get("user_id")) == user_id), None)
    if action == "join":
        if not existing:
            parts.append({
                "user_id": user_id,
                "name": user_name,
                "role": user_role,
                "muted": False,
                "hand_raised": False,
                "joined_at": now.isoformat(),
                "last_seen": now.isoformat(),
            })
    elif action == "leave":
        parts = [p for p in parts if str(p.get("user_id")) != user_id]
    elif action == "toggle_mute" and existing:
        existing["muted"] = muted if muted is not None else not bool(existing.get("muted"))
    elif action == "toggle_hand" and existing:
        existing["hand_raised"] = not bool(existing.get("hand_raised"))

    if existing and action != "leave":
        existing["last_seen"] = now.isoformat()
        if action == "join" and muted is not None:
            existing["muted"] = muted
    active = len(parts) > 0
    if not active:
        started_by = None

    if is_postgres(store):
        store.run(
            """INSERT INTO team_huddles (channel_id, org_id, project_id, title, started_by, participants, active, updated_at)
               VALUES (CAST(:c AS uuid), CAST(:o AS uuid), CAST(:p AS uuid), :title, CAST(:sb AS uuid), CAST(:parts AS jsonb), :act, :at)
               ON CONFLICT (channel_id) DO UPDATE
               SET title = EXCLUDED.title,
                   started_by = EXCLUDED.started_by,
                   participants = EXCLUDED.participants,
                   active = EXCLUDED.active,
                   updated_at = EXCLUDED.updated_at""",
            c=channel_id, o=org_id, p=project_id, title=hud_title[:140], sb=started_by,
            parts=json.dumps(parts), act=active, at=now,
        )
        return get_huddle(store, channel_id) or {"channel_id": channel_id, "active": False, "participants": [], "title": hud_title}

    with _lock:
        row = {
            "channel_id": channel_id, "org_id": org_id, "project_id": project_id,
            "title": hud_title[:140], "started_by": started_by, "participants": parts,
            "active": active, "updated_at": now,
        }
        _mem(store)["team_huddles"][channel_id] = row
    _announce(store, "teamchat", org_id, project_id)
    return _clean({**row, "participants": list(parts)})


def mark_channel_read(store, org_id: str, project_id: str, channel_id: str, user_id: str, at: datetime | None = None) -> None:
    ts = at or _now()
    if is_postgres(store):
        if not (_is_uuid(channel_id) and _is_uuid(user_id)):
            return
        store.run(
            """INSERT INTO team_channel_reads (org_id, project_id, channel_id, user_id, last_read_at)
               VALUES (CAST(:o AS uuid), CAST(:p AS uuid), CAST(:c AS uuid), CAST(:u AS uuid), :ts)
               ON CONFLICT (channel_id, user_id) DO UPDATE SET last_read_at = EXCLUDED.last_read_at""",
            o=org_id, p=project_id, c=channel_id, u=user_id, ts=ts,
        )
        return
    with _lock:
        _mem(store)["team_channel_reads"][(channel_id, user_id)] = {
            "org_id": org_id, "project_id": project_id, "channel_id": channel_id, "user_id": user_id, "last_read_at": ts,
        }


def channel_stats_for_user(store, org_id: str, project_id: str, user_id: str) -> dict[str, dict]:
    """Per-channel unread count, total message count, and latest message snippet."""
    if is_postgres(store):
        if not (_is_uuid(project_id) and _is_uuid(user_id)):
            return {}
        rows = store.rows(
            """SELECT c.id AS channel_id,
                      CAST(count(m.id) AS int) AS message_count,
                      CAST(count(m.id) FILTER (
                          WHERE m.sender_id <> CAST(:u AS uuid)
                            AND m.created_at > COALESCE(rd.last_read_at, to_timestamp(0))
                      ) AS int) AS unread_count,
                      (SELECT lm.body FROM team_messages lm WHERE lm.channel_id = c.id ORDER BY lm.created_at DESC LIMIT 1) AS last_body,
                      (SELECT lm.created_at FROM team_messages lm WHERE lm.channel_id = c.id ORDER BY lm.created_at DESC LIMIT 1) AS last_at,
                      (SELECT u2.name FROM team_messages lm JOIN users u2 ON u2.id = lm.sender_id
                       WHERE lm.channel_id = c.id ORDER BY lm.created_at DESC LIMIT 1) AS last_sender
               FROM team_channels c
               LEFT JOIN team_channel_reads rd ON rd.channel_id = c.id AND rd.user_id = CAST(:u AS uuid)
               LEFT JOIN team_messages m ON m.channel_id = c.id
               WHERE c.project_id = CAST(:p AS uuid)
               GROUP BY c.id, rd.last_read_at""",
            p=project_id, u=user_id,
        )
        return {str(r["channel_id"]): _clean(r) for r in rows}
    with _lock:
        mem = _mem(store)
        reads = mem["team_channel_reads"]
        by_ch: dict[str, list[dict]] = {}
        for m in mem["team_messages"].values():
            if m["org_id"] == org_id and m["project_id"] == project_id:
                by_ch.setdefault(m["channel_id"], []).append(m)
        out: dict[str, dict] = {}
        for ch in mem["team_channels"].values():
            if ch["org_id"] != org_id or ch["project_id"] != project_id:
                continue
            cid = ch["id"]
            msgs = sorted(by_ch.get(cid, []), key=lambda x: (x["created_at"], x["id"]))
            rd = reads.get((cid, user_id), {}).get("last_read_at")
            unread = sum(1 for m in msgs if m["sender_id"] != user_id and (rd is None or m["created_at"] > rd))
            last = msgs[-1] if msgs else None
            lsender = _user_meta(store, last["sender_id"])[0] if last else None
            out[cid] = _clean({
                "channel_id": cid,
                "message_count": len(msgs),
                "unread_count": unread,
                "last_body": last["body"] if last else None,
                "last_at": last["created_at"] if last else None,
                "last_sender": lsender,
            })
        return out


# ---------------------------------------------------------------- Org export & deletion hooks (Memory mode)
def memory_blob_uris(store, org_id: str) -> set[str]:
    with _lock:
        claims = _mem(store)["reimbursement_claims"].values()
        return {
            str(r["receipt_uri"])
            for r in claims
            if r["org_id"] == org_id and r.get("receipt_uri") and not str(r["receipt_uri"]).startswith("builtin://")
        }


def memory_export(store, org_id: str) -> dict[str, list[dict]]:
    with _lock:
        mem = _mem(store)
        return {
            name: [_clean(dict(r)) for r in mem[name].values() if r.get("org_id") == org_id]
            for name in _MEM_TABLES
        }


def memory_delete_org(store, org_id: str) -> None:
    with _lock:
        mem = _mem(store)
        for name in _MEM_TABLES:
            table = mem[name]
            for k in [k for k, r in table.items() if r.get("org_id") == org_id]:
                del table[k]
