#!/usr/bin/env python3
"""Match scraped Bellhaven locations to CRM accounts and classify each.

Input:  data/locations.json (scraper output), data/crm_accounts.json (CRM dump)
Output: data/proposals.json, one entry per location plus one per orphan account.

No CRM writes happen here. Every proposal carries its evidence.
Classifications:
  confident        exact address match, correct parent, name matches
  fix_parent       matched account is under the wrong parent (or none)
  fix_name         matched account has an outdated name
  fix_name_parent  both
  duplicate        second account at the same address as a surviving match
  no_account       no CRM account at this location
  orphan           Bellhaven-parented CRM account with no website location
"""

from __future__ import annotations
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
BELLHAVEN_PARENT_ID = "0015QAPLGS3FVYEEEM"

ABBR = {
    "st": "street", "street": "street", "ave": "avenue", "avenue": "avenue",
    "rd": "road", "road": "road", "dr": "drive", "drive": "drive",
    "ln": "lane", "lane": "lane", "blvd": "boulevard", "boulevard": "boulevard",
    "w": "west", "e": "east", "n": "north", "s": "south",
    "nw": "northwest", "ne": "northeast", "sw": "southwest", "se": "southeast",
    "pike": "pike",
}
NAME_STOP = {"bellhaven", "of", "at", "the", "and", "senior", "living", "parent",
             "account", "care", "center", "centre", "healthcare", "health",
             "rehab", "rehabilitation", "nursing", "court", "manor", "home",
             "retirement", "commons", "terrace", "woods", "shores", "gardens",
             "meadows", "crossings", "arbors", "willow", "creek", "sycamore",
             "ridge", "union", "square", "&", "("}


def norm_street(s: str) -> str:
    toks = re.sub(r"[^a-z0-9 ]", " ", (s or "").lower()).split()
    return " ".join(ABBR.get(t, t) for t in toks)


def norm_zip(z: str) -> str:
    return (z or "").strip()[:5]


def name_tokens(s: str) -> set[str]:
    toks = re.sub(r"[^a-z0-9 ]", " ", (s or "").lower()).split()
    return {t for t in toks if t not in NAME_STOP}


def name_core(s: str) -> str:
    """Name with the generic words stripped, for exact-ish comparison."""
    return " ".join(sorted(name_tokens(s)))


def full_name(s: str) -> str:
    """Name normalized for comparison: case, punctuation, 'the', and the
    usual abbreviations (centre/center, rehab, health care, &/and)."""
    t = (s or "").lower().replace("&", " and ").replace("centre", "center")
    t = re.sub(r"[^a-z0-9 ]", " ", t)
    t = re.sub(r"\bhealth care\b", "healthcare", t)
    t = re.sub(r"\brehab\b", "rehabilitation", t)
    toks = [x for x in t.split() if x not in ("the", "and")]
    return " ".join(toks)


def loc_name(loc: dict) -> str:
    return loc["name"] or ""


def crm_street(acct: dict) -> str:
    return norm_street(acct.get("billing_street", ""))


