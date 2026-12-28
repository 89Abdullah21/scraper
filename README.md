# Cartograph — Catalog studio

A local, self-hosted web app that turns public storefronts into clean, structured product catalogs.
Point it at a Shopify or WooCommerce store (or any other site with product pages), let it work, then
browse, filter and export everything as **CSV, Excel or JSON**.

Everything runs on your machine: a small Python/Flask backend with an SQLite database and a no-build
single-page frontend. No cloud service, no account, no external CDN assets.

```
┌──────────────┐   HTTP    ┌───────────────────────────────┐   SQLite   ┌──────────────┐
│  Browser SPA │ ────────▶ │ Flask API + background workers│ ─────────▶ │ data/        │
│  static/     │ ◀──────── │ scraper/  (3 worker threads)  │ ◀───────── │ cartograph.db│
└──────────────┘   JSON    └───────────────┬───────────────┘            └──────────────┘
                                           │ polite HTTP (robots.txt, delay, retries, cancel)
                                           ▼
                                 target storefront
```

---

## Highlights

- **Shopify** — reads the public `/products.json` catalogue (store name and currency from `/meta.json`),
  giving every product, variant, SKU, price/sale price/compare-at price, stock, options, tags, images
  and variants in one pass.
- **WooCommerce** — reads the public Store API (`/wp-json/wc/store/v1/products`) and enriches each
  product from its HTML page (`data-product_variations`) for per-variant SKU, price, stock and image.
  When the REST API is blocked or disabled, it falls back to a sitemap-driven HTML crawl.
- **Generic HTML fallback** — discovers product URLs from sitemaps (with on-page link discovery as a
  fallback) and extracts structured data: JSON-LD (`Product`, `ProductGroup`, `ItemList`, `BreadcrumbList`),
  Open Graph, microdata and common e-commerce markup.
- **Full detail model** — products, variants, SKUs, GTINs, prices, regular/sale prices, currency, stock
  status and quantity, categories, tags, descriptions (text + HTML), images (with variant links), options,
  attributes, weight, dimensions, rating, review count, vendor/brand, timestamps and extra metadata.
- **Live job view** — progress bar, phase, counters, streaming log, partial results while a job runs,
  cancel mid-flight, "Run again" with the same settings.
- **Polished catalog browser** — search, category/stock filters, sorting, pagination, product drawer with
  overview, image gallery, variant table and raw JSON.
- **Exports** — variant-level CSV (UTF-8 BOM, spreadsheet-injection safe), formatted 5-sheet Excel
  workbook, and a full JSON bundle.
- **Responsible by default** — `robots.txt` is respected, requests are spaced by a configurable delay,
  retries honour `Retry-After`, jobs can be cancelled, and errors are explained in plain language.

---

## Quick start

**Requirements:** Python 3.10+ (tested on 3.12) and any modern browser. Internet access is only needed to
reach the store you want to scrape.

### Windows one-click

Double-click **`start.bat`**. On first run it creates a `.venv` folder, installs the dependencies from
`requirements.txt` and starts the server. Your browser opens at <http://127.0.0.1:5000>.

### Manually (any OS)

```bash
python -m venv .venv
# Windows:  .venv\Scripts\activate
# macOS/Linux:  source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Then open <http://127.0.0.1:5000>.

### Environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `PORT` | `5000` | Port the local server listens on. |
| `CARTOGRAPH_HOST` | `127.0.0.1` | Interface to bind. Keep the default: there is no authentication, so do not expose it to a network you do not trust. |
| `CARTOGRAPH_DATA_DIR` | `./data` | Folder for `cartograph.db` (jobs, products, logs). |

`data/` is created automatically on first start and ignored by git.

---

## Using the app

The UI has three sidebar destinations:

- **New scrape** — enter a store URL. *Analyze store* detects the platform, the engine that will be used,
  the currency, and roughly how many products exist. Adjust options if needed and press *Start scrape*.
  Example chips (e.g. `allbirds.com`, `woocommerce.com`, `box2pac.com`) fill in a URL for you.
- **Job history** — every job ever run, with status, product count and filters (all / running / completed /
  failed / cancelled, plus search). Open a job, run it again, or delete it.
- **Field guide** (`#/guide`) — what gets extracted, how each platform is read, export details,
  responsible-scraping notes and troubleshooting.

