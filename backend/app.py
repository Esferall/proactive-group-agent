"""FastAPI server: hardened cookie+CSRF+Origin auth, bounded resource limits, synchronous scheduler barriers, and console APIs."""

from __future__ import annotations

from collections import OrderedDict, defaultdict
from concurrent.futures import Future as ThreadFuture, ThreadPoolExecutor
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse
import asyncio
import csv
from datetime import datetime
import json
import re
import time
import zipfile

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.datastructures import UploadFile as StarletteUploadFile

from .auth import TOKEN_TTL_SECONDS, validate_password_strength
from .config import BotRuntimeConfig, EnvSettings
from .db import Database
from .evaluator import BENCHMARK_SCENARIOS, STRATEGIES, ReplayBenchmarkEngine
from .gemini_service import GeminiService, sanitize_upstream_error
from .media_utils import (
    MAX_UPLOAD_BYTES,
    ContextProvider,
    is_safe_path_within,
    normalize_and_store_image,
    resolve_asset_path,
)
from .scheduler import RoomScheduler, Stage2SharedBudget, has_exact_mention_handle
from .seeds import initialize_seeds

SESSION_COOKIE = "pga_session"
MAX_JSON_BODY_BYTES = 512 * 1024
MAX_MULTIPART_BODY_BYTES = MAX_UPLOAD_BYTES + 256 * 1024
MAX_WS_CONNECTIONS = 40
MAX_WS_FRAME_CHARS = 4096
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


class _PayloadTooLarge(BaseException):
    """BaseException subclass so FastAPI's `except Exception:` body parser cannot swallow 413 into 400."""


class BodySizeLimitMiddleware:
    """ASGI-level streaming byte budget enforcing strict RAM bounds."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        limit = MAX_MULTIPART_BODY_BYTES if path == "/api/media/upload" else MAX_JSON_BODY_BYTES

        for hk, hv in scope.get("headers") or ():
            if hk.lower() == b"content-length":
                try:
                    if int(hv.decode("latin1").strip()) > limit:
                        resp = JSONResponse({"detail": f"请求体超过允许上限 ({limit // 1024} KB)"}, status_code=413)
                        await resp(scope, receive, send)
                        return
                except ValueError:
                    pass
                break

        seen = 0

        async def limited_receive() -> Dict[str, Any]:
            nonlocal seen
            msg = await receive()
            if msg["type"] == "http.request":
                seen += len(msg.get("body", b""))
                if seen > limit:
                    raise _PayloadTooLarge()
            return msg

        try:
            await self.app(scope, limited_receive, send)
        except _PayloadTooLarge:
            resp = JSONResponse({"detail": f"请求体超过允许上限 ({limit // 1024} KB)"}, status_code=413)
            await resp(scope, receive, send)


class BoundedRateLimiter:
    """Bounded sliding-window limiter supporting atomic check-and-record before async work."""

    def __init__(self, max_keys: int = 1024) -> None:
        self.max_keys = max_keys
        self._buckets: OrderedDict[str, List[float]] = OrderedDict()

    def check(self, key: str, limit: int, window_s: float = 60.0) -> bool:
        now = time.monotonic()
        arr = [t for t in self._buckets.get(key, ()) if now - t < window_s]
        self._buckets[key] = arr
        self._buckets.move_to_end(key)
        while len(self._buckets) > self.max_keys:
            self._buckets.popitem(last=False)
        return len(arr) < limit

    def record(self, key: str) -> None:
        now = time.monotonic()
        self._buckets.setdefault(key, []).append(now)
        self._buckets.move_to_end(key)
        while len(self._buckets) > self.max_keys:
            self._buckets.popitem(last=False)

    def acquire(self, key: str, limit: int, window_s: float = 60.0) -> bool:
        if not self.check(key, limit, window_s):
            return False
        self.record(key)
        return True


class LoginReq(BaseModel):
    username: str
    password: str


class ProfilePatchReq(BaseModel):
    nickname: Optional[str] = None
    avatar_color: Optional[str] = None
    password: Optional[str] = None


class CreateUserReq(BaseModel):
    username: str
    password: str
    nickname: str
    avatar_color: str = "#2563eb"
    role: str = "member"


class AdminUpdateUserReq(BaseModel):
    nickname: Optional[str] = None
    avatar_color: Optional[str] = None
    password: Optional[str] = None
    is_active: Optional[bool] = None


class SendMessageReq(BaseModel):
    content: str = ""
    quote_msg_id: Optional[int] = None
    mentions: List[Dict[str, Any]] = Field(default_factory=list)
    media: List[Dict[str, Any]] = Field(default_factory=list)


class EvalRunReq(BaseModel):
    use_live_llm: bool = True
    strategy_ids: Optional[List[str]] = None
    scenario_ids: Optional[List[str]] = None


class ConnectionHub:
    """Manages active WebSocket clients, session expiry checks on broadcast, and forced revocation."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.room_clients: Dict[str, Set[WebSocket]] = defaultdict(set)
        self.ws_meta: Dict[WebSocket, Tuple[Dict[str, Any], str, float]] = {}

    @property
    def total_connections(self) -> int:
        return len(self.ws_meta)

    def online_usernames(self, room_id: str) -> Set[str]:
        now = time.time()
        out: Set[str] = set()
        for ws in list(self.room_clients.get(room_id, ())):
            meta = self.ws_meta.get(ws)
            if meta and meta[2] > now:
                out.add(meta[0]["username"])
        return out

    async def connect(self, room_id: str, ws: WebSocket, user: Dict[str, Any], session_token: str, expires_at: float) -> None:
        await ws.accept()
        self.room_clients[room_id].add(ws)
        self.ws_meta[ws] = (user, session_token, expires_at)

    def disconnect(self, room_id: str, ws: WebSocket) -> None:
        self.room_clients[room_id].discard(ws)
        self.ws_meta.pop(ws, None)

    async def close_by_token(self, token: str) -> None:
        if not token:
            return
        targets = [ws for ws, (_u, tk, _exp) in list(self.ws_meta.items()) if tk == token]
        for ws in targets:
            try:
                await ws.close(code=4401)
            except Exception:
                pass
            for s in self.room_clients.values():
                s.discard(ws)
            self.ws_meta.pop(ws, None)

    async def close_by_user(self, user_id: int, *, except_token: str = "") -> None:
        targets = [
            ws
            for ws, (u, tk, _exp) in list(self.ws_meta.items())
            if int(u["id"]) == user_id and (not except_token or tk != except_token)
        ]
        for ws in targets:
            try:
                await ws.close(code=4401)
            except Exception:
                pass
            for s in self.room_clients.values():
                s.discard(ws)
            self.ws_meta.pop(ws, None)

    async def broadcast(self, room_id: str, payload: Dict[str, Any]) -> None:
        now = time.time()
        dead: List[Tuple[WebSocket, bool]] = []
        for ws in list(self.room_clients.get(room_id, ())):
            meta = self.ws_meta.get(ws)
            if not meta:
                dead.append((ws, False))
                continue
            _u, tk, exp = meta
            if exp <= now or not self.db.verify_token(tk, touch_last_seen=False):
                dead.append((ws, True))
                continue
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append((ws, False))
        for ws, expired in dead:
            self.disconnect(room_id, ws)
            if expired:
                try:
                    await ws.close(code=4401)
                except Exception:
                    pass


