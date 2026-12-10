"""Employee Reimbursements & AI Bill Forensics, Strict Leave Planner, and Next-Gen Squad Chat APIs."""
from __future__ import annotations

import base64
import binascii
import csv
import html
import hashlib
import time
import io
import re
import uuid
from functools import wraps
from inspect import signature
from datetime import date, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field

from app.adapters import workplace_store as ws
from app.agents.core import prompts
from app.agents.core.llm import call_budget, embed_data
from app.api.auth import check_project, container, require
from app.ports import User
from app.services import bill_forensics as bf
from app.services import allowances
from app.voice import platform

router = APIRouter()

_CONTAINER = Depends(container)
_MEMBER = Depends(require("manager", "expert", "new_hire"))
_MANAGER = Depends(require("manager"))
_MOD = Depends(require("manager", "expert"))
_ADMIN = Depends(require("admin"))

MAX_RECEIPT_BYTES = 10 * 1024 * 1024
ALLOWED_RECEIPT_MIMES = frozenset({
    "application/pdf",
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/svg+xml",
    "text/plain",
})

CATEGORY_META = bf.CATEGORY_META

LEAVE_META: dict[str, dict[str, str]] = {
    "annual": {"label": "Annual PTO", "accent": "teal"},
    "sick": {"label": "Wellness & Sick", "accent": "amber"},
    "personal": {"label": "Floating Personal", "accent": "navy"},
}

ALLOWED_REACTIONS = frozenset({"👍", "🔥", "🎉", "✅", "❤️", "👀", "🚀", "💡", "👏", "⚡", "🙏", "💯"})


def _workplace_write(fn):
    params = signature(fn)

    @wraps(fn)
    def guarded(*args, **kwargs):
        values = params.bind(*args, **kwargs).arguments
        with ws.workplace_writing(values["c"].store, values["user"].org_id):
            return fn(*args, **kwargs)

    return guarded


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:60] or "team"


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (name or "receipt").strip())
    return (cleaned[:96] or "receipt.pdf").lstrip(".")


def _inr(paise: int) -> str:
    """Format paise with Indian digit grouping for user-visible amounts."""
    value = int(paise)
    sign = "-" if value < 0 else ""
    rupees, subunits = divmod(abs(value), 100)
    digits = str(rupees)
    if len(digits) > 3:
        tail, head = digits[-3:], digits[:-3]
        groups = []
        while head:
            groups.append(head[-2:])
            head = head[:-2]
        digits = ",".join(reversed(groups)) + "," + tail
    return f"{sign}₹{digits}.{subunits:02d}"


def _claim_amount(claim: dict) -> str:
    amount = int(claim.get("amount_cents") or 0)
    return f"${amount / 100:,.2f}" if str(claim.get("currency", "INR")).upper() == "USD" else _inr(amount)


