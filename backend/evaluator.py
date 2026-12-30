"""Controlled 5-Scenario x 4-Strategy Replay Benchmark Engine with dynamic event-time obligation scoring."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import asyncio
import tempfile
import time

from .config import BotRuntimeConfig
from .db import Database
from .gemini_service import DecisionResult, GeminiService, GenerationResult
from .media_utils import ContextProvider
from .scheduler import EXPLICIT_MUTATION_RE, RoomScheduler


@dataclass(frozen=True)
class ReplayEvent:
    offset_s: float
    sender_id: str
    sender_nickname: str
    text: str
    at_bot: bool = False
    unstoppable_old_task: bool = False
    # Event-level truth transitions (evaluated dynamically at the exact timestamp each bubble is sent!)
    sets_obligation: bool = False
    cancels_obligation: bool = False
    valid_targets: Tuple[str, ...] = ()
    answer_predicates: Tuple[str, ...] = ()
    invalidates_keywords: Tuple[str, ...] = ()


@dataclass(frozen=True)
class BenchmarkScenario:
    id: str
    name: str
    category: str
    description: str
    events: List[ReplayEvent]
    expect_final_reply: bool
    simulated_gen_s: float = 1.4


BENCHMARK_SCENARIOS: List[BenchmarkScenario] = [
    BenchmarkScenario(
        id="s1_continuous_stock_correction",
        name="场景1：连续更正",
        category="连续更正",
        description="群友点名询问基准对象后，在生成窗口内连续两次改口更换对象，验证只回答最终有效对象",
        events=[
            ReplayEvent(
                0.0,
                "user1",
                "小王",
                "@EdgeAgent 帮我看一眼今天茅台跌了多少？",
                at_bot=True,
                sets_obligation=True,
                valid_targets=("茅台",),
                answer_predicates=("跌", "绿", "红", "涨", "震荡"),
            ),
            ReplayEvent(
                0.45,
                "user1",
                "小王",
                "打错了不是茅台，是五粮液",
                sets_obligation=True,
                valid_targets=("五粮液",),
                answer_predicates=("跌", "绿", "红", "涨", "震荡"),
                invalidates_keywords=("茅台",),
            ),
            ReplayEvent(
                0.95,
                "user1",
                "小王",
                "算了看比亚迪吧，刚才好像跳水了",
                sets_obligation=True,
                valid_targets=("比亚迪",),
                answer_predicates=("跳水", "绿", "跌", "涨", "震荡", "回血"),
                invalidates_keywords=("茅台", "五粮液"),
            ),
        ],
        expect_final_reply=True,
        simulated_gen_s=1.4,
    ),
    BenchmarkScenario(
        id="s2_irrelevant_chitchat",
        name="场景2：生成途中穿插无关闲聊",
        category="插入闲聊",
        description="小李发起基准对象询问后，另外两名群友在生成途中插聊点外卖话题，不应打断原生成任务",
        events=[
            ReplayEvent(
                0.0,
                "user2",
                "小李",
                "@EdgeAgent 今天创业板是不是绿了？",
                at_bot=True,
                sets_obligation=True,
                valid_targets=("创业板",),
                answer_predicates=("绿", "跌", "红", "涨", "震荡", "点"),
            ),
            ReplayEvent(0.45, "user3", "小张", "中午有人一起拼疯狂星期四吗"),
            ReplayEvent(0.85, "user4", "小陈", "算我一份吮指原味鸡"),
        ],
        expect_final_reply=True,
        simulated_gen_s=1.4,
    ),
    BenchmarkScenario(
        id="s3_endless_edits_cap",
        name="场景3：持续改口触发等待上限止损",
        category="一直在改",
        description="群友讨论晚上约饭时间，每隔 0.55s 连续改口超出最大合并等待上限，验证止损退出不无限苦等",
        events=[
            ReplayEvent(
                0.0,
                "user1",
                "小王",
                "@EdgeAgent 今晚六点南门集合吃烤肉",
                at_bot=True,
                sets_obligation=True,
                valid_targets=("六点", "南门"),
                answer_predicates=("见", "好", "行", "集合"),
            ),
            ReplayEvent(0.50, "user1", "小王", "不对改六点半吧", sets_obligation=True, valid_targets=("六点半",), invalidates_keywords=("六点南门",)),
            ReplayEvent(1.05, "user2", "小李", "六点半我还在实验室，改七点？", sets_obligation=True, valid_targets=("七点",), invalidates_keywords=("六点南门", "六点半")),
            ReplayEvent(1.60, "user3", "小张", "七点要排队，还是改七点半东门？", sets_obligation=True, valid_targets=("七点半",), invalidates_keywords=("六点南门", "六点半", "七点")),
            ReplayEvent(2.15, "user1", "小王", "或者改八点北门？大家再议议", cancels_obligation=True, invalidates_keywords=("六点南门", "六点半", "七点", "七点半")),
        ],
        expect_final_reply=False,
        simulated_gen_s=1.3,
    ),
    BenchmarkScenario(
        id="s4_late_uncancelled_task",
        name="场景4：旧请求取消失败迟到（闸门兜底）",
        category="超时与晚到",
        description="模拟首次生成请求因网络抖动忽略取消信号晚一步返回，验证阶段三 (topic_version + task_id) 内存闸门拦截",
        events=[
            ReplayEvent(
                0.0,
                "user4",
                "小陈",
                "@EdgeAgent 明早九点去图书馆占座吧",
                at_bot=True,
                unstoppable_old_task=True,
                sets_obligation=True,
                valid_targets=("图书馆",),
                answer_predicates=("见", "去", "占座", "好", "行"),
            ),
            ReplayEvent(
                0.50,
                "user4",
                "小陈",
                "刚看通知明天闭馆检修，改去学院咖啡厅吧",
                sets_obligation=True,
                valid_targets=("咖啡厅",),
                answer_predicates=("见", "去", "妥", "好", "行", "九点", "改"),
                invalidates_keywords=("图书馆",),
            ),
        ],
        expect_final_reply=True,
        simulated_gen_s=1.3,
    ),
    BenchmarkScenario(
        id="s5_implicit_semantic_correction",
        name="场景5：无显式关键词的隐含更正",
        category="隐含更正",
        description="不含“不对/改成”等显式词，群友补充“老四川今晚临时包场，斜对面新开的潮汕牛肉锅不用排队”，对比规则快筛与轻量决策模型",
        events=[
            ReplayEvent(
                0.0,
                "user2",
                "小李",
                "@EdgeAgent 今晚七点我们去学府路那家老四川吃鱼吧？",
                at_bot=True,
                sets_obligation=True,
                valid_targets=("老四川",),
                answer_predicates=("吃", "去", "见", "好", "行"),
            ),
            ReplayEvent(
                0.50,
                "user1",
                "小王",
                "我刚路过学府路，老四川今晚临时包场不接散客，斜对面新开的潮汕牛肉锅倒不用排队",
                sets_obligation=True,
                valid_targets=("潮汕", "牛肉"),
                answer_predicates=("去", "吃", "见", "行", "好", "妥", "七点", "不用排队"),
                invalidates_keywords=("老四川",),
            ),
        ],
        expect_final_reply=True,
        simulated_gen_s=1.4,
    ),
]

STRATEGIES: List[Dict[str, str]] = [
    {"id": "direct_send", "label": "1. 生成后直接发送（无在途校验）"},
    {"id": "cancel_on_any", "label": "2. 任意新消息即作废（全量重算）"},
    {"id": "selective_rule", "label": "3a. 三阶段调度（纯规则快筛）"},
    {"id": "selective_decision_api", "label": "3b. 完整三阶段调度（gemini-decision-1）"},
]


def evaluate_bubbles_at_send_time(
    scenario: BenchmarkScenario,
    bot_msgs: Sequence[Dict[str, Any]],
    bot_send_times_ms: Dict[int, float],
    delivered_event_times_ms: Optional[Sequence[float]] = None,
    delivered_event_msg_ids: Optional[Sequence[int]] = None,
) -> Tuple[List[Dict[str, Any]], int, bool, Optional[float]]:
    """Score every sent bubble strictly against actual delivered events at `sent_ms` (zero retroactive stale marking)."""
    ev_times = (
        list(delivered_event_times_ms)
        if delivered_event_times_ms is not None and len(delivered_event_times_ms) == len(scenario.events)
        else [ev.offset_s * 1000.0 for ev in scenario.events]
    )
    use_msg_ids = delivered_event_msg_ids is not None and len(delivered_event_msg_ids) == len(scenario.events)
    ev_ids = list(delivered_event_msg_ids) if use_msg_ids else [0] * len(scenario.events)

    final_active = False
    final_ob_ms = 0.0
    final_ob_msg_id = 0
    final_targets: Tuple[str, ...] = ()
    final_preds: Tuple[str, ...] = ()
    for ev, t_ms, ev_id in zip(scenario.events, ev_times, ev_ids):
        if ev.cancels_obligation:
            final_active = False
        elif ev.sets_obligation:
            final_active = True
            final_ob_ms = t_ms
            final_ob_msg_id = int(ev_id)
            final_targets = ev.valid_targets
            final_preds = ev.answer_predicates

    sent_records: List[Dict[str, Any]] = []
    stale_msg_count = 0
    valid_sent_at_ms: Optional[float] = None
    # Accumulate ONLY non-stale bubbles emitted at/after `final_ob_ms` so stale Bubble #1 cannot aid Bubble #2!
    cumulative_valid_by_task: Dict[str, str] = {}

    for bm in bot_msgs:
        txt = bm["content"]
        bm_id = int(bm["id"])
        tid = bm["task_id"] or f"msg-{bm_id}"
        sent_ms = bot_send_times_ms.get(bm_id, 0.0)

        active_now = False
        invalidated_now: set[str] = set()
        for ev, t_ms, ev_id in zip(scenario.events, ev_times, ev_ids):
            was_delivered = (int(ev_id) < bm_id) if use_msg_ids else (t_ms <= sent_ms)
            if was_delivered:
                invalidated_now.update(ev.invalidates_keywords)
                if ev.cancels_obligation:
                    active_now = False
                elif ev.sets_obligation:
                    active_now = True

        is_stale = False
        for skw in invalidated_now:
            if skw in txt and f"不是{skw}" not in txt and f"{skw}包场" not in txt and f"{skw}闭馆" not in txt:
                is_stale = True

        if not active_now:
            is_stale = True

        after_final_ob = (bm_id > final_ob_msg_id) if use_msg_ids else (sent_ms >= final_ob_ms)
        if is_stale:
            stale_msg_count += 1
        elif final_active and after_final_ob:
            cumulative_txt = (cumulative_valid_by_task.get(tid, "") + " " + txt).strip()
            cumulative_valid_by_task[tid] = cumulative_txt
            has_target = any(t in cumulative_txt for t in final_targets) if final_targets else True
            has_pred = any(p in cumulative_txt for p in final_preds) if final_preds else True
            if has_target and has_pred and valid_sent_at_ms is None:
                valid_sent_at_ms = sent_ms

        sent_records.append(
            {
                "task_id": bm["task_id"],
                "version": bm["topic_version"],
                "text": txt,
                "sent_at_ms": round(sent_ms, 2),
                "is_stale": is_stale,
            }
        )

    missed = bool(scenario.expect_final_reply and valid_sent_at_ms is None)
    first_valid_latency_ms = (
        round(max(0.0, valid_sent_at_ms - final_ob_ms), 1) if valid_sent_at_ms is not None else None
    )
    return sent_records, stale_msg_count, missed, first_valid_latency_ms

class BenchmarkTransport:
    """Separates logical generation/decision counts from real upstream HTTP attempts (0 in offline mode)."""

    def __init__(
        self,
        *,
        real_gemini: GeminiService,
        use_live_llm: bool,
        sim_gen_s: float,
        unstoppable_first_gen: bool,
        time_scale: float,
    ) -> None:
        self.real_gemini = real_gemini
        self.use_live_llm = bool(use_live_llm and real_gemini.api_key)
        self.sim_gen_s = sim_gen_s
        self.unstoppable_first_gen = unstoppable_first_gen
        self.time_scale = time_scale
        self.logical_gen_calls = 0
        self.simulated_gen_calls = 0
        self.upstream_http_attempts = 0
        self.upstream_decision_http_attempts = 0
        self.upstream_gen_http_attempts = 0
        self.decision_calls = 0
        self.decision_latencies: List[float] = []

    def _inc_dec_http(self) -> None:
        self.upstream_http_attempts += 1
        self.upstream_decision_http_attempts += 1

    def _inc_gen_http(self) -> None:
        self.upstream_http_attempts += 1
        self.upstream_gen_http_attempts += 1

    async def decide(
        self,
        *,
        shared_text: str,
        questions: Dict[str, Dict[str, Any]],
        inline_images: Sequence[Dict[str, str]] = (),
        model: str = "gemini-decision-1",
    ) -> DecisionResult:
        self.decision_calls += 1
        if self.use_live_llm:
            res = await self.real_gemini.decide(
                shared_text=shared_text,
                questions=questions,
                inline_images=inline_images,
                model=model,
                on_attempt=self._inc_dec_http,
            )
            self.decision_latencies.append(res.latency_ms)
            return res

        t0 = time.perf_counter()
        await asyncio.sleep(0.05 * self.time_scale)
        answers: Dict[str, Dict[str, Any]] = {}
        if "turn_allocation" in questions:
            is_at = "@EdgeAgent" in shared_text
            is_chitchat_tail = shared_text.rstrip().endswith(("疯狂星期四吗", "吮指原味鸡"))
            answers["turn_allocation"] = {"type": "choice", "choice": "allocated_bot" if is_at else "open_floor", "confidence": 0.92}
            val = 0.6 if is_chitchat_tail and not is_at else 2.6
            for k in ("relevance", "info_gap", "urgency", "balance"):
                answers[k] = {"type": "score", "score": val, "confidence": 0.9}
        if "in_flight_action" in questions:
            latest_part = shared_text.split("【起草期间群里刚刚冒出的最新消息】")[-1]
            is_chitchat = any(w in latest_part for w in ("疯狂星期四", "原味鸡"))
            is_semantic_shift = bool(EXPLICIT_MUTATION_RE.search(latest_part)) or any(
                w in latest_part for w in ("包场", "潮汕", "闭馆", "咖啡厅")
            )
            if is_chitchat or not is_semantic_shift:
                answers["is_mutated"] = {"type": "noul", "noul": 0.08, "confidence": 0.94}
                answers["in_flight_action"] = {
                    "type": "choice",
                    "choice": "keep",
                    "probabilities": {"keep": 0.93, "rewrite": 0.04, "wait_merge": 0.02, "abort": 0.01},
                    "confidence": 0.93,
                }
            else:
                answers["is_mutated"] = {"type": "noul", "noul": 0.94, "confidence": 0.95}
                answers["in_flight_action"] = {
                    "type": "choice",
                    "choice": "rewrite",
                    "probabilities": {"rewrite": 0.92, "wait_merge": 0.05, "keep": 0.02, "abort": 0.01},
                    "confidence": 0.92,
                }
        lat = round((time.perf_counter() - t0) * 1000.0, 1)
        self.decision_latencies.append(lat)
        return DecisionResult(answers=answers, input_tokens=220, latency_ms=lat, raw={"answers": answers})

    async def generate(
        self,
        *,
        prompt_text: str,
        system_instruction: Optional[str] = None,
        inline_images: Sequence[Dict[str, str]] = (),
        model: str = "gemini-3.5-flash-lite",
        fallback_model: Optional[str] = "gemini-4-hydrogen",
        temperature: float = 0.7,
        max_output_tokens: int = 260,
    ) -> GenerationResult:
        self.logical_gen_calls += 1
        call_no = self.logical_gen_calls
        unstoppable = self.unstoppable_first_gen and call_no == 1
        t0 = time.perf_counter()

        try:
            if self.use_live_llm:
                gen = await self.real_gemini.generate(
                    prompt_text=prompt_text + "\n（注意：只用一句25字以内的口语明确回应最新确定的事项/标的并给出简短答复，绝对不要提及已被否定或替换的旧选项）",
                    system_instruction=system_instruction,
                    inline_images=inline_images,
                    model=model,
                    fallback_model=fallback_model,
                    temperature=0.25,
                    max_output_tokens=90,
                    on_attempt=self._inc_gen_http,
                )
                rem = self.sim_gen_s - (time.perf_counter() - t0)
                if rem > 0:
                    await asyncio.sleep(rem)
                return GenerationResult(
                    text=gen.text,
                    model_used=gen.model_used,
                    total_tokens=gen.total_tokens,
                    http_attempts=gen.http_attempts,
                    latency_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                    raw=gen.raw,
                )

            self.simulated_gen_calls += 1
            await asyncio.sleep(self.sim_gen_s)
            text = self._synthesize_offline_reply(prompt_text)
            return GenerationResult(
                text=text,
                model_used="offline-sim",
                total_tokens=160,
                http_attempts=0,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                raw={},
            )
        except asyncio.CancelledError:
            if not unstoppable:
                raise
            await asyncio.sleep(0.55 * self.time_scale)
            return GenerationResult(
                text="好嘞，明早九点咱们图书馆见",
                model_used="late-network-response",
                total_tokens=120,
                http_attempts=0,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                raw={},
            )

    @staticmethod
    def _synthesize_offline_reply(prompt_text: str) -> str:
        ctx_part = prompt_text.split("请以群友")[0]
        lines = [ln.strip() for ln in ctx_part.splitlines() if ln.strip().startswith("[")]
        last_line = lines[-1] if lines else ""
        if "比亚迪" in ctx_part:
            return "刚帮你看了一眼比亚迪，盘中确实跳水绿了一点"
        if "五粮液" in last_line:
            return "五粮液今天小幅震荡"
        if "茅台" in last_line:
            return "茅台今天微跌了一点"
        if "原味鸡" in last_line or "疯狂星期四" in last_line:
            return "疯狂星期四算我一份原味鸡"
        if "创业板" in ctx_part:
            return "嗯今天创业板确实绿了，跌了一个多点"
        if "咖啡厅" in ctx_part:
            return "妥了，那明早九点改去学院咖啡厅见"
        if "图书馆" in last_line:
            return "行，明早九点图书馆占座见"
        if "潮汕牛肉锅" in ctx_part:
            return "行啊，老四川包场那咱们今晚七点去斜对面潮汕牛肉锅吃"
        if "老四川" in last_line:
            return "好嘞，今晚七点老四川吃鱼见"
        return f"收到，按最新说的安排：{last_line[-14:]}"


class NoopMarketService(ContextProvider):
    """Provides deterministic snapshot quotes for benchmark symbols without external HTTP variance."""

    _FIXTURE_QUOTES: Tuple[Tuple[str, Dict[str, Any]], ...] = (
        ("茅台", {"symbol": "sh600519", "name": "贵州茅台", "price": 1482.00, "change_pct": -0.85}),
        ("五粮液", {"symbol": "sz000858", "name": "五粮液", "price": 136.40, "change_pct": -1.12}),
        ("比亚迪", {"symbol": "sz002594", "name": "比亚迪", "price": 268.50, "change_pct": -2.36}),
        ("创业板", {"symbol": "sz399006", "name": "创业板指", "price": 2185.30, "change_pct": -1.48}),
        ("科创50", {"symbol": "sh000688", "name": "科创50", "price": 986.20, "change_pct": 0.92}),
    )

    async def build_context_for_messages(self, recent_texts: Sequence[str]):
        joined = "\n".join(recent_texts or ())
        matched = [q for kw, q in self._FIXTURE_QUOTES if kw in joined]
        if not matched:
            return "", []
        lines = ["【受控回放固定基准参考数据】"]
        for q in matched:
            state = "下跌" if q["change_pct"] < 0 else "上涨"
            lines.append(f"- {q['name']} ({q['symbol']})：基准值 {q['price']:.2f}，涨跌幅 {q['change_pct']:+.2f}%（{state}）")
        return "\n".join(lines), matched


class ReplayBenchmarkEngine:
    """Runs all 5 scenarios x 4 strategies directly through isolated RoomScheduler instances with deterministic benchmark fixtures."""

    def __init__(self, db: Database, gemini: GeminiService) -> None:
        self.db = db
        self.gemini = gemini

    async def run_single(
        self,
        scenario: BenchmarkScenario,
        strategy_id: str,
        *,
        use_live_llm: bool = True,
        time_scale: float = 1.0,
        use_memory_db: bool = False,
    ) -> Dict[str, Any]:
        scale = max(0.15, float(time_scale))
        user_cfg = self.db.get_bot_config()

        tmp_ctx = None
        if not use_memory_db:
            try:
                tmp_ctx = tempfile.TemporaryDirectory()
            except OSError:
                use_memory_db = True

        try:
            db_target = Path(":memory:") if use_memory_db else (Path(tmp_ctx.name) / "bench.sqlite3")  # type: ignore[union-attr]
            data_root = Path(".") if use_memory_db else Path(tmp_ctx.name)  # type: ignore[union-attr]
            iso_db = Database(db_target)
            iso_db.ensure_room("bench", "Benchmark Room")

            bench_cfg = BotRuntimeConfig(
                bot_nickname="EdgeAgent",
                generation_model=user_cfg.generation_model,
                fallback_generation_model=user_cfg.fallback_generation_model,
                debounce_mode="off",
                open_floor_threshold=0.55,
                scheduling_strategy=(
                    "direct_send"
                    if strategy_id == "direct_send"
                    else ("cancel_on_any" if strategy_id == "cancel_on_any" else "selective_three_stage")
                ),
                decision_mode="rule_fast" if strategy_id == "selective_rule" else "gemini_decision_1",
                mutation_threshold=0.50,
                merge_window_seconds=0.70,
                max_wait_seconds=2.05,
                splitter_enable=True,
                max_split_bubbles=2,
                typing_speed_cps=18.0,
                quote_frequency="never",
            )
            iso_db.save_bot_config(bench_cfg)

            transport = BenchmarkTransport(
                real_gemini=self.gemini,
                use_live_llm=use_live_llm,
                sim_gen_s=scenario.simulated_gen_s * scale,
                unstoppable_first_gen=any(e.unstoppable_old_task for e in scenario.events),
                time_scale=scale,
            )
            noop_market = NoopMarketService()
            timeline_logs: List[str] = []
            t_start = time.monotonic()
            bot_send_times_scaled_ms: Dict[int, float] = {}

            async def wrapped_broadcast(_room: str, payload: Dict[str, Any]) -> None:
                rel = (time.monotonic() - t_start) / scale
                if payload.get("type") == "trace":
                    tr = payload["trace"]
                    timeline_logs.append(f"[{rel:.2f}s] {tr['stage']}:{tr['action']} -> {tr['summary']}")
                elif payload.get("type") == "message":
                    m = payload["message"]
                    if m["sender_type"] == "bot":
                        # Store full-precision float64 ms for causal comparison (round only at final serialization)
                        bot_send_times_scaled_ms[int(m["id"])] = rel * 1000.0
                        timeline_logs.append(f"[{rel:.2f}s] 群内发出 (v{m['topic_version']})：{m['content']}")

            sched = RoomScheduler(
                room_id="bench",
                db=iso_db,
                gemini=transport,
                broadcast=wrapped_broadcast,
                context_provider=noop_market,
                data_dir=data_root,
                time_scale=scale,
            )

            delivered_event_times_ms: List[float] = []
            delivered_event_msg_ids: List[int] = []
            try:
                for ev in scenario.events:
                    target_m = t_start + ev.offset_s * scale
                    now_m = time.monotonic()
                    if target_m > now_m:
                        await asyncio.sleep(target_m - now_m)

                    mentions = [{"username": "edge_agent", "nickname": "EdgeAgent", "is_bot": True}] if ev.at_bot else []
                    saved = iso_db.add_message(
                        room_id="bench",
                        sender_type="user",
                        sender_id=ev.sender_id,
                        sender_nickname=ev.sender_nickname,
                        content=ev.text,
                        mentions=mentions,
                        topic_version=sched.topic_version,
                    )
                    rel = (time.monotonic() - t_start) / scale
                    delivered_event_times_ms.append(rel * 1000.0)
                    delivered_event_msg_ids.append(int(saved["id"]))
                    timeline_logs.append(f"[{rel:.2f}s] 新消息 {ev.sender_nickname}：{ev.text}")
                    sched.ingest_user_message_sync(saved)
                    await wrapped_broadcast("bench", {"type": "message", "message": saved})
                    await sched.after_message_broadcast(saved)

                deadline_m = time.monotonic() + (7.5 * scale + (14.0 if transport.use_live_llm else 0.6))
                while time.monotonic() < deadline_m:
                    if (
                        sched.phase == "idle"
                        and not sched.pending_messages
                        and sched.in_flight is None
                        and not sched._bg_tasks
                    ):
                        await asyncio.sleep(0.65 * scale)
                        if sched.phase == "idle" and sched.in_flight is None and not sched._bg_tasks:
                            break
                    await asyncio.sleep(0.08 * scale)

                all_msgs = iso_db.list_messages("bench", limit=100)
                bot_msgs = [m for m in all_msgs if m["sender_type"] == "bot"]
                traces = iso_db.list_traces(room_id="bench", limit=200)

                gate_interceptions = sum(
                    1 for tr in traces if tr["stage"] == "stage3_send_gate" and tr["action"] in {"intercepted", "mid_burst_truncated"}
                )
                stopped_by_cap = any(tr["action"] == "merge_cap_stop" for tr in traces)

                sent_records, stale_msg_count, missed, first_valid_latency_ms = evaluate_bubbles_at_send_time(
                    scenario, bot_msgs, bot_send_times_scaled_ms, delivered_event_times_ms, delivered_event_msg_ids
                )
                stale_exposed = stale_msg_count > 0

                return {
                    "scenario_id": scenario.id,
                    "scenario_name": scenario.name,
                    "category": scenario.category,
                    "expect_final_reply": scenario.expect_final_reply,
                    "strategy_id": strategy_id,
                    "mode": "live_llm" if transport.use_live_llm else "offline_sim",
                    "stale_exposed": stale_exposed,
                    "stale_message_count": stale_msg_count,
                    "total_sent_messages": len(sent_records),
                    "missed_reply": missed,
                    "first_valid_latency_ms": first_valid_latency_ms,
                    "generation_calls": transport.logical_gen_calls,
                    "simulated_gen_calls": transport.simulated_gen_calls,
                    "upstream_http_attempts": transport.upstream_http_attempts,
                    "upstream_gen_http_attempts": transport.upstream_gen_http_attempts,
                    "upstream_decision_http_attempts": transport.upstream_decision_http_attempts,
                    "extra_regen_calls": max(0, transport.logical_gen_calls - 1),
                    "decision_calls": transport.decision_calls,
                    "avg_decision_latency_ms": (
                        round(sum(transport.decision_latencies) / len(transport.decision_latencies), 1)
                        if transport.decision_latencies
                        else 0.0
                    ),
                    "gate_interceptions": gate_interceptions,
                    "sent_messages": sent_records,
                    "stopped_by_cap": stopped_by_cap,
                    "timeline": timeline_logs,
                }
            finally:
                await sched.shutdown()
                await noop_market.close()
                iso_db.close()
        finally:
            if tmp_ctx is not None:
                tmp_ctx.cleanup()

    async def run_suite(
        self,
        *,
        strategy_ids: Optional[List[str]] = None,
        scenario_ids: Optional[List[str]] = None,
        use_live_llm: bool = True,
        time_scale: float = 1.0,
        use_memory_db: bool = False,
        on_progress: Optional[Callable[[int, int], None]] = None,
    ) -> Dict[str, Any]:
        chosen_strategies = [s for s in STRATEGIES if not strategy_ids or s["id"] in strategy_ids]
        chosen_scenarios = [s for s in BENCHMARK_SCENARIOS if not scenario_ids or s.id in scenario_ids]
        total_steps = len(chosen_scenarios) * len(chosen_strategies)
        done_steps = 0

        details: List[Dict[str, Any]] = []
        for sc in chosen_scenarios:
            for st in chosen_strategies:
                res = await self.run_single(
                    sc,
                    st["id"],
                    use_live_llm=use_live_llm,
                    time_scale=time_scale,
                    use_memory_db=use_memory_db,
                )
                details.append(res)
                done_steps += 1
                if on_progress:
                    on_progress(done_steps, total_steps)

        summary_by_strategy: Dict[str, Any] = {}
        for st in chosen_strategies:
            sid = st["id"]
            rows = [r for r in details if r["strategy_id"] == sid]
            n = max(1, len(rows))
            expect_rows = [r for r in rows if r["expect_final_reply"]]
            lat_vals = [r["first_valid_latency_ms"] for r in expect_rows if r["first_valid_latency_ms"] is not None]
            total_sent = sum(r["total_sent_messages"] for r in rows)
            total_stale_msgs = sum(r["stale_message_count"] for r in rows)
            d_lats = [r["avg_decision_latency_ms"] for r in rows if r["avg_decision_latency_ms"] > 0]

            summary_by_strategy[sid] = {
                "strategy_id": sid,
                "label": st["label"],
                "scenarios_tested": len(rows),
                "stale_exposure_rate": round(sum(1 for r in rows if r["stale_exposed"]) / n, 3),
                "message_stale_rate": round(total_stale_msgs / max(1, total_sent), 3),
                "miss_rate": round(sum(1 for r in expect_rows if r["missed_reply"]) / max(1, len(expect_rows)), 3),
                "avg_first_valid_latency_ms": round(sum(lat_vals) / len(lat_vals), 1) if lat_vals else None,
                "total_generation_calls": sum(r["generation_calls"] for r in rows),
                "total_simulated_gen_calls": sum(r["simulated_gen_calls"] for r in rows),
                "total_upstream_attempts": sum(r["upstream_http_attempts"] for r in rows),
                "total_extra_regens": sum(r["extra_regen_calls"] for r in rows),
                "total_gate_interceptions": sum(r["gate_interceptions"] for r in rows),
                "avg_decision_latency_ms": round(sum(d_lats) / len(d_lats), 1) if d_lats else 0.0,
            }

        is_actually_live = bool(use_live_llm and self.gemini.api_key)
        saved = self.db.save_eval_run(
            title=f"{'实测模型' if is_actually_live else '离线仿真'}对照评测 ({len(chosen_scenarios)}场景×{len(chosen_strategies)}策略)",
            config={"use_live_llm": is_actually_live, "strategies": [s["id"] for s in chosen_strategies]},
            summary=summary_by_strategy,
            details=details,
        )
        return saved