def _ws_origin_matches_host(ws: WebSocket, *, require_origin: bool) -> bool:
    """Verify browser Origin header scheme+host matches Host header to block cross-site WebSocket hijacking."""
    origin = (ws.headers.get("origin") or "").strip()
    if not origin:
        return not require_origin
    host = (ws.headers.get("host") or "").strip().lower()
    if not host:
        return False
    try:
        parsed = urlparse(origin)
        if not parsed.netloc or parsed.netloc.lower() != host:
            return False
        fwd_proto = (ws.headers.get("x-forwarded-proto") or "").strip().lower()
        if fwd_proto == "https" and parsed.scheme.lower() != "https":
            return False
        return parsed.scheme.lower() in {"http", "https"}
    except Exception:
        return False


def create_app(settings: Optional[EnvSettings] = None) -> FastAPI:
    cfg_env = settings or EnvSettings()
    db = Database(cfg_env.db_path)
    initialize_seeds(db, cfg_env)

    gemini = GeminiService(cfg_env.gemini_api_key)
    context_provider = ContextProvider()
    hub = ConnectionHub(db)
    schedulers: Dict[str, RoomScheduler] = {}
    evaluator = ReplayBenchmarkEngine(db, gemini)
    limiter = BoundedRateLimiter()
    login_sem = asyncio.Semaphore(4)
    login_user_locks: OrderedDict[str, asyncio.Lock] = OrderedDict()
    image_decode_sem = asyncio.Semaphore(2)
    image_decode_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pga-img")
    shared_stage2_budget = Stage2SharedBudget()
    eval_lock = asyncio.Lock()
    eval_job_state: Dict[str, Any] = {"running": False, "completed": 0, "total": 0, "error": "", "last_run": None, "task": None}

    def get_scheduler(room_id: str) -> RoomScheduler:
        if room_id not in schedulers:
            schedulers[room_id] = RoomScheduler(
                room_id=room_id,
                db=db,
                gemini=gemini,
                context_provider=context_provider,
                broadcast=hub.broadcast,
                data_dir=cfg_env.data_dir,
                stage2_budget=shared_stage2_budget,
            )
        return schedulers[room_id]

    async def deliver_room_message(room_id: str, saved: Dict[str, Any]) -> None:
        """Atomic delivery pipeline: arm scheduler barrier synchronously BEFORE yielding to WS broadcast."""
        sched = get_scheduler(room_id)
        sched.ingest_user_message_sync(saved)
        await hub.broadcast(room_id, {"type": "message", "message": saved})
        await sched.after_message_broadcast(saved)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        get_scheduler("main")
        try:
            yield
        finally:
            if eval_job_state.get("task") and not eval_job_state["task"].done():
                eval_job_state["task"].cancel()
                await asyncio.gather(eval_job_state["task"], return_exceptions=True)
            for sc in list(schedulers.values()):
                await sc.shutdown()
            image_decode_pool.shutdown(wait=False, cancel_futures=True)
            await gemini.close()
            db.close()

    app = FastAPI(title="Proactive Group Agent", version="1.0.0", lifespan=lifespan)
    app.add_middleware(BodySizeLimitMiddleware)
    app.state.db = db
    app.state.settings = cfg_env
    app.state.gemini = gemini
    app.state.hub = hub
    app.state.get_scheduler = get_scheduler
    app.state.deliver_room_message = deliver_room_message
    app.state.evaluator = evaluator
    app.state.image_decode_sem = image_decode_sem
    app.state.image_decode_pool = image_decode_pool
    app.state.upload_queue_timeout_s = 10.0
    app.state.upload_timeout_s = 15.0

    def _extract_token(request: Request, authorization: Optional[str]) -> Tuple[str, bool]:
        if authorization and authorization.lower().startswith("bearer "):
            return authorization[7:].strip(), False
        cookie_tk = request.cookies.get(SESSION_COOKIE, "").strip()
        if cookie_tk:
            return cookie_tk, True
        return "", False

    def _enforce_csrf_if_cookie(request: Request, from_cookie: bool) -> None:
        if from_cookie and request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            if request.headers.get("x-requested-with") != "PGA-Web":
                raise HTTPException(status_code=403, detail="缺少安全请求头校验")

    def require_user(
        request: Request,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        token, from_cookie = _extract_token(request, authorization)
        _enforce_csrf_if_cookie(request, from_cookie)
        user = db.verify_token(token)
        if not user:
            raise HTTPException(status_code=401, detail="登录状态已失效，请重新登录")
        user["_session_token"] = token
        return user

    def require_admin(user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
        if user.get("role") != "admin":
            raise HTTPException(status_code=403, detail="当前账号无权执行此管理操作")
        return user

    def build_roster(room_id: str) -> List[Dict[str, Any]]:
        online = hub.online_usernames(room_id)
        bot_cfg = db.get_bot_config()
        bot_on = db.is_room_bot_enabled(room_id)
        members: List[Dict[str, Any]] = [
            {
                "id": 0,
                "username": bot_cfg.bot_username,
                "nickname": bot_cfg.bot_nickname,
                "avatar_color": bot_cfg.bot_avatar_color,
                "is_bot": True,
                "online": bot_on,
                "status_text": get_scheduler(room_id).phase if bot_on else "已暂停",
            }
        ]
        for u in db.list_users():
            if not u["is_active"]:
                continue
            members.append(
                {
                    "id": u["id"],
                    "username": u["username"],
                    "nickname": u["nickname"],
                    "avatar_color": u["avatar_color"],
                    "is_bot": False,
                    "online": u["username"] in online,
                    "last_seen_at": u["last_seen_at"],
                }
            )
        return members

    @app.get("/api/healthz")
    async def api_healthz() -> Dict[str, Any]:
        return {"ok": True, "service": "proactive-group-agent"}

    # ---------- Auth & Users ----------
    @app.post("/api/auth/login")
    async def api_login(req: LoginReq, request: Request, response: Response) -> Dict[str, Any]:
        ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else "unknown")
        uname_clean = req.username.strip().lower()[:40]
        fail_uname_key = f"fail_user:{uname_clean}"
        fail_ip_key = f"fail_ip:{ip}"
        att_ip_key = f"att_ip:{ip}"
        att_global_key = "att_global"

        if (
            not limiter.acquire(att_global_key, 90, 60.0)
            or not limiter.acquire(att_ip_key, 30, 60.0)
            or not limiter.check("fail_global", 45, 60.0)
            or not limiter.check(fail_ip_key, 12, 60.0)
            or not limiter.check(fail_uname_key, 8, 60.0)
        ):
            raise HTTPException(status_code=429, detail="登录尝试过于频繁，请稍后再试")

        ulock = login_user_locks.get(uname_clean)
        if ulock is None:
            ulock = asyncio.Lock()
            login_user_locks[uname_clean] = ulock
        login_user_locks.move_to_end(uname_clean)
        while len(login_user_locks) > 512:
            login_user_locks.popitem(last=False)

        async with ulock:
            async with login_sem:
                if (
                    not limiter.check("fail_global", 45, 60.0)
                    or not limiter.check(fail_ip_key, 12, 60.0)
                    or not limiter.check(fail_uname_key, 8, 60.0)
                ):
                    raise HTTPException(status_code=429, detail="登录尝试过于频繁，请稍后再试")
                auth_res = await asyncio.to_thread(db.authenticate, req.username, req.password)
                if not auth_res:
                    limiter.record("fail_global")
                    limiter.record(fail_ip_key)
                    limiter.record(fail_uname_key)
                    raise HTTPException(status_code=401, detail="账号或密码错误")

        token, user_raw = auth_res
        user = {k: v for k, v in user_raw.items() if not k.startswith("_")}
        is_https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
        response.set_cookie(
            key=SESSION_COOKIE,
            value=token,
            max_age=TOKEN_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            secure=is_https,
            path="/",
        )
        return {"ok": True, "token": token, "user": user}

    @app.post("/api/auth/logout")
    async def api_logout(
        request: Request,
        response: Response,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        token, from_cookie = _extract_token(request, authorization)
        _enforce_csrf_if_cookie(request, from_cookie)
        if token:
            db.revoke_token(token)
            await hub.close_by_token(token)
        response.delete_cookie(key=SESSION_COOKIE, path="/")
        return {"ok": True}

    @app.get("/api/auth/me")
    async def api_me(user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
        pub = {k: v for k, v in user.items() if not k.startswith("_")}
        return {"ok": True, "user": pub}

    @app.patch("/api/auth/profile")
    async def api_update_own_profile(req: ProfilePatchReq, user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
        if req.password is not None and req.password != "":
            pw_err = validate_password_strength(req.password, user["username"])
            if pw_err:
                raise HTTPException(status_code=400, detail=pw_err)
        cur_tk = str(user["_session_token"])
        updated, revoked = await asyncio.to_thread(
            db.update_user,
            int(user["id"]),
            nickname=req.nickname,
            avatar_color=req.avatar_color,
            password=req.password,
            keep_token=cur_tk,
        )
        if revoked:
            await hub.close_by_user(int(user["id"]), except_token=cur_tk)
        await hub.broadcast("main", {"type": "presence", "members": build_roster("main")})
        return {"ok": True, "user": updated}

    @app.get("/api/users")
    async def api_list_users(_admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
        online = hub.online_usernames("main")
        items = [{**u, "online": u["username"] in online} for u in db.list_users()]
        return {"ok": True, "items": items, "roster": build_roster("main")}

    @app.post("/api/users")
    async def api_create_user(req: CreateUserReq, admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
        uname = req.username.strip()
        if not re.fullmatch(r"[A-Za-z0-9_\-]{2,24}", uname):
            raise HTTPException(status_code=400, detail="登录账号需为 2~24 位字母、数字或下划线")
        if uname == db.get_bot_config().bot_username or db.get_user_by_username(uname):
            raise HTTPException(status_code=400, detail="该账号名已存在")
        pw_err = validate_password_strength(req.password, uname)
        if pw_err:
            raise HTTPException(status_code=400, detail=pw_err)
        if req.role not in {"admin", "member"}:
            raise HTTPException(status_code=400, detail="角色仅支持 admin 或 member")
        created = await asyncio.to_thread(
            db.create_user,
            uname,
            req.password,
            req.nickname.strip() or uname,
            avatar_color=req.avatar_color,
            role=req.role,
        )
        db.add_trace(room_id="main", stage="admin_audit", action="create_user", summary=f"{admin['username']} 创建账号 {uname} ({req.role})")
        await hub.broadcast("main", {"type": "presence", "members": build_roster("main")})
        return {"ok": True, "user": created}

    @app.patch("/api/users/{user_id}")
    async def api_admin_update_user(
        user_id: int,
        req: AdminUpdateUserReq,
        admin: Dict[str, Any] = Depends(require_admin),
    ) -> Dict[str, Any]:
        target_u = db.get_user_by_id(user_id)
        if not target_u:
            raise HTTPException(status_code=404, detail="用户不存在")
        if req.password is not None and req.password != "":
            pw_err = validate_password_strength(req.password, target_u["username"])
            if pw_err:
                raise HTTPException(status_code=400, detail=pw_err)
        keep = str(admin["_session_token"]) if int(admin["id"]) == user_id else None
        updated, revoked = await asyncio.to_thread(
            db.update_user,
            user_id,
            nickname=req.nickname,
            avatar_color=req.avatar_color,
            password=req.password,
            is_active=req.is_active,
            keep_token=keep,
        )
        if revoked:
            await hub.close_by_user(user_id, except_token=keep or "")
        db.add_trace(room_id="main", stage="admin_audit", action="update_user", summary=f"{admin['username']} 修改了账号 #{user_id} ({target_u['username']})")
        await hub.broadcast("main", {"type": "presence", "members": build_roster("main")})
        return {"ok": True, "user": updated}

    # ---------- System Status & Config ----------
    @app.get("/api/status")
    async def api_status(_user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
        bcfg = db.get_bot_config()
        return {
            "ok": True,
            "version": "1.0.0",
            "api_key_configured": cfg_env.api_key_configured,
            "decision_model": bcfg.decision_model,
            "generation_model": bcfg.generation_model,
            "scheduling_strategy": bcfg.scheduling_strategy,
            "rooms": db.list_rooms(),
            "scheduler": get_scheduler("main").get_live_state(),
            "counts": {
                "users": len(db.list_users()),
                "online": len(hub.online_usernames("main")),
                "traces": len(db.list_traces(limit=500)),
            },
        }

    @app.get("/api/config/bot")
    async def api_get_bot_config(_user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
        return {
            "ok": True,
            "config": db.get_bot_config().to_dict(),
            "models": cfg_env.available_generation_models,
            "api_key_configured": cfg_env.api_key_configured,
        }

    @app.put("/api/config/bot")
    async def api_put_bot_config(payload: Dict[str, Any], _admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
        prev_cfg = db.get_bot_config()
        merged = {**prev_cfg.to_dict(), **(payload or {})}
        saved = db.save_bot_config(BotRuntimeConfig.from_dict(merged))
        strategy_changed = (
            saved.scheduling_strategy != prev_cfg.scheduling_strategy or saved.decision_mode != prev_cfg.decision_mode
        )
        get_scheduler("main")
        if strategy_changed:
            old_tids = {rid: sc.invalidate_for_strategy_change_sync() for rid, sc in list(schedulers.items())}
            for rid, old_tid in old_tids.items():
                await hub.broadcast(rid, {"type": "bot_typing", "typing": False, "task_id": old_tid or ""})
        for rid, sc in list(schedulers.items()):
            await hub.broadcast(rid, {"type": "presence", "members": build_roster(rid)})
            await hub.broadcast(rid, {"type": "scheduler_state", "state": sc.get_live_state()})
        return {"ok": True, "config": saved.to_dict()}

    @app.post("/api/rooms/{room_id}/bot-toggle")
    async def api_toggle_room_bot(room_id: str, payload: Dict[str, Any], _admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
        raw_en = payload.get("enabled", True)
        enabled = raw_en if isinstance(raw_en, bool) else str(raw_en).strip().lower() not in {"0", "false", "no", "off"}
        sched = get_scheduler(room_id)
        db.set_room_bot_enabled(room_id, enabled)
        sched.invalidate_for_bot_toggle_sync(enabled)
        if not enabled:
            await hub.broadcast(room_id, {"type": "bot_typing", "typing": False, "task_id": ""})
        await sched._emit_state()
        await hub.broadcast(room_id, {"type": "presence", "members": build_roster(room_id)})
        return {"ok": True, "enabled": enabled}

    # ---------- Chat Messages & Media ----------
    @app.get("/api/rooms/{room_id}/messages")
    async def api_get_messages(
        room_id: str,
        limit: int = Query(default=120, ge=10, le=300),
        after_id: int = Query(default=0, ge=0),
        _user: Dict[str, Any] = Depends(require_user),
    ) -> Dict[str, Any]:
        db.ensure_room(room_id, "研学小组 · 异步群聊观测台")
        msgs = db.list_messages(room_id, limit=limit, after_id=after_id)
        recent_recalled_ids = db.list_recalled_ids(room_id, limit=2000)
        return {
            "ok": True,
            "messages": msgs,
            "recalled_ids": recent_recalled_ids,
            "members": build_roster(room_id),
            "scheduler": get_scheduler(room_id).get_live_state(),
        }

    def _canonicalize_mentions_and_media(
        content: str,
        raw_mentions: List[Dict[str, Any]],
        raw_media: List[Dict[str, Any]],
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        if len(raw_media or []) > 4:
            raise HTTPException(status_code=400, detail="单条消息最多附带 4 张图片")

        bcfg = db.get_bot_config()
        known_users = {u["username"]: u["nickname"] for u in db.list_users() if u["is_active"]}
        canonical_mentions: List[Dict[str, Any]] = []
        seen_u: Set[str] = set()

        for m in (raw_mentions or [])[:10]:
            if not isinstance(m, dict):
                continue
            uname = str(m.get("username") or "").strip()
            if uname == bcfg.bot_username and uname not in seen_u:
                seen_u.add(uname)
                canonical_mentions.append({"username": bcfg.bot_username, "nickname": bcfg.bot_nickname, "is_bot": True})
            elif uname in known_users and uname not in seen_u:
                seen_u.add(uname)
                canonical_mentions.append({"username": uname, "nickname": known_users[uname], "is_bot": False})

        candidates = [(bcfg.bot_username, bcfg.bot_nickname, True), *((u, n, False) for u, n in known_users.items())]
        candidates.sort(key=lambda x: len(x[1]), reverse=True)
        for uname, nick, is_b in candidates:
            if uname not in seen_u and has_exact_mention_handle(content, nick):
                seen_u.add(uname)
                canonical_mentions.append({"username": uname, "nickname": nick, "is_bot": is_b})

        canonical_media: List[Dict[str, Any]] = []
        for item in raw_media or []:
            if not isinstance(item, dict):
                raise HTTPException(status_code=400, detail="媒体元数据格式错误")
            sha = str(item.get("sha256") or "").strip().lower()
            if not SHA256_HEX_RE.match(sha):
                raise HTTPException(status_code=400, detail="媒体资源校验哈希不合法")
            asset = db.get_media_asset(sha)
            if not asset:
                raise HTTPException(status_code=400, detail="媒体资源不存在或尚未上传")
            canonical_media.append(
                {
                    "sha256": sha,
                    "mime_type": asset["mime_type"],
                    "width": asset["width"],
                    "height": asset["height"],
                    "summary": asset["summary"] or "图片",
                    "url": f"/api/media/{sha}",
                }
            )
        return canonical_mentions, canonical_media

    @app.post("/api/rooms/{room_id}/messages")
    async def api_send_message(
        room_id: str,
        req: SendMessageReq,
        user: Dict[str, Any] = Depends(require_user),
    ) -> Dict[str, Any]:
        txt = (req.content or "").strip()
        if len(txt) > 4000:
            raise HTTPException(status_code=400, detail="单条消息长度不能超过 4000 字")
        if txt == "/clear":
            return await api_clear_room_context(room_id, user)

        mentions, media = _canonicalize_mentions_and_media(txt, req.mentions, req.media)
        if not txt and not media:
            raise HTTPException(status_code=400, detail="消息内容不能为空")

        sched = get_scheduler(room_id)
        if db.is_room_bot_enabled(room_id):
            sched.begin_new_round_if_idle_sync()
        saved = db.add_message(
            room_id=room_id,
            sender_type="user",
            sender_id=user["username"],
            sender_nickname=user["nickname"],
            avatar_color=user["avatar_color"],
            content=txt,
            quote_msg_id=req.quote_msg_id,
            mentions=mentions,
            media=media,
            topic_version=sched.topic_version,
        )
        await deliver_room_message(room_id, saved)
        return {"ok": True, "message": saved}

    @app.post("/api/rooms/{room_id}/clear")
    async def api_clear_room_context(room_id: str, user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
        sched = get_scheduler(room_id)
        sched.invalidate_for_clear_sync()
        marker = db.add_message(
            room_id=room_id,
            sender_type="system",
            sender_id=user["username"],
            sender_nickname=user["nickname"],
            content=f"{user['nickname']} 插入了上下文截断边界",
            clear_context_marker=True,
            topic_version=sched.topic_version,
        )
        await hub.broadcast(room_id, {"type": "bot_typing", "typing": False, "task_id": ""})
        await sched._emit_state()
        await hub.broadcast(room_id, {"type": "message", "message": marker})
        return {"ok": True, "message": marker}

    @app.post("/api/messages/{msg_id}/recall")
    async def api_recall_message(msg_id: int, user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
        msg = db.get_message(msg_id)
        if not msg:
            raise HTTPException(status_code=404, detail="消息不存在")
        can_recall = (
            msg["sender_id"] == user["username"]
            or msg["sender_type"] == "bot"
            or user.get("role") == "admin"
        )
        if not can_recall:
            raise HTTPException(status_code=403, detail="无权撤回他人消息")

        updated = db.recall_message(msg_id)
        if updated:
            sched = get_scheduler(msg["room_id"])
            inv_info = sched.invalidate_for_recall_sync(updated)
            await hub.broadcast(msg["room_id"], {"type": "message_recalled", "message": updated})
            await sched.on_message_recalled(updated, pre_invalidated=inv_info)
        return {"ok": True, "message": updated}

    @app.post("/api/media/upload")
    async def api_upload_media(
        request: Request,
        user: Dict[str, Any] = Depends(require_user),
    ) -> Dict[str, Any]:
        if not limiter.acquire(f"upload:{user['username']}", 24, 60.0):
            raise HTTPException(status_code=429, detail="图片上传过于频繁，请稍后再试")

        try:
            await asyncio.wait_for(image_decode_sem.acquire(), timeout=float(app.state.upload_queue_timeout_s))
        except asyncio.TimeoutError as exc:
            raise HTTPException(status_code=429, detail="当前图片处理队列繁忙，请稍后重试") from exc

        form = None
        bio: Optional[BytesIO] = None
        cf_fut: Optional[ThreadFuture[Dict[str, Any]]] = None
        sem_handed_off = False
        loop = asyncio.get_running_loop()

        def _decode_in_worker(bio_obj: BytesIO, m_hint: str, sum_txt: str) -> Dict[str, Any]:
            try:
                return normalize_and_store_image(
                    bio_obj,
                    mime_hint=m_hint,
                    summary=sum_txt,
                    db=db,
                    settings=cfg_env,
                )
            finally:
                try:
                    bio_obj.close()
                except Exception:
                    pass

        try:
            async with asyncio.timeout(float(app.state.upload_timeout_s)):
                try:
                    form = await request.form(max_files=1, max_fields=6, max_part_size=MAX_UPLOAD_BYTES)
                except Exception as exc:
                    if "part exceeded" in str(exc).lower() or "too large" in str(exc).lower():
                        raise HTTPException(status_code=413, detail="单张图片不能超过 5MB") from exc
                    raise HTTPException(status_code=400, detail="上传表单解析失败") from exc

                up_obj = form.get("file")
                if not isinstance(up_obj, StarletteUploadFile):
                    raise HTTPException(status_code=400, detail="缺少上传图片文件")
                summary = str(form.get("summary") or "").strip()

                bio = BytesIO()
                total = 0
                while True:
                    chunk = await up_obj.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_UPLOAD_BYTES:
                        bio.close()
                        bio = None
                        raise HTTPException(status_code=413, detail="单张图片不能超过 5MB")
                    bio.write(chunk)

                cf_fut = image_decode_pool.submit(
                    _decode_in_worker,
                    bio,
                    up_obj.content_type or "image/png",
                    summary,
                )
                cf_fut.add_done_callback(lambda _f: loop.call_soon_threadsafe(image_decode_sem.release))
                sem_handed_off = True
                try:
                    meta = await asyncio.wrap_future(cf_fut, loop=loop)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    raise HTTPException(status_code=400, detail=f"图片处理失败：{sanitize_upstream_error(str(exc))}") from exc
                return {"ok": True, "media": meta}
        except TimeoutError as exc:
            raise HTTPException(status_code=408, detail="图片上传与处理超时") from exc
        finally:
            try:
                if cf_fut is not None:
                    cf_fut.cancel()
                    if cf_fut.cancelled() and bio is not None:
                        try:
                            bio.close()
                        except Exception:
                            pass
                elif bio is not None:
                    try:
                        bio.close()
                    except Exception:
                        pass
                if form is not None:
                    try:
                        await form.close()
                    except Exception:
                        pass
            finally:
                if not sem_handed_off:
                    image_decode_sem.release()

    @app.get("/api/media/{sha256_hex}")
    async def api_serve_media(sha256_hex: str, _user: Dict[str, Any] = Depends(require_user)):
        if not SHA256_HEX_RE.match(sha256_hex):
            raise HTTPException(status_code=404, detail="媒体不存在")
        asset = db.get_media_asset(sha256_hex)
        if not asset:
            raise HTTPException(status_code=404, detail="媒体不存在")
        p = resolve_asset_path(asset["file_path"], cfg_env.data_dir)
        if p is None or not p.is_file():
            raise HTTPException(status_code=404, detail="文件不存在")
        return FileResponse(
            str(p),
            media_type=asset["mime_type"],
            headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"},
        )

    # ---------- WebSocket (HttpOnly Cookie + Origin Verification) ----------
    @app.websocket("/api/ws")
    async def ws_endpoint(ws: WebSocket, room_id: str = Query(default="main")) -> None:
        if hub.total_connections >= MAX_WS_CONNECTIONS:
            await ws.close(code=4429)
            return
        if not _ws_origin_matches_host(ws, require_origin=cfg_env.production_mode):
            await ws.close(code=4403)
            return

        cookie_tk = ws.cookies.get(SESSION_COOKIE, "").strip()
        user = db.verify_token(cookie_tk) if cookie_tk else None
        if not user:
            await ws.close(code=4401)
            return

        expires_at = float(user.get("_token_expires_at") or (time.time() + TOKEN_TTL_SECONDS))
        pub_user = {k: v for k, v in user.items() if not k.startswith("_")}
        await hub.connect(room_id, ws, pub_user, cookie_tk, expires_at)
        await hub.broadcast(room_id, {"type": "presence", "members": build_roster(room_id)})
        await ws.send_json({"type": "scheduler_state", "state": get_scheduler(room_id).get_live_state()})
        try:
            while True:
                raw_txt = await ws.receive_text()
                if len(raw_txt) > MAX_WS_FRAME_CHARS:
                    await ws.close(code=1009)
                    break
                if not db.verify_token(cookie_tk, touch_last_seen=False):
                    await ws.close(code=4401)
                    break
                data = json.loads(raw_txt)
                if not isinstance(data, dict):
                    continue
                etype = data.get("type")
                if etype == "ping":
                    await ws.send_json({"type": "pong", "ts": time.time()})
                elif etype == "typing":
                    await hub.broadcast(
                        room_id,
                        {
                            "type": "user_typing",
                            "username": pub_user["username"],
                            "nickname": pub_user["nickname"],
                            "typing": bool(data.get("typing")),
                        },
                    )
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            hub.disconnect(room_id, ws)
            await hub.broadcast(room_id, {"type": "presence", "members": build_roster(room_id)})

    # ---------- Dual-Track Monitor & Study Export ----------
    @app.get("/api/monitor/traces")
    async def api_list_traces(
        room_id: str = Query(default=""),
        stage: str = Query(default=""),
        limit: int = Query(default=100, ge=10, le=300),
        _user: Dict[str, Any] = Depends(require_user),
    ) -> Dict[str, Any]:
        return {
            "ok": True,
            "items": db.list_traces(room_id=room_id or None, stage=stage or None, limit=limit),
            "scheduler": get_scheduler(room_id or "main").get_live_state(),
        }

    @app.delete("/api/monitor/traces")
    async def api_clear_traces(room_id: str = Query(default=""), _admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
        db.clear_traces(room_id=room_id or None)
        return {"ok": True}

    @app.get("/api/monitor/export")
    async def api_export_study_data(
        room_id: str = Query(default="main"),
        format: str = Query(default="zip"),
        _user: Dict[str, Any] = Depends(require_user),
    ) -> Response:
        import io as _io

        msgs, traces = db.export_room_study_records(room_id=room_id or "main")

        def _pct(vals: List[float], q: float) -> Optional[float]:
            if not vals:
                return None
            s = sorted(vals)
            idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * q))))
            return round(s[idx], 1)

        def _avg(vals: List[float]) -> Optional[float]:
            return round(sum(vals) / len(vals), 1) if vals else None

        user_msgs = [m for m in msgs if m["sender_type"] == "user" and not m.get("clear_context_marker")]
        bot_msgs = [m for m in msgs if m["sender_type"] == "bot"]
        bot_tasks = {m["task_id"] for m in bot_msgs if m.get("task_id")}

        s1_list = [t for t in traces if t["stage"] == "stage1_pre_gen"]
        s2_list = [t for t in traces if t["stage"] == "stage2_in_flight"]
        s3_list = [t for t in traces if t["stage"] == "stage3_send_gate"]

        s1_lat = [float(t["latency_ms"]) for t in s1_list if t.get("latency_ms") and float(t["latency_ms"]) > 0]
        s2_lat = [float(t["latency_ms"]) for t in s2_list if t.get("latency_ms") and float(t["latency_ms"]) > 0]
        gen_lat = [float(t["latency_ms"]) for t in s3_list if t["action"] == "passed" and t.get("latency_ms")]

        open_floor_evals = [t for t in s1_list if (t.get("detail") or {}).get("turn_allocation") == "open_floor"]
        open_floor_spoke = [t for t in open_floor_evals if t["action"] == "trigger_draft"]

        s2_counts: Dict[str, int] = defaultdict(int)
        for t in s2_list:
            s2_counts[t["action"]] += 1

        intercepted_cases: List[Dict[str, Any]] = []
        for t in s3_list:
            if t["action"] in {"intercepted", "mid_burst_truncated"}:
                det = t.get("detail") or {}
                intercepted_cases.append(
                    {
                        "trace_id": t["id"],
                        "time": datetime.fromtimestamp(float(t["created_at"])).strftime("%Y-%m-%d %H:%M:%S"),
                        "action": t["action"],
                        "task_id": t.get("task_id", ""),
                        "topic_version": t.get("topic_version", 0),
                        "reason": det.get("reason") or t["summary"],
                        "discarded_draft": det.get("discarded_draft", ""),
                    }
                )

        summary_metrics = {
            "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "room_id": room_id or "main",
            "message_stats": {
                "total_messages": len(msgs),
                "user_messages": len(user_msgs),
                "recalled_user_messages": sum(1 for m in user_msgs if m.get("recalled")),
                "bot_bubbles_sent": len(bot_msgs),
                "bot_reply_turns": len(bot_tasks),
            },
            "stage1_pre_generation": {
                "total_batches_evaluated": len(s1_list),
                "triggered_drafts": sum(1 for t in s1_list if t["action"] == "trigger_draft"),
                "kept_silent": sum(1 for t in s1_list if t["action"] == "silence"),
                "silence_rate": round(sum(1 for t in s1_list if t["action"] == "silence") / len(s1_list), 4) if s1_list else 0.0,
                "open_floor_batches": len(open_floor_evals),
                "open_floor_proactive_replies": len(open_floor_spoke),
                "open_floor_proactive_rate": round(len(open_floor_spoke) / len(open_floor_evals), 4) if open_floor_evals else 0.0,
                "latency_avg_ms": _avg(s1_lat),
                "latency_p50_ms": _pct(s1_lat, 0.50),
                "latency_p95_ms": _pct(s1_lat, 0.95),
            },
            "stage2_in_flight_scheduling": {
                "total_in_flight_interruptions": len(s2_list),
                "keep_count": s2_counts["keep"],
                "rewrite_count": s2_counts["rewrite"],
                "wait_merge_count": s2_counts["wait_merge"],
                "abort_count": s2_counts["abort"],
                "merge_cap_stop_count": s2_counts["merge_cap_stop"],
                "latency_avg_ms": _avg(s2_lat),
                "latency_p50_ms": _pct(s2_lat, 0.50),
                "latency_p95_ms": _pct(s2_lat, 0.95),
            },
            "stage3_send_gate_and_generation": {
                "passed_turns": sum(1 for t in s3_list if t["action"] == "passed"),
                "intercepted_stale_turns": sum(1 for t in s3_list if t["action"] == "intercepted"),
                "mid_burst_truncated_turns": sum(1 for t in s3_list if t["action"] == "mid_burst_truncated"),
                "total_stale_interceptions": len(intercepted_cases),
                "generation_latency_avg_ms": _avg(gen_lat),
                "generation_latency_p50_ms": _pct(gen_lat, 0.50),
                "generation_latency_p95_ms": _pct(gen_lat, 0.95),
                "total_generation_tokens": sum(int((t.get("detail") or {}).get("total_tokens") or 0) for t in s3_list),
            },
            "eval_benchmark_runs": db.list_eval_runs(limit=10),
        }

        if format.lower() == "json":
            return JSONResponse(
                {
                    "ok": True,
                    "summary": summary_metrics,
                    "intercepted_cases": intercepted_cases,
                    "messages": msgs,
                    "traces": traces,
                }
            )

        zbuf = _io.BytesIO()
        with zipfile.ZipFile(zbuf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("summary_metrics.json", json.dumps(summary_metrics, ensure_ascii=False, indent=2))

            m_sio = _io.StringIO()
            m_writer = csv.writer(m_sio)
            m_writer.writerow(
                ["id", "time", "sender_type", "sender_id", "sender_nickname", "topic_version", "task_id", "quote_msg_id", "recalled", "content", "media_count"]
            )
            for m in msgs:
                m_writer.writerow(
                    [
                        m["id"],
                        datetime.fromtimestamp(float(m["created_at"])).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                        m["sender_type"],
                        m["sender_id"],
                        m["sender_nickname"],
                        m.get("topic_version", 0),
                        m.get("task_id", ""),
                        m.get("quote_msg_id") or "",
                        int(bool(m.get("recalled"))),
                        "[已撤回]" if m.get("recalled") else (m.get("content") or ""),
                        len(m.get("media") or []),
                    ]
                )
            zf.writestr("online_messages.csv", "\ufeff" + m_sio.getvalue())

            t_sio = _io.StringIO()
            t_writer = csv.writer(t_sio)
            t_writer.writerow(
                [
                    "id",
                    "time",
                    "stage",
                    "action",
                    "latency_ms",
                    "topic_version",
                    "task_id",
                    "turn_allocation",
                    "overall_score",
                    "is_mutated_prob",
                    "model_used",
                    "tokens",
                    "summary",
                    "detail_json",
                ]
            )
            for t in traces:
                det = t.get("detail") or {}
                t_writer.writerow(
                    [
                        t["id"],
                        datetime.fromtimestamp(float(t["created_at"])).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                        t["stage"],
                        t["action"],
                        t.get("latency_ms") if t.get("latency_ms") is not None else "",
                        t.get("topic_version", 0),
                        t.get("task_id", ""),
                        det.get("turn_allocation", ""),
                        det.get("overall_score", ""),
                        det.get("is_mutated_prob", ""),
                        det.get("model_used", ""),
                        det.get("total_tokens") or det.get("input_tokens") or "",
                        t.get("summary", ""),
                        json.dumps(det, ensure_ascii=False),
                    ]
                )
            zf.writestr("online_traces.csv", "\ufeff" + t_sio.getvalue())

            c_sio = _io.StringIO()
            c_writer = csv.writer(c_sio)
            c_writer.writerow(["trace_id", "time", "action", "task_id", "topic_version", "reason", "discarded_draft"])
            for c_row in intercepted_cases:
                c_writer.writerow(
                    [
                        c_row["trace_id"],
                        c_row["time"],
                        c_row["action"],
                        c_row["task_id"],
                        c_row["topic_version"],
                        c_row["reason"],
                        c_row["discarded_draft"],
                    ]
                )
            zf.writestr("intercepted_stale_cases.csv", "\ufeff" + c_sio.getvalue())

        fname = f"proactive_chat_study_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"
        return Response(
            content=zbuf.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    # ---------- Controlled Benchmark Evaluation ----------
    @app.get("/api/eval/scenarios")
    async def api_eval_scenarios(_user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
        return {
            "ok": True,
            "strategies": STRATEGIES,
            "scenarios": [
                {
                    "id": s.id,
                    "name": s.name,
                    "category": s.category,
                    "description": s.description,
                    "events": [{"offset_s": e.offset_s, "sender": e.sender_nickname, "text": e.text} for e in s.events],
                }
                for s in BENCHMARK_SCENARIOS
            ],
            "runs": db.list_eval_runs(limit=15),
        }

    @app.post("/api/eval/run")
    async def api_eval_run(req: EvalRunReq, _admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
        if eval_lock.locked() or eval_job_state["running"]:
            raise HTTPException(status_code=409, detail="当前已有一轮对照评测正在运行，请等待其完成")
        async with eval_lock:
            try:
                run_record = await asyncio.wait_for(
                    evaluator.run_suite(
                        strategy_ids=req.strategy_ids,
                        scenario_ids=req.scenario_ids,
                        use_live_llm=req.use_live_llm,
                    ),
                    timeout=580.0,
                )
            except asyncio.TimeoutError as exc:
                raise HTTPException(status_code=408, detail="同步评测超出单请求时限，请使用后台异步评测接口 /api/eval/start") from exc
            return {"ok": True, "run": run_record}

    @app.post("/api/eval/start")
    async def api_eval_start(req: EvalRunReq, _admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
        if eval_lock.locked() or eval_job_state["running"]:
            raise HTTPException(status_code=409, detail="当前已有一轮对照评测正在运行")

        eval_job_state["running"] = True
        eval_job_state["completed"] = 0
        eval_job_state["total"] = 20
        eval_job_state["error"] = ""

        async def _bg_eval() -> None:
            async with eval_lock:
                try:
                    def _prog(done: int, tot: int) -> None:
                        eval_job_state["completed"] = done
                        eval_job_state["total"] = tot

                    rec = await evaluator.run_suite(
                        strategy_ids=req.strategy_ids,
                        scenario_ids=req.scenario_ids,
                        use_live_llm=req.use_live_llm,
                        on_progress=_prog,
                    )
                    eval_job_state["last_run"] = rec
                except Exception as exc:
                    eval_job_state["error"] = sanitize_upstream_error(str(exc))
                finally:
                    eval_job_state["running"] = False

        eval_job_state["task"] = asyncio.create_task(_bg_eval())
        return {"ok": True, "running": True}

    @app.get("/api/eval/status")
    async def api_eval_status(_user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
        return {
            "ok": True,
            "running": eval_job_state["running"],
            "completed": eval_job_state["completed"],
            "total": eval_job_state["total"],
            "error": eval_job_state["error"],
            "last_run": eval_job_state["last_run"],
        }

    # ---------- Static SPA Serving ----------
    dist_dir = (cfg_env.project_root / "web" / "dist").resolve()

    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        if full_path.startswith("api/"):
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        if dist_dir.is_dir():
            if full_path:
                candidate = dist_dir / full_path
                if is_safe_path_within(candidate, dist_dir) and candidate.is_file():
                    hdrs = {"Cache-Control": "public, max-age=31536000, immutable"} if full_path.startswith("assets/") else {"Cache-Control": "no-cache"}
                    return FileResponse(str(candidate.resolve()), headers=hdrs)
            index_file = dist_dir / "index.html"
            if is_safe_path_within(index_file, dist_dir) and index_file.is_file():
                return FileResponse(str(index_file.resolve()), headers={"Cache-Control": "no-cache, no-store, must-revalidate"})
        return JSONResponse({"ok": True, "message": "Proactive Group Agent API running."})

    return app
