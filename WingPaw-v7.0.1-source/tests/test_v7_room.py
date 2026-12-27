# -*- coding: utf-8 -*-
"""v7.0 M3 客户端房间层 · 单实例离线测试。

进程内起一个真实中继（uvicorn 线程），用 TestClient（with 上下文保持单一事件循环，
后台 WS/心跳/pump 协程才能跨请求存活）驱动本地后端。不触外网、不碰真实 data/、不动用户 exe。
双实例全链路（自动应答/终检/确认/求交/solo）见 tests/test_room_integration.py。

运行：.venv/Scripts/python tests/test_v7_room.py
"""
from __future__ import annotations

import json
import os
from datetime import date, timedelta
FRIDAY=(date.today()+timedelta(days=(4-date.today().weekday())%7 or 7)).isoformat()
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ["GOUJUN_DATA_DIR"] = tempfile.mkdtemp(prefix="gj_room_test_")
os.environ["GOUJUN_LLM_MOCK"] = "1"
os.environ["GOUJUN_RELAY_HOST"] = "127.0.0.1"      # 回环绑定，避免 Windows 防火墙弹窗
os.environ["GOUJUN_SOLO_TIMEOUT"] = "2"
os.environ["GOUJUN_ROOM_RECONNECT_TRIES"] = "1"
for leak in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL", "OPENAI_PROXY"):
    os.environ.pop(leak, None)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


LAN_PORT = free_port()
os.environ["GOUJUN_RELAY_PORT"] = str(LAN_PORT)    # 内嵌 LAN 中继用这个空闲端口
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402
import relay as relay_mod  # noqa: E402

PASSED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"[FAIL] {name} {detail}")
    PASSED.append(name)
    print(f"[ok] {name}")


def start_relay():
    config = uvicorn.Config(relay_mod.create_app(), host="127.0.0.1", port=0, log_config=None,
                            access_log=False, lifespan="on", loop="asyncio", http="h11")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="room-test-relay", daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError("测试中继未就绪")
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, thread, f"http://127.0.0.1:{port}"


CARD = {"time_slots": [{"date": FRIDAY, "slot": "eve"}], "diet_avoid": [],
        "max_budget": None, "noise": None, "explicit_any": None}


def wait_state(client, pred, timeout=8):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get("/api/room/state")
        if r.status_code == 200 and pred(r.json()):
            return r.json()
        time.sleep(0.1)
    raise AssertionError(f"等待房间状态超时：{client.get('/api/room/state').text[:300]}")


server, thread, relay_base = start_relay()
DATA = main.DATA_DIR

# ---------------------------------------------------------------- 邀请口令编解码（纯函数）

invite = main._build_invite(relay_base, "AB2CDEFG", "0" * 32)
check("m3.invite.prefix", invite.startswith("WP2:") and "=" not in invite, invite[:40])
parsed = main._parse_invite(invite)
check("m3.invite.roundtrip", parsed == {"relay_url": relay_base, "room_code": "AB2CDEFG", "join_secret": "0" * 32}, str(parsed))
for bad in ("", "WP1:xxx", "WP2:!!!notbase64!!!"):
    try:
        main._parse_invite(bad)
        check(f"m3.invite.bad[{bad[:12]}]", False, "未拒绝")
    except main.HTTPException as exc:
        check(f"m3.invite.bad[{bad[:12]}]", exc.status_code == 400)
try:
    main._parse_invite(main._build_invite("ftp://bad", "AB2CDEFG", "0" * 32))
    check("m3.invite.bad-relay", False)
except main.HTTPException as exc:
    check("m3.invite.bad-relay", exc.status_code == 400)

# ---------------------------------------------------------------- LAN IP 枚举（过滤虚拟网段）

ips = main._lan_ipv4s()
check("m3.lan_ips.shape", all(set(x) == {"ip", "label"} for x in ips), str(ips)[:200])
check("m3.lan_ips.no-virtual", all(not x["ip"].startswith(("198.18.", "198.19.", "127.", "169.254.")) for x in ips), str(ips))

# ---------------------------------------------------------------- 房间接口（with 保持后台协程存活）

