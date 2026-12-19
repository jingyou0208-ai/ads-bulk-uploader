"""
Bulk Ad Upload — upload multiple images, pick copies & keyword groups,
auto-create a NEW campaign per image with strict naming format:
  {uploader} - {DDMMYYYY} - 单图 {title} - 40-65+
"""
from __future__ import annotations

import asyncio
import logging
import json
import time
import re
import uuid
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel
from tenacity import RetryError as _RetryError


def _unwrap(exc: Exception) -> Exception:
    """Unwrap tenacity RetryError to surface the underlying Facebook API error."""
    if isinstance(exc, _RetryError) and exc.last_attempt:
        return exc.last_attempt.exception() or exc
    return exc

from app.defaults import (
    KEYWORD_GROUPS, KEYWORD_GROUPS_BY_ACCOUNT, KEYWORD_GROUPS_STRENGTH_RETARGET,
    PAGE_WELCOME_MESSAGE, STRENGTH_WELCOME_NORMAL, STRENGTH_WELCOME_RETARGET,
    MY3_WELCOME_MESSAGE,
)
from app.api.routes import auto_comments
from app.services.ai_engine import _redis
from app.config import settings

router = APIRouter()

_BULK_DIR = Path(__file__).parent.parent.parent / "static" / "bulk"
_BULK_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
ALLOWED_VIDEO_TYPES = {"video/mp4", "video/quicktime", "video/mov", "video/mpeg", "video/x-m4v"}
ALLOWED_TYPES       = ALLOWED_IMAGE_TYPES | ALLOWED_VIDEO_TYPES
MAX_IMAGE_MB        = 20
MAX_VIDEO_MB        = 4000   # Meta allows up to 4 GB per ad video; streamed, never held in memory

_COPY_KEY = "library:copies"
_JOB_KEY  = "bulk:job"
_JOB_STATUS = "bulk:job:status"

# Language choices on the create page -> Meta language ids ([] = all languages)
_LANGUAGES = {"zh": [1004], "zh_en": [1004, 1001], "en": [1001], "ms": [41], "all": []}


# ── Helpers ───────────────────────────────────────────────────────────────────

def _extract_title(filename: str) -> str:
    """Strip extension and clean up the filename to use as ad title."""
    name = Path(filename).stem.strip()
    # Remove common separators at start/end
    name = re.sub(r'^[-_\s]+|[-_\s]+$', '', name)
    return name or filename


def _campaign_name(
    uploader: str,
    title: str,
    ad_type: str = "normal",
    name_format: str = "",
    media_type: str = "image",
    audience: str = "",
    type_label: str = "",
    copy_name: str = "",
    age: str = "35-65",
    gender: str = "ALL",
) -> str:
    """Fill the campaign name format; {date} is the day of publishing (DDMMYYYY)."""
    date_str = datetime.now().strftime("%d%m%Y")
    uploader = uploader.strip() or settings.UPLOADER_NAME or "ADS"
    if name_format.strip():
        label = type_label.strip() or ("Video" if media_type.startswith("video") else "单图")
        return (name_format.strip()
                .replace("{name}", uploader)
                .replace("{date}", date_str)
                .replace("{type}", label)
                .replace("{title}", title)
                .replace("{copy}", copy_name)
                .replace("{audience}", audience)
                .replace("{age}", age)
                .replace("{gender}", gender))
    prefix = f"Retarget {uploader}" if ad_type == "retarget" else uploader
    return f"{prefix} - {date_str} - 单图 {title} - 40-65+"


def _short_err(exc) -> str:
    """Meta's own explanation of a failed call, without the request params."""
    exc = getattr(exc, "last_attempt", None) and exc.last_attempt.exception() or exc
    if hasattr(exc, "api_error_code"):
        try:
            body = exc.body() if callable(exc.body) else exc.body
            err = (body or {}).get("error", {}) if isinstance(body, dict) else {}
        except Exception:
            err = {}
        title = err.get("error_user_title") or ""
        msg = err.get("error_user_msg") or exc.api_error_message() or ""
        code = f"Meta error {exc.api_error_code()}" + (f"/{exc.api_error_subcode()}" if exc.api_error_subcode() else "")
        return f"{title + ': ' if title else ''}{msg} ({code})"
    return str(exc)[:300]


def _audience_label(label: str) -> str:
    """Short audience name for campaign names: 'NIL (no keyword targeting)' -> 'NIL'."""
    return re.sub(r"\s*\(.*?\)\s*$", "", label).strip() or label


# ── Ad accounts ──────────────────────────────────────────────────────────────

@router.get("/me")
async def me():
    """Per-install settings the pages need (UPLOADER_NAME in backend/.env)."""
    from app.config import settings
    return {"uploader": settings.UPLOADER_NAME}


@router.get("/accounts")
async def list_accounts():
    from app.services.meta_client import meta_client
    from app.config import settings
    accounts = await asyncio.to_thread(meta_client.list_ad_accounts)
    default_id = settings.AD_ACCOUNT_ID
    if not default_id.startswith("act_"):
        default_id = f"act_{default_id}"
    # Mark the default account
    countries = await asyncio.gather(*[asyncio.to_thread(meta_client.country_for, a["id"]) for a in accounts])
    for a, c in zip(accounts, countries):
        a["is_default"] = (a["id"] == default_id)
        a["country"] = c
    return accounts


# ── Keyword groups ────────────────────────────────────────────────────────────

def _kw_key(account_id: str) -> str:
    aid = account_id if account_id.startswith("act_") else f"act_{account_id}"
    return f"bulk:kwgroups:{aid}"


def _custom_groups(account_id: str) -> dict[str, dict]:
    """Keyword groups the user made for this ad account (stored in Redis)."""
    if not account_id:
        return {}
    raw = _redis.hgetall(_kw_key(account_id)) or {}
    out = {}
    for k, v in raw.items():
        k = k.decode() if isinstance(k, bytes) else k
        out[k] = json.loads(v)
    return out


def _groups_for(account_id: str) -> dict[str, dict]:
    """Built-in keyword groups, the account's own, and saved LAA audiences (Include)."""
    base = KEYWORD_GROUPS_BY_ACCOUNT.get(account_id or "") or KEYWORD_GROUPS
    # Built-in interest groups removed from the uploader (user, 2026-12-06); only NIL (no interests) stays built in.
    base = {k: v for k, v in base.items() if not v.get("interests")}
    laa = {}
    if account_id:
        for k, v in (_redis.hgetall(_aud_key(account_id)) or {}).items():
            d = json.loads(v)
            if _aud_kind(d.get("audiences", [])) == "include":
                laa[k.decode() if isinstance(k, bytes) else k] = {
                    "label": d["name"], "custom_audience_id": [a["id"] for a in d["audiences"]]}
    return {**base, **_custom_groups(account_id), **laa}


@router.get("/keyword-groups")
async def list_keyword_groups(account_id: str = "", ad_type: str = "normal"):
    custom = _custom_groups(account_id)
    return [
        {"id": kid, "label": grp["label"], "custom": kid in custom,
         "interests": [i.get("name", "") for i in grp.get("interests", [])]}
        for kid, grp in _groups_for(account_id).items() if not kid.startswith("a_")
    ]


class _KwGroupRequest(BaseModel):
    account_id: str
    label: str
    interests: list[dict] = []   # [{"id": "...", "name": "..."}]; empty = no keyword targeting


@router.post("/keyword-groups")
async def create_keyword_group(req: _KwGroupRequest):
    label = req.label.strip()
    if not req.account_id or not label:
        raise HTTPException(400, "Account and name are required")
    interests = [{"id": str(i["id"]), "name": str(i.get("name", ""))} for i in req.interests if i.get("id")]
    kid = "c_" + uuid.uuid4().hex[:8]
    _redis.hset(_kw_key(req.account_id), kid, json.dumps({"label": label, "interests": interests}, ensure_ascii=False))
    return {"id": kid, "label": label, "custom": True, "interests": [i["name"] for i in interests]}


@router.delete("/keyword-groups/{kid}")
async def delete_keyword_group(kid: str, account_id: str):
    if not kid.startswith("c_"):
        raise HTTPException(400, "Built-in keyword groups cannot be deleted")
    if not _redis.hdel(_kw_key(account_id), kid):
        raise HTTPException(404, "Keyword group not found")
    return {"ok": True}


@router.get("/interest-search")
async def interest_search(q: str):
    """Search Meta interests by keyword, for building a keyword group."""
    import requests
    q = q.strip()
    if len(q) < 2:
        return []
    r = await asyncio.to_thread(lambda: requests.get(
        "https://graph.facebook.com/v25.0/search", timeout=20,
        params={"type": "adinterest", "q": q, "limit": 25, "locale": "en_US",
                "access_token": settings.META_ACCESS_TOKEN}).json())
    if "error" in r:
        raise HTTPException(502, r["error"].get("message", "Interest search failed"))
    return [{"id": i["id"], "name": i["name"],
             "size": i.get("audience_size_upper_bound") or i.get("audience_size"),
             "path": " > ".join(i.get("path", [])[:-1])}
            for i in r.get("data", [])]


# ── Audiences: the account's real custom audiences + saved exclusion audiences ──

@router.get("/account-audiences")
async def account_audiences(account_id: str):
    """Every custom audience in the ad account, with its exact Ads Manager name."""
    import requests
    aid = account_id if account_id.startswith("act_") else f"act_{account_id}"

    def fetch() -> list[dict]:
        url, params, out = f"https://graph.facebook.com/v25.0/{aid}/customaudiences", {
            "fields": "name,subtype", "limit": 500, "access_token": settings.META_ACCESS_TOKEN}, []
        while url and len(out) < 3000:
            r = requests.get(url, params=params, timeout=30).json()
            if "error" in r:
                raise HTTPException(502, r["error"].get("message", "Could not load audiences"))
            out += r.get("data", [])
            url, params = (r.get("paging") or {}).get("next"), None
        return out

    data = await asyncio.to_thread(fetch)
    return sorted(({"id": a["id"], "name": a["name"], "subtype": a.get("subtype", ""),
                    "short": _short_audience_name(a["name"]), "laa": _laa_parts(a["name"])} for a in data),
                  key=lambda a: a["name"].lower())


_AUD_TYPE_RE = re.compile(r"\b(messaged?|engaged?|engagement|purchased?)\s*(\d+)\s*d\b", re.I)
# The country is optional: "Lookalike (MY, 2% to 4%) - X" and "Lookalike (2% to 4%) - X" both occur
_LAA_RE = re.compile(r"^\s*lookalike\s*\((?:[^)]*,\s*)?([\d.]+)%(?:\s*to\s*([\d.]+)%)?\)\s*-\s*(.*)$", re.I)


def _short_audience_name(name: str) -> str:
    """Name without the product: "Product - Engaged 180D" -> "Engaged 180D",
    "Lookalike (MY, 2% to 4%) - Product Purchase 90D" -> "LAA 2-4% Purchase 90D"."""
    def kind(text: str) -> str:
        m = _AUD_TYPE_RE.search(text)
        if m:
            w = m.group(1).lower()
            label = "Message" if w.startswith("messag") else "Engaged" if w.startswith("engag") else "Purchase"
            return f"{label} {int(m.group(2))}D"
        if re.search(r"customer\s*list", text, re.I):
            return "Customer List"
        return ""
    laa = _laa_parts(name)
    if laa:
        return f"LAA {_pct(laa['lo'], laa['hi'])} {laa['rest']}".strip()
    return kind(name) or name


def _num(x: str) -> float:
    return float(x)


def _pct(lo: float, hi: float) -> str:
    f = lambda v: f"{v:g}%"
    return f(lo) if lo == hi else f"{f(lo)}-{f(hi)}"


def _laa_parts(name: str) -> dict | None:
    """Lookalike (MY, 2% to 4%) - Product Purchase 90D -> {lo: 2, hi: 4, rest: "Purchase 90D"}."""
    m = _LAA_RE.match(name)
    if not m:
        return None
    lo = _num(m.group(1)); hi = _num(m.group(2)) if m.group(2) else lo
    rest_raw = m.group(3)
    t = _AUD_TYPE_RE.search(rest_raw)
    if t:
        w = t.group(1).lower()
        rest = ("Message" if w.startswith("messag") else "Engaged" if w.startswith("engag") else "Purchase") + f" {int(t.group(2))}D"
    elif re.search(r"customer\s*list", rest_raw, re.I):
        rest = "Customer List"
    else:
        rest = re.sub(r"\.(csv|txt|xlsx?)$", "", rest_raw.strip(), flags=re.I)
    return {"lo": lo, "hi": hi, "rest": rest}


