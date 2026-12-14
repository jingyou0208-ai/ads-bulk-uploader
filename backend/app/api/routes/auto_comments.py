"""
Auto comments: saved sets of fixed comments (text and/or one image each) that the
Facebook Page posts under newly created ads.

Sets are stored per ad account. Creating ads with a set puts every ad in a Redis queue;
one background worker posts them slowly, one at a time, so a batch does not look like spam.
A comment whose outcome is unknown (timeout, restart) is never sent again: better one
missing than one posted twice. Facebook only (Instagram comments cannot hold images).
"""
from __future__ import annotations

import base64
import io
import json
import logging
import random
import threading
import time
import uuid

import requests
from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel

from app import meta_tokens
from app.config import settings
from app.services.ai_engine import _redis

router = APIRouter()
log = logging.getLogger(__name__)

_GRAPH = "https://graph.facebook.com/v25.0"
_PERM = "pages_manage_engagement"
_IMG = "bulk:comment_img"        # image id -> base64 JPEG
_QUEUE = "bulk:comment_queue"    # ad id -> record
_LOCK = "bulk:comment_lock"      # which process runs the worker
_WLOCK = "bulk:comment_wlock"    # short lock around queue changes
MAX_ITEMS = 10
GAP = (15, 25)                   # seconds between two comments, whichever ads they are for
_KEEP = 3 * 24 * 3600            # finished records are kept this long
_WAIT_POST = 2 * 3600            # how long to wait for Meta to make the ad's post


def _act(aid: str) -> str:
    return aid if aid.startswith("act_") else f"act_{aid}"


def _sets_key(aid: str) -> str:
    return f"bulk:comment_sets:{_act(aid)}"


def _s(v) -> str:
    return v.decode() if isinstance(v, bytes) else v


def _hash(key: str) -> dict:
    return {_s(k): json.loads(v) for k, v in (_redis.hgetall(key) or {}).items()}


def _owner_token(aid: str) -> str:
    return meta_tokens.token_for_account(aid) or settings.META_ACCESS_TOKEN


# ── Permission ────────────────────────────────────────────────────────────────

def can_comment(account_id: str) -> tuple[bool, str]:
    """(allowed, reason) for the Meta key that owns this ad account."""
    try:
        r = requests.get(f"{_GRAPH}/me/permissions", timeout=20,
                         params={"access_token": _owner_token(account_id)}).json()
    except requests.RequestException:
        return False, "暂时连不上 Meta，查不到留言权限"
    if "error" in r:
        return False, "查不到留言权限：" + str(r["error"].get("message", ""))[:150]
    if any(p.get("permission") == _PERM and p.get("status") == "granted" for p in r.get("data", [])):
        return True, ""
    return False, f"这个账户用的 Meta key 还没有 {_PERM} 权限，所以不能留言"


# ── Sets ──────────────────────────────────────────────────────────────────────

class _Item(BaseModel):
    text: str = ""
    image: str = ""


class _SetRequest(BaseModel):
    account_id: str
    id: str = ""
    name: str
    items: list[_Item]


@router.get("")
def list_sets(account_id: str):
    ok, why = can_comment(account_id)
    sets = [{"id": k, **v} for k, v in _hash(_sets_key(account_id)).items()]
    return {"sets": sorted(sets, key=lambda s: s["name"]), "can_comment": ok, "reason": why}


@router.post("")
def save_set(req: _SetRequest):
    name = req.name.strip()[:60]
    items = [{"text": i.text.strip()[:4000], "image": i.image} for i in req.items if i.text.strip() or i.image]
    if not name:
        raise HTTPException(400, "请填这套留言的名字")
    if not items:
        raise HTTPException(400, "至少要有一条留言（文字或图片）")
    if len(items) > MAX_ITEMS:
        raise HTTPException(400, f"一套最多 {MAX_ITEMS} 条")
    for n, i in enumerate(items, 1):
        if i["image"] and not _redis.hexists(_IMG, i["image"]):
            raise HTTPException(400, f"第 {n} 条的图片不见了，请重新选")
    key, sid = _sets_key(req.account_id), req.id or "s_" + uuid.uuid4().hex[:8]
    if req.id and not _redis.hexists(key, req.id):
        raise HTTPException(404, "找不到这套留言，可能已经删除")
    _redis.hset(key, sid, json.dumps({"name": name, "items": items}, ensure_ascii=False))
    return {"id": sid, "name": name, "items": items}


