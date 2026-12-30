"""Bounded image normalization, path-confinement helpers, and optional context provider interface."""

from __future__ import annotations

from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
import base64
import re

from PIL import Image, ImageOps, UnidentifiedImageError

from .config import EnvSettings
from .db import Database

Image.MAX_IMAGE_PIXELS = 25_000_000
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_INLINE_MODEL_IMAGE_BYTES = 1_800_000


def is_safe_path_within(candidate: Path, root: Path) -> bool:
    """Verify resolved path stays strictly inside root and contains no symlink escape."""
    try:
        if candidate.is_symlink():
            return False
        return candidate.resolve().is_relative_to(root.resolve())
    except Exception:
        return False


def is_safe_asset_path(candidate: Path, data_dir: Path) -> bool:
    """Restrict media reads strictly to data_dir/media."""
    return is_safe_path_within(candidate, data_dir / "media")


def resolve_asset_path(stored_path: str, data_dir: Path) -> Optional[Path]:
    """Resolve stored relative asset path safely inside data_dir/media across POSIX and Windows."""
    if not stored_path:
        return None
    norm = stored_path.replace("\\", "/")
    raw_p = Path(stored_path)
    if not raw_p.is_absolute() and not norm.startswith("/"):
        cand = (data_dir / norm).resolve()
    else:
        cand = raw_p.resolve() if raw_p.is_absolute() else Path(norm)
        if not is_safe_asset_path(cand, data_dir):
            parts = [seg for seg in norm.split("/") if seg]
            if len(parts) >= 2 and parts[-2] == "media":
                cand = (data_dir / "media" / parts[-1]).resolve()
    if is_safe_asset_path(cand, data_dir):
        return cand
    return None


def normalize_and_store_image(
    raw_stream: BytesIO | bytes | bytearray,
    *,
    mime_hint: str,
    summary: str,
    db: Database,
    settings: EnvSettings,
) -> Dict[str, Any]:
    """Validate pixel/byte bounds, normalize uploaded image to JPEG/WEBP, and persist relative path."""
    del mime_hint
    if isinstance(raw_stream, BytesIO):
        bio = raw_stream
        nbytes = bio.getbuffer().nbytes
        bio.seek(0)
    else:
        nbytes = len(raw_stream)
        bio = BytesIO(raw_stream)
    if nbytes == 0:
        raise ValueError("空图片内容")
    if nbytes > MAX_UPLOAD_BYTES:
        raise ValueError("单张图片大小不能超过 5MB")

    try:
        raw_ctx = Image.open(bio)
    except Image.DecompressionBombError:
        raise ValueError("图片分辨率超出安全限制") from None
    except (UnidentifiedImageError, OSError):
        raise ValueError("不支持或已损坏的图片格式") from None

    with raw_ctx as raw_im:
        w0, h0 = raw_im.size
        if w0 <= 0 or h0 <= 0 or w0 * h0 > Image.MAX_IMAGE_PIXELS:
            raise ValueError("图片分辨率超出安全限制")
        im = ImageOps.exif_transpose(raw_im)
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
        im.thumbnail((896, 896), Image.Resampling.LANCZOS)
        width, height = im.size
        out_buf = BytesIO()
        if im.mode == "RGBA":
            im.save(out_buf, format="WEBP", quality=85)
            out_mime = "image/webp"
            ext = ".webp"
        else:
            im.save(out_buf, format="JPEG", quality=84, optimize=True)
            out_mime = "image/jpeg"
            ext = ".jpg"
        with out_buf.getbuffer() as out_view:
            digest = sha256(out_view).hexdigest()
            rel_path = f"media/{digest}{ext}"
            target_dir = (settings.data_dir / "media").resolve()
            target_dir.mkdir(parents=True, exist_ok=True)
            fpath = (settings.data_dir / rel_path).resolve()
            if not is_safe_asset_path(fpath, settings.data_dir):
                raise ValueError("非法存储路径")
            if not fpath.exists():
                fpath.write_bytes(out_view)
            saved_len = out_view.nbytes

    db.save_media_asset(
        sha256=digest,
        mime_type=out_mime,
        file_path=rel_path,
        width=width,
        height=height,
        byte_size=saved_len,
        summary=summary,
    )
    return {
        "sha256": digest,
        "mime_type": out_mime,
        "width": width,
        "height": height,
        "summary": summary or "图片",
        "url": f"/api/media/{digest}",
    }


def load_inline_image_for_gemini(sha256_key: str, db: Database, data_dir: Path) -> Optional[Dict[str, str]]:
    """Safely load raster image from data_dir/media after stat size verification."""
    if not sha256_key or not re.fullmatch(r"[0-9a-f]{64}", str(sha256_key)):
        return None
    asset = db.get_media_asset(sha256_key)
    if not asset:
        return None
    p = resolve_asset_path(asset["file_path"], data_dir)
    if p is None or not p.is_file():
        return None
    mime = asset["mime_type"]
    if mime == "image/svg+xml":
        return None
    try:
        st_size = p.stat().st_size
    except OSError:
        return None
    if st_size <= 0 or st_size > MAX_INLINE_MODEL_IMAGE_BYTES:
        return None
    raw = p.read_bytes()
    if len(raw) > MAX_INLINE_MODEL_IMAGE_BYTES:
        return None
    if mime in {"image/jpeg", "image/png", "image/webp"}:
        return {"mime_type": mime, "base64": base64.b64encode(raw).decode("ascii")}
    try:
        with Image.open(BytesIO(raw)) as im:
            frame = im.convert("RGB")
            frame.thumbnail((512, 512))
            buf = BytesIO()
            frame.save(buf, format="JPEG", quality=82)
            return {"mime_type": "image/jpeg", "base64": base64.b64encode(buf.getvalue()).decode("ascii")}
    except Exception:
        return None


class ContextProvider:
    """Optional external context hook injected into RoomScheduler (default no-op)."""

    async def build_context_for_messages(self, texts: Sequence[str]) -> Tuple[str, List[Dict[str, Any]]]:
        del texts
        return "", []

    async def close(self) -> None:
        return None
