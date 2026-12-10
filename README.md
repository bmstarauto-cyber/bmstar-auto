# bmstar-auto.com

Static site served by GitHub Pages from the `main` branch root.

## Rebuilding part pages from a Firebase backup

```
python3 tools/build_site.py /path/to/bm-auto-backup-YYYY-MM-DD.json
```

Run it from the repo root. It rewrites `p/<slug>/index.html`, `data/stock-status.json`,
`data/oe-slugs.json` and `sm-87zsq08van.xml` from the backup's `MASTER_DATA` (names, OE_EXTRA,
MODEL, IMG), `PURCHASE_LIST` (only items with purchase history get a page) and
`STOCK.STORE_1` (qty 0 → «غير متوفر حاليًا» badge, loaded at runtime by
`assets/stock-badge.js`). OEs listed in `data/exclude.json` are never published.

Design, CSS, `index.html`, `shipping/`, `cairo/`, `delta/`, `photos/` and `assets/`
are not touched by the script.