@router.delete("/set/{sid}")
def delete_set(sid: str, account_id: str):
    if not _redis.hdel(_sets_key(account_id), sid):
        raise HTTPException(404, "找不到这套留言")
    return {"ok": True}


@router.post("/image")
def upload_image(file: UploadFile = File(...)):
    from PIL import Image, ImageOps
    data = file.file.read(20 * 1024 * 1024 + 1)
    if len(data) > 20 * 1024 * 1024:
        raise HTTPException(400, "图片不能超过 20 MB")
    try:
        im = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
        im.thumbnail((2048, 2048))
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, "white")
            bg.paste(im, mask=im.split()[-1])
            im = bg
        out = io.BytesIO()
        im.convert("RGB").save(out, "JPEG", quality=90)
    except Exception:
        raise HTTPException(400, "这个文件不是能用的图片（请用 JPG / PNG / WebP）")
    iid = uuid.uuid4().hex
    _redis.hset(_IMG, iid, base64.b64encode(out.getvalue()).decode())
    return {"id": iid}


@router.get("/image/{iid}")
def get_image(iid: str):
    raw = _redis.hget(_IMG, iid)
    if not raw:
        raise HTTPException(404, "Image not found")
    return Response(base64.b64decode(raw), media_type="image/jpeg", headers={"Cache-Control": "max-age=86400"})


# ── Queue ─────────────────────────────────────────────────────────────────────

def get_set(account_id: str, sid: str) -> dict | None:
    raw = _redis.hget(_sets_key(account_id), sid)
    return json.loads(raw) if raw else None


def enqueue(ad_id: str, account_id: str, job_id: str, name: str, cset: dict) -> None:
    """Queue one new ad. The set is copied, so editing it later does not change this ad."""
    now = time.time()
    rec = {"ad_id": ad_id, "account": _act(account_id), "job_id": job_id, "name": name, "set": cset["name"],
           "items": [{**i, "state": "wait", "error": ""} for i in cset["items"]],
           "created": now, "next_at": now + 20, "tries": 0, "post": "", "note": ""}
    _redis.hset(_QUEUE, ad_id, json.dumps(rec, ensure_ascii=False))


def _open(rec: dict) -> bool:
    return any(i["state"] in ("wait", "sending") for i in rec["items"])


def _close(rec: dict, why: str, state: str = "error") -> None:
    for i in rec["items"]:
        if i["state"] == "wait":
            i.update(state=state, error=why)


class _qlock:
    """Serialises queue edits between the worker and the stop / retry buttons."""
    def __enter__(self):
        self.l = _redis.lock(_WLOCK, timeout=200, blocking_timeout=30)
        if not self.l.acquire():
            raise RuntimeError("comment queue is busy")

    def __exit__(self, *a):
        try:
            self.l.release()
        except Exception:
            pass


def _load(ad_id: str) -> dict | None:
    raw = _redis.hget(_QUEUE, ad_id)
    return json.loads(raw) if raw else None


def _store(rec: dict) -> None:
    _redis.hset(_QUEUE, rec["ad_id"], json.dumps(rec, ensure_ascii=False))


@router.get("/status")
def status(account_id: str):
    recs = [r for r in _hash(_QUEUE).values() if r["account"] == _act(account_id)]
    if not recs:
        return {"total": 0}
    last = max(recs, key=lambda r: r["created"])["job_id"]
    recs = [r for r in recs if r["job_id"] == last or _open(r)]
    n = {"wait": 0, "sending": 0, "ok": 0, "error": 0, "unknown": 0, "stopped": 0}
    errs: dict[str, int] = {}
    for r in recs:
        for i in r["items"]:
            n[i["state"]] += 1
            if i["state"] in ("error", "unknown"):
                errs[i["error"]] = errs.get(i["error"], 0) + 1
    return {"ads": len(recs), "total": sum(n.values()), **n, "active": any(_open(r) for r in recs),
            "errors": [{"text": k, "count": v} for k, v in errs.items()],
            "note": next((r["note"] for r in recs if _open(r) and r["note"]), "")}