def _auto_audience_name(names: list[str]) -> str:
    """One name for several picked audiences. Lookalikes of the same source merge their
    ranges: 2% + 2%-4% + 4%-6% Purchase 90D -> "LAA 2%-6% Purchase 90D"."""
    out, laa = [], {}
    for n in names:
        p = _laa_parts(n)
        if p:
            if p["rest"] not in laa:
                laa[p["rest"]] = [p["lo"], p["hi"]]
                out.append(("laa", p["rest"]))
            else:
                r = laa[p["rest"]]; r[0] = min(r[0], p["lo"]); r[1] = max(r[1], p["hi"])
        else:
            sn = _short_audience_name(n)
            if ("x", sn) not in out:
                out.append(("x", sn))
    return " + ".join(f"LAA {_pct(*laa[v])} {v}" if k == "laa" else v for k, v in out)


def _aud_kind(audiences: list[dict]) -> str:
    """Lookalikes are for Include; everything else (Message / Engaged / Purchase) for Exclude."""
    return "include" if audiences and all(_LAA_RE.match(a.get("name", "")) for a in audiences) else "exclude"


def _aud_key(account_id: str) -> str:
    aid = account_id if account_id.startswith("act_") else f"act_{account_id}"
    return f"bulk:audiences:{aid}"


@router.get("/saved-audiences")
async def list_saved_audiences(account_id: str):
    """Exclusion audiences saved for this account: your name -> one or more real audiences."""
    raw = _redis.hgetall(_aud_key(account_id)) or {}
    out = []
    for k, v in raw.items():
        d = json.loads(v)
        out.append({"id": k.decode() if isinstance(k, bytes) else k, **d, "kind": _aud_kind(d.get("audiences", []))})
    return sorted(out, key=lambda a: a.get("created_at", ""))


class _SavedAudienceRequest(BaseModel):
    account_id: str
    name: str = ""                 # empty = use the real audience's name
    audiences: list[dict]          # [{"id": "...", "name": "..."}] real custom audiences


@router.post("/saved-audiences")
async def create_saved_audience(req: _SavedAudienceRequest):
    auds = [{"id": str(a["id"]), "name": str(a.get("name", ""))} for a in req.audiences if a.get("id")]
    if not req.account_id or not auds:
        raise HTTPException(400, "Pick at least one audience")
    name = req.name.strip() or _auto_audience_name([a["name"] for a in auds])
    sid = "a_" + uuid.uuid4().hex[:8]
    item = {"name": name[:60], "audiences": auds, "created_at": datetime.utcnow().isoformat()}
    _redis.hset(_aud_key(req.account_id), sid, json.dumps(item, ensure_ascii=False))
    return {"id": sid, **item, "kind": _aud_kind(auds)}


@router.delete("/saved-audiences/{sid}")
async def delete_saved_audience(sid: str, account_id: str):
    if not _redis.hdel(_aud_key(account_id), sid):
        raise HTTPException(404, "Saved audience not found")
    return {"ok": True}


# ── Message templates (detected from existing ads) ───────────────────────────

_TPL_TTL = 600


def _tpl_preview(raw: str) -> dict:
    text, buttons = "", []
    try:
        d = json.loads(raw)
        msg = (d.get("text_format") or {}).get("message") or {}
        text = msg.get("text") or ""
        buttons = [b.get("title", "") for b in msg.get("ice_breakers") or []]
        fu = d.get("auto_follow_up") or {}
        if not text:
            text = fu.get("text") or ""
        if not buttons:
            buttons = [q.get("title", "") for q in fu.get("quick_replies") or []]
    except Exception:
        text = raw[:160]
    return {"text": text, "buttons": [b for b in buttons if b]}


def _seen_tpl(aid: str) -> dict:
    """Every template ever found in this account: raw -> {ads, latest, born}."""
    return {(k.decode() if isinstance(k, bytes) else k): json.loads(v)
            for k, v in (_redis.hgetall(f"bulk:tpl:seen:{aid}") or {}).items()}


def _remember_tpl(aid: str, found: dict) -> None:
    if not found:
        return
    old = _seen_tpl(aid)
    pipe = _redis.pipeline()
    for raw, d in found.items():
        o = old.get(raw, {})
        pipe.hset(f"bulk:tpl:seen:{aid}", raw, json.dumps({
            "ads": max(o.get("ads", 0), d.get("ads", 0)),
            "latest": max(o.get("latest", ""), d.get("latest", "") or ""),
            "born": max(o.get("born", ""), d.get("born", "") or ""),
            "pages": sorted(set(o.get("pages") or []) | set(d.get("pages") or []))}, ensure_ascii=False))
    pipe.execute()


def _full_tpl_scan(aid: str, cap: int = 20000) -> None:
    """Read the welcome message of every ad in the account (all time), once."""
    import logging
    from facebook_business.adobjects.adaccount import AdAccount
    from app.services.meta_client import meta_client  # noqa: F401  (sets up the Meta SDK)
    found: dict[str, dict] = {}
    n = 0
    try:
        for ad in AdAccount(aid).get_ads(fields=["created_time", "updated_time", "creative{object_story_spec,page_welcome_message}"],
                                         params={"limit": 200}):
            n += 1
            oss = (ad.get("creative") or {}).get("object_story_spec") or {}
            ld = oss.get("link_data") or oss.get("video_data") or {}
            pwm = (ld.get("page_welcome_message") or ((ld.get("call_to_action") or {}).get("value") or {}).get("page_welcome_message")
                   or (ad.get("creative") or {}).get("page_welcome_message"))   # video / WhatsApp ads keep it here
            if pwm:
                raw = pwm if isinstance(pwm, str) else json.dumps(pwm, ensure_ascii=False)
                d = found.setdefault(raw, {"ads": 0, "latest": "", "born": "", "pages": []})
                d["ads"] += 1
                if oss.get("page_id") and oss["page_id"] not in d["pages"]:
                    d["pages"].append(str(oss["page_id"]))
                d["latest"] = max(d["latest"], ad.get("updated_time") or ad.get("created_time", ""))
                d["born"] = max(d["born"], ad.get("created_time", ""))
            if n >= cap:
                break
        _remember_tpl(aid, found)
        _redis.set(f"bulk:tpl:full3:{aid}", datetime.utcnow().isoformat())
        _redis.delete(f"bulk:tpl3:{aid}")
        logging.getLogger(__name__).info("full template scan %s: %d ads, %d templates", aid, n, len(found))
    except Exception as exc:
        logging.getLogger(__name__).warning("full template scan failed for %s: %r", aid, exc)
    finally:
        _redis.delete(f"bulk:tpl:full_lock:{aid}")


@router.get("/message-templates")
def list_message_templates(account_id: str, refresh: bool = False, page_id: str = ""):
    """Templates found on this account's ads. With page_id: only the ones used on that Page
    (Ads Manager only recognises a template on the Page it was saved on)."""
    aid = account_id if account_id.startswith("act_") else f"act_{account_id}"
    return _tpls_for_page(_with_tpl_names(_list_templates_all(aid, refresh), aid), page_id)


def _tpl_version(raw: str) -> int:
    """template_version in the template JSON: 0 = never saved on the Page; -1 = not given."""
    try:
        d = json.loads(raw)
    except Exception:
        return -1
    v = d.get("template_version")
    if not d.get("template_id"):
        return 0
    try:
        return int(v)
    except (TypeError, ValueError):
        return -1


def _mark_tpl_status(tpls: list[dict]) -> list[dict]:
    """saved = the Page's current saved version (Ads Manager shows it selected);
    unsaved = never saved (version 0); old = an older version of a saved template.
    Saved ones first, then the rest, each newest first."""
    top: dict[str, int] = {}
    for t in tpls:
        tid, v = _template_id(t.get("raw", "")), _tpl_version(t.get("raw", ""))
        if tid and v > 0:
            top[tid] = max(top.get(tid, 0), v)
    for t in tpls:
        tid, v = _template_id(t.get("raw", "")), _tpl_version(t.get("raw", ""))
        t["status"] = ("unsaved" if v == 0 else "" if v < 0
                       else "saved" if v >= top.get(tid, 0) else "old")
    rank = {"saved": 0, "": 1, "old": 2, "unsaved": 3}
    return sorted(tpls, key=lambda t: rank[t["status"]])   # stable: keeps newest-first inside


def _tpls_for_page(out: dict, page_id: str) -> dict:
    if not page_id:
        return {**out, "templates": _mark_tpl_status([dict(t) for t in out.get("templates", [])])}
    keep = []
    for t in out.get("templates", []):
        by = t.get("raw_by_page") or {}
        if page_id in by:
            keep.append({**t, "raw": by[page_id]})
        elif not by and out.get("scanning_older"):
            keep.append(t)          # Page not known yet (old record, rescan running)
    return {**out, "templates": _mark_tpl_status(keep), "page_id": page_id}


def _list_templates_all(aid: str, refresh: bool = False) -> dict:
    from facebook_business.adobjects.adaccount import AdAccount
    key = f"bulk:tpl3:{aid}"
    if not refresh:
        cached = _redis.get(key)
        if cached:
            return json.loads(cached)
    counts: dict[str, int] = {}
    latest: dict[str, str] = {}     # raw -> newest ad updated_time using it (a template swap on an old ad counts)
    born: dict[str, str] = {}       # raw -> newest ad created_time (decides which text of one template is newer)
    pages: dict[str, set] = {}      # raw -> Pages whose ads use it
    scanned = 0

    def _take(raw_pwm, when, created="", page=""):
        raw = raw_pwm if isinstance(raw_pwm, str) else json.dumps(raw_pwm, ensure_ascii=False)
        counts[raw] = counts.get(raw, 0) + 1
        if page:
            pages.setdefault(raw, set()).add(str(page))
        latest[raw] = max(latest.get(raw, ""), when or "")
        born[raw] = max(born.get(raw, ""), created or "")

    # Ads made or edited in the last 60 days (Meta returns them in no time order).
    since = int(time.time()) - 60 * 86400
    for ad in AdAccount(aid).get_ads(fields=["created_time", "updated_time", "creative{object_story_spec,page_welcome_message}"],
                                     params={"limit": 200, "filtering": [
                                         {"field": "updated_time", "operator": "GREATER_THAN", "value": since}]}):
        scanned += 1
        oss = (ad.get("creative") or {}).get("object_story_spec") or {}
        ld = oss.get("link_data") or oss.get("video_data") or {}
        pwm = (ld.get("page_welcome_message") or ((ld.get("call_to_action") or {}).get("value") or {}).get("page_welcome_message")
               or (ad.get("creative") or {}).get("page_welcome_message"))   # video / WhatsApp ads keep it here
        if pwm:
            _take(pwm, ad.get("updated_time") or ad.get("created_time", ""), ad.get("created_time", ""), oss.get("page_id", ""))
        if scanned >= 3000:
            break
    if not counts:   # quiet account: fall back to any 200 creatives
        for cr in AdAccount(aid).get_ad_creatives(fields=["object_story_spec", "page_welcome_message"], params={"limit": 50}):
            scanned += 1
            oss = cr.get("object_story_spec") or {}
            pwm = (oss.get("link_data") or {}).get("page_welcome_message") or cr.get("page_welcome_message")
            if pwm:
                _take(pwm, "", "", oss.get("page_id", ""))
            if scanned >= 200:
                break
    # Templates seen before stay listed (older ones too), and the account's whole history
    # is scanned once in the background, so templates last used long ago also show up.
    _remember_tpl(aid, {r: {"ads": counts[r], "latest": latest[r], "born": born.get(r, ""),
                            "pages": sorted(pages.get(r, ()))} for r in counts})
    for r, d in _seen_tpl(aid).items():
        pages.setdefault(r, set()).update(d.get("pages") or [])
        if r not in counts:
            counts[r], latest[r], born[r] = d.get("ads", 0), d.get("latest", ""), d.get("born", "")
    scanning_older = not _redis.get(f"bulk:tpl:full3:{aid}")
    if scanning_older and _redis.set(f"bulk:tpl:full_lock:{aid}", "1", nx=True, ex=1800):
        import threading
        threading.Thread(target=_full_tpl_scan, args=(aid,), daemon=True).start()
    merged: dict[tuple, dict] = {}
    # Within one greeting: the highest saved version wins, then the newest.
    for raw, n in sorted(counts.items(), key=lambda x: (_tpl_version(x[0]), latest[x[0]]), reverse=True):
        pv = _tpl_preview(raw)
        k = (pv["text"], tuple(pv["buttons"]))
        by_page = {p: raw for p in pages.get(raw, ())}     # newest raw first, so setdefault keeps it
        if k in merged:
            for p, r in by_page.items():
                merged[k]["raw_by_page"].setdefault(p, r)
            merged[k]["ads"] += n
            merged[k]["latest"] = max(merged[k]["latest"], latest[raw])
            merged[k]["born"] = max(merged[k]["born"], born.get(raw, ""))
        else:
            merged[k] = {"ads": n, "raw": raw, "latest": latest[raw], "born": born.get(raw, ""),
                         "raw_by_page": by_page, **pv}
    # Newest first: by the last time an ad using it was made or edited. (Different templates in
    # Ads Manager can share one template_id, so old/new versions can't be told apart.)
    tpls = sorted(merged.values(), key=lambda t: t["latest"], reverse=True)
    for i, t in enumerate(tpls):
        t["id"] = f"t{i}"
        t.pop("born", None)
        t["last_used"] = t["latest"][:10]
    out = {"scanned": scanned, "templates": tpls, "scanning_older": scanning_older}
    _redis.setex(key, 60 if scanning_older else _TPL_TTL, json.dumps(out))
    return out