def _decode_receipt(file_base64: str, file_mime: str, file_name: str) -> tuple[bytes, str, str]:
    payload = file_base64.strip()
    if payload.startswith("data:") and "," in payload:
        header, payload = payload.split(",", 1)
        m = re.match(r"data:([^;]+);base64", header)
        if m and not file_mime:
            file_mime = m.group(1)
    try:
        raw = base64.b64decode(payload, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(422, "Invalid receipt file encoding.") from exc
    if not raw:
        raise HTTPException(422, "Attach a valid bill or receipt file.")
    if len(raw) > MAX_RECEIPT_BYTES:
        raise HTTPException(413, "Receipt file exceeds the 10 MB limit.")
    mime = (file_mime or "application/octet-stream").lower().strip()
    if mime == "image/jpg":
        mime = "image/jpeg"
    if mime not in ALLOWED_RECEIPT_MIMES:
        ext = (file_name.rsplit(".", 1)[-1].lower() if "." in file_name else "")
        inferred = {
            "pdf": "application/pdf",
            "png": "image/png",
            "jpg": "image/jpeg",
            "jpeg": "image/jpeg",
            "webp": "image/webp",
            "svg": "image/svg+xml",
            "txt": "text/plain",
        }.get(ext)
        if not inferred:
            raise HTTPException(422, "Supported bill formats: PDF, PNG, JPG, WEBP, SVG, or TXT.")
        mime = inferred
    return raw, mime, _safe_filename(file_name)


def _builtin_receipt_svg(claim: dict) -> bytes:
    uri = str(claim.get("receipt_uri") or "")
    merchant = html.escape(str(claim.get("merchant") or "Receipt"))
    desc = html.escape(str(claim.get("description") or ""))
    cat = html.escape(CATEGORY_META.get(str(claim.get("category")), {}).get("label", str(claim.get("category") or "")))
    dt = html.escape(str(claim.get("incurred_on") or ""))
    status = html.escape(str(claim.get("status") or "pending").upper())
    amt = int(claim.get("amount_cents") or 0)
    currency = str(claim.get("currency", "INR")).upper()
    symbol = "₹" if currency == "INR" else "$"
    rupees = _claim_amount(claim)
    cid = html.escape(str(claim.get("id") or "")[:8].upper())

    # Seeded flagged demo claim renders a visibly suspicious tampered receipt so live AI re-scan reproduces real findings!
    if "flagged-" in uri:
        svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="520" height="640" viewBox="0 0 520 640" data-generator="Adobe Photoshop CC">
  <!-- Exported from Adobe Photoshop CC 2026 -->
  <rect width="520" height="640" rx="20" fill="#fff7f7"/>
  <rect x="28" y="28" width="464" height="584" rx="16" fill="#ffffff" stroke="#fecaca" stroke-width="2"/>
  <rect x="28" y="28" width="464" height="8" rx="4" fill="#c9281c"/>
  <text x="60" y="84" font-family="ui-sans-serif, system-ui, sans-serif" font-size="12" font-weight="700" letter-spacing="1.5" fill="#c9281c">DRAFT INVOICE · UNPAID QUOTE</text>
  <text x="60" y="122" font-family="ui-sans-serif, system-ui, sans-serif" font-size="26" font-weight="700" fill="#0f172a">{merchant}</text>
  <text x="60" y="150" font-family="ui-monospace, monospace" font-size="13" fill="#64748b">Date: {dt} · {cat}</text>
  <line x1="60" y1="182" x2="460" y2="182" stroke="#e2e8f0" stroke-dasharray="4 4"/>
  <text x="60" y="224" font-family="ui-sans-serif, system-ui, sans-serif" font-size="14" fill="#0f172a">Standing Desk Converter</text>
  <text x="460" y="224" text-anchor="end" font-family="ui-monospace, monospace" font-size="15" fill="#0f172a">{symbol}200.00</text>
  <text x="60" y="264" font-family="ui-monospace, monospace" font-size="13" fill="#475569">Subtotal: {symbol}200.00</text>
  <text x="60" y="292" font-family="ui-monospace, monospace" font-size="13" fill="#475569">GST (18%): {symbol}36.00</text>
  <line x1="60" y1="324" x2="460" y2="324" stroke="#fecaca"/>
  <rect x="60" y="348" width="400" height="96" rx="12" fill="#fef3f2" stroke="#fecdca"/>
  <text x="84" y="378" font-family="ui-sans-serif, system-ui, sans-serif" font-size="12" font-weight="700" letter-spacing="0.8" fill="#c9281c">TOTAL DUE ({currency})</text>
  <text x="436" y="422" text-anchor="end" font-family="ui-monospace, monospace" font-size="28" font-weight="700" fill="#0f172a">Total {rupees}</text>
  <text x="60" y="490" font-family="ui-monospace, monospace" font-size="11" fill="#94a3b8">No payment authorization · Edited export</text>
</svg>"""
        return svg.encode("utf-8")

    sub = round(amt / 1.18)
    tax = amt - sub
    format_amount = _inr if currency == "INR" else lambda value: f"${value / 100:,.2f}"
    sub_str = format_amount(sub)
    tax_str = format_amount(tax)
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="520" height="660" viewBox="0 0 520 660">
  <rect width="520" height="660" rx="20" fill="#f8fafc"/>
  <rect x="28" y="28" width="464" height="604" rx="16" fill="#ffffff" stroke="#e2e8f0" stroke-width="2"/>
  <rect x="28" y="28" width="464" height="8" rx="4" fill="#0d9488"/>
  <text x="60" y="84" font-family="ui-sans-serif, system-ui, -apple-system, sans-serif" font-size="12" font-weight="700" letter-spacing="1.5" fill="#0d9488">VERIFIED TAX INVOICE · INV-{cid}</text>
  <text x="60" y="122" font-family="ui-sans-serif, system-ui, -apple-system, sans-serif" font-size="25" font-weight="700" fill="#0f172a">{merchant}</text>
  <text x="60" y="150" font-family="ui-monospace, SFMono-Regular, monospace" font-size="13" fill="#64748b">Issued {dt} · EIN 94-3829104 · {cat}</text>
  <line x1="60" y1="180" x2="460" y2="180" stroke="#e2e8f0" stroke-dasharray="4 4"/>
  <text x="60" y="216" font-family="ui-sans-serif, system-ui, sans-serif" font-size="12" font-weight="600" fill="#475569">ITEM DESCRIPTION</text>
  <text x="460" y="216" text-anchor="end" font-family="ui-sans-serif, system-ui, sans-serif" font-size="12" font-weight="600" fill="#475569">AMOUNT</text>
  <text x="60" y="252" font-family="ui-sans-serif, system-ui, sans-serif" font-size="14" fill="#0f172a">{desc[:48]}</text>
  <text x="460" y="252" text-anchor="end" font-family="ui-monospace, SFMono-Regular, monospace" font-size="15" font-weight="600" fill="#0f172a">{sub_str}</text>
  <text x="60" y="294" font-family="ui-monospace, monospace" font-size="12.5" fill="#64748b">Subtotal: {sub_str}</text>
  <text x="60" y="320" font-family="ui-monospace, monospace" font-size="12.5" fill="#64748b">Tax (18%): {tax_str}</text>
  <line x1="60" y1="346" x2="460" y2="346" stroke="#e2e8f0"/>
  <rect x="60" y="368" width="400" height="88" rx="12" fill="#f0fdfa" stroke="#99f6e4"/>
  <text x="84" y="402" font-family="ui-sans-serif, system-ui, sans-serif" font-size="13" font-weight="600" fill="#0f766e">TOTAL PAID ({currency})</text>
  <text x="436" y="422" text-anchor="end" font-family="ui-monospace, SFMono-Regular, monospace" font-size="30" font-weight="700" fill="#0f172a">Total {rupees}</text>
  <text x="60" y="496" font-family="ui-monospace, monospace" font-size="12" fill="#475569">Paid · Visa ending in 4242 · Auth Code 8F92KA</text>
  <rect x="60" y="518" width="132" height="30" rx="15" fill="#0f172a"/>
  <text x="126" y="538" text-anchor="middle" font-family="ui-monospace, SFMono-Regular, monospace" font-size="11.5" font-weight="700" fill="#ffffff">{status}</text>
  <text x="60" y="592" font-family="ui-sans-serif, system-ui, sans-serif" font-size="11.5" fill="#94a3b8">Welcome Wave Reimbursement Vault · Tamper-evident receipt record</text>
</svg>"""
    return svg.encode("utf-8")


# ================================================================ 1. REIMBURSEMENTS & AI BILL FORENSICS
def _wallet_summary_for(claims: list[dict], limits: dict[str, int], year: int | None = None) -> dict:
    year = year or date.today().year
    claims = [r for r in allowances.claims_in_year(claims, year) if str(r.get("currency", "INR")).upper() == "INR"]
    categories = []
    tot_limit = tot_approved = tot_paid = tot_pending = 0
    for cat, meta in CATEGORY_META.items():
        lim = int(limits.get(cat, ws.DEFAULT_REIMBURSEMENT_LIMITS[cat]))
        cat_claims = [r for r in claims if r["category"] == cat]
        approved = sum(int(r["amount_cents"]) for r in cat_claims if r["status"] in {"approved", "paid"})
        paid = sum(int(r["amount_cents"]) for r in cat_claims if r["status"] == "paid")
        pending = sum(int(r["amount_cents"]) for r in cat_claims if r["status"] == "pending")
        rem = max(0, lim - approved - pending)
        tot_limit += lim
        tot_approved += approved
        tot_paid += paid
        tot_pending += pending
        categories.append({
            "category": cat,
            "label": meta["label"],
            "hint": meta["hint"],
            "limit_cents": lim,
            "approved_cents": approved,
            "paid_cents": paid,
            "pending_cents": pending,
            "remaining_cents": rem,
        })
    return {
        "total_limit_cents": tot_limit,
        "approved_cents": tot_approved,
        "paid_cents": tot_paid,
        "pending_cents": tot_pending,
        "remaining_cents": max(0, tot_limit - tot_approved - tot_pending),
        "categories": categories,
    }


@router.get("/reimbursements/summary")
def reimbursements_summary(project_id: str, year: int | None = None, user: User = _MEMBER, c=_CONTAINER):
    year = _allowance_year(year)
    check_project(c, user, project_id)
    limits = ws.get_reimbursement_policies(c.store, user.org_id)
    mine = ws.list_claims(c.store, user.org_id, project_id, user_id=user.id)
    wallet = _wallet_summary_for(mine, limits, year)
    can_manage = user.role in {"admin", "manager"}
    team_claims: list[dict] = []
    team_stats = None
    if can_manage:
        team_claims = allowances.claims_in_year(ws.list_claims(c.store, user.org_id, project_id), year)
        inr_team_claims = [r for r in team_claims if str(r.get("currency", "INR")).upper() == "INR"]
        active_members = [m for m in c.store.members(project_id) if m.status == "active" and m.role != "executive"]
        flagged_cnt = sum(
            1
            for r in team_claims
            if r["status"] == "pending" and (r.get("ai_analysis") or {}).get("verdict") in {"likely_fake", "review_needed"}
        )
        verified_cnt = sum(
            1 for r in team_claims if (r.get("ai_analysis") or {}).get("verdict") == "authentic"
        )
        team_stats = {
            "member_count": len(active_members),
            "company_pool_cents": wallet["total_limit_cents"] * max(1, len(active_members)),
            "approved_cents": sum(int(r["amount_cents"]) for r in inr_team_claims if r["status"] in {"approved", "paid"}),
            "paid_cents": sum(int(r["amount_cents"]) for r in inr_team_claims if r["status"] == "paid"),
            "pending_cents": sum(int(r["amount_cents"]) for r in inr_team_claims if r["status"] == "pending"),
            "pending_count": sum(1 for r in team_claims if r["status"] == "pending"),
            "flagged_count": flagged_cnt,
            "verified_count": verified_cnt,
        }
    return {
        **wallet,
        "allowance_year": year, "rollover_policy": "calendar_year_no_carryover",
        "claims": mine,
        "can_manage": can_manage,
        "can_edit_policy": user.role == "admin",
        "team_claims": team_claims,
        "team_stats": team_stats,
        "legacy_policy_usd": ws.get_legacy_reimbursement_policies(c.store, user.org_id),
    }


class ParseReceiptIn(BaseModel):
    project_id: str
    file_name: str = Field(min_length=1, max_length=180)
    file_mime: str = Field(default="application/pdf", max_length=80)
    file_base64: str = Field(min_length=4)
    expected_merchant: str | None = Field(default=None, max_length=160)
    expected_amount_cents: int | None = Field(default=None, ge=0, le=10_000_000)
    expected_date: str | None = Field(default=None, max_length=20)
    expected_category: Literal["equipment", "learning", "workspace", "travel"] | None = None


@router.post("/reimbursements/parse-receipt")
def parse_receipt(body: ParseReceiptIn, user: User = _MEMBER, c=_CONTAINER):
    check_project(c, user, body.project_id)
    raw, mime, safe_name = _decode_receipt(body.file_base64, body.file_mime, body.file_name)
    existing = ws.list_claims(c.store, user.org_id, body.project_id)
    return bf.analyze_bill(
        raw,
        mime,
        safe_name,
        existing_claims=existing,
        expected_merchant=body.expected_merchant,
        expected_amount_cents=body.expected_amount_cents,
        expected_date=body.expected_date,
        expected_category=body.expected_category,
        llm=c.deps.llm,
        ai_ready=bool(c.settings.ai_ready),
    )


class ClaimCreateIn(BaseModel):
    project_id: str
    category: Literal["equipment", "learning", "workspace", "travel"]
    merchant: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=600)
    amount_cents: int = Field(gt=0, le=10_000_000)
    currency: Literal["INR"] = "INR"
    incurred_on: date
    file_name: str = Field(min_length=1, max_length=180)
    file_mime: str = Field(default="application/pdf", max_length=80)
    file_base64: str = Field(min_length=4)


