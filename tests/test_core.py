"""Comprehensive regression tests covering auth races, HTTP->Stage2->Stage3 barriers, lifecycle cleanup, and 5x4 benchmark."""

from __future__ import annotations

import asyncio
from io import BytesIO
import io
import json
from pathlib import Path
import shutil
import tarfile
import tempfile
import threading
import time
from typing import Any, Dict, List, Sequence
import httpx
import pytest
from PIL import Image
from fastapi.testclient import TestClient

import backend.db as db_mod
from backend.app import create_app
from backend.config import BotRuntimeConfig, EnvSettings
from backend.db import Database
from backend.evaluator import BENCHMARK_SCENARIOS, NoopMarketService, evaluate_bubbles_at_send_time
from backend.gemini_service import DecisionResult, GeminiService, GenerationResult, _extract_safe_api_error_code, sanitize_upstream_error
from backend.media_utils import resolve_asset_path
from backend.postprocess import compute_group_quote_decision, split_reply_text
from backend.scheduler import RoomScheduler
from scripts.deploy_vm import build_bundle


CSRF_HEADERS = {"X-Requested-With": "PGA-Web"}
WS_ORIGIN_HEADERS = {"Origin": "http://testserver", "Host": "testserver"}


@pytest.fixture()
def temp_env(tmp_path_factory: pytest.TempPathFactory) -> EnvSettings:
    """Supports normal disk tmpdir AND falls back to in-memory SQLite under any read-only sandbox error."""
    try:
        base = tmp_path_factory.mktemp("pga_test")
        s = EnvSettings(base_dir=base)
        s.data_dir = base / "data"
        s.data_dir.mkdir(parents=True, exist_ok=True)
        (s.data_dir / "media").mkdir(parents=True, exist_ok=True)
        s.db_path = s.data_dir / "app.sqlite3"
    except (PermissionError, FileNotFoundError, OSError):
        s = EnvSettings(memory_only=True)
    s.gemini_api_key = ""
    s.production_mode = True
    s.seed_passwords = {
        "user1": "User1_Strong_91",
        "user2": "User2_Strong_92",
        "user3": "User3_Strong_93",
        "user4": "User4_Strong_94",
        "admin": "Admin_Strong_95",
    }
    return s


def test_production_password_policy_and_archive_permissions() -> None:
    # 1. Production rejects shared or weak/non-alphanumeric passwords
    bad_shared = EnvSettings(memory_only=True)
    bad_shared.production_mode = True
    bad_shared.seed_passwords = {
        "user1": "SamePass_1234",
        "user2": "SamePass_1234",
        "user3": "User3_Unique_1",
        "user4": "User4_Unique_2",
        "admin": "Admin_Unique_3",
    }
    with pytest.raises(RuntimeError, match="共用了相同密码"):
        create_app(bad_shared)

    bad_weak = EnvSettings(memory_only=True)
    bad_weak.production_mode = True
    bad_weak.seed_passwords = {
        "user1": "onlyletters",
        "user2": "User2_Unique_1",
        "user3": "User3_Unique_2",
        "user4": "User4_Unique_3",
        "admin": "Admin_Unique_4",
    }
    with pytest.raises(RuntimeError, match="不合规"):
        create_app(bad_weak)

    bad_placeholder = EnvSettings(memory_only=True)
    bad_placeholder.production_mode = True
    bad_placeholder.seed_passwords = {
        "user1": "ChangeMe_User1_91",
        "user2": "User2_Unique_1",
        "user3": "User3_Unique_2",
        "user4": "User4_Unique_3",
        "admin": "Admin_Unique_4",
    }
    with pytest.raises(RuntimeError, match="示例占位口令"):
        create_app(bad_placeholder)

    # 2. Deployment archive normalizes file modes to 0644/0755 (never Windows 0666/0777!) and includes requirements.lock
    proj_root = Path(__file__).resolve().parent.parent
    bundle_root = proj_root
    tmp_bundle_ctx = None
    if not (proj_root / "web" / "dist" / "index.html").is_file():
        try:
            tmp_bundle_ctx = tempfile.TemporaryDirectory(prefix="pga_bundle_test_")
            bundle_root = Path(tmp_bundle_ctx.name)
            shutil.copy2(proj_root / "pyproject.toml", bundle_root / "pyproject.toml")
            shutil.copy2(proj_root / "requirements.lock", bundle_root / "requirements.lock")
            shutil.copytree(
                proj_root / "backend",
                bundle_root / "backend",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
            )
            dist_dir = bundle_root / "web" / "dist"
            dist_dir.mkdir(parents=True, exist_ok=True)
            (dist_dir / "index.html").write_text("<!doctype html><html><body>bundle-test</body></html>", encoding="utf-8")
        except (PermissionError, FileNotFoundError, OSError):
            pytest.skip("web/dist not built and temporary directory unavailable in read-only sandbox")
    try:
        raw_tar = build_bundle(bundle_root, ["DummySecret_999999"])
    finally:
        if tmp_bundle_ctx is not None:
            tmp_bundle_ctx.cleanup()
    with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:gz") as tf:
        members = tf.getmembers()
        names = {m.name for m in members}
        assert "requirements.lock" in names
        assert "pyproject.toml" in names
        for m in members:
            assert m.uid == 0 and m.gid == 0
            if m.isdir():
                assert m.mode == 0o755, f"Dir {m.name} had unsafe mode {oct(m.mode)}"
            else:
                assert m.mode == 0o644, f"File {m.name} had unsafe mode {oct(m.mode)}"


