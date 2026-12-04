from __future__ import annotations

"""Local review UI: wizard for decisions, list of everything, editable matches,
preview and apply with old and new values.

Run: python3 review/review_app.py   (token printed at start; see README)
Writes only data/decisions.json and data/last_run.json. The CRM is written by
apply.run(), reached only from the Apply button or apply.py.
"""
import datetime as dt
import html
import json
import os
import secrets
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from bh_common import BELLHAVEN_PARENT_ID, DATA, PROPOSALS, load_decisions, save_decisions  # noqa: E402
import apply as applier  # noqa: E402

PORT = int(os.environ.get("BH_REVIEW_PORT", "8765"))
HOST = "0.0.0.0"  # the host firewall decides who can reach it
TOKEN_FILE = DATA / "review_token"
LAST_RUN = DATA / "last_run.json"
ACCOUNTS_FILE = DATA / "crm_accounts.json"
COOKIE = "bh_review"

# ---- human-readable labels -------------------------------------------------

FIELD_LABELS = {
    "name": "Account name", "parent_id": "Parent account", "status": "Status", "note": "Note",
    "billing_street": "Billing street", "billing_city": "Billing city", "billing_state": "Billing state",
    "billing_zip": "Billing zip", "care_type": "Care type", "phone": "Phone",
    "duplicate_of_account": "Marked as duplicate of", "chow_current_account": "CHOW: current account points to",
    "survivor_account_id": "Surviving account", "survivor_name": "Surviving account",
    "website_name": "Website name", "website_address": "Website address", "website_url": "Website page",
    "website_care": "Website care types", "crm_name": "CRM account name", "crm_parent": "CRM parent",
    "crm_billing": "CRM billing address", "crm_status": "CRM status", "lifetime_revenue": "Lifetime revenue",
    "outstanding_ar": "Outstanding AR", "match_basis": "How it matched", "fuzzy": "Fuzzy match",
}
ID_FIELDS = {"parent_id", "duplicate_of_account", "chow_current_account", "survivor_account_id"}
KIND_LABELS = {
    "confident": "Confident match",
    "fix_name": "Rename",
    "fix_parent": "Move under Bellhaven",
    "fix_name_parent": "Rename and move under Bellhaven",
    "fix_parent_fix_name": "Rename and move under Bellhaven",
    "chow": "Change of ownership (billing rule)",
    "duplicate": "Duplicate account",
    "review_duplicate": "Possible duplicate (other operator)",
    "review_fuzzy": "Possible match (address differs)",
    "orphan": "Not on website (Bellhaven account)",
    "no_account": "Missing from CRM (create)",
}
KIND_NOTE = {
    "fix_name": "The CRM name differs from the website name. Proposed: rename to the website name.",
    "fix_parent": "Not under the Bellhaven parent. Proposed: move under Bellhaven (no revenue or no AR, so a direct move is allowed).",
    "fix_name_parent": "The name differs and the account is not under Bellhaven. Proposed: rename and move under Bellhaven.",
    "fix_parent_fix_name": "The name differs and the account is not under Bellhaven. Proposed: rename and move under Bellhaven.",
    "chow": "Revenue and AR are both above zero, so the account is not re-parented. Proposed: create a new account under Bellhaven, then point this account at it.",
    "duplicate": "A second CRM account at the same address as the surviving account. Proposed: mark as duplicate and set Inactive. No delete.",
    "review_duplicate": "Same address as a Bellhaven record, but this one sits under another operator. Is it a real duplicate, or is one address wrong? Decide by hand.",
    "review_fuzzy": "Name and city match, but the CRM address differs from the website. Is it the same facility? Decide by hand.",
    "orphan": "Under the Bellhaven parent but not on the Bellhaven website. Proposed: flag Needs Review. Not inactivated automatically.",
    "no_account": "A website location with no CRM account. Proposed: create it under Bellhaven.",
    "confident": "The matcher found this account at the same address with no field differences. Check it, and edit if anything is wrong.",
}
EDITABLE = [
    ("name", "Account name"), ("parent_id", "Parent account ID"), ("status", "Status"), ("note", "Note"),
    ("billing_street", "Billing street"), ("billing_city", "Billing city"), ("billing_state", "Billing state"),
    ("billing_zip", "Billing zip"), ("care_type", "Care type"), ("phone", "Phone"),
    ("duplicate_of_account", "Duplicate of account ID"), ("chow_current_account", "CHOW pointer account ID"),
]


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


