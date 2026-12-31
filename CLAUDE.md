# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Repository shape

Three-app monorepo. They are deployed independently behind separate hostnames; the two frontends share **one** API but have different CORS origins, bundles, and security postures.

- [backend/](backend/) — FastAPI + MongoDB (Motor + Beanie) + Redis + Celery. Single API serving both user and admin under `/api/v1/user/*` and `/api/v1/admin/*`. WS at `/ws/user/{user_id}`, `/ws/marketdata`, `/ws/admin`.
- [frontend-user/](frontend-user/) — Next.js 14 App Router, port 3000. Customer-facing.
- [frontend-admin/](frontend-admin/) — Next.js 14 App Router, port 3001. Super-admin panel, indexed `noindex,nofollow`, axios client always sends `X-Admin-Api-Key`.

## Commands

### Mac quickstart (daily run)

The README's run instructions are Windows/PowerShell. Mac equivalents — three terminals:

```bash
# Terminal 1: Redis (Homebrew)
redis-server --port 6379                              # or: brew services start redis

# Terminal 2: MongoDB (if not already running)
brew services start mongodb-community                 # only if installed via brew

# Terminal 3: Backend
cd /Users/tarundewangan/Downloads/Projects/saudasaacha/backend
source .venv/bin/activate
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload

# Sanity check:
redis-cli ping                                        # → PONG
curl http://127.0.0.1:8000/health                     # → {"data":{"status":"ok",...}}
```

### Backend ([backend/](backend/))

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                  # then edit JWT_SECRET, ADMIN_API_KEY
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

# Workers (separate terminals):
celery -A app.workers.celery_app worker -l info
celery -A app.workers.celery_app beat -l info

# Lint / format / type-check (config in pyproject.toml):
ruff check app/
ruff format app/
mypy app/

