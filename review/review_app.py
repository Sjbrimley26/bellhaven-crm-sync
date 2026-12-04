#!/usr/bin/env python3
"""Local review app: approve or reject each proposal with its evidence.

Run: python3 review/review_app.py  then open http://127.0.0.1:8765
Only writes data/decisions.json. The CRM is touched by apply.py, never here.
"""

from __future__ import annotations
import datetime as dt
import html
import json
import os
import secrets
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from bh_common import PROPOSALS, DATA, load_decisions, save_decisions  # noqa: E402
import apply as applier  # noqa: E402

PORT = int(os.environ.get("BH_REVIEW_PORT", "8765"))
HOST = "0.0.0.0"  # reachable on the LAN/Tailscale; the host firewall limits who gets in
TOKEN_FILE = DATA / "review_token"
COOKIE = "bh_review"


def get_token() -> str:
    if not TOKEN_FILE.exists():
        TOKEN_FILE.write_text(secrets.token_urlsafe(18))
        TOKEN_FILE.chmod(0o600)
    return TOKEN_FILE.read_text().strip()
KIND_NOTE = {
    "confident": "No change. Matches the website.",
    "fix_name": "Rename to the website name.",
    "fix_parent": "Re-parent under Bellhaven (no revenue or no AR, so direct re-parent is allowed).",
    "fix_parent_fix_name": "Re-parent under Bellhaven and rename.",
    "chow": "Billing SOP: revenue and AR both > 0. Old account keeps its parent; create the new account under Bellhaven and point chow_current_account at it.",
    "duplicate": "Mark as duplicate: duplicate_of_account = survivor, status Inactive. No delete.",
    "review_duplicate": "Same address as a Bellhaven record but under another operator. Decide: duplicate or wrong address. Flagged Needs Review.",
    "review_fuzzy": "Name and city match but the address differs. Decide whether it is the same facility. Flagged Needs Review.",
    "orphan": "Under Bellhaven but not on the website. Flagged Needs Review; do not inactivate on the matcher's word.",
    "no_account": "Website location with no CRM account. Create under Bellhaven.",
}


def esc(x) -> str:
    return html.escape("" if x is None else str(x))


def render(proposals: list[dict], decisions: dict, msg: str = "") -> str:
    pending = [p for p in proposals if p["kind"] != "confident" and decisions.get(p["key"], {}).get("decision") not in ("approved", "rejected")]
    decided = [p for p in proposals if p["kind"] != "confident" and decisions.get(p["key"], {}).get("decision") in ("approved", "rejected")]
    confident = sum(1 for p in proposals if p["kind"] == "confident")
    rows = []
    for p in pending:
        rows.append(card(p, None))
    for p in decided:
        rows.append(card(p, decisions[p["key"]]["decision"]))
    n_applied = sum(1 for d in decisions.values() if d.get("applied_at"))
    n_approved = sum(1 for d in decisions.values() if d.get("decision") == "approved" and not d.get("applied_at"))
    head = (f"<p>{len(pending)} pending, {len(decided)} decided, {confident} confident (no change, not listed). "
            f"Total proposals: {len(proposals)}. Approved and not yet applied: {n_approved}. Applied: {n_applied}.</p>"
            '<form method="post" action="/preview" style="display:inline"><button>Preview apply</button></form> '
            '<form method="post" action="/apply" style="display:inline" '
            'onsubmit="return confirm(\'Write approved changes to the CRM now?\')">'
            '<button>Apply approved</button></form>')
    out = ""
    if msg:
        out = f'<pre class="msg">{esc(msg)}</pre>'
    return PAGE.replace("{{BODY}}", head + out + "\n".join(rows))


