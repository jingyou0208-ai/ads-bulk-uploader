"""F.R.I.D.A.Y // AD INTEL — dashboard API routes."""
from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
import secrets
from datetime import date, datetime, timedelta, timezone
from typing import Optional

import redis as _redis_lib
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse, FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pathlib import Path
from pydantic import BaseModel

from app.config import settings
from app.services.meta_client import MetaClient

router = APIRouter()
_redis = _redis_lib.from_url(settings.REDIS_URL, decode_responses=True)
_client = MetaClient()
_bearer = HTTPBearer(auto_error=False)
_STATIC = Path(__file__).parent.parent.parent / "static"

# ── Auth ──────────────────────────────────────────────────────────────────────

_TOKEN_PREFIX = "friday:token:"
_TOKEN_TTL = 60 * 60 * 24 * 30  # 30 days


def _require_auth(creds: HTTPAuthorizationCredentials | None = Depends(_bearer)):
    if not creds:
        raise HTTPException(status_code=401, detail="Not authenticated")
    key = f"{_TOKEN_PREFIX}{creds.credentials}"
    if not _redis.exists(key):
        raise HTTPException(status_code=401, detail="Invalid or expired token")


class LoginRequest(BaseModel):
    username: str
    password: str


@router.post("/login")
def login(body: LoginRequest):
    if body.username != settings.FRIDAY_USERNAME or body.password != settings.FRIDAY_PASSWORD:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    token = secrets.token_hex(32)
    _redis.setex(f"{_TOKEN_PREFIX}{token}", _TOKEN_TTL, "1")
    return {"token": token}


@router.post("/logout")
def logout(creds: HTTPAuthorizationCredentials | None = Depends(_bearer)):
    if creds:
        _redis.delete(f"{_TOKEN_PREFIX}{creds.credentials}")
    return {"ok": True}


# ── Pages ─────────────────────────────────────────────────────────────────────

@router.get("", include_in_schema=False)
@router.get("/", include_in_schema=False)
def friday_dashboard():
    content = (_STATIC / "friday.html").read_text(encoding="utf-8")
    return HTMLResponse(content=content, headers={"Cache-Control": "no-store"})


@router.get("/login-page", include_in_schema=False)
def friday_login_page():
    content = (_STATIC / "friday_login.html").read_text(encoding="utf-8")
    return HTMLResponse(content=content, headers={"Cache-Control": "no-store"})


# ── Ad categorisation ─────────────────────────────────────────────────────────

import re as _re

# Audience written in a name: "Message 30D", "Engaged 180D", "2 PAGES (Message 90D)"
_AUDIENCE_RE = _re.compile(r'\b(messaged?|messaga|msg|engaged?|engagement|purchased?)\s*(\d+)\s*d\b', _re.IGNORECASE)
# "Facebook Exc Message 30D" names who is left out, so it is not the audience
_EXCLUSION_RE = _re.compile(r'\bexc(?:l|lude|luding)?\b.*?(?=\s[-–—]\s|$)', _re.IGNORECASE)
# Campaign events: 双11, 双十一, 11.11, 12.12
_EVENT_RE = _re.compile(r'双\s*(十[一二]|\d{1,2})|(?<![\d.])(\d{1,2})\.(\d{1,2})(?![\d.])')
# Lookalike audiences ("LAA Purchase 30D 2%-6%") are cold traffic, not retarget lists.
_LOOKALIKE_RE = _re.compile(r'\b(?:LAA|LAL|LLA|lookalike)\b.*?(?=\s[-–—]\s|$)', _re.IGNORECASE)
_KEY_AUDIENCES = {"Message 7D", "Message 14D"}


def _find_audience(name: str) -> str:
    m = _AUDIENCE_RE.search(name)
    if not m:
        return ""
    kind = m.group(1).lower()
    label = "Message" if kind.startswith(("mess", "msg")) else "Engaged" if kind.startswith("eng") else "Purchase"
    return f"{label} {int(m.group(2))}D"


