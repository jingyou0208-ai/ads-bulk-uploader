"""Use a second (third…) Meta token for ad accounts in another Business.

EXTRA_META_TOKENS in backend/.env holds extra tokens, comma-separated. Each
token's ad accounts are found with /me/adaccounts. Every Graph API request in
this process that carries the main META_ACCESS_TOKEN is checked:
  - the URL/params name act_<id> of an extra-token account -> that token is used;
  - an object ID that was already seen working with an extra token -> that token;
  - otherwise the main token; if Meta answers "no permission / does not exist",
    the request is sent again with each extra token (not for file uploads),
    and the working token is remembered for that object ID.
Works for the facebook-business SDK and plain requests calls alike, because
both go through requests.Session.request.
"""
import logging
import re
import threading
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

logger = logging.getLogger(__name__)

_GRAPH = "graph.facebook.com"
_ACT = re.compile(r"act_(\d+)")
_OBJ = re.compile(r"graph\.facebook\.com/(?:v\d+\.\d+/)?([^/?]+)")
# Codes Meta returns when the token cannot see the object (the call did nothing).
_NO_ACCESS = {10, 200, 803}

_main = ""
_extra: list[str] = []
_acct_token: dict[str, str] = {}   # "1234" -> token
_obj_token: dict[str, str] = {}    # object id -> token
_accounts: dict[str, list[dict]] = {}  # token -> [{id, name}]
_lock = threading.Lock()
_orig = requests.Session.request


def _no_access(resp) -> bool:
    if resp.status_code < 400:
        return False
    try:
        err = resp.json().get("error") or {}
    except ValueError:
        return False
    code, sub = err.get("code"), err.get("error_subcode")
    return code in _NO_ACCESS or (code == 100 and sub == 33)


def _token_in(sess, url, kw) -> str:
    for src in (kw.get("params"), kw.get("data")):
        if isinstance(src, dict) and src.get("access_token"):
            return src["access_token"]
    q = dict(parse_qsl(urlsplit(url).query))
    if q.get("access_token"):
        return q["access_token"]
    auth = (kw.get("headers") or {}).get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:]
    return (sess.params or {}).get("access_token", "")


def _with_token(url, kw, tok):
    """Copy of (url, kw) using tok; drops the main token's appsecret_proof."""
    parts = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
         if k not in ("access_token", "appsecret_proof")]
    url = urlunsplit(parts._replace(query=urlencode(q)))
    kw = dict(kw)
    if isinstance(kw.get("data"), dict) and "access_token" in kw["data"]:
        kw["data"] = {**kw["data"], "access_token": tok}
        kw["data"].pop("appsecret_proof", None)
        params = dict(kw.get("params") or {})
    else:
        params = dict(kw.get("params") or {}) if isinstance(kw.get("params"), dict) else {}
        params["access_token"] = tok
    params["appsecret_proof"] = None   # None removes the session-level value
    kw["params"] = params
    hdr = kw.get("headers")
    if hdr and str(hdr.get("Authorization", "")).startswith("Bearer "):
        kw["headers"] = {**hdr, "Authorization": f"Bearer {tok}"}
    return url, kw


def _pick(url, kw) -> str:
    if len(_accounts) < len(_extra):
        extra_accounts()
    hay = url + " " + " ".join(str(v) for k in ("params", "data")
                               if isinstance(kw.get(k), dict) for v in kw[k].values())
    for m in _ACT.findall(hay):
        if m in _acct_token:
            return _acct_token[m]
    m = _OBJ.search(url)
    return _obj_token.get(m.group(1), "") if m else ""


def _request(self, method, url, **kw):
    if not _extra or _GRAPH not in str(url) or _token_in(self, url, kw) != _main:
        return _orig(self, method, url, **kw)
    tok = _pick(url, kw)
    if tok:
        u, k = _with_token(url, kw, tok)
        return _orig(self, method, u, **k)
    resp = _orig(self, method, url, **kw)
    if not _no_access(resp) or kw.get("files") or not isinstance(kw.get("data", {}), (dict, str, type(None))):
        return resp
    for tok in _extra:
        u, k = _with_token(url, kw, tok)
        r2 = _orig(self, method, u, **k)
        if not _no_access(r2):
            m = _OBJ.search(url)
            if m and r2.status_code < 400:
                _obj_token[m.group(1)] = tok
            return r2
    return resp


def _load_accounts(tok: str) -> list[dict]:
    out, url = [], "https://graph.facebook.com/v25.0/me/adaccounts"
    params = {"fields": "id,name", "limit": 200, "access_token": tok}
    while url:
        r = _orig(requests.Session(), "GET", url, params=params, timeout=30).json()
        if "error" in r:
            logger.warning("extra Meta token: cannot list ad accounts: %s", r["error"].get("message"))
            break
        out += [{"id": a["id"], "name": a.get("name", a["id"])} for a in r.get("data", [])]
        url, params = (r.get("paging") or {}).get("next"), None
    return out


def extra_accounts() -> list[dict]:
    """Ad accounts reachable only through the extra tokens (loaded once)."""
    with _lock:
        for tok in _extra:
            if tok not in _accounts:
                _accounts[tok] = _load_accounts(tok)
                for a in _accounts[tok]:
                    _acct_token.setdefault(a["id"].replace("act_", ""), tok)
        return [a for tok in _extra for a in _accounts.get(tok, [])]


def token_for_account(aid: str) -> str:
    """The extra token that owns this ad account, or "" for the main token."""
    if len(_accounts) < len(_extra):
        extra_accounts()
    return _acct_token.get(str(aid).replace("act_", ""), "")


def extra_tokens() -> list[str]:
    return list(_extra)


def install(settings) -> None:
    global _main, _extra
    _main = settings.META_ACCESS_TOKEN
    _extra = [t.strip() for t in (settings.EXTRA_META_TOKENS or "").split(",")
              if t.strip() and t.strip() != _main]
    if _extra and requests.Session.request is not _request:
        requests.Session.request = _request
        threading.Thread(target=extra_accounts, daemon=True).start()
