from __future__ import annotations

"""Apply approved proposals to the CRM. Only approved items are written.

CLI:  python3 apply.py --dry-run   (plan, no writes)
      python3 apply.py             (apply approved, not yet applied)
The review UI calls run() too, so both paths behave the same.

Idempotent: applied items are skipped. A created account's id is stored before
its pointer is written. Each write is verified by re-reading the record.
"""
import datetime as dt
import json
import sys

from bh_common import (PROPOSALS, create_account, get_account, load_decisions,
                       patch_account, save_decisions)
from resolutions import resolve
from bh_common import store_lock

ALL: dict = {}


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def label_of(p: dict) -> str:
    ev = p.get("evidence") or {}
    return ev.get("website_name") or ev.get("crm_name") or p.get("account_id") or "?"


def _verify(account_id: str, fields: dict) -> None:
    acct = get_account(account_id)
    bad = [f"{k}: want {v!r} got {acct.get(k)!r}" for k, v in fields.items() if acct.get(k) != v]
    if bad:
        raise RuntimeError("verify failed: " + "; ".join(bad))


def apply_one(p: dict, dec: dict, dry: bool) -> tuple[str, list[dict]]:
    kind = p["kind"]
    if kind == "chow":
        old = get_account(p["account_id"]).get("chow_current_account")
        rows = [{"field": "CHOW pointer", "old": old or "(none)",
                 "new": dec.get("new_account_id") or "new account (created on apply)"}]
        if dry:
            return "create new account under Bellhaven; point old account at it", rows
        new_id = dec.get("new_account_id")
        if not new_id:
            created = create_account(p["create"])
            new_id = created.get("account_id") or created.get("id")
            if not new_id:
                raise RuntimeError(f"create returned no id: {created}")
            dec["new_account_id"] = new_id
            save_decisions(ALL)  # persist before the pointer write
        patch_account(p["account_id"], {"chow_current_account": new_id})
        _verify(p["account_id"], {"chow_current_account": new_id})
        return f"created {new_id}; CHOW pointer set", rows

    if kind == "no_account":
        rows = [{"field": k, "old": "(no account)", "new": v} for k, v in p["create"].items()]
        if dry:
            return "create account", rows
        if dec.get("new_account_id"):
            return f"already created {dec['new_account_id']}", rows
        created = create_account(p["create"])
        new_id = created.get("account_id") or created.get("id")
        if not new_id:
            raise RuntimeError(f"create returned no id: {created}")
        dec["new_account_id"] = new_id
        save_decisions(ALL)
        _verify(new_id, {k: v for k, v in p["create"].items() if k in ("name", "parent_id", "status")})
        return f"created {new_id}", rows

    fields = p.get("changes") or {}
    if any(isinstance(v, str) and v.startswith("PENDING") for v in fields.values()):
        raise RuntimeError("placeholder value in changes; refusing to write")
    if not fields:
        if p["kind"] == "resolved":
            return "recorded, no CRM change: " + p.get("resolution_label", ""), []
        return "no field changes", []
    acct = get_account(p["account_id"])  # live read: the billing rule uses current figures
    fields = {k: v for k, v in fields.items() if str(acct.get(k) or "") != str(v or "")}  # drop no-ops
    if "parent_id" in fields and fields["parent_id"] != acct.get("parent_id"):
        if (acct.get("lifetime_revenue") or 0) > 0 and (acct.get("outstanding_ar") or 0) > 0:
            raise RuntimeError("billing rule: revenue and AR are both above zero, so this account "
                               "cannot be re-parented. Close it, keep it, or create a new account and point this one at it.")
    rows = [{"field": k, "old": acct.get(k), "new": v} for k, v in fields.items()]
    if dry:
        return "update fields", rows
    patch_account(p["account_id"], fields)
    _verify(p["account_id"], fields)
    return "updated", rows


def run(dry: bool) -> tuple[list[dict], dict]:
    """Plan (dry) or apply approved items. Holds the store lock for the whole run."""
    with store_lock():
        return _run(dry)


def _run(dry: bool) -> tuple[list[dict], dict]:
    global ALL
    proposals = {p["key"]: p for p in json.loads(PROPOSALS.read_text())}
    ALL = load_decisions()
    results: list[dict] = []
    counts = {"applied": 0, "failed": 0, "skipped": 0, "planned": 0}
    for key, dec in list(ALL.items()):
        if dec.get("decision") not in ("approved", "rejected"):
            continue
        if dec.get("decision") == "rejected" and not dec.get("resolution"):
            counts["skipped"] += 1  # needs a correction in the review UI first
            continue
        if dec.get("applied_at"):
            counts["skipped"] += 1
            continue
        p = proposals.get(key)
        if p is not None and p["kind"] == "confident":
            # confident matches are not shown for review; ignore any old decision on them
            counts["skipped"] += 1
            continue
        if p is None:
            dec["result"] = "stale: proposal no longer produced; re-review"
            counts["skipped"] += 1
            continue
        item = label_of(p)
        try:
            p = resolve(p, dec)
            msg, rows = apply_one(p, dec, dry)
            if dry:
                results.append({"item": item, "kind": p["kind"], "status": "planned", "msg": msg, "rows": rows})
                counts["planned"] += 1
                continue
            dec["applied_at"] = now()
            dec["result"] = msg
            counts["applied"] += 1
            results.append({"item": item, "kind": p["kind"], "status": "updated", "msg": msg, "rows": rows})
        except Exception as exc:  # keep going; record the failure
            dec["result"] = f"error: {exc}"
            counts["failed"] += 1
            results.append({"item": item, "kind": p["kind"], "status": "error", "msg": str(exc), "rows": []})
        if not dry:
            save_decisions(ALL)
    return results, counts


def main() -> None:
    results, counts = run("--dry-run" in sys.argv)
    for r in results:
        print(f"{r['status']:8} {r['item']} ({r['kind']}): {r['msg']}")
        for row in r["rows"]:
            print(f"           {row['field']}: {row['old']} -> {row['new']}")
    print(counts)


if __name__ == "__main__":
    main()
