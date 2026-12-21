"""
Wrapper around the facebook-business SDK.

All public methods return plain dicts so the rest of the app stays SDK-agnostic.
Metrics are normalised to floats; monetary values are always in USD (not cents).
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import redis as _redis_lib

from facebook_business.api import FacebookAdsApi
from facebook_business.adobjects.adaccount import AdAccount
from facebook_business.adobjects.adcreative import AdCreative
from facebook_business.adobjects.campaign import Campaign
from facebook_business.adobjects.adset import AdSet
from facebook_business.adobjects.ad import Ad
from facebook_business.adobjects.adsinsights import AdsInsights
from facebook_business.adobjects.advideo import AdVideo
from facebook_business.exceptions import FacebookRequestError
from tenacity import (
    RetryError,
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception_type,
)

from app.config import settings

_cache = _redis_lib.from_url(settings.REDIS_URL, decode_responses=True)

logger = logging.getLogger(__name__)

# Required for multi-destination (MESSAGING_MESSENGER_WHATSAPP) creatives.
# Derived from an existing working Strength account creative.
MULTI_DESTINATION_DOF_SPEC: dict = {
    "creative_features_spec": {
        "advantage_plus_creative":      {"enroll_status": "OPT_OUT"},
        "enhance_cta":                  {"enroll_status": "OPT_OUT"},
        "image_brightness_and_contrast":{"enroll_status": "OPT_IN"},
        "image_templates":              {"enroll_status": "OPT_OUT"},
        "image_touchups":               {"enroll_status": "OPT_OUT"},
        "inline_comment":               {"enroll_status": "OPT_IN"},
        "pac_relaxation":               {"enroll_status": "OPT_OUT"},
        "text_optimizations":           {"enroll_status": "OPT_OUT"},
    }
}

# ── Metric fields requested for every insights call ──────────────────────────
INSIGHT_FIELDS = [
    AdsInsights.Field.spend,
    AdsInsights.Field.impressions,
    AdsInsights.Field.clicks,
    AdsInsights.Field.ctr,
    AdsInsights.Field.cpc,
    AdsInsights.Field.cpp,
    AdsInsights.Field.cpm,
    AdsInsights.Field.reach,
    AdsInsights.Field.frequency,
    AdsInsights.Field.actions,          # conversions broken down by action type
    AdsInsights.Field.cost_per_action_type,
    AdsInsights.Field.purchase_roas,
    AdsInsights.Field.date_start,
    AdsInsights.Field.date_stop,
]

CAMPAIGN_FIELDS = [
    Campaign.Field.id,
    Campaign.Field.name,
    Campaign.Field.status,
    Campaign.Field.effective_status,
    Campaign.Field.objective,
    Campaign.Field.daily_budget,
    Campaign.Field.lifetime_budget,
    Campaign.Field.start_time,
    Campaign.Field.stop_time,
    Campaign.Field.created_time,
]

ADSET_FIELDS = [
    AdSet.Field.id,
    AdSet.Field.name,
    AdSet.Field.campaign_id,
    AdSet.Field.status,
    AdSet.Field.effective_status,
    AdSet.Field.daily_budget,
    AdSet.Field.lifetime_budget,
    AdSet.Field.billing_event,
    AdSet.Field.optimization_goal,
    AdSet.Field.targeting,
    AdSet.Field.start_time,
    AdSet.Field.end_time,
    AdSet.Field.created_time,
]

AD_FIELDS = [
    Ad.Field.id,
    Ad.Field.name,
    Ad.Field.adset_id,
    Ad.Field.campaign_id,
    Ad.Field.status,
    Ad.Field.effective_status,
    Ad.Field.creative,
    Ad.Field.created_time,
    Ad.Field.updated_time,
]


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_actions(actions: list[dict] | None) -> dict[str, float]:
    """Flatten the actions list into {action_type: value} dict."""
    if not actions:
        return {}
    return {a["action_type"]: _safe_float(a.get("value")) for a in actions}


def _parse_roas(roas_list: list[dict] | None) -> float:
    if not roas_list:
        return 0.0
    for entry in roas_list:
        if entry.get("action_type") == "omni_purchase":
            return _safe_float(entry.get("value"))
    return _safe_float(roas_list[0].get("value")) if roas_list else 0.0


def _normalise_insights(raw: dict) -> dict:
    actions = _parse_actions(raw.get("actions"))
    return {
        "spend": _safe_float(raw.get("spend")),
        "impressions": int(_safe_float(raw.get("impressions"))),
        "clicks": int(_safe_float(raw.get("clicks"))),
        "ctr": round(_safe_float(raw.get("ctr")), 4),
        "cpc": _safe_float(raw.get("cpc")),
        "cpm": _safe_float(raw.get("cpm")),
        "cpp": _safe_float(raw.get("cpp")),
        "reach": int(_safe_float(raw.get("reach"))),
        "frequency": _safe_float(raw.get("frequency")),
        "roas": _parse_roas(raw.get("purchase_roas")),
        "actions": actions,
        "cost_per_action": {
            a["action_type"]: _safe_float(a.get("value"))
            for a in (raw.get("cost_per_action_type") or [])
        },
        "date_start": raw.get("date_start"),
        "date_stop": raw.get("date_stop"),
    }


class MetaClient:
    """Thin, stateless wrapper around the facebook-business SDK."""

    def __init__(self) -> None:
        FacebookAdsApi.init(
            app_id=settings.META_APP_ID or "0",
            app_secret=settings.META_APP_SECRET or "",
            access_token=settings.META_ACCESS_TOKEN,
        )
        account_id = settings.AD_ACCOUNT_ID or ""
        if account_id and not account_id.startswith("act_"):
            account_id = f"act_{account_id}"
        self._account = AdAccount(account_id) if account_id else None
        self._account_id = account_id
        self._page_id = self._PAGE_ID_BY_ACCOUNT.get(account_id, self._DEFAULT_PAGE_ID)
        logger.info("MetaClient initialised for account %s", account_id)

    # ── helpers ───────────────────────────────────────────────────────────────

    @staticmethod
    @retry(
        retry=retry_if_exception_type(FacebookRequestError),
        wait=wait_exponential(multiplier=1, min=4, max=60),
        stop=stop_after_attempt(3),
    )
    def _call(fn, *args, **kwargs):
        """Execute a SDK call with automatic retry on transient errors."""
        return fn(*args, **kwargs)

    def _insights(
        self,
        node,
        date_preset: str = "last_7d",
        level: str | None = None,
    ) -> dict:
        params: dict[str, Any] = {"date_preset": date_preset}
        if level:
            params["level"] = level
        try:
            results = self._call(node.get_insights, fields=INSIGHT_FIELDS, params=params)
            if results:
                return _normalise_insights(results[0].export_all_data())
        except RetryError as exc:
            cause = exc.last_attempt.exception() if exc.last_attempt else exc
            logger.warning("Insights fetch failed after retries: %r", cause, exc_info=cause)
        except FacebookRequestError as exc:
            logger.warning("Insights fetch failed: %r", exc, exc_info=exc)
        return _normalise_insights({})

    def _batch_insights(
        self,
        date_preset: str,
        level: str,
        status_filter: list[str] | None = None,
    ) -> dict[str, dict]:
        """
        Fetch insights for all entities at a given level in ONE API call.
        Returns {entity_id: normalised_insights_dict}.
        Much faster than calling get_insights() per entity.
        """
        params: dict[str, Any] = {
            "date_preset": date_preset,
            "level": level,
            "limit": 500,
        }
        if status_filter:
            params["filtering"] = [{"field": "ad.effective_status", "operator": "IN", "value": status_filter}]
        try:
            results = self._call(
                self._account.get_insights,
                fields=INSIGHT_FIELDS + [level + "_id", level + "_name"],
                params=params,
            )
            id_field = level + "_id"
            return {
                row[id_field]: _normalise_insights(row.export_all_data())
                for row in results
                if id_field in row
            }
        except (RetryError, FacebookRequestError) as exc:
            cause = exc.last_attempt.exception() if isinstance(exc, RetryError) and exc.last_attempt else exc
            logger.warning("Batch insights (%s) failed: %r", level, cause)
            return {}

    # ── Account ───────────────────────────────────────────────────────────────

    def get_account_insights(self, date_preset: str = "last_7d") -> dict:
        """Account-level aggregate metrics."""
        return self._insights(self._account, date_preset=date_preset)

    # ── Campaigns ─────────────────────────────────────────────────────────────

    def get_campaigns(
        self,
        status_filter: list[str] | None = None,
        date_preset: str = "last_7d",
        limit: int = 50,
    ) -> list[dict]:
        """
        Return campaigns with metrics. Uses a single batch insights call
        instead of one-per-campaign to avoid hundreds of sequential API hits.
        """
        effective_status = status_filter or ["ACTIVE"]
        params: dict[str, Any] = {"effective_status": effective_status, "limit": limit}

        try:
            raw_campaigns = self._call(
                self._account.get_campaigns,
                fields=CAMPAIGN_FIELDS,
                params=params,
            )
        except RetryError as exc:
            logger.error("get_campaigns failed: %s", exc.last_attempt.exception() if exc.last_attempt else exc)
            return []

        # Single batch call for all insights
        insights_map = self._batch_insights(date_preset, "campaign")

        results = []
        for c in raw_campaigns:
            data = c.export_all_data()
            cid = data["id"]
            insights = insights_map.get(cid, _normalise_insights({}))
            results.append({
                "id": cid,
                "name": data.get("name", ""),
                "status": data.get("status", ""),
                "effective_status": data.get("effective_status", ""),
                "objective": data.get("objective", ""),
                "daily_budget": _safe_float(data.get("daily_budget", 0)) / 100,
                "lifetime_budget": _safe_float(data.get("lifetime_budget", 0)) / 100,
                "start_time": data.get("start_time"),
                "stop_time": data.get("stop_time"),
                "created_time": data.get("created_time"),
                **insights,
            })
        return results

    def get_campaign(self, campaign_id: str, date_preset: str = "last_7d") -> dict:
        c = Campaign(campaign_id)
        data = self._call(c.api_get, fields=CAMPAIGN_FIELDS)
        insights = self._insights(c, date_preset=date_preset)
        raw = data.export_all_data()
        return {
            "id": raw["id"],
            "name": raw.get("name", ""),
            "status": raw.get("status", ""),
            "effective_status": raw.get("effective_status", ""),
            "objective": raw.get("objective", ""),
            "daily_budget": _safe_float(raw.get("daily_budget", 0)) / 100,
            "lifetime_budget": _safe_float(raw.get("lifetime_budget", 0)) / 100,
            "start_time": raw.get("start_time"),
            "stop_time": raw.get("stop_time"),
            "created_time": raw.get("created_time"),
            **insights,
        }

    # ── Account helpers ───────────────────────────────────────────────────────

    def list_ad_accounts(self) -> list[dict]:
        """Return all ad accounts the token has access to."""
        from facebook_business.adobjects.user import User
        try:
            me       = User(fbid="me")
            accounts = self._call(
                me.get_ad_accounts,
                fields=["id", "name", "account_status", "currency"],
            )
            out = [
                {"id": a["id"], "name": a.get("name", a["id"])}
                for a in accounts
            ]
            from app import meta_tokens
            seen = {a["id"] for a in out}
            return out + [a for a in meta_tokens.extra_accounts() if a["id"] not in seen]
        except Exception as exc:
            logger.warning("list_ad_accounts failed: %s", exc)
            return []

    # Maps ad account → Facebook page ID
    # (from ACCOUNT_PAGES in backend/.env, e.g. "act_111:222,act_333:444")
    @staticmethod
    def _pairs(raw: str) -> dict[str, str]:
        out = {}
        for part in (raw or "").split(","):
            if ":" in part:
                k, v = part.split(":", 1)
                k = k.strip()
                out[k if k.startswith("act_") else f"act_{k}"] = v.strip()
        return out

    _PAGE_ID_BY_ACCOUNT: dict[str, str] = _pairs.__func__(settings.ACCOUNT_PAGES)
    # Empty on purpose: an account not listed above fails instead of using a wrong Page.
    _DEFAULT_PAGE_ID = ""

    # Countries targeted by new ad sets
    _COUNTRY_BY_ACCOUNT: dict[str, str] = {k: v.upper() for k, v in _pairs.__func__(settings.ACCOUNT_COUNTRIES).items()}
    _DEFAULT_COUNTRY = "MY"

    # Verified advertiser (beneficiary and payer) required by Meta for MY and SG ad sets
    _VERIFIED_ADVERTISER_ID = settings.VERIFIED_ADVERTISER_ID
    _identity_cache: dict[str, str] = {}

    def _advertiser_for(self, account_id: str) -> str:
        """Verified advertiser for MY/SG ad sets: VERIFIED_ADVERTISER_ID if set, else the one
        on the account's newest ad set that has it (so each account uses its own)."""
        if self._VERIFIED_ADVERTISER_ID:
            return self._VERIFIED_ADVERTISER_ID
        aid = account_id or getattr(self, "_account_id", "")
        if not aid:
            return ""
        if aid not in self._identity_cache:
            found = ""
            try:
                rows = FacebookAdsApi.get_default_api().call(
                    "GET", (aid, "adsets"),
                    params={"fields": "regional_regulation_identities,created_time", "limit": 50,
                            "effective_status": '["ACTIVE","PAUSED","CAMPAIGN_PAUSED"]'}).json().get("data", [])
                rows.sort(key=lambda r: r.get("created_time", ""), reverse=True)
                for r in rows:
                    ids = r.get("regional_regulation_identities") or {}
                    found = next((v for k, v in ids.items() if k.endswith(("beneficiary", "payer")) and v), "")
                    if found:
                        break
            except Exception as exc:
                logger.warning("verified advertiser lookup failed for %s: %s", aid, exc)
            self._identity_cache[aid] = found
        return self._identity_cache[aid]

    def _compliance_params(self, country: str, account_id: str = "") -> dict[str, Any]:
        adv = self._advertiser_for(account_id)
        if not adv:
            return {}
        if country == "SG":
            return {
                "regional_regulated_categories": ["SINGAPORE_UNIVERSAL"],
                "regional_regulation_identities": {
                    "singapore_universal_beneficiary": adv,
                    "singapore_universal_payer": adv,
                },
            }
        if country == "MY":
            return {
                "regional_regulated_categories": ["MALAYSIA_UNIVERSAL"],
                "regional_regulation_identities": {
                    "universal_beneficiary": adv,
                    "universal_payer": adv,
                },
            }
        return {}

    _HEADLINE_BY_ACCOUNT: dict[str, str] = {
    }
    _DEFAULT_HEADLINE = ""

    _country_cache: dict[str, str] = {}

    def country_for(self, aid: str) -> str:
        """ACCOUNT_COUNTRIES if set, else the country of the account's newest ad sets
        (when they all target one of MY / SG), else MY."""
        if aid in self._COUNTRY_BY_ACCOUNT:
            return self._COUNTRY_BY_ACCOUNT[aid]
        if not aid:
            return self._DEFAULT_COUNTRY
        if aid not in self._country_cache:
            found = self._DEFAULT_COUNTRY
            try:
                rows = FacebookAdsApi.get_default_api().call(
                    "GET", (aid, "adsets"),
                    params={"fields": "targeting{geo_locations{countries}},created_time", "limit": 25}).json().get("data", [])
                rows.sort(key=lambda r: r.get("created_time", ""), reverse=True)
                seen = {c for r in rows[:10] for c in (((r.get("targeting") or {}).get("geo_locations") or {}).get("countries") or [])}
                if len(seen) == 1 and next(iter(seen)) in ("MY", "SG"):
                    found = next(iter(seen))
            except Exception as exc:
                logger.warning("country lookup failed for %s: %s", aid, exc)
            self._country_cache[aid] = found
        return self._country_cache[aid]

    @staticmethod
    def _remembered_page(aid: str) -> str:
        """Page last used for this account on Create new (saved by the bulk uploader)."""
        try:
            import redis as _r
            v = _r.from_url(settings.REDIS_URL, decode_responses=True).get(f"bulk:page_for:{aid}")
            return v or ""
        except Exception:
            return ""

    def set_account(self, account_id: str) -> None:
        """Switch the active ad account (safe: only one bulk job runs at a time)."""
        aid = account_id if account_id.startswith("act_") else f"act_{account_id}"
        self._account = AdAccount(aid)
        self._account_id = aid
        self._page_id = self._PAGE_ID_BY_ACCOUNT.get(aid) or self._remembered_page(aid) or self._DEFAULT_PAGE_ID
        logger.info("MetaClient switched to account %s (page %s)", aid, self._page_id)

    def create_campaign(self, name: str, account_id: str | None = None) -> dict:
        """Create a new PAUSED MESSAGES campaign and return its id + name."""
        from tenacity import RetryError
        if account_id:
            aid = account_id if account_id.startswith("act_") else f"act_{account_id}"
            account = AdAccount(aid)
        else:
            account = self._account
        params = {
            "name":                        name,
            "objective":                   "OUTCOME_ENGAGEMENT",
            "status":                      "PAUSED",
            "special_ad_categories":       [],
            "is_adset_budget_sharing_enabled": False,
        }
        try:
            result = self._call(account.create_campaign, params=params)
        except RetryError as exc:
            actual = exc.last_attempt.exception() if exc.last_attempt else exc
            logger.error("create_campaign failed: %s", actual)
            raise Exception(str(actual)) from exc
        data = result.export_all_data()
        logger.info("Created campaign %s (%s) in %s", data["id"], name, aid if account_id else "default")
        return {"id": data["id"], "name": name}

    def page_business_hours_schedule(self) -> list[dict] | None:
        """The current Page's business hours as an adset_schedule, like Ads Manager's
        "Your business hours". None = always open or no hours set (run all day)."""
        import requests
        base = "https://graph.facebook.com/v25.0"
        page_tok = requests.get(f"{base}/{self._page_id}", timeout=20, params={
            "access_token": settings.META_ACCESS_TOKEN, "fields": "access_token"}).json().get("access_token")
        info = requests.get(f"{base}/{self._page_id}", timeout=20, params={
            "access_token": page_tok or settings.META_ACCESS_TOKEN, "fields": "hours,is_always_open"}).json()
        hours = info.get("hours") or {}
        if info.get("is_always_open") or not hours:
            return None

        def mins(t: str) -> int:
            h, m = t.split(":")
            return int(h) * 60 + int(m)

        day_num = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}
        slots: dict[tuple[int, int], list[int]] = {}
        for key, open_t in hours.items():
            if not key.endswith("_open"):
                continue
            day, n, _ = key.split("_")
            close_t = hours.get(f"{day}_{n}_close")
            if day not in day_num or not close_t:
                continue
            start, end = mins(open_t), mins(close_t)
            if end <= start:          # closes at midnight or after it
                if end:               # past midnight: the early part belongs to the next day
                    slots.setdefault((0, end), []).append((day_num[day] + 1) % 7)
                end = 1440
            slots.setdefault((start, end), []).append(day_num[day])
        return [{"days": sorted(set(d)), "start_minute": s, "end_minute": e, "timezone_type": "ADVERTISER"}
                for (s, e), d in sorted(slots.items())] or None

    def delete_empty_campaign(self, campaign_id: str) -> None:
        """Delete a campaign only if it has no ad sets (used to clean up a failed job)."""
        from facebook_business.adobjects.campaign import Campaign
        camp = Campaign(campaign_id)
        if list(camp.get_ad_sets(fields=["id"], params={"limit": 1})):
            raise Exception("campaign has ad sets, not deleted")
        camp.api_delete()

    def pause_campaign(self, campaign_id: str) -> None:
        c = Campaign(campaign_id)
        self._call(c.api_update, params={"status": Campaign.Status.paused})
        logger.info("Campaign %s paused", campaign_id)

    def resume_campaign(self, campaign_id: str) -> None:
        c = Campaign(campaign_id)
        self._call(c.api_update, params={"status": Campaign.Status.active})
        logger.info("Campaign %s resumed", campaign_id)

    # ── Ad Sets ───────────────────────────────────────────────────────────────

    def get_adsets(
        self,
        campaign_id: str | None = None,
        date_preset: str = "last_7d",
        limit: int = 100,
    ) -> list[dict]:
        """Return ad sets, optionally filtered by campaign. Defaults to ACTIVE only."""
        params: dict[str, Any] = {"effective_status": ["ACTIVE"], "limit": limit}
        try:
            if campaign_id:
                c = Campaign(campaign_id)
                raw_adsets = self._call(c.get_ad_sets, fields=ADSET_FIELDS, params=params)
            else:
                raw_adsets = self._call(self._account.get_ad_sets, fields=ADSET_FIELDS, params=params)
        except RetryError as exc:
            logger.error("get_adsets failed: %s", exc.last_attempt.exception() if exc.last_attempt else exc)
            return []

        # Single batch call for all adset insights
        insights_map = self._batch_insights(date_preset, "adset")

        results = []
        for s in raw_adsets:
            data = s.export_all_data()
            sid = data["id"]
            insights = insights_map.get(sid, _normalise_insights({}))
            results.append({
                "id": sid,
                "name": data.get("name", ""),
                "campaign_id": data.get("campaign_id", ""),
                "status": data.get("status", ""),
                "effective_status": data.get("effective_status", ""),
                "daily_budget": _safe_float(data.get("daily_budget", 0)) / 100,
                "lifetime_budget": _safe_float(data.get("lifetime_budget", 0)) / 100,
                "billing_event": data.get("billing_event", ""),
                "optimization_goal": data.get("optimization_goal", ""),
                "targeting": data.get("targeting", {}),
                "start_time": data.get("start_time"),
                "end_time": data.get("end_time"),
                "created_time": data.get("created_time"),
                **insights,
            })
        return results

    def pause_adset(self, adset_id: str) -> None:
        s = AdSet(adset_id)
        self._call(s.api_update, params={"status": AdSet.Status.paused})
        logger.info("AdSet %s paused", adset_id)

    def resume_adset(self, adset_id: str) -> None:
        s = AdSet(adset_id)
        self._call(s.api_update, params={"status": AdSet.Status.active})
        logger.info("AdSet %s resumed", adset_id)

    def update_adset_budget(self, adset_id: str, daily_budget_usd: float) -> None:
        s = AdSet(adset_id)
        self._call(
            s.api_update,
            params={"daily_budget": int(daily_budget_usd * 100)},
        )
        logger.info("AdSet %s daily budget set to $%.2f", adset_id, daily_budget_usd)

    # ── Ads ───────────────────────────────────────────────────────────────────

    def get_ads(
        self,
        adset_id: str | None = None,
        campaign_id: str | None = None,
        date_preset: str = "last_7d",
        limit: int = 100,
    ) -> list[dict]:
        """Return ads. Defaults to ACTIVE only to avoid iterating thousands of archived ads."""
        params: dict[str, Any] = {"effective_status": ["ACTIVE"], "limit": limit}
        try:
            if adset_id:
                s = AdSet(adset_id)
                raw_ads = self._call(s.get_ads, fields=AD_FIELDS, params=params)
            elif campaign_id:
                c = Campaign(campaign_id)
                raw_ads = self._call(c.get_ads, fields=AD_FIELDS, params=params)
            else:
                raw_ads = self._call(self._account.get_ads, fields=AD_FIELDS, params=params)
        except RetryError as exc:
            logger.error("get_ads failed: %s", exc.last_attempt.exception() if exc.last_attempt else exc)
            return []

        results = []
        for a in raw_ads:
            data = a.export_all_data()
            insights = self._insights(a, date_preset=date_preset)
            results.append({
                "id": data["id"],
                "name": data.get("name", ""),
                "adset_id": data.get("adset_id", ""),
                "campaign_id": data.get("campaign_id", ""),
                "status": data.get("status", ""),
                "effective_status": data.get("effective_status", ""),
                "creative_id": (data.get("creative") or {}).get("id"),
                "created_time": data.get("created_time"),
                "updated_time": data.get("updated_time"),
                **insights,
            })
        return results

    def get_ad(self, ad_id: str, date_preset: str = "last_7d") -> dict:
        a = Ad(ad_id)
        data = self._call(a.api_get, fields=AD_FIELDS)
        insights = self._insights(a, date_preset=date_preset)
        raw = data.export_all_data()
        return {
            "id": raw["id"],
            "name": raw.get("name", ""),
            "adset_id": raw.get("adset_id", ""),
            "campaign_id": raw.get("campaign_id", ""),
            "status": raw.get("status", ""),
            "effective_status": raw.get("effective_status", ""),
            "creative_id": (raw.get("creative") or {}).get("id"),
            "created_time": raw.get("created_time"),
            "updated_time": raw.get("updated_time"),
            **insights,
        }

    # ── Ads Performance Categorisation ───────────────────────────────────────

    # Matches Meta Ads Manager "Messaging Conversations Started" column exactly
    _MSG_ACTIONS = [
        "onsite_conversion.messaging_conversation_started_7d",
    ]

    @staticmethod
    def _categorize(spend: float, cpm: float, messages: int) -> tuple[str, str | None]:
        """Return (category, sub_label) for one ad."""
        if spend > 100 and cpm <= 20:
            return "good", None
        if spend > 100 and 21 <= cpm <= 23:
            return "stable", "Potential"
        if spend > 100 and 24 <= cpm <= 25:
            return "stable", "Stable"
        if spend > 100 and 26 <= cpm <= 28:
            return "stable", "Fallen"
        if cpm > 28:
            return "bad", "High CPM"
        if spend > 18 and messages == 0:
            return "bad", "No Messages"
        return "other", None

    def get_ads_performance(
        self,
        account_id: str | None = None,
        date_preset: str = "today",
    ) -> list[dict]:
        """
        Batch-fetch all ACTIVE ads for an account and return them categorised
        as good / stable / bad / other, sorted by spend desc.
        One API call for insights — no N+1.
        """
        if account_id:
            if not account_id.startswith("act_"):
                account_id = f"act_{account_id}"
            account = AdAccount(account_id)
        else:
            account = self._account

        params: dict[str, Any] = {
            "date_preset": date_preset,
            "level": "ad",
            "limit": 500,
            "filtering": [
                {
                    "field": "ad.effective_status",
                    "operator": "IN",
                    "value": ["ACTIVE", "PAUSED"],
                }
            ],
        }
        fields = INSIGHT_FIELDS + ["ad_id", "ad_name"]

        try:
            rows = self._call(account.get_insights, fields=fields, params=params)
        except (RetryError, FacebookRequestError) as exc:
            cause = exc.last_attempt.exception() if isinstance(exc, RetryError) and exc.last_attempt else exc
            logger.warning("get_ads_performance failed: %r", cause)
            return []

        results: list[dict] = []
        for row in rows:
            data = row.export_all_data()
            ins = _normalise_insights(data)
            spend = ins["spend"]
            cpm = ins["cpm"]
            actions = ins.get("actions", {})
            messages = int(sum(actions.get(k, 0) for k in self._MSG_ACTIONS))
            category, sub_label = self._categorize(spend, cpm, messages)
            results.append(
                {
                    "id": data.get("ad_id", ""),
                    "name": data.get("ad_name", ""),
                    "spend": spend,
                    "cpm": cpm,
                    "impressions": ins["impressions"],
                    "messages": messages,
                    "category": category,
                    "sub_label": sub_label,
                    "date_start": ins["date_start"],
                    "date_stop": ins["date_stop"],
                }
            )

        results.sort(key=lambda x: x["spend"], reverse=True)
        return results

    def get_ads_for_friday(
        self,
        account_id: str,
        date_from: str,
        date_to: str,
    ) -> list[dict]:
        """Fetch ad-level insights for F.R.I.D.A.Y dashboard (any account, any date range)."""
        aid = account_id if account_id.startswith("act_") else f"act_{account_id}"
        account = AdAccount(aid)
        params: dict[str, Any] = {
            "time_range": {"since": date_from, "until": date_to},
            "level": "ad",
            "limit": 500,
        }
        fields = INSIGHT_FIELDS + ["ad_id", "ad_name", "adset_id", "adset_name"]
        try:
            rows = self._call(account.get_insights, fields=fields, params=params)
        except (RetryError, FacebookRequestError) as exc:
            cause = exc.last_attempt.exception() if isinstance(exc, RetryError) and exc.last_attempt else exc
            logger.warning("get_ads_for_friday failed (%s): %r", aid, cause)
            return []

        results = []
        for row in rows:
            data = row.export_all_data()
            ins = _normalise_insights(data)
            actions = ins.get("actions", {})
            messages = int(sum(actions.get(k, 0) for k in self._MSG_ACTIONS))
            # Ads Manager "Purchases" = omni_purchase (Messenger orders + website); older
            # pixel-only rows have no omni_purchase, so fall back to the pixel count.
            purchases = int(actions.get("omni_purchase")
                            or actions.get("offsite_conversion.fb_pixel_purchase")
                            or actions.get("purchase") or 0)
            new_contacts = int(actions.get("onsite_conversion.messaging_first_reply", 0))  # "New messaging contacts"
            comments = int(actions.get("comment", 0))                                      # "Post comments"
            roas_raw = data.get("purchase_roas")
            roas = float(roas_raw[0]["value"]) if roas_raw else 0.0
            results.append({
                "ad_id":      data.get("ad_id", ""),
                "ad_name":    data.get("ad_name", ""),
                "adset_id":   data.get("adset_id", ""),
                "adset_name": data.get("adset_name", ""),
                "spend":       ins["spend"],
                "impressions": ins["impressions"],
                "reach":       ins["reach"],
                "frequency":   ins["frequency"],
                "cpm":         ins["cpm"],
                "messages":    messages,
                "new_contacts": new_contacts,
                "comments":    comments,
                "purchases":   purchases,
                "roas":        roas,
            })
        # Enrich with thumbnail URLs (one batch call per account)
        ad_ids = [r["ad_id"] for r in results if r["ad_id"]]
        thumbnails = self._fetch_ad_thumbnails(aid, ad_ids)
        for r in results:
            r["thumbnail_url"] = thumbnails.get(r["ad_id"], "")

        results.sort(key=lambda x: x["spend"], reverse=True)
        return results

    def _fetch_ad_rows(self, aid: str, ad_ids: list[str], fields: list[str]) -> list[dict]:
        """Fetch ads by ID in parallel chunks of 200."""
        account = AdAccount(aid)

        def fetch(chunk: list[str]) -> list[dict]:
            try:
                ads = self._call(
                    account.get_ads,
                    fields=fields,
                    params={
                        "filtering": [{"field": "id", "operator": "IN", "value": chunk}],
                        "limit": 200,
                    },
                )
                return [ad.export_all_data() for ad in ads]
            except Exception as exc:
                logger.warning("ad fetch failed (%s): %r", aid, exc)
                return []

        chunks = [ad_ids[i : i + 200] for i in range(0, len(ad_ids), 200)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            return [row for rows in pool.map(fetch, chunks) for row in rows]

    def _fetch_ad_thumbnails(self, aid: str, ad_ids: list[str]) -> dict[str, str]:
        """Return {ad_id: thumbnail_url}; URLs are cached for 6 hours per ad."""
        if not ad_ids:
            return {}
        cache_keys = [f"friday:thumb:{ad_id}" for ad_id in ad_ids]
        out = {ad_id: url for ad_id, url in zip(ad_ids, _cache.mget(cache_keys)) if url}
        missing = [ad_id for ad_id in ad_ids if ad_id not in out]
        fetched = {}
        for d in self._fetch_ad_rows(aid, missing, ["id", "creative{thumbnail_url}"]):
            url = (d.get("creative") or {}).get("thumbnail_url", "")
            if url:
                fetched[d["id"]] = url
        if fetched:
            pipe = _cache.pipeline()
            for ad_id, url in fetched.items():
                pipe.setex(f"friday:thumb:{ad_id}", 21600, url)
            pipe.execute()
        out.update(fetched)
        return out

    def get_ad_statuses(self, account_id: str, ad_ids: list[str]) -> dict[str, str]:
        """Return {ad_id: effective_status}. Never cached, so a pause shows at once."""
        aid = account_id if account_id.startswith("act_") else f"act_{account_id}"
        ids = [i for i in ad_ids if i]
        if not ids:
            return {}
        return {d["id"]: d.get("effective_status", "")
                for d in self._fetch_ad_rows(aid, ids, ["id", "effective_status"])}

    def list_campaigns_brief(self, account_id: str) -> list[dict]:
        """Active/paused campaigns for an account — id, name, status."""
        aid = account_id if account_id.startswith("act_") else f"act_{account_id}"
        account = AdAccount(aid)
        rows = self._call(
            account.get_campaigns,
            fields=["id", "name", "effective_status"],
            params={"effective_status": ["ACTIVE", "PAUSED"]},
        )
        return sorted(
            [{"id": r["id"], "name": r["name"], "status": r.get("effective_status", "")}
             for r in rows],
            key=lambda x: x["name"],
        )

    def list_adsets_brief(self, account_id: str, campaign_id: str) -> list[dict]:
        """Active/paused ad sets for a campaign — id, name, status."""
        campaign = Campaign(campaign_id)
        rows = self._call(
            campaign.get_ad_sets,
            fields=["id", "name", "effective_status"],
            params={"effective_status": ["ACTIVE", "PAUSED"]},
        )
        return sorted(
            [{"id": r["id"], "name": r["name"], "status": r.get("effective_status", "")}
             for r in rows],
            key=lambda x: x["name"],
        )

    def duplicate_and_rename_ad(
        self,
        source_ad_id: str,
        target_campaign_id: str,
        target_adset_id: str,
        new_name: str,
        account_id: str | None = None,
    ) -> dict:
        """Duplicate an ad using the "existing post" method.

        Fetches effective_object_story_id from the source ad's creative, creates a new
        creative that references the same Facebook post, then creates the new ad with it.
        This is equivalent to Ads Manager's "Use Existing Post / Existing Ads" flow —
        the new ad shares the same post so social proof accumulates together.
        """
        from tenacity import RetryError
        from facebook_business.adobjects.adcreative import AdCreative

        source = Ad(source_ad_id)

        # Step 1: get the source creative's object_story_id (the FB page post being used)
        try:
            ad_data = self._call(source.api_get, fields=["creative"])
            creative_id = (ad_data.export_all_data().get("creative") or {}).get("id", "")
        except RetryError as exc:
            actual = exc.last_attempt.exception() if exc.last_attempt else exc
            raise Exception(str(actual)) from exc

        if not creative_id:
            raise ValueError(f"Source ad {source_ad_id} has no creative")

        try:
            creative_obj = AdCreative(creative_id)
            creative_data = self._call(
                creative_obj.api_get,
                fields=["effective_object_story_id"],
            )
            story_id = creative_data.export_all_data().get("effective_object_story_id", "")
        except RetryError as exc:
            actual = exc.last_attempt.exception() if exc.last_attempt else exc
            raise Exception(str(actual)) from exc

        if not story_id:
            raise ValueError(f"Could not get effective_object_story_id from creative {creative_id}")

        # Step 2: create a new creative referencing the same existing post
        aid = account_id if account_id and account_id.startswith("act_") else (
            f"act_{account_id}" if account_id else None
        )
        account = AdAccount(aid) if aid else self._account

        try:
            new_creative = self._call(
                account.create_ad_creative,
                fields=[],
                params={
                    "name":            new_name,
                    "object_story_id": story_id,
                },
            )
            new_creative_id = new_creative.export_all_data().get("id", "")
        except RetryError as exc:
            actual = exc.last_attempt.exception() if exc.last_attempt else exc
            raise Exception(str(actual)) from exc

        if not new_creative_id:
            raise ValueError("create_ad_creative returned no id")

        # Step 3: create the new ad with the new creative in the target ad set
        try:
            result = self._call(
                account.create_ad,
                fields=[],
                params={
                    "name":     new_name,
                    "adset_id": target_adset_id,
                    "creative": {"creative_id": new_creative_id},
                    "status":   "PAUSED",
                },
            )
        except RetryError as exc:
            actual = exc.last_attempt.exception() if exc.last_attempt else exc
            raise Exception(str(actual)) from exc

        new_id = result.export_all_data().get("id", "")
        if not new_id:
            raise ValueError("create_ad returned no id")

        logger.info(
            "Duplicated ad %s → %s via existing post %s in adset %s",
            source_ad_id, new_id, story_id, target_adset_id,
        )
        return {"new_ad_id": new_id, "name": new_name}

    def create_adset_copy(
        self,
        source_adset_id: str,
        target_campaign_id: str,
        new_name: str,
        daily_budget_rm: float,
    ) -> dict:
        """Copy an ad set into a new campaign, rename it, and set a new daily budget."""
        from tenacity import RetryError
        source = AdSet(source_adset_id)
        try:
            copied = self._call(
                source.create_copy,
                params={
                    "campaign_id":   target_campaign_id,
                    "status_option": "PAUSED",
                },
            )
        except RetryError as exc:
            actual = exc.last_attempt.exception() if exc.last_attempt else exc
            raise Exception(str(actual)) from exc
        new_id = (copied.get("copied_adset_id") or copied.get("id", "")).strip()
        if not new_id:
            raise ValueError(f"AdSet copy returned no id: {copied}")
        new_adset = AdSet(new_id)
        self._call(new_adset.api_update, params={
            "name":         new_name,
            "daily_budget": int(daily_budget_rm * 100),
        })
        logger.info("Created adset %s (%s) budget=RM%.2f", new_id, new_name, daily_budget_rm)
        return {"id": new_id, "name": new_name}

    def pause_ad(self, ad_id: str) -> None:
        a = Ad(ad_id)
        self._call(a.api_update, params={"status": Ad.Status.paused})
        logger.info("Ad %s paused", ad_id)

    def get_daily_insights(
        self,
        account_id: str,
        ad_ids: list[str],
        date_from: str,
        date_to: str,
    ) -> list[dict]:
        """Fetch day-by-day spend + messages for specific ad IDs (time_increment=1)."""
        aid = account_id if account_id.startswith("act_") else f"act_{account_id}"
        account = AdAccount(aid)
        params: dict[str, Any] = {
            "time_range": {"since": date_from, "until": date_to},
            "time_increment": 1,
            "level": "ad",
            "limit": 2000,
            "filtering": [{"field": "ad.id", "operator": "IN", "value": ad_ids}],
        }
        fields = ["ad_id", "spend", "actions", "date_start"]
        try:
            rows = self._call(account.get_insights, fields=fields, params=params)
        except (RetryError, FacebookRequestError) as exc:
            cause = exc.last_attempt.exception() if isinstance(exc, RetryError) and exc.last_attempt else exc
            logger.warning("get_daily_insights failed (%s): %r", aid, cause)
            return []
        out = []
        for row in rows:
            data = row.export_all_data()
            actions = _parse_actions(data.get("actions"))
            messages = int(sum(actions.get(k, 0) for k in self._MSG_ACTIONS))
            out.append({
                "ad_id":    data.get("ad_id", ""),
                "date":     data.get("date_start", ""),
                "spend":    float(data.get("spend", 0) or 0),
                "messages": messages,
            })
        return out

    def resume_ad(self, ad_id: str) -> None:
        a = Ad(ad_id)
        self._call(a.api_update, params={"status": Ad.Status.active})
        logger.info("Ad %s resumed", ad_id)

    # ── Ad creation helpers ───────────────────────────────────────────────────

    def get_engagement_campaigns(self) -> list[dict]:
        """Return MESSAGES/ENGAGEMENT campaigns (ACTIVE + PAUSED) for selection."""
        params: dict[str, Any] = {
            "effective_status": ["ACTIVE", "PAUSED"],
            "limit": 50,
        }
        try:
            raw = self._call(self._account.get_campaigns, fields=CAMPAIGN_FIELDS, params=params)
        except RetryError as exc:
            logger.error("get_engagement_campaigns failed: %s", exc.last_attempt.exception() if exc.last_attempt else exc)
            return []
        results = []
        for c in raw:
            data = c.export_all_data()
            obj = data.get("objective", "")
            if obj in ("MESSAGES", "OUTCOME_ENGAGEMENT", "OUTCOME_LEADS", "ENGAGEMENT"):
                results.append({"id": data["id"], "name": data.get("name", ""), "objective": obj})
        return results

    def create_messages_campaign(self, name: str) -> dict:
        """Create a new MESSAGES-objective campaign (PAUSED)."""
        params = {
            "name": name,
            "objective": "OUTCOME_ENGAGEMENT",
            "status": "PAUSED",
            "special_ad_categories": [],
            "is_adset_budget_sharing_enabled": False,
        }
        result = self._call(self._account.create_campaign, params=params)
        data = result.export_all_data()
        logger.info("Created campaign %s (%s)", data["id"], name)
        return {"id": data["id"], "name": name}

    def upload_ad_image(self, image_bytes: bytes) -> str:
        """Upload image bytes to the ad account. Returns image hash."""
        import hashlib, base64
        img_b64 = base64.b64encode(image_bytes).decode()
        result = self._call(
            self._account.create_ad_image,
            params={"bytes": img_b64},
        )
        data = result.export_all_data()
        # Response is {images: {filename: {hash: ...}}}
        images = data.get("images", {})
        if images:
            first = next(iter(images.values()))
            img_hash = first.get("hash", "")
        else:
            img_hash = data.get("hash", "")
        logger.info("Uploaded image, hash=%s", img_hash)
        return img_hash

    def upload_ad_video(self, video, progress=None, account_id: str | None = None) -> tuple[str, str]:
        """Upload a video (bytes, or a file path, which is streamed from disk) with Meta's
        resumable chunked upload API, wait until Meta has processed it.
        Returns (video_id, thumbnail_hash)."""
        import tempfile, os, time, requests as _req
        from pathlib import Path as _P

        if isinstance(video, (str, _P)):
            vpath = str(video)
            file_size = os.path.getsize(vpath)
            _fh = open(vpath, "rb")
            def _read(a, b):
                _fh.seek(a)
                return _fh.read(b - a)
        else:
            vpath, _fh = None, None
            file_size = len(video)
            def _read(a, b):
                return video[a:b]
        # explicit account: background pre-uploads must not depend on the shared current account
        account_id  = account_id or self._account.get_id()
        access_token = settings.META_ACCESS_TOKEN
        api_version  = "v21.0"
        base_url     = f"https://graph-video.facebook.com/{api_version}/{account_id}/advideos"
        chunk_size   = 10 * 1024 * 1024  # 10 MB per chunk

        def _post(what, timeout, **kw):
            # Meta's video host now and then refuses or drops one request in a long
            # upload (Errno 111 halfway through a 500 MB file). Re-send just that step
            # instead of failing the whole video.
            waits = (5, 15, 30, 60)
            for i in range(len(waits) + 1):
                try:
                    r = _req.post(base_url, timeout=timeout, **kw)
                    if r.status_code < 500:
                        return r
                    err = f"HTTP {r.status_code}"
                except (_req.ConnectionError, _req.Timeout) as e:
                    if i == len(waits):
                        raise
                    err = repr(e)[:200]
                if i == len(waits):
                    return r
                logger.warning("Video upload %s failed (%s), retry %d/%d in %ds",
                               what, err, i + 1, len(waits), waits[i])
                time.sleep(waits[i])

        logger.info(
            "Uploading video to account %s — size=%.1f MB (chunked)",
            account_id, file_size / 1024 / 1024,
        )

        # ── 1. Start upload session ───────────────────────────────────────────
        r = _post("start", 30, data={
            "upload_phase": "start",
            "file_size": file_size,
            "access_token": access_token,
        })
        r.raise_for_status()
        session = r.json()
        if "error" in session:
            raise RuntimeError(f"Video upload start failed: {session['error']}")
        upload_session_id = session["upload_session_id"]
        video_id          = str(session["video_id"])
        start_offset      = int(session["start_offset"])
        end_offset        = int(session["end_offset"])
        logger.info("Video upload session started: video_id=%s session=%s", video_id, upload_session_id)

        # ── 2. Transfer chunks ────────────────────────────────────────────────
        while start_offset < file_size:
            chunk = _read(start_offset, end_offset)
            r = _post(f"chunk {start_offset}", 120, data={
                "upload_phase":      "transfer",
                "upload_session_id": upload_session_id,
                "start_offset":      start_offset,
                "end_offset":        end_offset,
                "access_token":      access_token,
            }, files={"video_file_chunk": ("chunk", chunk, "application/octet-stream")})
            r.raise_for_status()
            offsets = r.json()
            if "error" in offsets:
                raise RuntimeError(f"Video chunk transfer failed at {start_offset}: {offsets['error']}")
            logger.info("Transferred chunk %d–%d / %d bytes", start_offset, end_offset, file_size)
            if progress:
                try: progress("upload", min(end_offset, file_size), file_size)
                except Exception: pass
            start_offset = int(offsets["start_offset"])
            end_offset   = int(offsets["end_offset"])

        # ── 3. Finish upload ──────────────────────────────────────────────────
        r = _post("finish", 60, data={
            "upload_phase":      "finish",
            "upload_session_id": upload_session_id,
            "access_token":      access_token,
        })
        r.raise_for_status()
        finish = r.json()
        if "error" in finish:
            raise RuntimeError(f"Video upload finish failed: {finish['error']}")
        logger.info("Video upload complete: video_id=%s", video_id)

        # ── 4. Extract first-frame thumbnail ──────────────────────────────────
        if _fh:
            _fh.close()
        thumb_hash = ""
        if vpath:
            tmp_path, own_tmp = vpath, False
        else:
            with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp:
                tmp.write(video)
                tmp_path, own_tmp = tmp.name, True
        try:
            import cv2
            cap = cv2.VideoCapture(tmp_path)
            ok, frame = cap.read()
            cap.release()
            if ok:
                _, buf = cv2.imencode(".jpg", frame)
                import base64 as _b64
                ir = _req.post(f"https://graph.facebook.com/{api_version}/{account_id}/adimages",
                               data={"bytes": _b64.b64encode(buf.tobytes()).decode(), "access_token": access_token},
                               timeout=60).json()
                imgs = ir.get("images") or {}
                thumb_hash = next(iter(imgs.values())).get("hash", "") if imgs else ""
                logger.info("Uploaded video thumbnail hash=%s", thumb_hash)
            else:
                logger.warning("cv2 could not read first frame for thumbnail")
        except Exception as te:
            logger.warning("Thumbnail extraction failed: %s", te, exc_info=True)
        finally:
            if own_tmp:
                os.unlink(tmp_path)

        # ── 5. Wait until Meta has processed it (an ad on an unprocessed video fails 1885252) ──
        import time as _t
        deadline = _t.time() + 20 * 60
        while True:
            try:
                st = _req.get(f"https://graph.facebook.com/{api_version}/{video_id}",
                              params={"fields": "status", "access_token": access_token}, timeout=30).json()
                vs = ((st.get("status") or {}).get("video_status") or "")
            except Exception as e:
                vs = ""
                logger.warning("Video status check failed: %s", e)
            if vs == "ready":
                logger.info("Video %s processed and ready", video_id)
                break
            if vs == "error":
                raise RuntimeError(f"Meta could not process the video {video_id}: {st.get('status')}")
            if _t.time() > deadline:
                raise RuntimeError(f"Video {video_id} was still processing after 20 minutes; try again later")
            logger.info("Video %s still processing (%s)…", video_id, vs or "?")
            if progress:
                try: progress("processing", 0, 0)
                except Exception: pass
            _t.sleep(5)

        return video_id, thumb_hash

    # destination: "messenger" | "whatsapp" | "both"
    _DESTINATION_TYPE_MAP = {
        "messenger": "MESSENGER",
        "whatsapp":  "WHATSAPP",
        "both":      "MESSAGING_MESSENGER_WHATSAPP",
        "instagram": "INSTAGRAM_DIRECT",
    }

    _ig_cache: dict[str, str] = {}

    def instagram_for_page(self, page_id: str = "") -> str:
        """Instagram professional account linked to the Page (needed for IG Direct ads).
        Tries the Page's linked account, then the ad account's Instagram accounts."""
        page_id = page_id or self._page_id
        if page_id in self._ig_cache:
            return self._ig_cache[page_id]
        api = FacebookAdsApi.get_default_api()
        ig = ""
        for fields in ("instagram_business_account", "connected_instagram_account"):
            try:
                ig = ((api.call("GET", (page_id,), params={"fields": fields}).json() or {}).get(fields) or {}).get("id", "")
            except Exception as exc:
                logger.warning("IG lookup %s failed for page %s: %s", fields, page_id, exc)
            if ig:
                break
        if not ig and getattr(self, "_account_id", ""):
            try:
                rows = api.call("GET", (self._account_id, "instagram_accounts"),
                                params={"fields": "id"}).json().get("data", [])
                if len(rows) == 1:
                    ig = rows[0]["id"]
            except Exception as exc:
                logger.warning("IG lookup on ad account failed: %s", exc)
        if not ig:
            raise RuntimeError("这个 Facebook Page 没有连接 Instagram 账号，或工具的 System user 没有这个 IG 账号的权限，"
                               "所以建不了 IG Only 广告（在 Page 的 Linked accounts 连接 IG，并在 Business 设置把 IG 账号分配给 System user）")
        self._ig_cache[page_id] = ig
        return ig

    def create_messages_adset(
        self,
        campaign_id: str,
        name: str,
        daily_budget: float,
        interests: list[dict],
        destination: str = "messenger",
        saved_audience_id: str | None = None,
        custom_audience_id: str | list[str] | None = None,
        start_time: str = "",
        country: str = "",
        age_min: int = 35,
        age_max: int = 65,
        schedule: list[dict] | None = None,
        exclude_audience_ids: list[str] | None = None,
        genders: list[int] | None = None,
        status: str = "ACTIVE",
        locales: list[int] | None = None,
    ) -> dict:
        """Create a MESSAGES adset, ACTIVE unless told otherwise (its campaign stays PAUSED).
        locales: Meta language ids; None = Chinese (All), [] = all languages.
        A saved audience keeps its own language."""
        if locales is None:
            locales = [1004]   # 1004 = Chinese (All): Simplified + Traditional
        dest_type = self._DESTINATION_TYPE_MAP.get(destination, "MESSENGER")
        country = country or self.country_for(getattr(self, "_account_id", ""))

        if saved_audience_id:
            # Fetch targeting spec from the saved audience and apply it directly
            sa_data = FacebookAdsApi.get_default_api().call(
                "GET",
                (saved_audience_id,),
                params={"fields": "targeting"},
            ).json()
            targeting: dict[str, Any] = sa_data.get("targeting", {
                "geo_locations": {"countries": [country]},
            })
            targeting.pop("targeting_optimization", None)   # removed by Meta (error 1870197)
            params: dict[str, Any] = {
                "name": name,
                "campaign_id": campaign_id,
                "daily_budget": int(daily_budget * 100),
                "billing_event": "IMPRESSIONS",
                "optimization_goal": "CONVERSATIONS",
                "destination_type": dest_type,
                "targeting": targeting,
                "status": status,
                "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
            }
        elif custom_audience_id:
            # Custom Audience (engagement retarget list) — inside targeting spec
            params = {
                "name": name,
                "campaign_id": campaign_id,
                "daily_budget": int(daily_budget * 100),
                "billing_event": "IMPRESSIONS",
                "optimization_goal": "CONVERSATIONS",
                "destination_type": dest_type,
                "targeting": {
                    "geo_locations": {"countries": [country]},
                    "custom_audiences": [{"id": i} for i in ([custom_audience_id]
                                         if isinstance(custom_audience_id, str) else custom_audience_id)],
                    "age_min": age_min,
                    "age_max": age_max,
                },
                "status": status,
                "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
            }
        else:
            targeting: dict[str, Any] = {
                "geo_locations": {"countries": [country]},
                "age_min": age_min,
                "age_max": age_max,
                "targeting_automation": {"advantage_audience": 0},
            }
            if interests:
                targeting["flexible_spec"] = [{"interests": interests}]
            params = {
                "name": name,
                "campaign_id": campaign_id,
                "daily_budget": int(daily_budget * 100),
                "billing_event": "IMPRESSIONS",
                "optimization_goal": "CONVERSATIONS",
                "destination_type": dest_type,
                "targeting": targeting,
                "status": status,
                "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
            }
        params.update(self._compliance_params(country))
        if locales and not saved_audience_id:
            params["targeting"] = {**params["targeting"], "locales": locales}
        if genders in ([1], [2]):
            # 1 = male, 2 = female; empty = all (Meta's default)
            params["targeting"] = {**params["targeting"], "genders": genders}
        if exclude_audience_ids:
            # Exclude these custom audiences (e.g. Message 30D) from every targeting type
            have = params["targeting"].get("excluded_custom_audiences") or []
            ids = [a.get("id") for a in have] + [i for i in exclude_audience_ids if i not in {a.get("id") for a in have}]
            params["targeting"] = {**params["targeting"], "excluded_custom_audiences": [{"id": i} for i in ids]}
        if schedule:
            # Ad set scheduling: show ads only in these hours (ad account time zone)
            params["adset_schedule"] = schedule
            params["pacing_type"] = ["day_parting"]
        if start_time:
            params["start_time"] = start_time   # ISO 8601 with offset, e.g. 2026-11-12T09:00:00+08:00
        # Every destination needs the Page here, as Ads Manager sets it (Messenger, WhatsApp, both).
        params["promoted_object"] = {"page_id": self._page_id}
        result = self._call(self._account.create_ad_set, params=params)
        data = result.export_all_data()
        logger.info("Created adset %s (%s) destination=%s", data["id"], name, dest_type)
        return {"id": data["id"], "name": name}

    def create_ad_creative(
        self,
        name: str,
        ad_copy: str,
        image_hash: str | None,
        video_id: str | None,
        welcome_message: str,
        destination: str = "messenger",
        video_thumb_hash: str = "",
        headline: str = "",
        page_id: str = "",
        account_id: str = "",
    ) -> dict:
        """Create a CTM ad creative (Messenger, WhatsApp, or both). page_id / account_id
        override the current account's Page / account (used when copying to another Page)."""
        page_id   = page_id or self._page_id
        wa_number = settings.WHATSAPP_PHONE_NUMBER
        # Headline typed in the uploader wins; otherwise the per-account default.
        headline  = headline.strip() or self._HEADLINE_BY_ACCOUNT.get(
            getattr(self, "_account_id", ""), self._DEFAULT_HEADLINE
        )

        # Build call-to-action based on destination
        ig_id = self.instagram_for_page(page_id) if destination == "instagram" else ""
        if destination == "instagram":
            cta = {
                "type":  "INSTAGRAM_MESSAGE",
                "value": {"app_destination": "INSTAGRAM_DIRECT"},
            }
        elif destination == "whatsapp":
            cta = {
                "type":  "WHATSAPP_MESSAGE",
                "value": {"app_destination": "WHATSAPP"},
            }
        elif destination == "both":
            cta = {
                "type":  "MESSAGE_PAGE",
                "value": {"app_destination": "MESSENGER"},
            }
        else:  # messenger
            cta = {
                "type":  "MESSAGE_PAGE",
                "value": {"app_destination": "MESSENGER"},
            }

        # Message template for every destination. Messenger image ads keep it in link_data
        # (as before); it is also sent at creative level, which is the only place Meta
        # stores it for WhatsApp and video ads (checked by reading creatives back).
        pwm_image = welcome_message or None

        is_auto = destination == "both"
        if image_hash:
            link_spec: dict[str, Any] = {
                "message":        ad_copy,
                "name":           headline,
                "image_hash":     image_hash,
                "call_to_action": cta,
            }
            if pwm_image:
                link_spec["page_welcome_message"] = pwm_image
            if is_auto:
                link_spec["link"] = "https://fb.com/messenger_doc/"
            object_story_spec: dict[str, Any] = {
                "page_id":   page_id,
                "link_data": link_spec,
            }
            if destination == "instagram":
                link_spec["link"] = "https://www.instagram.com/"
        else:
            # Video ads (message template is set at creative level below)
            vid_spec: dict[str, Any] = {
                "message":        ad_copy,
                "title":          headline,
                "video_id":       video_id,
                "call_to_action": cta,
            }
            if video_thumb_hash:
                vid_spec["image_hash"] = video_thumb_hash   # thumbnail required by Meta
            object_story_spec = {
                "page_id":    page_id,
                "video_data": vid_spec,
            }

        if ig_id:
            object_story_spec["instagram_user_id"] = ig_id
        params = {
            "name": name,
            "object_story_spec": object_story_spec,
        }
        params["degrees_of_freedom_spec"] = MULTI_DESTINATION_DOF_SPEC
        if pwm_image:
            params["page_welcome_message"] = pwm_image
        if is_auto:
            # Auto destination: both buttons, Meta chooses per person (as Ads Manager does).
            params["asset_feed_spec"] = {
                "call_to_actions": [
                    {"type": "MESSAGE_PAGE",
                     "value": {"app_destination": "MESSENGER", "link": "https://fb.com/messenger_doc/"}},
                    {"type": "WHATSAPP_MESSAGE",
                     "value": {"app_destination": "WHATSAPP", "link": "https://api.whatsapp.com/send"}},
                ],
                "optimization_type": "DOF_MESSAGING_DESTINATION",
                "additional_data": {"multi_share_end_card": False, "is_click_to_message": True},
            }
        account = AdAccount(account_id if account_id.startswith("act_") else f"act_{account_id}") if account_id else self._account
        result = self._call(account.create_ad_creative, params=params)
        data = result.export_all_data()
        logger.info("Created creative %s (%s) page %s", data["id"], name, page_id)
        return {"id": data["id"], "name": name}

    def create_ad(self, name: str, adset_id: str, creative_id: str, status: str = "ACTIVE") -> dict:
        """Create an ad, ACTIVE unless told otherwise (its campaign stays PAUSED, so nothing delivers yet)."""
        params = {
            "name": name,
            "adset_id": adset_id,
            "creative": {"creative_id": creative_id},
            "status": status,
        }
        result = self._call(self._account.create_ad, params=params)
        data = result.export_all_data()
        logger.info("Created ad %s (%s)", data["id"], name)
        return {"id": data["id"], "name": name}


# Module-level singleton — import this everywhere
meta_client = MetaClient()
