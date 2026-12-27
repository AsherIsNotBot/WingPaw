# -*- coding: utf-8 -*-
"""后端离线回归测试（GOUJUN_LLM_MOCK=1，不触网、不碰真实 data/）。

运行：.venv/Scripts/python tests/test_backend.py
"""
from __future__ import annotations

import asyncio
import json
import os
import struct
import sys
import tempfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ["GOUJUN_DATA_DIR"] = tempfile.mkdtemp(prefix="gj_test_")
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


def png_header(w: int, h: int) -> bytes:
    """只带 IHDR 的 PNG：服务端只读尺寸，离线模式不解码像素。"""

    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(b"\x00" * 10)) + chunk(b"IEND", b"")


# ---------------------------------------------------------------- 1. 健康与配置

r = client.get("/api/health").json()
check("health.ok", r["ok"] and r["mock_mode"] is True and r["llm_configured"] is False, str(r))

cfg = client.get("/api/config").json()
check("config.get.masked", cfg["has_api_key"] is False and cfg["api_key_masked"] == "" and cfg["model"] == "")

r = client.post("/api/config", json={"api_key": "sk-test1234567890", "model": "demo-model", "base_url": "http://127.0.0.1:9/v1/"}).json()
check("config.post", r["ok"] and r["config"]["has_api_key"] and r["config"]["model"] == "demo-model" and r["config"]["base_url"] == "http://127.0.0.1:9/v1")
raw = (DATA / "config.json").read_text(encoding="utf-8")
check("config.key.not.plain", "sk-test1234567890" not in raw, raw[:80])
check("config.key.dpapi", raw.count("enc:") == 1 and json.loads(raw).get("key_protected") is True, "DPAPI 未生效（非 Windows？）")

r = client.post("/api/config", json={"api_key": "sk-***7890"}).json()   # 掩码值不覆盖
check("config.mask.no-overwrite", r["config"]["api_key_masked"].endswith("7890") and client.get("/api/config").json()["has_api_key"])

r = client.post("/api/config", json={"base_url": "ftp://bad"}).json()
check("config.bad.url.rejected", r.get("detail", "").startswith("接口地址"))

r = client.post("/api/config/test", json={}).json()
check("config.test.mock", r["ok"] is True and r.get("mock") is True)

r = client.post("/api/models", json={}).json()
check("models.unreachable.soft-fail", r["models"] == [] and "warning" in r, str(r))

# ---------------------------------------------------------------- 2. 截图转写（离线合成）

files = [("images", ("a.png", png_header(1200, 1500), "image/png")), ("images", ("b.png", png_header(800, 600), "image/png"))]
meta = json.dumps([{"w": 1200, "h": 1500}, {"w": 800, "h": 600}])
r = client.post("/api/transcribe", files=files, data={"meta": meta})
check("transcribe.images.status", r.status_code == 200, r.text[:200])
p = r.json()
check("transcribe.images.count", p["count"] == 6 and p["source"] == "screenshot", str(p["count"]))
check("transcribe.images.three-state", p["time_sources"] == {"explicit": 2, "carried": 4, "fallback": 0}, str(p["time_sources"]))
check("transcribe.images.side", p["messages"][0]["is_self"] is False and p["messages"][1]["is_self"] is True)
check("transcribe.images.no-file", not any(DATA.glob("*.png")), "截图落盘了！")

# 没有 meta 也能从文件头读尺寸；尺寸超预算会被分批（这里只验证不报错）
r = client.post("/api/transcribe", files=[("images", ("c.png", png_header(2400, 3000), "image/png"))])
check("transcribe.images.header-size", r.status_code == 200 and r.json()["count"] == 3, r.text[:200])

r = client.post("/api/transcribe", files=[("images", ("x.bin", b"not-an-image", "application/octet-stream"))])
check("transcribe.reject.non-image", r.status_code == 415)

# ---------------------------------------------------------------- 3. 自由文本：固定行直通 / 自由文本兜底

from datetime import date, timedelta
RECENT = (date.today() - timedelta(days=2)).isoformat()
YESTERDAY = (date.today() - timedelta(days=1)).isoformat()
fixed = f"[{RECENT} 20:04] 我: 咋让ai做特别吊的ppt啊？\n[{RECENT} 20:05] TA: 我大多都是手搓的\n"
r = client.post("/api/transcribe", json={"text": fixed})
p = r.json()
check("transcribe.text.direct", r.status_code == 200 and p["usage"]["mode"] == "direct" and p["count"] == 2, r.text[:200])
check("transcribe.text.direct.explicit", all(m["time_source"] == "explicit" for m in p["messages"]))

r = client.post("/api/transcribe", json={"text": "小王 21:30\n明天一起吃饭吗\n我 21:31\n好呀"})
p = r.json()
check("transcribe.text.llm-mock", r.status_code == 200 and p["count"] == 3 and p["source"] == "paste", r.text[:200])

