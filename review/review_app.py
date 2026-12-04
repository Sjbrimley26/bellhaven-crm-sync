"""Local review UI for the Bellhaven CRM proposals.

Wizard: one proposal at a time. Accept it as written, or reject it and record
what is correct (a required option, a note, and any corrected values).
All proposals: every decision, and a way back into any item.
Preview and Apply: old and new values per field. Only Apply writes to the CRM.

Run: python3 review/review_app.py   (token printed at start; see README)
Writes only data/decisions.json and data/last_run.json.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import secrets
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from bh_common import (BELLHAVEN_PARENT_ID, DATA, PROPOSALS, load_decisions, proposal_content,  # noqa: E402
                       save_decisions, store_lock)
import apply as applier  # noqa: E402
from resolutions import EDITABLE_FIELDS, options_for, validate_reject  # noqa: E402

PORT = int(os.environ.get("BH_REVIEW_PORT", "8765"))
HOST = "0.0.0.0"  # the host firewall decides who can reach it
TOKEN_FILE = DATA / "review_token"
LAST_RUN = DATA / "last_run.json"
ACCOUNTS_FILE = DATA / "crm_accounts.json"
COOKIE = "bh_review"

FIELD_LABELS = {
    "name": "Account name", "parent_id": "Parent account", "status": "Status", "note": "CRM note",
    "billing_street": "Billing street", "billing_city": "Billing city", "billing_state": "Billing state",
    "billing_zip": "Billing zip", "care_type": "Care type", "phone": "Phone",
    "duplicate_of_account": "Marked as duplicate of", "chow_current_account": "CHOW: current account points to",
    "survivor_account_id": "Surviving account", "survivor_name": "Surviving account",
    "website_name": "Website name", "website_address": "Website address", "website_url": "Website page",
    "website_care": "Website care types", "crm_name": "CRM account name", "crm_parent": "CRM parent",
    "crm_billing": "CRM billing address", "crm_status": "CRM status", "lifetime_revenue": "Lifetime revenue",
    "outstanding_ar": "Outstanding AR", "match_basis": "How it matched", "fuzzy": "Fuzzy match",
    "crm_phone": "CRM phone", "website_phone": "Website phone", "crm_care_type": "CRM care type",
}
CORRECTION_LABELS = {
    "name": "Account name", "parent_id": "Parent account ID", "status": "Status (Active / Inactive / Needs Review)",
    "note": "CRM note", "billing_street": "Billing street", "billing_city": "Billing city",
    "billing_state": "Billing state", "billing_zip": "Billing zip", "care_type": "Care type", "phone": "Phone",
    "duplicate_of_account": "Duplicate of account ID", "chow_current_account": "CHOW pointer account ID",
}
ID_FIELDS = {"parent_id", "duplicate_of_account", "chow_current_account", "survivor_account_id"}
KIND_LABELS = {
    "fix_name": "Rename",
    "fix_parent": "Move under Bellhaven",
    "fix_name_parent": "Rename and move under Bellhaven",
    "fix_parent_fix_name": "Rename and move under Bellhaven",
    "chow": "Change of ownership (billing rule)",
    "duplicate": "Duplicate account",
    "review_duplicate": "Possible duplicate (other operator)",
    "review_fuzzy": "Possible match (address differs)",
    "fix_contact": "Care type differs",
    "phone_followup": "Phone differs: human follow-up",
    "orphan": "Not on the website (Bellhaven account)",
    "no_account": "Missing from CRM (create)",
    "resolved": "Reviewer correction",
}
KIND_NOTE = {
    "fix_name": "The CRM name differs from the website name. Proposed: rename it to the website name.",
    "fix_parent": "Not under the Bellhaven parent. Proposed: move it under Bellhaven. Revenue or AR is zero on one side, so a direct move is allowed.",
    "fix_name_parent": "The name differs and the account is not under Bellhaven. Proposed: rename it and move it under Bellhaven.",
    "fix_parent_fix_name": "The name differs and the account is not under Bellhaven. Proposed: rename it and move it under Bellhaven.",
    "chow": "Revenue and AR are both above zero, so the account is not re-parented. Proposed: create a new account under Bellhaven, then point this account at it.",
    "duplicate": "A second CRM account at the same address as the surviving account. Proposed: mark it a duplicate and set it Inactive. Nothing is deleted.",
    "review_duplicate": "Same address as a Bellhaven record, but this account sits under another operator. Accepting marks it a duplicate of that record and Inactive. Reject if it is a separate facility or the address is wrong.",
    "review_fuzzy": "The name and city match, but the CRM address differs from the website. Decide whether this is the same facility.",
    "fix_contact": "The care type differs from the website. Proposed: update it to the website's. Memory Care and Memory Support count as the same.",
    "phone_followup": "The phone number differs from the website, and the data cannot show which is correct. Nothing is written automatically. Accepting records the follow-up with no CRM change. Reject to keep the CRM number, use the website's, or enter a verified one.",
    "orphan": "Under the Bellhaven parent but not on the Bellhaven website. Accepting only flags it Needs Review. Nothing is closed or moved automatically. To close or move it, reject and choose the option.",
    "no_account": "A website location with no CRM account. Proposed: create it under Bellhaven.",
}


STATUS_VALUES = {"Active", "Inactive", "Needs Review"}


def validate_corrections(e: dict) -> str | None:
    if "status" in e and e["status"] not in STATUS_VALUES:
        return "Status must be Active, Inactive, or Needs Review."
    if "billing_state" in e and not re.fullmatch(r"[A-Z]{2}", e["billing_state"]):
        return "Billing state must be two capital letters, e.g. OH."
    if "billing_zip" in e and not re.fullmatch(r"\d{5}", e["billing_zip"]):
        return "Billing zip must be five digits."
    if "phone" in e and not re.fullmatch(r"[0-9()+\-. ext]{7,}", e["phone"]):
        return "That phone number does not look valid."
    for k in ("parent_id", "duplicate_of_account", "chow_current_account"):
        if k in e and e[k] not in NAMES and e[k] != BELLHAVEN_PARENT_ID:
            return f"{CORRECTION_LABELS.get(k, k)}: no CRM account has ID {e[k]}."
    return None


def safe_path(x: str, default: str) -> str:
    """Redirect targets must be paths on this site."""
    return x if x.startswith("/") and not x.startswith("//") else default


def with_err(url: str, msg: str) -> str:
    return f"{url}{'&' if '?' in url else '?'}err={quote(msg)}"


def _names() -> dict:
    if not ACCOUNTS_FILE.exists():
        return {}
    return {a["account_id"]: a["name"] for a in json.loads(ACCOUNTS_FILE.read_text())}


NAMES = _names()


def esc(x) -> str:
    return html.escape("" if x is None else str(x))


def field_label(k: str) -> str:
    return FIELD_LABELS.get(k, k.replace("_", " ").capitalize())


def show(field: str, v) -> str:
    if v is None or v == "":
        return "(blank)"
    if isinstance(v, list):
        return ", ".join(str(x) for x in v) or "(blank)"
    if field in ID_FIELDS:
        if v == BELLHAVEN_PARENT_ID:
            return "Bellhaven Senior Living (Parent Account)"
        if v == "PENDING_NEW_ACCOUNT_ID":
            return "new account (created on apply)"
        return f"{NAMES[v]} ({v})" if v in NAMES else str(v)
    if field in ("lifetime_revenue", "outstanding_ar"):
        try:
            return f"${float(v):,.2f}"
        except (TypeError, ValueError):
            return str(v)
    if field == "fuzzy":
        return "yes" if v else "no"
    return str(v)


def status_of(dec: dict | None) -> str:
    dec = dec or {}
    if dec.get("applied_at"):
        return "applied"
    if dec.get("decision") == "rejected" and not dec.get("resolution"):
        return "needs_correction"  # rejected before corrections were required
    return {"approved": "accepted", "rejected": "rejected"}.get(dec.get("decision"), "undecided")


STATUS_TEXT = {"applied": "Applied", "accepted": "Accepted", "rejected": "Rejected",
               "undecided": "Undecided", "needs_correction": "Needs correction"}


def item_name(p: dict) -> str:
    ev = p.get("evidence") or {}
    return ev.get("website_name") or ev.get("crm_name") or p.get("account_id") or "?"


def load_proposals() -> list[dict]:
    """Proposals that need a human decision. Confident matches are not shown."""
    return [p for p in json.loads(PROPOSALS.read_text()) if p["kind"] != "confident"]


def get_token() -> str:
    if not TOKEN_FILE.exists():
        TOKEN_FILE.write_text(secrets.token_urlsafe(18))
        TOKEN_FILE.chmod(0o600)
    return TOKEN_FILE.read_text().strip()


PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Bellhaven CRM review</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
:root { --blue: #1b4f72; --bg: #eef1f4; --ink: #22303a; --line: #d5dce2; --muted: #64748b; }
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--ink); font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif; font-size: 14px; }
.topbar { background: var(--blue); color: #fff; padding: 10px 20px; display: flex; align-items: center; gap: 16px; flex-wrap: wrap; }
.topbar b { font-size: 15px; }
.topbar a { color: #cfe3f3; text-decoration: none; font-size: 13px; }
.topbar form { display: inline; margin: 0; }
.topbar button { background: rgba(255,255,255,0.18); color: #fff; font-size: 12.5px; padding: 5px 12px; }
.wrap { max-width: 1060px; margin: 0 auto; padding: 22px 20px 70px; }
button { padding: 8px 16px; background: var(--blue); color: #fff; border: 0; border-radius: 5px; font-size: 13.5px; cursor: pointer; font-family: inherit; }
button.secondary { background: #fff; color: var(--blue); border: 1px solid #b9c4cd; }
button.danger { background: #9c3a3a; }
a.btn { display: inline-block; padding: 8px 16px; border: 1px solid #b9c4cd; border-radius: 5px; color: var(--blue); text-decoration: none; background: #fff; font-size: 13.5px; }
input[type=text], select, textarea { padding: 8px 11px; border: 1px solid #b9c4cd; border-radius: 5px; font-size: 14px; font-family: inherit; width: 100%; background: #fff; }
textarea { min-height: 70px; }
.tablebox { background: #fff; border: 1px solid var(--line); border-radius: 6px; overflow-x: auto; margin-bottom: 16px; }
table { border-collapse: collapse; width: 100%; }
th { text-align: left; font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); padding: 9px 12px; border-bottom: 2px solid var(--line); white-space: nowrap; background: #f7f9fa; }
td { padding: 8px 12px; border-bottom: 1px solid #e8edf1; vertical-align: top; }
tr:last-child td { border-bottom: none; }
td a { color: var(--blue); text-decoration: none; font-weight: 600; }
.status { display: inline-block; font-size: 11.5px; font-weight: 600; border-radius: 999px; padding: 2px 10px; background: #f6ecd9; color: #8a5a10; }
.status.accepted { background: #e2f2e6; color: #1e6e46; }
.status.rejected { background: #f1e4e4; color: #9c3a3a; }
.status.applied { background: #e8e4f5; color: #5b3fa8; }
.status.needs_correction { background: #f6ecd9; color: #8a5a10; border: 1px solid #e0c48a; }
.kind { display: inline-block; font-size: 11.5px; border-radius: 999px; padding: 2px 10px; background: #e7eef4; color: var(--blue); font-weight: 600; margin-right: 6px; }
.panel { background: #fff; border: 1px solid var(--line); border-radius: 6px; padding: 18px 22px; margin-bottom: 16px; }
.panel h1 { font-size: 20px; margin: 6px 0 4px; }
h2 { font-size: 15px; margin: 24px 0 8px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }
h3 { font-size: 13px; margin: 18px 0 6px; color: var(--ink); text-transform: uppercase; letter-spacing: 0.04em; }
.muted { color: var(--muted); }
.small { font-size: 12.5px; color: var(--muted); }
.progress { font-size: 13px; color: var(--muted); margin-bottom: 4px; }
.explain { margin: 10px 0; line-height: 1.45; }
.errbox { background: #f1e4e4; color: #9c3a3a; border: 1px solid #e0b8b8; border-radius: 6px; padding: 10px 14px; margin-bottom: 16px; }
.okbox { background: #e2f2e6; color: #1e6e46; border: 1px solid #b9dcc4; border-radius: 6px; padding: 10px 14px; margin-bottom: 16px; }
.field { padding: 8px 0; border-bottom: 1px solid #eef2f5; display: grid; grid-template-columns: 220px 1fr; gap: 10px; }
.field .lbl { font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); padding-top: 3px; }
.field .val { font-size: 14px; word-break: break-word; }
.radio { display: block; padding: 8px 10px; border: 1px solid #e0e6ec; border-radius: 5px; margin-bottom: 6px; background: #fafbfc; }
.radio input { margin-right: 8px; }
.grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 10px 16px; }
label.lab { display: block; font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); margin-bottom: 4px; }
.summary { display: flex; gap: 12px; flex-wrap: wrap; margin-bottom: 16px; }
.summary div { background: #fff; border: 1px solid var(--line); border-radius: 6px; padding: 10px 16px; min-width: 130px; }
.summary b { display: block; font-size: 20px; color: var(--blue); }
.summary span { font-size: 11.5px; text-transform: uppercase; color: var(--muted); letter-spacing: 0.05em; }
@media (max-width: 640px) { .grid2 { grid-template-columns: 1fr; } .field { grid-template-columns: 1fr; } }
</style></head><body>
<div class="topbar"><b>Bellhaven CRM review</b>
<a href="/wizard">Wizard</a><a href="/list">All proposals</a><a href="/result">Last run</a>
<form method="post" action="/preview"><button>Preview apply</button></form>
<form method="post" action="/apply" onsubmit="return confirm('Write accepted and corrected items to the CRM now?')"><button>Apply</button></form>
</div><div class="wrap">{{BODY}}</div></body></html>"""


