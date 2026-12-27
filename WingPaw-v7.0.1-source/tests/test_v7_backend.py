# -*- coding: utf-8 -*-
"""v7.0 后端增量离线测试（GOUJUN_LLM_MOCK=1，不触网、不碰真实 data/、不动用户 exe）。

运行：.venv/Scripts/python tests/test_v7_backend.py
旧 52 项回归仍在 tests/test_backend.py，本文件只测 v7 新增/变更。
按模块分段追加：M1 配置与版本门控 → M4 话题 → M3 房间（见 test_v7_room.py / test_relay.py）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ["GOUJUN_DATA_DIR"] = tempfile.mkdtemp(prefix="gj_v7_test_")
os.environ["GOUJUN_LLM_MOCK"] = "1"
for leak in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL", "OPENAI_PROXY"):
    os.environ.pop(leak, None)
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402

client = TestClient(main.app)
DATA = main.DATA_DIR
PASSED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"[FAIL] {name} {detail}")
    PASSED.append(name)
    print(f"[ok] {name}")


# ---------------------------------------------------------------- M1. 版本门控与配置增量

r = client.get("/api/health").json()
check("m1.health.module7", r["ok"] and r["module"] == 7, str(r))

cfg = client.get("/api/config").json()
check(
    "m1.config.defaults",
    cfg["relay_url"] == "" and cfg["connect_mode"] == "local"
    and cfg["quiet_start"] == "22:00" and cfg["quiet_end"] == "08:00"
    and cfg["tray_minimize"] is False and cfg["fallback_optin"] is False,
    str(cfg),
)
check("m1.config.legacy-fields", cfg["base_url"] and "has_api_key" in cfg and "mock_mode" in cfg)

# 旧 config.json（只有 v6 字段）升级：缺字段补默认，不报错
main._write_json(main.CONFIG_FILE, {"base_url": "https://old.example/v1", "model": "old-model", "mock_mode": True})
cfg = client.get("/api/config").json()
check("m1.config.upgrade", cfg["model"] == "old-model" and cfg["connect_mode"] == "local" and cfg["quiet_start"] == "22:00", str(cfg))

r = client.post("/api/config", json={"connect_mode": "relay", "relay_url": "https://relay.example.com/", "tray_minimize": True})
check("m1.config.post.v7", r.status_code == 200 and r.json()["config"]["connect_mode"] == "relay"
      and r.json()["config"]["relay_url"] == "https://relay.example.com" and r.json()["config"]["tray_minimize"] is True, r.text[:200])
raw = json.loads((DATA / "config.json").read_text(encoding="utf-8"))
check("m1.config.persisted", raw["connect_mode"] == "relay" and raw["relay_url"] == "https://relay.example.com" and raw["tray_minimize"] is True)

r = client.post("/api/config", json={"quiet_start": "23:30", "quiet_end": "07:00", "fallback_optin": True}).json()
check("m1.config.quiet", r["config"]["quiet_start"] == "23:30" and r["config"]["quiet_end"] == "07:00" and r["config"]["fallback_optin"] is True)

check("m1.config.bad-relay", client.post("/api/config", json={"relay_url": "ftp://bad"}).status_code == 400)
check("m1.config.bad-quiet", client.post("/api/config", json={"quiet_start": "25:00"}).status_code == 400)
check("m1.config.bad-mode", client.post("/api/config", json={"connect_mode": "bogus"}).status_code == 422)
check("m1.config.extra-forbid", client.post("/api/config", json={"unknown_field": 1}).status_code == 422)
# 非法值落盘后读取时归一化回默认（坏配置不带崩功能）
main._write_json(main.CONFIG_FILE, {**raw, "connect_mode": "weird", "quiet_start": "99:99"})
cfg = client.get("/api/config").json()
check("m1.config.normalize", cfg["connect_mode"] == "local" and cfg["quiet_start"] == "22:00", str(cfg))
# 恢复 mock 配置供后续模块使用
client.post("/api/config", json={"mock_mode": True, "connect_mode": "local", "relay_url": "", "tray_minimize": False, "fallback_optin": False})

print(f"\nM1 通过：{len(PASSED)} 项")