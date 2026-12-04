#!/usr/bin/env bash
# Refresh the Bellhaven website scrape and proposals. Read only: never writes to the CRM.
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p logs
python3 scraper/scrape.py
python3 crm_pull.py
python3 matcher/match.py