def evidence_block(p: dict) -> str:
    e = p.get("evidence") or {}
    rows = []
    for k in ("website_name", "website_address", "website_care", "website_phone", "website_url", "crm_name", "crm_parent", "crm_phone", "crm_care_type",
              "crm_billing", "crm_status", "lifetime_revenue", "outstanding_ar", "match_basis", "survivor_name"):
        if k in e and e[k] not in (None, "", []):
            val = f"{e['survivor_name']} ({e['survivor_account_id']})" if k == "survivor_name" and "survivor_account_id" in e else show(k, e[k])
            rows.append(f'<div class="field"><div class="lbl">{esc(field_label(k))}</div><div class="val">{esc(val)}</div></div>')
    return f'<h2>Evidence</h2><div class="panel">{"".join(rows)}</div>' if rows else ""


def proposed_block(p: dict) -> str:
    rows = []
    for k, v in (p.get("changes") or {}).items():
        rows.append(f'<div class="field"><div class="lbl">{esc(field_label(k))}</div><div class="val">{esc(show(k, v))}</div></div>')
    if p.get("create"):
        for k, v in p["create"].items():
            rows.append(f'<div class="field"><div class="lbl">New: {esc(field_label(k))}</div><div class="val">{esc(show(k, v))}</div></div>')
    body = "".join(rows) or '<p class="muted">The matcher proposes no field changes for this item.</p>'
    return f'<h2>Proposed change</h2><div class="panel">{body}</div>'