class _AccountRequest(BaseModel):
    account_id: str


@router.post("/stop")
def stop(req: _AccountRequest):
    n = 0
    with _qlock():
        for r in _hash(_QUEUE).values():
            if r["account"] == _act(req.account_id) and _open(r):
                _close(r, "已停止", "stopped")
                _store(r)
                n += 1
    return {"stopped": n}


@router.post("/retry")
def retry(req: _AccountRequest):
    """Send the clearly failed comments again (not the ones whose outcome is unknown)."""
    ok, why = can_comment(req.account_id)
    if not ok:
        raise HTTPException(400, why)
    n = 0
    with _qlock():
        for r in _hash(_QUEUE).values():
            if r["account"] != _act(req.account_id):
                continue
            hit = [i for i in r["items"] if i["state"] == "error"]
            for i in hit:
                i.update(state="wait", error="")
            if hit:
                r.update(next_at=time.time(), tries=0, created=time.time(), note="")
                _store(r)
                n += len(hit)
    return {"queued": n}


# ── Worker ────────────────────────────────────────────────────────────────────

def _call(method: str, path: str, token: str, files=None, **params) -> dict:
    kw = {"params": {"access_token": token, **params}} if method == "GET" else \
         {"data": {"access_token": token, **params}, "files": files}
    r = requests.request(method, f"{_GRAPH}/{path}", timeout=60, **kw)
    try:
        return r.json()
    except ValueError:
        return {"error": {"code": 2, "message": f"HTTP {r.status_code}"}}


def _err_text(e: dict) -> str:
    return f"{e.get('error_user_msg') or e.get('message') or 'Meta error'} (Meta error {e.get('code')})"[:300]


def _later(rec: dict, secs: float, note: str) -> None:
    rec.update(next_at=time.time() + secs, tries=rec["tries"] + 1, note=note)


def _find_post(rec: dict) -> bool:
    """Fill rec['post'] once Meta has made the ad's Facebook post. False = not now."""
    tok = _owner_token(rec["account"])
    d = _call("GET", rec["ad_id"], tok, fields="creative{effective_object_story_id}")
    if "error" in d:
        code = d["error"].get("code")
        if code in (1, 2, 4, 17, 32, 613, 80004) and time.time() - rec["created"] < _WAIT_POST:
            _later(rec, 120, "Meta 忙，稍后再试")
        else:
            _close(rec, _err_text(d["error"]))
        return False
    post = (d.get("creative") or {}).get("effective_object_story_id") or ""
    if not post:
        if time.time() - rec["created"] > _WAIT_POST:
            _close(rec, "等了 2 小时，Meta 还没做好这个广告的帖子")
        else:
            _later(rec, 60, "等 Meta 做好广告的帖子")
        return False
    # Two ads can share one post: comment on it once
    k = f"bulk:commented:{post}"
    if not _redis.set(k, rec["ad_id"], nx=True, ex=180 * 24 * 3600) and _s(_redis.get(k)) != rec["ad_id"]:
        _close(rec, "这个帖子已经留过言", "stopped")
        return False
    rec["post"] = post
    return True