# Tests — `backend/tests/` currently holds one end-to-end test (segment settings).
# CI runs pytest only if backend/tests/**/*.py is present.
pytest -q
pytest -q tests/test_segment_settings_end_to_end.py::test_name
```

### Operational scripts ([backend/scripts/](backend/scripts/))

One-shot maintenance scripts, run with `python -m scripts.<name>` from `backend/` after `source .venv/bin/activate`:

- `reseed_super_admin.py` — re-create / reset the super admin account.
- `create_test_user.py` — bootstrap a user for local UX checks.
- `reset_user_margins.py` — clear margin state on a user (manual recovery).
- `backfill_position_opened_side.py`, `fix_bogus_proceeds_credits.py` — historical data-fix migrations; check the docstring before running.

MongoDB **replica set is required for transactions** in Phase 4+; a single node works for Phase 1. Default super admin: `admin@sachchasauda.com` / `Admin@123` (deliberately still the pre-rename address — see `SEED_SUPER_ADMIN_EMAIL` in `backend/app/core/config.py`) — admin login requires 2FA, so enroll via the user app first.

### Frontends ([frontend-user/](frontend-user/), [frontend-admin/](frontend-admin/))

Both use identical scripts (only the port differs — 3000 vs 3001):

```bash
cp .env.example .env.local      # admin: set NEXT_PUBLIC_ADMIN_KEY = backend ADMIN_API_KEY
npm install
npm run dev          # next dev
npm run build        # next build
npm run lint         # next lint (non-blocking in CI)
npm run type-check   # tsc --noEmit
```

### Deploy

[scripts/deploy.sh](scripts/deploy.sh) is the on-server deploy script — it diffs `HEAD` against `origin/main` and only restarts the affected piece (backend systemd unit, PM2 frontend, nginx). Force everything with `FORCE_FULL=1 bash scripts/deploy.sh`. See [deploy/README.md](deploy/README.md) for one-time EC2 setup (passwordless sudo for systemctl/nginx). The matching `.github/workflows/deploy.yml` (Actions → SSH → EC2 → `deploy.sh`) is referenced in [deploy/README.md](deploy/README.md) but is not currently checked into this tree — verify on the deployment host before assuming CI auto-deploys.

## Architecture: things that aren't obvious from the file tree

### B-Book broker model (load-bearing)

All trades match **internally**. External APIs (Zerodha Kite, Infoway, Angel One) are price-feed only — orders are never routed out. Anywhere you see logic that resembles "send order to exchange," it's wrong. [backend/app/services/matching_engine.py](backend/app/services/matching_engine.py) is the source of truth.

- Market orders: fill immediately at LTP via `execute_market_order`.
- Limit / SL / SL-M orders: parked `OPEN`, picked up by `pending_order_poller` (1.5 s interval, started in [main.py](backend/app/main.py) lifespan).
- Position close: FIFO-match opposite fills (see commit `c510da2`).

### Money is Decimal128 end-to-end

`bson.Decimal128` on the wire and in MongoDB. [backend/app/utils/decimal_utils.py](backend/app/utils/decimal_utils.py) is the **only** place floats are tolerated, and only at the I/O boundary. Do not introduce float math in services.

### Settings hierarchy

`GLOBAL → TEMPLATE → USER OVERRIDE` — highest wins. Resolver lives in `services/segment_settings_service.py` and caches per `(user_id, segment_type)` in Redis with 5-min TTL. When changing settings logic, invalidate that cache key.

### Background loops (started in `main.py` lifespan, not Celery)

These are long-running asyncio tasks held on `app._*_task`. They must start and stop cleanly:

| Task | File | Interval | What it does |
|------|------|----------|--------------|
| `market_tick` | `services/market_data_service.py` | 1 s | Mock/feed tick loop |
| `pending_order_poller` | `services/matching_engine.py` | 1.5 s | Fires LIMIT/SL-M when trigger hits |
| `risk_enforcer_loop` | `services/risk_enforcer.py` | 1 s | Margin-call / stop-out / ledger breach → notify or auto-squareoff |
| `expiry_cleanup_loop` | `services/expiry_cleanup.py` | 1 h | Drops day-after-expiry instruments from watchlists, Zerodha ticker, Instrument collection |
| `pnl_sharing_scheduler` | `services/pnl_sharing_service.py` | 5 min | Auto-settles ACTIVE+AUTO P&L sharing agreements at period close (DAILY/WEEKLY/MONTHLY); MANUAL agreements unaffected. Handles both `PNL_AND_BROKERAGE` (default) and `BROKERAGE_ONLY` (`sharing_pnl=0`) agreement types. |
| Zerodha boot | inline `_zerodha_boot` | once | Cache-warm NSE/NFO/MCX + connect WS pool |
| Infoway start | inline | once | Forex/crypto/metals/energy feed; off unless `INFOWAY_API_KEY` set and `INFOWAY_AUTO_CONNECT=true` |

Without `risk_enforcer_loop`, the Risk Management settings on the admin page do nothing automatically.

**In production these do NOT run inside the HTTP service.** The feed leader is
one asyncio loop = one core, and sharing a gunicorn worker with request load
meant `_overlay_pass` dropped ~96% of its tokens at the 2.5 s deadline
(`market_tick_pass_deadline late=856 of=890`). Prod therefore runs
`saudasaacha-backend` with `RUN_FEED_LOOP=false` plus two dedicated units,
`saudasaacha-feed-main` (`FEED_GROUP=main`, Zerodha, :8001) and
`saudasaacha-feed-global` (`FEED_GROUP=global`, Binance/Infoway/MetaAPI,
:8002) — templates in [deploy/systemd/](deploy/systemd/). Consequences:

- `deploy.sh` must restart both feed units; they are plain uvicorn, so a
  SIGHUP reload re-imports nothing and would leave them on the old code.
- A dev box keeps the default `FEED_GROUP=all` / `RUN_FEED_LOOP=true`, where
  the feed still rides a gunicorn worker. Don't assume the split exists.
- `_risk_shard_admit` hard-excludes any process holding a feed lock, so risk
  shards stay on the HTTP workers. `RISK_SHARDS` is still capped by
  `WEB_CONCURRENCY`, not by the total process count.
- Tokens the catalogue subscribed (not ones anybody is watching) ride a
  1-in-`_COLD_EVERY` rotation; a viewer's request promotes one immediately.
  `subscribed=788 cold=782` is normal, not a stuck feed.

### Two-token auth

User JWT and admin JWT are **separate audiences** with separate login endpoints ([backend/app/core/dependencies.py](backend/app/core/dependencies.py)). Admin requests must satisfy **all**: valid JWT with admin role + `X-Admin-Api-Key` header + IP in `ADMIN_IP_WHITELIST` (when set) + 2FA. Tokens carry role inside the JWT but the user is always re-fetched from DB per request, so blocking an account takes effect immediately.

- 15-min access / 7-day refresh; refresh tokens use a Redis allow-list keyed by JTI; logout deletes the JTI; refresh rotates JTI.
- Login lockout was disabled (commit `a923202`) — `auth_service` always allows attempts.

### WebSocket fanout

Multiple FastAPI instances stay in sync via Redis pub/sub channels: `user:{id}`, `market:tick`, `admin:events`. If you add a new realtime event, publish through Redis — don't broadcast direct from one instance.

Known `admin:events` event types (consumed by [frontend-admin/components/common/AdminWsBridge.tsx](frontend-admin/components/common/AdminWsBridge.tsx)):

- `position_update` / `order_update` / `wallet_update` / `deposit_update` / `withdrawal_update` / `kyc_update` — existing events; each invalidates the matching admin React Query keys.
- `pnl_sharing_update` — published from the matching-engine close path when a closed Position has a user whose broker has an active sharing agreement. Bridge invalidates `["pnl-sharing"]` query keys so the SharingCard refetches live.

### Frontend axios + React Query patterns

- Both apps use a shared axios client ([frontend-user/lib/api.ts](frontend-user/lib/api.ts), [frontend-admin/lib/api.ts](frontend-admin/lib/api.ts)) with single-flight refresh on 401 and uniform `ApiError` unwrap. The admin client always attaches `X-Admin-Api-Key` from `NEXT_PUBLIC_ADMIN_KEY`.
- Trade UI has hard-won flicker handling: optimistic merge on order placement, polling paused for ~3 s after an optimistic update (commits `6da10cb`, `0be5a0d`, `891d668`). Don't add a post-success `queryClient.invalidateQueries` for trades — it re-introduces the 1 s flicker.

### Sharding-ready collections

`orders`, `trades`, `wallet_transactions`, `audit_logs`, `notifications` carry compound `(user_id, …)` indexes appropriate for a `user_id` shard key. `audit_logs` has a 1-year TTL via `expires_at`.

### Bootstrap seeding

`RUN_SEED_ON_STARTUP=true` (default) runs idempotent seed on every boot: super admin, 20 segment-settings rows, 4 templates (Bronze/Silver/Gold/VIP), default brokerage plan, company bank, deposit/withdrawal rules, platform settings, NSE holidays. Safe to disable in tests via env.

### Settlement outstanding (negative-balance recovery)

When a stop-out force-close cannot fully debit the realized loss from the user's wallet (loss exceeds `available_balance + credit_limit`), the unrecoverable shortfall accrues to `Wallet.settlement_outstanding`. Wallet's `available_balance` floors at 0 — never goes negative. Recovered automatically against the user's next `DEPOSIT` (deducted before crediting available_balance).

- Force-close path uses [`wallet_service.force_debit`](backend/app/services/wallet_service.py); regular trades still respect `InsufficientFundsError`.
- Force-close is distinguished by `Order.is_squareoff = True` (set by `risk_enforcer._squareoff_position` and propagated through to the matching engine).
- Two new audit transaction types: `SETTLEMENT_OUTSTANDING_BOOKED` (accrual) and `SETTLEMENT_OUTSTANDING_RECOVERY` (recovered from deposit).
- User wallet UI shows the outstanding amount in red when > 0; admin user-detail page mirrors it.

### Renaming the brand (it has happened three times)

MarginPlant → SaudaSaacha → SachchaSauda → RIZING BULL. Each pass left
stragglers, always in the same four shapes, so sweep for all of them:

- `SachchaSauda` — the obvious one.
- `SACHCHASAUDA` — a footer watermark and two shell env-var prefixes.
  A case-sensitive grep misses these.
- `sachchasauda\.com` **regex-escaped**, in `download/page.tsx` and
  `DownloadClient.tsx`. A literal search for the domain misses them, and
  they decide platform-vs-tenant, so a miss silently turns the platform
  host into an unrecognised tenant.
- derived strings nobody re-reads: report filenames, the TOTP issuer,
  PDF headers, the mobile user-agent token.
- **abbreviations.** `MP Admin` — MarginPlant's initials — survived all
  three renames and was still the admin PWA's `short_name` and iOS
  home-screen title, because no search for a brand NAME can find it.
  Grep the initials of every brand this has ever been.

Two things deliberately do NOT move:

- **Infra identifiers.** `/opt/saudasaacha`, the systemd units, PM2 app
  names, the nginx conf, the TLS cert dir and `saudasaacha-*-branded-domain.sh`
  all exist on the live box under those names. Renaming them here without
  migrating the server breaks the next deploy.
- **`SEED_SUPER_ADMIN_EMAIL`.** The seed finds the super admin BY that
  address, so repointing it creates a second one rather than renaming the
  live account.

The platform apex is listed in FIVE places, and a host missing from any
of them is treated as a tenant's branded domain rather than the
platform: `middleware.ts`, `app/layout.tsx`, `lib/branding-context.tsx`,
`download/page.tsx` and `DownloadClient.tsx` — the last two as REGEXES,
which is why a literal search for the domain misses them. nginx
`server_name` is the sixth.

When retiring a domain, delete its DNS BEFORE deploying the removal.
nginx falls back to the first server block across all of
`sites-enabled/`, and `sachchasauda-branded-*.conf` sorts ahead of
`saudasaacha` — so a retired apex that still resolves would be served a
TENANT's branded site, not a 404.

Brand assets all come from `frontend-user/public/icons/_gen_brand_assets.py`,
which writes both apps' tiles, favicons, wordmarks and `BrandGlyph.tsx`
from one master. `backend/tests/test_brand_name.py` pins the derived
strings.

## Conventions

- Use `app.utils.decimal_utils.quantize_money` / `to_decimal` for money — never `float()`.
- Indian-format validators (PAN, IFSC, Aadhaar with Verhoeff, mobile, GST) live in [backend/app/utils/validators.py](backend/app/utils/validators.py). Reuse rather than re-implement.
- Market-hours / IST helpers in [backend/app/utils/time_utils.py](backend/app/utils/time_utils.py). Use `now_utc()` for timestamps; UI converts to IST at the edge.
- Frontend tokens are stored in `localStorage` (see `STORAGE_KEYS` in `lib/constants.ts`); the auth Zustand store persists and hydrates from there.
- Tailwind theme is locked: `#0a0a0a` bg, `#10b981` buy/profit, `#ef4444` sell/loss. Don't drift.
