# Lab Inventory

A quantity front end for the lab's Snipe-IT **Consumables** (cables, adapters, Pis, and so on).
Change a count with one click instead of opening each item in Snipe-IT; changes are written
straight to Snipe-IT's `qty` field (not checkout/checkin), because the question here is
"how many are in the bin", not "who has one".

Built the same way as Printer Hub so both run on the Meerkat and deploy the same way:
Python standard library only (no pip installs), one process run by systemd, a static front end,
config and secrets gitignored, updates by `git pull`.

| | |
|---|---|
| Folder on the Meerkat | `/home/viam/lab-inventory` |
| Service | `lab-inventory` (+ optional `lab-inventory-update` timer) |
| Port | `8081` |
| Hostname | `inventory.viam.localnet` (to request from IT) |

## What it does

- **List** and **Quick view** (a grid of photos with a `- 12 +` bar on each). A search box filters by
  name, category, location or manufacturer.
- **Instant +/-**: the number changes on screen immediately and the change is saved to Snipe-IT about
  0.7 s after you stop clicking, so ten fast clicks are one save. The step size next to the buttons
  sticks until you change it. **set...** jumps to an exact count (handy after a physical recount).
- **Bulk edit** (toolbar): +/- and set only change a draft. Changed items are outlined with a +N / -N
  badge; **Apply all** sends everything in one request, **Discard all** throws it away. Changes are
  sent as amounts, so a count that changed in Snipe-IT meanwhile still gets your adjustment on top.
  If a few fail, the rest still save and the failures stay highlighted.
- **Edit** (List view): name, category, manufacturer, model, location, supplier, min. qty, unit cost,
  notes. Typing a category/manufacturer/location/supplier that doesn't exist creates it; leaving one
  blank clears it. Quantity is changed with the +/- and set controls, not here.
- **Photos**: click a thumbnail (it gets a ring), then paste (Cmd+V / Ctrl+V) a copied image. Or drag an
  image file onto a thumbnail, or use the small up-arrow button for a file picker. It shows up
  immediately.
- **+ Add new**, **Import CSV** (updates by name, otherwise creates; understands Snipe-IT's own export
  columns), **Export CSV**.
- **Audit log**: every quantity change is recorded in `inventory.db` (see Data below).
- After a deploy, tabs that are already open show "A new version is available" with a Reload button.

## Run it by hand (Mac or Linux)

```
cp config.example.json config.json     # set snipeit_url
cp .env.example .env                   # set SNIPEIT_API_TOKEN (Snipe-IT: your profile > Manage API Keys)
python3 server.py --config config.json
```

Open http://localhost:8081. Flags: `--host`, `--port` (default 8081), `--config`, `--db`.

`config.json` (gitignored): `snipeit_url`, `snipeit_api_token` (written as `"env:SNIPEIT_API_TOKEN"`
so the secret lives in `.env`), `snipeit_verify_tls` (set `false` only for a self-signed Snipe-IT),
`backup_keep` (default 30).

`.env` (gitignored): `SNIPEIT_API_TOKEN`, and optionally `INVENTORY_PASSWORD` to require a shared
password for the page (HTTP basic auth, any username). Plain `KEY=value` lines, no quotes.
The variable is deliberately not named like Printer Hub's.

## Put it on the Meerkat

Same checklist as the Printer Hub handoff. On the Mac, once:

```
cd lab-inventory
git init && git add . && git commit -m "v1.0.0: Lab Inventory"
# create an empty GitHub repo (e.g. thomasbelinky/VIAM-Lab-Inventory), then:
git remote add origin https://github.com/<you>/<repo>.git
git branch -M main && git push -u origin main
```

On the Meerkat (`ssh viam@10.1.10.14`):

```
sudo ss -ltnp | grep 8081            # should print nothing
cd ~ && git clone <repo-url> lab-inventory && cd lab-inventory
cp config.example.json config.json   # set snipeit_url
cp .env.example .env                 # set SNIPEIT_API_TOKEN (and INVENTORY_PASSWORD if you want one)
chmod 600 .env
bash install-linux-service.sh
```

