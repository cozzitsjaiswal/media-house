# India lead import (CSV)

Two files, both for `POST /api/leads/import` (admin/operator only, max 1 MiB per file):

| File | Rows | What it is |
|---|---|---|
| `india-leads-media-house.csv` | 1 099 | Importable leads. Header on row 1, exactly the 12 required columns. Verified by the importer's own `MediaHouseStore._read_csv` + `import_csv`. |
| `rejected-missing-source-url.csv` | 20 | Leads still excluded, one row each, with `status`, `reason` and the original data. Columns: `source_row,status,reason` + the same 12 columns. |

Counts: the source sheet had 1 119 data rows. 1 099 are in the importable file; 20 are held back because no independently verifiable `source_url` could be found. 21 of the 41 rows originally excluded for a blank source URL were recovered this round (1 078 + 21 = 1 099).

## Required columns (from `media_house/store.py`)

`company_name, region, industry, source_url, source_checked_at, verified_status, contact_name, contact_role, contact_channel, channel_permission_status, fit_reason, opt_out`

All 12 are required; order is not enforced. `website`, `contact_email`, `contact_phone`, `fit_confidence`, `lead_status`, `last_contact_at`, `next_action`, `next_action_due`, `notes` are optional.

Allowed values:

- `verified_status`: not allowlisted by the parser (any non-empty token). Only `verified` (+20 score), `partially_verified`, `needs_review`, `pending` (+10) affect the fit score; `unverified` is accepted and scores 0.
- `channel_permission_status`: `granted`, `not_required_confirmed`, `unknown`, `withdrawn`, `blocked` (aliases: `not_required`, `not_required_evidenced`; `permitted`→`granted`; `opted_out`/`opt_out`→`withdrawn`). Blank is an error.
- `opt_out`: `true/false/unknown` (plus `1/0`, `yes/no`, `y/n`, `opted_out`, `not_opted_out`, `na`, `n_a`, …). Blank is an error.
- `contact_name`, `contact_role`, `contact_channel`: must be non-empty; unknown markers are stored as the literal `unknown`. `contact_channel` is free text, so an email address is accepted there.
- `source_url`: absolute `http(s)://` URL, no whitespace.
- `source_checked_at`: ISO date `YYYY-MM-DD` (becomes midnight UTC) or an ISO datetime.

## How the source URLs were chosen

For every row that had a blank `source_url`:

1. Searched for the business by name + city + category (+ the email in the row when present).
2. Preferred the business's own site, then a public page that documents it (booking/marketplace listing, state tourism listing, company registry, directory profile).
3. Fetched the candidate URL server-side with a browser user agent and required **HTTP 200 plus the business name in the page**, and where possible the same email as the row. 14 of the 21 confirm the identical email address on the page.
4. Rejected: guessed or pattern-matched domains, search-engine result URLs, and pages whose content could not be read back (Google Maps `place_id` links render client-side; Justdial returns an empty body; Instagram serves a login wall; Cloudflare challenges and dead hosts).

Nothing was inferred. A business with no fetchable, identity-matching page stays in the rejected file.

## Verified sources (21)

| Lead | Source URL | Page type |
|---|---|---|
| EHD Mumbai | https://ehdmumbai.wixsite.com/designers | official site |
| Pricassa Design Studio | https://pricassa07.wixsite.com/pricassa/about | official site |
| Yojana Interiors | https://prachiapawar.wixsite.com/yojana-interiors | official site |
| K.K. Associates | https://kkassociates14.wixsite.com/website | official site |
| Adorn Designs Consultants | https://adorndesignss.wixsite.com/ramesh | official site |
| Spectrum Events | https://spectrum-events.ueniweb.com/ | business site |
| CottonTree Kochi | https://ohstayz.com/property/cotton-tree | booking page |
| The Nest Homestay | https://thenesthomestay.wixsite.com/home | official site |
| Lovedale Lakeside Homestay | https://www.keralatourism.org/homestays/love-dale-lakeside-homestay/321 | state tourism listing |
| Bengaluru Event Planner | https://bengaluru-event-planner.ueniweb.com/ | business site |
| Meyraki Events | https://meyraki-events.ueniweb.com/ | business site |
| Dynamix Event | https://dynamix-event.ueniweb.com/ | business site |
| Anand Mahal Resort And Spa | https://www.theweddingcompany.com/wedding-venues/jaipur/anand-mahal-resort-kunda-amer | venue marketplace |
| The Vision Production House | https://the-vision-production-house.ueniweb.com/ | business site |
| Reya Solar Panels Pvt. Ltd. | https://www.zaubacorp.com/REYA-SOLAR-PANELS-PRIVATE-LIMITED-U43219MP2024PTC070839 | company registry |
| Dharma Interior Pvt Ltd | https://dharmainterior.wixsite.com/dharmainterior | official site |
| Sakshi Interior | https://signtodesigncom.wixsite.com/sakshi-interior | official site |
| Angel Events | https://www.angelevents.in/ | official site |
| Maheshwari Packaging | https://maheshwaripackaging.com/contact-us | official site |
| Lloyd Estates | https://www.realestateindia.com/profile/lloyd-estates-in-worli-mumbai-351716 | directory listing |
| Parshv Events | https://parshv-events.ueniweb.com/ | business site |

Two of these sources show a different city than the sheet's `region` column — the page and email match the business, so the URL is right, but the lead's region is probably wrong: **Lovedale Lakeside Homestay** is in Alappuzha/Muhamma (sheet says Kochi) and **Parshv Events** is in Udaipur (sheet says Jaipur). The `region` field was left as supplied; change it if you agree.