def _find_event(name: str) -> str:
    for m in _EVENT_RE.finditer(name):
        if m.group(1):
            return "双" + {"十一": "11", "十二": "12"}.get(m.group(1), m.group(1))
        if m.group(2) == m.group(3) and 1 <= int(m.group(2)) <= 12:
            return f"{m.group(2)}.{m.group(3)}"
    return ""


def _categorize(ad_name: str, adset_name: str = "") -> tuple[str, bool, bool]:
    """Returns (category, is_key, is_retarget). The ad set name is checked before the ad name."""
    names = [_LOOKALIKE_RE.sub("", _EXCLUSION_RE.sub("", n)) for n in (adset_name, ad_name)]
    audience = next((a for a in map(_find_audience, names) if a), "")
    if not audience and "retarget" not in f"{ad_name} {adset_name}".lower():
        return "对外", False, False
    event = next((e for e in map(_find_event, names) if e), "")
    label = audience or "Other Retarget"
    return (f"{event} · {label}" if event else label), audience in _KEY_AUDIENCES, True


import re as _re

# Trailing suffixes to strip when identifying content name
_SUFFIX_RE = _re.compile(
    r'(\s*[–\-]\s*Copy\s+\d+|'           # – Copy N
    r'\s*[–\-]\s*\d{2}-\d{2,3}\+?|'     # – 45-65 / 40-65+
    r'\s*[–\-]\s*ALL'                     # – ALL
    r')+\s*$',
    _re.IGNORECASE,
)
_DATE_RE  = _re.compile(r'\b(\d{8})\b')   # e.g. 14042026

def _extract_content_name(ad_name: str) -> str:
    """Extract content identifier from ad name.

    Handles two naming formats:
      A) [prefix] - Message - ContentName [(tag)] [- age] [- ALL] [– Copy N]
      B) [prefix] - ContentName [(tag)] [- ALL] [– Copy N]   ← no 'Message -' delimiter

    For both, we find the content name as the meaningful segment before the (tag)
    or before the trailing ALL / age-range / Copy N suffixes.
    """
    # ── Bulk uploader names: name - 🔵Messenger/🟢WS - [Message -] type - copy - title - date - age - audience - ALL
    # The content is the title, the segment right before the 8-digit date.
    if _re.search(r'🔵Messenger|🟢WS', ad_name):
        parts = [p.strip() for p in ad_name.split(' - ')]
        for i, p in enumerate(parts):
            if i >= 2 and _re.fullmatch(r'\d{8}', p):
                return parts[i - 1]

    # ── Format A: has explicit 'Message -' or 'Sales -' delimiter ───────────
    m = _re.search(r'(?:Message|Sales)\s*-\s*(.*)', ad_name, _re.IGNORECASE)
    if m:
        rest = m.group(1).strip()
        if '(' in rest:
            before_paren = rest[:rest.index('(')].strip()
            parts = [p.strip() for p in _re.split(r'\s*-\s*', before_paren) if p.strip()]
            return parts[-1] if parts else before_paren
        rest = _SUFFIX_RE.sub('', rest).strip()
        parts = [p.strip() for p in _re.split(r'\s*-\s*', rest) if p.strip()]
        while parts and (_re.fullmatch(r'ALL', parts[-1], _re.I) or
                         _re.fullmatch(r'\d{2}-\d{2,3}\+?', parts[-1])):
            parts.pop()
        return ' - '.join(parts) if parts else rest

    # ── Format B: no delimiter — use the '(' tag as right-anchor ────────────
    if '(' in ad_name:
        before_paren = ad_name[:ad_name.index('(')].strip()
        # Strip trailing known noise: dates, RM budgets, routing codes (WSAP, Imm, etc.)
        parts = [p.strip() for p in _re.split(r'\s*-\s*', before_paren) if p.strip()]
        # Drop parts that look like: 8-digit date, "RM N", all-caps short codes ≤4 chars
        _NOISE = _re.compile(
            r'^(\d{8}|RM\s*\d+|[A-Z]{2,4}|\d{2}-\d{2,3}\+?|ALL)$', _re.IGNORECASE
        )
        meaningful = [p for p in parts if not _NOISE.match(p)]
        if meaningful:
            return meaningful[-1]

    # ── Fallback: strip trailing suffixes, return last meaningful segment ───
    cleaned = _SUFFIX_RE.sub('', ad_name).strip()
    parts = [p.strip() for p in _re.split(r'\s*-\s*', cleaned) if p.strip()]
    _NOISE = _re.compile(
        r'^(\d{8}|RM\s*\d+|[A-Z]{2,4}|\d{2}-\d{2,3}\+?|ALL)$', _re.IGNORECASE
    )
    meaningful = [p for p in parts if not _NOISE.match(p)]
    return meaningful[-1] if meaningful else (parts[-1] if parts else ad_name)