def _template_id(raw: str) -> str:
    try:
        return str(json.loads(raw).get("template_id") or "")
    except Exception:
        return ""


def _meta_template_names(aid: str) -> dict[str, str]:
    """{template_id: name} as listed in Ads Manager (the Page's welcome message flows).

    Needs a token that can read a Page access token (Page permissions); returns {} otherwise.
    """
    import logging
    import requests
    from app.services.meta_client import meta_client

    page_id = meta_client._PAGE_ID_BY_ACCOUNT.get(aid, "")
    if not page_id:
        return {}
    cache_key = f"bulk:tpl_meta_names:{page_id}"
    cached = _redis.get(cache_key)
    if cached:
        return json.loads(cached)
    names: dict[str, str] = {}
    base = "https://graph.facebook.com/v25.0"
    try:
        r = requests.get(f"{base}/{page_id}", params={"fields": "access_token"},
                         headers={"Authorization": f"Bearer {settings.META_ACCESS_TOKEN}"}, timeout=20)
        page_token = r.json().get("access_token") if r.ok else None
        url, params = f"{base}/{page_id}/welcome_message_flows", {"fields": "id,name", "limit": 100}
        while page_token and url:
            r = requests.get(url, params=params, headers={"Authorization": f"Bearer {page_token}"}, timeout=20)
            data = r.json() if r.ok else {}
            for flow in data.get("data", []):
                if flow.get("id") and flow.get("name"):
                    names[str(flow["id"])] = flow["name"]
            url, params = (data.get("paging") or {}).get("next"), None
    except Exception as exc:
        logging.getLogger(__name__).warning("template names unavailable for %s: %r", page_id, exc)
    if names:
        _redis.setex(cache_key, 600, json.dumps(names, ensure_ascii=False))
    return names


_TPL_NAMES_KEY = "bulk:tpl_names"


def _tpl_key(raw: str, text: str) -> str:
    """One key per template version: Meta's template_id plus a hash of the greeting."""
    import hashlib
    digest = hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:10]
    tid = _template_id(raw)
    return f"{tid}:{digest}" if tid else f"h{digest}"


def _with_tpl_names(out: dict, aid: str) -> dict:
    """Name each template: Ads Manager name if readable, else the name saved in Copy Library."""
    meta_names = _meta_template_names(aid)
    saved = _redis.hgetall(_TPL_NAMES_KEY) or {}
    for t in out.get("templates", []):
        key = _tpl_key(t.get("raw", ""), t.get("text", ""))
        t["tpl_key"] = key
        meta = meta_names.get(_template_id(t.get("raw", "")), "")
        t["saved_name"] = saved.get(key, "")
        t["name"] = meta or t["saved_name"]
        t["name_source"] = "meta" if meta else ("saved" if t["saved_name"] else "")
        first_line = (t.get("text") or "").strip().split("\n")[0][:40]
        t["fallback"] = (t.get("buttons") or [""])[0] or first_line or "(no greeting text)"
    out["names_available"] = bool(meta_names)
    return out


class _TplNameRequest(BaseModel):
    tpl_key: str
    name: str


@router.post("/template-name")
def set_template_name(body: _TplNameRequest):
    """Save the name shown for a detected template (empty name clears it)."""
    key, name = body.tpl_key.strip(), body.name.strip()[:60]
    if not key:
        raise HTTPException(400, "tpl_key is required")
    if name:
        _redis.hset(_TPL_NAMES_KEY, key, name)
    else:
        _redis.hdel(_TPL_NAMES_KEY, key)
    return {"tpl_key": key, "name": name}


# ── Copies ────────────────────────────────────────────────────────────────────

def _norm_acct(aid: str) -> str:
    aid = (aid or "").strip()
    return aid if not aid or aid.startswith("act_") else f"act_{aid}"


def _for_account(items: list[dict], account_id: str) -> list[dict]:
    """Items saved under this ad account, plus old items not yet given an account."""
    if account_id:
        aid = _norm_acct(account_id)
        items = [it for it in items if not it.get("account_id") or it["account_id"] == aid]
    return sorted(items, key=lambda x: x["created_at"], reverse=True)


@router.get("/copies")
async def list_copies(account_id: str = ""):
    items = [json.loads(v) for v in _redis.hgetall(_COPY_KEY).values()]
    return _for_account(items, account_id)


class _SaveTextRequest(BaseModel):
    name: str
    text: str
    account_id: str = ""   # ad account the item belongs to; on edit, empty keeps the current one


@router.post("/copies")
async def save_copy(body: _SaveTextRequest):
    """Save a custom copy typed in the uploader so it can be picked from the library."""
    text, name = body.text.strip(), body.name.strip()[:60]
    if not text or not name:
        raise HTTPException(400, "Name and copy are both required")
    record = {"id": str(uuid.uuid4()), "name": name, "copy": text,
              "account_id": _norm_acct(body.account_id),
              "created_at": datetime.utcnow().isoformat()}
    _redis.hset(_COPY_KEY, record["id"], json.dumps(record, ensure_ascii=False))
    return record


_HEADLINE_KEY = "library:headlines"


@router.get("/headlines")
async def list_headlines(account_id: str = ""):
    items = [json.loads(v) for v in (_redis.hgetall(_HEADLINE_KEY) or {}).values()]
    return _for_account(items, account_id)


@router.post("/headlines")
async def save_headline(body: _SaveTextRequest):
    text, name = body.text.strip()[:255], body.name.strip()[:60]
    if not text or not name:
        raise HTTPException(400, "Name and headline are both required")
    record = {"id": str(uuid.uuid4()), "name": name, "headline": text,
              "account_id": _norm_acct(body.account_id),
              "created_at": datetime.utcnow().isoformat()}
    _redis.hset(_HEADLINE_KEY, record["id"], json.dumps(record, ensure_ascii=False))
    return record


@router.put("/copies/{item_id}")
async def update_copy(item_id: str, body: _SaveTextRequest):
    raw = _redis.hget(_COPY_KEY, item_id)
    if not raw:
        raise HTTPException(404, "Not found")
    text, name = body.text.strip(), body.name.strip()[:60]
    if not text or not name:
        raise HTTPException(400, "Name and copy are both required")
    record = {**json.loads(raw), "name": name, "copy": text,
              "updated_at": datetime.utcnow().isoformat()}
    if body.account_id:
        record["account_id"] = _norm_acct(body.account_id)
    _redis.hset(_COPY_KEY, item_id, json.dumps(record, ensure_ascii=False))
    return record


@router.delete("/copies/{item_id}")
async def delete_copy(item_id: str):
    if not _redis.hdel(_COPY_KEY, item_id):
        raise HTTPException(404, "Not found")
    return {"deleted": item_id}


@router.put("/headlines/{item_id}")
async def update_headline(item_id: str, body: _SaveTextRequest):
    raw = _redis.hget(_HEADLINE_KEY, item_id)
    if not raw:
        raise HTTPException(404, "Not found")
    text, name = body.text.strip()[:255], body.name.strip()[:60]
    if not text or not name:
        raise HTTPException(400, "Name and headline are both required")
    record = {**json.loads(raw), "name": name, "headline": text,
              "updated_at": datetime.utcnow().isoformat()}
    if body.account_id:
        record["account_id"] = _norm_acct(body.account_id)
    _redis.hset(_HEADLINE_KEY, item_id, json.dumps(record, ensure_ascii=False))
    return record


@router.delete("/headlines/{item_id}")
async def delete_headline(item_id: str):
    if not _redis.hdel(_HEADLINE_KEY, item_id):
        raise HTTPException(404, "Not found")
    return {"deleted": item_id}


# ── Image upload ──────────────────────────────────────────────────────────────