def decision_block(p: dict, dec: dict) -> str:
    st = status_of(dec)
    if st == "undecided":
        return ""
    if st == "needs_correction":
        head = "Rejected before corrections were required: choose the correct next step below"
    elif st == "accepted":
        head = "Accepted as proposed"
    elif st == "rejected":
        head = "Rejected: " + next((o["label"] for o in options_for(p["kind"]) if o["code"] == dec.get("resolution")), "")
    else:
        head = "Applied"
    extra = ""
    if dec.get("reviewer_note"):
        extra += f'<div class="field"><div class="lbl">Reviewer note</div><div class="val">{esc(dec["reviewer_note"])}</div></div>'
    corr = {k: v for k, v in (dec.get("edits") or {}).items() if v}
    if corr:
        items = "".join(f'<div class="field"><div class="lbl">{esc(CORRECTION_LABELS.get(k, k))}</div><div class="val">{esc(v)}</div></div>' for k, v in corr.items())
        extra += f'<div class="field"><div class="lbl">Corrections</div><div class="val"></div></div>{items}'
    if dec.get("result"):
        extra += f'<div class="field"><div class="lbl">Last apply</div><div class="val">{esc(dec["result"])}</div></div>'
    return f'<h2>Your decision</h2><div class="panel"><p><b>{esc(head)}</b></p>{extra}</div>'