def _extract_ad_date(ad_name: str) -> str:
    """Return the first 8-digit date token found in the ad name, e.g. '14042026'."""
    m = _DATE_RE.search(ad_name)
    return m.group(1) if m else ""


def _extract_ai_content_name(ad_name: str) -> str:
    """Extract content name from AI bulk-upload ads.

    Pattern: AI [routing] - DDMMYYYY - [content_name] - [age_range] — [opening]
    e.g. 'AI Imm - 21072026 - 单图 手拿video6 - 40-65+ — NIL (no keywords)'
    Returns: '单图 手拿video6'
    """
    m = _re.match(r'^AI\s+\S+\s*-\s*\d{8}\s*-\s*(.*)', ad_name, _re.IGNORECASE)
    if not m:
        return ad_name
    rest = m.group(1)
    # Strip age range (e.g. '- 40-65+') and everything after (em-dash, opening tag)
    rest = _re.sub(r'\s*[-–—]\s*\d{2,3}[-–]\d{2,3}\+?\s*.*$', '', rest).strip()
    return rest if rest else ad_name


# ── API ───────────────────────────────────────────────────────────────────────

@router.get("/accounts")
def get_accounts(_=Depends(_require_auth)):
    """List all ad accounts accessible by the current Meta token."""
    accounts = _client.list_ad_accounts()
    return {"accounts": accounts}


@router.get("/campaigns")
def get_campaigns(account_id: str = Query(...), _=Depends(_require_auth)):
    return {"campaigns": _client.list_campaigns_brief(account_id)}


@router.get("/adsets")
def get_adsets(
    account_id: str = Query(...),
    campaign_id: str = Query(...),
    _=Depends(_require_auth),
):
    return {"adsets": _client.list_adsets_brief(account_id, campaign_id)}


class _DupItem(BaseModel):
    ad_id: str
    new_name: str

class _DuplicateRequest(BaseModel):
    account_id: Optional[str] = None  # account the source ads belong to; None → default account
    campaign_name: str
    adset_name: str
    daily_budget_rm: float
    source_adset_id: str   # ad set to copy targeting from
    items: list[_DupItem]  # [{ad_id, new_name}, ...]

@router.post("/duplicate-ads")
def duplicate_ads(body: _DuplicateRequest, _=Depends(_require_auth)):
    # 1. Create new campaign under the same account as the source ads
    try:
        campaign = _client.create_campaign(body.campaign_name, account_id=body.account_id)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to create campaign: {exc}")

    campaign_id = campaign["id"]

    # 2. Create new ad set by copying targeting from source
    try:
        adset = _client.create_adset_copy(
            body.source_adset_id,
            campaign_id,
            body.adset_name,
            body.daily_budget_rm,
        )
    except Exception as exc:
        cause = exc
        if hasattr(exc, 'last_attempt') and exc.last_attempt:
            cause = exc.last_attempt.exception() or exc
        raise HTTPException(status_code=500, detail=f"Failed to create ad set: {cause}")

    adset_id = adset["id"]

    # 3. Duplicate each selected ad into new campaign + ad set
    results, errors = [], []
    for item in body.items:
        try:
            r = _client.duplicate_and_rename_ad(
                item.ad_id,
                campaign_id,
                adset_id,
                item.new_name,
                account_id=body.account_id,
            )
            results.append(r)
        except Exception as exc:
            # Unwrap tenacity RetryError to surface the real Facebook API error
            cause = exc
            if hasattr(exc, 'last_attempt') and exc.last_attempt:
                cause = exc.last_attempt.exception() or exc
            logger.error("duplicate_and_rename_ad failed for %s: %s", item.ad_id, cause)
            errors.append({"ad_id": item.ad_id, "error": str(cause)})

    return {
        "campaign_id":   campaign_id,
        "campaign_name": body.campaign_name,
        "adset_id":      adset_id,
        "adset_name":    body.adset_name,
        "duplicated":    results,
        "errors":        errors,
    }


