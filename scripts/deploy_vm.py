"""Clean versioned-symlink deployment script for GCP Ubuntu 24.04 VM (Nginx + Let's Encrypt IP HTTPS + systemd)."""

from __future__ import annotations

import argparse
import base64
import gzip
import io
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid

from backend.auth import validate_password_strength

SECRET_RE = re.compile(r"(?:AIza[0-9A-Za-z_\-]{16,}|AQ\.[0-9A-Za-z_\-\.]{16,})")


def find_env_path(project_root: Path) -> Path:
    """Prefer project-root .env (matching README & EnvSettings), falling back to parent .env."""
    local_env = project_root / ".env"
    if local_env.is_file():
        return local_env
    parent_env = project_root.parent / ".env"
    if parent_env.is_file():
        return parent_env
    return local_env


def load_env(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise RuntimeError(f"未找到部署配置文件：{path}")
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def validate_credentials(env: dict[str, str]) -> dict[str, str]:
    api_key = env.get("GEMINI_API_KEY", "").strip()
    if len(api_key) < 20 or api_key.lower().startswith(("your_", "changeme", "placeholder", "example_")):
        raise RuntimeError("GEMINI_API_KEY 缺失、仍为示例占位值或长度异常")

    spec_map = {
        "USER1_PASSWORD": "user1",
        "USER2_PASSWORD": "user2",
        "USER3_PASSWORD": "user3",
        "USER4_PASSWORD": "user4",
        "ADMIN_PASSWORD": "admin",
    }
    passwords: dict[str, str] = {}
    seen: set[str] = set()
    for k, uname in spec_map.items():
        pw = env.get(k, "").strip()
        err = validate_password_strength(pw, uname)
        if err:
            raise RuntimeError(f"{k} ({uname}) 不符合安全口令策略：{err}")
        if pw in seen:
            raise RuntimeError(f"{k} 与其他预置账号共用了相同密码，五个账号必须使用各自独立的凭据")
        seen.add(pw)
        passwords[k] = pw
    return passwords


def scan_frontend_dist(dist_dir: Path, forbidden_literals: list[str]) -> None:
    index_html = dist_dir / "index.html"
    if not index_html.is_file():
        raise RuntimeError(f"前端构建产物缺失：{index_html}，请先执行 npm run build")

    for p in dist_dir.rglob("*"):
        if not p.is_file() or p.suffix.lower() not in {".html", ".js", ".css", ".json", ".map", ".svg"}:
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        if SECRET_RE.search(text):
            raise RuntimeError(f"安全阻断：前端静态产物 {p.name} 检出疑似 API Key 格式字符串")
        for secret in forbidden_literals:
            if secret and len(secret) >= 6 and secret in text:
                raise RuntimeError(f"安全阻断：前端静态产物 {p.name} 包含敏感凭据字面量")
        for legacy in ("group2026", "admin2026", "ubiq2026"):
            if legacy in text:
                raise RuntimeError(f"安全阻断：前端静态产物 {p.name} 残留默认弱口令字面量 {legacy}")


def build_bundle(project_root: Path, forbidden_literals: list[str]) -> bytes:
    dist_dir = project_root / "web" / "dist"
    lock_file = project_root / "requirements.lock"
    if not lock_file.is_file():
        raise RuntimeError(f"缺少哈希锁定依赖文件：{lock_file}")
    scan_frontend_dist(dist_dir, forbidden_literals)

    def _safe_root_tarinfo(ti: tarfile.TarInfo) -> tarfile.TarInfo:
        ti.uid = 0
        ti.gid = 0
        ti.uname = "root"
        ti.gname = "root"
        ti.mode = 0o755 if ti.isdir() else 0o644
        return ti

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        tf.add(project_root / "pyproject.toml", arcname="pyproject.toml", filter=_safe_root_tarinfo)
        tf.add(lock_file, arcname="requirements.lock", filter=_safe_root_tarinfo)
        for p in sorted((project_root / "backend").rglob("*")):
            if "__pycache__" in p.parts or p.suffix in {".pyc", ".pyo"}:
                continue
            arc = str(p.relative_to(project_root)).replace("\\", "/")
            tf.add(p, arcname=arc, filter=_safe_root_tarinfo)
        for p in sorted(dist_dir.rglob("*")):
            arc = str(p.relative_to(project_root)).replace("\\", "/")
            tf.add(p, arcname=arc, filter=_safe_root_tarinfo)
    return buf.getvalue()


def load_snapshot_gzip(snapshot_path: Path) -> tuple[bytes, dict[str, int]]:
    """Consolidate WAL via SQLite backup API, verify integrity, and return gzip-compressed DB bytes + table counts."""
    if not snapshot_path.is_file():
        raise RuntimeError(f"未找到待恢复的数据库快照：{snapshot_path}")

    with tempfile.TemporaryDirectory(prefix="pga_snap_") as tmpdir:
        clean_db = Path(tmpdir) / "app.sqlite3"
        src = sqlite3.connect(f"file:{snapshot_path}?mode=ro", uri=True)
        dst = sqlite3.connect(str(clean_db))
        try:
            src.backup(dst)
        finally:
            src.close()
        try:
            dst.execute("PRAGMA journal_mode=DELETE")
            chk = dst.execute("PRAGMA integrity_check").fetchall()
            if chk != [("ok",)]:
                raise RuntimeError(f"数据库快照完整性校验失败：{chk}")
            counts = {
                "users": int(dst.execute("SELECT COUNT(*) FROM users").fetchone()[0]),
                "messages": int(dst.execute("SELECT COUNT(*) FROM messages").fetchone()[0]),
                "traces": int(dst.execute("SELECT COUNT(*) FROM traces").fetchone()[0]),
                "eval_runs": int(dst.execute("SELECT COUNT(*) FROM eval_runs").fetchone()[0]),
            }
            dst.commit()
        finally:
            dst.close()
        raw_bytes = clean_db.read_bytes()

    return gzip.compress(raw_bytes, compresslevel=6), counts


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Deploy Proactive Group Agent to a GCP Ubuntu 24.04 VM.")
    parser.add_argument("--host", default="", help="Override GCP_VM_HOST from .env")
    parser.add_argument("--user", default="", help="Override GCP_VM_USER from .env")
    parser.add_argument(
        "--restore-snapshot",
        default="",
        help="Explicitly replace remote app.sqlite3 with a verified local SQLite snapshot file",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Run local preflight checks and bundle/snapshot verification without connecting to the remote host",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    project_root = Path(__file__).resolve().parent.parent
    env_path = find_env_path(project_root)
    env_base_dir = env_path.parent
    env = load_env(env_path)

    host = (args.host or env.get("GCP_VM_HOST", "")).strip()
    user = (args.user or env.get("GCP_VM_USER", "")).strip()
    ssh_key = (env_base_dir / env.get("GCP_SSH_KEY_PATH", ".deploy/gcp_vm_ed25519")).resolve()
    api_key = env.get("GEMINI_API_KEY", "").strip()

    if args.check_only:
        missing: list[str] = []
        if len(api_key) < 20 or api_key.lower().startswith(("your_", "changeme", "placeholder", "example_")):
            missing.append("GEMINI_API_KEY (尚未填入新的有效密钥)")
        if not host:
            missing.append("GCP_VM_HOST (新实例创建后填入公网 IP)")
        if not user:
            missing.append("GCP_VM_USER")
        if not ssh_key.is_file():
            missing.append(f"SSH 私钥缺失: {ssh_key}")
        # Validate 5 user passwords independently even if API key is pending
        passwords_check = {
            k: env.get(k, "").strip()
            for k in ("USER1_PASSWORD", "USER2_PASSWORD", "USER3_PASSWORD", "USER4_PASSWORD", "ADMIN_PASSWORD")
        }
        for k, uname in (
            ("USER1_PASSWORD", "user1"),
            ("USER2_PASSWORD", "user2"),
            ("USER3_PASSWORD", "user3"),
            ("USER4_PASSWORD", "user4"),
            ("ADMIN_PASSWORD", "admin"),
        ):
            err = validate_password_strength(passwords_check[k], uname)
            if err:
                missing.append(f"{k}: {err}")
        bundle_bytes = build_bundle(project_root, [api_key, *passwords_check.values()])
        print(f"BUNDLE_OK size={len(bundle_bytes)} bytes ({len(bundle_bytes)/1024:.1f} KB)")
        if args.restore_snapshot:
            snap_gz, snap_counts = load_snapshot_gzip(Path(args.restore_snapshot).resolve())
            print(f"SNAPSHOT_OK gzip_size={len(snap_gz)} bytes ({len(snap_gz)/1024:.1f} KB) counts={snap_counts}")
        print(f"SSH_KEY_OK path={ssh_key} exists={ssh_key.is_file()}")
        print(f"TARGET host={host or '<UNSET>'} user={user or '<UNSET>'}")
        if missing:
            print("PENDING_BEFORE_DEPLOY:")
            for item in missing:
                print(f"  - {item}")
            return 2
        print("PREFLIGHT_ALL_READY")
        return 0

    passwords = validate_credentials(env)
    if not host or not user:
        raise RuntimeError("GCP_VM_HOST 或 GCP_VM_USER 未配置")
    if not ssh_key.is_file():
        raise RuntimeError(f"未找到 SSH 私钥：{ssh_key}")

    rel_id = f"rel-{int(time.time())}-{uuid.uuid4().hex[:6]}"
    bundle_bytes = build_bundle(project_root, [api_key, *passwords.values()])
    bundle_b64 = base64.b64encode(bundle_bytes).decode("ascii")

    snapshot_b64 = ""
    if args.restore_snapshot:
        snap_gz, snap_counts = load_snapshot_gzip(Path(args.restore_snapshot).resolve())
        snapshot_b64 = base64.b64encode(snap_gz).decode("ascii")
        print(f"Loaded verified snapshot ({len(snap_gz)/1024:.1f} KB gzipped): {snap_counts}")

    remote_env_lines = [
        "PRODUCTION_MODE=1",
        "APP_ROOT=/opt/proactive-group-agent/current",
        "DATA_DIR=/var/lib/proactive-group-agent",
        f"GEMINI_API_KEY={api_key}",
        *[f"{k}={v}" for k, v in passwords.items()],
    ]
    remote_env_b64 = base64.b64encode(("\n".join(remote_env_lines) + "\n").encode("utf-8")).decode("ascii")

    systemd_unit = """[Unit]
Description=Proactive Group Agent (Chatroom + 3-Stage Selective Scheduler)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=pga
Group=pga
WorkingDirectory=/opt/proactive-group-agent/current
EnvironmentFile=/etc/proactive-group-agent.env
NoNewPrivileges=true
CapabilityBoundingSet=
AmbientCapabilities=
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/proactive-group-agent
MemoryMax=1400M
ExecStart=/opt/proactive-group-agent/current/.venv/bin/python -m uvicorn --factory backend.app:create_app --host 127.0.0.1 --port 8000 --workers 1 --ws websockets --limit-concurrency 64 --timeout-keep-alive 15 --ws-max-size 65536 --ws-max-queue 16 --ws-per-message-deflate false --ws-ping-interval 20 --ws-ping-timeout 20 --log-level warning --no-access-log
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
"""
    unit_b64 = base64.b64encode(systemd_unit.encode("utf-8")).decode("ascii")

    nginx_http_conf = """log_format pga_redacted '$remote_addr - [$time_local] "$request_method $uri $server_protocol" $status $body_bytes_sent';
limit_conn_zone $binary_remote_addr zone=pga_conn_per_ip:5m;
limit_req_zone $binary_remote_addr zone=pga_api_per_ip:5m rate=12r/s;
limit_req_zone $binary_remote_addr zone=pga_media_per_ip:5m rate=60r/s;
"""
    nginx_http_b64 = base64.b64encode(nginx_http_conf.encode("utf-8")).decode("ascii")

    nginx_bootstrap_80 = """server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _;
    access_log /var/log/nginx/pga_access.log pga_redacted;

    location ^~ /.well-known/acme-challenge/ {
        root /var/www/acme;
        default_type "text/plain";
    }

    location / {
        return 301 https://$host$request_uri;
    }
}
"""
    nginx_bootstrap_b64 = base64.b64encode(nginx_bootstrap_80.encode("utf-8")).decode("ascii")

    nginx_full_tls = f"""server {{
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _;
    access_log /var/log/nginx/pga_access.log pga_redacted;

    location ^~ /.well-known/acme-challenge/ {{
        root /var/www/acme;
        default_type "text/plain";
    }}

    location / {{
        return 301 https://$host$request_uri;
    }}
}}

server {{
    listen 443 ssl http2 default_server;
    listen [::]:443 ssl http2 default_server;
    server_name {host} _;

    ssl_certificate /etc/letsencrypt/live/{host}/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/{host}/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers on;

    access_log /var/log/nginx/pga_access.log pga_redacted;
    client_max_body_size 6m;
    client_body_timeout 10s;
    client_header_timeout 10s;
    keepalive_timeout 20s;
    send_timeout 25s;

    add_header Strict-Transport-Security "max-age=604800" always;
    add_header X-Content-Type-Options "nosniff" always;
    add_header X-Frame-Options "SAMEORIGIN" always;
    add_header Referrer-Policy "strict-origin-when-cross-origin" always;

    limit_conn pga_conn_per_ip 24;

    location = /api/ws {{
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto https;
        proxy_read_timeout 120s;
        proxy_send_timeout 120s;
    }}

    location = /api/media/upload {{
        limit_req zone=pga_api_per_ip burst=8 nodelay;
        proxy_request_buffering off;
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto https;
        proxy_read_timeout 20s;
        proxy_send_timeout 20s;
    }}

    location ^~ /api/media/ {{
        limit_req zone=pga_media_per_ip burst=150 nodelay;
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto https;
        proxy_read_timeout 20s;
    }}

    location ^~ /api/eval/ {{
        limit_req zone=pga_api_per_ip burst=6 nodelay;
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto https;
        proxy_read_timeout 600s;
        send_timeout 600s;
    }}

    location /api/ {{
        limit_req zone=pga_api_per_ip burst=24 nodelay;
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto https;
        proxy_read_timeout 90s;
    }}

    location / {{
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto https;
    }}
}}
"""
    nginx_full_b64 = base64.b64encode(nginx_full_tls.encode("utf-8")).decode("ascii")

    remote_script = f"""#!/usr/bin/env bash
set -euo pipefail
HOST_IP={host!r}
REL_ID={rel_id!r}
STAGE_BASE="/opt/proactive-group-agent"
REL_DIR="${{STAGE_BASE}}/releases/${{REL_ID}}"
DATA_DIR_LIVE="/var/lib/proactive-group-agent"

# 1. Exclusive deploy lock
sudo install -d -m 0755 -o root -g root /var/lock
sudo touch /var/lock/proactive-group-agent-deploy.lock
sudo chown "$(id -u):$(id -g)" /var/lock/proactive-group-agent-deploy.lock
exec 9> /var/lock/proactive-group-agent-deploy.lock
flock -n 9

PREV_REL=""
if sudo test -L "${{STAGE_BASE}}/current" && sudo test -d "${{STAGE_BASE}}/current"; then
    PREV_REL=$(sudo readlink -f "${{STAGE_BASE}}/current" || true)
fi

# 2. System packages & pga service user
NEED_APT=0
for pkg in python3-venv python3-pip nginx curl ca-certificates snapd; do
    STATUS=$(dpkg-query -W -f='${{Status}}' "$pkg" 2>/dev/null || true)
    if [ "$STATUS" != "install ok installed" ]; then
        NEED_APT=1
    fi
done
if [ "$NEED_APT" -eq 1 ]; then
    sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 update -qq
    sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 install -y -qq python3-venv python3-pip nginx curl ca-certificates snapd
fi

if ! id -u pga >/dev/null 2>&1; then
    sudo useradd --system --home-dir "$DATA_DIR_LIVE" --no-create-home --shell /usr/sbin/nologin pga
fi
sudo install -d -m 0700 -o pga -g pga "$DATA_DIR_LIVE" "$DATA_DIR_LIVE/media"

# 3. Extract release & build hash-locked virtualenv in place
sudo install -d -m 0755 -o root -g root "${{STAGE_BASE}}/releases" "$REL_DIR"
echo {bundle_b64!r} | base64 -d | sudo tar --no-same-owner --no-same-permissions -xzf - -C "$REL_DIR"
sudo chown -R root:root "$REL_DIR"
sudo find "$REL_DIR" -type d -exec chmod 0755 {{}} +
sudo find "$REL_DIR" -type f -exec chmod 0644 {{}} +

sudo python3 -m venv "$REL_DIR/.venv"
sudo "$REL_DIR/.venv/bin/python" -m pip install -q --no-cache-dir --require-hashes --no-deps -r "$REL_DIR/requirements.lock"
SITE_PKGS=$(sudo "$REL_DIR/.venv/bin/python" -c "import site; print(site.getsitepackages()[0])")
printf '%s\\n' "$REL_DIR" | sudo tee "$SITE_PKGS/pga.pth" >/dev/null
sudo chmod 0644 "$SITE_PKGS/pga.pth"
sudo chown -R root:root "$REL_DIR/.venv"
sudo chmod -R go-w "$REL_DIR"
sudo "$REL_DIR/.venv/bin/python" -c "import backend.app; print('RELEASE_BUILD_OK', '$REL_ID')"

# 4. Let's Encrypt short-lived public IP TLS certificate via Certbot
if ! sudo test -x /snap/bin/certbot; then
    sudo snap wait system seed.loaded || true
    sudo snap install --classic certbot
fi
sudo ln -sf /snap/bin/certbot /usr/local/bin/certbot
sudo systemctl enable --now snap.certbot.renew.timer

sudo install -d -m 0755 -o root -g root /var/www/acme/.well-known/acme-challenge
sudo install -d -m 0755 -o root -g root /etc/letsencrypt/renewal-hooks/deploy
printf '#!/bin/sh\\nsystemctl reload nginx\\n' | sudo tee /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh >/dev/null
sudo chmod 0755 /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh

echo {nginx_http_b64!r} | base64 -d | sudo tee /etc/nginx/conf.d/pga_limits.conf >/dev/null
sudo rm -f /etc/nginx/sites-enabled/default

CERT_FILE="/etc/letsencrypt/live/${{HOST_IP}}/fullchain.pem"
KEY_FILE="/etc/letsencrypt/live/${{HOST_IP}}/privkey.pem"
if ! sudo test -s "$CERT_FILE" || ! sudo test -s "$KEY_FILE" || ! sudo openssl x509 -checkend 86400 -noout -in "$CERT_FILE" >/dev/null 2>&1; then
    if ! sudo test -s "$CERT_FILE"; then
        echo {nginx_bootstrap_b64!r} | base64 -d | sudo tee /etc/nginx/sites-available/proactive-group-agent >/dev/null
        sudo ln -sf /etc/nginx/sites-available/proactive-group-agent /etc/nginx/sites-enabled/proactive-group-agent
        sudo nginx -t
        sudo systemctl enable --now nginx.service
        sudo systemctl reload nginx.service
    fi
    sudo /snap/bin/certbot certonly --non-interactive --agree-tos --register-unsafely-without-email \\
        --preferred-profile shortlived --webroot -w /var/www/acme --ip-address "$HOST_IP" --keep-until-expiring
fi

# 5. Activate environment, current symlink, systemd service, and Nginx HTTPS site
TMP_ENV=$(sudo mktemp /etc/proactive-group-agent.env.XXXXXX)
sudo chown root:root "$TMP_ENV"
sudo chmod 0600 "$TMP_ENV"
echo {remote_env_b64!r} | base64 -d | sudo tee "$TMP_ENV" >/dev/null
sudo mv -f "$TMP_ENV" /etc/proactive-group-agent.env

sudo ln -sfn "$REL_DIR" "${{STAGE_BASE}}/current.next.$$"
sudo mv -Tf "${{STAGE_BASE}}/current.next.$$" "${{STAGE_BASE}}/current"

echo {unit_b64!r} | base64 -d | sudo tee /etc/systemd/system/proactive-group-agent.service >/dev/null
echo {nginx_full_b64!r} | base64 -d | sudo tee /etc/nginx/sites-available/proactive-group-agent >/dev/null
sudo ln -sf /etc/nginx/sites-available/proactive-group-agent /etc/nginx/sites-enabled/proactive-group-agent
sudo nginx -t

sudo systemctl daemon-reload
sudo systemctl enable proactive-group-agent.service nginx.service >/dev/null
if [ -n {snapshot_b64!r} ]; then
    sudo systemctl stop proactive-group-agent.service || true
    echo {snapshot_b64!r} | base64 -d | gzip -dc | sudo tee "${{DATA_DIR_LIVE}}/app.sqlite3.incoming" >/dev/null
    sudo rm -f "${{DATA_DIR_LIVE}}/app.sqlite3-wal" "${{DATA_DIR_LIVE}}/app.sqlite3-shm"
    sudo mv -f "${{DATA_DIR_LIVE}}/app.sqlite3.incoming" "${{DATA_DIR_LIVE}}/app.sqlite3"
    sudo chown pga:pga "${{DATA_DIR_LIVE}}/app.sqlite3"
    sudo chmod 0600 "${{DATA_DIR_LIVE}}/app.sqlite3"
fi
sudo systemctl restart proactive-group-agent.service
sudo systemctl reload-or-restart nginx.service

# 6. Health check (rollback `current` symlink to previous release if new version fails to come up)
READY=0
for _i in 1 2 3 4 5 6 7 8 9 10 11 12; do
    if curl -fsS "https://${{HOST_IP}}/api/healthz" | grep -q '"ok":true'; then
        READY=1
        break
    fi
    sleep 1
done

if [ "$READY" -ne 1 ]; then
    echo "Health check failed; rolling back current symlink if previous release exists..." >&2
    if [ -n "$PREV_REL" ] && sudo test -d "$PREV_REL"; then
        sudo ln -sfn "$PREV_REL" "${{STAGE_BASE}}/current.rb.$$"
        sudo mv -Tf "${{STAGE_BASE}}/current.rb.$$" "${{STAGE_BASE}}/current"
        sudo systemctl restart proactive-group-agent.service || true
    fi
    sudo journalctl -u proactive-group-agent.service -n 40 --no-pager >&2 || true
    exit 1
fi

REDIR_CODE=$(curl -s -o /dev/null -w "%{{http_code}}" "http://${{HOST_IP}}/")
HTTPS_CODE=$(curl -fsS -o /dev/null -w "%{{http_code}}" "https://${{HOST_IP}}/")
echo "HTTP_80_CODE=$REDIR_CODE TRUSTED_HTTPS_443_CODE=$HTTPS_CODE"
[ "$REDIR_CODE" = "301" ]
[ "$HTTPS_CODE" = "200" ]

ACTIVE_REAL=$(sudo readlink -f "${{STAGE_BASE}}/current" || true)
if [ -n "$ACTIVE_REAL" ]; then
    for old_d in $(sudo ls -1dt "${{STAGE_BASE}}/releases"/* 2>/dev/null | tail -n +3); do
        if [ "$old_d" != "$ACTIVE_REAL" ]; then
            sudo rm -rf "$old_d" || true
        fi
    done
fi

if [ -n {snapshot_b64!r} ]; then
    sudo "$ACTIVE_REAL/.venv/bin/python" -c "import sqlite3; c=sqlite3.connect('${{DATA_DIR_LIVE}}/app.sqlite3'); print('LIVE_DB_COUNTS', {{t: c.execute(f'SELECT COUNT(*) FROM {{t}}').fetchone()[0] for t in ('users','messages','traces','eval_runs')}}); c.close()"
fi
echo "DEPLOY_URL=https://${{HOST_IP}}/?view=lab"
echo "DEPLOY_SUCCESS"
"""

    lf_bytes = remote_script.replace("\r\n", "\n").encode("utf-8")
    proc = subprocess.run(
        [
            "ssh",
            "-i",
            str(ssh_key),
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            "ConnectTimeout=15",
            f"{user}@{host}",
            "bash -s",
        ],
        input=lf_bytes,
        capture_output=True,
    )
    out_txt = proc.stdout.decode("utf-8", errors="replace")
    err_txt = proc.stderr.decode("utf-8", errors="replace")
    if out_txt:
        print(out_txt)
    if proc.returncode != 0 and err_txt:
        print(err_txt, file=sys.stderr)
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