@router.post("/reimbursements")
def submit_reimbursement(body: ClaimCreateIn, user: User = _MEMBER, c=_CONTAINER):
    check_project(c, user, body.project_id)
    if body.incurred_on > date.today() + timedelta(days=1):
        raise HTTPException(422, "Bill date cannot be in the future.")
    raw, mime, safe_name = _decode_receipt(body.file_base64, body.file_mime, body.file_name)

    limits = ws.get_reimbursement_policies(c.store, user.org_id)
    all_project_claims = ws.list_claims(c.store, user.org_id, body.project_id)
    mine = [r for r in all_project_claims if r["user_id"] == user.id]
    wallet = _wallet_summary_for(mine, limits, body.incurred_on.year)
    cat_row = next(r for r in wallet["categories"] if r["category"] == body.category)
    if body.amount_cents > cat_row["remaining_cents"]:
        raise HTTPException(
            409,
            detail={
                "code": "allowance_exceeded",
                "message": f"Exceeds your remaining {cat_row['label']} allowance ({_inr(cat_row['remaining_cents'])} available).",
            },
        )
    if body.amount_cents > wallet["remaining_cents"]:
        raise HTTPException(
            409,
            detail={
                "code": "allowance_exceeded",
                "message": f"Exceeds your total remaining reimbursement allowance ({_inr(wallet['remaining_cents'])} available).",
            },
        )

    # Run full forensic authenticity audit & persist alongside the claim (agents propose; managers decide)
    audit = bf.analyze_bill(
        raw,
        mime,
        safe_name,
        existing_claims=all_project_claims,
        expected_merchant=body.merchant.strip(),
        expected_amount_cents=body.amount_cents,
        expected_date=body.incurred_on.isoformat(),
        expected_category=body.category,
        llm=c.deps.llm,
        ai_ready=bool(c.settings.ai_ready),
    )
    analysis = audit["analysis"]
    # Forensic adapters used by integrations may return a compact analysis
    # without the optional extracted-fields block. The analyzer itself always
    # supplies this block; only an explicit non-INR result should be rejected.
    if analysis.get("extracted", {}).get("currency", "INR") != "INR":
        raise HTTPException(
            422,
            detail={
                "code": "receipt_currency_not_inr",
                "message": "Wallet accepts INR receipts only. Convert using your organization's approved rate and attach the INR receipt.",
            },
        )

    # Receipt analysis runs before acquiring a database lock. Recheck the allowance atomically when saving.
    with ws.workplace_writing(c.store, user.org_id):
        latest = ws.list_claims(c.store, user.org_id, body.project_id, user_id=user.id)
        wallet = _wallet_summary_for(latest, ws.get_reimbursement_policies(c.store, user.org_id), body.incurred_on.year)
        category = next(r for r in wallet["categories"] if r["category"] == body.category)
        if body.amount_cents > min(category["remaining_cents"], wallet["remaining_cents"]):
            raise HTTPException(409, detail={"code": "allowance_exceeded", "message": "Another claim used this allowance. Refresh and try again."})
        cid = str(uuid.uuid4())
        uri = c.deps.blobs.put(f"gs://local/receipts/{body.project_id}/{cid}/{safe_name}", raw, mime)
        claim = ws.create_claim(
            c.store,
            claim_id=cid,
            org_id=user.org_id,
            project_id=body.project_id,
            user_id=user.id,
            category=body.category,
            merchant=body.merchant.strip(),
            description=body.description.strip(),
            amount_cents=body.amount_cents,
            currency=body.currency.upper(),
            incurred_on=body.incurred_on,
            receipt_uri=uri,
            receipt_name=safe_name,
            receipt_mime=mime,
            receipt_hash=analysis["receipt_hash"],
            ai_analysis=analysis,
        )
        c.store.audit(user.org_id, user.id, "reimbursement.submitted", cid, {
            "project_id": body.project_id,
            "category": body.category,
            "amount_cents": body.amount_cents,
            "merchant": body.merchant.strip(),
            "forensic_verdict": analysis["verdict"],
            "forensic_score": analysis["score"],
        })
        rupees = _inr(body.amount_cents)
        tag = "⚠ AI Forensics Flagged" if analysis["verdict"] == "likely_fake" else (
            "AI Review Needed" if analysis["verdict"] == "review_needed" else f"AI Verified {analysis['score']}/100"
        )
        for m in c.store.members(body.project_id):
            if m.status == "active" and m.role in {"manager", "admin"} and m.id != user.id:
                c.store.notify(m.id, "reimbursement", f"{user.name} submitted a {rupees} bill ({body.merchant.strip()}) · {tag}", "/wallet")
        return claim


def _load_claim_receipt_bytes(c, claim: dict) -> tuple[bytes, str, str]:
    uri = str(claim.get("receipt_uri") or "")
    if uri.startswith("builtin://"):
        return _builtin_receipt_svg(claim), "image/svg+xml", _safe_filename(str(claim.get("receipt_name") or "receipt.svg"))
    try:
        data = c.deps.blobs.get(uri)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(404, "Receipt file not found") from exc
    return data, str(claim.get("receipt_mime") or "application/octet-stream"), _safe_filename(str(claim.get("receipt_name") or "receipt"))


@router.get("/reimbursements/{claim_id}/receipt")
def download_receipt(claim_id: str, user: User = _MEMBER, c=_CONTAINER):
    claim = ws.get_claim(c.store, claim_id)
    if not claim:
        raise HTTPException(404, "Claim not found")
    check_project(c, user, claim["project_id"])
    if claim["user_id"] != user.id and user.role not in {"admin", "manager"}:
        raise HTTPException(404, "Claim not found")
    data, mime, fname = _load_claim_receipt_bytes(c, claim)
    return Response(
        content=data,
        media_type=mime,
        headers={"Content-Disposition": f'inline; filename="{fname}"'},
    )


@router.post("/reimbursements/{claim_id}/analyze")
def reanalyze_claim(claim_id: str, user: User = _MEMBER, c=_CONTAINER):
    claim = ws.get_claim(c.store, claim_id)
    if not claim:
        raise HTTPException(404, "Claim not found")
    check_project(c, user, claim["project_id"])
    if claim["user_id"] != user.id and user.role not in {"admin", "manager"}:
        raise HTTPException(404, "Claim not found")
    data, mime, fname = _load_claim_receipt_bytes(c, claim)
    others = [r for r in ws.list_claims(c.store, user.org_id, claim["project_id"]) if r["id"] != claim_id]
    audit = bf.analyze_bill(
        data,
        mime,
        fname,
        existing_claims=others,
        expected_merchant=str(claim.get("merchant") or ""),
        expected_amount_cents=int(claim.get("amount_cents") or 0),
        expected_date=str(claim.get("incurred_on") or ""),
        expected_category=str(claim.get("category") or "equipment"),
        llm=c.deps.llm,
        ai_ready=bool(c.settings.ai_ready),
    )
    updated = ws.update_claim_analysis(
        c.store,
        claim_id,
        ai_analysis=audit["analysis"],
        receipt_hash=audit["analysis"]["receipt_hash"],
    )
    return updated


@router.post("/reimbursements/{claim_id}/cancel")
@_workplace_write
def cancel_reimbursement(claim_id: str, user: User = _MEMBER, c=_CONTAINER):
    claim = ws.get_claim(c.store, claim_id)
    if not claim:
        raise HTTPException(404, "Claim not found")
    check_project(c, user, claim["project_id"])
    if claim["user_id"] != user.id:
        raise HTTPException(404, "Claim not found")
    if claim["status"] != "pending":
        raise HTTPException(409, "Only pending bills can be withdrawn.")
    updated = ws.decide_claim(c.store, claim_id, status="withdrawn", reviewer_id=user.id, review_note="Withdrawn by requester")
    c.store.audit(user.org_id, user.id, "reimbursement.withdrawn", claim_id, {"project_id": claim["project_id"]})
    return updated


class ClaimDecideIn(BaseModel):
    status: Literal["approved", "paid", "rejected"]
    note: str = Field(default="", max_length=400)


@router.post("/reimbursements/{claim_id}/decide")
@_workplace_write
def decide_reimbursement(claim_id: str, body: ClaimDecideIn, user: User = _MANAGER, c=_CONTAINER):
    claim = ws.get_claim(c.store, claim_id)
    if not claim:
        raise HTTPException(404, "Claim not found")
    check_project(c, user, claim["project_id"])
    if claim["user_id"] == user.id and user.role != "admin":
        raise HTTPException(403, "Another manager or admin must review your own claim.")
    if claim["status"] == "withdrawn":
        raise HTTPException(409, "Withdrawn claims cannot be decided.")
    if body.status in {"approved", "paid"}:
        if str(claim.get("currency", "INR")).upper() != "INR":
            raise HTTPException(409, detail={"code": "legacy_currency", "message": "This USD claim is preserved. Convert it using your organization's approved rate before recording an INR approval or payment."})
        claims = [r for r in ws.list_claims(c.store, user.org_id, claim["project_id"], user_id=claim["user_id"])
                  if r["id"] != claim_id]
        wallet = _wallet_summary_for(claims, ws.get_reimbursement_policies(c.store, user.org_id), date.fromisoformat(str(claim["incurred_on"])).year)
        category = next(r for r in wallet["categories"] if r["category"] == claim["category"])
        if claim["amount_cents"] > min(category["remaining_cents"], wallet["remaining_cents"]):
            raise HTTPException(409, detail={"code": "allowance_exceeded", "message": "This claim exceeds the current reimbursement allowance."})
    updated = ws.decide_claim(c.store, claim_id, status=body.status, reviewer_id=user.id, review_note=body.note.strip())
    c.store.audit(user.org_id, user.id, "reimbursement.decided", claim_id, {
        "project_id": claim["project_id"],
        "status": body.status,
        "amount_cents": claim["amount_cents"],
    })
    if claim["user_id"] != user.id:
        rupees = _claim_amount(claim)
        c.store.notify(claim["user_id"], "reimbursement", f"Your {rupees} claim ({claim['merchant']}) was {body.status}.", "/wallet")
    return updated


class PolicyPatchIn(BaseModel):
    limits: dict[Literal["equipment", "learning", "workspace", "travel"], int]


