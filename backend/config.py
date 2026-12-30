"""Environment and validated runtime configuration management."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List
import os


VALID_DEBOUNCE_MODES = {"off", "fast", "natural", "steady"}
VALID_STRATEGIES = {"direct_send", "cancel_on_any", "selective_three_stage"}
VALID_DECISION_MODES = {"gemini_decision_1", "rule_fast"}
VALID_QUOTE_FREQS = {"never", "occasionally", "often"}
ALLOWED_MODELS = {
    "gemini-3.5-flash-lite",
    "gemini-4-hydrogen",
    "gemini-4-argon",
    "gemini-4-neon",
}


def _load_dotenv_file(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def _clamp_float(val: Any, default: float, lo: float, hi: float) -> float:
    try:
        num = float(val)
        if num != num:
            return default
        return max(lo, min(hi, num))
    except (TypeError, ValueError):
        return default


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        if isinstance(val, bool):
            return default
        return max(lo, min(hi, int(val)))
    except (TypeError, ValueError):
        return default


def _parse_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        if val != val:
            return default
        return bool(val)
    if isinstance(val, str):
        s = val.strip().lower()
        if s in {"1", "true", "yes", "on"}:
            return True
        if s in {"0", "false", "no", "off"}:
            return False
    return default


@dataclass
class BotRuntimeConfig:
    """Validated, hot-editable bot persona, three-stage scheduling, and reply postprocessing parameters."""

    bot_username: str = "edge_agent"
    bot_nickname: str = "EdgeAgent"
    bot_avatar_color: str = "#0284c7"
    persona_prompt: str = (
        "你是课程研学小组群聊里的协作助手“EdgeAgent”，负责协助小组成员确认日程地点、讨论实验方案与日常沟通。\n"
        "回复准则：\n"
        "1. 像真实小组同伴一样简短、口语化、直接切入重点（单次通常一两句，10~60字），不使用 Markdown 标题、加粗或客服套话；\n"
        "2. 当群友在途补充或修改了时间、地点、议程或对象时，严格以最新信息为准，不重复已被否决的旧结论；\n"
        "3. 开放群聊中若无明确信息缺口或正在进行私人闲聊，保持克制不强行插话。"
    )
    decision_model: str = "gemini-decision-1"
    generation_model: str = "gemini-4-hydrogen"
    fallback_generation_model: str = "gemini-3.5-flash-lite"

    debounce_mode: str = "fast"
    open_floor_threshold: float = 0.56
    interject_threshold: float = 0.78
    sys1_random_prob: float = 0.0
    enable_proactive_thoughts: bool = True

    scheduling_strategy: str = "selective_three_stage"
    decision_mode: str = "gemini_decision_1"
    mutation_threshold: float = 0.55
    merge_window_seconds: float = 1.6
    max_wait_seconds: float = 7.5

    splitter_enable: bool = True
    max_split_bubbles: int = 3
    typing_speed_cps: float = 6.5
    quote_frequency: str = "occasionally"
    pass_images_to_model: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "BotRuntimeConfig":
        d = raw or {}
        base = cls()
        nick = str(d.get("bot_nickname", base.bot_nickname)).strip()[:24] or base.bot_nickname
        color = str(d.get("bot_avatar_color", base.bot_avatar_color)).strip()[:16] or base.bot_avatar_color
        persona = str(d.get("persona_prompt", base.persona_prompt)).strip()[:4000] or base.persona_prompt
        gen_m = str(d.get("generation_model", base.generation_model)).strip()
        if gen_m not in ALLOWED_MODELS:
            gen_m = base.generation_model
        fb_m = str(d.get("fallback_generation_model", base.fallback_generation_model)).strip()
        if fb_m not in ALLOWED_MODELS:
            fb_m = base.fallback_generation_model

        deb = str(d.get("debounce_mode", base.debounce_mode)).strip()
        if deb not in VALID_DEBOUNCE_MODES:
            deb = base.debounce_mode
        strat = str(d.get("scheduling_strategy", base.scheduling_strategy)).strip()
        if strat not in VALID_STRATEGIES:
            strat = base.scheduling_strategy
        dmode = str(d.get("decision_mode", base.decision_mode)).strip()
        if dmode not in VALID_DECISION_MODES:
            dmode = base.decision_mode
        qfreq = str(d.get("quote_frequency", base.quote_frequency)).strip()
        if qfreq not in VALID_QUOTE_FREQS:
            qfreq = base.quote_frequency

        open_th = _clamp_float(d.get("open_floor_threshold"), base.open_floor_threshold, 0.05, 0.98)
        inter_default = max(base.interject_threshold, open_th)
        inter_th = _clamp_float(d.get("interject_threshold"), inter_default, max(open_th, 0.10), 0.99)
        merge_w = _clamp_float(d.get("merge_window_seconds"), base.merge_window_seconds, 0.25, 6.0)
        max_default = max(base.max_wait_seconds, merge_w + 0.5)
        max_w = _clamp_float(d.get("max_wait_seconds"), max_default, max(merge_w + 0.5, 1.5), 30.0)

        return cls(
            bot_username=base.bot_username,
            bot_nickname=nick,
            bot_avatar_color=color,
            persona_prompt=persona,
            decision_model="gemini-decision-1",
            generation_model=gen_m,
            fallback_generation_model=fb_m,
            debounce_mode=deb,
            open_floor_threshold=open_th,
            interject_threshold=inter_th,
            sys1_random_prob=_clamp_float(d.get("sys1_random_prob"), base.sys1_random_prob, 0.0, 0.5),
            enable_proactive_thoughts=_parse_bool(d.get("enable_proactive_thoughts"), base.enable_proactive_thoughts),
            scheduling_strategy=strat,
            decision_mode=dmode,
            mutation_threshold=_clamp_float(d.get("mutation_threshold"), base.mutation_threshold, 0.15, 0.95),
            merge_window_seconds=merge_w,
            max_wait_seconds=max_w,
            splitter_enable=_parse_bool(d.get("splitter_enable"), base.splitter_enable),
            max_split_bubbles=_clamp_int(d.get("max_split_bubbles"), base.max_split_bubbles, 1, 5),
            typing_speed_cps=_clamp_float(d.get("typing_speed_cps"), base.typing_speed_cps, 3.0, 30.0),
            quote_frequency=qfreq,
            pass_images_to_model=_parse_bool(d.get("pass_images_to_model"), base.pass_images_to_model),
        )


class EnvSettings:
    """Static environment settings loaded from .env or OS env."""

    def __init__(self, base_dir: Path | None = None, *, memory_only: bool = False) -> None:
        env_app_root = os.environ.get("APP_ROOT", "").strip()
        default_root = Path(env_app_root) if env_app_root else Path(__file__).resolve().parent.parent
        self.project_root = (base_dir or default_root).resolve()
        parent_env = self.project_root.parent / ".env"
        local_env = self.project_root / ".env"
        merged: Dict[str, str] = {}
        merged.update(_load_dotenv_file(parent_env))
        merged.update(_load_dotenv_file(local_env))

        def _get(k: str, default: str = "") -> str:
            return os.environ.get(k) or merged.get(k, default)

        self.gemini_api_key: str = _get("GEMINI_API_KEY", "")
        self.production_mode: bool = _get("PRODUCTION_MODE", "0").lower() in {"1", "true", "yes"}
        self.rotate_seed_passwords: bool = _get("ROTATE_SEED_PASSWORDS", "0").lower() in {"1", "true", "yes"}

        self.data_dir: Path = Path(_get("DATA_DIR", str(self.project_root / "data"))).resolve()
        if memory_only:
            self.db_path: Path = Path(":memory:")
        else:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            (self.data_dir / "media").mkdir(parents=True, exist_ok=True)
            self.db_path = self.data_dir / "app.sqlite3"

        self.seed_passwords: Dict[str, str] = {
            "user1": _get("USER1_PASSWORD", ""),
            "user2": _get("USER2_PASSWORD", ""),
            "user3": _get("USER3_PASSWORD", ""),
            "user4": _get("USER4_PASSWORD", ""),
            "admin": _get("ADMIN_PASSWORD", ""),
        }

    @property
    def api_key_configured(self) -> bool:
        return len(self.gemini_api_key or "") > 16

    @property
    def available_generation_models(self) -> List[Dict[str, str]]:
        return [
            {"id": "gemini-4-hydrogen", "label": "Gemini 4 Hydrogen（主回复模型·默认）"},
            {"id": "gemini-3.5-flash-lite", "label": "Gemini 3.5 Flash-Lite（极速备用）"},
            {"id": "gemini-4-argon", "label": "Gemini 4 Argon（强推理交互）"},
            {"id": "gemini-4-neon", "label": "Gemini 4 Neon（高速高智商）"},
        ]
