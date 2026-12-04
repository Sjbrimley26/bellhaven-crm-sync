"""Shared helpers: CRM client, proposal keys, and the decision store.

Token comes from the BH_CRM_TOKEN env var, or from .env (gitignored).
Decision store: data/decisions.json, keyed by proposal key. A key is
account id (or location slug for creates) plus kind plus a hash of the
payload, so a changed proposal is shown to the reviewer again.
"""

from __future__ import annotations
import contextlib
import hashlib
import json
import os
import urllib.error
import urllib.request
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
API = "https://analyst-assessment-production.up.railway.app/api/v1"
DECISIONS = DATA / "decisions.json"
PROPOSALS = DATA / "proposals.json"
BELLHAVEN_PARENT_ID = "0015QAPLGS3FVYEEEM"


def token() -> str:
    t = os.environ.get("BH_CRM_TOKEN")
    if t:
        return t.strip()
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if line.startswith("BH_CRM_TOKEN="):
                return line.split("=", 1)[1].strip()
    raise RuntimeError("no BH_CRM_TOKEN in env or .env (copy .env.example to .env)")


def _call(method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method, headers={
        "Authorization": "Bearer " + token(),
        "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{method} {path} -> {e.code}: {e.read().decode()[:300]}")


def get_account(account_id: str) -> dict:
    return _call("GET", f"/accounts/{account_id}")


def patch_account(account_id: str, fields: dict) -> dict:
    return _call("PATCH", f"/accounts/{account_id}", fields)


def create_account(fields: dict) -> dict:
    return _call("POST", "/accounts", fields)


def all_accounts() -> list[dict]:
    rows, page = [], 1
    while True:
        d = _call("GET", f"/accounts?page={page}&page_size=50")
        rows += d["data"]
        if len(rows) >= d["total"] or not d["data"]:
            break
        page += 1
    return rows


def proposal_content(p: dict) -> dict:
    """What a decision is about: the field changes and the create payload.
    The note text is excluded so wording changes do not reopen decisions."""
    changes = {k: v for k, v in (p.get("changes") or {}).items() if k != "note"}
    return {"changes": changes, "create": p.get("create")}


def proposal_key(p: dict) -> str:
    payload = json.dumps(proposal_content(p), sort_keys=True)
    h = hashlib.sha1(payload.encode()).hexdigest()[:12]
    return f"{p.get('account_id') or p.get('location')}|{p['kind']}|{h}"


@contextlib.contextmanager
def store_lock():
    """Exclusive lock for decisions.json and proposals.json (UI, apply, matcher).
    Uses fcntl where available; on other systems it is a no-op."""
    with open(DATA / ".store.lock", "a+") as fh:
        if fcntl:
            fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl:
                fcntl.flock(fh, fcntl.LOCK_UN)


def write_json_atomic(path: Path, obj) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, sort_keys=True))
    tmp.replace(path)


def load_decisions() -> dict:
    return json.loads(DECISIONS.read_text()) if DECISIONS.exists() else {}


def save_decisions(d: dict) -> None:
    tmp = DECISIONS.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=2, sort_keys=True))
    tmp.replace(DECISIONS)
