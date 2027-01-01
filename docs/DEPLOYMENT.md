# Deployment and operations

## Components

| Piece | Runs as | Needs |
|---|---|---|
| API | `uvicorn main:app --host 0.0.0.0 --port $PORT` from `backend/` | Python 3.12+, `pip install -r requirements.txt` |
| Worker (optional) | `celery -A tasks worker -B --loglevel=info` from `backend/` (`-B` adds the 6-hourly fallback sync) | Redis (`REDIS_URL`). Without `REDIS_URL` the API runs syncs itself in a background thread, and refreshes a stale linked account when the portfolio is opened, so no paid worker is required to start. |
| Database | Supabase Postgres (`DATABASE_URL`) | Tables are created and locked down at startup |
| Document reader | On the server (default), or Claude (`ANTHROPIC_API_KEY`) | Reads uploads for subscription detection; see [Document reader](#document-reader). Uploads run on the worker, or in a background thread without one. `IMPORT_DAILY_LIMIT` (default 20 per user per day, ×5 on Pro) caps the work. |
| App | Expo / EAS builds; web via `npx expo export --platform web` | `EXPO_PUBLIC_API_URL` |

## Render

| Service | Type | Build command | Start / publish |
|---|---|---|---|
| `mmm-api` | Python web service, `PYTHON_VERSION=3.12.7` | `cd backend && pip install -r requirements.txt` | `cd backend && uvicorn main:app --host 0.0.0.0 --port $PORT` |
| `mmm-web` | Static site | `npm ci && npx expo export --platform web` | publish `dist`; add a rewrite rule `/*` → `/index.html` (the web app is a single-page app) |

The API adds baseline security headers to every response and hides `/docs`, `/redoc` and `/openapi.json` when `APP_ENV=production`. Set the `mmm-api` health check path to `/` in Render.

`render.yaml` describes both services (build and start commands, health check, rewrite rule, web headers and the names of the API's environment variables, with `sync: false` for secrets). Creating a Blueprint from it in Render does not adopt services that already exist, so check Render's current docs before linking it to the live ones: a mismatch can create duplicates instead.

`EXPO_PUBLIC_API_URL` on `mmm-web` is read at **build** time, so redeploy the site after changing it. Add
the site's URL to `ALLOWED_ORIGINS` on `mmm-api`.

**Custom domain:** the web app is served at `mmm.richesdigitalventures.com` — a CNAME from `mmm` to
`mmm-web-0p2b.onrender.com`, added under the static site's Settings → Custom Domains.

**Sign-in:** the app uses the Riches Digital Ventures production Clerk instance (`clerk.richesdigitalventures.com`,
shared with Riches Analytics). The publishable key is built into `constants/config.ts`; the API needs the same
key in `CLERK_PUBLISHABLE_KEY` and `https://mmm.richesdigitalventures.com` in `CLERK_AUTHORIZED_PARTIES`.
Production Clerk keys only work on the instance's domain and its subdomains, so the `onrender.com` URL shows
the sign-in page but can't sign in. The API's own repo-root `package.json` is the Expo app,
so a Node web service pointed at the repo root can't run anything; that's why the API is a Python service.

### Why sign-in and password emails don't say "KaventaFi"

Sign-in codes and password emails are sent by Clerk, not by this repo, and the Riches Digital Ventures Clerk
instance is shared by every app that uses it. Their sender name, subject and body come from the instance's
**Customization → Emails** templates and its **Application name** (Clerk dashboard → Configure → Customization), which
apply to all apps at once. If those still name DFS Riches, the emails will say so whichever app asked for them.
Fix, in the Clerk dashboard (no code change):

1. Set the instance's application name to a neutral brand ("Riches Digital Ventures") and edit the *Verification code*
   and *Reset password code* templates to use `{{app.name}}` instead of a product name.
2. For emails that say KaventaFi specifically, the app needs its **own Clerk instance** (own users, own
   publishable key and `CLERK_PUBLISHABLE_KEY`). That ends single sign-on with Riches Analytics, so decide that first.

## Environment variables

`backend/.env.example` lists all of them with comments. For production (`APP_ENV=production`):

- **Required:** `DATABASE_URL`, `CLERK_PUBLISHABLE_KEY`, `ALLOWED_ORIGINS` (the web app origin),
  `CLERK_AUTHORIZED_PARTIES`.
- **Bank linking:** `PLAID_CLIENT_ID`, `PLAID_SECRET`, `PLAID_ENV=production`, `FERNET_KEY`, and
  `PLAID_WEBHOOK_URL=https://<api>/api/plaid/webhook` (without it Plaid sends no sync or login-expiry events).
  Institutions that sign in on their own site (OAuth, which includes several large brokerages) also need
  `PLAID_REDIRECT_URI` = the web app's `/portfolio` URL, registered in Plaid's dashboard. Without Plaid, link
  routes answer 503 and the app hides the connect card. Linking runs on the web app; the iOS/Android apps point
  to it until Plaid's native SDK is added in a development build.
- **Rate limiting:** `TRUSTED_PROXY_HOPS` (default 1, right for Render alone; 2 behind Cloudflare + Render). Set
  `TRUST_CLOUDFLARE=1` only if the API is reachable through Cloudflare alone.
- **No money movement:** the Plaid Transfer (ACH) routes were removed; adding them back needs legal review first.
- **Market data:** `TIINGO_API_KEY`, which needs a commercial plan for redistribution to end users and the
  fundamentals add-on for statements. Also `SP500_AGGREGATES_FILE`, a licensed benchmark dataset.
- **Pro:** `STRIPE_SECRET_KEY`, `STRIPE_PRICE_ID`, `STRIPE_WEBHOOK_SECRET`, `BILLING_RETURN_URLS`,
  `PRO_PRICE_DISPLAY` (optional), `REVENUECAT_WEBHOOK_AUTH` (store purchases), `GRACE_DAYS`.
- **Never set in production:** `REQUIRE_SIGN_IN=0` (the API refuses to start) and `MARKET_DATA_MODE=demo`
  (allowed, but it serves fictional data).

Secrets belong in the host's secret store (e.g. Render → Environment), never in the repo or the app bundle.
Only `EXPO_PUBLIC_*` values reach the client, and the only one is the API URL.

**Database (Supabase):** user data (tracked subscriptions, linked accounts) must live in Postgres. Without
`DATABASE_URL` the API falls back to SQLite on the instance's disk, which Render wipes on every deploy and
restart.

1. Create a Supabase project in a US East region (closest to the API in Render's Ohio region).
2. Project → **Connect** → **Session pooler** → copy the URI and put the database password in it. Don't use
   the "Direct connection" string: it's IPv6-only, and Render can't reach it. The transaction pooler (port
   6543) also works; `database.py` turns off prepared statements for it.
3. Set it as `DATABASE_URL` on `mmm-api`. On start the API creates its tables and turns on row-level
   security for each one, so Supabase's public REST API (reachable with the project's anon key) returns no
   rows. The API connects as the table owner, which RLS doesn't restrict. Don't add RLS policies for `anon`
   or `authenticated`: the app never reads the database directly.

## Document reader

`DOCUMENT_READER` picks the engine: `auto` (default: Claude when `ANTHROPIC_API_KEY` is set, else local),
`claude`, or `local`.

| Upload | Local, base install | Local + `requirements-ocr.txt` | Claude |
|---|---|---|---|
| CSV export | ✓ | ✓ | ✓ (parsed locally either way) |
| PDF downloaded from the bank (has a text layer) | ✓ | ✓ | ✓ |
| Scanned PDF | — | ✓ (first `OCR_MAX_PAGES`, default 10) | ✓ |
| Receipt / statement photo | — | ✓ | ✓, best on crumpled or badly lit photos |

Local OCR is EasyOCR on PyTorch (CPU). It keeps documents on the server and has no per-call cost, but it
needs memory: measured with PyPI's GPU build of PyTorch, the process sits at about 1.3 GB once the models are
loaded and peaks around 1.5-2 GB while reading a photo (about 5 s on 2 CPU threads). The CPU-only build
`requirements-ocr.txt` installs should be smaller, but plan for **2 GB of RAM**: Render's free (512 MB) and
Starter plans will run out of memory and restart the API on the first photo. To enable it on Render:

1. Move the API to a plan with at least 2 GB (or run uploads on a worker that has it, with `REDIS_URL`).
2. Build command: `cd backend && pip install -r requirements.txt -r requirements-ocr.txt && python -c "import easyocr; easyocr.Reader(['en'], gpu=False, model_storage_directory='models')"`
   (the second part downloads the ~100 MB of model weights during the build instead of on the first photo).
3. Set `OCR_MODEL_DIR=models` (relative to `backend/`) and optionally `OCR_THREADS` (default 2).

`GET /api/imports` reports `reads_photos`, which the app uses to enable or disable the photo buttons.

## Database migrations

`Base.metadata.create_all()` creates missing tables at startup (including `tracked_subscriptions`) but never
alters existing ones. For a
database created before this release:

```bash
psql "$DATABASE_URL" -f backend/migrations/001_portfolio_and_billing.sql        # idempotent
psql "$DATABASE_URL" -f backend/migrations/002_plaid_sync_status.sql            # linked-account sync status
psql "$DATABASE_URL" -f backend/migrations/003_holdings.sql                    # current holdings (opening balances)
psql "$DATABASE_URL" -f backend/migrations/004_manual_entry.sql                # hand-entered holdings, receipt/statement imports
# rollback (newest first):
psql "$DATABASE_URL" -f backend/migrations/004_manual_entry.down.sql
psql "$DATABASE_URL" -f backend/migrations/003_holdings.down.sql
psql "$DATABASE_URL" -f backend/migrations/002_plaid_sync_status.down.sql
psql "$DATABASE_URL" -f backend/migrations/001_portfolio_and_billing.down.sql
```

Before migrating, take a backup (Supabase → Database → Backups). Supabase's daily backups, and point-in-time
recovery on paid plans, cover accidental data loss afterwards. Before the next schema change, adopt Alembic: the SQL file shows
the shape to start from.

## Billing setup

**Web (Stripe)**
1. Create a Product and a recurring Price, then set `STRIPE_PRICE_ID`. Pricing lives in Stripe, not in code.
2. Add a webhook endpoint at `https://<api>/api/billing/webhook/stripe` for `checkout.session.completed`
   and `customer.subscription.created`, `.updated` and `.deleted`. Set `STRIPE_WEBHOOK_SECRET`.
3. Enable the Customer Portal (cancel, update payment method).
4. Add the app's return scheme to `BILLING_RETURN_URLS` (`kaventafi://`).

**iOS and Android (RevenueCat)**

App Store and Play rules generally require in-app purchase for digital subscriptions bought inside the app.
1. Create the products in App Store Connect and Play Console, then an entitlement "pro" in RevenueCat.
2. In the app, add `react-native-purchases` (this requires a development build) and call
   `Purchases.logIn(<Clerk user id>)` so webhook `app_user_id` values match API users.
3. Point the RevenueCat webhook at `https://<api>/api/billing/webhook/revenuecat` with an Authorization
   value, and set the same value in `REVENUECAT_WEBHOOK_AUTH`.

Both paths write the same `subscriptions` row. Duplicate events are recorded once (`billing_events`), and
older events can't overwrite newer state. "Restore purchase" calls `POST /api/billing/sync`, which re-reads
Stripe directly, for a webhook that never arrived.

## Data provider report

| Need | Source now | Status and licensing |
|---|---|---|
| Daily prices, splits, distributions | Tiingo EOD (`providers/tiingo.py`) | Works with `TIINGO_API_KEY`. Redistribution in a commercial app needs Tiingo's commercial license. Data is end-of-day and labeled "delayed". |
| Annual fundamentals | Tiingo Fundamentals add-on | The adapter is written. Its **data codes are unverified against a live subscription**; check them against `/tiingo/fundamentals/definitions`. Unknown codes yield "Not available", never zero. |
| Annual fundamentals (free alternative) | SEC EDGAR XBRL company facts (`providers/edgar.py`) | Opt-in with `FUNDAMENTALS_PROVIDER=edgar` and `SEC_USER_AGENT` (the SEC's declared-contact rule; limit 10 requests/second). Public filings, US 10-K filers only, figures as filed. Prices still need Tiingo. Not yet validated against live filings. |
| Analyst consensus estimates | **None** | No licensed source is configured, so projected-growth rows say so. Add an `Estimates` provider (e.g. FactSet, S&P, Zacks) when one is licensed. |
| S&P 500 aggregates (FCF and DPS per index share, ROIC) | `SP500_AGGREGATES_FILE` | **Needs a licensed dataset** (S&P DJI index data, or aggregates built from a licensed fundamentals universe point-in-time). Without it, live mode marks the benchmark unavailable. |
| S&P 500 total return | SPY adjusted close via Tiingo | A total-return proxy, net of the 0.0945% expense ratio. Licensing the S&P 500 TR index directly would remove the tracking difference. |
| Brokerage holdings and transactions | Plaid Investments | 24 months of history. Shares held before the history starts are recovered as an opening balance from `/investments/holdings/get` (today's holding minus what the transactions explain, valued at the first day's close; purchase dates and prices before then are unknown). If holdings haven't synced yet, or can't explain the history, sales of earlier shares and dividends on them are left out and reported in the app's notes, never valued as a short position. |
| Demo | `providers/demo.py` | Fictional companies, an illustrative benchmark and a sample portfolio, always labeled "Demo data · not market data" |

Freshness: provider responses are cached (prices 6h, fundamentals 24h, search 24h). A failed refresh serves
the last good copy, marked **stale** in the app. Every response carries `provenance` (source, retrieval
time, demo or stale flags, license note).

## Launch checklist

1. Supabase backup → run migration 001 (only for a database created before that release).
2. Set production environment variables. Confirm `GET /` and `GET /api/health/db` respond.
3. Configure Clerk (production instance) and add sign-in to the app (see LAUNCH_REPORT.md, outstanding work).
4. Configure Stripe and/or RevenueCat. Send a test webhook and confirm the `billing_events` row and the
   `/api/me` plan.
5. Load a licensed `SP500_AGGREGATES_FILE`. Verify the Tiingo fundamentals mapping on 5–10 known tickers
   against filings.
6. Legal review of `app/disclosures.tsx`, plus terms and a privacy policy (DFS-Riches `docs/legal/` is a
   template to start from).
7. Monitoring: platform health check on `/`, error reporting (Sentry or similar; not yet wired), and alerts
   on 5xx rate and webhook failures.
8. Scale-out: the rate limiter is per process. With more than one instance, move counters to Redis.

## KaventaFi's own Clerk and Supabase

KaventaFi no longer shares auth or storage with other projects:

- **Clerk:** application `KaventaFi` (`app_3LNiHJF4mJovvsDkwoz6ytuWBbx`), development instance only so far. For local work set
  `EXPO_PUBLIC_CLERK_PUBLISHABLE_KEY=pk_test_bG92aW5nLW1hbGFtdXRlLTY2Ny5jbGVyay5hY2NvdW50cy5kZXYk` and the same value as
  `CLERK_PUBLISHABLE_KEY` on the API. A production instance needs a domain you own (Clerk creates it, then you add its DNS records);
  The production instance (`ins_3LNiqz2g5yPaCA35OogSWBAVUUZ`) is on `kaventafi.richesdigitalventures.com`, publishable key
  `pk_live_Y2xlcmsua2F2ZW50YWZpLnJpY2hlc2RpZ2l0YWx2ZW50dXJlcy5jb20k` (see `get_domain_status` for the verified value).
  Add these CNAMEs at the DNS provider, then wait for Clerk to verify:
  `clerk`→`frontend-api.clerk.services`, `accounts`→`accounts.clerk.services`, `clkmail`→`mail.eftp4sy0d337.clerk.services`,
  `clk._domainkey`→`dkim1.eftp4sy0d337.clerk.services`, `clk2._domainkey`→`dkim2.eftp4sy0d337.clerk.services`
  (each as `<name>.kaventafi.richesdigitalventures.com`). Once verified, make the `pk_live_` key the default in
  `constants/config.ts`, set it as `CLERK_PUBLISHABLE_KEY` on the API, and add the site to `CLERK_AUTHORIZED_PARTIES`.
  Until then `constants/config.ts` still defaults to the shared Riches Digital Ventures key.
- **Supabase:** project `MMM Db East` (`bmdpiszlwaqhuwzbexjf`, us-east-2) holds only this app's tables. Use its session-pooler
  connection string as `DATABASE_URL`. The Supabase CLI/MCP cannot rename a project; rename it to `KaventaFi` in the dashboard.
- **Not renamed:** the Render services (`mmm-api`, `mmm-web`) and the `mmm.richesdigitalventures.com` domain are live
  infrastructure; rename or re-point them when the new domain is chosen.