def decision_form(p: dict, dec: dict, here: str, nxt: str) -> str:
    if status_of(dec) == "applied":
        return '<div class="panel"><p class="muted">Already applied to the CRM. Decisions on applied items cannot be changed here.</p></div>'
    sel = dec.get("decision") or ""
    checked = lambda v: " checked" if sel == v else ""  # noqa: E731
    radios = "".join(
        f'<label class="radio"><input type="radio" name="resolution" value="{esc(o["code"])}"'
        f'{" checked" if o["code"] == dec.get("resolution") else ""}>{esc(o["label"])}</label>'
        for o in options_for(p["kind"]))
    corr_vals = dec.get("edits") or {}
    corr_inputs = "".join(
        f'<div><label class="lab">{esc(CORRECTION_LABELS.get(k, k))}</label>'
        f'<input type="text" name="{esc(k)}" value="{esc(corr_vals.get(k, ""))}"></div>'
        for k in EDITABLE_FIELDS)
    note = esc(dec.get("reviewer_note", ""))
    reject_box_style = "block" if sel == "rejected" else "none"
    return ('<h2>Decide</h2><form method="post" action="/save" class="panel" id="decide">'
            f'<input type="hidden" name="key" value="{esc(p["key"])}">'
            f'<input type="hidden" name="here" value="{esc(here)}">'
            f'<input type="hidden" name="next" value="{esc(nxt)}">'
            f'<label class="radio"><input type="radio" name="decision" value="approved"{checked("approved")}>'
            'Accept as proposed</label>'
            f'<label class="radio"><input type="radio" name="decision" value="rejected"{checked("rejected")}>'
            'Reject</label>'
            f'<div id="rejectbox" style="display:{reject_box_style}">'
            '<h3>What is correct instead?</h3>'
            f'{radios}'
            '<h3>Note (required for rejections)</h3>'
            f'<textarea name="reviewer_note" placeholder="What is correct, and the next step">{note}</textarea>'
            '<h3>Corrections</h3><p class="small">Fill in only the values the chosen option needs. Blank means no change.</p>'
            f'<div class="grid2">{corr_inputs}</div>'
            '</div>'
            '<div style="margin-top:16px"><button>Save decision</button></div>'
            '</form>'
            '<script>(function(){var f=document.getElementById("decide");if(!f)return;'
            'var box=document.getElementById("rejectbox");'
            'function sync(){var r=f.querySelector("input[name=decision][value=rejected]");'
            'box.style.display=(r&&r.checked)?"block":"none";}'
            'f.addEventListener("change",sync);sync();})();</script>'
            f'<form method="post" action="/save" style="margin-top:-8px">'
            f'<input type="hidden" name="key" value="{esc(p["key"])}"><input type="hidden" name="here" value="{esc(here)}">'
            f'<input type="hidden" name="next" value="{esc(here)}">'
            '<button class="secondary" name="decision" value="clear">Clear my decision</button></form>')


