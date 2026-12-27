# -*- coding: utf-8 -*-
"""真实网关冒烟：截图转写 → 三态 → 入库 → 文本转写。

需要环境变量 ORBIT_KEY 与 ORBIT_BASE（都不写入任何文件，仓库里不保存网关地址和密钥）。
ORBIT_MODEL 可选，默认 claude-opus-5-5。

运行：ORBIT_KEY=... ORBIT_BASE=https://你的网关/v1 .venv/Scripts/python tests/smoke_real_gateway.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KEY = os.environ.get("ORBIT_KEY", "")
BASE = os.environ.get("ORBIT_BASE", "").rstrip("/")
if not KEY or not BASE:
    raise SystemExit("缺少 ORBIT_KEY 或 ORBIT_BASE")
TMP = tempfile.mkdtemp(prefix="gj_smoke_")
os.environ["GOUJUN_DATA_DIR"] = TMP
os.environ["OPENAI_API_KEY"] = KEY
os.environ["OPENAI_BASE_URL"] = BASE
os.environ["OPENAI_MODEL"] = os.environ.get("ORBIT_MODEL", "claude-opus-5-5")
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402

client = TestClient(main.app)
sys.stdout.reconfigure(encoding="utf-8")
try:
    cfg = client.get("/api/config").json()
    print("config:", cfg["base_url"], "model:", cfg["model"], "has_key:", cfg["has_api_key"])

    models = client.post("/api/models", json={}).json()
    print(f"models: {models.get('count')} 个 ->", models.get("models", [])[:5], models.get("warning", ""))

    test = client.post("/api/config/test", json={}).json()
    print("config/test:", test)

    big = ROOT / "spike-phase0"
    files = [("images", ("big1.jpg", (big / "big1.jpg").read_bytes(), "image/jpeg")),
             ("images", ("big2.jpg", (big / "big2.jpg").read_bytes(), "image/jpeg"))]
    meta = json.dumps([{"w": 1200, "h": 1500}, {"w": 1200, "h": 1500}])
    r = client.post("/api/transcribe", files=files, data={"meta": meta})
    print("transcribe status:", r.status_code)
    p = r.json()
    print("  count:", p.get("count"), "chat_type:", p.get("chat_type"), "time_sources:", p.get("time_sources"))
    print("  usage:", p.get("usage"), "warnings:", p.get("warnings"))
    msgs = p.get("messages") or []
    print("  first:", json.dumps(msgs[:2], ensure_ascii=False))
    print("  last :", json.dumps(msgs[-1:], ensure_ascii=False))
    seq_ok = sum(1 for m in msgs if m["content"].startswith("图"))
    print(f"  顺序标签 {seq_ok}/{len(msgs)}；显式时间条: ", [m["date_text"] + " " + m["time_text"] for m in msgs if m["time_source"] == "explicit"])

    if msgs:
        body = {"messages": [{k: m[k] for k in ("time", "content", "is_self", "time_source")} for m in msgs],
                "mode": "append", "source": "screenshot", "chat_type": p["chat_type"]}
        r2 = client.post("/api/import_structured", json=body)
        print("import_structured:", r2.status_code, json.dumps(r2.json().get("stats"), ensure_ascii=False)[:300])
        r3 = client.post("/api/import_structured", json=body)
        print("import again (dedupe):", json.dumps(r3.json().get("stats"), ensure_ascii=False)[:200])

    r = client.post("/api/transcribe", json={"text": "小王 21:30\n明天一起吃饭吗\n我 21:31\n好呀，老地方见\n小王 21:32\n行"})
    p = r.json()
    print("text transcribe:", r.status_code, p.get("count"), p.get("time_sources"), p.get("usage"))
    for m in p.get("messages", []):
        print("  ", m["side"], m["time_source"], m["date_text"], m["time_text"], m["content"])
finally:
    shutil.rmtree(TMP, ignore_errors=True)
    print("临时数据目录已清理")