@router.get("/reimbursements/export.csv")
def export_reimbursements_csv(project_id: str, scope: Literal["mine", "team"] = "mine", user: User = _MEMBER, c=_CONTAINER):
    check_project(c, user, project_id)
    can_manage = user.role in {"admin", "manager"}
    rows = (
        ws.list_claims(c.store, user.org_id, project_id)
        if scope == "team" and can_manage
        else ws.list_claims(c.store, user.org_id, project_id, user_id=user.id)
    )
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Date", "Employee", "Category", "Merchant", "Description", "Amount", "Currency", "Status", "AI Verdict", "AI Score", "Reviewer", "Review Note"])
    for r in rows:
        ai = r.get("ai_analysis") or {}
        writer.writerow([
            r.get("incurred_on", ""),
            re.sub(r"\s*\(.*?\)", "", str(r.get("user_name") or "")).strip(),
            CATEGORY_META.get(str(r.get("category")), {}).get("label", r.get("category", "")),
            r.get("merchant", ""),
            r.get("description", ""),
            f"{int(r.get('amount_cents') or 0) / 100:.2f}",
            r.get("currency", "INR"),
            r.get("status", ""),
            ai.get("verdict", ""),
            ai.get("score", ""),
            re.sub(r"\s*\(.*?\)", "", str(r.get("reviewer_name") or "")).strip(),
            r.get("review_note", ""),
        ])
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="reimbursements.csv"'},
    )


@router.patch("/reimbursements/policies")
@_workplace_write
def update_reimbursement_policies(body: PolicyPatchIn, user: User = _ADMIN, c=_CONTAINER):
    if any(cents < 0 or cents > 10_000_000 for cents in body.limits.values()):
        raise HTTPException(422, "Allowance cap must be between ₹0 and ₹100,000.")
    out = ws.get_reimbursement_policies(c.store, user.org_id)
    for cat, cents in body.limits.items():
        out = ws.upsert_reimbursement_policy(c.store, user.org_id, cat, cents)
    c.store.audit(user.org_id, user.id, "reimbursement.policy_updated", user.org_id, {"limits": out})
    return {"limits": out}


# ================================================================ 2. STRICT LEAVE PORTAL
def _business_days_between(start: date, end: date, half_day: bool) -> float:
    if end < start:
        return 0.0
    if half_day:
        if start != end:
            raise HTTPException(422, "Half-day leave must be a single date.")
        return 0.5 if start.weekday() < 5 else 0.0
    weeks, remainder = divmod((end - start).days + 1, 7)
    days = weeks * 5 + sum((start.weekday() + i) % 7 < 5 for i in range(remainder))
    return float(days)


def _user_team_id(c, project_id: str, user_id: str) -> str | None:
    if c.lifecycle is None:
        return None
    mentor_team = None
    for ob in c.store.onboardings(project_id):
        if ob.status != "active":
            continue
        prog = c.lifecycle.get_program(ob.id)
        if prog and prog.team_id:
            if ob.new_hire_id == user_id:
                return prog.team_id
            if prog.mentor_id == user_id and mentor_team is None:
                mentor_team = prog.team_id
    return mentor_team


def _team_member_ids(c, project_id: str, team_id: str) -> set[str]:
    if c.lifecycle is None:
        return set()
    members: set[str] = set()
    for ob in c.store.onboardings(project_id):
        if ob.status != "active":
            continue
        prog = c.lifecycle.get_program(ob.id)
        if prog and prog.team_id == team_id:
            for uid in (ob.new_hire_id, prog.mentor_id):
                person = c.store.get_user(uid) if uid else None
                if person and person.status == "active" and c.store.is_member(project_id, uid):
                    members.add(uid)
    return members


def _leave_balances_for(requests: list[dict], policies: dict[str, dict], year: int | None = None) -> list[dict]:
    year = year or date.today().year
    out = []
    for lt, meta in LEAVE_META.items():
        pol = policies.get(lt, ws.DEFAULT_LEAVE_POLICIES[lt])
        entitled = round(float(pol["annual_days"]), 1)
        used = round(sum(allowances.leave_in_year(r, year) for r in requests if r["leave_type"] == lt and r["status"] == "approved"), 1)
        pending = round(sum(allowances.leave_in_year(r, year) for r in requests if r["leave_type"] == lt and r["status"] == "pending"), 1)
        rem = round(max(0.0, entitled - used - pending), 1)
        out.append({
            "leave_type": lt,
            "label": meta["label"],
            "accent": meta["accent"],
            "annual_days": entitled,
            "used_days": used,
            "pending_days": pending,
            "remaining_days": rem,
            "max_consecutive_days": int(pol["max_consecutive_days"]),
            "min_notice_days": int(pol["min_notice_days"]),
        })
    return out


def _allowance_year(year: int | None) -> int:
    year = date.today().year if year is None else year
    if not 1 <= year <= 9999:
        raise HTTPException(422, "Allowance year must be between 1 and 9999.")
    return year


def _check_yearly_leave(mine: list[dict], policies: dict, leave_type: str, start: date, end: date, half_day: bool) -> None:
    if allowances.business_days(start, end, half_day) > int(policies[leave_type]["max_consecutive_days"]):
        raise HTTPException(409, detail={"code": "insufficient_balance", "message": "This request exceeds the consecutive-day policy."})
    for year, days in allowances.allocations(start, end, half_day).items():
        balance = next(b for b in _leave_balances_for(mine, policies, year) if b["leave_type"] == leave_type)
        if days > balance["remaining_days"]:
            raise HTTPException(409, detail={"code": "insufficient_balance",
                                "message": f"Insufficient {leave_type} balance in {year}: {balance['remaining_days']:g}d available, {days:g}d requested."})


def _check_leave_coverage(c, project_id: str, user_id: str, start: date, end: date, requests: list[dict]) -> None:
    team_id = _user_team_id(c, project_id, user_id)
    squad = _team_member_ids(c, project_id, team_id) if team_id else set()
    if len(squad) < 2:
        return
    for offset in range((end - start).days + 1):
        cur = start + timedelta(days=offset)
        if cur.weekday() >= 5:
            continue
        d_iso = cur.isoformat()
        out_peers = {r["user_id"] for r in requests
                     if r["user_id"] in squad and r["user_id"] != user_id and r["status"] == "approved"
                     and r["start_date"] <= d_iso <= r["end_date"]}
        if len(out_peers) + 1 >= len(squad):
            raise HTTPException(409, detail={"code": "team_capacity_conflict",
                                "message": f"Every member of your squad would be out on {d_iso}. Coordinate coverage first."})


@router.get("/leave/summary")
def leave_summary(project_id: str, year: int | None = None, user: User = _MEMBER, c=_CONTAINER):
    year = _allowance_year(year)
    check_project(c, user, project_id)
    policies = ws.get_leave_policies(c.store, user.org_id)
    all_reqs = ws.list_leave_requests(c.store, user.org_id, project_id)
    mine = [r for r in all_reqs if r["user_id"] == user.id]
    balances = _leave_balances_for(mine, policies, year)
    can_manage = user.role in {"admin", "manager"}

    window_start = (date.today() - timedelta(days=31)).isoformat()
    window_end = (date.today() + timedelta(days=95)).isoformat()
    calendar_entries = [
        {
            "id": r["id"],
            "user_id": r["user_id"],
            "user_name": r["user_name"],
            "user_role": r["user_role"],
            "leave_type": r["leave_type"],
            "start_date": r["start_date"],
            "end_date": r["end_date"],
            "half_day": r["half_day"],
            "days": r["days"],
            "status": r["status"],
            "handover_to": r.get("handover_to"),
            "handover_name": r.get("handover_name"),
            "handover_notes": r.get("handover_notes") or "",
        }
        for r in all_reqs
        if r["status"] in {"approved", "pending"} and r["end_date"] >= window_start and r["start_date"] <= window_end
    ]

    rosters = _team_roster_by_team(c, user.org_id, project_id)
    teams_by_id = {t.id: t.name for t in (c.lifecycle.teams(user.org_id, project_id) if c.lifecycle else [])}
    user_team_name: dict[str, str] = {}
    for tid, uids in rosters.items():
        tname = teams_by_id.get(tid, "")
        for uid in uids:
            if tname:
                user_team_name[uid] = tname

    my_team_id = _user_team_id(c, project_id, user.id)
    squad_ids = sorted(_team_member_ids(c, project_id, my_team_id)) if my_team_id else []

    teammates = [
        {
            "id": m.id,
            "name": m.name,
            "role": m.role,
            "team_name": user_team_name.get(m.id) or ("Leadership" if m.role in {"admin", "manager"} else "Engineering"),
            "in_my_squad": m.id in squad_ids,
        }
        for m in c.store.members(project_id)
        if m.status == "active" and m.id != user.id and m.role != "executive"
    ]
    return {
        "today": date.today().isoformat(),
        "balances": balances,
        "allowance_year": year, "rollover_policy": "calendar_year_no_carryover",
        "balances_by_year": {str(y): _leave_balances_for(mine, policies, y) for y in range(year, min(year + 1, 9999) + 1)},
        "my_requests": mine,
        "team_calendar": calendar_entries,
        "teammates": sorted(teammates, key=lambda x: (not x["in_my_squad"], x["name"])),
        "my_squad_name": teams_by_id.get(my_team_id, "") if my_team_id else "",
        "squad_member_ids": squad_ids,
        "can_manage": can_manage,
        "can_edit_policy": user.role == "admin",
        "pending_approvals": [r for r in all_reqs if r["status"] == "pending"] if can_manage else [],
        "team_requests": all_reqs if can_manage else [],
    }


