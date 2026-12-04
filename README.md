# Bellhaven CRM sync: scrape, match, review, apply

Scrapes the Bellhaven website, matches each location to a CRM sandbox account, proposes changes with evidence, and writes only the changes a person approves. Python 3.10+ standard library only, no pip installs.

## Setup (any OS)

1. Clone the repo and enter it.
2. `cp .env.example .env`, then paste your sandbox token after `BH_CRM_TOKEN=`. The token is never committed.
3. Check Python: `python3 --version` (3.10 or newer).

## Pipeline

    ./run_daily.sh                 # scrape the website, then build data/proposals.json (read only)
    python3 review/review_app.py   # review UI on port 8765; open http://<this-machine>:8765/?t=TOKEN

The token for the review page is written to `data/review_token` on first start. Open the printed URL once.
Windows: run the same steps with `python` in place of `python3` and backslashes in the paths: `scraper\scrape.py`, `crm_pull.py`, `matcher\match.py`.

In the review page:
- Approve or Reject each proposal. Nothing writes to the CRM from this step.
- Preview apply shows the planned writes with no changes.
- Apply approved writes the approved items, then re-reads each record to verify.

CLI alternative: `python3 apply.py --dry-run`, then `python3 apply.py`. The CLI and the page call the same code.

## Files

- `scraper/scrape.py`: website locations (listing pages plus homepage links) to `data/locations.json`.
- `matcher/match.py`: exact street and zip match first; fuzzy matches are review-only. Writes `data/proposals.json`.
- `review/review_app.py`: local review page. Writes decisions only.
- `apply.py`: approved items only, idempotent, verified by re-read.
- `bh_common.py`: CRM client, proposal keys, decision store.
- `kb/README.md`: rules applied (billing SOP, duplicates, orphans) and the probed API fields.
- `cron/bellhaven.cron`: optional daily refresh. Scheduling is manual by choice; the example assumes the host clock is UTC.

## Generated state (gitignored)

`data/` holds scrape output, the CRM snapshot, proposals, decisions, and the review token. Delete `data/` to start over; the next scrape and match rebuild everything except decisions.
