"""Async Gemini API client for Decisions API (v1beta/decisions) and Interactions API (v1beta/interactions)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence
import asyncio
import httpx
import json
import math
import re
import time


GEMINI_BASE_URL = "https://generativelanguage.googleapis.com"
SUPPORTED_IMAGE_MIMES = {"image/png", "image/jpeg", "image/webp"}
_SECRET_SCRUB_RE = re.compile(
    r"(?:AIza[0-9A-Za-z_\-]{16,}|AQ\.[0-9A-Za-z_\-\.]{16,}|ya29\.[0-9A-Za-z_\-\.]{16,}|"
    r"(?i:bearer\s+\S+)|(?i:x-goog-api-key['\"\s:=]+\S+))"
)

_KNOWN_RPC_STATUSES = frozenset(
    {
        "INVALID_ARGUMENT",
        "FAILED_PRECONDITION",
        "OUT_OF_RANGE",
        "UNAUTHENTICATED",
        "PERMISSION_DENIED",
        "NOT_FOUND",
        "ABORTED",
        "ALREADY_EXISTS",
        "RESOURCE_EXHAUSTED",
        "CANCELLED",
        "DATA_LOSS",
        "UNKNOWN",
        "INTERNAL",
        "UNIMPLEMENTED",
        "UNAVAILABLE",
        "DEADLINE_EXCEEDED",
    }
)
_KNOWN_INTERACTION_STATUSES = frozenset({"in_progress", "requires_action", "failed", "cancelled", "incomplete"})
_SAFE_ASCII_TOKENS = _KNOWN_RPC_STATUSES | _KNOWN_INTERACTION_STATUSES | {
    "UPSTREAM_ERROR",
    "unexpected_status",
    "gemini-decision-1",
    "gemini-3.5-flash-lite",
    "gemini-4-hydrogen",
    "gemini-embedding-2",
    "gemini-embedding-001",
}


def sanitize_upstream_error(raw: str) -> str:
    """Scrub API keys, query tokens, and unknown long ASCII credentials while keeping readable error context."""
    if not raw:
        return "上游服务请求失败"
    cleaned = _SECRET_SCRUB_RE.sub("[REDACTED]", raw)
    cleaned = re.sub(r"([?&](?:key|token|secret|password|sig|auth)=)[^&\s]+", r"\1[REDACTED]", cleaned, flags=re.IGNORECASE)

    def _scrub_tok(m: re.Match[str]) -> str:
        tok = m.group(0)
        core = tok.strip("()[]{}.,:;\"'")
        if core in _SAFE_ASCII_TOKENS or re.fullmatch(r"CODE_[1-5]\d{2}", core):
            return tok
        return "[REDACTED]"

    cleaned = re.sub(r"[\x21-\x7e]{14,}", _scrub_tok, cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:180] or "上游服务请求失败"


def _safe_nonneg_int(val: Any) -> int:
    if isinstance(val, bool):
        return 0
    if isinstance(val, int):
        return max(0, val)
    if isinstance(val, float) and val.is_integer():
        return max(0, int(val))
    if isinstance(val, str):
        s = val.strip()
        if s.isascii() and s.isdigit():
            return int(s)
    return 0


def _extract_safe_api_error_code(resp_text: str) -> str:
    try:
        obj = json.loads(resp_text)
        if isinstance(obj, dict) and isinstance(obj.get("error"), dict):
            st = obj["error"].get("status")
            if isinstance(st, str) and st in _KNOWN_RPC_STATUSES:
                return st
            code = obj["error"].get("code")
            if isinstance(code, int) and not isinstance(code, bool) and 100 <= code <= 599:
                return f"CODE_{code}"
    except Exception:
        pass
    return "UPSTREAM_ERROR"


@dataclass
class DecisionResult:
    answers: Dict[str, Dict[str, Any]]
    input_tokens: int
    latency_ms: float
    raw: Dict[str, Any]


@dataclass
class GenerationResult:
    text: str
    model_used: str
    total_tokens: int
    http_attempts: int
    latency_ms: float
    raw: Dict[str, Any]


@dataclass
class EmbeddingResult:
    vectors: List[List[float]]
    model_used: str
    latency_ms: float


class GeminiService:
    """Persistent connection-pooled client for Gemini Decisions + Interactions REST APIs."""

    def __init__(self, api_key: str) -> None:
        self.api_key = api_key
        self._client: Optional[httpx.AsyncClient] = None
        self._lock = asyncio.Lock()
        self.total_http_requests: int = 0

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            async with self._lock:
                if self._client is None or self._client.is_closed:
                    self._client = httpx.AsyncClient(
                        base_url=GEMINI_BASE_URL,
                        timeout=httpx.Timeout(connect=8.0, read=28.0, write=10.0, pool=8.0),
                        limits=httpx.Limits(max_keepalive_connections=12, max_connections=24, keepalive_expiry=60.0),
                    )
        return self._client

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    @staticmethod
    def build_multimodal_input(text: str, inline_images: Sequence[Dict[str, str]] = ()) -> Any:
        valid_imgs = [
            {"type": "image", "data": img["base64"], "mime_type": img["mime_type"]}
            for img in (inline_images or [])
            if img.get("base64") and img.get("mime_type") in SUPPORTED_IMAGE_MIMES
        ]
        if not valid_imgs:
            return text
        return [{"type": "text", "text": text}, *valid_imgs]

    async def decide(
        self,
        *,
        shared_text: str,
        questions: Dict[str, Dict[str, Any]],
        inline_images: Sequence[Dict[str, str]] = (),
        model: str = "gemini-decision-1",
        on_attempt: Optional[Callable[[], None]] = None,
    ) -> DecisionResult:
        if not self.api_key:
            raise RuntimeError("GEMINI_API_KEY 未配置")
        try:
            client = await self._get_client()
            payload = {
                "model": model,
                "input": self.build_multimodal_input(shared_text, inline_images),
                "questions": questions,
            }
            self.total_http_requests += 1
            if on_attempt:
                on_attempt()
            t0 = time.perf_counter()
            resp = await client.post(
                "/v1beta/decisions",
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": self.api_key,
                },
                content=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            )
            latency_ms = (time.perf_counter() - t0) * 1000.0
            if resp.status_code >= 400:
                raise RuntimeError(f"Decisions API HTTP {resp.status_code} ({_extract_safe_api_error_code(resp.text)})")
            data = resp.json()
            if not isinstance(data, dict):
                raise RuntimeError("Decisions API 响应格式异常")
            raw_answers = data.get("answers")
            usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            tok_raw = usage.get("total_input_tokens") if usage.get("total_input_tokens") is not None else usage.get("total_tokens")
            return DecisionResult(
                answers=raw_answers if isinstance(raw_answers, dict) else {},
                input_tokens=_safe_nonneg_int(tok_raw),
                latency_ms=round(latency_ms, 1),
                raw=data,
            )
        except asyncio.CancelledError:
            raise
        except httpx.TimeoutException:
            raise RuntimeError("Decisions API 请求超时") from None
        except httpx.HTTPError:
            raise RuntimeError("Decisions API 网络连接异常") from None
        except RuntimeError:
            raise
        except Exception:
            raise RuntimeError("Decisions API 响应格式异常") from None

    @staticmethod
    def _extract_output_text(data: Dict[str, Any]) -> str:
        out_txt = data.get("output_text")
        if isinstance(out_txt, str) and out_txt.strip():
            return out_txt.strip()
        texts: List[str] = []
        steps = data.get("steps")
        if isinstance(steps, list):
            for step in steps:
                if isinstance(step, dict) and step.get("type") == "model_output":
                    parts = step.get("content")
                    if isinstance(parts, list):
                        for part in parts:
                            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                                texts.append(part["text"])
        if texts:
            return "".join(texts).strip()
        outputs = data.get("outputs")
        if isinstance(outputs, list):
            for out in outputs:
                if isinstance(out, dict) and out.get("type") == "text" and isinstance(out.get("text"), str):
                    texts.append(out["text"])
        return "".join(texts).strip()

    async def generate(
        self,
        *,
        prompt_text: str,
        system_instruction: Optional[str] = None,
        inline_images: Sequence[Dict[str, str]] = (),
        model: str = "gemini-4-hydrogen",
        fallback_model: Optional[str] = "gemini-3.5-flash-lite",
        temperature: float = 0.7,
        max_output_tokens: int = 260,
        on_attempt: Optional[Callable[[], None]] = None,
    ) -> GenerationResult:
        if not self.api_key:
            raise RuntimeError("GEMINI_API_KEY 未配置")

        models_to_try = [model]
        if fallback_model and fallback_model != model:
            models_to_try.append(fallback_model)

        last_err: Optional[Exception] = None
        attempts = 0
        for idx, m in enumerate(models_to_try):
            attempts += 1
            self.total_http_requests += 1
            if on_attempt:
                on_attempt()
            gen_cfg: Dict[str, Any] = {
                "temperature": temperature,
                "max_output_tokens": max_output_tokens,
            }
            if m.startswith("gemini-4-"):
                gen_cfg["thinking_level"] = "low"
                gen_cfg["max_output_tokens"] = max(max_output_tokens, 2048)
            body: Dict[str, Any] = {
                "model": m,
                "input": self.build_multimodal_input(prompt_text, inline_images),
                "store": False,
                "generation_config": gen_cfg,
            }
            if system_instruction:
                body["system_instruction"] = system_instruction

            t0 = time.perf_counter()
            try:
                client = await self._get_client()
                resp = await client.post(
                    "/v1beta/interactions",
                    headers={
                        "Content-Type": "application/json",
                        "x-goog-api-key": self.api_key,
                    },
                    content=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                )
                latency_ms = (time.perf_counter() - t0) * 1000.0
                if resp.status_code in {429, 500, 502, 503, 504} and idx + 1 < len(models_to_try):
                    last_err = RuntimeError(f"Interactions API ({m}) HTTP {resp.status_code} ({_extract_safe_api_error_code(resp.text)})")
                    continue
                if resp.status_code >= 400:
                    raise RuntimeError(f"Interactions API ({m}) HTTP {resp.status_code} ({_extract_safe_api_error_code(resp.text)})")
                data = resp.json()
                if not isinstance(data, dict):
                    raise RuntimeError(f"Interactions API ({m}) 响应格式异常")
                raw_status = data.get("status")
                if raw_status != "completed":
                    safe_st = raw_status if isinstance(raw_status, str) and raw_status in _KNOWN_INTERACTION_STATUSES else "unexpected_status"
                    err_msg = f"Interactions API ({m}) 返回非完成状态 ({safe_st})"
                    if idx + 1 < len(models_to_try):
                        last_err = RuntimeError(err_msg)
                        continue
                    raise RuntimeError(err_msg)
                text = self._extract_output_text(data)
                if not text:
                    err_msg = f"Interactions API ({m}) 返回空文本输出"
                    if idx + 1 < len(models_to_try):
                        last_err = RuntimeError(err_msg)
                        continue
                    raise RuntimeError(err_msg)
                usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                return GenerationResult(
                    text=text,
                    model_used=m,
                    total_tokens=_safe_nonneg_int(usage.get("total_tokens")),
                    http_attempts=attempts,
                    latency_ms=round(latency_ms, 1),
                    raw=data,
                )
            except asyncio.CancelledError:
                raise
            except httpx.TimeoutException:
                last_err = RuntimeError(f"Interactions API ({m}) 请求超时")
            except httpx.HTTPError:
                last_err = RuntimeError(f"Interactions API ({m}) 网络连接异常")
            except RuntimeError as exc:
                last_err = exc
            except Exception:
                last_err = RuntimeError(f"Interactions API ({m}) 响应格式异常")
            if idx + 1 >= len(models_to_try):
                break
        raise (last_err or RuntimeError("生成调用失败")) from None

    @staticmethod
    def _validate_and_normalize_vector(raw_vals: Any, expected_dim: int) -> List[float]:
        if not isinstance(raw_vals, list) or len(raw_vals) != expected_dim:
            raise RuntimeError("Embedding API 返回向量维度异常")
        vec: List[float] = []
        sq_sum = 0.0
        for v in raw_vals:
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise RuntimeError("Embedding API 返回非数值向量元素")
            fv = float(v)
            if not math.isfinite(fv):
                raise RuntimeError("Embedding API 返回非法浮点向量")
            vec.append(fv)
            sq_sum += fv * fv
        norm = math.sqrt(sq_sum)
        if norm < 1e-6 or not math.isfinite(norm):
            raise RuntimeError("Embedding API 返回零向量")
        if abs(norm - 1.0) > 1e-3:
            inv = 1.0 / norm
            vec = [x * inv for x in vec]
        return vec

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        model: str = "gemini-embedding-2",
        output_dimensionality: int = 768,
        timeout_s: Optional[float] = None,
    ) -> EmbeddingResult:
        """Compute L2-normalized embeddings via Gemini REST embedContent / batchEmbedContents."""
        if not self.api_key:
            raise RuntimeError("GEMINI_API_KEY 未配置")
        items = [str(t or "").strip() for t in texts]
        if not items or any(not x for x in items):
            raise ValueError("待向量化文本不能为空")

        client = await self._get_client()
        model_resource = model if model.startswith("models/") else f"models/{model}"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key,
        }
        req_timeout = httpx.Timeout(timeout_s) if timeout_s is not None else None
        self.total_http_requests += 1
        t0 = time.perf_counter()
        try:
            if len(items) == 1:
                payload: Dict[str, Any] = {
                    "model": model_resource,
                    "content": {"parts": [{"text": items[0]}]},
                    "outputDimensionality": int(output_dimensionality),
                }
                resp = await client.post(
                    f"/v1beta/{model_resource}:embedContent",
                    headers=headers,
                    content=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    timeout=req_timeout,
                )
            else:
                payload = {
                    "requests": [
                        {
                            "model": model_resource,
                            "content": {"parts": [{"text": txt}]},
                            "outputDimensionality": int(output_dimensionality),
                        }
                        for txt in items
                    ]
                }
                resp = await client.post(
                    f"/v1beta/{model_resource}:batchEmbedContents",
                    headers=headers,
                    content=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    timeout=req_timeout,
                )

            latency_ms = (time.perf_counter() - t0) * 1000.0
            if resp.status_code >= 400:
                raise RuntimeError(f"Embedding API ({model}) HTTP {resp.status_code} ({_extract_safe_api_error_code(resp.text)})")
            data = resp.json()
            if not isinstance(data, dict):
                raise RuntimeError("Embedding API 响应格式异常")

            if len(items) == 1:
                emb_obj = data.get("embedding")
                raw_vals = emb_obj.get("values") if isinstance(emb_obj, dict) else None
                vectors = [self._validate_and_normalize_vector(raw_vals, int(output_dimensionality))]
            else:
                emb_list = data.get("embeddings")
                if not isinstance(emb_list, list) or len(emb_list) != len(items):
                    raise RuntimeError("Embedding API 批量返回数量不匹配")
                vectors = [
                    self._validate_and_normalize_vector(
                        item.get("values") if isinstance(item, dict) else None,
                        int(output_dimensionality),
                    )
                    for item in emb_list
                ]
            return EmbeddingResult(vectors=vectors, model_used=model, latency_ms=round(latency_ms, 1))
        except asyncio.CancelledError:
            raise
        except httpx.TimeoutException:
            raise RuntimeError(f"Embedding API ({model}) 请求超时") from None
        except httpx.HTTPError:
            raise RuntimeError(f"Embedding API ({model}) 网络连接异常") from None
        except RuntimeError:
            raise
        except Exception:
            raise RuntimeError(f"Embedding API ({model}) 响应格式异常") from None
