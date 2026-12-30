"""Password hashing, unified password policy, and session token helpers."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from typing import Optional, Tuple

TOKEN_TTL_SECONDS = 7 * 86400  # 7 days

WEAK_PASSWORDS = {
    "",
    "password",
    "password123",
    "123456",
    "12345678",
    "123456789",
    "qwerty123",
    "admin",
    "admin123",
    "admin888",
    "group2026",
    "admin2026",
    "ubiq2026",
}


def validate_password_strength(password: str, username: str = "") -> Optional[str]:
    """Return error message if password violates strength policy, else None."""
    pw = password or ""
    if len(pw) < 8:
        return "密码长度至少 8 位"
    if len(pw) > 128:
        return "密码长度不能超过 128 位"
    low = pw.lower()
    if low in WEAK_PASSWORDS:
        return "不能使用常见默认弱口令"
    if low.startswith(("changeme", "your_", "placeholder", "example_")):
        return "不能使用示例占位口令，请替换为独立强口令"
    uname = (username or "").strip().lower()
    if uname and len(uname) >= 3 and low == uname:
        return "密码不能与账号名相同"
    has_alpha = any(ch.isalpha() for ch in pw)
    has_digit = any(ch.isdigit() for ch in pw)
    if not (has_alpha and has_digit):
        return "密码需同时包含字母和数字"
    return None


def hash_password(password: str, *, salt_hex: str | None = None) -> str:
    salt = bytes.fromhex(salt_hex) if salt_hex else os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 210_000)
    return f"pbkdf2_sha256${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, salt_hex, _dk_hex = stored_hash.split("$", 2)
        if algo != "pbkdf2_sha256":
            return False
        candidate = hash_password(password, salt_hex=salt_hex)
        return hmac.compare_digest(candidate, stored_hash)
    except Exception:
        return False


def generate_session_token() -> Tuple[str, float, float]:
    now = time.time()
    return secrets.token_urlsafe(32), now, now + TOKEN_TTL_SECONDS