## Re-check of the 1 078 inherited source URLs (2026-12-07)

Every `source_url` in the import file was fetched again with the same rule used above:
**HTTP 200 plus the business name present in the page**. Bodies were read server-side with a
browser user agent, 400 KB cap. Three situations needed a second look and were re-fetched rather
than counted as failures: HTTP 429 (first-pass throttling was self-inflicted — a slow retry
resolved 110 of 115), HTTP 403 on `linktr.ee` (all 20 pass with `curl`, so the block was the
client, not the page), and identity mismatches (51 of 70 were name variants such as
`Bilvam Amor (Ambrish Patel & Others)` on a page titled `Bilvam Amor`).

Per-row verdicts: `source-url-recheck-2026-12-07.csv` (`csv_row` matches this file's row number,
header = row 1). Applied 2026-12-07 (safe changes only): 7 redirecting `source_url`s replaced with their `final_url`, and 59 `unverified` leads with an exact-match pass moved to `verified`. Weak (2), core (9) and unreadable (2) passes among the unverified rows were left untouched. The 5 fail rows were subsequently downgraded to `unverified` and their `source_checked_at` refreshed to 2026-12-07.

| Verdict | Rows | Share |
|---|---|---|
| pass | 1 003 | 91.3 % |
| fail (readable, business not on the page) | 5 | 0.5 % |
| unreadable (blocked, empty shell, dead) | 91 | 8.3 % |

Passes by the strength of the evidence:

- **889 exact** — the full normalised company name appears in the page.
- **64 core** — the name appears without its parenthetical/legal suffix, or with a one-letter page typo.
- **48 weak** — a short or single-word brand (e.g. `Wedrobe`, `Maxeve`, `KK Gems`); the name does match, but a generic word is weaker proof.

All 5 failures are genuine non-matches, not name variants:

| Row | Lead | Source URL | Why |
|---|---|---|---|
| 20 | Chintamani Palace & Mahi Lawn | bookmyweddinghall.com/listing_page/57 | listing body is `Index` — content is client-rendered |
| 765 | Nu-DeZine | furnitureinfonagpur.blogspot.com | blog titled `Furniture INFO Nagpur`; the shop is not named |
| 924 | VCON Interlocking Paving Tiles | sites.google.com/view/vconpavingtiles/home | Google Sites shell, name absent from body |
| 1038 | Chalakudy Fruit Garden Homestay | nidhi.tourism.gov.in/home/directory?… | generic state-tourism directory index, not a listing |
| 1065 | Yasmeet Interiors | yasmeet1.wixsite.com/interiors | title `HOME \| interiors`, business name absent |

The 91 unreadable rows are not evidence of a bad source — the pages just cannot be read by a
server fetch:

- **82 × HTTP 403**, of which **81 are `*.wordpress.com`** (WordPress.com blocks non-browser fetches; `curl` gets the same 403).
- **2 × empty JS shell** (`exportersindia.com`), **2 × HTTP 404**, **5 × timeout/connection error**.

Seven passes now redirect off their cited domain — the canonical URL is in the report's
`final_url` column and is what the source should be updated to:

`salesbms72.wixsite.com/bestmachinery` → `bestmachinerysupplier.in` ·
`utkarshkumar1777.wixsite.com/archidyll` → `archidyll.in` ·
`malharmediapro.blogspot.com` → `malharmedia.in` ·
`rayshamicollection.blogspot.com` → `rayshami.organotree.com` ·
`spaceedgecreation.wixsite.com/spaceedge` → `spaceedgecreations.com` ·
`moderninteriordemo.blogspot.com` → `modinterior.co.in` ·
`ahmedabad-trading-co.blogspot.com` → `ahmedabadtradingco.in`

## Why 20 are still out

- 14: only a Google Maps place link surfaced. Maps renders client-side, so the listing name/address cannot be read back and identity cannot be confirmed.
- 2: Justdial profiles only (empty body to server fetches) — ERA 16 Design Studio, Rudra Builders & Developers.
- 1: Instagram profile only, behind a login wall — V&M Builders And Developers.
- 1: `mahabirdanwarjewellers.com` returns a Cloudflare challenge (HTTP 403) to server fetches — Mahabir Danwar Jewellers.
- 1: `mecsolar.in` refuses connections / times out — MEC Solar.
- 1 (counted above): Villa Casa Bala, Designspace Interiors, Balaji Plastic Products, Villa Karma Goa, Reet Riwaz Tent House and the 9 remaining Amravati businesses are Maps-only.

Give any of these a real URL and the row can be moved across: set `source_url`, delete the `status`/`reason` cells, and append it to the import file.

## Importing

Admin only. The endpoint accepts one multipart file upload:

```bash
curl -sS -u admin@local:"$MEDIA_HOUSE_ADMIN_PASSWORD" \
  -F "file=@leads-import/india-leads-media-house.csv" \
  http://127.0.0.1:8011/api/leads/import
```

Re-importing is safe: companies de-duplicate by domain or name+region and source evidence by `(prospect, url, observed_at, researcher)`.

Validation used for both files (throwaway DB, never the live one):

```bash
.venv/bin/python - <<'PY'
import os, tempfile
from media_house.store import MediaHouseStore
p = "leads-import/india-leads-media-house.csv"
with tempfile.TemporaryDirectory() as t:
    with MediaHouseStore(os.path.join(t, "check.sqlite3")) as s:
        print(s.import_csv(p, researcher="admin@local").as_dict())
PY
```

Current result: `{'rows_read': 1099, 'companies_created': 1099, 'companies_updated': 0, 'prospects_created': 1099, 'prospects_updated': 0, 'source_evidence_added': 1099}`.