A **job page** shows:

- live progress and log while the job is running (with a *Cancel job* button), *Run again* and export
  buttons once it finishes, and an error banner with hints when something goes wrong;
- headline statistics (products, variants, images, in stock / out of stock, on sale, price range, currency);
- the product list with search, category filter, stock filter, sorting and pagination;
- a **product drawer** (click any row) with tabs for *Overview* (description, categories, tags, attributes,
  dimensions, timestamps), *Variants* (option columns, SKU, price, stock), *Images* (with thumbnails) and
  *JSON* (the complete stored record, with a copy button).

### Scrape options

| Option | Default | Notes |
| --- | --- | --- |
| Platform | Auto-detect | Force `Shopify`, `WooCommerce` or `Generic HTML` if detection guesses wrong. |
| Max products | `0` (all) | Limit a run to the first N products — handy for a quick sample. Maximum 10 000. |
| Crawl delay | `0.4` s | Pause between requests. 0–30 s. Raise it for large or fragile sites. |
| Fetch variant details from product pages | on | WooCommerce only: visit each product page to read per-variation SKU, price, stock and image. Turn off for a faster, lighter job (variant detail is then limited to what the Store API returns). |
| Include out-of-stock products | on | Turn off to keep only in-stock items. |
| Respect `robots.txt` | on | Leave on. If robots disallows the API path, Cartograph automatically uses the allowed HTML pages instead. |
| User agent | built-in | Optional custom `User-Agent` (max 300 characters). |

---

## How platforms are read

| Platform | Primary engine | If that is unavailable |
| --- | --- | --- |
| **Shopify** | `GET /products.json?limit=250&page=N` (public product feed), store name/currency from `/meta.json`. | Sitemap-driven HTML crawl of product pages. |
| **WooCommerce** | `GET /wp-json/wc/store/v1/products?per_page=100&page=N` (public Store API). Optionally each product page is fetched to read `data-product_variations` for true per-variant SKU, price, stock and image. | Sitemap-driven HTML crawl (`wp-sitemap-posts-product-*.xml`, `product-sitemap.xml`, `sitemap_index.xml`, …) with JSON-LD + Woo page markup, including variation data embedded in the page. |
| **Generic HTML** | XML sitemaps (including nested sitemap indexes) → product-looking URLs, then per-page extraction from JSON-LD, microdata, Open Graph and semantic markup. | On-page link discovery from the home page and common shop/collection paths. |

**Auto-detection** probes, in order and only as far as `robots.txt` allows: Shopify `products.json`,
WooCommerce Store API, then sitemaps / HTML. Detection returns the platform, engine, method label,
store name, currency, an estimated product count, and any warnings. If `robots.txt` disallows the whole
site, detection reports that clearly instead of scraping.

**HTML extraction** understands: JSON-LD `Product`, `ProductGroup` (with `hasVariant`), `ItemList`,
`BreadcrumbList`; `itemprop` microdata (`Product`, `Offer`, `AggregateRating`, `Brand`…); Open Graph
(`og:title`, `og:description`, `og:image`, `product:price:amount`, `product:availability`…); and common
WooCommerce/Shopify page patterns (price, regular/sale price, SKU, stock class, categories, tags,
gallery images, attributes, variation forms). Where a value genuinely is not present, it stays empty or
`unknown` — it is never invented.

---

## What gets extracted

Each product is stored as one normalized record (the JSON tab and JSON export show it in full):

