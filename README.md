# flip-scanner

Scans eBay UK every 10 minutes for underpriced listings on the items in `config.json`
and sends alerts to your phone through the ntfy app. It never buys anything.

## Setup
1. Repository settings, Secrets and variables, Actions: add `EBAY_CLIENT_ID`,
   `EBAY_CLIENT_SECRET`, `NTFY_TOPIC` (a long random name) and `POSTCODE`.
2. Install the ntfy app and subscribe to the same topic name.
3. Edit `config.json`: set `ref_price` for each item to the median of recent eBay sold
   listings, and add your own items. The values in it now are placeholders.
4. Actions tab, scan, Run workflow, to test. Scans then run on the schedule in
   `.github/workflows/scan.yml`.

This repository is public, so `config.json` is visible. Keep keys, topic and postcode in
secrets only. See the top of `flip_scanner.py` for full details.
