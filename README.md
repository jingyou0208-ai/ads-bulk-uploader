# Ads Bulk Uploader

A small self-hosted web tool for Meta (Facebook / Instagram) ads, built with FastAPI, Redis and Postgres in Docker.

| Page | What it does |
|---|---|
| **Create new** `/bulk-upload` | Upload images or videos and create one campaign per file, one ad set per keyword group, and the ads (copy, headline, message template) in one go. Campaigns are created **paused**. |
| **Duplicate** `/duplicate` | Copy existing ad sets as *existing post* ads, with a new audience, budget, age or start time. |
| **Copy Library** `/copy-library` | Saved copies, headlines, message-template names, keyword groups and exclusion audiences per ad account. |
| **FRIDAY** `/friday` | Performance dashboard: spend, cost per conversation, retarget vs. prospecting, today's active budget. Password protected. |

Optional: a daily upload of yesterday's spend per account to a Google Sheet (through a Google Apps Script web app).

## Requirements

- Docker (Docker Desktop on Mac or Windows, or any Linux server with Docker Compose)
- A Meta **System User access token** with `ads_management`, `ads_read`, `business_management`, `pages_show_list` and `pages_read_engagement`, and the ad accounts and Pages assigned to that System User

## Quick start

```bash
cp backend/.env.example backend/.env
# edit backend/.env: META_ACCESS_TOKEN, DB_PASSWORD (+ the same password in DATABASE_URL), FRIDAY_PASSWORD, FRIDAY_SECRET
docker compose up -d --build
```

Open http://localhost:8000/bulk-upload. The ad account list comes from your token.

## Settings (`backend/.env`)

| Key | Meaning |
|---|---|
| `META_ACCESS_TOKEN` | Required. Main System User token. |
| `EXTRA_META_TOKENS` | Tokens for ad accounts in other Businesses, comma-separated. Each request for those accounts uses the right token. |
| `ACCOUNT_PAGES` | Usual Facebook Page per ad account, `act_111:PAGEID,...`. If empty, the last Page picked is remembered. |
| `ACCOUNT_COUNTRIES` | Accounts not targeting Malaysia, e.g. `act_222:SG`. |
| `VERIFIED_ADVERTISER_ID` | MY/SG verified beneficiary and payer. If empty, copied from the account's newest ad set. |
| `GSHEET_WEBHOOK_URL`, `GSHEET_SECRET`, `GSHEET_ACCOUNTS` | Daily spend sheet (optional). |
| `FRIDAY_USERNAME`, `FRIDAY_PASSWORD`, `FRIDAY_SECRET` | Dashboard login. |

After changing `.env`, run `docker compose up -d` again. After changing code, add `--build`.

## Notes

- The server only listens on `127.0.0.1:8000`. Only the FRIDAY dashboard has a login, so do not expose the other pages to the internet without adding authentication and HTTPS in front.
- Saved data (Copy Library, template names, audiences, job state) lives in Redis; back up the `redis_data` volume.
- Never commit `backend/.env`.