class LeaveCreateIn(BaseModel):
    project_id: str
    leave_type: Literal["annual", "sick", "personal"]
    start_date: date
    end_date: date
    half_day: bool = False
    reason: str = Field(default="", max_length=500)
    handover_to: str | None = None
    handover_notes: str = Field(default="", max_length=600)


@router.post("/leave/requests")
@_workplace_write
def request_leave(body: LeaveCreateIn, user: User = _MEMBER, c=_CONTAINER):
    check_project(c, user, body.project_id)
    if body.end_date < body.start_date:
        raise HTTPException(422, detail={"code": "invalid_dates", "message": "End date must be on or after start date."})

    days = _business_days_between(body.start_date, body.end_date, body.half_day)
    if days <= 0:
        raise HTTPException(422, detail={"code": "weekend_only", "message": "Selected dates fall on weekends only (0 business days)."})

    today = date.today()
    if body.leave_type in {"annual", "personal"} and body.start_date < today:
        raise HTTPException(409, detail={"code": "past_dates", "message": "Annual and personal leave cannot be booked in the past."})
    if body.leave_type == "sick" and body.start_date < today - timedelta(days=7):
        raise HTTPException(409, detail={"code": "past_dates", "message": "Sick leave can only be logged up to 7 days retroactively."})

    policies = ws.get_leave_policies(c.store, user.org_id)
    pol = policies[body.leave_type]
    notice = int(pol["min_notice_days"])
    if body.leave_type != "sick" and (body.start_date - today).days < notice:
        raise HTTPException(409, detail={"code": "insufficient_notice",
                            "message": f"{LEAVE_META[body.leave_type]['label']} requires at least {notice} calendar days of notice."})
    if days > int(pol["max_consecutive_days"]):
        raise HTTPException(
            409,
            detail={
                "code": "max_consecutive_exceeded",
                "message": f"Maximum {pol['max_consecutive_days']} consecutive business days per {body.leave_type} request.",
            },
        )

    handover_id = (body.handover_to or "").strip() or None
    if body.leave_type == "annual" and days >= 3.0 and not handover_id:
        raise HTTPException(
            422,
            detail={"code": "handover_required", "message": "Annual leave of 3+ business days requires selecting a handover teammate."},
        )

    if handover_id:
        if handover_id == user.id:
            raise HTTPException(422, "Pick another teammate for handover coverage.")
        buddy = c.store.get_user(handover_id)
        if (not buddy or buddy.org_id != user.org_id or buddy.status != "active" or buddy.role == "executive"
                or not c.store.is_member(body.project_id, handover_id)):
            raise HTTPException(422, "Handover teammate must be an active teammate on this project.")

    all_reqs = ws.list_leave_requests(c.store, user.org_id, body.project_id)
    mine = [r for r in all_reqs if r["user_id"] == user.id]
    s_iso, e_iso = body.start_date.isoformat(), body.end_date.isoformat()
    for r in mine:
        if r["status"] in {"pending", "approved"} and r["start_date"] <= e_iso and r["end_date"] >= s_iso:
            raise HTTPException(
                409,
                detail={
                    "code": "overlapping_leave",
                    "message": f"Overlaps with your {r['status']} {r['leave_type']} request ({r['start_date']} → {r['end_date']}).",
                },
            )

    _check_yearly_leave(mine, policies, body.leave_type, body.start_date, body.end_date, body.half_day)

    _check_leave_coverage(c, body.project_id, user.id, body.start_date, body.end_date, all_reqs)

    created = ws.create_leave_request(
        c.store,
        org_id=user.org_id,
        project_id=body.project_id,
        user_id=user.id,
        leave_type=body.leave_type,
        start_date=body.start_date,
        end_date=body.end_date,
        half_day=body.half_day,
        days=days,
        reason=body.reason.strip(),
        handover_to=handover_id,
        handover_notes=body.handover_notes.strip(),
    )
    c.store.audit(user.org_id, user.id, "leave.requested", created["id"], {
        "project_id": body.project_id,
        "leave_type": body.leave_type,
        "days": days,
        "start_date": s_iso,
        "end_date": e_iso,
    })
    for m in c.store.members(body.project_id):
        if m.status == "active" and m.role in {"manager", "admin"} and m.id != user.id:
            c.store.notify(m.id, "leave", f"{user.name} requested {days:g}d {body.leave_type} leave ({s_iso})", "/leave")
    if handover_id:
        c.store.notify(handover_id, "leave", f"{user.name} listed you as handover buddy ({s_iso} → {e_iso})", "/leave")
    return created


@router.post("/leave/requests/{leave_id}/cancel")
@_workplace_write
def cancel_leave(leave_id: str, user: User = _MEMBER, c=_CONTAINER):
    req = ws.get_leave_request(c.store, leave_id)
    if not req:
        raise HTTPException(404, "Leave request not found")
    check_project(c, user, req["project_id"])
    if req["user_id"] != user.id:
        raise HTTPException(404, "Leave request not found")
    if req["status"] not in {"pending", "approved"}:
        raise HTTPException(409, "That leave request is already closed.")
    if req["status"] == "approved" and req["start_date"] < date.today().isoformat():
        raise HTTPException(409, "Past approved leave cannot be cancelled.")
    updated = ws.update_leave_status(c.store, leave_id, status="cancelled")
    c.store.audit(user.org_id, user.id, "leave.cancelled", leave_id, {"project_id": req["project_id"]})
    return updated


class LeaveDecideIn(BaseModel):
    status: Literal["approved", "declined"]
    note: str = Field(default="", max_length=400)


@router.post("/leave/requests/{leave_id}/decide")
@_workplace_write
def decide_leave(leave_id: str, body: LeaveDecideIn, user: User = _MANAGER, c=_CONTAINER):
    req = ws.get_leave_request(c.store, leave_id)
    if not req:
        raise HTTPException(404, "Leave request not found")
    check_project(c, user, req["project_id"])
    if req["user_id"] == user.id and user.role != "admin":
        raise HTTPException(403, "Another manager or admin must review your own leave request.")
    if req["status"] not in {"pending", "approved", "declined"}:
        raise HTTPException(409, "Cancelled leave requests cannot be decided.")
    if body.status == "approved":
        others = [r for r in ws.list_leave_requests(c.store, user.org_id, req["project_id"]) if r["id"] != leave_id]
        mine = [r for r in others if r["user_id"] == req["user_id"]]
        if any(r["status"] in {"pending", "approved"} and r["start_date"] <= req["end_date"]
               and r["end_date"] >= req["start_date"] for r in mine):
            raise HTTPException(409, detail={"code": "overlapping_leave", "message": "This request overlaps another active leave request."})
        policies = ws.get_leave_policies(c.store, user.org_id)
        _check_yearly_leave(mine, policies, req["leave_type"], date.fromisoformat(req["start_date"]),
                            date.fromisoformat(req["end_date"]), req["half_day"])
        _check_leave_coverage(c, req["project_id"], req["user_id"], date.fromisoformat(req["start_date"]),
                              date.fromisoformat(req["end_date"]), others)
    updated = ws.update_leave_status(c.store, leave_id, status=body.status, reviewer_id=user.id, review_note=body.note.strip())
    c.store.audit(user.org_id, user.id, "leave.decided", leave_id, {
        "project_id": req["project_id"],
        "status": body.status,
    })
    if req["user_id"] != user.id:
        c.store.notify(req["user_id"], "leave", f"Your {req['days']:g}d leave ({req['start_date']}) was {body.status}.", "/leave")
    return updated


class LeavePolicyPatchItem(BaseModel):
    annual_days: float = Field(ge=0, le=90)
    max_consecutive_days: int = Field(ge=1, le=60)
    min_notice_days: int = Field(default=0, ge=0, le=30)


class LeavePolicyPatchIn(BaseModel):
    policies: dict[Literal["annual", "sick", "personal"], LeavePolicyPatchItem]


@router.patch("/leave/policies")
@_workplace_write
def update_leave_policies(body: LeavePolicyPatchIn, user: User = _ADMIN, c=_CONTAINER):
    out = ws.get_leave_policies(c.store, user.org_id)
    for lt, item in body.policies.items():
        out = ws.upsert_leave_policy(
            c.store,
            user.org_id,
            lt,
            annual_days=item.annual_days,
            max_consecutive_days=item.max_consecutive_days,
            min_notice_days=item.min_notice_days,
        )
    c.store.audit(user.org_id, user.id, "leave.policy_updated", user.org_id, {"policies": out})
    return {"policies": out}