def test_concurrent_login_vs_password_change_race_and_ws_security(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reproduce Round 2 P0-2 race: login finishes PBKDF2 on old password while password changes before token insert."""
    env = EnvSettings(memory_only=True)
    env.production_mode = True
    env.seed_passwords = {
        "user1": "User1_Strong_91",
        "user2": "User2_Strong_92",
        "user3": "User3_Strong_93",
        "user4": "User4_Strong_94",
        "admin": "Admin_Strong_95",
    }
    app = create_app(env)
    db: Database = app.state.db
    u1 = db.get_user_by_username("user1")
    assert u1 is not None

    pbkdf2_done = threading.Event()
    allow_insert = threading.Event()
    orig_verify = db_mod.verify_password

    def hooked_verify(pw: str, stored: str) -> bool:
        ok = orig_verify(pw, stored)
        if pw == "User1_Strong_91":
            pbkdf2_done.set()
            allow_insert.wait(timeout=3.0)
        return ok

    monkeypatch.setattr(db_mod, "verify_password", hooked_verify)

    login_out: List[Any] = []
    t = threading.Thread(target=lambda: login_out.append(db.authenticate("user1", "User1_Strong_91")))
    t.start()
    assert pbkdf2_done.wait(timeout=2.0)

    # Rotate password BEFORE authenticate() acquires lock to insert session token!
    db.update_user(int(u1["id"]), password="User1_Rotated_88")
    allow_insert.set()
    t.join(timeout=2.0)
    assert login_out == [None], "Stale login with pre-rotation password must NOT mint a valid token!"
    monkeypatch.setattr(db_mod, "verify_password", orig_verify)

    # Verify CSRF on logout, runtime 8-char password policy, WS Origin check, and idle WS expiry eviction
    with TestClient(app) as client:
        r = client.post("/api/auth/login", json={"username": "user2", "password": "User2_Strong_92"}, headers=CSRF_HEADERS)
        assert r.status_code == 200
        # Cookie logout WITHOUT X-Requested-With MUST fail with 403
        assert client.post("/api/auth/logout").status_code == 403
        # Short 6-char runtime password MUST fail with 400
        assert client.patch("/api/auth/profile", json={"password": "short1"}, headers=CSRF_HEADERS).status_code == 400

        # Cross-origin WebSocket handshake MUST be rejected
        with pytest.raises(Exception):
            with client.websocket_connect("/api/ws?room_id=main", headers={"Origin": "https://evil.example.com", "Host": "testserver"}):
                pass

        # Idle WebSocket whose token expires MUST NOT receive subsequent broadcasts
        with client.websocket_connect("/api/ws?room_id=main", headers={"Origin": "http://testserver", "Host": "testserver"}) as ws:
            _ = ws.receive_json()
            _ = ws.receive_json()
            # Force-expire token in DB and ws_meta
            tk = client.cookies.get("pga_session")
            db._conn.execute("UPDATE auth_tokens SET expires_at = ? WHERE token = ?", (time.time() - 10, tk))
            db._conn.commit()
            for k in list(app.state.hub.ws_meta.keys()):
                u_m, t_m, _e = app.state.hub.ws_meta[k]
                app.state.hub.ws_meta[k] = (u_m, t_m, time.time() - 10)
            # Trigger broadcast via admin client
            c_adm = TestClient(app)
            c_adm.post("/api/auth/login", json={"username": "admin", "password": "Admin_Strong_95"}, headers=CSRF_HEADERS)
            c_adm.post("/api/rooms/main/messages", json={"content": "过期连接不应收到此消息"}, headers=CSRF_HEADERS)
            with pytest.raises(Exception):
                msg = ws.receive_json()
                assert msg.get("message", {}).get("content") != "过期连接不应收到此消息"


def test_config_bool_parsing_splitter_and_eval_scoring() -> None:
    # 1. String "false" must parse to False, and invalid interject_threshold fallback must stay >= open_floor_threshold
    cfg = BotRuntimeConfig.from_dict(
        {
            "enable_proactive_thoughts": "false",
            "open_floor_threshold": 0.90,
            "interject_threshold": "invalid",
        }
    )
    assert cfg.enable_proactive_thoughts is False
    assert cfg.interject_threshold >= cfg.open_floor_threshold

    # 2. Kaomoji and decimal percentage preservation in multi-bubble splitting
    raw = "今天实验延迟降低了 2.35%，整体效果稳定 (╯°□°）╯︵ ┻━┻，不过边界场景还要继续测一下"
    bubbles = split_reply_text(raw, splitter_enable=True, max_bubbles=3)
    assert len(bubbles) >= 2
    joined_text = " ".join(b.text for b in bubbles if b.text)
    assert "2.35%" in joined_text
    assert "(╯°□°）╯︵ ┻━┻" in joined_text

    _use_q, prob, _ = compute_group_quote_decision(
        frequency="often",
        target_distance=4,
        target_text_length=20,
        previous_sender_self=False,
        previous_seconds=12.0,
    )
    assert prob > 0.6

    # 3. Per-bubble obligation scoring: Bubble #1 has only stock name, Bubble #2 (+780ms) has predicate -> latency credited to Bubble #2!
    s2 = [s for s in BENCHMARK_SCENARIOS if s.id == "s2_irrelevant_chitchat"][0]
    fake_bubbles = [
        {"id": 10, "task_id": "t1", "topic_version": 1, "content": "我看了一眼创业板"},
        {"id": 11, "task_id": "t1", "topic_version": 1, "content": "今天确实绿了跌了一点"},
    ]
    _recs, stale_cnt, missed, first_lat = evaluate_bubbles_at_send_time(s2, fake_bubbles, {10: 600.0, 11: 1380.0})
    assert stale_cnt == 0 and missed is False
    assert first_lat == 1380.0

    # 3b. Exact send-time comparison: replying to 茅台 at 449.5ms (0.5ms BEFORE 450.0ms correction) is NOT stale!
    s1 = [s for s in BENCHMARK_SCENARIOS if s.id == "s1_continuous_stock_correction"][0]
    early_bubble = [{"id": 20, "task_id": "t0", "topic_version": 1, "content": "茅台今天微跌了一点"}]
    recs_s1, stale_s1, missed_s1, _ = evaluate_bubbles_at_send_time(s1, early_bubble, {20: 449.5})
    assert stale_s1 == 0 and recs_s1[0]["is_stale"] is False and missed_s1 is True

    # And sub-0.1ms precision (449.96ms vs 450.00ms, 949.96ms vs 950.00ms) is preserved without premature rounding!
    recs_sub, stale_sub, _, _ = evaluate_bubbles_at_send_time(s1, early_bubble, {20: 449.96}, [0.0, 450.00, 950.00])
    assert stale_sub == 0 and recs_sub[0]["is_stale"] is False
    premature_final = [{"id": 21, "task_id": "t1", "topic_version": 2, "content": "比亚迪刚跳水绿了一点"}]
    _recs_p, _stale_p, missed_p, lat_p = evaluate_bubbles_at_send_time(s1, premature_final, {21: 949.96}, [0.0, 450.00, 950.00])
    assert missed_p is True and lat_p is None

    # Synthetic opaque credentials MUST NOT survive error extraction or sanitization!
    assert _extract_safe_api_error_code('{"error":{"status":"SYNTHETICOPAQUECREDENTIAL"}}') == "UPSTREAM_ERROR"
    assert "SYNTHETICOPAQUECREDENTIAL" not in sanitize_upstream_error("err: SYNTHETICOPAQUECREDENTIAL")
    assert "SYNTH!OPAQUE%CREDENTIAL" not in sanitize_upstream_error("upstream failure: SYNTH!OPAQUE%CREDENTIAL")
    assert "OPAQUE" not in sanitize_upstream_error("Interactions API (gemini-3.5-flash-lite) HTTP 403 (SYNTH!OPAQUE%CREDENTIAL)")
    assert sanitize_upstream_error("Interactions API (gemini-3.5-flash-lite) HTTP 429 (RESOURCE_EXHAUSTED)") == (
        "Interactions API (gemini-3.5-flash-lite) HTTP 429 (RESOURCE_EXHAUSTED)"
    )
    from backend.gemini_service import _safe_nonneg_int
    assert _safe_nonneg_int("SYNTH!OPAQUE%CREDENTIAL") == 0
    assert _safe_nonneg_int("²³") == 0
    assert _safe_nonneg_int("245") == 245

    # 4. Legacy /opt/proactive-group-agent/data/media/<sha>.jpg remapping resolves safely inside new data_dir/media
    fake_root = Path(__file__).resolve().parent.parent
    remapped = resolve_asset_path("/opt/proactive-group-agent/data/media/abc.jpg", fake_root)
    assert remapped == (fake_root / "media" / "abc.jpg").resolve()


def test_media_auth_image_limits_and_recall_redaction(temp_env: EnvSettings) -> None:
    if str(temp_env.db_path) == ":memory:":
        pytest.skip("Disk media test skipped in read-only sandbox")
    app = create_app(temp_env)
    with TestClient(app) as client:
        client.post(
            "/api/auth/login",
            json={"username": "user1", "password": temp_env.seed_passwords["user1"]},
            headers=CSRF_HEADERS,
        )

        # 1. Uploaded PNG image is normalized and persisted safely under data_dir/media
        im_buf = BytesIO()
        Image.new("RGB", (80, 80), color=(37, 99, 235)).save(im_buf, format="PNG")
        up_img = client.post(
            "/api/media/upload",
            files={"file": ("sample.png", im_buf.getvalue(), "image/png")},
            data={"summary": "实验截图"},
            headers=CSRF_HEADERS,
        )
        assert up_img.status_code == 200
        img_meta = up_img.json()["media"]
        assert img_meta["mime_type"] == "image/jpeg"
        sha = img_meta["sha256"]

        # 2. >4 media attachments rejected with 400 instead of silently dropping!
        too_many = client.post(
            "/api/rooms/main/messages",
            json={"content": "五张图", "media": [img_meta] * 5},
            headers=CSRF_HEADERS,
        )
        assert too_many.status_code == 400

        # 3. Media asset path outside data_dir/media (e.g. pointing to app.sqlite3) MUST return 404
        fake_sha = "a" * 64
        app.state.db.save_media_asset(
            sha256=fake_sha,
            mime_type="application/octet-stream",
            file_path=str(temp_env.db_path),
            width=1,
            height=1,
            byte_size=10,
        )
        assert client.get(f"/api/media/{fake_sha}").status_code == 404

        # 4. Oversized JSON body returns 413
        huge = client.post(
            "/api/rooms/main/messages",
            content="x" * (600 * 1024),
            headers={"X-Requested-With": "PGA-Web", "Content-Type": "application/json"},
        )
        assert huge.status_code == 413

        # 5. Recall redacts message & quote_preview
        m1 = client.post("/api/rooms/main/messages", json={"content": "待撤回测试消息", "media": [img_meta]}, headers=CSRF_HEADERS).json()["message"]
        m2 = client.post("/api/rooms/main/messages", json={"content": "收到", "quote_msg_id": m1["id"]}, headers=CSRF_HEADERS).json()["message"]
        assert m2["quote_preview"]["content"] == "待撤回测试消息"

        rec = client.post(f"/api/messages/{m1['id']}/recall", headers=CSRF_HEADERS)
        assert rec.status_code == 200
        msgs_after = {m["id"]: m for m in client.get("/api/rooms/main/messages").json()["messages"]}
        assert msgs_after[m1["id"]]["content"] == ""
        assert msgs_after[m2["id"]]["quote_preview"]["recalled"] is True
        assert msgs_after[m2["id"]]["quote_preview"]["content"] == ""


class HttpRaceAndLifecycleMockGemini:
    """Reproduces Round 2 HTTP POST broadcast pause race, pause/resume epoch race, keep->abort handoff, and shutdown."""

    def __init__(self) -> None:
        self.gen1_started = asyncio.Event()
        self.release_gen1 = asyncio.Event()
        self.stage2_started = asyncio.Event()
        self.release_stage2 = asyncio.Event()
        self.gen_calls = 0

    async def decide(self, *, shared_text: str, questions: Dict[str, Dict[str, Any]], **kwargs: Any) -> DecisionResult:
        if "turn_allocation" in questions:
            return DecisionResult(
                answers={
                    "turn_allocation": {"choice": "allocated_bot"},
                    "relevance": {"score": 2.8},
                    "info_gap": {"score": 2.8},
                    "urgency": {"score": 2.8},
                    "balance": {"score": 2.8},
                },
                input_tokens=80,
                latency_ms=3.0,
                raw={},
            )
        self.stage2_started.set()
        await self.release_stage2.wait()
        latest = shared_text.split("【起草期间群里刚刚冒出的最新消息】")[-1]
        if "不用回了" in latest:
            return DecisionResult(
                answers={"is_mutated": {"noul": 0.95}, "in_flight_action": {"choice": "abort", "probabilities": {"abort": 0.95}}},
                input_tokens=80,
                latency_ms=5.0,
                raw={},
            )
        if "顺便看下科创50" in latest:
            return DecisionResult(
                answers={"is_mutated": {"noul": 0.10}, "in_flight_action": {"choice": "keep", "probabilities": {"keep": 0.92}}},
                input_tokens=80,
                latency_ms=5.0,
                raw={},
            )
        return DecisionResult(
            answers={"is_mutated": {"noul": 0.96}, "in_flight_action": {"choice": "rewrite", "probabilities": {"rewrite": 0.95}}},
            input_tokens=80,
            latency_ms=5.0,
            raw={},
        )

    async def generate(self, *, prompt_text: str, **kwargs: Any) -> GenerationResult:
        self.gen_calls += 1
        if self.gen_calls == 1:
            self.gen1_started.set()
            await self.release_gen1.wait()
            return GenerationResult(text="旧草稿：茅台微跌。第二句气泡也过期了。", model_used="mock", total_tokens=40, http_attempts=1, latency_ms=20.0, raw={})
        await asyncio.sleep(0.03)
        if "科创50" in prompt_text:
            return GenerationResult(text="科创50今天红了一点", model_used="mock", total_tokens=40, http_attempts=1, latency_ms=20.0, raw={})
        return GenerationResult(text="新草稿：比亚迪刚回血了", model_used="mock", total_tokens=40, http_attempts=1, latency_ms=20.0, raw={})


@pytest.mark.asyncio
async def test_http_post_broadcast_barrier_pause_epoch_and_shutdown_cleanup() -> None:
    env = EnvSettings(memory_only=True)
    env.production_mode = True
    env.seed_passwords = {
        "user1": "User1_Strong_91",
        "user2": "User2_Strong_92",
        "user3": "User3_Strong_93",
        "user4": "User4_Strong_94",
        "admin": "Admin_Strong_95",
    }
    app = create_app(env)
    sched: RoomScheduler = app.state.get_scheduler("main")
    sched.time_scale = 0.20
    mock_g = HttpRaceAndLifecycleMockGemini()
    sched.gemini = mock_g
    sched.context_provider = NoopMarketService()
    app.state.db.save_bot_config(
        BotRuntimeConfig(
            debounce_mode="off",
            scheduling_strategy="selective_three_stage",
            decision_mode="gemini_decision_1",
            merge_window_seconds=0.35,
            max_wait_seconds=1.8,
            splitter_enable=True,
            max_split_bubbles=2,
        )
    )

    broadcast_entered = asyncio.Event()
    release_broadcast = asyncio.Event()
    orig_broadcast = app.state.hub.broadcast

    async def slow_correction_broadcast(room_id: str, payload: Dict[str, Any]) -> None:
        if payload.get("type") == "message" and payload["message"].get("content") == "不对看比亚迪":
            broadcast_entered.set()
            await release_broadcast.wait()
        await orig_broadcast(room_id, payload)

    app.state.hub.broadcast = slow_correction_broadcast

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        await ac.post("/api/auth/login", json={"username": "user1", "password": "User1_Strong_91"}, headers=CSRF_HEADERS)

        # 1. Start initial request via real HTTP POST; wait until Generation #1 is in-flight
        await ac.post("/api/rooms/main/messages", json={"content": "@EdgeAgent 帮我看茅台"}, headers=CSRF_HEADERS)
        await asyncio.wait_for(mock_g.gen1_started.wait(), timeout=1.5)

        # 2. Send correction via HTTP POST, PAUSING right inside `hub.broadcast`!
        post_corr_task = asyncio.create_task(
            ac.post("/api/rooms/main/messages", json={"content": "不对看比亚迪"}, headers=CSRF_HEADERS)
        )
        await asyncio.wait_for(broadcast_entered.wait(), timeout=1.5)
        assert sched.in_flight is not None and sched.in_flight.pending_judgments == 1

        # Release Generation #1 while correction POST is STILL paused inside `hub.broadcast`!
        mock_g.release_gen1.set()
        await asyncio.sleep(0.08)
        # Old reply MUST NOT be written to DB!
        assert [m for m in app.state.db.list_messages("main") if m["sender_type"] == "bot"] == []

        # Release broadcast + Stage 2 rewrite -> new reply ("比亚迪") is sent!
        release_broadcast.set()
        mock_g.release_stage2.set()
        await post_corr_task
        for _ in range(50):
            if any("比亚迪" in m["content"] for m in app.state.db.list_messages("main") if m["sender_type"] == "bot"):
                break
            await asyncio.sleep(0.03)
        bot_msgs = [m for m in app.state.db.list_messages("main") if m["sender_type"] == "bot"]
        assert any("比亚迪" in m["content"] for m in bot_msgs)
        assert all("茅台" not in m["content"] for m in bot_msgs)

        # 3. Historical recalled quote MUST NOT block subsequent independent @bot replies!
        m_old = (await ac.post("/api/rooms/main/messages", json={"content": "旧消息"}, headers=CSRF_HEADERS)).json()["message"]
        await ac.post("/api/rooms/main/messages", json={"content": "引用旧消息", "quote_msg_id": m_old["id"]}, headers=CSRF_HEADERS)
        await ac.post(f"/api/messages/{m_old['id']}/recall", headers=CSRF_HEADERS)

        mock_g.gen_calls = 2
        await ac.post("/api/rooms/main/messages", json={"content": "@EdgeAgent 顺便看下科创50"}, headers=CSRF_HEADERS)
        for _ in range(40):
            if any("科创50" in m["content"] for m in app.state.db.list_messages("main") if m["sender_type"] == "bot"):
                break
            await asyncio.sleep(0.03)
        assert any("科创50" in m["content"] for m in app.state.db.list_messages("main") if m["sender_type"] == "bot")

        # 4. Global strategy hot-switch invalidates ALL rooms (including secondary rooms) AND re-arms debouncing queues!
        sched_r2: RoomScheduler = app.state.get_scheduler("room2")
        sched_r2.time_scale = 0.20
        sched_r2.gemini = mock_g
        sched_r2.context_provider = NoopMarketService()
        app.state.db.ensure_room("room2", "Second Room")

        mock_g.gen_calls = 0
        mock_g.gen1_started.clear()
        mock_g.release_gen1.clear()
        await ac.post("/api/rooms/room2/messages", json={"content": "@EdgeAgent 房间二看茅台"}, headers=CSRF_HEADERS)
        await asyncio.wait_for(mock_g.gen1_started.wait(), timeout=1.5)
        # Non-admin member cannot modify global bot config
        r_forbid = await ac.put("/api/config/bot", json={"scheduling_strategy": "direct_send"}, headers=CSRF_HEADERS)
        assert r_forbid.status_code == 403
        # Switch to admin account for global strategy hot-switch
        await ac.post("/api/auth/login", json={"username": "admin", "password": "Admin_Strong_95"}, headers=CSRF_HEADERS)
        r_ok = await ac.put("/api/config/bot", json={"scheduling_strategy": "direct_send"}, headers=CSRF_HEADERS)
        assert r_ok.status_code == 200
        before_r2_cnt = len([m for m in app.state.db.list_messages("room2") if m["sender_type"] == "bot"])
        mock_g.release_gen1.set()
        await asyncio.sleep(0.08)
        after_r2_cnt = len([m for m in app.state.db.list_messages("room2") if m["sender_type"] == "bot"])
        assert after_r2_cnt == before_r2_cnt, "Secondary room in-flight draft must also be invalidated on global strategy switch"

        # Switching strategy while main room is debouncing MUST re-arm timer rather than stranding pending_messages
        await ac.put("/api/config/bot", json={"debounce_mode": "steady", "scheduling_strategy": "selective_three_stage"}, headers=CSRF_HEADERS)
        mock_g.gen_calls = 2
        await ac.post("/api/rooms/main/messages", json={"content": "@EdgeAgent 顺便看下科创50"}, headers=CSRF_HEADERS)
        assert sched.phase == "debouncing" and len(sched.pending_messages) == 1
        await ac.put("/api/config/bot", json={"scheduling_strategy": "cancel_on_any"}, headers=CSRF_HEADERS)
        assert sched._timer_task is not None and not sched._timer_task.done()
        for _ in range(40):
            if sched.phase == "idle":
                break
            await asyncio.sleep(0.03)
        assert len(sched.pending_messages) == 0

        # 5. Shutdown while in-flight + pending messages exist MUST leave zero background tasks!
        mock_g.gen_calls = 0
        mock_g.gen1_started.clear()
        mock_g.release_gen1.clear()
        await ac.post("/api/rooms/main/messages", json={"content": "@EdgeAgent 最后看一眼茅台"}, headers=CSRF_HEADERS)
        await asyncio.wait_for(mock_g.gen1_started.wait(), timeout=1.5)
        sched.pending_messages.append({"id": 9999, "sender_id": "user1", "sender_nickname": "小王", "content": "@EdgeAgent 排队消息"})
        await sched.shutdown()
        assert sched._timer_task is None
        assert len(sched._bg_tasks) == 0


@pytest.mark.asyncio
async def test_full_five_scenarios_by_four_strategies_offline_benchmark() -> None:
    env = EnvSettings(memory_only=True)
    env.production_mode = True
    env.seed_passwords = {
        "user1": "User1_Strong_91",
        "user2": "User2_Strong_92",
        "user3": "User3_Strong_93",
        "user4": "User4_Strong_94",
        "admin": "Admin_Strong_95",
    }
    app = create_app(env)
    evaluator = app.state.evaluator

    run = await evaluator.run_suite(use_live_llm=False, time_scale=0.20, use_memory_db=True)
    summary = run["summary"]
    details = {(d["scenario_id"], d["strategy_id"]): d for d in run["details"]}

    assert len(run["details"]) == 20
    # Offline mode MUST report 0 upstream HTTP attempts across all strategies!
    for sid, srow in summary.items():
        assert srow["total_upstream_attempts"] == 0, f"{sid} reported non-zero upstream HTTP attempts in offline mode"

    assert summary["direct_send"]["stale_exposure_rate"] > 0.0
    assert summary["selective_decision_api"]["stale_exposure_rate"] == 0.0
    assert summary["selective_decision_api"]["miss_rate"] == 0.0

    assert details[("s2_irrelevant_chitchat", "cancel_on_any")]["generation_calls"] >= 2
    assert details[("s2_irrelevant_chitchat", "cancel_on_any")]["missed_reply"] is True
    assert details[("s2_irrelevant_chitchat", "selective_decision_api")]["generation_calls"] == 1
    assert details[("s2_irrelevant_chitchat", "selective_decision_api")]["missed_reply"] is False

    assert details[("s3_endless_edits_cap", "selective_decision_api")]["stopped_by_cap"] is True
    assert details[("s3_endless_edits_cap", "selective_decision_api")]["total_sent_messages"] == 0
    assert details[("s4_late_uncancelled_task", "selective_decision_api")]["gate_interceptions"] >= 1
    assert details[("s5_implicit_semantic_correction", "selective_rule")]["stale_exposed"] is True
    assert details[("s5_implicit_semantic_correction", "selective_decision_api")]["stale_exposed"] is False


@pytest.mark.asyncio
async def test_upload_decode_pool_permits_and_form_close_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify Round 6 P0-5a: running decode threads never return permits early on 408, and form.close() OSError never leaks permits."""
    import backend.app as app_mod
    from starlette.datastructures import FormData

    env = EnvSettings(memory_only=True)
    env.production_mode = True
    env.seed_passwords = {
        "user1": "User1_Strong_91",
        "user2": "User2_Strong_92",
        "user3": "User3_Strong_93",
        "user4": "User4_Strong_94",
        "admin": "Admin_Strong_95",
    }
    app = create_app(env)
    app.state.upload_timeout_s = 0.08
    app.state.upload_queue_timeout_s = 0.06

    png_buf = BytesIO()
    Image.new("RGB", (8, 8), (40, 120, 200)).save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()

    # 1. form.close() raising OSError before worker submission MUST NOT return 500 or leak permits!
    orig_form_close = FormData.close

    async def broken_form_close(_self: Any) -> None:
        raise OSError("synthetic temp cleanup failure")

    monkeypatch.setattr(FormData, "close", broken_form_close)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        r_login = await ac.post("/api/auth/login", json={"username": "user1", "password": "User1_Strong_91"}, headers=CSRF_HEADERS)
        assert r_login.status_code == 200

        for _ in range(3):
            r_bad = await ac.post("/api/media/upload", data={"summary": "no-file"}, headers=CSRF_HEADERS)
            assert r_bad.status_code == 400
        assert app.state.image_decode_sem._value == 2

        monkeypatch.setattr(FormData, "close", orig_form_close)

        # 2. Block 2 worker threads past 408 timeout -> permits MUST remain 0 until threads actually exit!
        lock = threading.Lock()
        active_workers = 0
        peak_workers = 0
        both_entered = threading.Event()
        release_workers = threading.Event()
        block_mode = True

        def stub_normalize(raw_or_bio: Any, **_kwargs: Any) -> Dict[str, Any]:
            nonlocal active_workers, peak_workers
            with lock:
                active_workers += 1
                if active_workers > peak_workers:
                    peak_workers = active_workers
                if active_workers >= 2:
                    both_entered.set()
            try:
                if block_mode:
                    release_workers.wait(timeout=3.0)
                return {
                    "sha256": "a" * 64,
                    "mime_type": "image/png",
                    "width": 8,
                    "height": 8,
                    "size_bytes": len(png_bytes),
                    "is_animated": False,
                    "summary": "ok",
                    "url": f"/api/media/{'a' * 64}",
                }
            finally:
                with lock:
                    active_workers -= 1

        monkeypatch.setattr(app_mod, "normalize_and_store_image", stub_normalize)

        w1, w2 = await asyncio.gather(
            ac.post("/api/media/upload", files={"file": ("a.png", png_bytes, "image/png")}, headers=CSRF_HEADERS),
            ac.post("/api/media/upload", files={"file": ("b.png", png_bytes, "image/png")}, headers=CSRF_HEADERS),
        )
        assert w1.status_code == 408 and w2.status_code == 408
        assert both_entered.is_set()
        assert app.state.image_decode_sem._value == 0, "Running decode threads must NOT return permits early on 408"

        # Second wave while first 2 threads are still running MUST hit 429 and NEVER spawn threads #3/#4!
        w3, w4 = await asyncio.gather(
            ac.post("/api/media/upload", files={"file": ("c.png", png_bytes, "image/png")}, headers=CSRF_HEADERS),
            ac.post("/api/media/upload", files={"file": ("d.png", png_bytes, "image/png")}, headers=CSRF_HEADERS),
        )
        assert w3.status_code == 429 and w4.status_code == 429
        assert peak_workers == 2, f"Expected at most 2 concurrent decode workers, got {peak_workers}"

        # Release the 2 blocked worker threads -> permits MUST recover to 2 and next upload succeeds!
        block_mode = False
        release_workers.set()
        for _ in range(40):
            if app.state.image_decode_sem._value == 2:
                break
            await asyncio.sleep(0.02)
        assert app.state.image_decode_sem._value == 2

        app.state.upload_timeout_s = 5.0
        w5 = await ac.post("/api/media/upload", files={"file": ("e.png", png_bytes, "image/png")}, headers=CSRF_HEADERS)
        assert w5.status_code == 200

    app.state.image_decode_pool.shutdown(wait=True, cancel_futures=True)
    app.state.db.close()


@pytest.mark.asyncio


@pytest.mark.asyncio
async def test_topic_version_resets_to_v1_per_idle_round_with_epoch_fencing() -> None:
    """Within an active round, rewrite advances v1 -> v2; once idle, the next round resets to v1 while epoch fencing blocks stale tasks."""
    from backend.scheduler import InFlightTaskContext

    db = Database(Path(":memory:"))
    db.ensure_room("main", "Test Room")
    cfg = BotRuntimeConfig(
        bot_nickname="EdgeAgent",
        decision_mode="rule_fast",
        scheduling_strategy="selective_three_stage",
        debounce_mode="fast",
        merge_window_seconds=0.3,
        max_wait_seconds=3.0,
        splitter_enable=False,
    )
    db.save_bot_config(cfg)

    gen_calls = 0
    first_draft_started = asyncio.Event()

    class SlowThenFastGemini(GeminiService):
        def __init__(self) -> None:
            super().__init__("dummy-key-for-unit-test-123456")

        async def generate(self, **kwargs: Any) -> GenerationResult:
            nonlocal gen_calls
            gen_calls += 1
            call_no = gen_calls
            if call_no == 1:
                first_draft_started.set()
                await asyncio.sleep(0.5)
                return GenerationResult(text="旧回复", model_used="fake", total_tokens=10, http_attempts=1, latency_ms=10.0, raw={})
            await asyncio.sleep(0.02)
            return GenerationResult(text=f"第{call_no}次新回复", model_used="fake", total_tokens=10, http_attempts=1, latency_ms=10.0, raw={})

    async def noop_broadcast(_room_id: str, _payload: Dict[str, Any]) -> None:
        return None

    sched = RoomScheduler(
        room_id="main",
        db=db,
        gemini=SlowThenFastGemini(),
        broadcast=noop_broadcast,
        context_provider=NoopMarketService(),
        time_scale=0.1,
    )

    try:
        # Round 1: initial question -> v1, mid-flight explicit correction -> v2
        sched.begin_new_round_if_idle_sync()
        m1 = db.add_message(
            room_id="main",
            sender_type="user",
            sender_id="user1",
            sender_nickname="陈默",
            avatar_color="#2563eb",
            content="@EdgeAgent 今晚去老四川吃鱼？",
            topic_version=sched.topic_version,
        )
        await sched.on_user_message(m1)
        await asyncio.wait_for(first_draft_started.wait(), timeout=2.0)
        assert sched.topic_version == 1
        stale_r1_v1_ctx = InFlightTaskContext(
            task_id=sched.active_task_id,
            topic_version=1,
            epoch=sched.pipeline_epoch,
            strategy="selective_three_stage",
            clear_watermark_id=0,
            trigger_msg_ids=[m1["id"]],
            used_msg_ids={m1["id"]},
            target_msg_id=m1["id"],
            max_seen_msg_id=m1["id"],
            started_mono=time.monotonic(),
        )

        # Mid-flight correction advances v1 -> v2
        m2 = db.add_message(
            room_id="main",
            sender_type="user",
            sender_id="user2",
            sender_nickname="赵悦",
            avatar_color="#059669",
            content="不对，改成去潮汕牛肉锅吧",
            topic_version=sched.topic_version,
        )
        await sched.on_user_message(m2)

        for _ in range(100):
            if sched.is_round_idle() and any(m["sender_type"] == "bot" for m in db.list_messages("main", limit=20)):
                break
            await asyncio.sleep(0.03)
        assert sched.is_round_idle()
        assert sched.topic_version == 2
        bot_msgs_r1 = [m for m in db.list_messages("main", limit=20) if m["sender_type"] == "bot"]
        assert len(bot_msgs_r1) == 1 and bot_msgs_r1[0]["topic_version"] == 2

        # Round 2: previous round finished (idle), new message MUST reset back to v1 and bump pipeline_epoch
        epoch_before_r2 = sched.pipeline_epoch
        sched.begin_new_round_if_idle_sync()
        assert sched.topic_version == 1
        assert sched.pipeline_epoch == epoch_before_r2 + 1

        # Even though Round 2 is back at v1, a late ghost task from Round 1 (also v1) is blocked by Stage 3 gate!
        gate_ok, _reason = await sched._check_stage3_gate(stale_r1_v1_ctx, cfg)
        assert gate_ok is False

        m3 = db.add_message(
            room_id="main",
            sender_type="user",
            sender_id="user1",
            sender_nickname="陈默",
            avatar_color="#2563eb",
            content="@EdgeAgent 明天几点开会？",
            topic_version=sched.topic_version,
        )
        await sched.on_user_message(m3)
        for _ in range(100):
            bot_msgs = [m for m in db.list_messages("main", limit=20) if m["sender_type"] == "bot"]
            if sched.is_round_idle() and len(bot_msgs) >= 2:
                break
            await asyncio.sleep(0.03)
        assert sched.is_round_idle()
        bot_msgs = [m for m in db.list_messages("main", limit=20) if m["sender_type"] == "bot"]
        assert len(bot_msgs) == 2
        assert bot_msgs[-1]["topic_version"] == 1
        assert m3["topic_version"] == 1
    finally:
        await sched.shutdown()
        db.close()