def card(p: dict, dec: dict, position: str, back: str | None, here: str, nxt: str, err: str = "") -> str:
    st = status_of(dec)
    nav = f'<a class="btn" href="{esc(back)}">Back</a> ' if back else ""
    errbox = f'<div class="errbox">{esc(err)}</div>' if err else ""
    return (f'{errbox}<div class="panel">'
            f'<div class="progress">{esc(position)}</div>'
            f'<span class="kind">{esc(KIND_LABELS.get(p["kind"], p["kind"]))}</span>'
            f'<span class="status {st}">{STATUS_TEXT[st]}</span>'
            f'<h1>{esc(item_name(p))}</h1>'
            f'<p class="explain">{esc(KIND_NOTE.get(p["kind"], ""))}</p></div>'
            f'{evidence_block(p)}{proposed_block(p)}{decision_block(p, dec)}'
            f'{decision_form(p, dec, here, nxt)}'
            f'<p style="margin-top:12px">{nav}</p>')


def body_wizard(q: dict, err: str = "") -> str:
    props = load_proposals()
    decs = load_decisions()
    if not props:
        return '<p class="muted">No proposals.</p>'
    if q.get("i", [""])[0].isdigit():
        i = min(int(q["i"][0]), len(props) - 1)
    else:
        i = next((n for n, p in enumerate(props) if status_of(decs.get(p["key"])) == "undecided"), len(props) - 1)
    p = props[i]
    here = f"/wizard?i={i}"
    nxt = f"/wizard?i={min(i + 1, len(props) - 1)}"
    back = f"/wizard?i={i - 1}" if i > 0 else None
    undecided = sum(1 for x in props if status_of(decs.get(x["key"])) == "undecided")
    banner = ('<div class="okbox">Every item has a decision. Review them on All proposals, then Preview and Apply.</div>'
              if undecided == 0 else "")
    return banner + card(p, decs.get(p["key"], {}), f"Item {i + 1} of {len(props)}", back, here, nxt, err)