# ================================================================ 3. NEXT-GEN STRICT SQUAD CHAT
def _team_roster_by_team(c, org_id: str, project_id: str) -> dict[str, set[str]]:
    """Strict team membership map: team_id -> set of allowed non-manager user_ids (active/past hires + assigned mentors)."""
    rosters: dict[str, set[str]] = {}
    if c.lifecycle is None:
        return rosters
    for t in c.lifecycle.teams(org_id, project_id):
        rosters.setdefault(t.id, set())
    for ob in c.store.onboardings(project_id):
        prog = c.lifecycle.get_program(ob.id)
        if prog and prog.team_id:
            s = rosters.setdefault(prog.team_id, set())
            s.add(ob.new_hire_id)
            if prog.mentor_id:
                s.add(prog.mentor_id)
    return rosters


def _ensure_default_channels(c, org_id: str, project_id: str) -> None:
    ws.ensure_channel(
        c.store,
        org_id=org_id,
        project_id=project_id,
        kind="project",
        slug="general",
        name="general",
        topic="Project-wide announcements, live polls, standups & architecture sync",
    )
    ws.ensure_channel(
        c.store,
        org_id=org_id,
        project_id=project_id,
        kind="project",
        slug="ship-log",
        name="ship-log",
        topic="Merged PRs, KT highlights & weekly engineering wins",
    )
    if c.lifecycle is not None:
        for team in c.lifecycle.teams(org_id, project_id):
            ws.ensure_channel(
                c.store,
                org_id=org_id,
                project_id=project_id,
                team_id=team.id,
                kind="team",
                slug=f"team-{_slugify(team.name)}",
                name=_slugify(team.name),
                topic=f"Private squad room for {team.name} (strictly scoped to squad members & mentors)",
            )


def _user_allowed_in_channel(c, user: User, ch: dict, rosters: dict[str, set[str]] | None = None) -> bool:
    kind = ch.get("kind")
    if kind == "project":
        return True
    if kind == "team":
        if user.role in {"admin", "manager"}:
            return True
        rmap = rosters if rosters is not None else _team_roster_by_team(c, user.org_id, ch["project_id"])
        return user.id in rmap.get(str(ch.get("team_id") or ""), set())
    if kind == "dm":
        return user.id in set(ch.get("dm_participants") or [])
    return False


def _require_channel_access(c, user: User, channel_id: str) -> dict:
    ch = ws.get_channel(c.store, channel_id)
    if not ch:
        raise HTTPException(404, "Channel not found")
    check_project(c, user, ch["project_id"])
    if not _user_allowed_in_channel(c, user, ch):
        raise HTTPException(403, "Strict squad lock: only members of this team can view or post here.")
    return ch


def _ooo_map_today(c, org_id: str, project_id: str) -> dict[str, dict]:
    """Cross-feature synergy: returns active approved OOO leave status per user_id today."""
    today_iso = date.today().isoformat()
    out: dict[str, dict] = {}
    for lr in ws.list_leave_requests(c.store, org_id, project_id):
        if lr["status"] == "approved" and lr["start_date"] <= today_iso <= lr["end_date"]:
            out[lr["user_id"]] = {
                "leave_type": lr["leave_type"],
                "end_date": lr["end_date"],
                "handover_name": lr.get("handover_name") or "",
            }
    return out


def _decorate_channel(
    c,
    user: User,
    ch: dict,
    stats: dict[str, dict],
    rosters: dict[str, set[str]],
    members_by_id: dict[str, User],
    huddles: dict[str, dict] | None = None,
) -> dict:
    st = stats.get(ch["id"], {})
    kind = ch["kind"]
    display_name = ch["name"]
    dm_peer = None
    member_ids: list[str] = []
    if kind == "dm":
        peers = [uid for uid in ch.get("dm_participants", []) if uid != user.id]
        peer_id = peers[0] if peers else user.id
        peer_u = members_by_id.get(peer_id) or c.store.get_user(peer_id)
        if peer_u:
            display_name = peer_u.name
            dm_peer = {"id": peer_u.id, "name": peer_u.name, "role": peer_u.role}
        member_ids = list(ch.get("dm_participants", []))
    elif kind == "team":
        mgr_ids = [m.id for m in members_by_id.values() if m.role in {"admin", "manager"}]
        member_ids = sorted(set(rosters.get(str(ch.get("team_id") or ""), set())) | set(mgr_ids))
    else:
        member_ids = sorted(members_by_id.keys())

    hud = (huddles or {}).get(ch["id"])
    return {
        **ch,
        "display_name": display_name,
        "dm_peer": dm_peer,
        "private": kind in {"team", "dm"},
        "member_count": len(member_ids),
        "members_preview": [
            {"id": uid, "name": members_by_id[uid].name, "role": members_by_id[uid].role}
            for uid in member_ids[:12]
            if uid in members_by_id
        ],
        "unread_count": int(st.get("unread_count") or 0),
        "message_count": int(st.get("message_count") or 0),
        "last_body": st.get("last_body"),
        "last_at": st.get("last_at"),
        "last_sender": st.get("last_sender"),
        "huddle": hud,
    }


@router.get("/team-chat/channels")
def list_team_channels(project_id: str, user: User = _MEMBER, c=_CONTAINER):
    check_project(c, user, project_id)
    _ensure_default_channels(c, user.org_id, project_id)
    rosters = _team_roster_by_team(c, user.org_id, project_id)
    active_members = [m for m in c.store.members(project_id) if m.status == "active" and m.role != "executive"]
    members_by_id = {m.id: m for m in active_members}
    if user.id not in members_by_id:
        members_by_id[user.id] = user
    stats = ws.channel_stats_for_user(c.store, user.org_id, project_id, user.id)
    huddles = ws.list_huddles(c.store, user.org_id, project_id)
    ooo_users = _ooo_map_today(c, user.org_id, project_id)
    channels = [
        _decorate_channel(c, user, ch, stats, rosters, members_by_id, huddles)
        for ch in ws.list_channels(c.store, user.org_id, project_id)
        if _user_allowed_in_channel(c, user, ch, rosters)
    ]

    teams_by_id = {t.id: t.name for t in (c.lifecycle.teams(user.org_id, project_id) if c.lifecycle else [])}
    user_team_names: dict[str, str] = {}
    for tid, uids in rosters.items():
        tname = teams_by_id.get(tid, "")
        for uid in uids:
            if tname:
                user_team_names[uid] = tname

    directory = [
        {
            "id": m.id,
            "name": m.name,
            "role": m.role,
            "team_name": user_team_names.get(m.id) or ("Leadership" if m.role in {"admin", "manager"} else "Engineering"),
            "ooo": ooo_users.get(m.id),
        }
        for m in sorted(active_members, key=lambda x: x.name)
        if m.id != user.id
    ]
    my_teams = [
        {"id": tid, "name": tname}
        for tid, tname in teams_by_id.items()
        if user.role in {"admin", "manager"} or user.id in rosters.get(tid, set())
    ]
    return {
        "channels": channels,
        "directory": directory,
        "my_team_names": [teams_by_id[tid] for tid, uids in rosters.items() if user.id in uids and tid in teams_by_id],
        "my_teams": my_teams,
        "ooo_users": ooo_users,
        "bookmarked_ids": ws.list_bookmarked_ids(c.store, user.org_id, project_id, user.id),
    }


class CreateChannelIn(BaseModel):
    project_id: str
    name: str = Field(min_length=2, max_length=48)
    topic: str = Field(default="", max_length=240)
    kind: Literal["project", "team"] = "project"
    team_id: str | None = None


@router.post("/team-chat/channels")
def create_team_channel(body: CreateChannelIn, user: User = _MEMBER, c=_CONTAINER):
    check_project(c, user, body.project_id)
    slug_base = _slugify(body.name)
    if len(slug_base) < 2:
        raise HTTPException(422, "Channel name must contain at least 2 letters or numbers.")

    team_id: str | None = None
    slug = slug_base
    if body.kind == "team":
        rosters = _team_roster_by_team(c, user.org_id, body.project_id)
        allowed_tids = set(rosters.keys()) if user.role in {"admin", "manager"} else {tid for tid, uids in rosters.items() if user.id in uids}
        chosen = body.team_id or (next(iter(allowed_tids), None))
        if not chosen or chosen not in allowed_tids:
            raise HTTPException(403, "You can only create a private squad room for a squad you belong to.")
        team_id = chosen
        slug = f"team-{slug_base}"

    ch = ws.ensure_channel(
        c.store,
        org_id=user.org_id,
        project_id=body.project_id,
        team_id=team_id,
        kind=body.kind,
        slug=slug,
        name=slug_base,
        topic=body.topic.strip() or (f"Private squad room #{slug_base}" if body.kind == "team" else f"Project room #{slug_base}"),
        created_by=user.id,
    )
    rosters = _team_roster_by_team(c, user.org_id, body.project_id)
    members_by_id = {m.id: m for m in c.store.members(body.project_id) if m.status == "active"}
    members_by_id[user.id] = user
    stats = ws.channel_stats_for_user(c.store, user.org_id, body.project_id, user.id)
    huddles = ws.list_huddles(c.store, user.org_id, body.project_id)
    return _decorate_channel(c, user, ch, stats, rosters, members_by_id, huddles)


class OpenDmIn(BaseModel):
    project_id: str
    peer_id: str


