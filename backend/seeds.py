"""Initial database seeds: study group room and 5 independent accounts."""

from __future__ import annotations

from hashlib import sha256
from typing import Dict
import secrets

from .auth import validate_password_strength
from .config import EnvSettings
from .db import Database


DEFAULT_USER_SPECS = [
    ("user1", "陈默", "#2563eb"),
    ("user2", "林远", "#059669"),
    ("user3", "周明", "#d97706"),
    ("user4", "赵悦", "#7c3aed"),
    ("admin", "观测台", "#e11d48"),
]


def _resolve_seed_passwords(settings: EnvSettings) -> Dict[str, str]:
    resolved: Dict[str, str] = {}
    seen: set[str] = set()
    for uname, _, _ in DEFAULT_USER_SPECS:
        pw = (settings.seed_passwords.get(uname) or "").strip()
        if settings.production_mode:
            err = validate_password_strength(pw, uname)
            if err:
                raise RuntimeError(f"生产环境启动失败：账号 {uname} 凭据不合规（{err}）")
            if pw in seen:
                raise RuntimeError(f"生产环境启动失败：账号 {uname} 与其他预置账号共用了相同密码，请配置独立凭据")
            seen.add(pw)
        else:
            if not pw or validate_password_strength(pw, uname):
                pw = f"Dev_{uname}_{secrets.token_hex(4)}9"
                settings.seed_passwords[uname] = pw
        resolved[uname] = pw
    return resolved


def initialize_seeds(db: Database, settings: EnvSettings) -> None:
    db.ensure_room(
        "main",
        "研学小组 · 异步群聊观测台",
        "普适计算与边缘计算课程原型系统 · 边云三阶段在途选择性调度",
    )

    need_seed = db.count_users() == 0
    if need_seed or settings.rotate_seed_passwords or settings.production_mode:
        pw_map = _resolve_seed_passwords(settings)
        for uname, nick, color in DEFAULT_USER_SPECS:
            fp = sha256(f"{uname}:{pw_map[uname]}".encode("utf-8")).hexdigest()
            fp_key = f"seed_pw_fp:{uname}"
            existing = db.get_user_by_username(uname)
            prev_fp = db.get_kv(fp_key)
            if not existing:
                user_role = "admin" if uname == "admin" else "member"
                db.create_user(uname, pw_map[uname], nick, avatar_color=color, role=user_role)
                db.set_kv(fp_key, fp)
            elif settings.rotate_seed_passwords or (settings.production_mode and prev_fp != fp):
                db.update_user(existing["id"], password=pw_map[uname])
                db.set_kv(fp_key, fp)