with TestClient(main.app) as client:
    check("m3.state.no-room.404", client.get("/api/room/state").status_code == 404)
    check("m3.create.bad-relay.400", client.post("/api/room/create", json={"relay_url": "ftp://bad"}).status_code == 400)
    check("m3.create.unreachable.502", client.post("/api/room/create", json={"relay_url": "http://127.0.0.1:1"}).status_code == 502)
    check("m3.create.extra-forbid", client.post("/api/room/create", json={"bogus": 1}).status_code == 422)

    r = client.post("/api/room/create", json={"relay_url": relay_base})
    check("m3.create.ok", r.status_code == 200, r.text[:200])
    d = r.json()
    check("m3.create.shape", d["ok"] and d["role"] == "a" and d["phase"] == "waiting"
          and len(d["room_code"]) == 8 and len(d["join_secret"]) == 32
          and d["invite_token"].startswith("WP2:") and d["relay_url"] == relay_base, str(d)[:300])
    check("m3.create.invite-parse", main._parse_invite(d["invite_token"])["room_code"] == d["room_code"])
    check("m3.create.no-token-leak", "token" not in d and d["join_secret"] != d.get("token"), str(d.keys()))

    st = wait_state(client, lambda s: s["phase"] == "waiting")
    check("m3.state.waiting-shape", st["ok"] and st["code"] == d["room_code"] and st["role"] == "a"
          and st["ready"] == {"a": False, "b": False} and st["verdict"] == {"a": None, "b": None}
          and st["confirm"] == {"a": False, "b": False} and st["fallback_optin"] == {"a": False, "b": False}
          and st["fallback_armed"] is False and st["dialogue"] == [] and st["proposal"] is None
          and st["source"] is None and st["cycle"] == 0 and st["terminal_reason"] is None, str(st)[:400])
    check("m3.state.peer-online", st["peer_online"] is False)   # b 还没加入

    # 就绪栅栏：未保存授权卡 → 400
    check("m3.ready.gate.400", client.post("/api/room/ready", json={"ready": True}).status_code == 400
          and client.post("/api/room/ready", json={"ready": True}).json()["detail"] == "请先保存我的偏好")
    check("m3.profile.save", client.post("/api/profile/a", json=CARD).status_code == 200)
    r = client.post("/api/room/ready", json={"ready": True})
    check("m3.ready.ok", r.status_code == 200 and r.json()["ready"]["a"] is True, r.text[:200])
    st = wait_state(client, lambda s: s["ready"]["a"] is True)
    check("m3.ready.mirror", st["ready"] == {"a": True, "b": False})

    # start 仲裁：对方未就绪 → 409 peer_not_ready
    r = client.post("/api/negotiate", json={"mode": "relay"})
    check("m3.negotiate.peer-not-ready", r.status_code == 409 and r.json()["detail"] == "peer_not_ready", r.text[:200])

    # 求交双确认第一段：未披露 → 400；披露后单边 opt-in 不 armed
    check("m3.fallback.disclosure.400", client.post("/api/room/fallback_optin", json={"enabled": True}).status_code == 400
          and client.post("/api/room/fallback_optin", json={"enabled": True}).json()["detail"] == "请先确认披露文案")
    r = client.post("/api/room/fallback_optin", json={"enabled": True, "disclosed": True})
    check("m3.fallback.single-side", r.status_code == 200 and r.json()["fallback_optin"]["a"] is True
          and r.json()["fallback_armed"] is False, r.text[:200])
    # armed 前可撤回
    r = client.post("/api/room/fallback_optin", json={"enabled": False, "disclosed": True})
    check("m3.fallback.revoke", r.status_code == 200 and r.json()["fallback_optin"]["a"] is False, r.text[:200])

    # 离开：镜像清除 + 404
    r = client.post("/api/room/leave")
    check("m3.leave", r.status_code == 200 and r.json()["phase"] == "aborted", r.text[:200])
    check("m3.leave.state.404", client.get("/api/room/state").status_code == 404)
    check("m3.leave.memory-cleared", "room" not in json.loads((DATA / "memory.json").read_text(encoding="utf-8")))

    # ---- 加入路径：用中继 REST 直接建 a 房，本地后端以 b 加入 ----
    async def make_a():
        async with httpx.AsyncClient(timeout=8, trust_env=False) as h:
            return (await h.post(f"{relay_base}/rooms", headers={"X-WingPaw-Protocol":"2"})).json()
    import asyncio
    a_data = asyncio.run(make_a())
    a_invite = main._build_invite(relay_base, a_data["room_code"], a_data["join_secret"])
    r = client.post("/api/room/join", json={"invite_token": a_invite})
    check("m3.join.ok", r.status_code == 200 and r.json()["role"] == "b"
          and r.json()["room_code"] == a_data["room_code"] and r.json()["peer_online"] is True, r.text[:200])
    check("m3.join.uses-personal", client.get("/api/state?side=a").json()["profile"]["updated_at"] is not None)
    check("m3.join.no-second-card", client.post("/api/profile/b", json=CARD).status_code == 409)
    check("m3.join.ready-ok", client.post("/api/room/ready", json={"ready": True}).json()["ready"]["b"] is True)
    r = client.post("/api/negotiate", json={"mode": "relay"})
    check("m3.join.not-creator", r.status_code == 409 and r.json()["detail"] == "not_creator", r.text[:200])
    client.post("/api/room/leave")

    # 加入错误码（bad-secret 用一个全新的 waiting 房，避免复用已焚毁的房）
    fresh = asyncio.run(make_a())
    check("m3.join.bad-invite.400", client.post("/api/room/join", json={"invite_token": "WP1:bad"}).status_code == 400)
    check("m3.join.bad-secret.403", client.post("/api/room/join", json={
        "room_code": fresh["room_code"], "join_secret": "f" * 32, "relay_url": relay_base}).status_code == 403)
    check("m3.join.missing-room.404", client.post("/api/room/join", json={
        "room_code": "ZZZZZZZZ", "join_secret": "0" * 32, "relay_url": relay_base}).status_code == 404)
    check("m3.join.bad-code.400", client.post("/api/room/join", json={
        "room_code": "bad", "join_secret": "0" * 32, "relay_url": relay_base}).status_code == 400)

    # ---- 重启恢复：非终态镜像 + 无令牌 → 诚实 aborted ----
    main._write_json(main.MEMORY_FILE, {"room": {"code": "AB2CDEFG", "role": "a", "relay_url": relay_base,
                                                 "phase": "negotiating", "cycle": 0, "peer_online": True,
                                                 "ready": {"a": True, "b": True}, "verdict": {"a": None, "b": None},
                                                 "confirm": {"a": False, "b": False}, "fallback_optin": {"a": False, "b": False},
                                                 "fallback_armed": False, "seq": 5, "dialogue": [], "proposal": None,
                                                 "source": None, "rounds_completed": 2, "terminal_reason": None}})
    st = client.get("/api/room/state").json()
    check("m3.restart.aborted", st["phase"] == "aborted" and st["proposal"] is None
          and "令牌已失效" in st["terminal_reason"], str(st)[:300])
    client.post("/api/room/leave")

    # ---- LAN 房主：内嵌中继单例 + lan_ips/lan_port ----
    r = client.post("/api/room/create", json={"host_lan": True, "lan_ip": "127.0.0.1"})
    check("m3.host_lan.ok", r.status_code == 200, r.text[:300])
    d = r.json()
    check("m3.host_lan.shape", d["relay_url"] == f"http://127.0.0.1:{LAN_PORT}" and d["lan_port"] == LAN_PORT
          and isinstance(d["lan_ips"], list) and d["role"] == "a", str(d)[:300])
    check("m3.host_lan.singleton", main._lan_relay["server"] is not None and main._lan_relay["port"] == LAN_PORT)
    # 内嵌中继可达
    async def lan_health():
        async with httpx.AsyncClient(timeout=5, trust_env=False) as h:
            return (await h.get(f"http://127.0.0.1:{LAN_PORT}/health")).json()
    hh = asyncio.run(lan_health())
    check("m3.host_lan.relay-health", hh["ok"] and hh["service"] == "wingpaw-relay", str(hh))
    client.post("/api/room/leave")
    check("m3.host_lan.not-killed", main._lan_relay["server"] is not None)   # 离开房间不杀中继线程

    lan_thread = main._lan_relay['thread']