_CACHE_PREFIX = "friday:insights:"
_CACHE_TTL = 3600  # 1 hour


@router.get("/insights")
def get_insights(
    accounts: str = Query(..., description="Comma-separated act_ IDs"),
    date_from: str = Query(...),
    date_to: str = Query(...),
    _=Depends(_require_auth),
):
    account_ids = [a.strip() for a in accounts.split(",") if a.strip()]
    if not account_ids:
        raise HTTPException(status_code=400, detail="No account IDs provided")

    def load_account(aid: str) -> list[dict]:
        cache_key = f"{_CACHE_PREFIX}{aid}:{date_from}:{date_to}"
        cached = _redis.get(cache_key)
        if cached:
            ads = json.loads(cached)
        else:
            ads = _client.get_ads_for_friday(aid, date_from, date_to)
            # An empty result can be a failed fetch, so it is not kept for an hour.
            if ads:
                _redis.setex(cache_key, _CACHE_TTL, json.dumps(ads))
        for ad in ads:
            ad["account_id"] = aid
        return ads

    all_ads: list[dict] = []
    with ThreadPoolExecutor(max_workers=min(len(account_ids), 6)) as pool:
        for ads in pool.map(load_account, account_ids):
            all_ads.extend(ads)

    return _build_response(all_ads, account_ids)


@router.get("/active-budget")
def get_active_budget(
    accounts: str = Query(..., description="Comma-separated act_ IDs"),
    _=Depends(_require_auth),
):
    """Daily budget of everything delivering right now, split Retarget vs 对外.
    Counts each ad set that has at least one ACTIVE ad once (or its campaign once,
    for campaign budgets). Uses the same retarget rule as the spend breakdown."""
    import requests
    account_ids = [a.strip() for a in accounts.split(",") if a.strip()]
    base = "https://graph.facebook.com/v25.0"

    def load(aid: str) -> dict:
        """Cached 10 min per account; if Meta refuses (e.g. rate limit), fall back to the last good result."""
        hit = _redis.get(f"friday:ab:{aid}")
        if hit:
            return json.loads(hit)
        try:
            out = fetch(aid)
        except HTTPException as e:
            last = _redis.get(f"friday:ab:last:{aid}")
            if not last:
                raise
            logger.warning("active budget %s: using last good result (%s)", aid, e.detail)
            return {**json.loads(last), "stale": True, "error": str(e.detail)}
        out["as_of"] = datetime.now(timezone.utc).isoformat()
        _redis.setex(f"friday:ab:{aid}", 600, json.dumps(out))
        _redis.setex(f"friday:ab:last:{aid}", 7 * 86400, json.dumps(out))
        return out

    def fetch(aid: str) -> dict:
        out = {"retarget": 0.0, "cold": 0.0, "retarget_adsets": 0, "cold_adsets": 0, "lifetime_skipped": 0}
        seen_adsets, seen_camps = set(), set()
        url = f"{base}/{aid}/ads"
        params = {
            "access_token": settings.META_ACCESS_TOKEN,
            "fields": "name,adset{id,name,daily_budget,lifetime_budget},"
                      "campaign{id,name,daily_budget,lifetime_budget}",
            "filtering": json.dumps([{"field": "effective_status", "operator": "IN", "value": ["ACTIVE"]}]),
            "limit": 500,
        }
        while url:
            r = requests.get(url, params=params, timeout=60).json()
            if "error" in r:
                raise HTTPException(502, f"{aid}: {r['error'].get('message')}")
            for ad in r.get("data", []):
                adset, camp = ad.get("adset") or {}, ad.get("campaign") or {}
                if camp.get("daily_budget") or camp.get("lifetime_budget"):   # campaign budget
                    key, budget, seen = camp.get("id"), camp.get("daily_budget"), seen_camps
                    lifetime = camp.get("lifetime_budget")
                else:
                    key, budget, seen = adset.get("id"), adset.get("daily_budget"), seen_adsets
                    lifetime = adset.get("lifetime_budget")
                if not key or key in seen:
                    continue
                seen.add(key)
                if not budget:
                    if lifetime:
                        out["lifetime_skipped"] += 1
                    continue
                _, _, is_retarget = _categorize(ad.get("name", ""), adset.get("name", "") or camp.get("name", ""))
                side = "retarget" if is_retarget else "cold"
                out[side] += int(budget) / 100
                out[f"{side}_adsets"] += 1
            url, params = (r.get("paging") or {}).get("next"), None
        return out

    total = {"retarget": 0.0, "cold": 0.0, "retarget_adsets": 0, "cold_adsets": 0, "lifetime_skipped": 0}
    by_account, stale, oldest = [], [], ""
    with ThreadPoolExecutor(max_workers=min(len(account_ids), 6) or 1) as pool:
        for aid, part in zip(account_ids, pool.map(load, account_ids)):
            for k in total:
                total[k] += part[k]
            if part.get("stale"):
                stale.append({"id": aid, "as_of": part.get("as_of"), "error": part.get("error", "")})
            oldest = min(oldest or part.get("as_of", ""), part.get("as_of", "")) or oldest
            by_account.append({"id": aid, **part, "retarget": round(part["retarget"], 2), "cold": round(part["cold"], 2),
                               "total": round(part["retarget"] + part["cold"], 2)})
    total["by_account"] = by_account
    total["stale"] = stale
    total["as_of"] = oldest
    total["retarget"] = round(total["retarget"], 2)
    total["cold"] = round(total["cold"], 2)
    total["total"] = round(total["retarget"] + total["cold"], 2)
    return total