def main() -> None:
    locs = json.loads((DATA / "locations.json").read_text())
    crm = json.loads((DATA / "crm_accounts.json").read_text())
    by_addr: dict[tuple, list[dict]] = {}
    for a in crm:
        key = (crm_street(a), norm_zip(a["billing_zip"]))
        by_addr.setdefault(key, []).append(a)

    used: set[str] = set()
    proposals = []

    for loc in locs:
        key = (norm_street(loc["street"]), norm_zip(loc["zip"]))
        cands = [a for a in by_addr.get(key, []) if a["account_id"] not in used]
        evidence = {"website_url": loc["url"], "website_name": loc["name"],
                    "website_address": f'{loc["street"]}, {loc["city"]} {loc["state"]} {loc["zip"]}',
                    "website_care": loc["care_offerings"]}
        if not cands:
            # Fallback: same city+state and a strong name match (catches renames
            # where the address changed or was entered differently).
            pool = [a for a in crm if a["account_id"] not in used
                    and (a["billing_city"] or "").lower() == loc["city"].lower()
                    and (a["billing_state"] or "") == loc["state"]]
            want = name_tokens(loc["name"])
            scored = []
            for a in pool:
                have = name_tokens(a["name"])
                if want and have:
                    j = len(want & have) / len(want | have)
                    scored.append((j, a))
            scored.sort(key=lambda x: -x[0])
            if scored and scored[0][0] >= 0.5:
                cands = [scored[0][1]]
                evidence["match_basis"] = f"city+name fuzzy {scored[0][0]:.2f}, address differs"
                evidence["fuzzy"] = True
            else:
                proposals.append({"kind": "no_account", "location": loc["slug"],
                                  "account_id": None, "evidence": evidence,
                                  "changes": {}, "create": {"name": loc["name"], "parent_id": BELLHAVEN_PARENT_ID, "status": "Active",
                                                            "billing_street": loc["street"], "billing_city": loc["city"],
                                                            "billing_state": loc["state"], "billing_zip": loc["zip"],
                                                            "care_type": ", ".join(loc["care_offerings"]), "phone": loc["phone"]},
                                  "reason": "No CRM account at this address; no close city+name match."})
                continue
        else:
            evidence["match_basis"] = "exact street + zip"

        # Survivor: exact website name first, then Bellhaven parent, then
        # an unparented record, then lowest id (deterministic).
        cands.sort(key=lambda a: (full_name(a["name"]) != full_name(loc["name"]),
                                  a["parent_id"] != BELLHAVEN_PARENT_ID,
                                  a["parent_id"] != "",
                                  a["account_id"]))
        acct = cands[0]
        used.add(acct["account_id"])
        for extra in cands[1:]:
            used.add(extra["account_id"])
            ev = {**evidence, "crm_name": extra["name"], "crm_parent": extra["parent_name"],
                  "crm_billing": f'{extra["billing_street"]}, {extra["billing_city"]} {extra["billing_state"]} {extra["billing_zip"]}',
                  "survivor_account_id": acct["account_id"], "survivor_name": acct["name"]}
            # Same operator (or none) at the same address: a plain duplicate.
            # A different operator's record at the same address could be a
            # real duplicate or a wrong address; a person decides (no auto-write).
            if extra["parent_id"] in ("", BELLHAVEN_PARENT_ID):
                proposals.append({"kind": "duplicate", "location": loc["slug"],
                                  "account_id": extra["account_id"], "evidence": ev,
                                  "changes": {"duplicate_of_account": acct["account_id"], "status": "Inactive"},
                                  "reason": "Second CRM account at the same address as the surviving account."})
            else:
                proposals.append({"kind": "review_duplicate", "location": loc["slug"],
                                  "account_id": extra["account_id"], "evidence": ev,
                                  "changes": {"status": "Needs Review",
                                              "note": f"Same address as {acct['name']} ({acct['account_id']}), which is under a different operator. Duplicate or wrong address? Reviewer to decide."},
                                  "reason": "Same address as a Bellhaven record, but the parent is another operator. Needs a human decision."})

        if evidence.get("fuzzy"):
            proposals.append({"kind": "review_fuzzy", "location": loc["slug"], "account_id": acct["account_id"],
                              "evidence": {**evidence, "crm_name": acct["name"], "crm_parent": acct["parent_name"]},
                              "changes": {"status": "Needs Review",
                                          "note": f"Possible match to website location {loc['name']} ({loc['street']}, {loc['city']}); address differs in CRM. Confirm."},
                              "reason": "Name and city match but address differs; a person must confirm."})
            continue

        kinds = []
        changes: dict = {}
        create = None
        if acct["parent_id"] != BELLHAVEN_PARENT_ID:
            kinds.append("fix_parent")
        if full_name(acct["name"]) != full_name(loc["name"]):
            kinds.append("fix_name")
            changes["name"] = loc["name"]
        if "fix_parent" in kinds:
            if (acct["lifetime_revenue"] or 0) > 0 and (acct["outstanding_ar"] or 0) > 0:
                kinds = [k for k in kinds if k != "fix_parent"] + ["chow"]
                changes["chow_current_account"] = "PENDING_NEW_ACCOUNT_ID"
                create = {"name": loc["name"], "parent_id": BELLHAVEN_PARENT_ID, "status": "Active",
                          "billing_street": loc["street"], "billing_city": loc["city"],
                          "billing_state": loc["state"], "billing_zip": loc["zip"],
                          "care_type": ", ".join(loc["care_offerings"]), "phone": loc["phone"]}
            else:
                changes["parent_id"] = BELLHAVEN_PARENT_ID
        if kinds:
            kind = "_".join(kinds) if len(kinds) == 2 else kinds[0]
            if kinds == ["fix_name", "fix_parent"]:
                kind = "fix_name_parent"
        else:
            kind = "confident"
        proposals.append({"kind": kind, "location": loc["slug"], "account_id": acct["account_id"],
                          "evidence": {**evidence, "crm_name": acct["name"], "crm_parent": acct["parent_name"],
                                       "crm_status": acct["status"], "lifetime_revenue": acct["lifetime_revenue"],
                                       "outstanding_ar": acct["outstanding_ar"]},
                          "changes": changes, "create": create,
                          "reason": (
                              "Confident: street and zip match the CRM billing address exactly ("
                              + (evidence.get("match_basis") or "address")
                              + "); parent is already the Bellhaven parent; name matches the website name after normalising case, punctuation, and abbreviations; no field differences found."
                              if kind == "confident" else "Matched on address; field differences found.")})

    # Orphans: Bellhaven-parented accounts with no matched location.
    for a in crm:
        if a["parent_id"] == BELLHAVEN_PARENT_ID and a["account_id"] not in used and a["status"] == "Active":
            proposals.append({"kind": "orphan", "location": None, "account_id": a["account_id"],
                              "evidence": {"crm_name": a["name"], "crm_billing": f'{a["billing_street"]}, {a["billing_city"]} {a["billing_state"]} {a["billing_zip"]}',
                                           "lifetime_revenue": a["lifetime_revenue"], "outstanding_ar": a["outstanding_ar"]},
                              "changes": {"status": "Needs Review", "note": "Under Bellhaven parent but not on the Bellhaven website (checked 2026-12-04). Confirm closure or move."},
                              "reason": "Under Bellhaven parent but not on the website."})

    import sys
    sys.path.insert(0, str(ROOT))
    from bh_common import proposal_key
    for p in proposals:
        p["key"] = proposal_key(p)
    keys = [p["key"] for p in proposals]
    assert len(keys) == len(set(keys)), "duplicate proposal keys"
    (DATA / "proposals.json").write_text(json.dumps(proposals, indent=2))
    import collections
    print("proposals:", len(proposals))
    print(collections.Counter(p["kind"] for p in proposals))


if __name__ == "__main__":
    main()
