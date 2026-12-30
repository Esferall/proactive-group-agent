"""Reply postprocessing: kaomoji protection, multi-bubble splitting, typing rhythm pacing, and group quote selection."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple
import random
import re


@dataclass(frozen=True)
class ReplyBubble:
    text: str
    delay_seconds: float
    quote_msg_id: Optional[int] = None


_STAGE_BRACKET_RE = re.compile(r"[（(](?:笑|微笑|叹气|挠头|擦汗|小声|沉默|思考|点头|摇头|扶额)[^）)]{0,12}[）)]")
_KAOMOJI_RE = re.compile(
    r"("
    r"[(\[（【]"
    r"[^()\[\]（）【】]*?"
    r"[^\u4e00-\u9fa5a-zA-Z0-9\s]"
    r"[^()\[\]（）【】]*?"
    r"[)\]）】]"
    r")"
    r"|"
    r"([▼▽・ᴥω･﹏^><≧≦￣｀´∀ヮДд︿﹀へ｡ﾟ╥╯╰︶︹•⁄]{2,15})"
)
_QUOTE_CHARS = {'"', "'", "“", "”", "‘", "’", "「", "」", "『", "』"}
_SEPARATORS = {"，", ",", "。", "！", "!", "？", "?", "；", ";", "\n"}


def protect_kaomoji(text: str) -> Tuple[str, Dict[str, str]]:
    matches = _KAOMOJI_RE.findall(text)
    mapping: Dict[str, str] = {}
    for m in matches:
        km = m[0] or m[1]
        key = f"__KM_{len(mapping)}__"
        text = text.replace(km, key, 1)
        mapping[key] = km
    return text, mapping


def recover_kaomoji(text: str, mapping: Dict[str, str]) -> str:
    for k, v in mapping.items():
        text = text.replace(k, v)
    return text


def split_reply_text(
    raw_text: str,
    *,
    splitter_enable: bool = True,
    max_bubbles: int = 3,
    typing_speed_cps: float = 6.5,
    quote_msg_id: Optional[int] = None,
    simulate_first_typing: bool = False,
    already_elapsed_s: float = 0.0,
    rng: Optional[random.Random] = None,
) -> List[ReplyBubble]:
    """Split generated reply into natural group-chat bubbles with realistic typing intervals."""
    picker = rng or random
    cleaned = _STAGE_BRACKET_RE.sub("", (raw_text or "").strip())
    cleaned = re.sub(r"^(?:EdgeAgent|AI|助手)\s*[:：]\s*", "", cleaned, flags=re.IGNORECASE).strip()
    if not cleaned:
        return []

    cps = max(3.0, float(typing_speed_cps))

    def _first_delay(char_len: int) -> float:
        if not simulate_first_typing:
            return 0.0
        ideal = 0.65 + (char_len / cps)
        rem = ideal - max(0.0, already_elapsed_s * 0.55)
        return round(min(2.6, max(0.55, rem + picker.uniform(-0.1, 0.25))), 2)

    if not splitter_enable or max_bubbles <= 1 or len(cleaned) <= 16:
        cleaned_single = cleaned.rstrip("。.")
        txt0 = cleaned_single or cleaned
        return [ReplyBubble(text=txt0, delay_seconds=_first_delay(len(txt0)), quote_msg_id=quote_msg_id)]

    protected, km_map = protect_kaomoji(cleaned)
    inside_quote = False
    quote_ch = ""
    raw_parts: List[Tuple[str, str]] = []
    buf = ""
    n = len(protected)
    for i, ch in enumerate(protected):
        if ch in _QUOTE_CHARS:
            if not inside_quote:
                inside_quote = True
                quote_ch = ch
            elif ch == quote_ch or ch in {'"', "”", "’", "」", "』"}:
                inside_quote = False
                quote_ch = ""
            buf += ch
            continue

        if ch in _SEPARATORS and not inside_quote:
            if ch in {",", "."} and 0 < i < n - 1 and protected[i - 1].isdigit() and protected[i + 1].isdigit():
                buf += ch
                continue
            if buf.strip():
                raw_parts.append((buf.strip(), ch))
            buf = ""
        else:
            buf += ch
    if buf.strip():
        raw_parts.append((buf.strip(), ""))

    if not raw_parts:
        raw_parts = [(protected.strip(), "")]

    merged: List[str] = []
    idx = 0
    while idx < len(raw_parts):
        seg, sep = raw_parts[idx]
        keep_punct = sep if sep in {"？", "?", "！", "!"} else ""
        piece = seg + keep_punct
        if idx + 1 < len(raw_parts) and (len(seg) < 8 or picker.random() < 0.35) and sep not in {"\n", "？", "?", "！", "!"}:
            nxt_seg, nxt_sep = raw_parts[idx + 1]
            nxt_punct = nxt_sep if nxt_sep in {"？", "?", "！", "!"} else ""
            joiner = "，" if sep in {"，", ","} else " "
            merged.append(f"{piece}{joiner}{nxt_seg}{nxt_punct}".strip())
            idx += 2
        else:
            merged.append(piece)
            idx += 1

    while len(merged) > max_bubbles:
        tail = merged.pop()
        merged[-1] = f"{merged[-1]}，{tail}"

    recovered = [recover_kaomoji(s, km_map).strip(" ，,") for s in merged if s.strip(" ，,")]
    out: List[ReplyBubble] = []
    for i, txt in enumerate(recovered):
        if i == 0:
            delay = _first_delay(len(txt))
        else:
            delay = min(3.2, max(0.85, 0.35 + (len(txt) / cps) + picker.uniform(-0.1, 0.25)))
        out.append(
            ReplyBubble(
                text=txt,
                delay_seconds=round(delay, 2),
                quote_msg_id=quote_msg_id if i == 0 else None,
            )
        )
    return out


def compute_group_quote_decision(
    *,
    frequency: str,
    target_distance: int,
    target_text_length: int,
    previous_sender_self: bool,
    previous_seconds: float,
    explicit_mention_or_reply: bool = False,
    rng: Optional[random.Random] = None,
) -> Tuple[bool, float, str]:
    """Compute adaptive reply-quote probability based on intervening message distance."""
    if frequency == "never":
        return False, 0.0, "配置为 never，不引用"
    if target_distance >= 3:
        prob = 0.88 if frequency == "often" else 0.68
    else:
        if target_text_length == 0:
            base = 0.012 if previous_sender_self else 0.025
        elif previous_sender_self:
            base = 0.012 if previous_seconds <= 3 else 0.078
        else:
            base = 0.21 if target_text_length <= 50 else 0.086
        mult = 0.5 if target_distance == 0 else (1.0 if target_distance <= 2 else 1.35)
        if explicit_mention_or_reply and target_distance >= 1:
            mult *= 1.8
        prob = min(1.0, base * (2.0 if frequency == "often" else 1.0) * mult)

    picker = rng or random
    use_quote = picker.random() < prob
    reason = f"间隔 {target_distance} 条，引用概率 {prob:.2f} -> {'引用' if use_quote else '直接发'}"
    return use_quote, round(prob, 3), reason
