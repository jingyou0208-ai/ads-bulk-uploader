"""Daily spend upload to a Google Sheet (read by ChatGPT through Google Drive).

Every day after GSHEET_TIME the app sends yesterday and the day before (Meta keeps
filling in late conversions) to a Google Apps Script web app, which replaces those
dates' rows. If the Mac was asleep at that time, the loop runs as soon as it wakes.
Nothing on this Mac is opened to the internet: the app only sends data out."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime, timedelta

import redis as _redis_lib
import requests

from app.config import settings

log = logging.getLogger(__name__)
_redis = _redis_lib.from_url(settings.REDIS_URL, decode_responses=True)
_DONE_KEY = "gsheet:last_done"      # yesterday's date once it was sent
_STATUS_KEY = "gsheet:status"
_LOCK_KEY = "gsheet:lock"           # two uvicorn workers: only one sends

ACCOUNT_HEADERS = ["日期", "广告账户", "花费 RM", "Retarget 花费 RM", "对外 花费 RM",
                   "Retarget 对话数", "对外 对话数", "Retarget 新联系人", "对外 新联系人", "Comment",
                   "Retarget 每个对话成本 RM", "对外 每个对话成本 RM", "购买", "ROAS", "曝光", "每千次曝光成本 RM"]
ADSET_HEADERS = ["日期", "广告账户", "Retarget/对外", "分类", "Ad set", "花费 RM", "对话数", "新联系人", "Comment",
                 "每个对话成本 RM", "购买", "ROAS", "曝光", "频率"]


def _accounts() -> list[str]:
    return [a.strip() for a in settings.GSHEET_ACCOUNTS.split(",") if a.strip()]


def _account_names(ids: list[str]) -> dict[str, str]:
    out = {}
    for aid in ids:
        try:
            r = requests.get(f"https://graph.facebook.com/v25.0/{aid}", timeout=30,
                             params={"fields": "name"},
                             headers={"Authorization": f"Bearer {settings.META_ACCESS_TOKEN}"}).json()
            out[aid] = r.get("name") or aid
        except Exception:
            out[aid] = aid
    return out


def build_rows(day: str) -> dict[str, list[list]]:
    """Account totals and ad set rows for one day, using F.R.I.D.A.Y.'s own rules."""
    from app.api.routes.friday import _categorize, _client
    ids = _accounts()
    names = _account_names(ids)
    acc_rows, set_rows = [], []
    for aid in ids:
        ads = _client.get_ads_for_friday(aid, day, day)
        tot = {"spend": 0.0, "rt": 0.0, "cold": 0.0, "msg": 0, "new": 0, "pur": 0, "imp": 0, "roas_x": 0.0, "com": 0,
               "msg_rt": 0, "msg_cold": 0, "new_rt": 0, "new_cold": 0}
        sets: dict[str, dict] = {}
        for ad in ads:
            cat, _, is_rt = _categorize(ad["ad_name"], ad.get("adset_name", ""))
            sp = float(ad.get("spend") or 0)
            tot["spend"] += sp
            tot["rt" if is_rt else "cold"] += sp
            tot["msg"] += ad.get("messages", 0)
            tot["new"] += ad.get("new_contacts", 0)
            tot["com"] += ad.get("comments", 0)
            side = "rt" if is_rt else "cold"
            tot["msg_" + side] += ad.get("messages", 0)
            tot["new_" + side] += ad.get("new_contacts", 0)
            tot["pur"] += ad.get("purchases", 0)
            tot["imp"] += ad.get("impressions", 0)
            tot["roas_x"] += (ad.get("roas") or 0) * sp
            k = ad.get("adset_id") or ad.get("adset_name", "")
            s = sets.setdefault(k, {"name": ad.get("adset_name", ""), "cat": cat, "rt": is_rt,
                                    "spend": 0.0, "msg": 0,
                                    "new": 0, "com": 0, "pur": 0, "imp": 0, "roas_x": 0.0, "freq_x": 0.0})
            s["spend"] += sp; s["msg"] += ad.get("messages", 0); s["new"] += ad.get("new_contacts", 0); s["com"] += ad.get("comments", 0)
            s["pur"] += ad.get("purchases", 0); s["imp"] += ad.get("impressions", 0)
            s["roas_x"] += (ad.get("roas") or 0) * sp
            s["freq_x"] += (ad.get("frequency") or 0) * ad.get("impressions", 0)
        r2 = lambda v: round(v, 2)
        cpc = lambda sp, n: r2(sp / n) if n else ""
        acc_rows.append([day, names[aid], r2(tot["spend"]), r2(tot["rt"]), r2(tot["cold"]),
                         tot["msg_rt"], tot["msg_cold"], tot["new_rt"], tot["new_cold"], tot["com"],
                         cpc(tot["rt"], tot["msg_rt"]), cpc(tot["cold"], tot["msg_cold"]), tot["pur"],
                         r2(tot["roas_x"] / tot["spend"]) if tot["spend"] else "", tot["imp"],
                         r2(tot["spend"] / tot["imp"] * 1000) if tot["imp"] else ""])
        for s in sorted(sets.values(), key=lambda x: -x["spend"]):
            if s["spend"] <= 0 and not s["msg"] and not s["com"]:
                continue
            set_rows.append([day, names[aid], "Retarget" if s["rt"] else "对外", s["cat"], s["name"],
                             r2(s["spend"]), s["msg"], s["new"], s["com"], r2(s["spend"] / s["msg"]) if s["msg"] else "",
                             s["pur"], r2(s["roas_x"] / s["spend"]) if s["spend"] else "", s["imp"],
                             r2(s["freq_x"] / s["imp"]) if s["imp"] else ""])
    return {"每日广告费用": acc_rows, "每日 Ad set": set_rows}