def body_list() -> str:
    props = load_proposals()
    decs = load_decisions()
    counts = {"undecided": 0, "accepted": 0, "rejected": 0, "needs_correction": 0, "applied": 0}
    for p in props:
        counts[status_of(decs.get(p["key"]))] += 1
    summary = '<div class="summary">' + "".join(
        f'<div><b>{v}</b><span>{k}</span></div>' for k, v in counts.items()) + "</div>"
    rows = []
    for n, p in enumerate(props):
        dec = decs.get(p["key"], {})
        st = status_of(dec)
        what = ""
        if dec.get("decision") == "rejected":
            what = next((o["label"] for o in options_for(p["kind"]) if o["code"] == dec.get("resolution")), "")
        rows.append(f'<tr><td><a href="/wizard?i={n}">{esc(item_name(p))}</a></td>'
                    f'<td>{esc(KIND_LABELS.get(p["kind"], p["kind"]))}</td>'
                    f'<td><span class="status {st}">{STATUS_TEXT[st]}</span></td>'
                    f'<td class="small">{esc(what)}</td></tr>')
    return ('<div class="panel"><h1>All proposals</h1><p class="muted">Select an item to review or change its decision.</p></div>'
            f'{summary}<div class="tablebox"><table><thead><tr><th>Website location</th><th>Type</th><th>Decision</th><th>Correction</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>')


def body_item(key: str, err: str = "") -> str:
    props = load_proposals()
    idx = next((n for n, p in enumerate(props) if p["key"] == key), None)
    if idx is None:
        return '<p class="muted">That proposal is not in the review list.</p>'
    here = f"/item?key={quote(key)}"
    return card(props[idx], load_decisions().get(key, {}), KIND_LABELS.get(props[idx]["kind"], ""), "/list", here, here, err)