def _step(ad_id: str) -> bool:
    """Work on one ad. True = a comment was sent (so wait before the next one)."""
    with _qlock():
        rec = _load(ad_id)
        if not rec or not _open(rec):
            return False
        for i in rec["items"]:
            if i["state"] == "sending":      # the tool stopped in the middle of this one
                i.update(state="unknown", error="发送时中断，不确定有没有发出去，请看一下广告")
        if not _open(rec) or (not rec["post"] and not _find_post(rec)):
            _store(rec)
            return False
        item = next(i for i in rec["items"] if i["state"] == "wait")
        page = rec["post"].split("_")[0]
        try:
            p = _call("GET", page, _owner_token(rec["account"]), fields="access_token")
        except requests.RequestException:
            p = {}
        if not p.get("access_token"):
            if rec["tries"] < 5:
                _later(rec, 120, "暂时拿不到 Page 的权限，稍后再试")
            else:
                _close(rec, _err_text(p.get("error") or {"message": "拿不到这个 Page 的权限"}))
            _store(rec)
            return False
        img = _redis.hget(_IMG, item["image"]) if item["image"] else None
        if item["image"] and not img:
            item.update(state="error", error="图片不见了，请重新编辑这套留言")
            _store(rec)
            return False
        idx = rec["items"].index(item)
        item["state"] = "sending"
        _store(rec)

    files = {"source": ("comment.jpg", base64.b64decode(img), "image/jpeg")} if img else None
    try:
        res = _call("POST", f"{rec['post']}/comments", p["access_token"], files=files,
                    **({"message": item["text"]} if item["text"] else {}))
    except requests.ConnectTimeout:
        res = {"error": {"code": 4, "message": "连不上 Meta"}}
    except requests.RequestException:
        res = {"error": {"code": 2, "message": "timeout"}}

    with _qlock():
        rec = _load(ad_id) or rec
        item, e = rec["items"][idx], res.get("error")
        if res.get("id"):
            item.update(state="ok", error="", comment_id=res["id"])
            rec.update(tries=0, note="", next_at=time.time())
        elif not e or e.get("code") in (1, 2):
            item.update(state="unknown", error="Meta 没有回应，不确定有没有发出去，请看一下广告")
        elif e.get("code") in (4, 17, 32, 613, 80004) and rec["tries"] < 8:
            item["state"] = "wait"
            _later(rec, 900, "Meta 限速，15 分钟后继续")
        elif e.get("code") in (10, 190, 200, 368):
            # No permission, or Meta blocked commenting: the rest of this Page would fail too
            why = ("Meta 暂时限制这个 Page 留言（可能觉得太像 spam），已全部停下" if e["code"] == 368
                   else "没有留言权限：" + _err_text(e))
            item.update(state="error", error=why)
            _close(rec, why)
            for o in _hash(_QUEUE).values():
                if o["ad_id"] != ad_id and o["account"] == rec["account"] and _open(o):
                    _close(o, why)
                    _store(o)
        else:
            item.update(state="error", error=_err_text(e))
        _store(rec)
        log.info("Auto comment on ad %s, %d/%d: %s", ad_id, idx + 1, len(rec["items"]), item["state"])
    return True


def _cleanup() -> None:
    """Drop old finished records, and images no set or waiting ad uses any more."""
    recs = _hash(_QUEUE)
    for k, r in recs.items():
        if not _open(r) and time.time() - r["created"] > _KEEP:
            _redis.hdel(_QUEUE, k)
    used = {i["image"] for r in recs.values() for i in r["items"]}
    for k in _redis.scan_iter("bulk:comment_sets:*"):
        used |= {i["image"] for s in _hash(_s(k)).values() for i in s["items"]}
    # An image just picked in the editor is not in a set yet: only drop it on the second pass
    unused = {_s(k) for k in _redis.hkeys(_IMG)} - used
    for k in unused & _cleanup.seen:
        _redis.hdel(_IMG, k)
    _cleanup.seen = unused


_cleanup.seen = set()


def _worker() -> None:
    me, next_clean = uuid.uuid4().hex, time.time() + 600
    while True:
        wait = 5.0
        try:
            # The server runs 2 processes: only the one holding the lock posts
            if _s(_redis.get(_LOCK)) == me or _redis.set(_LOCK, me, nx=True, ex=240):
                _redis.expire(_LOCK, 240)
                now = time.time()
                # Oldest comment set position first, so each ad gets its comments in order
                due = sorted((r["created"], r["ad_id"]) for r in _hash(_QUEUE).values()
                             if _open(r) and r["next_at"] <= now)
                if due and _step(due[0][1]):
                    wait = random.uniform(*GAP)
                elif due:
                    wait = 1.0
                if now > next_clean:
                    next_clean = now + 12 * 3600
                    _cleanup()
        except Exception as e:
            log.warning("Auto comment worker: %s", type(e).__name__, exc_info=True)
            wait = 30.0
        time.sleep(wait)


def start_worker() -> None:
    threading.Thread(target=_worker, daemon=True, name="auto-comments").start()