@router.post("/upload-image")
async def upload_image(file: UploadFile = File(...)):
    ct       = (file.content_type or "").lower()
    is_video = ct.startswith("video/")
    is_image = ct in ALLOWED_IMAGE_TYPES

    if not is_video and not is_image:
        raise HTTPException(400, f"Unsupported type: {file.content_type}. Use JPG/PNG/WebP or MP4/MOV.")

    max_mb   = MAX_VIDEO_MB if is_video else MAX_IMAGE_MB
    media_id = str(uuid.uuid4())
    orig     = file.filename or ("video" if is_video else "image")
    ext      = orig.rsplit(".", 1)[-1] if "." in orig else ("mp4" if is_video else "jpg")
    fname    = f"{media_id}.{ext}"
    dest     = _BULK_DIR / fname
    size     = 0
    # write to disk piece by piece: a multi-GB video never sits in memory
    with open(dest, "wb") as out:
        while True:
            chunk = await file.read(8 * 1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > max_mb * 1024 * 1024:
                out.close()
                dest.unlink(missing_ok=True)
                raise HTTPException(400, f"文件太大（最多 {max_mb // 1000 if is_video else max_mb}{'GB' if is_video else 'MB'}）")
            out.write(chunk)

    # Title = file name without extension, for images and videos alike (no AI call)
    return {
        "id":         media_id,
        "filename":   orig,
        "title":      _extract_title(orig),
        "url":        f"/static/bulk/{fname}",
        "media_type": "video" if is_video else "image",
        "size_kb":    round(size / 1024, 1),
    }


# ── Video pre-upload: send a video to Meta as soon as it is picked ───────────────
# One video at a time (the upload is limited by the internet connection, so sending two at
# once is not faster and makes every video finish later). State per account + media id:
# queued → uploading (pct) → processing → ready (video_id, thumb) | error.
import threading as _threading
import queue as _queue
import time as _time

_PRE_KEY = "bulk:preupload"
_PRE_LOCK = "bulk:preupload:lock"
_pre_lock = _threading.Lock()
_PRE_BOOT = _time.time()
try:
    _lk = _redis.get(_PRE_LOCK)
    if _lk and (_pre_get_raw := _redis.hget(_PRE_KEY, _lk)) and json.loads(_pre_get_raw).get("queued", 0) < _PRE_BOOT - 5:
        _redis.delete(_PRE_LOCK)
except Exception:
    pass




def _pre_get(key: str) -> dict | None:
    raw = _redis.hget(_PRE_KEY, key)
    st = json.loads(raw) if raw else None
    if st and st.get("status") in ("queued", "uploading", "processing") and st.get("queued", 0) < _PRE_BOOT:
        st.update(status="error", error="工具重启过，这支视频没传完")
        _redis.hset(_PRE_KEY, key, json.dumps(st))
    return st


def _pre_set(key: str, **kw) -> dict:
    with _pre_lock:
        st = _pre_get(key) or {}
        st.update(kw)
        _redis.hset(_PRE_KEY, key, json.dumps(st))
    return st


def _pre_run(key: str) -> None:
    """One thread per video. Only the network transfer is serialised (Redis lock, in the
    order picked); Meta's processing wait runs alongside the next video's transfer."""
    from app.services.meta_client import meta_client as _mc
    for _ in (1,):
        st = _pre_get(key) or {}
        if st.get("status") != "queued":
            return
        account, media_id = key.split(":", 1)
        # The server runs 2 processes: a shared Redis lock keeps it to one video at a time,
        # taken in the order the videos were picked.
        while True:
            st = _pre_get(key) or {}
            if st.get("status") != "queued":
                break
            queued = sorted((json.loads(v).get("queued", 0), k) for k, v in (_redis.hgetall(_PRE_KEY) or {}).items()
                            if json.loads(v).get("status") == "queued")
            if queued and queued[0][1] == key and _redis.set(_PRE_LOCK, key, nx=True, ex=600):
                break
            _time.sleep(1)
        if (_pre_get(key) or {}).get("status") != "queued":
            continue
        try:
            matches = list(_BULK_DIR.glob(f"{media_id}.*"))
            if not matches:
                _pre_set(key, status="error", error="文件不见了，请重新选这个视频")
                continue
            _pre_set(key, status="uploading", sent=0, started=_time.time())

            def prog(phase, sent, size, _k=key):
                if phase == "upload":
                    _redis.expire(_PRE_LOCK, 600)
                    _pre_set(_k, status="uploading", sent=sent, size=size)
                else:
                    _pre_set(_k, status="processing")
                    if _redis.get(_PRE_LOCK) in (_k, _k.encode()):
                        _redis.delete(_PRE_LOCK)      # transfer done: let the next video start
            try:
                vid, thumb = _mc.upload_ad_video(matches[0], prog, account_id=account)
                _pre_set(key, status="ready", video_id=vid, thumb=thumb, finished=_time.time())
            except Exception as e:
                logging.getLogger(__name__).error("Pre-upload of %s failed: %s", media_id, e, exc_info=True)
                _pre_set(key, status="error", error=str(_unwrap(e))[:300])
        finally:
            if _redis.get(_PRE_LOCK) in (key, key.encode()):
                _redis.delete(_PRE_LOCK)


def _pre_key(account_id: str, media_id: str) -> str:
    return f"{_act(account_id)}:{media_id}"


class _PreuploadRequest(BaseModel):
    media_id:   str
    account_id: str


@router.post("/preupload")
def preupload(req: _PreuploadRequest):
    key = _pre_key(req.account_id, req.media_id)
    st = _pre_get(key)
    if st and st.get("status") in ("queued", "uploading", "processing", "ready"):
        return st
    matches = list(_BULK_DIR.glob(f"{req.media_id}.*"))
    if not matches:
        raise HTTPException(404, "文件不见了，请重新选这个视频")
    st = _pre_set(key, status="queued", queued=_time.time(), sent=0, size=matches[0].stat().st_size, error="")
    _redis.expire(_PRE_KEY, 3 * 24 * 3600)
    _threading.Thread(target=_pre_run, args=(key,), daemon=True, name=f"preupload-{req.media_id[:8]}").start()
    return st


@router.get("/preupload-status")
def preupload_status(account_id: str, ids: str = ""):
    acct = _act(account_id)
    all_st = {k: _pre_get(k) for k in (_redis.hgetall(_PRE_KEY) or {})}
    queued = sorted((v.get("queued", 0), k) for k, v in all_st.items() if v.get("status") == "queued")
    busy = any(v.get("status") in ("uploading", "processing") for v in all_st.values())
    out = {}
    for mid in [x for x in ids.split(",") if x]:
        k = f"{acct}:{mid}"
        st = all_st.get(k)
        if not st:
            continue
        if st.get("status") == "queued":
            st["ahead"] = [q[1] for q in queued].index(k) + (1 if busy else 0) if k in [q[1] for q in queued] else 0
        out[mid] = {x: st.get(x) for x in ("status", "sent", "size", "error", "ahead", "video_id")}
    return out


def _use_preupload(account_id: str, media_id: str, on_stage=None) -> tuple[str, str] | None:
    """The video's Meta id if it was pre-uploaded (waiting for it if still on its way);
    None if it never was or it failed, so the caller uploads it the normal way."""
    key = _pre_key(account_id, media_id)
    while True:
        st = _pre_get(key)
        if not st or st.get("status") == "error":
            return None
        if st.get("status") == "ready":
            return st["video_id"], st.get("thumb", "")
        if on_stage:
            try:
                on_stage(st)
            except Exception:
                pass
        _time.sleep(2)


def _pre_stage_text(title: str, st: dict) -> str:
    s = st.get("status")
    if s == "uploading" and st.get("size"):
        return f"「{title}」等视频传到 Meta：{st['sent'] * 100 // st['size']}%（{st['sent'] / 1048576:.0f} / {st['size'] / 1048576:.0f} MB）"
    if s == "processing":
        return f"「{title}」已传完，Meta 正在处理视频…"
    return f"「{title}」视频在排队，等前面的视频传完"


# ── Bulk create ads ───────────────────────────────────────────────────────────

class ImageEntry(BaseModel):
    id:          str
    filename:    str
    title:       str
    media_type:  str = "image"   # "image" or "video"
    # individual-mode overrides (ignored in bulk mode)
    copy:        str       = ""
    keyword_ids: list[str] = []
    headline:    str       = ""
    copy_name:   str       = ""      # library name of the copy, for {copy} in names
    exclude_audiences: list[dict] = []  # individual mode: this image's exclusions [{"id","label"}]


class BulkCreateRequest(BaseModel):
    images:       list[ImageEntry]   # includes title per image
    copy:         str       = ""     # shared copy (bulk mode)
    headline:     str       = ""     # shared ad headline (bulk mode)
    copy_name:    str       = ""     # library name of the shared copy, for {copy}
    keyword_ids:  list[str] = []     # shared keyword ids (bulk mode)
    daily_budget: float
    start_time:   str  = ""          # ad set start, ISO 8601 with offset; empty = start when turned on
    uploader:     str  = ""          # name prefix in campaign name (empty = UPLOADER_NAME)
    name_format:  str  = ""          # campaign name format for the chosen destination
    name_format_whatsapp: str = ""   # split mode: name format for the WhatsApp pass
    type_label:   str  = ""          # 单图/多图/LRB/Video; empty = detect from the file
    mode:         str  = "bulk"      # "bulk" or "individual"
    account_id:   str  = ""          # ad account to use (empty = default from .env)
    page_id:      str  = ""          # Facebook Page for the ads (empty = the account's usual Page)
    destination:  str  = "messenger" # "messenger" | "whatsapp" | "both" (auto) | "split" | "instagram"
    ad_type:      str  = "normal"    # "normal" | "retarget" (affects template + audiences)
    welcome_message: str = ""        # optional template chosen in the UI (raw page_welcome_message JSON)
    country:      str  = ""          # "MY" | "SG"; empty = the account's default
    exclude_audiences: list[dict] = []  # [{"id": "...", "label": "Message 30D"}] excluded from every ad set
    age_min:      int  = 35          # 18-65
    age_max:      int  = 65          # 18-65 (65 = 65+)
    gender:       str  = "all"       # "all" | "male" | "female"
    language:     str  = "zh"        # a key of _LANGUAGES
    schedule_enabled: bool = False   # ad set scheduling (day parting)
    schedule_mode: str = "business_hours"  # business_hours | weekdays | mon_sat | daily | custom
    schedule_start: str = "05:00"    # HH:MM, ad account time zone
    schedule_end:   str = "24:00"    # HH:MM, 24:00 = midnight
    comment_set:    str = ""         # auto comments: id of the saved set to post under every new ad


async def _run_bulk_create(job_id: str, req: BulkCreateRequest) -> None:
    """
    For each image:
      1. Create a NEW campaign named: {uploader} - DDMMYYYY - 单图 {title} - 40-65+
      2. Upload image to Meta → get hash
      3. For each keyword group: create adset + creative + ad (all PAUSED)
    """
    import logging
    log = logging.getLogger(__name__)
    from app.services.meta_client import meta_client

    # Switch to the requested ad account if specified
    if req.account_id:
        meta_client.set_account(req.account_id)
        log.info("Bulk job using account: %s", req.account_id)
    if req.page_id and req.page_id != meta_client._page_id:
        meta_client._page_id = req.page_id
        log.info("Bulk job using Page: %s", req.page_id)
    if req.page_id and req.account_id:     # next time this account defaults to this Page
        _redis.set(f"bulk:page_for:{_act(req.account_id)}", req.page_id)
    if not meta_client._page_id:
        raise RuntimeError("No Facebook Page chosen for this ad account")

    comment_set = auto_comments.get_set(meta_client._account_id, req.comment_set) if req.comment_set else None

    # Select the right welcome message template
    welcome_msg = PAGE_WELCOME_MESSAGE
    if req.welcome_message:
        try:
            json.loads(req.welcome_message)
            welcome_msg = req.welcome_message
        except ValueError:
            log.warning("Ignoring invalid welcome_message from UI")

    # Audience age, country and ad set schedule chosen in the UI
    age_min = max(18, min(65, req.age_min or 18))
    age_max = max(age_min, min(65, req.age_max or 65))
    age_label = f"{age_min}-{age_max}"
    gender_label = {"male": "Male", "female": "Female"}.get(req.gender, "ALL")
    country = (req.country or "").upper() if (req.country or "").upper() in ("MY", "SG") else ""

    def _to_min(hhmm: str, default: int) -> int:
        try:
            h, m = (hhmm or "").split(":")
            return max(0, min(1440, int(h) * 60 + int(m)))
        except ValueError:
            return default

    # Ad set scheduling, same choices as Ads Manager (days: 0 = Sunday … 6 = Saturday)
    schedule = None
    if req.schedule_enabled:
        mode = req.schedule_mode or "business_hours"
        presets = {"weekdays": [1, 2, 3, 4, 5], "mon_sat": [1, 2, 3, 4, 5, 6], "daily": [0, 1, 2, 3, 4, 5, 6]}
        if mode == "business_hours":
            try:
                schedule = await asyncio.to_thread(meta_client.page_business_hours_schedule)
                log.info("Business hours schedule for page: %s", schedule or "always open (no schedule)")
            except Exception as exc:
                log.warning("Could not read the Page's business hours, running all day: %s", exc)
        elif mode in presets:   # 8 AM – 9 PM
            schedule = [{"days": presets[mode], "start_minute": 480, "end_minute": 1260,
                         "timezone_type": "ADVERTISER"}]
        else:
            s_min, e_min = _to_min(req.schedule_start, 300), _to_min(req.schedule_end, 1440)
            if e_min <= s_min:   # also checked by the endpoint before the job starts
                s_min, e_min = 300, 1440
            schedule = [{"days": [0, 1, 2, 3, 4, 5, 6], "start_minute": s_min,
                         "end_minute": e_min, "timezone_type": "ADVERTISER"}]

    def _excl(lst: list[dict]) -> tuple[list[str], str]:
        # Excluded audiences; names become "{keyword} exc Message 30D ..."
        ex = [a for a in (lst or []) if a.get("id")]
        labels = list(dict.fromkeys(a.get("label") or "" for a in ex))   # same label once
        return [str(a["id"]) for a in ex], (" exc " + " ".join(labels).strip()) if ex else ""

    results = []
    # Total varies in individual mode (each image may have different keyword counts)
    if req.mode == "individual":
        total = sum(len(e.keyword_ids) for e in req.images)
    else:
        total = len(req.images) * len(req.keyword_ids)
    # "split" = a Messenger Only pass and a WhatsApp Only pass, each with its own
    # campaigns, name format and full daily budget.
    if req.destination == "split":
        passes = [("messenger", req.name_format),
                  ("whatsapp", req.name_format_whatsapp or req.name_format)]
    else:
        passes = [(req.destination, req.name_format)]
    total *= len(passes)
    done    = 0

    _redis.hset(_JOB_KEY, job_id, json.dumps({
        "id": job_id, "status": "running", "total": total,
        "done": 0, "results": [], "started_at": datetime.utcnow().isoformat(),
    }))

    # Meta errors that will fail every remaining ad the same way (Page/WhatsApp setup).
    _FATAL_SUBCODES = {2446886, 1487202}
    fatal_error: dict[str, str] = {}   # pass_dest -> error message

    for pass_dest, pass_fmt in passes:
        for entry in req.images:
            img_id    = entry.id
            title     = entry.title

            if pass_dest in fatal_error:
                for kid in ((entry.keyword_ids if req.mode == "individual" else req.keyword_ids) or req.keyword_ids or ["?"]):
                    results.append({"image_id": img_id, "title": title, "keyword_id": kid, "status": "error",
                                    "error": f"Skipped (no campaign created): {fatal_error[pass_dest]}"})
                    done += 1
                _update_job(job_id, done, total, results)
                continue

            # Resolve copy + keyword_ids for this specific entry
            ad_copy  = entry.copy.strip()  if req.mode == "individual" else req.copy.strip()
            kw_ids   = entry.keyword_ids   if req.mode == "individual" else req.keyword_ids
            if not ad_copy:
                ad_copy = req.copy.strip()   # fallback to global if per-image copy missing
            if not kw_ids:
                kw_ids = req.keyword_ids     # fallback to global if per-image kws missing
            ad_headline = (entry.headline if req.mode == "individual" else req.headline).strip() \
                or req.headline.strip()
            ad_copy_name = (entry.copy_name if req.mode == "individual" else req.copy_name).strip() \
                or req.copy_name.strip() or "Custom"

            excl_ids, excl_suffix = _excl(entry.exclude_audiences if req.mode == "individual"
                                          else req.exclude_audiences)
            # One campaign per image: it names every audience; each ad set names its own.
            acct_groups = _groups_for(req.account_id or "")
            audiences = [_audience_label(g["label"]) + excl_suffix
                         for g in (acct_groups.get(k) for k in kw_ids) if g]
            camp_name = _campaign_name(req.uploader, title, req.ad_type, pass_fmt,
                                       entry.media_type, " + ".join(audiences), req.type_label,
                                       copy_name=ad_copy_name, age=age_label, gender=gender_label)

            # ── 0. Validate file exists before creating anything ─────────────────
            matches = list(_BULK_DIR.glob(f"{img_id}.*"))
            pre_ok = entry.media_type == "video" and (_pre_get(_pre_key(meta_client._account_id, img_id)) or {}).get(
                "status") in ("queued", "uploading", "processing", "ready")
            if not matches and not pre_ok:
                log.error("Image file not found (pre-check): %s", img_id)
                err_kids = kw_ids or ["?"]
                for kid in err_kids:
                    results.append({"image_id": img_id, "title": title,
                                     "keyword_id": kid, "status": "error",
                                     "error": "File not found — please refresh the page and re-upload the image/video"})
                    done += 1
                _update_job(job_id, done, total, results)
                continue

            # ── 1. Create campaign ────────────────────────────────────────────────
            try:
                campaign = await asyncio.to_thread(meta_client.create_campaign, camp_name)
                campaign_id = campaign["id"]
                log.info("Created campaign: %s (%s)", campaign_id, camp_name)
            except Exception as exc:
                log.error("Campaign creation failed for '%s': %s", title, exc)
                for kid in kw_ids:
                    results.append({"image_id": img_id, "title": title,
                                     "keyword_id": kid, "status": "error",
                                     "error": f"Campaign creation failed: {_short_err(exc)}"})
                    done += 1
                _update_job(job_id, done, total, results)
                continue

            # ── 2. Upload image to Meta ───────────────────────────────────────────
            matches = list(_BULK_DIR.glob(f"{img_id}.*"))
            if not matches and not pre_ok:
                log.error("Image file not found: %s", img_id)
                err_kids = kw_ids or ["?"]   # always log at least one error row
                for kid in err_kids:
                    results.append({"image_id": img_id, "title": title,
                                     "campaign_id": campaign_id,
                                     "campaign_name": camp_name,
                                     "keyword_id": kid, "status": "error",
                                     "error": "File not found — please refresh the page and re-upload the image/video"})
                    done += 1
                _update_job(job_id, done, total, results)
                continue

            is_video        = entry.media_type == "video"
            img_bytes       = (matches[0] if matches else None) if is_video else matches[0].read_bytes()   # videos stream from disk
            image_hash      = None
            video_id        = None
            video_thumb_hash = None

            try:
                if is_video:
                    def _vprog(phase, sent, size, _t=title):
                        if phase == "upload":
                            _set_stage(job_id, f"「{_t}」上传视频到 Meta：{sent * 100 // size}%"
                                               f"（{sent / 1048576:.0f} / {size / 1048576:.0f} MB）")
                        else:
                            _set_stage(job_id, f"「{_t}」已传完，Meta 正在处理视频…（通常 1–3 分钟）")
                    pre = await asyncio.to_thread(_use_preupload, meta_client._account_id, img_id,
                                                  lambda st, _t=title: _set_stage(job_id, _pre_stage_text(_t, st)))
                    if pre:
                        video_id, video_thumb_hash = pre      # already sent while the form was being filled
                    else:
                        if img_bytes is None:
                            raise RuntimeError("视频预先上传失败，文件也不见了，请重新选这个视频")
                        _set_stage(job_id, f"「{title}」开始上传视频到 Meta…")
                        video_id, video_thumb_hash = await asyncio.to_thread(meta_client.upload_ad_video, img_bytes, _vprog)
                    _set_stage(job_id, f"「{title}」视频好了，建立广告中…")
                    log.info("Uploaded video '%s' → id %s thumb=%s", title, video_id, video_thumb_hash)
                else:
                    image_hash = await asyncio.to_thread(meta_client.upload_ad_image, img_bytes)
                    log.info("Uploaded image '%s' → hash %s", title, image_hash)
            except Exception as exc:
                cause = _unwrap(exc)
                log.error("Meta media upload failed for '%s': %s", title, cause, exc_info=True)
                for kid in kw_ids:
                    results.append({"image_id": img_id, "title": title,
                                     "campaign_id": campaign_id,
                                     "campaign_name": camp_name,
                                     "keyword_id": kid, "status": "error",
                                     "error": f"{'Video' if is_video else 'Image'} upload failed: {cause}"})
                    done += 1
                _update_job(job_id, done, total, results)
                continue

            # ── 3. Create adset + creative + ad per keyword group ─────────────────
            made_adset = False
            for kid in kw_ids:
                kw_group = acct_groups.get(kid)
                if not kw_group:
                    results.append({"image_id": img_id, "title": title,
                                     "keyword_id": kid, "status": "error",
                                     "error": "Unknown keyword group"})
                    done += 1
                    continue

                # "both" = Auto: one MESSAGING_MESSENGER_WHATSAPP ad set; Meta picks
                # Messenger or WhatsApp per person, like Ads Manager's manual setup.
                dest_targets = [(pass_dest, "")]
                per_budget = req.daily_budget

                try:
                    for dest, dest_suffix in dest_targets:
                        if "{audience}" in pass_fmt:
                            adset_name = _campaign_name(
                                req.uploader, title, req.ad_type, pass_fmt, entry.media_type,
                                _audience_label(kw_group["label"]) + excl_suffix, req.type_label,
                                copy_name=ad_copy_name, age=age_label, gender=gender_label,
                            ) + dest_suffix
                        else:
                            adset_name = f"{camp_name} — {kw_group['label'][:40]}{dest_suffix}"
                        adset = await asyncio.to_thread(
                            meta_client.create_messages_adset,
                            campaign_id        = campaign_id,
                            name               = adset_name,
                            daily_budget       = per_budget,
                            start_time         = req.start_time,
                            interests          = kw_group.get("interests", []),
                            destination        = dest,
                            saved_audience_id  = kw_group.get("saved_audience_id"),
                            custom_audience_id = kw_group.get("custom_audience_id"),
                            country            = country,
                            age_min            = age_min,
                            age_max            = age_max,
                            schedule           = schedule,
                            exclude_audience_ids = excl_ids,
                            genders            = {"male": [1], "female": [2]}.get(req.gender),
                            locales            = _LANGUAGES[req.language],
                        )
                        made_adset = True
                        creative = await asyncio.to_thread(
                            meta_client.create_ad_creative,
                            name             = f"{camp_name}{dest_suffix}",
                            ad_copy          = ad_copy,
                            image_hash       = image_hash,
                            video_id         = video_id,
                            video_thumb_hash = video_thumb_hash,
                            welcome_message  = welcome_msg,
                            headline         = ad_headline,
                            destination      = dest,
                        )
                        ad = await asyncio.to_thread(
                            meta_client.create_ad,
                            name        = adset_name,
                            adset_id    = adset["id"],
                            creative_id = creative["id"],
                        )
                        results.append({
                            "image_id":      img_id,
                            "title":         title,
                            "campaign_id":   campaign_id,
                            "campaign_name": camp_name,
                            "keyword_id":    kid,
                            "keyword_label": kw_group["label"],
                            "status":        "created",
                            "ad_id":         ad["id"],
                            "adset_id":      adset["id"],
                        })
                        log.info("Created ad: campaign=%s kw=%s dest=%s ad=%s", camp_name, kid, dest, ad["id"])
                        if comment_set:
                            try:
                                auto_comments.enqueue(ad["id"], meta_client._account_id, job_id, adset_name, comment_set)
                            except Exception as exc:     # the ad is made: never fail it over a comment
                                log.warning("Could not queue comments for ad %s: %s", ad["id"], exc)
                except Exception as exc:
                    from tenacity import RetryError as _RetryError
                    from facebook_business.exceptions import FacebookRequestError as _FBErr
                    actual = exc
                    if isinstance(exc, _RetryError) and exc.last_attempt:
                        actual = exc.last_attempt.exception() or exc
                    if isinstance(actual, _FBErr):
                        log.error("Ad creation failed '%s' kw=%s | FB code=%s sub=%s msg=%s body=%s",
                                  title, kid,
                                  actual.api_error_code(), actual.api_error_subcode(),
                                  actual.api_error_message(), actual.body())
                    else:
                        log.error("Ad creation failed '%s' kw=%s: %s", title, kid, actual)
                    results.append({
                        "image_id":      img_id,
                        "title":         title,
                        "campaign_id":   campaign_id,
                        "campaign_name": camp_name,
                        "keyword_id":    kid,
                        "status":        "error",
                        "error":         _short_err(actual),
                    })
                    if isinstance(actual, _FBErr) and actual.api_error_subcode() in _FATAL_SUBCODES:
                        fatal_error[pass_dest] = _short_err(actual)

                done += 1
                _update_job(job_id, done, total, results)

            # Nothing got in: remove the campaign this job just made, so no empty campaign is left.
            if not made_adset:
                try:
                    await asyncio.to_thread(meta_client.delete_empty_campaign, campaign_id)
                    log.info("Deleted empty campaign %s (no ad set could be created)", campaign_id)
                    for r in results:
                        if r.get("campaign_id") == campaign_id:
                            r["error"] = (r.get("error") or "") + " — empty campaign removed"
                except Exception as exc:
                    log.warning("Could not delete empty campaign %s: %s", campaign_id, _short_err(exc))
                _update_job(job_id, done, total, results)

    # ── Done ──────────────────────────────────────────────────────────────────
    created = sum(1 for r in results if r["status"] == "created")
    failed  = len(results) - created
    _redis.hset(_JOB_KEY, job_id, json.dumps({
        "id":         job_id,
        "status":     "done",
        "total":      total,
        "done":       done,
        "created":    created,
        "failed":     failed,
        "results":    results,
        "started_at": datetime.utcnow().isoformat(),
    }))
    _redis.set(_JOB_STATUS, f"done:{job_id}")
    log.info("Bulk job %s done: %d created, %d failed", job_id, created, failed)

    # ── Telegram notification ─────────────────────────────────────────────────
    try:
        if not settings.TELEGRAM_TOKEN:
            raise RuntimeError("no Telegram bot set up")
        from telegram import Bot
        bot = Bot(token=settings.TELEGRAM_TOKEN)
        if failed == 0:
            lines = [f"🚀 *Bulk Upload Complete*\n"]
            lines.append(f"✅ *{created} ad(s) created* successfully\n")
            for r in results:
                if r["status"] == "created":
                    lines.append(f"• `{r.get('campaign','?')}` — {r.get('keyword','?')} → Ad `{r.get('ad_id','?')}`")
        else:
            lines = [f"⚠️ *Bulk Upload Finished with Errors*\n"]
            lines.append(f"✅ Created: *{created}* | ❌ Failed: *{failed}*\n")
            for r in results:
                icon = "✅" if r["status"] == "created" else "❌"
                detail = r.get("ad_id") or r.get("error", "unknown error")
                lines.append(f"{icon} `{r.get('campaign','?')}` — {r.get('keyword','?')}: {detail}")
        await bot.send_message(
            chat_id=settings.notify_chat_id,
            text="\n".join(lines),
            parse_mode="Markdown",
        )
    except Exception as tg_exc:
        log.warning("Could not send Telegram bulk-upload notification: %s", tg_exc)


def _set_stage(job_id: str, text: str) -> None:
    """What the job is doing right now (e.g. a video's upload %), shown under the progress bar."""
    raw = _redis.hget(_JOB_KEY, job_id)
    if raw:
        rec = json.loads(raw)
        rec["stage"] = text
        _redis.hset(_JOB_KEY, job_id, json.dumps(rec))


def _update_job(job_id: str, done: int, total: int, results: list) -> None:
    raw = _redis.hget(_JOB_KEY, job_id)
    if raw:
        rec = json.loads(raw)
        rec.update({"done": done, "results": results})
        _redis.hset(_JOB_KEY, job_id, json.dumps(rec))


@router.post("/create-ads")
async def create_ads(req: BulkCreateRequest):
    if not req.images:
        raise HTTPException(400, "Upload at least one image")
    if req.daily_budget <= 0:
        raise HTTPException(400, "Daily budget must be > 0")

    if req.mode == "bulk":
        if not req.keyword_ids:
            raise HTTPException(400, "Select at least one keyword group")
        if not req.copy.strip():
            raise HTTPException(400, "Ad copy cannot be empty")
    else:  # individual
        for entry in req.images:
            if not (entry.keyword_ids or req.keyword_ids):
                raise HTTPException(400, f"'{entry.title}' has no keyword groups selected")
            if not (entry.copy.strip() or req.copy.strip()):
                raise HTTPException(400, f"'{entry.title}' has no ad copy")

    if not (18 <= req.age_min <= req.age_max <= 65):
        raise HTTPException(400, "Age must be between 18 and 65, and min cannot be above max")
    if req.schedule_enabled and req.schedule_mode == "custom":
        try:
            sh, sm = map(int, req.schedule_start.split(":")); eh, em = map(int, req.schedule_end.split(":"))
        except ValueError:
            raise HTTPException(400, "Schedule times must look like 05:00")
        if not (0 <= sh * 60 + sm < eh * 60 + em <= 1440):
            raise HTTPException(400, "Schedule end time must be after start time (24:00 = midnight)")

    if req.page_id and req.page_id not in {p["id"] for p in _token_pages()}:
        raise HTTPException(400, "这个工具没有那个 Facebook Page 的权限（要在 Business 设置里把 Page 加给工具用的账号）")
    if req.gender not in ("all", "male", "female"):
        raise HTTPException(400, "Gender must be all, male or female")
    if req.comment_set:
        if not req.account_id or not auto_comments.get_set(req.account_id, req.comment_set):
            raise HTTPException(400, "找不到选的那套自动留言，请重新选")
        ok, why = await asyncio.to_thread(auto_comments.can_comment, req.account_id)
        if not ok:
            raise HTTPException(400, why + "。请把自动留言改成「不留言」再建广告")
    if req.language not in _LANGUAGES:
        raise HTTPException(400, f"Unknown language: {req.language}")
    if req.destination == "instagram":
        # Check the Instagram account before any campaign is created
        from app.services.meta_client import meta_client as _mc
        ig_page = req.page_id or _mc._PAGE_ID_BY_ACCOUNT.get(_act(req.account_id)) \
            or _redis.get(f"bulk:page_for:{_act(req.account_id)}") or ""
        try:
            await asyncio.to_thread(_mc.instagram_for_page, ig_page)
        except RuntimeError as exc:
            raise HTTPException(400, str(exc))
    current     = _redis.get(_JOB_STATUS)
    current_str = (current.decode() if isinstance(current, bytes) else current) if current else ""
    if current_str.startswith("running"):
        raise HTTPException(409, "A bulk upload job is already running — please wait")

    job_id = str(uuid.uuid4())
    _redis.set(_JOB_STATUS, f"running:{job_id}")
    asyncio.create_task(_run_bulk_create(job_id, req))

    total = len(req.images) * len(req.keyword_ids) * (2 if req.destination == "split" else 1)
    return {"job_id": job_id, "total": total, "status": "started"}


@router.get("/job/{job_id}")
async def get_job(job_id: str):
    raw = _redis.hget(_JOB_KEY, job_id)
    if not raw:
        raise HTTPException(404, "Job not found")
    return json.loads(raw)


@router.get("/job-status")
async def get_job_status():
    raw    = _redis.get(_JOB_STATUS)
    status = (raw.decode() if isinstance(raw, bytes) else raw) if raw else "idle"
    return {"status": status}


@router.delete("/cleanup")
async def cleanup_bulk_images(ids: str = ""):
    """Delete uploaded files. With ids, only those media ids (files added for the next batch stay)."""
    deleted = 0
    only = {i for i in ids.split(",") if i}
    busy = {k.split(":", 1)[1] for k, v in (_redis.hgetall(_PRE_KEY) or {}).items()
            if json.loads(v).get("status") in ("queued", "uploading", "processing")}
    for f in _BULK_DIR.iterdir():
        if f.is_file() and f.stem not in busy and (not only or f.stem in only):
            f.unlink()
            deleted += 1
    return {"deleted": deleted}


# ── Duplicate ad sets ─────────────────────────────────────────────────────────
# Copy an existing ad set into its own campaign, then change audience / age / budget /
# name, and point every copied ad at the source ad's existing post (same post id).

_GRAPH = "https://graph.facebook.com/v25.0"
_DUP_PRESETS = {"today", "yesterday", "last_3d", "last_7d", "last_14d", "last_30d", "maximum"}


class _GraphError(Exception):
    pass


_RATE_LIMIT_CODES = {4, 17, 32, 613, 80004}


def _regain_minutes(resp) -> int:
    """Meta's own estimate (minutes) of when a throttled ad account can call again."""
    try:
        usage = json.loads(resp.headers.get("x-business-use-case-usage") or "{}")
        return max((u.get("estimated_time_to_regain_access") or 0) for v in usage.values() for u in v)
    except Exception:
        return 0


def _send(method: str, url: str, params: dict | None, wait: bool = True):
    """One Graph call with waits on "too many calls": short waits (30 s, 60 s) when Meta says
    access comes back soon; a clear message (with Meta's minutes) when it won't."""
    import requests
    import time
    for attempt in range(3):
        if method == "GET":
            r = requests.get(url, params=params, timeout=60)
        else:
            data = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in (params or {}).items()}
            r = requests.request(method, url, data=data, timeout=120)
        body = r.json()
        err = body.get("error") if isinstance(body, dict) else None
        if not (err and err.get("code") in _RATE_LIMIT_CODES):
            return body
        mins = _regain_minutes(r)
        # reads (page lists): one short retry so the page doesn't hang; writes: 30 s then 60 s
        if wait and mins <= 2 and (attempt < 2 if method != "GET" else attempt < 1):
            time.sleep(30 * (attempt + 1) if method != "GET" else 20)
            continue
        raise _GraphError(f"Meta 暂时限制这个广告账户的请求（短时间内太多），"
                          f"{f'大约 {mins} 分钟后' if mins else '等 1、2 分钟'}再按重试。"
                          f"已经建好的不受影响。(Meta error {err.get('code')}"
                          f"{'/' + str(err['error_subcode']) if err.get('error_subcode') else ''})")
    return body