class _AdStatusRequest(BaseModel):
    accounts: dict[str, list[str]]   # {account_id: [ad_id, ...]}


@router.post("/ad-status")
def ad_status(body: _AdStatusRequest, _=Depends(_require_auth)):
    """Current delivery status of the given ads."""
    statuses: dict[str, str] = {}
    if body.accounts:
        with ThreadPoolExecutor(max_workers=min(len(body.accounts), 6)) as pool:
            for result in pool.map(lambda kv: _client.get_ad_statuses(kv[0], kv[1]), body.accounts.items()):
                statuses.update(result)
    return {"statuses": statuses}


class _PauseGroupRequest(BaseModel):
    ad_ids: list[str]


@router.post("/pause-group")
def pause_group(body: _PauseGroupRequest, _=Depends(_require_auth)):
    """Pause all ads in a group."""
    errors = []
    for ad_id in body.ad_ids:
        try:
            _client.pause_ad(ad_id)
        except Exception as exc:
            errors.append({"ad_id": ad_id, "error": str(exc)})
    return {"paused": len(body.ad_ids) - len(errors), "errors": errors}


@router.get("/daily-insights")
def get_daily_insights(
    ad_ids: str = Query(..., description="Comma-separated ad IDs"),
    account_id: str = Query(...),
    date_from: str = Query(...),
    date_to: str = Query(...),
    _=Depends(_require_auth),
):
    """Daily spend + messages for specific ad IDs (for Scale chart)."""
    ids = [i.strip() for i in ad_ids.split(",") if i.strip()]
    if not ids:
        raise HTTPException(status_code=400, detail="No ad IDs provided")
    rows = _client.get_daily_insights(account_id, ids, date_from, date_to)
    return {"rows": rows}


logger = logging.getLogger(__name__)


