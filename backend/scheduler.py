"""CHI 2025 Inner Thoughts + Adaptive Debouncer + Three-Stage In-Flight Selective Scheduler."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Deque, Dict, List, Optional, Sequence, Set, Tuple
import asyncio
import json
import random
import re
import time
import uuid

from .config import BotRuntimeConfig
from .db import Database
from .gemini_service import GeminiService, sanitize_upstream_error
from .media_utils import ContextProvider, load_inline_image_for_gemini
from .postprocess import compute_group_quote_decision, split_reply_text


BroadcastCallback = Callable[[str, Dict[str, Any]], Awaitable[None]]

DEBOUNCE_PROFILES: Dict[str, Tuple[float, float]] = {
    "off": (0.05, 0.05),
    "fast": (0.9, 0.6),
    "natural": (1.8, 1.1),
    "steady": (3.0, 1.8),
}

EXPLICIT_MUTATION_RE = re.compile(
    r"(?:不对|打错|说错|看错|改到|改成|改去|改[一二三四五六七八九十\d]|换成|还是改|算了|取消|不用了|不是这个|更正|撤回|别去)"
)
PURE_ACK_RE = re.compile(r"^(?:哈哈+|6+|牛+|好家伙|确实|收到|ok|OK|嗯+|噢+|哦+|\?+|？+|草)$")


def has_exact_mention_handle(text: str, handle: str) -> bool:
    if not text or not handle:
        return False
    return bool(re.search(rf"(?:^|(?<=[\s，,。！？!?：:]))@{re.escape(handle)}(?=$|\s|[，,。！？!?：:])", text))


def rule_fast_stage2_classify(new_text: str, *, at_other: bool = False) -> Tuple[str, float, str]:
    """Rule-based baseline classifier (for Slide 10 comparison against gemini-decision-1)."""
    t = (new_text or "").strip()
    if not t or PURE_ACK_RE.match(t) or at_other:
        return "keep", 0.12, "规则快筛：短附和或指向他人，保持原生成"
    if any(w in t for w in ("不用回了", "已经查到了", "我发出来了", "解决了")):
        return "abort", 0.88, "规则快筛：命中已解答关键词，终止回复"
    if EXPLICIT_MUTATION_RE.search(t):
        return "rewrite", 0.90, "规则快筛：命中显式更正词，作废重写"
    if t.endswith(("，", "...", "…", "就是说", "还有")):
        return "wait_merge", 0.72, "规则快筛：句尾未完，等待合并"
    return "keep", 0.20, "规则快筛：未见显式更正词，放行（可能漏判隐含更正）"


@dataclass
class Stage2SharedBudget:
    """Process-wide Stage 2 concurrency & queue cap shared across ALL rooms on 1.9 GiB host."""

    sem: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(4))
    queued: int = 0
    max_queued: int = 12


@dataclass
class InFlightTaskContext:
    task_id: str
    topic_version: int
    epoch: int
    strategy: str
    clear_watermark_id: int
    trigger_msg_ids: List[int]
    used_msg_ids: Set[int]
    target_msg_id: Optional[int]
    max_seen_msg_id: int
    started_mono: float
    draft_summary: str = ""
    tokio_task: Optional[asyncio.Task[None]] = None
    pending_judgments: int = 0
    judgments_settled: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self) -> None:
        self.judgments_settled.set()


@dataclass
class RoomScheduler:
    """Manages debounce, Stage 1 Inner Thoughts, Stage 2 In-Flight Scheduling (with synchronous barrier), and Stage 3 Memory Gate."""

    room_id: str
    db: Database
    gemini: Any
    broadcast: BroadcastCallback
    context_provider: Optional[ContextProvider] = None
    data_dir: Optional[Path] = None
    time_scale: float = 1.0

    topic_version: int = 1
    pipeline_epoch: int = 1
    active_task_id: str = ""
    phase: str = "idle"
    in_flight: Optional[InFlightTaskContext] = None
    pending_messages: List[Dict[str, Any]] = field(default_factory=list)
    debounce_deadline_mono: Optional[float] = None
    batch_started_mono: Optional[float] = None
    merge_started_mono: Optional[float] = None
    last_registered_user_msg_id: int = 0
    thought_reservoir: Deque[Dict[str, Any]] = field(default_factory=lambda: deque(maxlen=15))
    recent_bot_timestamps: Deque[float] = field(default_factory=lambda: deque(maxlen=20))

    _closed: bool = False
    _pending_cap_trace: Optional[Dict[str, Any]] = None
    _timer_task: Optional[asyncio.Task[None]] = None
    _stage1_task: Optional[asyncio.Task[None]] = None
    _bg_tasks: Set[asyncio.Task[Any]] = field(default_factory=set)
    stage2_budget: Stage2SharedBudget = field(default_factory=Stage2SharedBudget)

    def _track_bg(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        t = asyncio.create_task(coro)
        self._bg_tasks.add(t)
        t.add_done_callback(self._bg_tasks.discard)
        return t

    def is_round_idle(self) -> bool:
        """True when the previous conversation round has completely settled with no active or pending pipeline."""
        return (
            self.phase == "idle"
            and self.in_flight is None
            and not self.active_task_id
            and (self._stage1_task is None or self._stage1_task.done())
            and (self._timer_task is None or self._timer_task.done())
            and not self.pending_messages
            and self.merge_started_mono is None
        )

    def begin_new_round_if_idle_sync(self) -> bool:
        """Reset topic_version to v1 when a new round begins from idle, advancing pipeline_epoch for strict fencing."""
        if self._closed or not self.is_round_idle():
            return False
        if self.topic_version != 1:
            self.pipeline_epoch += 1
            self.topic_version = 1
        return True

    async def shutdown(self) -> None:
        """Mark scheduler closed BEFORE cancelling tasks so finally blocks never spawn new timers."""
        self._closed = True
        self.pipeline_epoch += 1
        self.topic_version += 1
        self.active_task_id = ""
        cur_in_flight = self.in_flight
        self.in_flight = None
        if cur_in_flight is not None:
            cur_in_flight.pending_judgments = 0
            cur_in_flight.judgments_settled.set()

        self.pending_messages.clear()
        self.debounce_deadline_mono = None
        self.batch_started_mono = None
        self.merge_started_mono = None
        self.phase = "idle"

        tasks_to_cancel: List[asyncio.Task[Any]] = []
        for t in (self._timer_task, self._stage1_task, cur_in_flight.tokio_task if cur_in_flight else None, *list(self._bg_tasks)):
            if t is not None and not t.done():
                t.cancel()
                tasks_to_cancel.append(t)
        self._timer_task = None
        self._stage1_task = None
        if tasks_to_cancel:
            await asyncio.gather(*tasks_to_cancel, return_exceptions=True)
        self._bg_tasks.clear()

    def get_live_state(self) -> Dict[str, Any]:
        now_m = time.monotonic()
        rem = max(0.0, (self.debounce_deadline_mono - now_m)) if self.debounce_deadline_mono else 0.0
        return {
            "room_id": self.room_id,
            "phase": self.phase,
            "topic_version": self.topic_version,
            "active_task_id": self.active_task_id,
            "pending_count": len(self.pending_messages),
            "window_remaining_s": round(rem, 2),
            "in_merge_window": self.merge_started_mono is not None,
            "in_flight_summary": self.in_flight.draft_summary if self.in_flight else "",
            "reservoir": list(self.thought_reservoir)[:6],
        }

    async def _emit_state(self) -> None:
        if self._closed:
            return
        await self.broadcast(self.room_id, {"type": "scheduler_state", "state": self.get_live_state()})

    async def _record_trace(
        self,
        *,
        stage: str,
        action: str,
        summary: str,
        latency_ms: Optional[float] = None,
        topic_version: Optional[int] = None,
        task_id: str = "",
        detail: Optional[Dict[str, Any]] = None,
    ) -> None:
        if self._closed:
            return
        trace = self.db.add_trace(
            room_id=self.room_id,
            stage=stage,
            action=action,
            summary=summary,
            latency_ms=latency_ms,
            topic_version=self.topic_version if topic_version is None else topic_version,
            task_id=task_id or self.active_task_id,
            detail=detail,
        )
        await self.broadcast(self.room_id, {"type": "trace", "trace": trace})

    @staticmethod
    def _is_at_bot(msg: Dict[str, Any], cfg: BotRuntimeConfig) -> bool:
        for m in msg.get("mentions") or []:
            if m.get("is_bot") or m.get("username") == cfg.bot_username:
                return True
        qp = msg.get("quote_preview") or {}
        if not qp.get("recalled") and (qp.get("sender_type") == "bot" or qp.get("sender_id") == cfg.bot_username):
            return True
        txt = msg.get("content") or ""
        for handle in (cfg.bot_nickname, cfg.bot_username):
            if has_exact_mention_handle(txt, handle):
                return True
        return False

    @staticmethod
    def _is_at_other(msg: Dict[str, Any], cfg: BotRuntimeConfig) -> bool:
        if RoomScheduler._is_at_bot(msg, cfg):
            return False
        for m in msg.get("mentions") or []:
            if m.get("username") and m.get("username") != cfg.bot_username and not m.get("is_bot"):
                return True
        qp = msg.get("quote_preview") or {}
        if not qp.get("recalled") and qp.get("sender_type") == "user" and qp.get("sender_id") != msg.get("sender_id"):
            return True
        return False

    def _invalidate_active_pipeline(self, *, clear_pending: bool = False, bump_epoch: bool = False) -> Optional[str]:
        """Synchronously advance topic_version (and optionally pipeline_epoch) and cancel active tasks."""
        if bump_epoch:
            self.pipeline_epoch += 1
        self.topic_version += 1
        old_tid = self.active_task_id
        self.active_task_id = ""
        if self.in_flight is not None:
            old_ctx = self.in_flight
            self.in_flight = None
            if old_ctx.tokio_task and not old_ctx.tokio_task.done():
                old_ctx.tokio_task.cancel()
            old_ctx.pending_judgments = 0
            old_ctx.judgments_settled.set()
        if self._stage1_task and not self._stage1_task.done():
            self._stage1_task.cancel()
        self._stage1_task = None
        if clear_pending:
            self.pending_messages.clear()
            self.debounce_deadline_mono = None
            self.batch_started_mono = None
            self.merge_started_mono = None
            if self._timer_task and not self._timer_task.done():
                self._timer_task.cancel()
            self._timer_task = None
            self.phase = "idle"
        return old_tid

    # ---------- Synchronous Mutation Hooks (Zero-Await Gap Before Broadcast) ----------
    def invalidate_for_strategy_change_sync(self) -> Optional[str]:
        """Invalidate active pipeline across strategy/mode switches AND re-arm debounce timer if messages are waiting."""
        old_tid = self._invalidate_active_pipeline(clear_pending=False, bump_epoch=True)
        if self._timer_task and not self._timer_task.done():
            self._timer_task.cancel()
        self._timer_task = None
        if self.pending_messages and not self._closed and self.db.is_room_bot_enabled(self.room_id):
            self._schedule_existing_pending(self.db.get_bot_config())
        else:
            self.phase = "idle"
        return old_tid

    def invalidate_for_bot_toggle_sync(self, enabled: bool) -> None:
        if not enabled:
            self._invalidate_active_pipeline(clear_pending=True, bump_epoch=True)

    async def on_bot_toggled(self, enabled: bool) -> None:
        self.invalidate_for_bot_toggle_sync(enabled)
        if not enabled:
            await self.broadcast(self.room_id, {"type": "bot_typing", "typing": False, "task_id": ""})
        await self._emit_state()

    def invalidate_for_clear_sync(self) -> None:
        self._invalidate_active_pipeline(clear_pending=True, bump_epoch=True)

    async def on_context_cleared(self) -> None:
        self.invalidate_for_clear_sync()
        await self.broadcast(self.room_id, {"type": "bot_typing", "typing": False, "task_id": ""})
        await self._emit_state()

    def invalidate_for_recall_sync(self, recalled_msg: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
        """Synchronously remove recalled message from queue and invalidate dependent tasks BEFORE WS broadcast."""
        rid = int(recalled_msg["id"])
        before_len = len(self.pending_messages)
        self.pending_messages = [m for m in self.pending_messages if int(m["id"]) != rid]

        in_flight_dep = bool(
            self.in_flight
            and (
                rid in self.in_flight.trigger_msg_ids
                or rid in self.in_flight.used_msg_ids
                or rid == (self.in_flight.target_msg_id or -1)
            )
        )
        stage1_running = bool(self._stage1_task and not self._stage1_task.done())

        if in_flight_dep or stage1_running:
            old_tid = self._invalidate_active_pipeline(clear_pending=False, bump_epoch=not bool(self.pending_messages))
            if self.pending_messages and not self._closed:
                self._schedule_existing_pending(self.db.get_bot_config())
            else:
                self.phase = "idle"
            return True, old_tid

        if before_len != len(self.pending_messages) and not self.pending_messages:
            if self._timer_task and not self._timer_task.done():
                self._timer_task.cancel()
            self._timer_task = None
            self.debounce_deadline_mono = None
            self.batch_started_mono = None
            self.merge_started_mono = None
            self.phase = "idle"
        return False, None

    async def on_message_recalled(self, recalled_msg: Dict[str, Any], *, pre_invalidated: Optional[Tuple[bool, Optional[str]]] = None) -> None:
        aborted, old_tid = pre_invalidated if pre_invalidated is not None else self.invalidate_for_recall_sync(recalled_msg)
        rid = int(recalled_msg["id"])
        if aborted:
            await self.broadcast(self.room_id, {"type": "bot_typing", "typing": False, "task_id": old_tid or ""})
            recall_detail = {
                "recalled_msg_id": rid,
                "new_sender": recalled_msg.get("sender_nickname", ""),
                "new_msg_text": f"[撤回消息 #{rid}]",
            }
            await self._record_trace(
                stage="stage2_in_flight",
                action="abort_on_recall",
                summary=f"依赖消息 #{rid} 被撤回，推进版本至 v{self.topic_version} 并终止当前处理链路",
                task_id=old_tid or "",
                detail=recall_detail,
            )
            if old_tid:
                await self._record_trace(
                    stage="llm_generation",
                    action="draft_cancelled",
                    summary=f"因引用/触发消息 #{rid} 撤回，取消在途草稿 ({old_tid})",
                    topic_version=max(1, self.topic_version - 1),
                    task_id=old_tid,
                    detail={"cancelled_by": "abort_on_recall", **recall_detail},
                )
        await self._emit_state()

    def ingest_user_message_sync(self, msg: Dict[str, Any]) -> None:
        """Synchronously register incoming user message and arm Stage 2 barrier BEFORE any await/broadcast."""
        if self._closed:
            return
        mid = int(msg["id"])
        self.last_registered_user_msg_id = max(self.last_registered_user_msg_id, mid)
        if not self.db.is_room_bot_enabled(self.room_id):
            return

        self.begin_new_round_if_idle_sync()
        cfg = self.db.get_bot_config()

        # 1. Formal reply in flight -> use ctx's immutable strategy snapshot and arm Stage 2 barrier immediately!
        if self.in_flight is not None and self.in_flight.tokio_task is not None and not self.in_flight.tokio_task.done():
            arrival_mono = time.monotonic()
            ctx = self.in_flight
            ctx.max_seen_msg_id = max(ctx.max_seen_msg_id, mid)
            if ctx.strategy == "selective_three_stage":
                ctx.pending_judgments += 1
                ctx.judgments_settled.clear()
            self._track_bg(self._handle_in_flight_arrival(msg, cfg, ctx, self.pipeline_epoch, arrival_mono=arrival_mono))
            return

        # 2. Stage 1 currently evaluating -> queue synchronously; Stage 1 exit picks it up deterministically
        if self._stage1_task is not None and not self._stage1_task.done():
            if all(int(x["id"]) != mid for x in self.pending_messages):
                self.pending_messages.append(msg)
            return

        # 3. Route to merge window or pre-generation debounce synchronously
        is_merge = self.merge_started_mono is not None or self.phase == "merging"
        self._enqueue_debounce_sync(msg, cfg, is_merge=is_merge)

    async def after_message_broadcast(self, msg: Dict[str, Any]) -> None:
        """Post-broadcast bookkeeping, cap-stop trace flushing, and scheduler state push."""
        if self._closed or not self.db.is_room_bot_enabled(self.room_id):
            return

        if self._pending_cap_trace is not None:
            cap_info = self._pending_cap_trace
            self._pending_cap_trace = None
            await self._record_trace(
                stage="stage2_in_flight",
                action="merge_cap_stop",
                summary=cap_info["summary"],
                detail=cap_info["detail"],
            )
        await self._emit_state()

    async def on_user_message(self, msg: Dict[str, Any]) -> None:
        self.ingest_user_message_sync(msg)
        await self.after_message_broadcast(msg)

    def _schedule_existing_pending(self, cfg: BotRuntimeConfig) -> None:
        """Ensure an active timer owns non-empty pending_messages while respecting merge/max_wait bounds."""
        if self._closed or not self.pending_messages or not self.db.is_room_bot_enabled(self.room_id):
            if not self.pending_messages:
                self.phase = "idle"
            return

        now_m = time.monotonic()
        scale = self.time_scale
        eff_merge_w = cfg.merge_window_seconds * scale
        eff_max_w = cfg.max_wait_seconds * scale

        if self.merge_started_mono is not None:
            elapsed = now_m - self.merge_started_mono
            if elapsed >= eff_max_w:
                self.pipeline_epoch += 1
                self.pending_messages.clear()
                self.merge_started_mono = None
                self.batch_started_mono = None
                self.debounce_deadline_mono = None
                self.phase = "idle"
                return
            self.debounce_deadline_mono = min(now_m + eff_merge_w, self.merge_started_mono + eff_max_w)
            self.phase = "merging"
        else:
            init_wait, _ = DEBOUNCE_PROFILES.get(cfg.debounce_mode, DEBOUNCE_PROFILES["fast"])
            wait_s = init_wait * scale
            if any(self._is_at_bot(m, cfg) for m in self.pending_messages):
                wait_s = min(wait_s, 0.65 * scale)
            if self.batch_started_mono is None:
                self.batch_started_mono = now_m
            self.debounce_deadline_mono = min(now_m + wait_s, self.batch_started_mono + eff_max_w)
            self.phase = "debouncing"

        if self._timer_task is None or self._timer_task.done():
            self._timer_task = self._track_bg(self._debounce_timer_loop(self.pipeline_epoch))

    def _enqueue_debounce_sync(
        self,
        msg: Dict[str, Any],
        cfg: BotRuntimeConfig,
        *,
        is_merge: bool,
        arrival_mono: Optional[float] = None,
    ) -> None:
        if self._closed:
            return
        now_m = time.monotonic()
        event_m = min(now_m, arrival_mono) if arrival_mono is not None else now_m
        scale = self.time_scale
        eff_merge_w = cfg.merge_window_seconds * scale
        eff_max_w = cfg.max_wait_seconds * scale
        init_wait, followup_wait = DEBOUNCE_PROFILES.get(cfg.debounce_mode, DEBOUNCE_PROFILES["fast"])
        init_wait *= scale
        followup_wait *= scale

        mid = int(msg["id"])
        if all(int(x["id"]) != mid for x in self.pending_messages):
            self.pending_messages.append(msg)

        media = msg.get("media") or []
        is_bare_image = bool(media) and not (msg.get("content") or "").strip()
        at_bot = self._is_at_bot(msg, cfg)

        if is_merge:
            is_first_merge = self.merge_started_mono is None
            if is_first_merge:
                self.merge_started_mono = event_m
            elapsed_merge = now_m - self.merge_started_mono
            if not is_first_merge and (elapsed_merge >= eff_max_w or elapsed_merge + eff_merge_w > eff_max_w):
                self.pipeline_epoch += 1
                self.pending_messages.clear()
                self.merge_started_mono = None
                self.batch_started_mono = None
                self.debounce_deadline_mono = None
                self.phase = "idle"
                if self._timer_task and not self._timer_task.done():
                    self._timer_task.cancel()
                self._timer_task = None
                self._pending_cap_trace = {
                    "summary": f"连续变动累计等待超上限 ({cfg.max_wait_seconds}s)，本轮止损静默退出",
                    "detail": {"elapsed_s": round(elapsed_merge / scale, 2), "max_wait_s": cfg.max_wait_seconds},
                }
                return

            cap_mono = self.merge_started_mono + eff_max_w
            self.debounce_deadline_mono = min(now_m + eff_merge_w, cap_mono)
            self.phase = "merging"
        else:
            if self.batch_started_mono is None:
                self.batch_started_mono = now_m
                wait_s = max(init_wait, 2.5 * scale) if is_bare_image else init_wait
            else:
                wait_s = followup_wait
            if at_bot:
                wait_s = min(wait_s, 0.65 * scale)
            cap_mono = self.batch_started_mono + eff_max_w
            self.debounce_deadline_mono = min(now_m + wait_s, cap_mono)
            self.phase = "debouncing"

        if self._timer_task is None or self._timer_task.done():
            self._timer_task = self._track_bg(self._debounce_timer_loop(self.pipeline_epoch))

    async def _debounce_timer_loop(self, timer_epoch: int) -> None:
        my_task = asyncio.current_task()
        try:
            while not self._closed and self.pipeline_epoch == timer_epoch and self.debounce_deadline_mono is not None:
                now_m = time.monotonic()
                sleep_for = self.debounce_deadline_mono - now_m
                if sleep_for <= 0.01:
                    break
                await asyncio.sleep(min(sleep_for, 0.2))

            if self._closed or self.pipeline_epoch != timer_epoch:
                return

            batch = list(self.pending_messages)
            was_merge = self.merge_started_mono is not None
            self.pending_messages.clear()
            self.debounce_deadline_mono = None
            self.batch_started_mono = None
            self.merge_started_mono = None
            if self._timer_task is my_task:
                self._timer_task = None
            if batch and self.db.is_room_bot_enabled(self.room_id):
                self._stage1_task = self._track_bg(
                    self._run_stage1_and_launch(batch, from_merge=was_merge, stage1_epoch=timer_epoch)
                )
            else:
                self.phase = "idle"
                await self._emit_state()
        except asyncio.CancelledError:
            return
        finally:
            if self._timer_task is my_task:
                self._timer_task = None

    # ---------- Stage 1: Pre-Generation (Turn-Taking + 4D Inner Thoughts Motivation) ----------
    async def _run_stage1_and_launch(self, batch: List[Dict[str, Any]], *, from_merge: bool, stage1_epoch: int) -> None:
        my_task = asyncio.current_task()
        cfg = self.db.get_bot_config()
        start_ver = self.topic_version
        clear_id_before = self.db.get_latest_clear_id(self.room_id)
        launched_draft = False
        try:
            self.phase = "stage1_evaluating"
            await self._emit_state()

            fresh_batch: List[Dict[str, Any]] = []
            for m in batch:
                if int(m["id"]) <= clear_id_before:
                    continue
                db_m = self.db.get_message(int(m["id"]))
                if db_m and not db_m.get("recalled"):
                    fresh_batch.append(db_m)
            batch = fresh_batch
            if not batch:
                return

            any_at_bot = any(self._is_at_bot(m, cfg) for m in batch)
            any_at_other = (not any_at_bot) and any(self._is_at_other(m, cfg) for m in batch)
            trig_anchor = {
                "trigger_msg_id": int(batch[-1]["id"]),
                "trigger_sender": batch[-1]["sender_nickname"],
                "trigger_text": (batch[-1].get("content") or "[图片/表情]")[:120],
            }

            if not cfg.enable_proactive_thoughts and not any_at_bot and not from_merge:
                await self._record_trace(
                    stage="stage1_pre_gen",
                    action="silence",
                    summary="主动思考开关已关闭且未被点名/引用 -> 保持安静",
                    latency_ms=0.0,
                    detail=trig_anchor,
                )
                return

            history = [m for m in self.db.list_messages(self.room_id, limit=24, after_clear_only=True) if not m.get("recalled")]

            if from_merge or cfg.decision_mode == "rule_fast":
                turn_mode = "allocated_bot" if (any_at_bot or from_merge) else ("allocated_other" if any_at_other else "open_floor")
                scores = {"relevance": 0.85, "info_gap": 0.80, "urgency": 0.80, "balance": 0.82}
                overall = 0.82 if (any_at_bot or from_merge) else (0.35 if any_at_other else 0.62)
                should_speak = True if (any_at_bot or from_merge) else (overall >= cfg.open_floor_threshold and not any_at_other)
                lat_ms = 1.5
                stage1_detail: Dict[str, Any] = {
                    "mode": "merge_fast_pass" if from_merge else "rule_fast",
                    "turn_allocation": turn_mode,
                    "scores": scores,
                    "overall_score": overall,
                    "should_speak": should_speak,
                    **trig_anchor,
                }
            else:
                transcript_text = self._format_transcript(history[-16:], cfg)
                now = time.time()
                recent_bot_cnt = sum(1 for ts in self.recent_bot_timestamps if now - ts <= 180.0)
                room_name = next((r.get("name") for r in self.db.list_rooms() if r.get("id") == self.room_id), None) or "研学小组 · 异步群聊观测台"
                role_hint = "课程研学群聊助手，聚焦日程协调、实验讨论与日常交流"
                shared_input = (
                    f"群聊名称：{room_name}\n"
                    f"AI群友昵称：{cfg.bot_nickname}（{role_hint}，最近3分钟已发言 {recent_bot_cnt} 次）\n"
                    f"最近群聊记录：\n{transcript_text}\n\n"
                    f"本批最新消息共 {len(batch)} 条，最后一条来自 {batch[-1]['sender_nickname']}：{batch[-1]['content'] or '[图片/表情]'}"
                )
                inline_imgs = self._collect_images_prioritizing_trigger(batch, history[-4:], cfg)
                questions: Dict[str, Dict[str, Any]] = {
                    "turn_allocation": {
                        "type": "choice",
                        "instructions": f"判断当前群聊话轮归属（AI昵称为“{cfg.bot_nickname}”）：",
                        "criteria": {
                            "allocated_bot": f"明确@点名、引用回复或直接向“{cfg.bot_nickname}”提问对话。",
                            "allocated_other": "明确@其他真人成员，或明显是另外两人之间的私人一问一答。",
                            "open_floor": "未指定特定对象的开放群聊发言、感慨、吐槽或抛出的公共话题。",
                        },
                    },
                    "relevance": {
                        "type": "score",
                        "instructions": f"相关性：此刻“{cfg.bot_nickname}”针对当前话题是否有自然贴切的接话切入点？",
                        "criteria": [
                            "完全无关或纯刷屏符号，没有接话点",
                            "勉强相关，只能硬回一句客套话",
                            "自然相关，可以顺畅接上群友的话茬",
                            "高度切题，属于可直接回应或展开讨论的核心话题",
                        ],
                    },
                    "info_gap": {
                        "type": "score",
                        "instructions": "信息缺口：接入回复能否补上新信息（如客观事实核对、日程建议、实验结论或关键提醒）？",
                        "criteria": [
                            "毫无增量，别人已经说完或纯重复",
                            "仅有轻微附和价值",
                            "能提供有用的观点、共情吐槽或协调回应",
                            "存在明显信息缺口（如群友询问信息/征求主意/点名求证），急需补充",
                        ],
                    },
                    "urgency": {
                        "type": "score",
                        "instructions": "紧迫性：是否适合趁这一秒开口，而不是等群友把话说完？",
                        "criteria": [
                            "群友话才说一半或正在刷屏，完全不该插嘴",
                            "不着急，不回也毫无影响",
                            "时机正常，话轮已自然停顿可接话",
                            "群友正在等回应或及时接话效果最好",
                        ],
                    },
                    "balance": {
                        "type": "score",
                        "instructions": f"参与平衡：结合最近3分钟AI已发言 {recent_bot_cnt} 次，现在开口是否克制自然、不抢戏？",
                        "criteria": [
                            "近期插话过密且无人理睬，再说显得很吵",
                            "稍微偏密，除非被点名否则最好潜水",
                            "发言节奏正常，插一句很自然",
                            "近期很安静或正被群友互动呼唤，非常合适开口",
                        ],
                    },
                }
                try:
                    dec = await self.gemini.decide(
                        shared_text=shared_input,
                        questions=questions,
                        inline_images=inline_imgs,
                        model=cfg.decision_model,
                    )
                    ans = dec.answers
                    turn_mode = "allocated_bot" if any_at_bot else (
                        "allocated_other"
                        if any_at_other
                        else str((ans.get("turn_allocation") or {}).get("choice") or "open_floor")
                    )
                    scores = {
                        k: round(float((ans.get(k) or {}).get("score") or 0.0) / 3.0, 3)
                        for k in ("relevance", "info_gap", "urgency", "balance")
                    }
                    overall = round(
                        0.32 * scores["relevance"]
                        + 0.30 * scores["info_gap"]
                        + 0.20 * scores["urgency"]
                        + 0.18 * scores["balance"],
                        3,
                    )
                    if turn_mode == "allocated_bot":
                        should_speak = True
                        rule_note = "指定AI话轮 -> 直接选中发言"
                    elif turn_mode == "allocated_other":
                        should_speak = overall >= cfg.interject_threshold
                        rule_note = f"指定他人话轮 ({overall:.2f} vs 插话阈值 {cfg.interject_threshold:.2f})"
                    else:
                        if overall >= cfg.open_floor_threshold:
                            should_speak = True
                            rule_note = f"开放话轮达标 ({overall:.2f} >= {cfg.open_floor_threshold:.2f})"
                        elif random.random() < cfg.sys1_random_prob and scores["relevance"] >= 0.45:
                            should_speak = True
                            rule_note = f"开放话轮触发低概率简短 Sys1 搭腔 ({overall:.2f})"
                        else:
                            should_speak = False
                            rule_note = f"开放话轮低于表达阈值 ({overall:.2f} < {cfg.open_floor_threshold:.2f}) -> 潜水"
                    lat_ms = dec.latency_ms
                    stage1_detail = {
                        "turn_allocation": turn_mode,
                        "turn_probabilities": (ans.get("turn_allocation") or {}).get("probabilities"),
                        "scores": scores,
                        "overall_score": overall,
                        "should_speak": should_speak,
                        "rule_note": rule_note,
                        "input_tokens": dec.input_tokens,
                        **trig_anchor,
                    }
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    turn_mode = "allocated_bot" if any_at_bot else ("allocated_other" if any_at_other else "open_floor")
                    scores = {"relevance": 0.6, "info_gap": 0.6, "urgency": 0.6, "balance": 0.7}
                    overall = 0.62
                    should_speak = any_at_bot or (not any_at_other)
                    lat_ms = 0.0
                    stage1_detail = {
                        "fallback_error": sanitize_upstream_error(str(exc)),
                        "turn_allocation": turn_mode,
                        "should_speak": should_speak,
                        **trig_anchor,
                    }

            if (
                self._closed
                or self.pipeline_epoch != stage1_epoch
                or start_ver != self.topic_version
                or not self.db.is_room_bot_enabled(self.room_id)
                or self.db.get_latest_clear_id(self.room_id) != clear_id_before
            ):
                return

            self.thought_reservoir.appendleft(
                {
                    "ts": time.time(),
                    "trigger": (batch[-1].get("content") or "[图片/表情]")[:40],
                    "sender": batch[-1]["sender_nickname"],
                    "turn_mode": turn_mode,
                    "scores": scores,
                    "overall": overall,
                    "selected": should_speak,
                }
            )

            planned_task_id = f"task-{uuid.uuid4().hex[:8]}" if should_speak else ""
            await self._record_trace(
                stage="stage1_pre_gen",
                action="trigger_draft" if should_speak else "silence",
                summary=(
                    f"话轮={turn_mode} | 综合动机={overall:.2f} "
                    f"(相关{scores['relevance']:.2f}/缺口{scores['info_gap']:.2f}/紧迫{scores['urgency']:.2f}/平衡{scores['balance']:.2f}) "
                    f"-> {'启动异步起草' if should_speak else '保持安静'}"
                ),
                latency_ms=lat_ms,
                task_id=planned_task_id,
                detail=stage1_detail,
            )

            if not should_speak:
                return

            if self.pending_messages:
                extra: List[Dict[str, Any]] = []
                for m in self.pending_messages:
                    if int(m["id"]) <= clear_id_before:
                        continue
                    db_m = self.db.get_message(int(m["id"]))
                    if db_m and not db_m.get("recalled"):
                        extra.append(db_m)
                self.pending_messages.clear()
                batch.extend(extra)

            used_ids: Set[int] = set()
            for m in batch:
                used_ids.add(int(m["id"]))
                qp = m.get("quote_preview") or {}
                if m.get("quote_msg_id") and not qp.get("recalled"):
                    used_ids.add(int(m["quote_msg_id"]))

            max_batch_id = max(int(m["id"]) for m in batch)
            task_id = planned_task_id
            self.active_task_id = task_id
            ctx = InFlightTaskContext(
                task_id=task_id,
                topic_version=self.topic_version,
                epoch=stage1_epoch,
                strategy=cfg.scheduling_strategy,
                clear_watermark_id=clear_id_before,
                trigger_msg_ids=[int(m["id"]) for m in batch],
                used_msg_ids=used_ids,
                target_msg_id=int(batch[-1]["id"]),
                max_seen_msg_id=max(self.last_registered_user_msg_id, max_batch_id),
                started_mono=time.monotonic(),
                draft_summary=f"回应 {batch[-1]['sender_nickname']}：{(batch[-1].get('content') or '[图片]')[:36]}",
            )
            self.in_flight = ctx
            if self._stage1_task is my_task:
                self._stage1_task = None
            ctx.tokio_task = self._track_bg(self._execute_generation_and_gate(ctx, batch))
            launched_draft = True
            self.phase = "drafting"
            await self._emit_state()
        finally:
            if self._stage1_task is my_task:
                self._stage1_task = None
            if not launched_draft and not self._closed:
                if self.pending_messages and self.db.is_room_bot_enabled(self.room_id):
                    self._schedule_existing_pending(self.db.get_bot_config())
                elif self.in_flight is None and (self._timer_task is None or self._timer_task.done()):
                    self.phase = "idle"
                await self._emit_state()

    # ---------- Stage 2: In-Flight Parallel Selective Invalidation & Merge Window ----------
    async def _handle_in_flight_arrival(
        self,
        new_msg: Dict[str, Any],
        cfg: BotRuntimeConfig,
        ctx: InFlightTaskContext,
        arrival_epoch: int,
        *,
        arrival_mono: Optional[float] = None,
    ) -> None:
        strategy = ctx.strategy
        barrier_held = strategy == "selective_three_stage"
        try:
            if self._closed or self.pipeline_epoch != arrival_epoch:
                return

            new_anchor = {
                "trigger_msg_id": int(new_msg["id"]),
                "new_sender": new_msg.get("sender_nickname", ""),
                "new_msg_text": (new_msg.get("content") or "[图片/表情]")[:120],
                "in_flight_draft": ctx.draft_summary,
            }

            if strategy == "direct_send":
                if all(int(x["id"]) != int(new_msg["id"]) for x in self.pending_messages):
                    self.pending_messages.append(new_msg)
                await self._record_trace(
                    stage="stage2_in_flight",
                    action="direct_send_ignore",
                    summary=f"[直发基线] 生成途中收到 {new_msg['sender_nickname']} 新消息，不做在途判别，旧任务继续直发",
                    task_id=ctx.task_id,
                    detail=new_anchor,
                )
                return

            if strategy == "cancel_on_any":
                if self._closed or self.pipeline_epoch != arrival_epoch:
                    return
                if self.in_flight is not ctx:
                    if self.phase in {"merging", "debouncing"}:
                        self._enqueue_debounce_sync(new_msg, cfg, is_merge=True, arrival_mono=arrival_mono)
                        await self._emit_state()
                    return
                old_ver = self.topic_version
                self.topic_version += 1
                old_tid = ctx.task_id
                self.active_task_id = ""
                self.in_flight = None
                if ctx.tokio_task and not ctx.tokio_task.done():
                    ctx.tokio_task.cancel()
                self._enqueue_debounce_sync(new_msg, cfg, is_merge=True, arrival_mono=arrival_mono)
                await self._record_trace(
                    stage="stage2_in_flight",
                    action="blind_cancel",
                    summary=f"[遇新即作废基线] 收到新消息无差别作废 v{old_ver} ({old_tid}) -> v{self.topic_version} 重算",
                    task_id=old_tid,
                    detail={"invalidated_version": old_ver, "new_version": self.topic_version, **new_anchor},
                )
                await self._record_trace(
                    stage="llm_generation",
                    action="draft_cancelled",
                    summary=f"收到无差别重算信号，取消旧草稿 ({old_tid}, v{old_ver})",
                    latency_ms=round((time.monotonic() - ctx.started_mono) * 1000.0, 1),
                    topic_version=old_ver,
                    task_id=old_tid,
                    detail={"cancelled_by": "blind_cancel", "new_version": self.topic_version, **new_anchor},
                )
                if self._pending_cap_trace is not None:
                    cap_info = self._pending_cap_trace
                    self._pending_cap_trace = None
                    await self._record_trace(stage="stage2_in_flight", action="merge_cap_stop", summary=cap_info["summary"], detail=cap_info["detail"])
                await self._emit_state()
                return

            # Full Proposed Method: Three-Stage Selective Scheduling
            at_other = self._is_at_other(new_msg, cfg)
            # Fast-skip upstream LLM if `ctx` has ALREADY been replaced/invalidated before Stage 2 runs!
            ctx_already_dead = self.in_flight is not ctx or ctx.topic_version != self.topic_version
            if cfg.decision_mode == "rule_fast" or ctx_already_dead:
                action, mut_prob, note = rule_fast_stage2_classify(new_msg.get("content", ""), at_other=at_other)
                lat_ms = 0.5
                dec_detail: Dict[str, Any] = {
                    "mode": "ctx_replaced_fast_classify" if ctx_already_dead else "rule_fast",
                    "action": action,
                    "is_mutated": mut_prob,
                    "note": note,
                    **new_anchor,
                }
            else:
                history = [m for m in self.db.list_messages(self.room_id, limit=14, after_clear_only=True) if not m.get("recalled")]
                prior = [m for m in history if int(m["id"]) < int(new_msg["id"])]
                shared = (
                    f"当前群聊记录：\n{self._format_transcript(prior[-12:], cfg)}\n\n"
                    f"【AI 当前正在后台起草的在途任务 ({ctx.task_id}, v{ctx.topic_version})】\n"
                    f"{ctx.draft_summary}\n\n"
                    f"【起草期间群里刚刚冒出的最新消息】\n"
                    f"{new_msg['sender_nickname']}：{new_msg.get('content') or '[发送了图片/表情]'}"
                )
                q_stage2: Dict[str, Dict[str, Any]] = {
                    "is_mutated": {
                        "type": "noul",
                        "instructions": "这条最新消息是否补充、修改、纠正或推翻了 AI 当前在途回复所依据的关键信息或前提？",
                        "criteria": {
                            "true_description": "发言者或群友更改了时间、地点、查询对象、事实前提，或还没把同一件事说完，或问题已被别人抢先解答。",
                            "false_description": "与当前回复无关的平行闲聊、简单附和（哈哈/确实），不影响原在途回复继续有效。",
                        },
                    },
                    "in_flight_action": {
                        "type": "choice",
                        "instructions": "选择对该在途生成任务采取的调度动作：",
                        "criteria": {
                            "abort": "群友已经把问题完整解答了，或者明确表示不用AI回复了，应取消在途任务保持静默。",
                            "keep": "新消息只是无关闲聊、别人之间的其它话题或简单附和，原在途回复依然有效，不打断继续生成。",
                            "rewrite": "关键事实、时间、地点、查询对象或核心前提发生变更/隐含更正，必须作废旧草稿并按新语境重写。",
                            "wait_merge": "同一发言者明显话才说一半正在连发补充，需挂起进合并窗口等他说完再统一生成。",
                        },
                    },
                }
                stage2_timeout = max(1.5, min(cfg.max_wait_seconds, 4.0) * self.time_scale + 0.5)
                if self.stage2_budget.queued >= self.stage2_budget.max_queued:
                    action, mut_prob, note = rule_fast_stage2_classify(new_msg.get("content", ""), at_other=at_other)
                    lat_ms = 0.5
                    dec_detail = {"mode": "backpressure_rule_fallback", "final_action": action, "note": note}
                else:
                    self.stage2_budget.queued += 1
                    try:
                        async with self.stage2_budget.sem:
                            if (
                                self._closed
                                or self.pipeline_epoch != arrival_epoch
                                or not self.db.is_room_bot_enabled(self.room_id)
                            ):
                                return
                            # If `ctx` was already invalidated while waiting for semaphore, NEVER call upstream LLM for dead `ctx`!
                            if self.in_flight is not ctx or ctx.topic_version != self.topic_version:
                                action, mut_prob, note = rule_fast_stage2_classify(new_msg.get("content", ""), at_other=at_other)
                                lat_ms = 0.5
                                dec_detail = {"mode": "ctx_replaced_after_wait", "final_action": action, "note": note}
                            else:
                                inline_imgs = self._collect_images_prioritizing_trigger([new_msg], [], cfg)
                                dec = await asyncio.wait_for(
                                    self.gemini.decide(
                                        shared_text=shared,
                                        questions=q_stage2,
                                        inline_images=inline_imgs,
                                        model=cfg.decision_model,
                                    ),
                                    timeout=stage2_timeout,
                                )
                                ans = dec.answers
                                mut_prob = float((ans.get("is_mutated") or {}).get("noul") or 0.0)
                                choice_obj = ans.get("in_flight_action") or {}
                                raw_choice = str(choice_obj.get("choice") or "keep")
                                probs = choice_obj.get("probabilities") or {}
                                if raw_choice in {"rewrite", "wait_merge"} and mut_prob < cfg.mutation_threshold and float(probs.get(raw_choice, 0.0)) < 0.65:
                                    action = "keep"
                                else:
                                    action = raw_choice
                                lat_ms = dec.latency_ms
                                dec_detail = {
                                    "is_mutated_prob": round(mut_prob, 4),
                                    "raw_choice": raw_choice,
                                    "final_action": action,
                                    "probabilities": probs,
                                    "confidence": choice_obj.get("confidence"),
                                    "input_tokens": dec.input_tokens,
                                    "new_sender": new_msg.get("sender_nickname", ""),
                                    "new_msg_text": (new_msg.get("content") or "[图片/表情]")[:120],
                                    "in_flight_draft": ctx.draft_summary,
                                }
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        action, mut_prob, _ = rule_fast_stage2_classify(new_msg.get("content", ""), at_other=at_other)
                        lat_ms = 0.0
                        dec_detail = {"fallback_error": sanitize_upstream_error(str(exc)), "final_action": action}
                    finally:
                        self.stage2_budget.queued = max(0, self.stage2_budget.queued - 1)

            # Strict epoch + recall + clear + bot_enabled commit guard (prevents stale re-enqueue after pause/clear/abort!)
            if self._closed or self.pipeline_epoch != arrival_epoch or not self.db.is_room_bot_enabled(self.room_id):
                return
            fresh_msg = self.db.get_message(int(new_msg["id"]))
            if not fresh_msg or fresh_msg.get("recalled") or int(new_msg["id"]) <= self.db.get_latest_clear_id(self.room_id):
                return

            if self.in_flight is not ctx or ctx.topic_version != self.topic_version:
                # Sibling judgment already replaced/aborted ctx within the same epoch:
                # 1) If an independent @bot question finished `keep` after a sibling `abort`, schedule it so it is never lost!
                if action == "keep" and self._is_at_bot(fresh_msg, cfg):
                    self._enqueue_debounce_sync(fresh_msg, cfg, is_merge=(self.merge_started_mono is not None))
                    await self._emit_state()
                # 2) If rewrite/wait_merge arrives while already in merge/debounce window, fold into that window
                elif action in {"rewrite", "wait_merge"} and self.phase in {"merging", "debouncing"}:
                    self._enqueue_debounce_sync(
                        fresh_msg,
                        cfg,
                        is_merge=(self.merge_started_mono is not None or self.phase == "merging"),
                        arrival_mono=arrival_mono,
                    )
                    if self._pending_cap_trace is not None:
                        cap_info = self._pending_cap_trace
                        self._pending_cap_trace = None
                        await self._record_trace(stage="stage2_in_flight", action="merge_cap_stop", summary=cap_info["summary"], detail=cap_info["detail"])
                    await self._emit_state()
                return

            if action == "keep":
                if self._is_at_bot(fresh_msg, cfg) and all(int(x["id"]) != int(fresh_msg["id"]) for x in self.pending_messages):
                    self.pending_messages.append(fresh_msg)
                await self._record_trace(
                    stage="stage2_in_flight",
                    action="keep",
                    summary=f"并行判别 -> keep (变更概率 {mut_prob:.2f})：无关闲聊/附和，不打断 {ctx.task_id} (v{self.topic_version})",
                    latency_ms=lat_ms,
                    task_id=ctx.task_id,
                    detail={**new_anchor, **dec_detail},
                )
                return

            # rewrite, wait_merge, or abort -> invalidate ctx BEFORE releasing barrier!
            old_ver = self.topic_version
            old_tid = ctx.task_id
            self.topic_version += 1
            self.active_task_id = ""
            self.in_flight = None
            if ctx.tokio_task and not ctx.tokio_task.done():
                ctx.tokio_task.cancel()

            if action == "abort":
                # Do NOT bump pipeline_epoch here so any concurrent sibling @bot `keep` judgment can still hand off!
                if self.pending_messages:
                    self._schedule_existing_pending(cfg)
                else:
                    self.phase = "idle"
                dec_detail = {**new_anchor, **dec_detail, "invalidated_version": old_ver, "new_version": self.topic_version}
                await self._record_trace(
                    stage="stage2_in_flight",
                    action="abort",
                    summary=f"并行判别 -> abort (变更概率 {mut_prob:.2f})：推进 v{old_ver}->v{self.topic_version}，取消当前在途任务",
                    latency_ms=lat_ms,
                    task_id=old_tid,
                    detail=dec_detail,
                )
                await self._record_trace(
                    stage="llm_generation",
                    action="draft_cancelled",
                    summary=f"左轨判为无需再回 (abort)，取消在途草稿 ({old_tid}, v{old_ver})",
                    latency_ms=round((time.monotonic() - ctx.started_mono) * 1000.0, 1),
                    topic_version=old_ver,
                    task_id=old_tid,
                    detail={"cancelled_by": "abort", **dec_detail},
                )
                await self._emit_state()
                return

            self._enqueue_debounce_sync(fresh_msg, cfg, is_merge=True, arrival_mono=arrival_mono)
            dec_detail = {**new_anchor, **dec_detail, "invalidated_version": old_ver, "new_version": self.topic_version}
            await self._record_trace(
                stage="stage2_in_flight",
                action=action,
                summary=(
                    f"并行判别 -> {action} (变更概率 {mut_prob:.2f})：推进 v{old_ver}->v{self.topic_version} "
                    f"使 {old_tid} 失效，进入 {cfg.merge_window_seconds}s 合并窗口"
                ),
                latency_ms=lat_ms,
                task_id=old_tid,
                detail=dec_detail,
            )
            await self._record_trace(
                stage="llm_generation",
                action="draft_cancelled",
                summary=f"左轨判为更正补充 ({action})，请求取消旧草稿 ({old_tid}, v{old_ver})",
                latency_ms=round((time.monotonic() - ctx.started_mono) * 1000.0, 1),
                topic_version=old_ver,
                task_id=old_tid,
                detail={"cancelled_by": action, **dec_detail},
            )
            if self._pending_cap_trace is not None:
                cap_info = self._pending_cap_trace
                self._pending_cap_trace = None
                await self._record_trace(stage="stage2_in_flight", action="merge_cap_stop", summary=cap_info["summary"], detail=cap_info["detail"])
            await self._emit_state()
        finally:
            if barrier_held:
                ctx.pending_judgments = max(0, ctx.pending_judgments - 1)
                if ctx.pending_judgments == 0:
                    ctx.judgments_settled.set()

    # ---------- Generation + Stage 3: Zero-Inference Memory Send Gate ----------
    async def _check_stage3_gate(self, ctx: InFlightTaskContext, cfg: BotRuntimeConfig) -> Tuple[bool, str]:
        """Loop-wait on Stage 2 barrier, then verify epoch/task ownership unconditionally across ALL strategies."""
        if self._closed:
            return False, "调度器已关闭"

        # Hard epoch & ownership check applies to ALL strategies (including direct_send after pause/clear/strategy-switch!)
        if ctx.epoch != self.pipeline_epoch or self.in_flight is not ctx:
            return (
                False,
                f"任务 ({ctx.task_id}, epoch={ctx.epoch}) 已因暂停/截断/切换或新任务替代而失效 (当前 epoch={self.pipeline_epoch})",
            )

        if ctx.strategy == "selective_three_stage":
            gate_deadline = min(
                ctx.started_mono + max(2.5, (cfg.max_wait_seconds + 2.0) * self.time_scale),
                time.monotonic() + max(1.5, 4.5 * self.time_scale),
            )
            while ctx.pending_judgments > 0 or not ctx.judgments_settled.is_set():
                rem = gate_deadline - time.monotonic()
                if rem <= 0:
                    self._invalidate_active_pipeline(clear_pending=False, bump_epoch=True)
                    return False, "Stage 2 并行判别超时，保守止损拦截"
                try:
                    await asyncio.wait_for(ctx.judgments_settled.wait(), timeout=rem)
                except asyncio.TimeoutError:
                    self._invalidate_active_pipeline(clear_pending=False, bump_epoch=True)
                    return False, "Stage 2 并行判别超时，保守止损拦截"
                if ctx.pending_judgments > 0:
                    ctx.judgments_settled.clear()

            latest_db_uid = self.db.get_latest_user_msg_id(self.room_id, after_id=ctx.max_seen_msg_id)
            if latest_db_uid > ctx.max_seen_msg_id:
                return False, f"检测到未完成判别的新消息 #{latest_db_uid}，拦截旧草稿"

        if not self.db.is_room_bot_enabled(self.room_id):
            return False, "群内已暂停 Bot 发言"

        if self.db.get_latest_clear_id(self.room_id) != ctx.clear_watermark_id:
            return False, "生成期间发生了 /clear 上下文截断"

        for mid in list(ctx.used_msg_ids):
            m = self.db.get_message(mid)
            if not m or m.get("recalled"):
                return False, f"上下文或引用消息 #{mid} 已被撤回"

        if ctx.strategy != "direct_send":
            if ctx.epoch != self.pipeline_epoch or ctx.topic_version != self.topic_version or ctx.task_id != self.active_task_id:
                return (
                    False,
                    f"任务 ({ctx.task_id}, v{ctx.topic_version}) != 当前有效 ({self.active_task_id or '无'}, v{self.topic_version})",
                )
        return True, "ok"

    async def _execute_generation_and_gate(self, ctx: InFlightTaskContext, trigger_batch: List[Dict[str, Any]]) -> None:
        cfg = self.db.get_bot_config()
        gen_completed: Optional[Any] = None
        planned_bubbles: List[Any] = []
        sent_count = 0
        try:
            await self.broadcast(self.room_id, {"type": "bot_typing", "typing": True, "task_id": ctx.task_id})
            history = [m for m in self.db.list_messages(self.room_id, limit=26, after_clear_only=True) if not m.get("recalled")]
            used_slice = history[-20:]
            for m in used_slice:
                ctx.used_msg_ids.add(int(m["id"]))
                qp = m.get("quote_preview") or {}
                # Only track quoted target if its content was STILL non-recalled when drafting began!
                if m.get("quote_msg_id") and not qp.get("recalled"):
                    ctx.used_msg_ids.add(int(m["quote_msg_id"]))
            recent_texts = [m.get("content") or "" for m in used_slice[-6:] if m.get("content")]

            # 1. Optional external context hook (default no-op; benchmark uses deterministic fixtures)
            context_block = ""
            if self.context_provider is not None:
                try:
                    context_block, _items = await self.context_provider.build_context_for_messages(recent_texts)
                except Exception:
                    context_block = ""

            prompt_parts = [
                f"当前群聊完整上下文：\n{self._format_transcript(used_slice, cfg)}",
            ]
            if context_block:
                prompt_parts.append(context_block)
            prompt_parts.append(
                f"请以群友“{cfg.bot_nickname}”的身份自然回复最新语境（直接输出要发到群里的话，不要加名字前缀，不要解释思考过程）："
            )

            inline_imgs = self._collect_images_prioritizing_trigger(trigger_batch, used_slice[-4:], cfg)
            await self._record_trace(
                stage="llm_generation",
                action="draft_start",
                summary=f"启动云端回复起草 ({ctx.task_id}, v{ctx.topic_version}) [{cfg.generation_model}]",
                latency_ms=0.0,
                topic_version=ctx.topic_version,
                task_id=ctx.task_id,
                detail={
                    "model": cfg.generation_model,
                    "draft_target": ctx.draft_summary,
                    "trigger_msg_id": int(trigger_batch[-1]["id"]),
                    "trigger_sender": trigger_batch[-1]["sender_nickname"],
                    "trigger_text": (trigger_batch[-1].get("content") or "[图片/表情]")[:120],
                },
            )
            gen_t0 = time.perf_counter()
            gen = await self.gemini.generate(
                prompt_text="\n\n".join(prompt_parts),
                system_instruction=cfg.persona_prompt,
                inline_images=inline_imgs,
                model=cfg.generation_model,
                fallback_model=cfg.fallback_generation_model,
                temperature=0.72,
                max_output_tokens=220,
            )
            gen_elapsed_s = time.perf_counter() - gen_t0
            gen_completed = gen
            ctx.draft_summary = gen.text[:80]

            # 3. Stage 3: Pre-Send Gate BEFORE first bubble (zero extra LLM inference)
            gate_t0 = time.perf_counter()
            gate_ok, gate_reason = await self._check_stage3_gate(ctx, cfg)
            gate_ms = round((time.perf_counter() - gate_t0) * 1000.0, 3)
            if not gate_ok:
                await self._record_trace(
                    stage="stage3_send_gate",
                    action="intercepted",
                    summary=f"发送闸门拦截过期草稿：{gate_reason}",
                    latency_ms=gate_ms,
                    task_id=ctx.task_id,
                    detail={"discarded_draft": gen.text, "reason": gate_reason, "model_latency_ms": gen.latency_ms},
                )
                return

            # 4. Adaptive group quote decision + multi-bubble sentence splitting
            latest_now = [m for m in self.db.list_messages(self.room_id, limit=10, after_clear_only=True) if not m.get("recalled")]
            target_distance = 0
            if ctx.target_msg_id and latest_now:
                ids = [int(m["id"]) for m in latest_now]
                target_distance = (len(ids) - 1 - ids.index(ctx.target_msg_id)) if ctx.target_msg_id in ids else 4
            prev_self = bool(latest_now and latest_now[-1]["sender_type"] == "bot")
            use_quote, q_prob, q_reason = compute_group_quote_decision(
                frequency=cfg.quote_frequency,
                target_distance=target_distance,
                target_text_length=len(trigger_batch[-1].get("content") or ""),
                previous_sender_self=prev_self,
                previous_seconds=max(0.0, time.time() - float(trigger_batch[-1]["created_at"])),
                explicit_mention_or_reply=any(self._is_at_bot(m, cfg) for m in trigger_batch),
            )

            bubbles = split_reply_text(
                gen.text,
                splitter_enable=cfg.splitter_enable,
                max_bubbles=cfg.max_split_bubbles,
                typing_speed_cps=cfg.typing_speed_cps,
                quote_msg_id=ctx.target_msg_id if use_quote else None,
                simulate_first_typing=(self.time_scale >= 0.99 and cfg.typing_speed_cps <= 14.0),
                already_elapsed_s=gen_elapsed_s,
            )
            if not bubbles:
                return
            planned_bubbles = list(bubbles)

            self.phase = "sending_bubbles"
            await self._emit_state()

            for idx, b in enumerate(bubbles):
                await self.broadcast(
                    self.room_id,
                    {
                        "type": "bot_typing",
                        "typing": True,
                        "task_id": ctx.task_id,
                        "step": f"正在打字 ({idx + 1}/{len(bubbles)})...",
                    },
                )
                if b.delay_seconds > 0:
                    await asyncio.sleep(b.delay_seconds * self.time_scale)
                b_gate_t0 = time.perf_counter()
                b_ok, b_reason = await self._check_stage3_gate(ctx, cfg)
                b_gate_ms = round((time.perf_counter() - b_gate_t0) * 1000.0, 3)
                if not b_ok:
                    await self._record_trace(
                        stage="stage3_send_gate",
                        action="mid_burst_truncated" if sent_count > 0 else "intercepted",
                        summary=(
                            f"多气泡发送中途截断（已发 {sent_count}/{len(bubbles)}）：{b_reason}"
                            if sent_count > 0
                            else f"发送闸门拦截过期草稿：{b_reason}"
                        ),
                        latency_ms=b_gate_ms,
                        task_id=ctx.task_id,
                        detail={
                            "discarded_draft": " / ".join(x.text for x in bubbles[idx:]),
                            "reason": b_reason,
                        },
                    )
                    return

                saved = self.db.add_message(
                    room_id=self.room_id,
                    sender_type="bot",
                    sender_id=cfg.bot_username,
                    sender_nickname=cfg.bot_nickname,
                    avatar_color=cfg.bot_avatar_color,
                    content=b.text,
                    quote_msg_id=b.quote_msg_id,
                    topic_version=ctx.topic_version,
                    task_id=ctx.task_id,
                )
                self.recent_bot_timestamps.append(time.time())
                sent_count += 1
                await self.broadcast(self.room_id, {"type": "message", "message": saved})

            await self._record_trace(
                stage="stage3_send_gate",
                action="passed",
                summary=(
                    f"双校验通过 ({ctx.task_id}, v{ctx.topic_version})，发出 {sent_count} 条气泡 "
                    f"[{gen.model_used} {gen.latency_ms:.0f}ms | HTTP尝试 {gen.http_attempts} 次 | {q_reason}]"
                ),
                latency_ms=gen.latency_ms,
                task_id=ctx.task_id,
                detail={
                    "model_used": gen.model_used,
                    "bubbles": [b.text for b in bubbles],
                    "quote_prob": q_prob,
                    "quote_reason": q_reason,
                    "total_tokens": gen.total_tokens,
                    "http_attempts": gen.http_attempts,
                    "gate_check_ms": gate_ms,
                },
            )
        except asyncio.CancelledError:
            if not self._closed and gen_completed is not None:
                if 0 < sent_count < len(planned_bubbles):
                    rem_txt = " / ".join(x.text for x in planned_bubbles[sent_count:])
                    await self._record_trace(
                        stage="stage3_send_gate",
                        action="mid_burst_truncated",
                        summary=f"多气泡发送中途收到变更/撤回信号，截断剩余气泡（已发 {sent_count}/{len(planned_bubbles)}）",
                        latency_ms=None,
                        topic_version=ctx.topic_version,
                        task_id=ctx.task_id,
                        detail={
                            "discarded_draft": rem_txt,
                            "reason": f"版本推进至 v{self.topic_version} 中途截断",
                            "total_tokens": gen_completed.total_tokens,
                        },
                    )
                elif sent_count == 0:
                    await self._record_trace(
                        stage="stage3_send_gate",
                        action="intercepted",
                        summary=f"草稿生成刚完成时命中状态变更，发送闸门拦截过期草稿 (v{ctx.topic_version}->v{self.topic_version})",
                        latency_ms=None,
                        topic_version=ctx.topic_version,
                        task_id=ctx.task_id,
                        detail={
                            "discarded_draft": gen_completed.text,
                            "reason": f"任务已失效 (当前 v{self.topic_version})",
                            "total_tokens": gen_completed.total_tokens,
                        },
                    )
            return
        except Exception as exc:
            clean_err = sanitize_upstream_error(str(exc))
            await self._record_trace(
                stage="stage3_send_gate",
                action="error",
                summary=f"生成任务异常：{clean_err}",
                task_id=ctx.task_id,
                detail={"error": clean_err},
            )
        finally:
            if not self._closed:
                await self.broadcast(self.room_id, {"type": "bot_typing", "typing": False, "task_id": ctx.task_id})
                if self.in_flight is ctx:
                    self.in_flight = None
                    self.active_task_id = ""
                    if self.pending_messages and (self._timer_task is None or self._timer_task.done()):
                        self._schedule_existing_pending(self.db.get_bot_config())
                        await self._emit_state()
                    elif self._timer_task is None or self._timer_task.done():
                        self.phase = "idle"
                        await self._emit_state()

    def _format_transcript(self, messages: Sequence[Dict[str, Any]], cfg: BotRuntimeConfig) -> str:
        lines: List[str] = []
        for m in messages:
            if m.get("clear_context_marker") or m.get("recalled"):
                continue
            ts_str = time.strftime("%H:%M:%S", time.localtime(float(m["created_at"])))
            qp = m.get("quote_preview") or {}
            if qp.get("id") and not qp.get("recalled"):
                q_prefix = f"[引用 {qp['sender_nickname']}: {qp.get('content', '')[:28]}] "
            else:
                q_prefix = ""
            media_desc = ""
            if m.get("media"):
                tags: List[str] = []
                for x in m["media"]:
                    tags.append(f"[图片:{x.get('summary', '截图')}]")
                media_desc = " ".join(tags)
            body = " ".join(p for p in (q_prefix + (m.get("content") or ""), media_desc) if p.strip())
            role_tag = " (你)" if m["sender_type"] == "bot" else ""
            lines.append(f"[{ts_str}] {m['sender_nickname']}{role_tag}: {body}")
        return "\n".join(lines) if lines else "（暂无前序消息）"

    def _collect_images_prioritizing_trigger(
        self,
        trigger_msgs: Sequence[Dict[str, Any]],
        context_msgs: Sequence[Dict[str, Any]],
        cfg: BotRuntimeConfig,
    ) -> List[Dict[str, str]]:
        """Scan trigger candidates first, skipping invalid/oversized files so up to 3 valid images are loaded."""
        if not cfg.pass_images_to_model:
            return []
        root_dir = self.data_dir or self.db.db_path.parent
        seen_sha: Set[str] = set()
        out: List[Dict[str, str]] = []
        total_b64_chars = 0

        for group in (trigger_msgs, reversed(list(context_msgs))):
            for m in group:
                for item in m.get("media") or []:
                    if not isinstance(item, dict):
                        continue
                    sha = str(item.get("sha256") or "")
                    if not sha or sha in seen_sha:
                        continue
                    seen_sha.add(sha)
                    loaded = load_inline_image_for_gemini(sha, self.db, root_dir)
                    if loaded and total_b64_chars + len(loaded["base64"]) <= 4_500_000:
                        out.append(loaded)
                        total_b64_chars += len(loaded["base64"])
                        if len(out) >= 3:
                            return out
        return out

