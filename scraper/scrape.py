#!/usr/bin/env python3
"""Scrape every Bellhaven community from the public website.

Walks /communities?page=N until a page yields no new detail links, then
fetches each /communities/<slug> detail page. Writes data/locations.json.
Read-only: no CRM calls.
"""

from __future__ import annotations
import html
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

BASE = "https://analyst-assessment-production.up.railway.app"
OUT = Path(__file__).resolve().parent.parent / "data" / "locations.json"
UA = "bellhaven-crm-exercise/0.1 (scraper)"


def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def listing_slugs() -> list[str]:
    # Homepage features some communities that the paged listing omits
    # (e.g. Meadows of Findlay as of 2026-12-04), so include its links too.
    slugs: list[str] = []
    seen: set[str] = set()
    home = fetch(BASE + "/")
    for s0 in dict.fromkeys(re.findall(r'href="/communities/([^"/?#]+)"', home)):
        seen.add(s0)
        slugs.append(s0)
    page = 1
    while True:
        url = f"{BASE}/communities" + ("" if page == 1 else f"?page={page}")
        body = fetch(url)
        found = re.findall(r'href="/communities/([^"/?#]+)"', body)
        new = [s for s in dict.fromkeys(found) if s not in seen]
        if not new:
            break
        for s in new:
            seen.add(s)
            slugs.append(s)
        page += 1
        time.sleep(0.2)
        if page > 50:
            sys.exit("pagination did not terminate")
    return slugs


def text_of(body: str) -> str:
    body = re.sub(r"(?is)<(style|script)[^>]*>.*?</\1>", "", body)
    body = re.sub(r"(?i)<br\s*/?>", "\n", body)
    body = re.sub(r"(?i)</(p|div|li|h\d|dt|dd|section)>", "\n", body)
    txt = html.unescape(re.sub(r"<[^>]+>", "\n", body))
    return "\n".join(l.strip() for l in txt.splitlines() if l.strip())


def parse_detail(slug: str, body: str) -> dict:
    lines = text_of(body).splitlines()
    rec: dict = {"slug": slug, "url": f"{BASE}/communities/{slug}",
                 "name": None, "street": None, "city": None, "state": None,
                 "zip": None, "care_offerings": [], "phone": None,
                 "administrator": None, "parse_warnings": []}
    m = re.search(r"<title>(.*?)\s*—", body, re.S)
    if m:
        rec["name"] = html.unescape(m.group(1)).strip()
    def after(label: str) -> list[str]:
        out = []
        if label in lines:
            i = lines.index(label) + 1
            while i < len(lines) and lines[i] not in (
                    "Address", "Care Offerings", "Phone", "Administrator",
                    "← Back to all communities") and not lines[i].startswith("©"):
                out.append(lines[i])
                i += 1
        return out
    addr = after("Address")
    if addr:
        rec["street"] = addr[0]
        csz = addr[1] if len(addr) > 1 else ""
        mm = re.match(r"^(.*?),\s*([A-Z]{2})\s+(\d{5})(?:-\d{4})?$", csz)
        if mm:
            rec["city"], rec["state"], rec["zip"] = mm.group(1), mm.group(2), mm.group(3)
        else:
            rec["parse_warnings"].append(f"unparsed city/state/zip: {csz!r}")
    rec["care_offerings"] = after("Care Offerings")
    ph = after("Phone")
    rec["phone"] = ph[0] if ph else None
    ad = after("Administrator")
    rec["administrator"] = ad[0] if ad else None
    if not rec["name"]:
        rec["parse_warnings"].append("no name")
    if not rec["street"]:
        rec["parse_warnings"].append("no address")
    return rec


def main() -> None:
    slugs = listing_slugs()
    print(f"listing links: {len(slugs)}")
    recs = []
    for s in sorted(slugs):  # sorted so repeated runs write identical files
        recs.append(parse_detail(s, fetch(f"{BASE}/communities/{s}")))
        time.sleep(0.2)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(recs, indent=2, sort_keys=True))
    tmp.replace(OUT)  # atomic: the review UI never reads a half-written file
    warn = [r for r in recs if r["parse_warnings"]]
    print(f"wrote {len(recs)} locations to {OUT}; with warnings: {len(warn)}")
    for r in warn:
        print("  WARN", r["slug"], r["parse_warnings"])


if __name__ == "__main__":
    main()