def _build_response(ads: list[dict], account_ids: list[str]) -> dict:
    total_spend = sum(a["spend"] for a in ads)
    total_messages = sum(a["messages"] for a in ads)
    total_impressions = sum(a["impressions"] for a in ads)
    total_purchases = sum(a["purchases"] for a in ads)
    total_new_contacts = sum(a.get("new_contacts", 0) for a in ads)
    total_comments = sum(a.get("comments", 0) for a in ads)

    cost_per_msg = round(total_spend / total_messages, 2) if total_messages else 0
    cpm = round((total_spend / total_impressions) * 1000, 2) if total_impressions else 0
    roas = round(sum(a["roas"] * a["spend"] for a in ads) / total_spend, 2) if total_spend else 0

    # Categorize
    retarget_spend = 0.0
    cold_spend = 0.0
    split = {"retarget": {"messages": 0, "new_contacts": 0}, "cold": {"messages": 0, "new_contacts": 0}}
    cat_map: dict[str, dict] = {}
    # content_map[category][content_name] → aggregated metrics
    content_map: dict[str, dict[str, dict]] = {}
    # ai_map[content_name] → aggregated metrics for AI bulk-upload ads
    ai_map: dict[str, dict] = {}
    # non_ai_map[content_name] → aggregated metrics for non-bulk-upload ads
    non_ai_map: dict[str, dict] = {}

    for ad in ads:
        cat, is_key, is_retarget = _categorize(ad["ad_name"], ad.get("adset_name", ""))
        logger.info(
            "AD [%s] adset=[%s] → cat=%s spend=%.2f",
            ad["ad_name"], ad.get("adset_name", ""), cat, ad["spend"],
        )
        if is_retarget:
            retarget_spend += ad["spend"]
        else:
            cold_spend += ad["spend"]
        side = split["retarget" if is_retarget else "cold"]
        side["messages"] += ad["messages"]
        side["new_contacts"] += ad.get("new_contacts", 0)

        imp = ad.get("impressions", 0)
        freq = ad.get("frequency", 0)

        # ── category-level aggregation ──
        if cat not in cat_map:
            cat_map[cat] = {"category": cat, "is_key": is_key, "is_retarget": is_retarget,
                            "spend": 0.0, "ads": 0, "messages": 0, "new_contacts": 0, "comments": 0, "purchases": 0,
                            "impressions": 0, "freq_x_imp": 0.0}
        cat_map[cat]["spend"] += ad["spend"]
        cat_map[cat]["ads"] += 1
        cat_map[cat]["messages"] += ad["messages"]
        cat_map[cat]["new_contacts"] += ad.get("new_contacts", 0)
        cat_map[cat]["comments"] += ad.get("comments", 0)
        cat_map[cat]["purchases"] += ad["purchases"]
        cat_map[cat]["impressions"] += imp
        cat_map[cat]["freq_x_imp"] += freq * imp

        # ── content-level aggregation ──
        content_name = _extract_content_name(ad["ad_name"])
        if cat not in content_map:
            content_map[cat] = {}
        if content_name not in content_map[cat]:
            content_map[cat][content_name] = {
                "content": content_name,
                "date": _extract_ad_date(ad["ad_name"]),
                "thumbnail_url": ad.get("thumbnail_url", ""),
                "ads": 0,
                "spend": 0.0, "messages": 0, "new_contacts": 0, "comments": 0, "purchases": 0,
                "impressions": 0, "freq_x_imp": 0.0, "roas_x_spend": 0.0,
            }
        g = content_map[cat][content_name]
        g["roas_x_spend"] += ad.get("roas", 0) * ad["spend"]
        g["spend"]       += ad["spend"]
        g["ads"]         += 1
        g["messages"]    += ad["messages"]
        g["new_contacts"] += ad.get("new_contacts", 0)
        g["comments"] += ad.get("comments", 0)
        g["purchases"]   += ad["purchases"]
        g["impressions"] += imp
        g["freq_x_imp"]  += freq * imp

        # ── AI bulk-upload aggregation ──
        if _re.match(r'^AI\s+', ad["ad_name"], _re.IGNORECASE):
            ai_name = _extract_ai_content_name(ad["ad_name"])
            # Extract the "opening" — part after the em-dash
            opening_m = _re.search(r'[–—]\s*(.*)', ad["ad_name"])
            opening = opening_m.group(1).strip() if opening_m else ""
            if ai_name not in ai_map:
                ai_map[ai_name] = {
                    "content":       ai_name,
                    "date":          _extract_ad_date(ad["ad_name"]),
                    "thumbnail_url": ad.get("thumbnail_url", ""),
                    "ads": 0, "spend": 0.0, "messages": 0, "new_contacts": 0, "comments": 0,
                    "purchases": 0, "impressions": 0,
                    "roas_x_spend": 0.0,
                    "ad_list": [],
                }
            a = ai_map[ai_name]
            a["spend"]        += ad["spend"]
            a["ads"]          += 1
            a["messages"]     += ad["messages"]
            a["new_contacts"] += ad.get("new_contacts", 0)
            a["comments"] += ad.get("comments", 0)
            a["purchases"]    += ad["purchases"]
            a["impressions"]  += imp
            a["roas_x_spend"] += ad.get("roas", 0) * ad["spend"]
            ad_cpm = round(ad["spend"] / ad["messages"], 2) if ad["messages"] else 0
            a["ad_list"].append({
                "ad_id":    ad.get("ad_id", ""),
                "ad_name":  ad.get("ad_name", ""),
                "adset_id": ad.get("adset_id", ""),
                "account_id": ad.get("account_id", ""),
                "opening":  opening,
                "spend":    round(ad["spend"], 2),
                "messages": ad["messages"],
                "cpm":      ad_cpm,
                "new_contacts": ad.get("new_contacts", 0),
                "comments": ad.get("comments", 0),
                "purchases":ad["purchases"],
                "roas":     ad.get("roas", 0),
            })
        else:
            # ── Non-AI ads aggregation ──
            non_ai_name = _extract_content_name(ad["ad_name"])
            if non_ai_name not in non_ai_map:
                non_ai_map[non_ai_name] = {
                    "content":       non_ai_name,
                    "date":          _extract_ad_date(ad["ad_name"]),
                    "thumbnail_url": ad.get("thumbnail_url", ""),
                    "ads": 0, "spend": 0.0, "messages": 0, "new_contacts": 0, "comments": 0,
                    "purchases": 0, "impressions": 0,
                    "roas_x_spend": 0.0,
                    "ad_list": [],
                }
            n = non_ai_map[non_ai_name]
            n["spend"]        += ad["spend"]
            n["ads"]          += 1
            n["messages"]     += ad["messages"]
            n["new_contacts"] += ad.get("new_contacts", 0)
            n["comments"] += ad.get("comments", 0)
            n["purchases"]    += ad["purchases"]
            n["impressions"]  += imp
            n["roas_x_spend"] += ad.get("roas", 0) * ad["spend"]
            na_cpm = round(ad["spend"] / ad["messages"], 2) if ad["messages"] else 0
            n["ad_list"].append({
                "ad_id":      ad.get("ad_id", ""),
                "ad_name":    ad.get("ad_name", ""),
                "adset_id":   ad.get("adset_id", ""),
                "account_id": ad.get("account_id", ""),
                "spend":      round(ad["spend"], 2),
                "messages":   ad["messages"],
                "new_contacts": ad.get("new_contacts", 0),
                "comments":   ad.get("comments", 0),
                "cpm":        na_cpm,
                "purchases":  ad["purchases"],
                "roas":       ad.get("roas", 0),
            })

    # Verify content_map totals match cat_map totals
    for cat_key, cat_entry in cat_map.items():
        cat_total = cat_entry["spend"]
        content_total = sum(g["spend"] for g in content_map.get(cat_key, {}).values())
        diff = abs(cat_total - content_total)
        if diff > 0.01:
            logger.warning(
                "SPEND MISMATCH [%s]: cat=%.2f content_sum=%.2f diff=%.2f",
                cat_key, cat_total, content_total, diff,
            )
        else:
            logger.info("SPEND CHECK [%s]: cat=%.2f content_sum=%.2f ✓", cat_key, cat_total, content_total)

    # Build ordered breakdown
    ordered_keys = sorted(
        (k for k in cat_map if cat_map[k]["is_retarget"]),
        key=lambda k: cat_map[k]["spend"],
        reverse=True,
    ) + ["对外"]
    breakdown = []
    for k in ordered_keys:
        if k in cat_map:
            entry = cat_map[k]
            entry["pct_of_retarget"] = round(entry["spend"] / retarget_spend * 100, 1) if retarget_spend else 0
            entry["pct_of_total"] = round(entry["spend"] / total_spend * 100, 1) if total_spend else 0
            entry["frequency"] = round(entry["freq_x_imp"] / entry["impressions"], 2) if entry["impressions"] else 0
            entry.pop("freq_x_imp", None)
            entry["spend"] = round(entry["spend"], 2)

            # attach content groups, sorted by spend desc
            groups = []
            for g in sorted(content_map.get(k, {}).values(), key=lambda x: x["spend"], reverse=True):
                cpm_c = round(g["spend"] / g["messages"], 2) if g["messages"] else 0
                freq_c = round(g["freq_x_imp"] / g["impressions"], 2) if g["impressions"] else 0
                groups.append({
                    "content":       g["content"],
                    "date":          g.get("date", ""),
                    "thumbnail_url": g.get("thumbnail_url", ""),
                    "ads":           g["ads"],
                    "spend":     round(g["spend"], 2),
                    "cpm":       cpm_c,
                    "frequency": freq_c,
                    "messages":  g["messages"],
                    "new_contacts": g["new_contacts"],
                    "comments":  g["comments"],
                    "purchases": g["purchases"],
                    "roas":      round(g["roas_x_spend"] / g["spend"], 2) if g["spend"] else 0,
                })
            entry["content_groups"] = groups
            breakdown.append(entry)

    retarget_pct = round(retarget_spend / total_spend * 100, 1) if total_spend else 0

    # Build AI groups sorted by spend desc
    ai_groups = []
    for g in sorted(ai_map.values(), key=lambda x: x["spend"], reverse=True):
        cpm_ai = round(g["spend"] / g["messages"], 2) if g["messages"] else 0
        roas_ai = round(g["roas_x_spend"] / g["spend"], 2) if g["spend"] else 0
        ad_list_sorted = sorted(g.get("ad_list", []), key=lambda x: x["spend"], reverse=True)
        ai_groups.append({
            "content":       g["content"],
            "date":          g.get("date", ""),
            "thumbnail_url": g.get("thumbnail_url", ""),
            "ads":           g["ads"],
            "spend":         round(g["spend"], 2),
            "messages":      g["messages"],
            "new_contacts":  g["new_contacts"],
            "comments":      g["comments"],
            "cpm":           cpm_ai,
            "purchases":     g["purchases"],
            "roas":          roas_ai,
            "ad_list":       ad_list_sorted,
        })

    # Build non-AI groups sorted by spend desc
    non_ai_groups = []
    for g in sorted(non_ai_map.values(), key=lambda x: x["spend"], reverse=True):
        cpm_n = round(g["spend"] / g["messages"], 2) if g["messages"] else 0
        roas_n = round(g["roas_x_spend"] / g["spend"], 2) if g["spend"] else 0
        ad_list_sorted = sorted(g.get("ad_list", []), key=lambda x: x["spend"], reverse=True)
        non_ai_groups.append({
            "content":       g["content"],
            "date":          g.get("date", ""),
            "thumbnail_url": g.get("thumbnail_url", ""),
            "ads":           g["ads"],
            "spend":         round(g["spend"], 2),
            "messages":      g["messages"],
            "new_contacts":  g["new_contacts"],
            "comments":      g["comments"],
            "cpm":           cpm_n,
            "purchases":     g["purchases"],
            "roas":          roas_n,
            "ad_list":       ad_list_sorted,
        })

    return {
        "summary": {
            "total_spend": round(total_spend, 2),
            "cost_per_message": cost_per_msg,
            "cpm": cpm,
            "total_messages": total_messages,
            "total_purchases": total_purchases,
            "total_new_contacts": total_new_contacts,
            "total_comments": total_comments,
            "roas": roas,
            "retarget_spend": round(retarget_spend, 2),
            "cold_spend": round(cold_spend, 2),
            "retarget_pct": retarget_pct,
            "cold_pct": round(100 - retarget_pct, 1),
            "retarget_messages": split["retarget"]["messages"],
            "cold_messages": split["cold"]["messages"],
            "retarget_new_contacts": split["retarget"]["new_contacts"],
            "cold_new_contacts": split["cold"]["new_contacts"],
        },
        "breakdown": breakdown,
        "ai_groups": ai_groups,
        "non_ai_groups": non_ai_groups,
    }