def body_result() -> str:
    if not LAST_RUN.exists():
        return '<p class="muted">No preview or apply has run yet.</p>'
    run = json.loads(LAST_RUN.read_text())
    out = [f'<div class="panel"><h1>{esc(run["mode"].capitalize())} result</h1>'
           f'<p class="small">{esc(run["at"])} UTC. Counts: {esc(json.dumps(run["counts"]))}</p></div>']
    if not run["results"]:
        out.append('<p class="muted">Nothing is accepted or corrected and unapplied, so nothing would change.</p>')
    for r in run["results"]:
        rows = "".join(
            f"<tr><td>{esc(field_label(row['field']))}</td><td>{esc(show(row['field'], row['old']))}</td>"
            f"<td>{esc(show(row['field'], row['new']))}</td></tr>" for row in r["rows"])
        rows = rows or '<tr><td colspan="3" class="muted">No field changes. ' + esc(r["msg"]) + '</td></tr>'
        st = {"planned": "Would change", "updated": "Updated", "error": "Error"}.get(r["status"], r["status"])
        err = f'<p class="small" style="color:#9c3a3a">{esc(r["msg"])}</p>' if r["status"] == "error" else ""
        out.append(f'<div class="panel"><span class="kind">{esc(KIND_LABELS.get(r["kind"], r["kind"]))}</span>'
                   f'<span class="status">{esc(st)}</span><h1>{esc(r["item"])}</h1>{err}'
                   '<div class="tablebox" style="margin:0"><table><thead><tr><th>Field</th><th>Current in CRM</th><th>New value</th></tr></thead>'
                   f'<tbody>{rows}</tbody></table></div></div>')
    return "".join(out)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # quiet
        pass

    def _authorised(self, qs: dict) -> bool:
        tok = get_token()
        if secrets.compare_digest(qs.get("t", [""])[0], tok):
            return True
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE and secrets.compare_digest(unquote(v), tok):
                return True
        return False

    def _send(self, code: int, body: str, cookie: str | None = None) -> None:
        if code in (200, 500):
            body = PAGE.replace("{{BODY}}", body)
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location: str) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        self.end_headers()

    def do_GET(self):
        path, _, query = self.path.partition("?")
        qs = parse_qs(query)
        if not self._authorised(qs):
            self._send(403, "<p>Add ?t=TOKEN to the URL (the token is in data/review_token on the host running the app).</p>")
            return
        cookie = f"{COOKIE}={get_token()}; Path=/; HttpOnly; SameSite=Strict"
        err = qs.get("err", [""])[0]
        if path in ("/", "/wizard"):
            self._send(200, body_wizard(qs, err), cookie)
        elif path == "/list":
            self._send(200, body_list(), cookie)
        elif path == "/item":
            self._send(200, body_item(qs.get("key", [""])[0], err), cookie)
        elif path == "/result":
            self._send(200, body_result(), cookie)
        else:
            self._send(404, "<p>not found</p>")

    def do_POST(self):
        path, _, query = self.path.partition("?")
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != self.headers.get("Host"):
            self._send(403, "<p>cross-site request refused</p>")
            return
        if not self._authorised(parse_qs(query)):
            self._send(403, "<p>forbidden</p>")
            return
        form = parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode(), keep_blank_values=True)
        g = lambda k: form.get(k, [""])[0]  # noqa: E731

        if path == "/save":
            key = g("key")
            decision = g("decision")
            here = safe_path(g("here"), "/wizard")
            nxt = safe_path(g("next"), "/wizard")
            props = {p["key"]: p for p in load_proposals()}
            if key in props and decision == "":
                self._redirect(with_err(here, "Choose Accept or Reject first."))
                return
            if key not in props or decision not in ("approved", "rejected", "clear"):
                self._send(400, "<p>unknown proposal or decision</p>")
                return
            p = props[key]
            with store_lock():
                d = load_decisions()
                rec = d.get(key, {})
                keep = {k: v for k, v in rec.items() if k in ("applied_at", "result", "new_account_id")}
                if rec.get("applied_at"):
                    self._redirect(with_err(here, "Already applied; this decision cannot be changed here."))
                    return
                if decision == "clear":
                    d[key] = keep
                    save_decisions(d)
                    self._redirect(here)
                    return
                new = {"decision": "approved", "decided_on": proposal_content(p),
                       "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
                if decision == "rejected":
                    edits = {k: form[k][0].strip() for k in EDITABLE_FIELDS if k in form and form[k][0].strip()}
                    code, note = g("resolution"), g("reviewer_note").strip()
                    error = validate_reject(p, code, note, edits) or validate_corrections(edits)
                    if error:
                        self._redirect(with_err(here, error))
                        return
                    new.update({"decision": "rejected", "resolution": code, "reviewer_note": note, "edits": edits})
                d[key] = {**keep, **new}
                save_decisions(d)
            self._redirect(nxt)
            return

        if path in ("/preview", "/apply"):
            try:
                results, counts = applier.run(dry=(path == "/preview"))
            except Exception as exc:  # e.g. missing token; show it, do not drop the connection
                self._send(500, f'<div class="errbox">Could not run: {esc(exc)}</div>')
                return
            LAST_RUN.write_text(json.dumps({
                "mode": "preview" if path == "/preview" else "apply",
                "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                "results": results, "counts": counts}, indent=2))
            self._redirect("/result")
            return
        self._send(404, "<p>not found</p>")


if __name__ == "__main__":
    print(f"review app on http://{HOST}:{PORT}/?t={get_token()}", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