def _graph(method: str, path: str, _wait: bool = True, **params):
    params["access_token"] = settings.META_ACCESS_TOKEN
    body = _send(method, f"{_GRAPH}/{path}", params, _wait)
    if isinstance(body, dict) and "error" in body:
        e = body["error"]
        title = e.get("error_user_title") or ""
        msg = e.get("error_user_msg") or e.get("message") or "Meta error"
        raise _GraphError(f"{title + ': ' if title else ''}{msg} (Meta error {e.get('code')}"
                          f"{'/' + str(e['error_subcode']) if e.get('error_subcode') else ''})")
    return body


def _expand_read(path: str, cap: int, params: dict) -> list[dict]:
    """Same list read through the parent object (GET parent?fields=edge.limit(n){...}).
    When Meta throttles an ad account's list reads (17/2446079, can last 30+ min on the
    development access tier) reads of single objects still go through, edges included."""
    parent, edge = path.split("/")
    p = dict(params)
    fields, limit = p.pop("fields", "id"), min(int(p.pop("limit", 100) or 100), cap, 500)
    mods = "".join(f".{k}({v if isinstance(v, str) else json.dumps(v)})" for k, v in p.items())
    body = _graph("GET", parent, _wait=False, fields=f"{edge}.limit({limit}){mods}{{{fields}}}")
    out, page = [], body.get(edge) or {}
    while True:
        out += page.get("data", [])
        nxt = (page.get("paging") or {}).get("next")
        if not nxt or len(out) >= cap:
            return out
        page = _send("GET", nxt, None, wait=False)
        if "error" in page:
            return out