r = client.post("/api/transcribe", json={"text": "   "})
check("transcribe.text.empty.rejected", r.status_code == 400)

# ---------------------------------------------------------------- 4. 预览确认后入库：追加 / 去重 / 替换

preview = client.post("/api/transcribe", files=files, data={"meta": meta}).json()


def payload(msgs, mode):
    return {
        "messages": [{"time": m["time"], "content": m["content"], "is_self": m["is_self"],
                      "time_source": m["time_source"]} for m in msgs],
        "mode": mode, "source": "screenshot", "chat_type": "private",
    }


r = client.post("/api/import_structured", json=payload(preview["messages"], "append"))
check("import.append.first", r.status_code == 200 and r.json()["stats"]["added"] == 6, r.text[:300])

stored = json.loads((DATA / "memory.json").read_text(encoding="utf-8"))["messages"]
check("import.append.stored", len(stored) == 6 and all("_dt" not in m and "_new" not in m for m in stored)
      and stored[0]["time_source"] == "explicit" and stored[1]["time_source"] == "carried")

r = client.post("/api/import_structured", json=payload(preview["messages"], "append"))
st = r.json()["stats"]
check("import.append.second.dedup", st["added"] == 0 and st["deduped"] == 6 and st["kept"] == 6, str(st))

# 切片重叠：同一句、时间推算 → 放宽去重；同一句但时间确切且不同 → 保留
overlap = [
    {"time": f"{RECENT} 21:30:00", "content": "那家店叫什么来着", "is_self": False, "time_source": "carried"},
    {"time": f"{RECENT} 21:30:00", "content": "那家店叫什么来着", "is_self": False, "time_source": "carried"},
    {"time": f"{RECENT} 21:40:00", "content": "那家店叫什么来着", "is_self": False, "time_source": "explicit"},
    {"time": f"{RECENT} 21:40:00", "content": "那家店叫什么来着，", "is_self": False, "time_source": "explicit"},
]
r = client.post("/api/import_structured", json={"messages": overlap, "mode": "append", "source": "screenshot"})
st = r.json()["stats"]
check("import.append.overlap-dedupe", st["added"] == 2 and st["deduped"] == 2, str(st))

r = client.post("/api/import_structured", json={"messages": [{"time": f"{YESTERDAY} 10:00:00", "content": "新的会话"}], "mode": "replace"})
check("import.replace", r.json()["stats"]["kept"] == 1 and r.json()["stats"]["source"] == "structured")

r = client.post("/api/import_structured", json={"messages": [{"time": f"{YESTERDAY} 10:00:00", "content": "x"}]})
check("import.mode.required", r.status_code == 422)

old = [{"time": "2026-01-01 10:00:00", "content": "很久以前的消息", "time_source": "explicit"},
       {"time": f"{YESTERDAY} 10:00:00", "content": "最近的消息", "time_source": "fallback"}]
r = client.post("/api/import_structured", json={"messages": old, "mode": "append"})
st = r.json()["stats"]
check("import.append.truncate", st["dropped_by_truncate"] == 1 and st["kept"] == 2 and st["time_sources"]["fallback"] == 1, str(st))

r = client.post("/api/import_structured", json={"messages": [{"time": "not-a-time", "content": "x"}], "mode": "append"})
check("import.bad-time", r.status_code == 400)

# ---------------------------------------------------------------- 5. 路径 A（规范文件）仍然可用

body = f"[{RECENT} 20:04] 我: 咋让ai做特别吊的ppt啊？\n[{RECENT} 20:05] TA: 我大多都是手搓的\n".encode("utf-8")
r = client.post("/api/import", content=body)
check("import.path-a", r.status_code == 200 and r.json()["stats"]["kept"] == 2, r.text[:200])

# ---------------------------------------------------------------- 6. 抽取透传 base_time_source（离线 mock）

r = client.post("/api/extract")
check("extract.mock.ok", r.status_code == 200, r.text[:200])
ext = r.json()
check("extract.passthrough", "profile_time_inferred" in ext["stats"] and all("base_time_source" in f for f in ext["foreshadowings"]))

fid = ext['foreshadowings'][0]['id']
ideas = client.post(f'/api/remind/{fid}').json()['openers']
check('topics.two-directions', len(set(ideas)) == 2 and all(' → ' in s for s in ideas))
check('topics.reject-dialogue', not main._topic_ideas({'topics': [{'subject': '考得怎么样？', 'follow_up': '我请你吃饭'}]}))
check('topics.reject-old-format', not main._topic_ideas({'openers': ['考完了吗？']}))

# ---------------------------------------------------------------- 7. 原子写与损坏恢复

target = DATA / "memory.json"
main._write_json(target, {"a": 1})
main._write_json(target, {"a": 2})
check("atomic.write", not (DATA / "memory.json.tmp").exists() and (DATA / "memory.json.bak").exists()
      and json.loads(target.read_text(encoding="utf-8")) == {"a": 2})