Open `http://10.1.10.14:8081` and check that Printer Hub still loads on 8080. Then ask IT for
`inventory.viam.localnet` -> `10.1.10.14` (without a reverse proxy people use
`http://inventory.viam.localnet:8081`). Check that the Meerkat can reach Snipe-IT:
`curl -I <snipeit_url>`.

Day to day:

```
ssh -t viam@10.1.10.14 'cd ~/lab-inventory && bash update.sh'    # after a git push from the Mac
journalctl -u lab-inventory -f                                    # live logs
sudo systemctl restart lab-inventory                              # after editing .env or config.json
```

Optional auto-update (checks GitHub every 5 minutes, rolls back if the new version won't start):
`bash install-auto-update.sh`. Note: `auto-update.sh` and `install-auto-update.sh` were written fresh
for this repo because Printer Hub's copies weren't available; diff them against Printer Hub's before
you rely on them. A private repo needs a read-only credential on the Meerkat, as for Printer Hub.

## Versioning (same rules as Printer Hub)

Every user-visible change bumps `VERSION` in `server.py` and adds a `CHANGELOG` entry (newest first).
`PAGE_VERSION` at the top of `static/app.js` must equal it; the server prints a warning at startup if
they differ, and `tests/` checks it. Commit messages start with the version, e.g.
`v1.1.0: shopping list`. Nothing is edited on the Meerkat, so `git pull --ff-only` never conflicts.

## Data

Snipe-IT remains the source of truth for items and quantities. This app keeps one small SQLite file,
`inventory.db`, beside the code, holding the audit log of quantity changes (`adjustments` table;
schema is created and migrated in code at startup, never by hand).

- **Daily backup**: `backups/inventory-YYYY-MM-DD.db` (SQLite's online backup, safe while running),
  newest 30 kept. Files you name yourself, such as `inventory-before-fix.db`, are never pruned.
- **Readable copy**: `history/adjustments-log.csv`, rewritten (atomically) when the log changes.
- `*.db`, `backups/`, `history/` are gitignored and live only on the Meerkat. They are not copied off the
  machine, so a disk failure loses them. Pick an off-box copy (a nightly `rsync` or a bucket), ideally
  together with Printer Hub's.

## API

All JSON under `/api/`, `Cache-Control: no-store`. Errors are `{"error": "..."}`; a Snipe-IT problem is
a 502 with Snipe-IT's own message.

| Method and path | What |
|---|---|
| `GET /api/version` | `{version, changelog}` |
| `GET /api/consumables` | every consumable |
| `POST /api/consumables` | create (`name`, `category` required; `qty`, `manufacturer`, `location`, `supplier`, `model_number`, `min_amt`, `purchase_cost`, `notes`, `image` as a base64 data URI) |
| `PATCH /api/consumables/<id>` | edit details (not quantity) |
| `POST /api/consumables/<id>/adjust` | `{delta, note?}`, never below 0 |
| `POST /api/consumables/<id>/set` | `{qty}` |
| `POST /api/consumables/bulk` | `{changes: [{id, delta}]}` -> `{results, errors}` |
| `POST /api/consumables/<id>/photo` | `{image}` (base64 data URI) |
| `GET /api/lookups` | names for the category/location/manufacturer/supplier pickers |
| `GET /api/export` | CSV download |
| `POST /api/import` | body is the raw CSV text (`Content-Type: text/csv`) |

`/api/consumables/<id>/adjust` is also the call a barcode-scanner listener would make later (scan a bin,
scan an amount, post the delta).

## Tests

```
python3 -m unittest discover -s tests -v
```

Starts a fake Snipe-IT and the real server in-process and exercises the API end to end (standard
library only).

## Security

There is no login unless you set `INVENTORY_PASSWORD`, and the app holds your Snipe-IT API token and
makes authenticated calls on your behalf. Keep it on the lab network; don't expose port 8081 to the
internet. The Snipe-IT token only needs access to Consumables, Categories, Locations, Manufacturers and
Suppliers.

## Coming from the earlier Flask version

This replaces the single-file Flask `app.py` (same features, plus the audit log moving from
`adjustments_log.csv` to SQLite). Its old CSV log isn't imported.