def _graph_all(path: str, cap: int = 3000, **params) -> list[dict]:
    try:
        body = _graph("GET", path, _wait=False, **params)
    except _GraphError as e:
        if "Meta error 17" in str(e) and re.fullmatch(r"[\w]+/[a-z_]+", path):
            logging.getLogger(__name__).warning("list read throttled, reading %s through its parent", path)
            return _expand_read(path, cap, params)
        raise
    out = []
    while True:
        out += body.get("data", [])
        nxt = (body.get("paging") or {}).get("next")
        if not nxt or len(out) >= cap:
            return out
        body = _send("GET", nxt, None)
        if "error" in body:
            raise _GraphError(body["error"].get("message", "Meta error"))


def _act(account_id: str) -> str:
    return account_id if account_id.startswith("act_") else f"act_{account_id}"


def _targeting_summary(t: dict) -> dict:
    inc = [i.get("name", "") for fs in (t.get("flexible_spec") or []) for i in (fs.get("interests") or [])]
    ca = [a.get("name", a.get("id", "")) for a in (t.get("custom_audiences") or [])]
    ex = [a.get("name", a.get("id", "")) for a in (t.get("excluded_custom_audiences") or [])]
    adv = (t.get("targeting_automation") or {}).get("advantage_audience", 0)
    lo, hi = _age_of(t)
    return {"interests": inc, "custom_audiences": ca, "excluded": ex,
            "age_min": lo, "age_max": hi,            # the "Age" in Ads Manager
            "min_age_control": t.get("age_min") if adv else None,   # "Minimum age" (Advantage+ only)
            "advantage": adv}


def _age_of(t: dict) -> tuple:
    """The ad set's "Age". With Advantage+ audience on, Ads Manager's Age is age_range and
    age_min is the separate "Minimum age" control; with it off, Age is age_min / age_max."""
    adv = (t.get("targeting_automation") or {}).get("advantage_audience", 0)
    rng = t.get("age_range") or []
    if adv and len(rng) == 2:
        return rng[0], rng[1]
    return t.get("age_min"), t.get("age_max")


@router.get("/adsets")
async def list_adsets(account_id: str, date_preset: str = "last_7d", since: str = "", until: str = "",
                      refresh: bool = False):
    """Recent / spending ad sets in the account with their numbers, for the duplicate picker.
    Either a date_preset, or since + until (YYYY-MM-DD) for a month or a custom range."""
    aid = _act(account_id)
    date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    if since and until:
        if not (date_re.match(since) and date_re.match(until)) or since > until:
            raise HTTPException(400, "Dates must be YYYY-MM-DD, start before end")
        when = {"time_range": json.dumps({"since": since, "until": until})}
        preset = f"{since}_{until}"
    else:
        preset = date_preset if date_preset in _DUP_PRESETS else "last_7d"
        when = {"date_preset": preset}
    ckey = f"bulk:adsets2:{aid}:{preset}"
    if not refresh:
        hit = _redis.get(ckey)
        if hit:
            return json.loads(hit)

    fields = "id,name,effective_status,created_time,daily_budget,campaign{id,name,effective_status,created_time},targeting,promoted_object"
    live = {"ACTIVE", "PAUSED", "CAMPAIGN_PAUSED", "ADSET_PAUSED", "WITH_ISSUES", "IN_PROCESS", "PENDING_REVIEW"}

    def fetch():
        # The account has thousands of ad sets, so only two kinds are listed:
        # created in the last 30 days (new ads to test on other audiences), and any
        # with spend in the chosen range (ads that are running well).
        import requests
        from datetime import timedelta
        cutoff = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
        ins = _graph_all(f"{aid}/insights", level="adset", limit=500, **when,
                         fields="adset_id,spend,cpm,ctr,frequency,impressions,actions,cost_per_action_type,purchase_roas")
        sets, body = [], _graph("GET", f"{aid}/adsets", limit=200, fields=fields,
                                effective_status=json.dumps(sorted(live)))
        while True:   # newest first; stop once past the cutoff
            rows = body.get("data", [])
            sets += [r for r in rows if r.get("created_time", "")[:10] >= cutoff]
            nxt = (body.get("paging") or {}).get("next")
            if not nxt or not rows or rows[-1].get("created_time", "")[:10] < cutoff:
                break
            body = requests.get(nxt, timeout=60).json()
        have = {r["id"] for r in sets}
        missing = [r["adset_id"] for r in ins if r["adset_id"] not in have]
        for i in range(0, len(missing), 50):
            got = _graph_all(f"{aid}/adsets", limit=100, fields=fields,
                             filtering=json.dumps([{"field": "id", "operator": "IN", "value": missing[i:i + 50]}]))
            sets += [v for v in got if v.get("effective_status") in live]
        return sets, ins

    try:
        sets, ins = await asyncio.to_thread(fetch)
    except _GraphError as e:
        raise HTTPException(502, str(e))
    by_id = {}
    for row in ins:
        acts = {a["action_type"]: float(a.get("value", 0)) for a in row.get("actions") or []}
        roas = row.get("purchase_roas") or []
        by_id[row["adset_id"]] = {
            "spend": float(row.get("spend", 0)), "cpm": float(row.get("cpm", 0)),
            "ctr": float(row.get("ctr", 0)), "frequency": float(row.get("frequency", 0)),
            "meta_cost_per_msg": next((float(c["value"]) for c in row.get("cost_per_action_type") or []
                                       if c.get("action_type") == "onsite_conversion.messaging_conversation_started_7d"), None),
            "messages": int(acts.get("onsite_conversion.messaging_conversation_started_7d", 0)),
            "new_contacts": int(acts.get("onsite_conversion.messaging_first_reply", 0)),
            "purchases": int(acts.get("omni_purchase") or acts.get("offsite_conversion.fb_pixel_purchase") or 0),
            "roas": float(roas[0]["value"]) if roas else 0.0,
        }
    out = []
    for s in sets:
        camp = s.get("campaign") or {}
        m = by_id.get(s["id"], {"spend": 0.0, "cpm": 0.0, "ctr": 0.0, "frequency": 0.0, "messages": 0, "new_contacts": 0, "purchases": 0, "roas": 0.0})
        out.append({
            "id": s["id"], "name": s["name"], "status": s.get("effective_status", ""),
            "created_time": s.get("created_time", ""),
            "daily_budget": int(s.get("daily_budget") or 0) / 100,
            "campaign_id": camp.get("id", ""), "campaign_name": camp.get("name", ""),
            "campaign_status": camp.get("effective_status", ""),
            "page_id": (s.get("promoted_object") or {}).get("page_id", ""),
            "kind": _adset_kind(s),
            **_targeting_summary(s.get("targeting") or {}), **m,
            "cost_per_msg": (round(m["meta_cost_per_msg"], 2) if m.get("meta_cost_per_msg") is not None
                             else round(m["spend"] / m["messages"], 2) if m["messages"] else None),
        })
    out.sort(key=lambda x: x["created_time"], reverse=True)
    _redis.setex(ckey, 300, json.dumps(out))
    return out


