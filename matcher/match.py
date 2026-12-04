#!/usr/bin/env python3
"""Match scraped Bellhaven locations to CRM accounts and classify each.

Input:  data/locations.json (scraper output), data/crm_accounts.json (CRM pull)
Output: data/proposals.json, one entry per proposal, plus a reconciliation of
        data/decisions.json so that decisions survive re-runs.

No CRM writes happen here. Every proposal carries its evidence.

Kinds:
  confident        street+zip match; parent, name, phone and care type all match
  fix_name         name differs (exact comparison with the website)
  fix_parent       under the wrong parent (direct move; billing rule checked at apply)
  fix_name_parent  both name and parent differ
  fix_contact      phone or care type differs from the website
  chow             under the wrong parent and revenue AND AR > 0 (billing rule)
  duplicate        second account at the same address, same operator or none
  review_duplicate second account at the same address under another operator
  review_fuzzy     name and city match, address differs
  no_account       no CRM account at this location
  orphan           Bellhaven-parented active account with no website location

Retired accounts (already a duplicate or a CHOW target) are never matched again,
so a re-run cannot re-propose work that has been applied.

Reconciliation: a decision is kept only if its proposal is unchanged. A decision
whose proposal changed, or that was recorded before snapshots existed, moves to
data/superseded.json and the item returns to review.
"""
from __future__ import annotations

import collections
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from bh_common import (BELLHAVEN_PARENT_ID, DATA, PROPOSALS, load_decisions,  # noqa: E402
                       proposal_content, proposal_key, save_decisions, store_lock,
                       write_json_atomic)

ABBR = {
    "st": "street", "street": "street", "ave": "avenue", "avenue": "avenue",
    "rd": "road", "road": "road", "dr": "drive", "drive": "drive",
    "ln": "lane", "lane": "lane", "blvd": "boulevard", "boulevard": "boulevard",
    "w": "west", "e": "east", "n": "north", "s": "south",
    "nw": "northwest", "ne": "northeast", "sw": "southwest", "se": "southeast",
    "pike": "pike",
}
# Generic words ignored when scoring name similarity. Place words (union,
# square, willow, creek, sycamore, ridge) are NOT here: they distinguish sites.
NAME_STOP = {"bellhaven", "of", "at", "the", "and", "senior", "living", "parent",
             "account", "care", "center", "centre", "healthcare", "health",
             "rehab", "rehabilitation", "nursing", "court", "manor", "home",
             "retirement", "commons", "terrace", "woods", "shores", "gardens",
             "meadows", "crossings", "arbors", "&", "("}


PHONE_REASON = ("Phone differs from the website, and the data cannot show which number is correct. "
                "Nothing is written automatically. Accepting records the follow-up with no CRM change; "
                "Reject to keep the CRM number, use the website's, or enter a verified one.")


def norm_street(s: str) -> str:
    toks = re.sub(r"[^a-z0-9 ]", " ", (s or "").lower()).split()
    return " ".join(ABBR.get(t, t) for t in toks)


def norm_zip(z: str) -> str:
    return (z or "").strip()[:5]


def name_tokens(s: str) -> set[str]:
    toks = re.sub(r"[^a-z0-9 ]", " ", (s or "").lower()).split()
    return {t for t in toks if t not in NAME_STOP}


def digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")


# CRM and website use different names for the same service. Confirmed by the
# client: Memory Care and Memory Support are equivalent. Skilled Nursing is NOT
# treated as equal to Short-Term Rehabilitation & Nursing (it may not include rehab).
CARE_SYNONYMS = {"memory care": "memory support"}


def care_set(s) -> set[str]:
    if isinstance(s, list):
        s = ", ".join(s)
    items = {x.strip().lower() for x in re.split(r"[,;/]", s or "") if x.strip()}
    return {CARE_SYNONYMS.get(x, x) for x in items}


def retired(a: dict) -> bool:
    return bool(a.get("chow_current_account") or a.get("duplicate_of_account"))


def crm_street(acct: dict) -> str:
    return norm_street(acct.get("billing_street", ""))


def differs(acct: dict, desired: dict) -> dict:
    """Only the fields whose CRM value would actually change."""
    return {k: v for k, v in desired.items() if str(acct.get(k) or "") != str(v or "")}


def parse_address(addr: str) -> dict:
    m = re.match(r"^(.+?),\s*(.+?)\s+([A-Z]{2})\s+(\d{5})", addr or "")
    if not m:
        return {}
    return {"billing_street": m[1], "billing_city": m[2], "billing_state": m[3], "billing_zip": m[4]}


def create_payload(loc: dict) -> dict:
    return {"name": loc["name"], "parent_id": BELLHAVEN_PARENT_ID, "status": "Active",
            "billing_street": loc["street"], "billing_city": loc["city"],
            "billing_state": loc["state"], "billing_zip": loc["zip"],
            "care_type": ", ".join(loc["care_offerings"]), "phone": loc["phone"]}