def send(days: list[str]) -> dict:
    if not settings.GSHEET_WEBHOOK_URL:
        raise RuntimeError("GSHEET_WEBHOOK_URL is not set in backend/.env")
    sheets = {"每日广告费用": []}   # 每日 Ad set not wanted (user, 2026-12-02)
    for d in days:
        part = build_rows(d)
        for k in sheets:
            sheets[k] += part[k]
    body = {"secret": settings.GSHEET_SECRET, "dates": days,
            "headers": {"每日广告费用": ACCOUNT_HEADERS}, "sheets": sheets}
    r = requests.post(settings.GSHEET_WEBHOOK_URL, data=json.dumps(body, ensure_ascii=False).encode(),
                      headers={"Content-Type": "application/json"}, timeout=120)
    try:
        res = r.json()
    except ValueError:
        raise RuntimeError(f"Google Sheet replied {r.status_code}: {r.text[:200]}")
    if not res.get("ok"):
        raise RuntimeError(f"Google Sheet error: {res.get('error') or res}")
    return {"dates": days, "rows": {k: len(v) for k, v in sheets.items()}}


def run_once(force: bool = False) -> dict | None:
    """Send yesterday + the day before if not sent yet today (or force)."""
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    if not force and _redis.get(_DONE_KEY) == yesterday:
        return None
    if not _redis.set(_LOCK_KEY, "1", nx=True, ex=900):
        return None
    try:
        days = [(date.today() - timedelta(days=2)).isoformat(), yesterday]
        out = send(days)
        _redis.set(_DONE_KEY, yesterday)
        _redis.set(_STATUS_KEY, json.dumps({"ok": True, "at": datetime.now().isoformat(timespec="seconds"), **out}, ensure_ascii=False))
        log.info("Google Sheet upload done: %s", out)
        return out
    except Exception as exc:
        _redis.set(_STATUS_KEY, json.dumps({"ok": False, "at": datetime.now().isoformat(timespec="seconds"),
                                            "error": str(exc)[:300]}, ensure_ascii=False))
        log.warning("Google Sheet upload failed: %s", exc)
        raise
    finally:
        _redis.delete(_LOCK_KEY)


async def loop() -> None:
    """Check every 5 minutes; after GSHEET_TIME, send once a day (catches up after sleep)."""
    await asyncio.sleep(30)
    while True:
        try:
            if settings.GSHEET_WEBHOOK_URL:
                hh, mm = (int(x) for x in settings.GSHEET_TIME.split(":"))
                now = datetime.now()
                if (now.hour, now.minute) >= (hh, mm):
                    await asyncio.to_thread(run_once)
        except Exception:
            pass   # status is in Redis; tried again in 5 minutes
        await asyncio.sleep(300)
