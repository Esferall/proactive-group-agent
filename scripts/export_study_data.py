"""One-click local script to pull online group-chat study logs & precomputed report metrics from GCP VM."""

from __future__ import annotations

from datetime import datetime
import io
import json
from pathlib import Path
import zipfile
import httpx

from scripts.deploy_vm import find_env_path, load_env

CSRF = {"X-Requested-With": "PGA-Web"}


def main() -> int:
    project_root = Path(__file__).resolve().parent.parent
    env_path = find_env_path(project_root)
    env = load_env(env_path)
    base = f"https://{env['GCP_VM_HOST'].strip()}"

    out_dir = project_root / "exports" / datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)

    with httpx.Client(base_url=base, timeout=30.0, trust_env=False) as client:
        r_login = client.post(
            "/api/auth/login",
            json={"username": "admin", "password": env["ADMIN_PASSWORD"]},
            headers=CSRF,
        )
        r_login.raise_for_status()

        r_zip = client.get("/api/monitor/export", params={"format": "zip"})
        r_zip.raise_for_status()

        zip_path = out_dir / "study_export.zip"
        zip_path.write_bytes(r_zip.content)
        with zipfile.ZipFile(io.BytesIO(r_zip.content), "r") as zf:
            zf.extractall(out_dir)

        client.post("/api/auth/logout", headers=CSRF)

    summary = json.loads((out_dir / "summary_metrics.json").read_text(encoding="utf-8"))
    print(f"已导出线上群聊实验数据至：{out_dir}")
    print(json.dumps(summary["message_stats"], ensure_ascii=False, indent=2))
    print("Stage 1 统计：", json.dumps(summary["stage1_pre_generation"], ensure_ascii=False))
    print("Stage 2 统计：", json.dumps(summary["stage2_in_flight_scheduling"], ensure_ascii=False))
    print("Stage 3 统计：", json.dumps(summary["stage3_send_gate_and_generation"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
