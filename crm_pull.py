from __future__ import annotations

"""Pull every CRM account into data/crm_accounts.json. Read only."""
import json

from bh_common import DATA, all_accounts

rows = sorted(all_accounts(), key=lambda r: r["account_id"])  # stable order
ids = [r["account_id"] for r in rows]
assert len(ids) == len(set(ids)), "duplicate account ids in CRM pull"
tmp = DATA / "crm_accounts.json.tmp"
tmp.write_text(json.dumps(rows, indent=2, sort_keys=True))
tmp.replace(DATA / "crm_accounts.json")
print(f"pulled {len(rows)} CRM accounts")