target.write_text("{this is not json", encoding="utf-8")
main._data_warnings.clear()
state = client.get("/api/state?side=a").json()
check("corrupt.recovered-from-bak", json.loads((DATA / "memory.json.bak").read_text(encoding="utf-8")) == {"a": 1}
      and any("备份" in w for w in state["data_warnings"]), str(state["data_warnings"]))

target.write_text("{broken", encoding="utf-8")
(DATA / "memory.json.bak").unlink()
main._data_warnings.clear()
r = client.get("/api/state?side=a")
check("corrupt.no-bak", r.status_code == 200 and list(DATA.glob("memory.json.corrupt-*"))
      and any("corrupt" in w for w in r.json()["data_warnings"]))

# ---------------------------------------------------------------- 8. 批次过大自动对半拆批（故障注入）

async def _fake_batch(cfg, images):
    """模拟网关：一批超过 1 块就报"过大"，只有单块能过。"""
    if len(images) > 1:
        raise main._BatchCapacityError("模型接口返回 413")
    n = len(images)
    return {"messages": main._mock_transcribed(n), "chat_type": "private", "dropped": 0,
            "usage": {"prompt_tokens": 100, "completion_tokens": 10, "requests": 1}}


async def _run_split():
    saved = main._vision_batch
    main._vision_batch = _fake_batch
    try:
        imgs = [{"data": b"x", "mime": "image/jpeg", "w": 1200, "h": 1500} for _ in range(4)]
        return await main._vision_with_split({"mock_mode": False}, imgs)
    finally:
        main._vision_batch = saved


result = asyncio.run(_run_split())
check("split.auto.halving", len(result["messages"]) == 12 and result["usage"]["requests"] == 4, str(result["usage"]))


async def _run_always_fail():
    saved = main._vision_batch

    async def _always_fail(cfg, images):
        raise main._BatchCapacityError("模型接口返回 413")

    main._vision_batch = _always_fail
    try:
        await main._vision_with_split({"mock_mode": False}, [{"data": b"x", "mime": "image/jpeg", "w": 1, "h": 1}] * 2)
        return None
    except main.HTTPException as exc:
        return exc.status_code
    finally:
        main._vision_batch = saved


check("split.exhausted.422", asyncio.run(_run_always_fail()) == 422)

# ---------------------------------------------------------------- 9. 旧接口回归

check("due", client.get("/api/due").status_code == 200)
check("negotiate.mock", client.post("/api/negotiate").status_code == 200)

# 自定义候选清单：每行一个，容忍编号；军师提了清单外的场地 → 代码裁判兜底取清单第一项
r = client.post("/api/negotiate", json={"options": "1. 海底捞\n- 看电影\n看电影\n  逛公园  \n"})
check("negotiate.custom.status", r.status_code == 200, r.text[:200])
check("negotiate.custom.options", r.json()["venue_options"] == ["海底捞", "看电影", "逛公园"], str(r.json().get("venue_options")))
check("negotiate.custom.venue", r.json()["proposal"]["venue"] in ("海底捞", "看电影", "逛公园"), r.json()["proposal"]["venue"])
check("negotiate.custom.no-fake-price", r.json()["proposal"]["avg_price"] is None)
sa = client.get("/api/state?side=a").json()
check("state.custom", sa["venue_options"] == ["海底捞", "看电影", "逛公园"] and sa["venue_source"] == "custom" and "other_profile" not in sa)
check("negotiate.builtin.fallback", client.post("/api/negotiate").json()["proposal"]["venue"] in main.VENUE_BY_NAME)

# 宽泛类别 → 模型（离线样例）推荐具体候选 → 裁判只在候选里选；对方底牌不下发给 A 视角
r = client.post("/api/negotiate", json={"categories": ["吃", "玩"]})
p = r.json()
check("negotiate.categories.status", r.status_code == 200, r.text[:200])
check("negotiate.categories.generated", p["venue_source"] == "generated" and p["venue_categories"] == ["吃", "玩"], str(p.get("venue_source")))
check("negotiate.categories.filtered", set(p["venue_options"]) == {"社区火锅店", "家常菜馆", "电影院", "桌游吧"}, str(p["venue_options"]))
check("negotiate.categories.venue-in-candidates", p["proposal"]["venue"] in p["venue_options"], p["proposal"]["venue"])
check("negotiate.categories.price-kept", isinstance(p["proposal"]["avg_price"], int) and p["proposal"]["avg_price"] > 0)
check("confirm", client.post("/api/confirm", json={"side": "a"}).status_code == 200)
check("state.b.no-leak", "foreshadowings" not in client.get("/api/state?side=b").json())
check("index", client.get("/").status_code == 200)

print(f"\n全部通过：{len(PASSED)} 项")
