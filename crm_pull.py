from __future__ import annotations

"""Pull every CRM account into data/crm_accounts.json. Read only."""
import json

from bh_common import DATA, all_accounts

rows = all_accounts()
ids = [r["account_id"] for r in rows]
assert len(ids) == len(set(ids)), "duplicate account ids in CRM pull"
(DATA / "crm_accounts.json").write_text(json.dumps(rows, indent=2))
print(f"pulled {len(rows)} CRM accounts")