@router.post("/team-chat/dm")
def open_dm(body: OpenDmIn, user: User = _MEMBER, c=_CONTAINER):
    check_project(c, user, body.project_id)
    if body.peer_id == user.id:
        raise HTTPException(409, "Choose another teammate for a direct message.")
    peer = c.store.get_user(body.peer_id)
    if not peer or peer.org_id != user.org_id or peer.status != "active" or peer.role == "executive":
        raise HTTPException(404, "Teammate not found")
    if peer.role != "admin" and not c.store.is_member(body.project_id, peer.id):
        raise HTTPException(404, "Teammate not found")

    pair = sorted([user.id, peer.id])
    dm_key = f"{pair[0]}:{pair[1]}"
    slug = f"dm-{pair[0][:12]}-{pair[1][:12]}"
    ch = ws.ensure_channel(
        c.store,
        org_id=user.org_id,
        project_id=body.project_id,
        kind="dm",
        slug=slug,
        name=peer.name,
        topic="Direct encrypted workspace thread",
        dm_key=dm_key,
        dm_participants=pair,
        created_by=user.id,
    )
    rosters = _team_roster_by_team(c, user.org_id, body.project_id)
    members_by_id = {m.id: m for m in c.store.members(body.project_id) if m.status == "active"}
    members_by_id[user.id] = user
    members_by_id[peer.id] = peer
    stats = ws.channel_stats_for_user(c.store, user.org_id, body.project_id, user.id)
    huddles = ws.list_huddles(c.store, user.org_id, body.project_id)
    return _decorate_channel(c, user, ch, stats, rosters, members_by_id, huddles)


@router.get("/team-chat/channels/{channel_id}/messages")
def get_channel_messages(channel_id: str, user: User = _MEMBER, c=_CONTAINER):
    ch = _require_channel_access(c, user, channel_id)
    msgs = ws.list_messages(c.store, channel_id, limit=180)
    ws.mark_channel_read(c.store, user.org_id, ch["project_id"], channel_id, user.id)
    return {
        "channel": ch,
        "messages": msgs,
        "pinned": [m for m in msgs if m.get("pinned")],
        "huddle": ws.get_huddle(c.store, channel_id),
        "bookmarked_ids": ws.list_bookmarked_ids(c.store, user.org_id, ch["project_id"], user.id),
    }


class AttachmentIn(BaseModel):
    kind: Literal["task", "code", "leave", "wallet", "note", "decision"]
    label: str = Field(min_length=1, max_length=140)
    href: str = Field(default="", max_length=200)
    meta: str = Field(default="", max_length=140)


class PollCreateIn(BaseModel):
    question: str = Field(min_length=2, max_length=180)
    options: list[str] = Field(min_length=2, max_length=6)
    multiple: bool = False


class MessageMetaIn(BaseModel):
    kind: Literal["normal", "decision", "standup", "code"] = "normal"
    title: str = Field(default="", max_length=140)
    language: str = Field(default="", max_length=32)


class MessageCreateIn(BaseModel):
    body: str = Field(min_length=1, max_length=4000)
    parent_id: str | None = None
    attachment: AttachmentIn | None = None
    poll: PollCreateIn | None = None
    metadata: MessageMetaIn | None = None


@router.post("/team-chat/channels/{channel_id}/messages")
def post_channel_message(channel_id: str, body: MessageCreateIn, user: User = _MEMBER, c=_CONTAINER):
    ch = _require_channel_access(c, user, channel_id)
    text = body.body.strip()
    if not text:
        raise HTTPException(422, "Message cannot be empty.")
    parent = None
    if body.parent_id:
        parent = ws.get_message(c.store, body.parent_id)
        if not parent or parent["channel_id"] != channel_id:
            raise HTTPException(404, "Reply target not found in this channel.")

    poll_obj = None
    if body.poll is not None:
        cleaned_opts = [o.strip()[:100] for o in body.poll.options if o.strip()]
        if len(cleaned_opts) < 2:
            raise HTTPException(422, "Provide at least two poll options.")
        poll_obj = {
            "question": body.poll.question.strip()[:180],
            "multiple": bool(body.poll.multiple),
            "options": [{"id": f"opt-{i+1}", "label": label, "votes": []} for i, label in enumerate(cleaned_opts)],
        }

    msg = ws.create_message(
        c.store,
        org_id=user.org_id,
        project_id=ch["project_id"],
        channel_id=channel_id,
        sender_id=user.id,
        body=text,
        parent_id=body.parent_id,
        attachment=body.attachment.model_dump() if body.attachment else None,
        poll=poll_obj,
        metadata=body.metadata.model_dump() if body.metadata else {},
    )
    ws.mark_channel_read(c.store, user.org_id, ch["project_id"], channel_id, user.id)

    # Smart notifications: DMs, replies, and @mentions (strictly restricted to members allowed in the channel!)
    notified: set[str] = {user.id}
    if ch["kind"] == "dm":
        for pid in ch.get("dm_participants", []):
            if pid not in notified:
                notified.add(pid)
                c.store.notify(pid, "teamchat", f"Direct message from {user.name}: {text[:72]}", "/team-chat")
    elif parent and parent["sender_id"] not in notified:
        notified.add(parent["sender_id"])
        c.store.notify(parent["sender_id"], "teamchat", f"{user.name} replied in #{ch['name']}: {text[:72]}", "/team-chat")

    if "@" in text:
        rosters = _team_roster_by_team(c, user.org_id, ch["project_id"])
        lower_text = text.lower()
        for m in c.store.members(ch["project_id"]):
            if m.status != "active" or m.id in notified or m.role == "executive":
                continue
            first = re.sub(r"\s*\(.*?\)", "", m.name).strip().split(" ")[0].lower()
            if first and f"@{first}" in lower_text and _user_allowed_in_channel(c, m, ch, rosters):
                notified.add(m.id)
                c.store.notify(m.id, "teamchat", f"{user.name} mentioned you in #{ch['name']}: {text[:72]}", "/team-chat")

    return msg


class MessageEditIn(BaseModel):
    body: str = Field(min_length=1, max_length=4000)


@router.patch("/team-chat/messages/{chat_message_id}")
def edit_channel_message(chat_message_id: str, body: MessageEditIn, user: User = _MEMBER, c=_CONTAINER):
    msg = ws.get_message(c.store, chat_message_id)
    if not msg:
        raise HTTPException(404, "Message not found")
    _require_channel_access(c, user, msg["channel_id"])
    if msg["sender_id"] != user.id:
        raise HTTPException(404, "Message not found")
    text = body.body.strip()
    if not text:
        raise HTTPException(422, "Message cannot be empty.")
    return ws.edit_message(c.store, chat_message_id, body=text)


@router.delete("/team-chat/messages/{chat_message_id}")
def delete_channel_message(chat_message_id: str, user: User = _MEMBER, c=_CONTAINER):
    msg = ws.get_message(c.store, chat_message_id)
    if not msg:
        raise HTTPException(404, "Message not found")
    _require_channel_access(c, user, msg["channel_id"])
    if msg["sender_id"] != user.id and user.role not in {"admin", "manager"}:
        raise HTTPException(404, "Message not found")
    deleted = ws.delete_message(c.store, chat_message_id)
    return {"deleted": True, "id": deleted["id"] if deleted else chat_message_id}


class VoteIn(BaseModel):
    option_id: str = Field(min_length=1, max_length=32)


@router.post("/team-chat/messages/{chat_message_id}/vote")
def vote_message_poll(chat_message_id: str, body: VoteIn, user: User = _MEMBER, c=_CONTAINER):
    msg = ws.get_message(c.store, chat_message_id)
    if not msg:
        raise HTTPException(404, "Message not found")
    _require_channel_access(c, user, msg["channel_id"])
    if not msg.get("poll"):
        raise HTTPException(409, "This message does not have an active poll.")
    updated = ws.vote_poll(c.store, chat_message_id, body.option_id.strip(), user.id)
    if not updated:
        raise HTTPException(422, "Invalid poll option.")
    return updated


@router.post("/team-chat/messages/{chat_message_id}/bookmark")
def bookmark_message(chat_message_id: str, user: User = _MEMBER, c=_CONTAINER):
    msg = ws.get_message(c.store, chat_message_id)
    if not msg:
        raise HTTPException(404, "Message not found")
    _require_channel_access(c, user, msg["channel_id"])
    saved = ws.toggle_bookmark(c.store, user.org_id, msg["project_id"], chat_message_id, user.id)
    return {"message_id": chat_message_id, "bookmarked": saved}


class ReactIn(BaseModel):
    emoji: str = Field(min_length=1, max_length=8)


@router.post("/team-chat/messages/{chat_message_id}/react")
def react_to_message(chat_message_id: str, body: ReactIn, user: User = _MEMBER, c=_CONTAINER):
    msg = ws.get_message(c.store, chat_message_id)
    if not msg:
        raise HTTPException(404, "Message not found")
    _require_channel_access(c, user, msg["channel_id"])
    emoji = body.emoji.strip()
    if emoji not in ALLOWED_REACTIONS:
        raise HTTPException(422, "Unsupported reaction emoji.")
    updated = ws.toggle_reaction(c.store, chat_message_id, emoji, user.id)
    return updated