| Group | Fields |
| --- | --- |
| Identity | `id`, `title`, `handle`, `platform`, `product_url`, `vendor`, `brand`, `product_type`, `sku`, `gtin`, `published_at` |
| Pricing | `price`, `price_min`, `price_max`, `regular_price`, `sale_price`, `currency`, `on_sale` |
| Stock | `in_stock` (true / false / null), `stock_status`, `stock_quantity`, `total_sales` |
| Organisation | `categories`, `tags` |
| Content | `short_description`, `short_description_html`, `description`, `description_html`, `featured_image`, `images` |
| Variants | `options` (name + values), `variants[]` with `id`, `title`, `sku`, `gtin`, `price`, `regular_price`, `sale_price`, `on_sale`, `in_stock`, `stock_status`, `stock_quantity`, `options`, `weight`, `weight_unit`, `dimensions`, `image`, `position` |
| Attributes | `attributes[]` (`name`, `values`) |
| Logistics | `weight`, `weight_unit`, `dimensions` (`length`, `width`, `height`) |
| Social proof | `rating`, `review_count`, `featured` |
| Housekeeping | `source`, `scraped_at`, `created_at`, `updated_at`, `extra` (engine-specific metadata) |

Images are stored as records with `src`, `alt`, `position`, `width`, `height` and linked `variant_ids`.
Products always have at least one variant (a "Default" variant when the product has no options), so
every product can be represented in variant-level exports.

---

## Exports

Export buttons live on every finished job page; files are named
`<domain>_<job-id>_<count>-products.<ext>`.

### CSV — one row per variant

UTF-8 with BOM (opens cleanly in Excel), `\r\n` line endings, RFC-4180 quoting for multi-line text, and
cells beginning with `=`, `+`, `-` or `@` are prefixed with an apostrophe to neutralise formula injection.

Columns, in order:

```
product_id, title, handle, platform, product_url, vendor, brand, product_type, categories, tags,
product_sku, gtin, variant_id, variant_title, variant_sku, variant_gtin,
price, regular_price, sale_price, currency, on_sale, in_stock, stock_status, stock_quantity,
option_1_name, option_1_value, … option_N_name, option_N_value,
weight, weight_unit, length, width, height, product_image, variant_image,
rating, review_count, created_at, updated_at, scraped_at, short_description, description
```

`N` is `min(10, max(3, largest number of options on any variant))`; if a variant has more options than
fit, an extra `extra_options` column carries the rest as `name: value; …`.

### Excel (`.xlsx`) — five formatted sheets

1. **Summary** — job metadata (store, URL, platform, engine, currency, timestamps, settings) and headline
   statistics, plus a category breakdown.
2. **Products** — one row per product with pricing, stock, category, tags, image count, variant count, etc.
3. **Variants** — one row per variant (`product_id`, `product_title`, `variant_id`, `variant_title`,
   `variant_sku`, `gtin`, `price`, `regular_price`, `sale_price`, `currency`, `on_sale`, `in_stock`, …).
4. **Images** — one row per image with product, position, alt text, dimensions and variant IDs.
5. **Attributes** — one row per product attribute value.

All sheets have frozen header rows, autofilters, adjusted column widths and wrapped text.

### JSON

```jsonc
{
  "exported_at": "2026-01-01T12:00:00Z",
  "job": { "id", "url", "store_url", "store_name", "platform", "method", "currency",
           "created_at", "finished_at", "settings", "stats" },
  "product_count": 3,
  "products": [ /* full normalized product records, including nested variants and images */ ]
}
```

---

## HTTP API

