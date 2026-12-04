#!/usr/bin/env python3
"""Apply approved proposals to the CRM. Only approved items are written.

Usage:
  python3 apply.py --dry-run     print the plan for approved items, no writes
  python3 apply.py               apply approved items that have not been applied

Idempotent: an item with applied_at set is skipped. A created account's id is
stored before its pointer is written, so a crash between the two steps does not
create a second account. Each write is verified by re-reading the record.
"""

from __future__ import annotations
import datetime as dt
import json
import sys

from bh_common import (PROPOSALS, create_account, get_account, load_decisions,
                       patch_account, save_decisions)


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def check_fields(acct: dict, fields: dict) -> list[str]:
    return [f"{k}: want {v!r} got {acct.get(k)!r}" for k, v in fields.items() if acct.get(k) != v]


def apply_one(p: dict, dec: dict, dry: bool) -> str:
    kind = p["kind"]
    if kind == "chow":
        if dry:
            return "would create new account, then set chow_current_account on " + p["account_id"]
        new_id = dec.get("new_account_id")
        if not new_id:
            created = create_account(p["create"])
            new_id = created.get("account_id") or created.get("id")
            if not new_id:
                raise RuntimeError(f"create returned no id: {created}")
            dec["new_account_id"] = new_id
            save_decisions(ALL)  # persist before the pointer write
        patch_account(p["account_id"], {"chow_current_account": new_id})
        bad = check_fields(get_account(p["account_id"]), {"chow_current_account": new_id})
        if bad:
            raise RuntimeError("verify failed: " + "; ".join(bad))
        return f"created {new_id}; chow pointer set on {p['account_id']}"

    if kind == "no_account":
        if dry:
            return "would create " + p["create"]["name"]
        if dec.get("new_account_id"):
            return f"already created {dec['new_account_id']}"
        created = create_account(p["create"])
        new_id = created.get("account_id") or created.get("id")
        if not new_id:
            raise RuntimeError(f"create returned no id: {created}")
        dec["new_account_id"] = new_id
        save_decisions(ALL)
        bad = check_fields(get_account(new_id), {k: v for k, v in p["create"].items() if k in ("name", "parent_id", "status")})
        if bad:
            raise RuntimeError("verify failed: " + "; ".join(bad))
        return f"created {new_id}"

    fields = p.get("changes") or {}
    if any(isinstance(v, str) and v.startswith("PENDING") for v in fields.values()):
        raise RuntimeError("placeholder value in changes; refusing to write")
    if not fields:
        return "no field changes"
    if dry:
        return f"would PATCH {p['account_id']} {json.dumps(fields)}"
    patch_account(p["account_id"], fields)
    bad = check_fields(get_account(p["account_id"]), fields)
    if bad:
        raise RuntimeError("verify failed: " + "; ".join(bad))
    return f"patched {p['account_id']}: " + ", ".join(fields)


def run(dry: bool) -> tuple[list[str], dict]:
    """Apply approved items (or plan them when dry). Returns (log lines, counts)."""
    global ALL
    proposals = {p["key"]: p for p in json.loads(PROPOSALS.read_text())}
    ALL = load_decisions()
    lines: list[str] = []
    counts = {"applied": 0, "failed": 0, "skipped": 0, "planned": 0}
    for key, dec in list(ALL.items()):
        if dec.get("decision") != "approved":
            continue
        if dec.get("applied_at"):
            counts["skipped"] += 1
            continue
        p = proposals.get(key)
        if p is None:
            dec["result"] = "stale: proposal no longer produced; re-review"
            counts["skipped"] += 1
            continue
        where = p["location"] or p["account_id"]
        try:
            msg = apply_one(p, dec, dry)
            if dry:
                lines.append(f"[plan] {where} ({p['kind']}): {msg}")
                counts["planned"] += 1
                continue
            dec["applied_at"] = now()
            dec["result"] = msg
            counts["applied"] += 1
            lines.append(f"ok   {where}: {msg}")
        except Exception as exc:  # keep going; record the failure
            dec["result"] = f"error: {exc}"
            counts["failed"] += 1
            lines.append(f"ERR  {where}: {exc}")
        if not dry:
            save_decisions(ALL)
    return lines, counts


def main() -> None:
    dry = "--dry-run" in sys.argv
    lines, counts = run(dry)
    print("\n".join(lines))
    print(counts)


if __name__ == "__main__":
    main()