def build_proposals(locs: list[dict], crm: list[dict]) -> list[dict]:
    live = [a for a in crm if not retired(a)]
    by_addr: dict[tuple, list[dict]] = {}
    for a in live:
        by_addr.setdefault((crm_street(a), norm_zip(a["billing_zip"])), []).append(a)

    used: set[str] = set()
    proposals: list[dict] = []
    for loc in locs:
        key = (norm_street(loc["street"]), norm_zip(loc["zip"]))
        cands = [a for a in by_addr.get(key, []) if a["account_id"] not in used]
        evidence = {"website_url": loc["url"], "website_name": loc["name"],
                    "website_address": f'{loc["street"]}, {loc["city"]} {loc["state"]} {loc["zip"]}',
                    "website_care": loc["care_offerings"], "website_phone": loc["phone"]}
        if not cands:
            pool = [a for a in live if a["account_id"] not in used
                    and (a["billing_city"] or "").lower() == loc["city"].lower()
                    and (a["billing_state"] or "") == loc["state"]]
            want = name_tokens(loc["name"])
            scored = []
            for a in pool:
                have = name_tokens(a["name"])
                if want and have:
                    scored.append((len(want & have) / len(want | have), a))
            scored.sort(key=lambda x: -x[0])
            if scored and scored[0][0] >= 0.5:
                cands = [scored[0][1]]
                evidence["match_basis"] = f"city+name similarity {scored[0][0]:.2f}, address differs"
                evidence["fuzzy"] = True
            else:
                proposals.append({"kind": "no_account", "location": loc["slug"], "account_id": None,
                                  "evidence": evidence, "changes": {}, "create": create_payload(loc),
                                  "reason": "No CRM account at this address and no close name match in the same city."})
                continue
        else:
            evidence["match_basis"] = "exact street + zip"

        # Survivor: exact website name, then Bellhaven parent, then unparented, then lowest id.
        cands.sort(key=lambda a: (a["name"].strip() != loc["name"].strip(),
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
            dup_changes = differs(extra, {"duplicate_of_account": acct["account_id"], "status": "Inactive"})
            if extra["parent_id"] in ("", BELLHAVEN_PARENT_ID):
                proposals.append({"kind": "duplicate", "location": loc["slug"], "account_id": extra["account_id"],
                                  "evidence": ev, "changes": dup_changes,
                                  "reason": "Second CRM account at the same address as the surviving account. Accepting marks it a duplicate and Inactive; nothing is deleted."})
            else:
                proposals.append({"kind": "review_duplicate", "location": loc["slug"], "account_id": extra["account_id"],
                                  "evidence": ev, "changes": dup_changes,
                                  "reason": (f'Same address as {acct["name"]} ({acct["account_id"]}), which is a Bellhaven record. '
                                             "This one sits under another operator. Accepting marks it a duplicate and Inactive. "
                                             "Reject if it is a separate facility or the address is wrong.")})

        if evidence.get("fuzzy"):
            desired = {"status": "Active", **parse_address(evidence["website_address"])}
            if acct["name"].strip() != loc["name"].strip():
                desired["name"] = loc["name"]
            proposals.append({"kind": "review_fuzzy", "location": loc["slug"], "account_id": acct["account_id"],
                              "evidence": {**evidence, "crm_name": acct["name"], "crm_parent": acct["parent_name"],
                                           "crm_billing": f'{acct["billing_street"]}, {acct["billing_city"]} {acct["billing_state"]} {acct["billing_zip"]}'},
                              "changes": differs(acct, desired),
                              "reason": ("Name and city match, but the CRM address differs from the website. "
                                         "Accepting sets the CRM name and billing address to the website's and keeps it Active. "
                                         "Reject if it is a different facility.")})
            continue

        # Matched on address: compare parent, name, phone and care type.
        # Phone differences are never written automatically: which number is right
        # cannot be determined from the data, so they go to a human (phone_followup).
        contact: dict = {}
        phone_differs = digits(acct.get("phone")) != digits(loc["phone"])
        if care_set(acct.get("care_type")) != care_set(loc["care_offerings"]):
            contact["care_type"] = ", ".join(loc["care_offerings"])
        name_diff = acct["name"].strip() != loc["name"].strip()
        parent_diff = acct["parent_id"] != BELLHAVEN_PARENT_ID
        rev = acct["lifetime_revenue"] or 0
        ar = acct["outstanding_ar"] or 0
        create = None
        changes: dict = {}
        if parent_diff and rev > 0 and ar > 0:
            kind = "chow"
            changes = {"chow_current_account": "PENDING_NEW_ACCOUNT_ID"}
            create = create_payload(loc)
        else:
            if name_diff:
                changes["name"] = loc["name"]
            if parent_diff:
                changes["parent_id"] = BELLHAVEN_PARENT_ID
            changes.update(contact)
            if parent_diff and name_diff:
                kind = "fix_name_parent"
            elif parent_diff:
                kind = "fix_parent"
            elif name_diff:
                kind = "fix_name"
            elif contact:
                kind = "fix_contact"
            elif phone_differs:
                kind = "phone_followup"
            else:
                kind = "confident"

        evidence.update({"crm_name": acct["name"], "crm_parent": acct["parent_name"],
                         "crm_status": acct["status"], "lifetime_revenue": acct["lifetime_revenue"],
                         "outstanding_ar": acct["outstanding_ar"], "crm_phone": acct.get("phone"),
                         "crm_care_type": acct.get("care_type")})
        if kind == "confident":
            reason = ("Confident: street and zip match the CRM billing address exactly; the parent is the Bellhaven parent; "
                      "the name matches the website name exactly; phone and care type match the website. No changes proposed.")
        else:
            diffs = [x for x, on in [("name", name_diff), ("parent", parent_diff),
                                     ("care type", "care_type" in contact)] if on]
            reason = "Matched on address (street and zip). Differences: " + ", ".join(diffs) + "."
            if kind == "phone_followup":
                reason = PHONE_REASON
            if kind == "chow":
                reason = ("Matched on address, but the account is under another parent with revenue and AR both above zero, "
                          "so the billing rule applies: create a new account under Bellhaven and point this one at it.")
        if phone_differs and kind not in ("chow", "phone_followup"):
            reason += " The phone also differs from the website; it is a separate follow-up item."
        proposals.append({"kind": kind, "location": loc["slug"], "account_id": acct["account_id"],
                          "evidence": evidence, "changes": changes, "create": create, "reason": reason})
        if phone_differs and kind not in ("chow", "phone_followup"):
            proposals.append({"kind": "phone_followup", "location": loc["slug"], "account_id": acct["account_id"],
                              "evidence": dict(evidence), "changes": {}, "create": None, "reason": PHONE_REASON})

    # Orphans: Bellhaven-parented, active, with no website location.
    for a in crm:
        if a["parent_id"] == BELLHAVEN_PARENT_ID and a["account_id"] not in used and a["status"] == "Active" and not retired(a):
            proposals.append({"kind": "orphan", "location": None, "account_id": a["account_id"],
                              "evidence": {"crm_name": a["name"],
                                           "crm_billing": f'{a["billing_street"]}, {a["billing_city"]} {a["billing_state"]} {a["billing_zip"]}',
                                           "lifetime_revenue": a["lifetime_revenue"], "outstanding_ar": a["outstanding_ar"]},
                              "changes": {"status": "Needs Review",
                                          "note": "Under the Bellhaven parent but not on the Bellhaven website. Confirm closure or move."},
                              "reason": "Under the Bellhaven parent but not on the website. Accepting only flags it Needs Review; close or move through Reject."})
    return proposals


def reconcile(proposals: list[dict]) -> dict:
    """Keep decisions whose proposal is unchanged; move the rest aside."""
    keys = {p["key"]: p for p in proposals}
    by_ident: dict[tuple, list[dict]] = {}
    for p in proposals:
        by_ident.setdefault((p.get("account_id") or p.get("location"), p["kind"]), []).append(p)
    dec = load_decisions()
    kept: dict = {}
    moved: list[dict] = []
    for key, rec in dec.items():
        if key in keys or rec.get("applied_at"):
            kept[key] = rec
            continue
        ident, kind = key.split("|")[0], key.split("|")[1]
        cands = by_ident.get((ident, kind), [])
        snap = rec.get("decided_on")
        if len(cands) == 1 and snap is not None and snap == proposal_content(cands[0]):
            kept[cands[0]["key"]] = rec  # same substance, new key (e.g. the key scheme changed)
            continue
        if snap is None:
            why = "decided before proposal snapshots were recorded; re-decide"
        elif not cands:
            why = "no longer proposed"
        else:
            why = "proposal changed since the decision; re-decide"
        moved.append({"old_key": key, "reason": why, "decision": rec})
    if moved:
        sup_path = DATA / "superseded.json"
        old = json.loads(sup_path.read_text()) if sup_path.exists() else []
        write_json_atomic(sup_path, old + moved)
    save_decisions(kept)
    return {"kept": len(kept), "moved_aside": len(moved), "moved": moved}


def main() -> None:
    locs = sorted(json.loads((DATA / "locations.json").read_text()), key=lambda l: l["slug"])
    crm = sorted(json.loads((DATA / "crm_accounts.json").read_text()), key=lambda a: a["account_id"])
    proposals = build_proposals(locs, crm)
    for p in proposals:
        p["key"] = proposal_key(p)
    keys = [p["key"] for p in proposals]
    assert len(keys) == len(set(keys)), "duplicate proposal keys"
    proposals.sort(key=lambda p: (p["kind"], p.get("location") or "", p.get("account_id") or ""))
    with store_lock():
        write_json_atomic(PROPOSALS, proposals)
        rec = reconcile(proposals)
    print("proposals:", len(proposals))
    print(collections.Counter(p["kind"] for p in proposals))
    print(f'decisions kept: {rec["kept"]}, moved aside for re-review: {rec["moved_aside"]}')
    for m in rec["moved"]:
        print("  moved:", m["old_key"][:48], "-", m["reason"])


if __name__ == "__main__":
    main()