All endpoints speak JSON except the export endpoint. Errors look like `{"error": "…", "code": "…"}`.

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/api/health` | Liveness check: `{"status": "ok", "version", "time"}`. |
| `GET` | `/api/overview` | Sidebar counters: total jobs/products, counts by status, recent jobs, version. |
| `POST` | `/api/detect` | Body `{"url", "platform"?, "respect_robots"?}`. Returns platform, method, store name, currency, estimated product count and warnings. `400` bad input, `422` unreachable / not scrapeable, `422` `robots_disallowed`. |
| `GET` | `/api/jobs?limit=50` | Recent jobs (newest first, `limit` 1–200). |
| `POST` | `/api/jobs` | Create and queue a job. Body: `{"url", "platform"?, "max_products"?, "delay"?, "fetch_variations"?, "include_out_of_stock"?, "respect_robots"?, "user_agent"?}`. Returns `202` with the job. |
| `GET` | `/api/jobs/<id>?log_limit=250` | Job status, progress, stats, settings and log lines. |
| `POST` | `/api/jobs/<id>/cancel` | Request cancellation of a queued/running job (`409` if already finished). |
| `POST` | `/api/jobs/<id>/rerun` | Start a new job with the same URL and settings. Returns `202`. |
| `DELETE` | `/api/jobs/<id>` | Delete a finished job and its products (`409` while active). |
| `GET` | `/api/jobs/<id>/products` | Paged products: `page`, `per_page` (1–100), `q`, `category`, `stock` (`all`, `in`, `out`, `unknown`), `sort` (`position`, `price_asc`, `price_desc`, `title_asc`, `title_desc`). |
| `GET` | `/api/jobs/<id>/products/<product_id>` | One full product record. |
| `GET` | `/api/jobs/<id>/export?format=csv\|json\|xlsx` | Download the catalog. `404` `empty` when nothing was collected; `409` `not_ready` while an empty job is still running. |

Job statuses: `queued` → `running` → `completed` | `failed` | `cancelled`. Up to **3 jobs** run in
parallel; extra jobs wait in the queue. Jobs interrupted by a server restart are marked failed on
startup so nothing stays stuck as "running".

---

## Responsible scraping & limits

Cartograph is meant for **public catalogue pages**, the same data any visitor sees.

- `robots.txt` is fetched and evaluated per host with wildcard (`*`) and end-anchor (`$`) support and
  longest-match precedence; it is checked for every API call and every crawled page (cached per host).
  Leave *Respect robots.txt* on. If robots blocks the JSON API, Cartograph automatically switches to the
  HTML pages that robots allows.
- Requests are paced by the crawl delay and use a normal browser-like User-Agent (or the one you
  supply). HTTP `429` responses wait (honouring `Retry-After`, capped at 8 s) before retrying; timeouts,
  network errors and transient `500`/`502`/`504` responses are retried up to twice with backoff. Other
  `4xx` responses are not retried — the job stops with an explanation instead.
- Cancellation is checked between requests, so a cancelled job stops promptly and keeps whatever it had.
- The server binds to `127.0.0.1` and has no login — it is a personal desktop tool, not a hosted service.

Please also:

- read the target site's terms before scraping, and only collect data you are entitled to use;
- keep the crawl delay sensible (≥ 0.5 s is a good default for HTML crawling) and use *Max products*
  for spot checks instead of full runs;
- only scrape publicly visible pages — Cartograph does not log in, bypass paywalls or defeat bot
  protection, and it should not be used to do so;
- remember that product descriptions and images are the store's copyrighted material; respect licences
  and privacy law (e.g. GDPR) when storing or republishing them.

### Known limitations

- **JavaScript-rendered storefronts**: Cartograph does not run a browser, so products that only exist
  after client-side rendering are not visible. Server-rendered JSON-LD, sitemaps and feeds are what make
  scraping work.
- **Generic HTML fallback is best-effort**: it reads structured data and common patterns; a site with no
  structured data and unusual markup may yield sparse fields or zero products (the job fails with
  "No product pages could be discovered").
- **WooCommerce HTML fallback** can only read variation details that the page itself embeds. Variants
  beyond what the Store API returns may have empty prices/stock — shown as "unknown", not guessed.
- **Shopify** relies on the public `products.json` feed; stores that disable it fall back to HTML.
- **Currency** comes from the feed/Store API or page metadata and may be empty on generic sites.
- **Very large catalogues**: the public Shopify feed pages 250 products at a time; a full crawl of tens
  of thousands of products takes a while — the crawl delay and request timeouts apply to every page.
- Some sites rate-limit or block automated clients (HTTP 429/403); the job log explains what happened.
  Try a larger delay, or force the HTML engine if the API path is blocked.

---

## Project layout

```
app.py                      Flask app factory, routes, CSP/security headers, waitress entry point
requirements.txt            Flask, httpx, beautifulsoup4, lxml, openpyxl, waitress
start.bat                   Windows launcher (creates .venv, installs deps, opens the browser)
scraper/
  common.py                 URL/text/price helpers, labels, timestamps
  robots.py                 robots.txt parser and matcher
  http.py                   polite HTTP client: robots checks, delay, retries, cancellation
  detect.py                 platform/engine detection
  engines/
    context.py              shared run context (logging, progress, cancellation)
    shopify.py              Shopify products.json engine
    woocommerce.py          WooCommerce Store API engine (+ variation enrichment)
    woo_common.py           Woo product/variation normalization shared by API + HTML
    html_extract.py         JSON-LD / microdata / Open Graph / Woo-markup product extraction
    html_crawler.py         sitemap + link discovery, HTML crawl loop
  runner.py                 engine dispatch and job execution
  jobs.py                   JobManager: thread pool, queue, cancel, rerun, option validation
  db.py                     SQLite (WAL) storage: jobs, products, logs, filtering, overview
  exporter.py               CSV / XLSX / JSON exporters