def merged_changes(p: dict, dec: dict) -> tuple[dict, bool]:
    edits = dec.get("edits") or {}
    return {**(p.get("changes") or {}), **edits}, bool(edits)


def status_of(dec: dict | None) -> str:
    dec = dec or {}
    if dec.get("applied_at"):
        return "applied"
    if dec.get("decision") in ("approved", "rejected"):
        return dec["decision"]
    return "undecided"


STATUS_TEXT = {"applied": "Applied", "approved": "Approved", "rejected": "Rejected", "undecided": "Undecided"}


def item_name(p: dict) -> str:
    ev = p.get("evidence") or {}
    return ev.get("website_name") or ev.get("crm_name") or p.get("account_id") or "?"


def load_proposals() -> list[dict]:
    return json.loads(PROPOSALS.read_text())


def get_token() -> str:
    if not TOKEN_FILE.exists():
        TOKEN_FILE.write_text(secrets.token_urlsafe(18))
        TOKEN_FILE.chmod(0o600)
    return TOKEN_FILE.read_text().strip()


# ---- page parts ------------------------------------------------------------

PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Bellhaven CRM review</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
:root{--ink:#2B2B26;--green:#2E5D50;--gold:#C9A227;--cream:#FAF7F0;--panel:#EFE8D2;--muted:#6d6a5e;--line:#d8d0b8}
*{box-sizing:border-box}
body{font-family:Verdana,sans-serif;font-size:14px;color:var(--ink);background:var(--cream);margin:0}
header{background:var(--green);color:#fff;padding:14px 28px;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px}
header h1{font-family:Georgia,'Times New Roman',serif;font-weight:normal;font-size:22px;margin:0;letter-spacing:.3px}
header nav{display:flex;align-items:center;flex-wrap:wrap;gap:14px}
header nav a,header nav button{color:#fff;text-decoration:none;background:none;border:0;font:inherit;cursor:pointer;padding:0}
header nav a:hover,header nav button:hover{text-decoration:underline}
main{max-width:980px;margin:26px auto;padding:0 20px}
h2{font-family:Georgia,'Times New Roman',serif;font-weight:normal;font-size:20px;margin:0 0 6px;color:var(--green)}
h3{font-family:Georgia,'Times New Roman',serif;font-weight:normal;font-size:16px;margin:18px 0 6px;color:var(--ink)}
.card{background:#fff;border:1px solid var(--line);border-top:4px solid var(--gold);border-radius:4px;padding:18px 22px;margin-bottom:16px}
.kind{display:inline-block;background:var(--panel);color:var(--green);font-size:12px;padding:3px 9px;border-radius:3px}
.progress{color:var(--muted);font-size:12px;margin-bottom:6px}
.explain{margin:10px 0}
.reason{background:var(--cream);border-left:3px solid var(--gold);padding:8px 12px;color:var(--muted);margin:10px 0;font-size:13px}
table{border-collapse:collapse;width:100%;font-size:13px;margin:4px 0 8px}
th,td{text-align:left;padding:6px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:normal;width:34%}
thead th{width:auto;color:var(--green);font-weight:bold;background:var(--panel)}
.status{font-size:12px;padding:2px 8px;border-radius:3px;background:var(--panel)}
.status.approved{background:var(--green);color:#fff}.status.rejected{background:#8a8574;color:#fff}
.status.applied{background:var(--gold);color:#fff}
button,.btn{font:inherit;font-size:13px;padding:8px 16px;border-radius:3px;border:1px solid var(--green);background:#fff;color:var(--green);cursor:pointer;text-decoration:none;display:inline-block}
button.primary{background:var(--green);color:#fff}
button.reject{border-color:#8a8574;color:#6d6a5e}
header button{border:1px solid #fff;padding:6px 12px;border-radius:3px}
.actions{display:flex;gap:10px;flex-wrap:wrap;margin-top:14px;align-items:center}
form.inline{display:inline}
details{margin-top:14px;border-top:1px dashed var(--line);padding-top:10px}
summary{cursor:pointer;color:var(--green);font-family:Georgia,serif}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px 16px;margin-top:10px}
label{display:block;font-size:12px;color:var(--muted)}
input[type=text]{width:100%;padding:7px 8px;border:1px solid var(--line);border-radius:3px;font:inherit;background:#fff;margin-top:3px}
.note{color:var(--muted);font-size:12px}
.summary{display:flex;gap:14px;flex-wrap:wrap;margin:8px 0 18px}
.summary div{background:#fff;border:1px solid var(--line);padding:10px 14px;border-radius:3px;min-width:120px}
.summary b{font-family:Georgia,serif;font-size:20px;color:var(--green);display:block;font-weight:normal}
.empty{color:var(--muted);font-style:italic}
@media (max-width:640px){.grid{grid-template-columns:1fr}th{width:40%}}
</style></head><body>
<header><h1>Bellhaven CRM review</h1><nav>
<a href="/wizard">Wizard</a><a href="/list">All proposals</a><a href="/result">Last run</a>
<form class="inline" method="post" action="/preview"><button>Preview apply</button></form>
<form class="inline" method="post" action="/apply" onsubmit="return confirm('Write approved changes to the CRM now?')"><button>Apply approved</button></form>
</nav></header><main>{{BODY}}</main></body></html>"""


def evidence_table(p: dict) -> str:
    e = p.get("evidence") or {}
    rows = []
    for k in ("website_name", "website_address", "website_care", "website_url", "crm_name", "crm_parent",
              "crm_billing", "crm_status", "lifetime_revenue", "outstanding_ar", "match_basis", "survivor_name"):
        if k in e and e[k] not in (None, "", []):
            val = f"{e['survivor_name']} ({e['survivor_account_id']})" if k == "survivor_name" and "survivor_account_id" in e else show(k, e[k])
            rows.append(f"<tr><th>{esc(field_label(k))}</th><td>{esc(val)}</td></tr>")
    return f"<h3>Evidence</h3><table>{''.join(rows)}</table>" if rows else ""


def changes_table(p: dict, dec: dict) -> str:
    merged, edited = merged_changes(p, dec)
    if not merged:
        return '<h3>Proposed changes</h3><p class="empty">No field changes proposed.</p>'
    rows = "".join(f"<tr><th>{esc(field_label(k))}</th><td>{esc(show(k, v))}</td></tr>" for k, v in merged.items())
    tag = ' <span class="note">(includes your edits)</span>' if edited else ""
    return f"<h3>Proposed changes{tag}</h3><table>{rows}</table>"


def create_table(p: dict) -> str:
    if not p.get("create"):
        return ""
    rows = "".join(f"<tr><th>{esc(field_label(k))}</th><td>{esc(show(k, v))}</td></tr>" for k, v in p["create"].items())
    return f"<h3>New account to create</h3><table>{rows}</table>"


def edit_form(p: dict, dec: dict, next_i: str) -> str:
    merged, _ = merged_changes(p, dec)
    inputs = []
    for k, label in EDITABLE:
        v = merged.get(k, "")
        if isinstance(v, str) and v.startswith("PENDING"):
            v = ""
        inputs.append(f'<div><label>{esc(label)}</label><input type="text" name="{esc(k)}" value="{esc(v)}"></div>')
    return ('<details><summary>Edit proposed changes</summary>'
            '<p class="note">Blank fields are left unchanged. Parent, duplicate and CHOW fields take an account ID.</p>'
            f'<form method="post" action="/save"><input type="hidden" name="key" value="{esc(p["key"])}">'
            f'<input type="hidden" name="next" value="{esc(next_i)}">'
            f'<div class="grid">{"".join(inputs)}</div>'
            '<div class="actions"><button name="decision" value="keep">Save edits</button>'
            '<button class="primary" name="decision" value="approved">Save and approve</button></div></form></details>')


def decision_buttons(p: dict, next_i: str) -> str:
    return (f'<form class="inline" method="post" action="/save"><input type="hidden" name="key" value="{esc(p["key"])}">'
            f'<input type="hidden" name="next" value="{esc(next_i)}">'
            '<button class="primary" name="decision" value="approved">Approve</button> '
            '<button class="reject" name="decision" value="rejected">Reject</button> '
            '<button name="decision" value="clear">Clear decision</button></form>')


def card(p: dict, dec: dict, position: str, back_href: str | None, next_i: str) -> str:
    st = status_of(dec)
    nav = f'<a class="btn" href="{esc(back_href)}">Back</a>' if back_href else ""
    return ('<div class="card">'
            f'<div class="progress">{esc(position)}</div>'
            f'<span class="kind">{esc(KIND_LABELS.get(p["kind"], p["kind"]))}</span> '
            f'<span class="status {st}">{STATUS_TEXT[st]}</span>'
            f'<h2>{esc(item_name(p))}</h2>'
            f'<p class="explain">{esc(KIND_NOTE.get(p["kind"], ""))}</p>'
            f'<div class="reason">{esc(p.get("reason") or "")}</div>'
            f'{evidence_table(p)}{changes_table(p, dec)}{create_table(p)}'
            f'{edit_form(p, dec, next_i)}'
            f'<div class="actions">{nav}{decision_buttons(p, next_i)}</div></div>')


def body_wizard(q: dict) -> str:
    props = load_proposals()
    decs = load_decisions()
    todo = [p for p in props if p["kind"] != "confident"]
    if not todo:
        return '<p class="empty">No proposals need a decision.</p>'
    if q.get("i", [""])[0].isdigit():
        i = min(int(q["i"][0]), len(todo) - 1)
    else:
        i = next((n for n, p in enumerate(todo) if status_of(decs.get(p["key"])) == "undecided"), len(todo) - 1)
    p = todo[i]
    back = f"/wizard?i={i - 1}" if i > 0 else None
    next_i = str(min(i + 1, len(todo) - 1))
    undecided = sum(1 for x in todo if status_of(decs.get(x["key"])) == "undecided")
    head = ('<p class="reason">All items have a decision. Check them on the <a href="/list">All proposals</a> page, '
            'then use Preview apply and Apply approved in the top bar.</p>') if undecided == 0 else ""
    return head + card(p, decs.get(p["key"], {}), f"Item {i + 1} of {len(todo)}", back, next_i)


def body_list() -> str:
    props = load_proposals()
    decs = load_decisions()
    todo = [p for p in props if p["kind"] != "confident"]
    conf = [p for p in props if p["kind"] == "confident"]
    counts = {"undecided": 0, "approved": 0, "rejected": 0, "applied": 0}
    for p in todo:
        counts[status_of(decs.get(p["key"]))] += 1
    summary = ('<div class="summary">' + "".join(f"<div><b>{v}</b>{STATUS_TEXT[k]}</div>" for k, v in counts.items())
               + f'<div><b>{len(conf)}</b>Confident matches</div></div>')
    rows = []
    for n, p in enumerate(todo):
        st = status_of(decs.get(p["key"]))
        rows.append(f'<tr><td><a href="/wizard?i={n}">{esc(item_name(p))}</a></td>'
                    f'<td>{esc(KIND_LABELS.get(p["kind"], p["kind"]))}</td>'
                    f'<td><span class="status {st}">{STATUS_TEXT[st]}</span></td>'
                    f'<td><a href="/item?key={esc(quote(p["key"]))}">Open</a></td></tr>')
    crows = []
    for p in conf:
        d = decs.get(p["key"], {})
        st = status_of(d)
        edited = " (edited)" if d.get("edits") else ""
        crows.append(f'<tr><td>{esc(item_name(p))}</td><td>{esc(p.get("reason", ""))}</td>'
                     f'<td><span class="status {st}">{STATUS_TEXT[st]}{edited}</span></td>'
                     f'<td><a href="/item?key={esc(quote(p["key"]))}">View / edit</a></td></tr>')
    return (f'<h2>All proposals</h2>{summary}'
            '<table><thead><tr><th>Website location</th><th>Type</th><th>Decision</th><th></th></tr></thead>'
            f'<tbody>{"".join(rows) or "<tr><td colspan=4 class=empty>None</td></tr>"}</tbody></table>'
            '<h3>Confident matches</h3><p class="note">The matcher proposed no changes for these. Open one to check it, edit it, or reject it.</p>'
            '<table><thead><tr><th>Website location</th><th>Why it is a confident match</th><th>Decision</th><th></th></tr></thead>'
            f'<tbody>{"".join(crows) or "<tr><td colspan=4 class=empty>None</td></tr>"}</tbody></table>')


def body_item(key: str) -> str:
    p = {x["key"]: x for x in load_proposals()}.get(key)
    if not p:
        return '<p class="empty">Unknown proposal.</p>'
    return card(p, load_decisions().get(key, {}), KIND_LABELS.get(p["kind"], p["kind"]), "/list", "list")


def body_result() -> str:
    if not LAST_RUN.exists():
        return '<p class="empty">No preview or apply has run yet.</p>'
    run = json.loads(LAST_RUN.read_text())
    out = [f'<h2>{esc(run["mode"].capitalize())} result</h2>'
           f'<p class="note">{esc(run["at"])} UTC. Counts: {esc(json.dumps(run["counts"]))}</p>']
    if not run["results"]:
        out.append('<p class="empty">Nothing is approved and unapplied, so nothing would change.</p>')
    for r in run["results"]:
        rows = "".join(f"<tr><td>{esc(field_label(row['field']))}</td><td>{esc(show(row['field'], row['old']))}</td>"
                       f"<td>{esc(show(row['field'], row['new']))}</td></tr>" for row in r["rows"])
        rows = rows or '<tr><td colspan=3 class="empty">No field changes.</td></tr>'
        st = {"planned": "Would change", "updated": "Updated", "error": "Error"}.get(r["status"], r["status"])
        err = f'<p class="note">{esc(r["msg"])}</p>' if r["status"] == "error" else ""
        out.append(f'<div class="card"><span class="kind">{esc(KIND_LABELS.get(r["kind"], r["kind"]))}</span> '
                   f'<span class="status">{esc(st)}</span><h2>{esc(r["item"])}</h2>{err}'
                   '<table><thead><tr><th>Field</th><th>Current in CRM</th><th>New value</th></tr></thead>'
                   f'<tbody>{rows}</tbody></table></div>')
    return "".join(out)


# ---- HTTP ------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # quiet
        pass

    def _authorised(self, qs: dict) -> bool:
        tok = get_token()
        if qs.get("t", [""])[0] == tok:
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
        if path in ("/", "/wizard"):
            self._send(200, body_wizard(qs), cookie)
        elif path == "/list":
            self._send(200, body_list(), cookie)
        elif path == "/item":
            self._send(200, body_item(qs.get("key", [""])[0]), cookie)
        elif path == "/result":
            self._send(200, body_result(), cookie)
        else:
            self._send(404, "<p>not found</p>")

    def do_POST(self):
        path, _, query = self.path.partition("?")
        if not self._authorised(parse_qs(query)):
            self._send(403, "<p>forbidden</p>")
            return
        form = parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode(), keep_blank_values=True)

        if path == "/save":
            key = form.get("key", [""])[0]
            decision = form.get("decision", [""])[0]
            nxt = form.get("next", [""])[0]
            if key not in {p["key"] for p in load_proposals()} or decision not in ("approved", "rejected", "keep", "clear"):
                self._send(400, "<p>unknown proposal or decision</p>")
                return
            d = load_decisions()
            rec = d.get(key, {})
            edits = {k: form[k][0].strip() for k, _ in EDITABLE if k in form and form[k][0].strip()}
            if edits:
                rec["edits"] = {**rec.get("edits", {}), **edits}
            if decision in ("approved", "rejected"):
                rec["decision"] = decision
                rec["at"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
            elif decision == "clear":
                rec.pop("decision", None)
            d[key] = rec
            save_decisions(d)
            self._redirect(f"/wizard?i={nxt}" if nxt.isdigit() else f"/item?key={quote(key)}")
            return

        if path in ("/preview", "/apply"):
            try:
                results, counts = applier.run(dry=(path == "/preview"))
            except Exception as exc:  # e.g. missing token; show it, do not drop the connection
                self._send(500, f'<div class="card"><h2>Could not run</h2><p>{esc(exc)}</p></div>')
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