def _adset_kind(s: dict) -> str:
    """retarget | copy | new. Create new makes the campaign and its ad sets together;
    a copy (Duplicate, or Ads Manager) is added to an older campaign later."""
    from datetime import datetime
    camp = s.get("campaign") or {}
    if re.search(r"retarget|↪", f"{s.get('name', '')} {camp.get('name', '')}", re.I):
        return "retarget"
    if s.get("name", "").startswith("DUP - "):
        return "copy"
    try:
        f = "%Y-%m-%dT%H:%M:%S%z"
        gap = (datetime.strptime(s["created_time"], f) - datetime.strptime(camp["created_time"], f)).total_seconds()
        return "new" if gap < 3 * 3600 else "copy"
    except (KeyError, ValueError):
        return "new"


# ── Facebook Pages the tool can advertise for ──────────────────────────────────
def _token_pages(refresh: bool = False, account_id: str = "") -> list[dict]:
    """Pages this tool's token can run ads for (Business settings decide which).
    With account_id: only the Pages of the token that owns that ad account
    (EXTRA_META_TOKENS for another Business). Without: the Pages of every token."""
    import hashlib
    import requests
    from app import meta_tokens
    from app.config import settings

    def one(tok: str) -> list[dict]:
        ck = "bulk:pages" if tok == settings.META_ACCESS_TOKEN else "bulk:pages:" + hashlib.sha1(tok.encode()).hexdigest()[:10]
        if not refresh:
            c = _redis.get(ck)
            if c:
                return json.loads(c)
        if tok == settings.META_ACCESS_TOKEN:
            r = _graph_all("me/accounts", fields="id,name,picture{url}", limit=100)
        else:
            r, url, params = [], "https://graph.facebook.com/v25.0/me/accounts", {
                "fields": "id,name,picture{url}", "limit": 100, "access_token": tok}
            while url:
                d = requests.get(url, params=params, timeout=30).json()
                if "error" in d:
                    raise _GraphError(d["error"].get("message", str(d["error"])))
                r += d.get("data", [])
                url, params = (d.get("paging") or {}).get("next"), None
        out = [{"id": p["id"], "name": p["name"], "picture": ((p.get("picture") or {}).get("data") or {}).get("url", "")}
               for p in r]
        _redis.setex(ck, 3600, json.dumps(out))
        return out

    if account_id:
        return one(meta_tokens.token_for_account(account_id) or settings.META_ACCESS_TOKEN)
    out, seen = [], set()
    for tok in [settings.META_ACCESS_TOKEN] + meta_tokens.extra_tokens():
        for p in one(tok):
            if p["id"] not in seen:
                seen.add(p["id"]); out.append(p)
    return out


@router.get("/pages")
def list_pages(account_id: str = "", refresh: int = 0):
    from app.services.meta_client import meta_client as _mc
    try:
        pages = _token_pages(bool(refresh), _act(account_id) if account_id else "")
    except _GraphError as e:
        raise HTTPException(400, str(e))
    aid = _act(account_id) if account_id else ""
    default = (_mc._PAGE_ID_BY_ACCOUNT.get(aid) or _redis.get(f"bulk:page_for:{aid}") or "") if aid else ""
    if isinstance(default, bytes):
        default = default.decode()
    if not default and len(pages) == 1:
        default = pages[0]["id"]
    pages = [{**p, "default": p["id"] == default} for p in pages]
    pages.sort(key=lambda p: not p["default"])
    return pages


def _page_token(page_id: str) -> str:
    import requests
    from app.config import settings
    r = requests.get(f"https://graph.facebook.com/v25.0/{page_id}", timeout=30,
                     params={"access_token": settings.META_ACCESS_TOKEN, "fields": "access_token"}).json()
    return r.get("access_token") or settings.META_ACCESS_TOKEN


def _page_get(obj: str, token: str, **params) -> dict:
    import requests
    r = requests.get(f"https://graph.facebook.com/v25.0/{obj}", timeout=60, params={"access_token": token, **params}).json()
    if "error" in r:
        raise _GraphError(r["error"].get("message", str(r["error"])))
    return r


def _upload_image_url(aid: str, url: str) -> str:
    import base64, requests
    b = requests.get(url, timeout=120).content
    r = _graph("POST", f"{aid}/adimages", bytes=base64.b64encode(b).decode())
    return next(iter((r.get("images") or {}).values()))["hash"]


def _content_of(ad: dict, src_page: str, aid: str) -> dict:
    """Copy, headline and media of a source ad, to rebuild it on another Page.
    Reads the creative first; ads that use an existing post are read from the post."""
    cr = ad.get("creative") or {}
    oss = cr.get("object_story_spec") or {}
    ld, vd = oss.get("link_data") or {}, oss.get("video_data") or {}
    out = {"copy": cr.get("body") or ld.get("message") or vd.get("message") or "",
           "headline": cr.get("title") or ld.get("name") or vd.get("title") or "",
           "image_hash": cr.get("image_hash") or ld.get("image_hash") or "",
           "video_id": cr.get("video_id") or vd.get("video_id") or "",
           "thumb_hash": vd.get("image_hash") or "",
           "welcome": cr.get("page_welcome_message") or ld.get("page_welcome_message") or ""}
    if out["image_hash"] or (out["video_id"] and out["thumb_hash"]):
        if out["copy"]:
            return out
    story = cr.get("effective_object_story_id")
    if not story:
        raise _GraphError(f"广告 {ad['id']} 读不到图片 / 视频")
    tok = _page_token(story.split("_")[0] or src_page)
    post = _page_get(story, tok, fields="message,attachments{media_type,type,title,target,media,"
                                         "subattachments.limit(20){media_type,target}}")
    out["copy"] = out["copy"] or post.get("message", "")
    att = ((post.get("attachments") or {}).get("data") or [{}])[0]
    mt = att.get("media_type")
    if not out["headline"] and att.get("title") and mt != "album":
        out["headline"] = att["title"]
    if mt == "album" or len(((att.get("subattachments") or {}).get("data") or [])) > 1:
        raise _GraphError(f"广告 {ad['id']} 是多图帖子，没办法换到另一个 Page（新 Page 要先发那个多图帖子）")
    if mt == "video" and not out["video_id"]:
        out["video_id"] = (att.get("target") or {}).get("id", "")
    if out["video_id"] and not out["thumb_hash"]:
        v = _page_get(out["video_id"], tok, fields="thumbnails{uri,is_preferred},picture")
        th = (v.get("thumbnails") or {}).get("data") or []
        th.sort(key=lambda t: not t.get("is_preferred"))
        url = th[0]["uri"] if th else v.get("picture")
        if url:
            out["thumb_hash"] = _upload_image_url(aid, url)
    if not out["video_id"] and not out["image_hash"]:
        if mt == "photo" and (att.get("target") or {}).get("id"):
            imgs = _page_get(att["target"]["id"], tok, fields="images").get("images") or []
            imgs.sort(key=lambda i: -(i.get("width", 0) * i.get("height", 0)))   # full size, not the preview
            if imgs:
                out["image_hash"] = _upload_image_url(aid, imgs[0]["source"])
        elif ((att.get("media") or {}).get("image") or {}).get("src"):
            out["image_hash"] = _upload_image_url(aid, att["media"]["image"]["src"])
    if not out["video_id"] and not out["image_hash"]:
        raise _GraphError(f"广告 {ad['id']} 读不到图片 / 视频")
    if not out["copy"]:
        raise _GraphError(f"广告 {ad['id']} 读不到文案")
    return out


def _video_for_account(aid: str, video_id: str, src_page: str) -> str:
    """A video the ad account can use with another Page: the same id if Meta allows it,
    otherwise a full-quality copy uploaded to the account's library."""
    import tempfile, os, requests
    from app.services.meta_client import meta_client as _mc
    try:
        lib = _graph("GET", f"{aid}/advideos", fields="id", filtering=json.dumps(
            [{"field": "id", "operator": "IN", "value": [video_id]}]))
        if lib.get("data"):
            return video_id
    except _GraphError:
        pass
    src = _page_get(video_id, _page_token(src_page), fields="source").get("source")
    if not src:
        raise _GraphError(f"视频 {video_id} 下载不到")
    fd, path = tempfile.mkstemp(suffix=".mp4", dir=str(_BULK_DIR))
    try:
        with os.fdopen(fd, "wb") as f, requests.get(src, stream=True, timeout=600) as r:
            for chunk in r.iter_content(8 << 20):
                f.write(chunk)
        vid, _ = _mc.upload_ad_video(path, account_id=aid)
        return vid
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


class _DuplicateRequest(BaseModel):
    account_id: str
    source_adset_id: str
    name: str
    daily_budget: float | None = None      # RM; None = keep the source's
    age_min: int | None = None
    age_max: int | None = None
    include_ids: list[str] | None = None   # keyword group / saved LAA ids; None = keep the source's
    exclude_ids: list[str] | None = None   # saved audience ids; None = keep the source's
    existing_post: bool = True             # same Page: always the existing post
    page_id: str = ""                      # another Page: new ads (same content), no existing post
    start_time: str = ""                   # ISO; empty or past = start now


# Targeting keys that make up "who": dropped from the source when a new Include is picked.
# Kept: geo, age, gender, language (locales), placements, Advantage+ audience switch.
_AUDIENCE_KEYS = ("flexible_spec", "exclusions", "custom_audiences", "excluded_custom_audiences",
                  "interests", "behaviors", "life_events", "industries", "income", "family_statuses",
                  "work_positions", "work_employers", "education_schools", "education_majors",
                  "education_statuses", "college_years", "relationship_statuses", "interested_in",
                  "user_adclusters", "connections", "excluded_connections", "friends_of_connections",
                  "excluded_product_audience_specs", "product_audience_specs")


def _apply_targeting(src: dict, req: _DuplicateRequest, account_id: str) -> dict:
    t = {k: v for k, v in src.items()}
    if req.include_ids is not None:
        groups = _groups_for(account_id)
        interests, cas = [], []
        for gid in req.include_ids:
            g = groups.get(gid)
            if not g:
                raise _GraphError(f"Include not found: {gid}")
            if g.get("saved_audience_id"):
                raise _GraphError(f"'{g.get('label')}' is a saved-audience group and can't be used when duplicating")
            interests += [i for i in g.get("interests", []) if i not in interests]
            ca = g.get("custom_audience_id")
            cas += ([ca] if isinstance(ca, str) else (ca or []))
        # A new Include replaces the whole audience: nothing of the source's keywords or
        # audiences comes along (interests, behaviours, custom audiences, exclusions).
        for k in _AUDIENCE_KEYS:
            t.pop(k, None)
        if interests:
            t["flexible_spec"] = [{"interests": [{"id": i["id"], "name": i.get("name", "")} for i in interests]}]
        if cas:
            t["custom_audiences"] = [{"id": i} for i in dict.fromkeys(cas)]
    if req.exclude_ids is not None:
        saved = {}
        for k, v in (_redis.hgetall(_aud_key(account_id)) or {}).items():
            saved[k.decode() if isinstance(k, bytes) else k] = json.loads(v)
        ids = []
        for sid in req.exclude_ids:
            if sid not in saved:
                raise _GraphError(f"Saved audience not found: {sid}")
            ids += [a["id"] for a in saved[sid]["audiences"]]
        t.pop("excluded_custom_audiences", None)
        if ids:
            t["excluded_custom_audiences"] = [{"id": i} for i in dict.fromkeys(ids)]
    # Change the "Age" only, never the Advantage+ "Minimum age" control.
    if req.age_min or req.age_max:
        lo0, hi0 = _age_of(t)
        lo, hi = req.age_min or lo0, req.age_max or hi0
        adv = (t.get("targeting_automation") or {}).get("advantage_audience", 0)
        if adv:
            t["age_range"] = [lo, hi]            # age_min / age_max (Minimum age) untouched
        else:
            t["age_min"], t["age_max"] = lo, hi
            if t.get("age_range"):
                t["age_range"] = [lo, hi]
    return t


_SRC_ADSET_FIELDS = ("name,campaign_id,daily_budget,lifetime_budget,targeting,billing_event,optimization_goal,"
                     "bid_strategy,bid_amount,destination_type,promoted_object,pacing_type,adset_schedule,"
                     "attribution_spec,regional_regulated_categories,regional_regulation_identities,account_id")