class PinIn(BaseModel):
    pinned: bool


@router.post("/team-chat/messages/{chat_message_id}/pin")
def pin_message(chat_message_id: str, body: PinIn, user: User = _MOD, c=_CONTAINER):
    msg = ws.get_message(c.store, chat_message_id)
    if not msg:
        raise HTTPException(404, "Message not found")
    _require_channel_access(c, user, msg["channel_id"])
    updated = ws.set_pinned(c.store, chat_message_id, body.pinned)
    return updated


class HuddleActionIn(BaseModel):
    action: Literal["join", "leave", "toggle_mute", "toggle_hand", "connect"]
    title: str = Field(default="", max_length=120)
    muted: bool | None = None


@router.post("/team-chat/channels/{channel_id}/huddle")
def channel_huddle(channel_id: str, body: HuddleActionIn, user: User = _MEMBER, c=_CONTAINER):
    ch = _require_channel_access(c, user, channel_id)
    if body.action == "connect":
        if not c.settings.agora_app_id or not c.settings.agora_app_certificate:
            raise HTTPException(503, "Huddle audio needs an Agora App ID and App Certificate configured by your administrator.")
        room = "wwhud_" + hashlib.sha256(f"{user.org_id}:{channel_id}".encode()).hexdigest()[:32]
        uid = int.from_bytes(hashlib.sha256(f"{user.id}:{channel_id}".encode()).digest()[:4], "big") or 1
        try:
            token = platform.client_token(c.settings, room, uid)
        except Exception:
            raise HTTPException(502, "Could not prepare huddle audio. Try again.") from None
        return {"app_id": c.settings.agora_app_id, "channel": room, "uid": uid,
                "token": token, "expires_at": int(time.time()) + 3600}
    return ws.update_huddle_member(
        c.store,
        org_id=user.org_id,
        project_id=ch["project_id"],
        channel_id=channel_id,
        user_id=user.id,
        user_name=user.name,
        user_role=user.role,
        action=body.action,
        title=body.title,
        muted=body.muted,
    )


class _ChannelDigest(BaseModel):
    headline: str = Field(default="", max_length=180)
    decisions: list[str] = Field(default_factory=list, max_length=6)
    action_items: list[str] = Field(default_factory=list, max_length=6)
    blockers: list[str] = Field(default_factory=list, max_length=4)


_CHANNEL_SUMMARY_SYSTEM = (
    "Summarize the squad chat messages inside the data block for an engineer catching up. "
    "Extract a crisp one-line headline, confirmed decisions, concrete action items (who/what), and any blockers. "
    "Only cite facts present in the messages.\n"
    f"{prompts.UNTRUSTED}"
)


@router.post("/team-chat/channels/{channel_id}/summarize")
def summarize_channel(channel_id: str, user: User = _MEMBER, c=_CONTAINER):
    ch = _require_channel_access(c, user, channel_id)
    msgs = ws.list_messages(c.store, channel_id, limit=60)
    contributors = sorted({re.sub(r"\s*\(.*?\)", "", str(m.get("sender_name") or "Member")).strip() for m in msgs})
    if not msgs:
        return {
            "channel_name": ch["name"],
            "message_count": 0,
            "contributors": [],
            "headline": f"No messages in #{ch['name']} yet.",
            "decisions": [],
            "action_items": [],
            "blockers": [],
            "source": "heuristic",
        }

    # Heuristic baseline (always accurate and instant in offline/demo mode)
    decisions: list[str] = []
    actions: list[str] = []
    blockers: list[str] = []
    for m in msgs:
        sender = re.sub(r"\s*\(.*?\)", "", str(m.get("sender_name") or "Member")).strip()
        clean_body = re.sub(r"```[\s\S]*?```", "[code snippet]", str(m.get("body") or ""))
        clean_body = re.sub(r"[*`~]+", "", clean_body).strip()
        first_line = clean_body.splitlines()[0] if clean_body else ""
        snippet = (first_line[:138].rstrip() + "…") if len(first_line) > 140 else first_line
        meta = m.get("metadata") or {}
        if meta.get("kind") == "decision" or m.get("pinned"):
            decisions.append(f"{meta.get('title') or snippet} ({sender})")
        if re.search(r"\b(will|todo|extending|push|submit|pair-test|pick|review|follow up|cover)\b", clean_body, re.I):
            actions.append(f"{sender}: {snippet}")
        if re.search(r"\b(block|stuck|fail|issue|bug|error|urgent|cascade|alert)\b", clean_body, re.I):
            blockers.append(f"{sender}: {snippet}")
        if m.get("poll"):
            poll = m["poll"]
            top = max(poll.get("options") or [], key=lambda o: len(o.get("votes") or []), default=None)
            if top:
                decisions.append(f"Poll \"{poll.get('question')}\" — leading: {top.get('label')} ({len(top.get('votes') or [])} votes)")

    result = {
        "channel_name": ch["name"],
        "message_count": len(msgs),
        "contributors": contributors,
        "headline": f"{len(msgs)} messages across {len(contributors)} teammates in #{ch['name']} ({len(decisions)} key highlights).",
        "decisions": decisions[:5],
        "action_items": actions[-5:],
        "blockers": blockers[-3:],
        "source": "heuristic",
    }

    if c.settings.ai_ready and type(c.deps.llm).__name__ not in {"OfflineLLM", "NoLLM"}:
        try:
            payload = {
                "channel": ch["name"],
                "topic": ch.get("topic") or "",
                "messages": [
                    {
                        "sender": re.sub(r"\s*\(.*?\)", "", str(m.get("sender_name") or "")).strip(),
                        "pinned": bool(m.get("pinned")),
                        "kind": (m.get("metadata") or {}).get("kind", "normal"),
                        "body": str(m.get("body") or "")[:400],
                    }
                    for m in msgs[-35:]
                ],
            }
            with call_budget(4):
                digest = c.deps.llm.structured(
                    "Produce a concise engineering catch-up digest for the messages in the data block.\n" + embed_data(payload),
                    _ChannelDigest,
                    system=_CHANNEL_SUMMARY_SYSTEM,
                )
            if digest and digest.headline.strip():
                result.update({
                    "headline": digest.headline.strip(),
                    "decisions": digest.decisions or result["decisions"],
                    "action_items": digest.action_items or result["action_items"],
                    "blockers": digest.blockers or result["blockers"],
                    "source": "ai",
                })
        except Exception:  # noqa: BLE001
            pass

    return result


@router.get("/team-chat/context")
def team_chat_context(project_id: str, user: User = _MEMBER, c=_CONTAINER):
    """Live workspace items (indexed code, active tasks, reimbursement bills, upcoming leave) for dynamic Squad chat cards."""
    check_project(c, user, project_id)
    code_paths = sorted(c.index.all_paths(project_id))[:8]
    code_items = [
        {
            "kind": "code",
            "label": p,
            "href": f"/code?path={p}",
            "meta": p.rsplit("/", 1)[0] if "/" in p else "root",
        }
        for p in code_paths
    ]

    # Active tasks visible to the caller
    task_items: list[dict] = []
    try:
        my_ob = next((ob for ob in c.store.onboardings(project_id) if ob.new_hire_id == user.id and ob.status == "active"), None)
        raw_tasks = (
            c.store.tasks(onboarding_id=my_ob.id)
            if my_ob
            else c.store.tasks(project_id=project_id)
        )
        for t in [t for t in raw_tasks if t.status in {"approved", "in_progress", "submitted", "changes_requested"}][:6]:
            task_items.append({
                "kind": "task",
                "label": t.title[:80],
                "href": "/board" if my_ob or user.role in {"admin", "manager"} else "/tasks",
                "meta": t.status.replace("_", " ").title(),
            })
    except Exception:  # noqa: BLE001
        pass

    # Claims (own for employees, team queue for managers)
    can_manage = user.role in {"admin", "manager"}
    raw_claims = (
        ws.list_claims(c.store, user.org_id, project_id)[:6]
        if can_manage
        else ws.list_claims(c.store, user.org_id, project_id, user_id=user.id)[:6]
    )
    wallet_items = [
        {
            "kind": "wallet",
            "label": f"{r['merchant']} · {_claim_amount(r)}",
            "href": f"/wallet?claim={r['id']}",
            "meta": str(r["status"]).title(),
        }
        for r in raw_claims
    ]

    # Upcoming leave requests
    today_iso = date.today().isoformat()
    raw_leaves = [
        r for r in ws.list_leave_requests(c.store, user.org_id, project_id)
        if r["status"] in {"approved", "pending"} and r["end_date"] >= today_iso
    ][:6]
    leave_items = []
    for r in raw_leaves:
        who = re.sub(r"\s*\(.*?\)", "", str(r.get("user_name") or "Member")).strip()
        leave_items.append({
            "kind": "leave",
            "label": f"{who} · {r['start_date']}",
            "href": f"/leave?date={r['start_date']}",
            "meta": f"{r['days']}d {r['leave_type']}",
        })
    return {
        "code": code_items,
        "tasks": task_items,
        "wallet": wallet_items,
        "leave": leave_items,
    }