check('m3.host_lan.stopped', not lan_thread.is_alive() and main._lan_relay['server'] is None)
server.should_exit = True
thread.join(timeout=3)
check('m3.external.stopped', not thread.is_alive())


async def check_races():
    from unittest.mock import patch

    room = main._RoomClient('http://127.0.0.1', 'AB2CDEFG', 'a', 'test')
    room.connected = True
    room.mirror['ready']['a'] = True
    entered, release = asyncio.Event(), asyncio.Event()

    async def first_turn(*args):
        entered.set()
        await asyncio.wait_for(release.wait(), 3)

    async def rejected(reason):
        try:
            await main._negotiate_relay(None)
        except main.HTTPException as exc:
            return exc.status_code == 409 and exc.detail == reason
        return False

    with patch.object(main, '_room', room), patch.object(main, '_start_first_turn', side_effect=first_turn) as start:
        check('m3.unready.no-turn', await rejected('peer_not_ready') and start.await_count == 0)
        room.mirror['ready']['b'] = True
        room.mirror['peer_online'] = True
        task = asyncio.create_task(main._negotiate_relay(None))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            check('m3.concurrent.start', await rejected('already_started') and start.await_count == 1)
        finally:
            release.set()
            result = await task
            check('m3.start.accepted', result.status_code == 202 and room.mirror['phase'] == 'waiting')
            await asyncio.gather(*room._tasks)
        check('m3.start.released', not room.starting)

    def presence(seq, online):
        room._apply_env({'type':'presence', 'seq':seq, 'payload':{'online':{'b':online}}})

    room.mirror.update(phase='negotiating', peer_online=True, seq=11)
    presence(10, False)
    check('m3.old-presence.ignored', room.mirror['peer_online'])
    presence(12, False)
    room._trigger_solo()
    check('m3.offline.draft', room.solo and room.mirror['source'] == 'solo')
    presence(13, True)
    check('m3.online.withdraw', not room.solo and room.mirror['source'] is None
          and room.mirror['proposal'] is None and main._read_json(main.MEMORY_FILE, {}).get('proposal') is None)


asyncio.run(check_races())
print(f"\nM3 单实例房间测试通过：{len(PASSED)} 项")