_LIVE_AD_STATUSES = ["ACTIVE", "PAUSED", "ADSET_PAUSED", "CAMPAIGN_PAUSED", "PENDING_REVIEW",
                     "WITH_ISSUES", "IN_PROCESS", "DISAPPROVED"]


def _clean_dof(dof):
    """Source creative settings minus Meta's retired standard_enhancements; if nothing is left,
    the tool's default (multi-destination ads must carry a DOF spec, error 2446493)."""
    import copy as _copy
    from app.services.meta_client import MULTI_DESTINATION_DOF_SPEC
    dof = _copy.deepcopy(dof or {})
    feats = dof.get("creative_features_spec")
    if isinstance(feats, dict):
        feats.pop("standard_enhancements", None)
        if not feats:
            dof.pop("creative_features_spec")
    return dof or _copy.deepcopy(MULTI_DESTINATION_DOF_SPEC)


_AFS_KEYS = ("call_to_actions", "optimization_type", "additional_data")


def _schedule_start(schedule: list, account_id: str, base: str = "") -> str:
    """With ad scheduling, a copy that starts "now" late in a window (e.g. 23:50 with a
    5:00-24:00 schedule) has under 30 minutes left and Meta refuses it (2446196). Start it
    now if the current window still has 30+ minutes, else at the next window's start.
    Times are in the ad account's timezone (timezone_type ADVERTISER)."""
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    try:
        tzname = _graph("GET", f"act_{str(account_id).replace('act_', '')}", fields="timezone_name").get("timezone_name") if account_id else ""
        tz = ZoneInfo(tzname or "Asia/Kuala_Lumpur")
    except Exception:
        tz = ZoneInfo("Asia/Kuala_Lumpur")
    now = datetime.now(tz)
    want = None
    if base:
        try:
            want = datetime.fromisoformat(base).astimezone(tz)
        except ValueError:
            want = None
    if want and want > now + timedelta(minutes=2):
        now = want                          # look for the first window from the picked time
    else:
        want = None
    for day in range(8):
        d = (now + timedelta(days=day)).replace(hour=0, minute=0, second=0, microsecond=0)
        wd = (d.weekday() + 1) % 7          # Meta: 0 = Sunday
        for blk in sorted(schedule, key=lambda b: b.get("start_minute", 0)):
            if wd not in (blk.get("days") or []):
                continue
            start = d + timedelta(minutes=blk.get("start_minute", 0))
            end = d + timedelta(minutes=blk.get("end_minute", 1440))
            begin = max(start, now + timedelta(minutes=2))
            if end - begin >= timedelta(minutes=30):
                if not want and begin <= now + timedelta(minutes=2) and start <= now:
                    return ""               # running window has time left: start now
                return (max(start, now) if want else begin).isoformat()
    return want.isoformat() if want else ""


_REMOVED_TARGETING_KEYS = ("targeting_optimization",)   # removed by Meta; Advantage detailed targeting is automatic now


def _adset_params(src: dict, name: str, daily_budget, targeting: dict, start_time: str = "") -> dict:
    """Create params for a new PAUSED ad set with the same settings as `src`."""
    # Meta still returns fields it no longer accepts on create (error 1870197): drop them
    targeting = {k: v for k, v in targeting.items() if k not in _REMOVED_TARGETING_KEYS}
    params = {"name": name[:400], "campaign_id": src["campaign_id"], "targeting": targeting,
              "status": "PAUSED"}
    for k in ("billing_event", "optimization_goal", "bid_strategy", "bid_amount", "destination_type",
              "pacing_type", "adset_schedule", "regional_regulated_categories", "regional_regulation_identities"):
        if src.get(k) not in (None, "", []):
            params[k] = src[k]
    # Older ad sets can lack the verified advertiser that MY / SG now require
    # ("Advertiser is missing", 3858634): fill it in the same way new ads get it.
    if not (src.get("regional_regulation_identities") or {}):
        from app.services.meta_client import meta_client as _mc
        countries = ((targeting.get("geo_locations") or {}).get("countries") or [])
        comp = {}
        for c in countries:
            for k, v in _mc._compliance_params(c, _act(str(src.get("account_id") or ""))).items():
                if k == "regional_regulated_categories":
                    comp[k] = list(dict.fromkeys((comp.get(k) or []) + v))
                else:
                    comp[k] = {**(comp.get(k) or {}), **v}
        params.update(comp)
    # Meta reads an ad set's schedule back with pacing "standard", but only accepts a schedule
    # with day parting (else 2446196 "schedule overlap too small").
    if params.get("adset_schedule"):
        params["pacing_type"] = ["day_parting"]
        st = _schedule_start(params["adset_schedule"], src.get("account_id", ""), start_time)
        if st:
            params["start_time"] = st
    elif start_time:
        try:
            if datetime.fromisoformat(start_time).timestamp() > time.time() + 120:
                params["start_time"] = start_time
        except ValueError:
            pass
    po = {k: v for k, v in (src.get("promoted_object") or {}).items() if k != "smart_pse_enabled"}
    if po:
        params["promoted_object"] = po
    if daily_budget:
        params["daily_budget"] = int(round(daily_budget * 100))
    elif src.get("daily_budget"):
        params["daily_budget"] = src["daily_budget"]
    elif src.get("lifetime_budget"):
        raise _GraphError("The source uses a lifetime budget; set a daily budget for the copy")
    # Conversations only accept a 1-day click window now; older ad sets still carry 7 days.
    if src.get("optimization_goal") == "CONVERSATIONS":
        params["attribution_spec"] = [{"event_type": "CLICK_THROUGH", "window_days": 1}]
    elif src.get("attribution_spec"):
        params["attribution_spec"] = src["attribution_spec"]

    return params


def _duplicate_adset(req: _DuplicateRequest) -> dict:
    """New ad set in the source's campaign, built from the source's settings (Meta's own
    copy refuses sources whose old attribution window is no longer allowed), then one ad
    per source ad that reuses the source ad's existing post."""
    aid = _act(req.account_id)
    src = _graph("GET", req.source_adset_id, fields=_SRC_ADSET_FIELDS)
    src_ads = _graph_all(f"{req.source_adset_id}/ads",
                         fields="id,name,effective_status,creative{id,effective_object_story_id,page_welcome_message,"
                                "degrees_of_freedom_spec,asset_feed_spec}",
                         effective_status=json.dumps(_LIVE_AD_STATUSES))
    if not src_ads:
        raise _GraphError("The source ad set has no ads to copy")
    src_page = (src.get("promoted_object") or {}).get("page_id", "")
    if req.page_id and req.page_id != src_page:
        return _duplicate_to_page(req, src, src_page)
    no_post = [a["id"] for a in src_ads if not (a.get("creative") or {}).get("effective_object_story_id")]
    if no_post:
        raise _GraphError(f"No post id on ad {', '.join(no_post)} (not published yet?), so it can't be copied "
                          "as an existing post. Nothing was created.")
    targeting = _apply_targeting(src.get("targeting") or {}, req, req.account_id)

    params = _adset_params(src, req.name, req.daily_budget, targeting, req.start_time)

    new_id = _graph("POST", f"{aid}/adsets", **params)["id"]
    out = {"adset_id": new_id, "start_time": params.get("start_time", ""), "campaign_id": src["campaign_id"], "ads": [], "warnings": []}
    try:
        for ad in src_ads:
            cr = ad.get("creative") or {}
            story = cr.get("effective_object_story_id")
            if story:
                # Same post, plus the source's message template (a post-only creative has none)
                # and its creative settings (enhancements opt-outs, Auto destination buttons).
                base = {"name": req.name[:100], "object_story_id": story}
                if cr.get("page_welcome_message"):
                    base["page_welcome_message"] = cr["page_welcome_message"]
                extra = {k: cr[k] for k in ("degrees_of_freedom_spec", "asset_feed_spec") if cr.get(k)}
                if "degrees_of_freedom_spec" in extra:
                    extra["degrees_of_freedom_spec"] = _clean_dof(extra["degrees_of_freedom_spec"])
                try:
                    creative_id = _graph("POST", f"{aid}/adcreatives", **base, **extra)["id"]
                except _GraphError as e:
                    if not extra:
                        raise
                    creative_id = _graph("POST", f"{aid}/adcreatives", **base)["id"]
                    out["warnings"].append(f"Ad {ad['id']}: creative settings not copied ({e})")
                if cr.get("page_welcome_message"):
                    got = _graph("GET", creative_id, fields="page_welcome_message").get("page_welcome_message")
                    if got != cr["page_welcome_message"]:
                        out["warnings"].append(f"Ad {ad['id']}: message template differs from the source")
                else:
                    out["warnings"].append(f"Ad {ad['id']}: the source ad has no message template")
            else:   # checked above; never reuse the old creative
                raise _GraphError(f"Ad {ad['id']} has no post id")
            new_ad = _graph("POST", f"{aid}/ads", name=req.name[:400], adset_id=new_id,
                            creative={"creative_id": creative_id}, status="ACTIVE")
            out["ads"].append({"id": new_ad["id"], "post_id": story})
        # The ad set stays PAUSED (nothing spends); its ads are ON, so turning the ad set on runs them.
    except Exception as e:
        # don't leave a half-made copy behind
        try:
            _graph("DELETE", new_id)
            out["error"] = f"{e} (the unfinished copy was deleted)"
        except Exception:
            out["error"] = f"{e} (unfinished copy {new_id} is paused; delete it in Ads Manager)"
    return out


def _duplicate_to_page(req: _DuplicateRequest, src: dict, src_page: str) -> dict:
    """Copy to another Facebook Page: same settings, and new ads made like Create new
    (the source's image / video, copy, headline and message template) on the new Page."""
    from app.services.meta_client import meta_client as _mc
    aid = _act(req.account_id)
    if req.page_id not in {p["id"] for p in _token_pages()}:
        raise _GraphError("这个工具没有那个 Facebook Page 的权限（要在 Business 设置里把 Page 加给工具用的账号）")
    src_ads = _graph_all(f"{req.source_adset_id}/ads",
                         fields="id,name,creative{id,body,title,image_hash,video_id,object_story_spec,"
                                "page_welcome_message,effective_object_story_id}",
                         effective_status=json.dumps(_LIVE_AD_STATUSES))
    dest = _DEST_OF.get(src.get("destination_type", ""), "messenger")
    # Everything is read and uploaded before anything is created, so a failure leaves nothing behind.
    contents = [_content_of(ad, src_page, aid) for ad in src_ads]
    for c in contents:
        if c["video_id"]:
            c["video_id"] = _video_for_account(aid, c["video_id"], src_page)
    targeting = _apply_targeting(src.get("targeting") or {}, req, req.account_id)
    params = _adset_params(src, req.name, req.daily_budget, targeting, req.start_time)
    params["promoted_object"] = {**params.get("promoted_object", {}), "page_id": req.page_id}
    new_id = _graph("POST", f"{aid}/adsets", **params)["id"]
    out = {"adset_id": new_id, "start_time": params.get("start_time", ""), "campaign_id": src["campaign_id"], "ads": [], "warnings": [], "page_id": req.page_id}
    try:
        for ad, c in zip(src_ads, contents):
            cr = _mc.create_ad_creative(req.name[:100], c["copy"], c["image_hash"] or None, c["video_id"] or None,
                                        c["welcome"], dest, c["thumb_hash"], c["headline"],
                                        page_id=req.page_id, account_id=aid)
            new_ad = _graph("POST", f"{aid}/ads", name=req.name[:400], adset_id=new_id,
                            creative={"creative_id": cr["id"]}, status="ACTIVE")
            out["ads"].append({"id": new_ad["id"]})
            if not c["welcome"]:
                out["warnings"].append(f"Ad {ad['id']}: 原本的广告没有 message template")
    except Exception as e:
        try:
            _graph("DELETE", new_id)
            out["error"] = f"{_unwrap(e)}（没做完的 Ad set 已删掉）"
        except Exception:
            out["error"] = f"{_unwrap(e)}（没做完的 Ad set {new_id} 是暂停的，请在 Ads Manager 删掉）"
    return out


@router.post("/duplicate-adset")
async def duplicate_adset(req: _DuplicateRequest):
    req.name = "DUP - " + re.sub(r"^(DUP\s*-\s*)+", "", req.name.strip())
    try:
        res = await asyncio.to_thread(_duplicate_adset, req)
    except _GraphError as e:
        raise HTTPException(400, str(e))
    if res.get("error"):
        # the copy exists but an edit failed: say so, with the id, so it can be fixed or deleted
        raise HTTPException(400, f"Copy failed: {res['error']}")
    return res


# Meta destination_type -> uploader destination (used by Duplicate).
_DEST_OF = {"MESSAGING_MESSENGER_WHATSAPP": "both", "WHATSAPP": "whatsapp", "MESSENGER": "messenger",
            "INSTAGRAM_DIRECT": "instagram"}