def card(p: dict, state: str | None) -> str:
    e = p.get("evidence", {})
    ev_rows = []
    for k in ("website_name", "website_address", "website_url", "website_care", "crm_name", "crm_parent", "crm_billing",
              "crm_status", "lifetime_revenue", "outstanding_ar", "match_basis", "survivor_name", "survivor_account_id"):
        if k in e and e[k] not in (None, "", []):
            ev_rows.append(f"<tr><th>{esc(k)}</th><td>{esc(e[k])}</td></tr>")
    ch = "".join(f"<tr><th>{esc(k)}</th><td>{esc(v)}</td></tr>" for k, v in (p.get("changes") or {}).items())
    cr = ""
    if p.get("create"):
        cr = "<h4>Create</h4><table>" + "".join(f"<tr><th>{esc(k)}</th><td>{esc(v)}</td></tr>" for k, v in p["create"].items()) + "</table>"
    buttons = ""
    if state is None:
        buttons = (f'<form method="post" action="/decide"><input type="hidden" name="key" value="{esc(p["key"])}">'
                   f'<button name="decision" value="approved">Approve</button> '
                   f'<button name="decision" value="rejected">Reject</button></form>')
    else:
        buttons = f"<p><b>Decision: {esc(state)}</b></p>"
    return (f'<div class="card"><h3>{esc(p["kind"])} &middot; {esc(p.get("location") or "(orphan)")} '
            f'&middot; {esc(p.get("account_id") or "no account")}</h3>'
            f'<p class="what">{esc(KIND_NOTE.get(p["kind"], ""))}</p>'
            f'<p class="why">{esc(p.get("reason", ""))}</p>'
            f'<table>{"".join(ev_rows)}</table>'
            f'<h4>Proposed changes</h4><table>{ch or "<tr><td>none</td></tr>"}</table>{cr}{buttons}</div>')


PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Bellhaven review</title>
<style>
body{font-family:system-ui,sans-serif;max-width:960px;margin:24px auto;color:#222;padding:0 16px}
.card{border:1px solid #ccc;border-radius:6px;padding:12px 16px;margin:14px 0}
.card h3{margin:0 0 4px;font-size:16px}.what{font-weight:600;margin:4px 0}.why{color:#555;margin:4px 0}
table{border-collapse:collapse;width:100%;font-size:13px}th{text-align:left;width:200px;color:#666;padding:2px 8px 2px 0;vertical-align:top}
td{padding:2px 0}button{padding:6px 14px;margin-right:8px;font-size:14px}
.msg{background:#f4f4f0;padding:10px;white-space:pre-wrap;font-size:12px;max-height:320px;overflow:auto}
</style></head><body><h2>Bellhaven CRM proposals</h2>{{BODY}}</body></html>"""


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

    def _send(self, code: int, body: str, extra: dict | None = None) -> None:
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location: str, cookie: str | None = None) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    def do_GET(self):
        path, _, query = self.path.partition("?")
        qs = parse_qs(query)
        if not self._authorised(qs):
            self._send(403, "<p>Add ?t=TOKEN to the URL (token is in data/review_token on the host running the app).</p>")
            return
        if path not in ("/", "/index.html"):
            self._send(404, "<p>not found</p>")
            return
        cookie = f"{COOKIE}={get_token()}; Path=/; HttpOnly; SameSite=Strict"
        proposals = json.loads(PROPOSALS.read_text())
        msg = qs.get("msg", [""])[0]
        self._send(200, render(proposals, load_decisions(), msg), {"Set-Cookie": cookie})

    def do_POST(self):
        path, _, query = self.path.partition("?")
        qs = parse_qs(query)
        if not self._authorised(qs):
            self._send(403, "<p>forbidden</p>")
            return
        form = parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
        if path == "/decide":
            key = form.get("key", [""])[0]
            decision = form.get("decision", [""])[0]
            proposals = {p["key"] for p in json.loads(PROPOSALS.read_text())}
            if key not in proposals or decision not in ("approved", "rejected"):
                self._send(400, "<p>unknown proposal or decision</p>")
                return
            d = load_decisions()
            d[key] = {"decision": decision, "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                      **{k: v for k, v in d.get(key, {}).items() if k in ("applied_at", "result", "new_account_id")}}
            save_decisions(d)
            self._redirect("/")
            return
        if path in ("/preview", "/apply"):
            lines, counts = applier.run(dry=(path == "/preview"))
            summary = "\n".join(lines) or "nothing approved and unapplied"
            summary += "\n" + json.dumps(counts)
            self._redirect("/?msg=" + quote(summary))
            return
        self._send(404, "<p>not found</p>")


if __name__ == "__main__":
    print(f"review app on http://{HOST}:{PORT}/?t={get_token()}", flush=True)
    HTTPServer((HOST, PORT), Handler).serve_forever()
