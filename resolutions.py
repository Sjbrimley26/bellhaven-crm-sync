from __future__ import annotations

"""Reviewer resolutions: what happens when a proposal is rejected.

Accepting a proposal applies its changes as written (plus any corrections the
reviewer typed). Rejecting requires a resolution from OPTIONS[kind], a reviewer
note, and any corrected values the option needs. Both UI and apply.py use this
module, so the options shown are exactly what gets written.

A build() returns the CRM field changes, or None for "no CRM write" (the
decision is recorded and the item is closed without an API call).
"""
import re

EDITABLE_FIELDS = ["name", "parent_id", "status", "note", "billing_street", "billing_city",
                   "billing_state", "billing_zip", "care_type", "phone",
                   "duplicate_of_account", "chow_current_account"]
PARENT_KINDS = ("fix_parent", "fix_name_parent", "fix_parent_fix_name")
BILLING = ["billing_street", "billing_city", "billing_state", "billing_zip"]


def _opt(code, label, build, needs=(), any_of=False, note=False):
    return {"code": code, "label": label, "build": build, "needs": list(needs),
            "any_of": any_of, "note": note}


def _parse_address(addr: str) -> dict:
    m = re.match(r"^(.+?),\s*(.+?)\s+([A-Z]{2})\s+(\d{5})", addr or "")
    if not m:
        raise ValueError(f"cannot read website address {addr!r}")
    return {"billing_street": m[1], "billing_city": m[2], "billing_state": m[3], "billing_zip": m[4]}


def _survivor(p):
    sid = (p.get("evidence") or {}).get("survivor_account_id")
    if not sid:
        raise ValueError("proposal has no survivor account")
    return sid


def _corrections(p, e):
    return {k: v for k, v in e.items() if v not in (None, "")}


OPTIONS = {
    "fix_name": [
        _opt("keep_name", "Keep the CRM name (no CRM change)", lambda p, e: {}, note=True),
        _opt("other_name", "Use a different name (enter it under Corrections)",
             lambda p, e: {"name": e["name"]}, needs=["name"]),
    ],
    "chow": [
        _opt("leave", "Leave as is; the billing move is handled outside the CRM (no CRM change)",
             lambda p, e: {}, note=True),
        _opt("other_fields", "Set other values (enter them under Corrections)",
             lambda p, e: _corrections(p, e), needs=EDITABLE_FIELDS, any_of=True),
    ],
    "duplicate": [
        _opt("not_dup", "Not a duplicate: keep it as a separate account (no CRM change)",
             lambda p, e: {}, note=True),
        _opt("dup_other", "Duplicate of a different account (enter its ID under Corrections)",
             lambda p, e: {"duplicate_of_account": e["duplicate_of_account"], "status": "Inactive"},
             needs=["duplicate_of_account"]),
    ],
    "review_duplicate": [
        _opt("separate", "Separate facility: keep Active (no duplicate flag)",
             lambda p, e: {"status": "Active"}, note=True),
        _opt("dup_other", "Duplicate of a different record (enter its account ID under Corrections)",
             lambda p, e: {"duplicate_of_account": e["duplicate_of_account"], "status": "Inactive"},
             needs=["duplicate_of_account"], note=True),
        _opt("wrong_address", "This account's address is wrong: set the correct billing address and keep Active",
             lambda p, e: {"status": "Active", **{k: e[k] for k in BILLING}}, needs=BILLING, note=True),
    ],
    "review_fuzzy": [
        _opt("same", "Same facility: set the CRM billing address to the website address and keep Active",
             lambda p, e: {"status": "Active", **_parse_address((p.get("evidence") or {}).get("website_address"))}),
        _opt("different", "Different facility: keep Active, no address change",
             lambda p, e: {"status": "Active"}, note=True),
    ],
    "orphan": [
        _opt("close", "Close it: set Inactive (confirmed closed)",
             lambda p, e: {"status": "Inactive"}, note=True),
        _opt("move", "Move it under a different parent (enter the parent ID under Corrections); keep Active",
             lambda p, e: {"parent_id": e["parent_id"], "status": "Active"}, needs=["parent_id"]),
        _opt("keep", "Keep it Active; not closed and not moved (no CRM change)",
             lambda p, e: {"status": "Active"}, note=True),
    ],
    "no_account": [
        _opt("skip", "Do not create this location (no CRM change)", lambda p, e: None, note=True),
    ],
}
OPTIONS["fix_contact"] = [
    _opt("keep_contact", "Keep the CRM care type (no CRM change)", lambda p, e: {}, note=True),
    _opt("other_fields", "Set other values (enter them under Corrections)",
         lambda p, e: _corrections(p, e), needs=EDITABLE_FIELDS, any_of=True),
]
OPTIONS["phone_followup"] = [
    _opt("keep_phone", "Keep the CRM phone (no CRM change)", lambda p, e: {}, note=True),
    _opt("website_phone", "Use the phone number from the website",
         lambda p, e: {"phone": (p.get("evidence") or {})["website_phone"]}, note=True),
    _opt("verified", "Use a verified number (enter it under Corrections)",
         lambda p, e: {"phone": e["phone"]}, needs=["phone"], note=True),
]
# fix_parent kinds share one set of options
_parent_opts = [
    _opt("keep_parent", "Leave the account where it is (no CRM change)", lambda p, e: {}, note=True),
    _opt("other_fields", "Set other values (enter them under Corrections)",
         lambda p, e: _corrections(p, e), needs=EDITABLE_FIELDS, any_of=True),
]
for _k in PARENT_KINDS:
    OPTIONS[_k] = _parent_opts


def options_for(kind: str) -> list[dict]:
    return OPTIONS.get(kind, [])


def option_for(kind: str, code: str | None):
    for o in options_for(kind):
        if o["code"] == code:
            return o
    return None


def validate_reject(p: dict, code: str | None, note: str, edits: dict) -> str | None:
    """Return an error message, or None if the rejection is complete."""
    o = option_for(p["kind"], code)
    if o is None:
        return "Choose what is correct instead (one of the options)."
    if not (note or "").strip():
        return "Write a note: what is correct, and the next step."
    if o["needs"]:
        have = [k for k in o["needs"] if (edits.get(k) or "").strip()]
        if o["any_of"] and not have:
            return f'"{o["label"]}" needs at least one value under Corrections.'
        if not o["any_of"] and len(have) < len(o["needs"]):
            missing = ", ".join(k.replace("_", " ") for k in o["needs"] if k not in have)
            return f'"{o["label"]}" needs these values under Corrections: {missing}.'
    try:
        o["build"](p, edits)
    except (ValueError, KeyError) as exc:
        return f"Cannot apply that option: {exc}"
    return None


def resolve(p: dict, dec: dict) -> dict:
    """Return the proposal as it should be applied, given the reviewer's decision."""
    edits = dec.get("edits") or {}
    if dec.get("decision") == "approved":
        if not edits:
            return p
        return {**p, "changes": {**(p.get("changes") or {}), **edits}}
    o = option_for(p["kind"], dec.get("resolution"))
    if o is None:
        raise RuntimeError("rejected without a valid resolution")
    changes = o["build"](p, edits)
    return {**p, "kind": "resolved", "changes": changes or {}, "create": None,
            "resolution_label": o["label"], "no_write": changes is None}