static/
  index.html                SPA shell
  css/styles.css            styles (no build step)
  js/app.js                 SPA logic (hash routing, views, drawer, polling, downloads)
  favicon.svg
tests/                      stdlib unittest suite (92 tests) with local fake storefronts
```

### Tech choices

- **Flask + waitress** — tiny, dependency-light backend that serves both the API and the static SPA from
  one process on `127.0.0.1`.
- **httpx** with explicit per-request delays/retries/robots logic rather than a black-box crawler, so
  every outbound request goes through one polite code path.
- **BeautifulSoup + lxml** for tolerant parsing of real-world HTML and XML sitemaps.
- **SQLite in WAL mode** — zero-setup persistence that survives restarts; the browser polls for progress.
- **No-build vanilla JS frontend** — nothing to compile; strict CSP (`script-src 'self'`), all scraped
  content escaped before rendering, remote images loaded with `referrerpolicy="no-referrer"`.

---

## Tests

```bash
python -m unittest            # whole suite, ~50 s, no network required
python -m unittest tests.test_integration -v
```

The suite uses only the standard library `unittest` and spins up local `FakeStore` HTTP servers that
imitate Shopify, WooCommerce (API and HTML-only), generic JSON-LD stores and robots rules, so it runs
offline and never touches real shops. It covers the robots parser, pricing/URL helpers, Shopify and
WooCommerce engines, HTML extraction and sitemap discovery, exporters, and full API integration
(detect → job → poll → products → exports → rerun/delete, robots enforcement, cancellation, failures).

The UI was additionally verified end-to-end in headless Chrome (138 checks: every view at desktop and
mobile widths, form validation, live progress, cancel/rerun/delete, filters, product drawer, all three
downloads, history filters, guide navigation, no console errors), and a live scrape against
`box2pac.com` confirmed the WooCommerce HTML fallback extracts real variations (69 variants across 6
products).

---

## Troubleshooting

| Symptom | Meaning / fix |
| --- | --- |
| Detect says "…disallowed by robots.txt" | The site's robots file forbids automated access. Respect it, or seek written permission from the store. |
| Job fails with "No product pages could be discovered" | No sitemap or crawlable product links were found. Try forcing Shopify or WooCommerce mode, or enter a specific catalog URL. |
| WooCommerce variants lack prices | The HTML fallback was used, or "Fetch variant details from product pages" was off. In HTML mode only the variations embedded in the page can be read. |
| Generic crawl misses products | The store renders its catalog client-side or hides it from sitemaps. Forcing the platform that matches the store, or entering a specific catalog URL, may help. |
| Job interrupted by restart | The server stopped while the job was queued/running; interrupted jobs are marked failed on startup so nothing looks stuck. Use *Run again*. |
| No products in export | The job is still running or collected nothing. Wait for the first products or read the log. |
| Port 5000 already in use | Start with another port: `PORT=5050 python app.py` (PowerShell: `$env:PORT=5050; python app.py`). |
