# Bellhaven CRM exercise: working notes

Scope: scrape the Bellhaven website, match 35 locations to the CRM sandbox (121 accounts), propose changes, review, then approved writes via the CRM API. Deadline 2026-12-11 16:24 UTC.

Pipeline so far
- scraper/scrape.py: listing pages (paged) plus homepage links. Writes data/locations.json (35 locations, 0 parse warnings).
- matcher/match.py: exact street+zip match first, city+name fuzzy as a review-only fallback. Writes data/proposals.json (44 proposals). Survivor for duplicates: exact website name, then Bellhaven parent, then unparented, then lowest id.

Rules applied (from the spec)
- Billing SOP: re-parent only if lifetime_revenue == 0 OR outstanding_ar == 0. Otherwise create a new account under Bellhaven and set chow_current_account on the old one (no parent change).
- Duplicates: duplicate_of_account = survivor id, status Inactive. No deletes.
- Orphans (Bellhaven parent, not on the website): status Needs Review with a note. Never silently inactivated.
- Fuzzy matches are never "confident": they go to review with status Needs Review.

API facts (probed 2026-12-04, empty POST/PATCH, no writes)
- POST /accounts requires name. Creates also take parent_id, status, billing_*, care_type, phone.
- PATCH mutable fields: name, parent_id, status, note, care_type, phone, billing_street, billing_city, billing_state, billing_zip, chow_current_account, duplicate_of_account.
- Bellhaven parent account id: 0015QAPLGS3FVYEEEM.

Open items
- Review app, apply script with decision state (idempotent re-runs), cron entry, writeup, demo video.
- Decide whether the Kettering Care Centre (Harborview parent, same address as Kettering Nursing & Rehab) is a true duplicate.
- Confirm the Owosso survivor choice (both accounts are identical on every field we have).

Update 2026-12-04: review and apply built
- review/review_app.py: local review at http://127.0.0.1:8765. Writes only data/decisions.json. Approve or reject each proposal with its evidence.
- apply.py: writes approved items only. Stores a created id before writing the chow pointer. Verifies each write by re-reading the record. Idempotent via applied_at. --dry-run prints the plan with no writes.
- bh_common.py: token (BH_CRM_TOKEN in .env, gitignored), API client, proposal keys (account|kind|payload hash), decision store.
- cron/bellhaven.cron: daily scrape plus matcher at 07:15 UTC. Never applies.
- Duplicates whose record sits under another operator at the same address are review_duplicate (manual). Covers Kettering, Port Clinton, Erie, Monroe.
- Tested in a scratch copy: all approved, dry-run planned 25 writes, review page renders 25 cards. No CRM writes made.

Update 2026-12-04: UI access and apply
- Review app binds 0.0.0.0:8765. Host firewall should allow 8765 only from a private overlay range (e.g. Tailscale 100.64.0.0/10). LAN stays closed unless you open it.
- Token gate: data/review_token (gitignored). Visit http://HOST:8765/?t=TOKEN once (HOST is the machine running the app); a cookie keeps the session.
- UI now has Preview apply and Apply approved (confirm dialog). Both call apply.run() in apply.py, the same path as the CLI.
- Tested: 403 without token, 200 with token, preview runs. No CRM writes yet; nothing approved.

Update 2026-12-04: UI v3
- Confident matches are no longer shown. The matcher still writes them to proposals.json; apply ignores any decision on them.
- Styling copied from the CRM itself (blue topbar, light grey background, system sans-serif, pill statuses). The earlier green/gold palette came from the public Bellhaven site, which was the wrong reference.
- Accept applies the proposal as written. Corrections typed on the same form replace proposed values.
- Reject requires a resolution from the list for that kind, a note, and any values the option needs (resolutions.py). Each record in a duplicate pair is decided separately.
- Not on website: accept only sets Needs Review. Close (Inactive), move (new parent ID) and keep are explicit rejection options. Nothing is closed or moved automatically.
- Decisions made before this version may have no resolution. They show as Needs correction and apply skips them until corrected.

Update 2026-12-04: v4 (review of 18:40 applied)
- Scrape and CRM pull write sorted output atomically. Two runs produce identical files (sha256 checked).
- Proposal keys ignore note text. A decision records the proposal it was made on (decided_on). On re-run, match.py keeps a decision only if its proposal is unchanged. Otherwise the decision moves to data/superseded.json and the item returns for review.
- Retired accounts (already a duplicate or a CHOW target) are never matched again.
- Name comparison is exact: any difference from the website name is a rename.
- Phone and care type are compared. Confirmed by the client: Memory Care = Memory Support. Skilled Nursing is NOT equal to Short-Term Rehabilitation & Nursing.
- Phone differences are never written automatically. Each one is its own phone_followup item (no CRM change on accept; reject to keep the CRM number, use the website's, or enter a verified one).
- Accept applies the fix for review_duplicate (mark Inactive, point at the Bellhaven record) and review_fuzzy (set name and billing address to the website's). Orphans: accept only flags Needs Review.
- Billing rule is checked against live CRM figures before any parent change; the Sandusky move is refused.
- Store lock (fcntl) shared by the UI, apply and matcher. Origin check on POSTs. Redirects limited to paths on this site. Correction values validated.
