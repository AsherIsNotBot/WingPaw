# -*- coding: utf-8 -*-
"""WingPaw Relay 协议级离线测试（进程内起真实 uvicorn + websockets 客户端，不触外网）。

运行：.venv/Scripts/python tests/test_relay.py
覆盖：配对/限速/令牌反查、就绪栅栏、expected_turn 仅仲裁 turn、并发栅栏（verdict/confirm/
fallback_ready/accept_sets）、幂等、金额与白名单审计、在线 veto→续谈≤2→no_agreement、
双确认求交→intersection、accept_sets 不广播给对端（隐私审计）、leave 焚房、poll 回放。
"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
import uvicorn  # noqa: E402
import websockets  # noqa: E402

import relay as relay_mod  # noqa: E402

PASSED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"[FAIL] {name} {detail}")
    PASSED.append(name)
    print(f"[ok] {name}")


CATALOG = {
    "names": ["安静咖啡馆", "粤菜轻食小馆", "川菜火锅"],
    "meta": {
        "安静咖啡馆": {"venue_type": "安静咖啡馆", "avg_price": 60, "noise": "quiet", "diet_flags": []},
        "粤菜轻食小馆": {"venue_type": "粤菜轻食小馆", "avg_price": 85, "noise": "quiet", "diet_flags": []},
        "川菜火锅": {"venue_type": "川菜火锅", "avg_price": 110, "noise": "noisy", "diet_flags": ["spicy", "high_fat"]},
    },
}
from datetime import date, timedelta
from planning import public_slot, window
MON,TUE,WED = [(date.today()+timedelta(days=(7-date.today().weekday())+i)).isoformat() for i in range(3)]
PROP = {"date": MON, "weekday": "周一", "slot": "eve", "start_time": "19:00",
        "end_time": "21:00", "venue": "安静咖啡馆", "avg_price": 60, "noise": "quiet"}


def start_server():
    config = uvicorn.Config(relay_mod.app, host="127.0.0.1", port=0, log_config=None,
                            access_log=False, lifespan="on")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="relay-test", daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError("relay 测试服务未就绪")
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, thread, port


class Client:
    """一个成员连接：REST + WS，带消息收集助手（cursor 只消费新消息，避免旧广播误匹配）。"""

    def __init__(self, http: httpx.AsyncClient, base: str, code: str, token: str, role: str):
        self.http, self.base, self.code, self.token, self.role = http, base, code, token, role
        self.ws = None
        self.inbox: list[dict] = []
        self.consumed: set[int] = set()   # 已被某次 until 认领的下标；未认领的广播保留给后续谓词
        self._n = 0   # 默认 cmid 用自增计数：Windows 的 monotonic_ns 分辨率粗，同一 tick 内会撞值

    async def connect(self):
        self.ws = await websockets.connect(f"{self.base.replace('http', 'ws')}/rooms/{self.code}/ws?token={self.token}")
        hello = json.loads(await asyncio.wait_for(self.ws.recv(), 5))
        assert hello["type"] == "hello", hello
        self.inbox.append(hello)
        return hello

    async def send(self, mtype: str, payload: dict | None = None, cmid: str | None = None):
        self._n += 1
        env = {"v": 2, "revision": 1, "room": self.code, "type": mtype, "client_msg_id": cmid or f"{self.role}-{mtype}-{self._n}"}
        if mtype == "accept_sets":
            payload = {**payload, "slots":[public_slot(window(item)) for item in payload["slots"]]}
        if mtype == "verdict":
            st = await self.state()
            env.update(cycle=st["cycle"], intersection=st["source"] == "intersection", revision=st["revision"])
        if payload is not None:
            env["payload"] = payload
        await self.ws.send(json.dumps(env, ensure_ascii=False))
        return env["client_msg_id"]

    async def recv(self, timeout: float = 5) -> dict:
        msg = json.loads(await asyncio.wait_for(self.ws.recv(), timeout))
        self.inbox.append(msg)
        return msg

    async def until(self, pred, timeout: float = 5) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            for i, m in enumerate(self.inbox):
                if i not in self.consumed and pred(m):
                    self.consumed.add(i)
                    return m
            if time.monotonic() >= deadline:
                pending = [m for i, m in enumerate(self.inbox) if i not in self.consumed]
                raise AssertionError(f"等待消息超时：{self.role} 未认领={json.dumps(pending[-8:], ensure_ascii=False)[:700]}")
            await self.recv(max(0.1, deadline - time.monotonic()))

    async def error(self, code: str, timeout: float = 5) -> dict:
        return await self.until(lambda m: m.get("type") == "error" and m.get("code") == code, timeout)

    async def phase(self, ph: str, timeout: float = 5) -> dict:
        return await self.until(lambda m: m.get("type") == "phase" and m.get("payload", {}).get("phase") == ph, timeout)

    async def turn(self, rnd: int, side: str, line: str = "周一晚上去安静咖啡馆坐坐？", prop: dict | None = None,
                   catalog: dict | None = None, intervened: bool = False, cmid: str | None = None):
        payload = {"round": rnd, "line": line, "proposal": dict(prop or PROP), "intervened_prev": intervened}
        if catalog is not None:
            payload["catalog"] = catalog
        return await self.send("turn", payload, cmid)

    async def state(self) -> dict:
        r = await self.http.get(f"{self.base}/rooms/{self.code}/state", params={"token": self.token})
        return r.json()


async def make_room(http: httpx.AsyncClient, base: str):
    r = await http.post(f"{base}/rooms")
    assert r.status_code == 200, r.text
    data = r.json()
    code, secret, token_a = data["room_code"], data["join_secret"], data["token"]
    r = await http.post(f"{base}/rooms/{code}/join", json={"secret": secret})
    assert r.status_code == 200, r.text
    token_b = r.json()["token"]
    a = Client(http, base, code, token_a, "a")
    b = Client(http, base, code, token_b, "b")
    await a.connect()
    await b.connect()
    return data, a, b


async def both_ready(a: Client, b: Client):
    await a.send("ready", {"ready": True})
    await b.send("ready", {"ready": True})
    await a.until(lambda m: m.get("type") == "ready" and m["payload"]["ready"] == {"a": True, "b": True})
    await b.until(lambda m: m.get("type") == "ready" and m["payload"]["ready"] == {"a": True, "b": True})


async def four_rounds(a: Client, b: Client, start_catalog: dict | None = CATALOG):
    await a.turn(1, "a", catalog=start_catalog)
    await b.until(lambda m: m.get("type") == "turn" and m["payload"]["round"] == 1)
    await b.turn(2, "b", line="好呀，那就周一晚上见。", intervened=True)
    await a.until(lambda m: m.get("type") == "turn" and m["payload"]["round"] == 2)
    await a.turn(3, "a", line="要不要换成粤菜轻食小馆？", prop={**PROP, "venue": "粤菜轻食小馆", "avg_price": 85})
    await b.until(lambda m: m.get("type") == "turn" and m["payload"]["round"] == 3)
    await b.turn(4, "b", line="就这家吧，拍板了。", prop={**PROP, "venue": "粤菜轻食小馆", "avg_price": 85})
    await a.until(lambda m: m.get("type") == "phase" and m["payload"].get("verdict_open") is True)
    await b.until(lambda m: m.get("type") == "phase" and m["payload"].get("verdict_open") is True)


async def cycle_rounds(a: Client, b: Client, rnd_a: int, rnd_b: int):
    await a.turn(rnd_a, "a", line="那我换个实惠点的清淡小馆。", prop={**PROP, "venue": "安静咖啡馆"})
    await b.until(lambda m: m.get("type") == "turn" and m["payload"]["round"] == rnd_a)
    await b.turn(rnd_b, "b", line="行，这次可以。", prop={**PROP, "venue": "安静咖啡馆"})
    await a.until(lambda m: m.get("type") == "phase" and m["payload"].get("verdict_open") is True)
    await b.until(lambda m: m.get("type") == "phase" and m["payload"].get("verdict_open") is True)


async def main() -> None:
    server, thread, port = start_server()
    base = f"http://127.0.0.1:{port}"
    try:
        async with httpx.AsyncClient(timeout=10, trust_env=False, headers={"X-WingPaw-Protocol": "2"}) as http:
            r = (await http.get(f"{base}/health")).json()
            check("relay.health", r["ok"] and r["v"] == 2 and r["service"] == "wingpaw-relay", str(r))

            old = await http.post(f"{base}/rooms", headers={"X-WingPaw-Protocol":"1"})
            check("relay.v1-cannot-join",old.status_code==400)

            # ---- 配对与形状 ----
            data, a, b = await make_room(http, base)
            code = data["room_code"]
            check("relay.create.shape", len(code) == 8 and all(c in "ABCDEFGHJKLMNPQRSTUVWXYZ23456789" for c in code)
                  and len(data["join_secret"]) == 32 and data["role"] == "a" and data["phase"] == "waiting", str(data))
            check("relay.join.role", b.role == "b")
            st = await a.state()
            check("relay.state.shape", st["ok"] and st["code"] == code and st["phase"] == "waiting"
                  and st["ready"] == {"a": False, "b": False} and st["verdict"] == {"a": None, "b": None}
                  and st["confirm"] == {"a": False, "b": False} and st["fallback_optin"] == {"a": False, "b": False}
                  and st["fallback_armed"] is False and st["cycle"] == 0 and st["dialogue"] == []
                  and st["proposal"] is None and st["source"] is None and st["terminal_reason"] is None
                  and st["peer_online"] is True, str(st)[:400])
            check("relay.state.token-required", (await http.get(f"{base}/rooms/{code}/state")).status_code in (403, 422))
            check("relay.state.bad-token", (await http.get(f"{base}/rooms/{code}/state", params={"token": "bogus"})).status_code == 403)
            check("relay.room.404", (await http.get(f"{base}/rooms/ZZZZZZZZ/state", params={"token": data["token"]})).status_code == 404)

            # ---- 房满 / 错 secret / 限速 ----
            r = await http.post(f"{base}/rooms/{code}/join", json={"secret": data["join_secret"]})
            check("relay.join.full", r.status_code == 403, r.text[:120])
            r = await http.post(f"{base}/rooms/{code}/join", json={"secret": "0" * 32})
            check("relay.join.bad-secret", r.status_code == 403)
            rd = (await http.post(f"{base}/rooms")).json()
            for _ in range(5):
                rr = await http.post(f"{base}/rooms/{rd['room_code']}/join", json={"secret": "f" * 32})
                assert rr.status_code == 403, rr.text
            rr = await http.post(f"{base}/rooms/{rd['room_code']}/join", json={"secret": "f" * 32})
            check("relay.join.rate-limit", rr.status_code == 429, rr.text[:120])

            # ---- 就绪栅栏 + start 仲裁 ----
            await b.turn(1, "b")
            await b.error("not_creator")
            await a.turn(1, "a")
            await a.error("own_not_ready")
            await a.send("ready", {"ready": True})
            await a.until(lambda m: m.get("type") == "ready" and m["payload"]["ready"]["a"] is True)
            await a.turn(1, "a")
            await a.error("peer_not_ready")
            await both_ready(a, b)
            st = await a.state()
            check("relay.ready.mirror", st["ready"] == {"a": True, "b": True})

            # ---- 幂等 / 交替锁 / 乱序 / 金额与白名单审计 ----
            await a.turn(1, "a", prop={**PROP,"end_time":"18:10"},catalog=CATALOG)
            await a.error("schema")
            before = await a.state()
            check("relay.invalid-first-turn-stays-waiting", before["phase"]=="waiting" and before["rounds_completed"]==0 and not before["catalog"])
            cmid = await a.turn(1, "a", catalog=CATALOG, cmid="dup-1")
            await b.until(lambda m: m.get("type") == "turn" and m["payload"]["round"] == 1)
            await a.send("turn", {"round": 1, "line": "重复发送", "proposal": PROP, "intervened_prev": False}, cmid="dup-1")
            ack = await a.until(lambda m: m.get("type") == "ack" and m.get("client_msg_id") == "dup-1" and m.get("idempotent"))
            st = await a.state()
            check("relay.idempotent", ack["idempotent"] is True and st["rounds_completed"] == 1
                  and len(st["dialogue"]) == 1, str(st["rounds_completed"]))
            check("relay.catalog.public", st["dialogue"][0]["proposal"] == {"start_time":"19:00","end_time":"21:00","date": MON, "slot": "eve",
                                                                            "venue": "安静咖啡馆", "budget": 60})
            await a.turn(2, "a")
            await a.error("not_your_turn")
            await b.turn(3, "b")
            await b.error("out_of_order")
            await b.turn(2, "b", line="人均100元以内就行")
            await b.error("money_leak")
            await b.turn(2, "b", line="预算 150 以内吧")
            await b.error("money_leak")
            await b.turn(2, "b", line="好呀，那就周一晚上见。", intervened=True)
            await a.until(lambda m: m.get("type") == "turn" and m["payload"]["round"] == 2)
            await a.turn(3, "a", prop={**PROP, "care_labels": ["✓ 安静"]})
            await a.error("schema")
            await a.turn(3, "a", prop={**PROP, "max_budget": 90})
            await a.error("schema")
            await a.turn(3, "a", line="要不要换成粤菜轻食小馆？", prop={**PROP, "venue": "粤菜轻食小馆", "avg_price": 85})
            await b.until(lambda m: m.get("type") == "turn" and m["payload"]["round"] == 3)
            await b.turn(4, "b", line="就这家吧，拍板了。", prop={**PROP, "venue": "粤菜轻食小馆", "avg_price": 85})
            await a.until(lambda m: m.get("type") == "phase" and m["payload"].get("verdict_open") is True)
            await b.until(lambda m: m.get("type") == "phase" and m["payload"].get("verdict_open") is True)
            st = await a.state()
            check("relay.turn.intervened", st["dialogue"][1]["intervened"] is True and st["dialogue"][0]["intervened"] is False)
            check("relay.verdict.open", st["rounds_completed"] == 4 and st["phase"] == "negotiating")

            # ---- verdict 并发栅栏：同值幂等 / 冲突 409 / 双 pass → confirming ----
            await a.send("verdict", {"result": "veto", "veto_kind": "超预算100"})
            await a.error("schema")
            await a.send("verdict", {"result": "pass"}, cmid="va")
            await b.send("verdict", {"result": "pass"}, cmid="vb")
            await a.send("verdict", {"result": "pass"}, cmid="va")
            await a.until(lambda m: m.get("type") == "ack" and m.get("client_msg_id") == "va" and m.get("idempotent"))
            await a.phase("confirming")
            await b.phase("confirming")
            st = await a.state()
            check("relay.verdict.both-pass", st["phase"] == "confirming" and st["source"] == "negotiated"
                  and st["verdict"] == {"a": {"result": "pass"}, "b": {"result": "pass"}}
                  and st["proposal"]["venue"] == "粤菜轻食小馆", str(st)[:300])
            await a.send("verdict", {"result": "veto", "veto_kind": "忌口"})
            await a.error("phase")

            # ---- confirm 并发栅栏 → done ----
            await a.send("confirm", {}, cmid="ca")
            await b.send("confirm", {}, cmid="cb")
            await a.send("confirm", {}, cmid="ca")
            await a.until(lambda m: m.get("type") == "ack" and m.get("client_msg_id") == "ca" and m.get("idempotent"))
            await a.phase("done")
            await b.phase("done")
            st = await b.state()
            check("relay.confirm.done", st["phase"] == "done" and st["confirm"] == {"a": True, "b": True})

            # ---- poll 回放（presence 等不记 log 的信封也占 seq，故 log 条数 ≤ seq）----
            r = (await http.get(f"{base}/rooms/{code}/poll", params={"since": 0, "token": data["token"]})).json()
            seqs = [m["seq"] for m in r["messages"]]
            check("relay.poll.replay", r["ok"] and seqs and seqs == sorted(set(seqs)) and seqs[-1] <= r["seq"])
            last_log_seq = seqs[-1]
            r2 = (await http.get(f"{base}/rooms/{code}/poll", params={"since": last_log_seq - 1, "token": data["token"]})).json()
            check("relay.poll.since", len(r2["messages"]) == 1 and r2["messages"][0]["seq"] == last_log_seq)

            # ---- 在线 veto → 续谈 cycle1 → cycle2 → no_agreement（未 armed）----
            _, a2, b2 = await make_room(http, base)
            await both_ready(a2, b2)
            await four_rounds(a2, b2)
            await a2.send("verdict", {"result": "pass"})
            await b2.send("verdict", {"result": "veto", "veto_kind": "忌口"})
            ph = await a2.until(lambda m: m.get("type") == "phase" and m["payload"].get("cycle") == 1)
            check("relay.veto.cycle1", ph["payload"]["veto_kind"] == "忌口" and ph["payload"]["phase"] == "negotiating"
                  and ph["payload"]["expected_turn"] == "a", str(ph))
            st = await a2.state()
            check("relay.veto.verdict-reset", st["verdict"] == {"a": None, "b": None} and st["cycle"] == 1)
            await cycle_rounds(a2, b2, 5, 6)
            await a2.send("verdict", {"result": "pass"})
            await b2.send("verdict", {"result": "veto", "veto_kind": "环境"})
            await a2.until(lambda m: m.get("type") == "phase" and m["payload"].get("cycle") == 2)
            await cycle_rounds(a2, b2, 7, 8)
            await a2.send("verdict", {"result": "pass"})
            await b2.send("verdict", {"result": "veto", "veto_kind": "时段"})
            await a2.phase("no_agreement")
            st = await a2.state()
            check("relay.no-agreement", st["phase"] == "no_agreement" and st["proposal"] is None
                  and st["terminal_reason"] == "4 轮 + 2 次续谈未成交，请各自放宽一项后重试" and st["cycle"] == 2, str(st)[:300])
            await a2.turn(9, "a")
            await a2.error("phase")

            # ---- 求交三段式：单边 opt-in 不上线集合；armed 后接受集只给中继 ----
            _, a3, b3 = await make_room(http, base)
            await a3.send("fallback_ready", {"ready": True})
            await a3.until(lambda m: m.get("type") == "fallback_ready")
            st = await b3.state()
            check("relay.fallback.single-side", st["fallback_optin"] == {"a": True, "b": False} and st["fallback_armed"] is False)
            await a3.send("accept_sets", {"venues": ["安静咖啡馆"], "slots": [{"date": MON, "slot": "eve"}], "explicit_any": False})
            await a3.error("not_armed")
            await a3.send("fallback_ready", {"ready": False})   # armed 前可撤回
            await a3.until(lambda m: m.get("type") == "fallback_ready" and m["payload"]["fallback_optin"]["a"] is False)
            await a3.send("fallback_ready", {"ready": True})
            await b3.send("fallback_ready", {"ready": True})
            armed = await a3.until(lambda m: m.get("type") == "phase" and m["payload"].get("fallback_armed") is True)
            check("relay.fallback.armed", armed["payload"]["fallback_armed"] is True)
            await a3.send("fallback_ready", {"ready": False})
            await a3.error("already_armed")
            sets_a = {"venues": ["安静咖啡馆", "粤菜轻食小馆"],
                      "slots": [{"date": MON, "slot": "eve"}, {"date": TUE, "slot": "aft"}],
                      "explicit_any": False}
            sets_b = {"venues": ["粤菜轻食小馆", "川菜火锅"],
                      "slots": [{"date": TUE, "slot": "aft"}, {"date": WED, "slot": "noon"}],
                      "explicit_any": False}
            await a3.send("accept_sets", sets_a)
            await a3.error("phase")
            # 谈判到 cycle 顶 → 求交命中 → confirming(intersection) → done
            await both_ready(a3, b3)
            await four_rounds(a3, b3)
            for rnd_a, rnd_b, kind in ((None, None, "超预算"), (5, 6, "忌口"), (7, 8, "环境")):
                if rnd_a is not None:
                    await cycle_rounds(a3, b3, rnd_a, rnd_b)
                await a3.send("verdict", {"result": "pass"})
                await b3.send("verdict", {"result": "veto", "veto_kind": kind})
            await a3.until(lambda m: m.get("type") == "phase" and m["payload"].get("settling"))
            await a3.send("accept_sets", sets_a)
            await a3.send("accept_sets", {**sets_a, "budget": 100})
            await a3.error("schema")
            await b3.send("accept_sets", sets_b)
            await a3.until(lambda m: m.get("type") == "accept_sets")
            await b3.until(lambda m: m.get("type") == "accept_sets" and m.get("from") == "b")
            # 隐私审计：对端收到的 accept_sets 只有「已提交」事实；公开 log/state 不含集合内容
            b_sets_msgs = [m for m in b3.inbox if m.get("type") == "accept_sets"]
            check("relay.accept-sets.not-broadcast", all(m["payload"] == {"submitted": True} for m in b_sets_msgs),
                  json.dumps(b_sets_msgs, ensure_ascii=False)[:300])
            room3 = relay_mod.relay.rooms[a3.code]
            log_text = json.dumps(room3.log, ensure_ascii=False)
            check("relay.accept-sets.private", TUE not in log_text and "venues" not in log_text
                  and room3.accept_sets["a"]["venues"] == sorted(sets_a["venues"])
                  and room3.accept_sets["b"]["venues"] == sorted(sets_b["venues"]))
            for client in (a3, b3):
                await client.until(lambda m: m.get("type") == "phase" and m["payload"].get("source") == "intersection" and m["payload"]["verdict_open"])
                await client.send("verdict", {"result": "pass"})
            ph = await a3.phase("confirming")
            check("relay.intersection", ph["payload"]["source"] == "intersection"
                  and ph["payload"]["proposal"]["venue"] == "粤菜轻食小馆"
                  and ph["payload"]["proposal"]["date"] == TUE
                  and ph["payload"]["proposal"]["slot"] == "aft", str(ph)[:400])
            st = await b3.state()
            check("relay.intersection.mirror", st["source"] == "intersection" and st["phase"] == "confirming"
                  and st["proposal"]["avg_price"] == 85)
            await a3.send("confirm", {})
            await b3.send("confirm", {})
            await a3.phase("done")

            # ---- 求交无交集 → no_agreement 落锤 ----
            _, a4, b4 = await make_room(http, base)
            await a4.send("fallback_ready", {"ready": True})
            await b4.send("fallback_ready", {"ready": True})
            await a4.until(lambda m: m.get("type") == "phase" and m["payload"].get("fallback_armed") is True)
            await both_ready(a4, b4)
            await four_rounds(a4, b4)
            for rnd_a, rnd_b in ((None, None), (5, 6), (7, 8)):
                if rnd_a is not None:
                    await cycle_rounds(a4, b4, rnd_a, rnd_b)
                await a4.send("verdict", {"result": "pass"})
                await b4.send("verdict", {"result": "veto", "veto_kind": "超预算"})
            await a4.until(lambda m: m.get("type") == "phase" and m["payload"].get("settling"))
            await a4.send("accept_sets", {"venues": ["安静咖啡馆"], "slots": [{"date": MON, "slot": "eve"}], "explicit_any": False})
            await b4.send("accept_sets", {"venues": ["川菜火锅"], "slots": [{"date": WED, "slot": "noon"}], "explicit_any": False})
            await a4.phase("no_agreement")
            st = await a4.state()
            check("relay.intersection.empty", st["terminal_reason"] == "硬条件无交集，请各自放宽一项" and st["proposal"] is None)

            # ---- leave 焚房 / DELETE / 终态后 WS 拒连 ----
            _, a5, b5 = await make_room(http, base)
            await a5.send("leave", {})
            await b5.until(lambda m: m.get("type") == "phase" and m["payload"]["phase"] == "aborted")
            st = await b5.state()
            check("relay.leave.aborted", st["phase"] == "aborted" and st["peer_online"] is False)
            try:
                ws_dead = await websockets.connect(f"{base.replace('http', 'ws')}/rooms/{a5.code}/ws?token={a5.token}")
                await ws_dead.close()
                check("relay.ws.terminal-reject", False, "终态房间仍允许 WS 连接")
            except websockets.exceptions.InvalidStatus as exc:
                check("relay.ws.terminal-reject", exc.response.status_code == 403, str(exc.response.status_code))
            r = await http.delete(f"{base}/rooms/{a4.code}", params={"token": a4.token})
            check("relay.delete", r.status_code == 200 and r.json()["ok"])

            # ---- 全局 wires 审计：所有公开 log 不含底牌字段 ----
            banned = ("care_labels", "ruling_reason", "precheck", "diet_avoid", "max_budget", "time_slots", "profile")
            leak = []
            for rc, room in relay_mod.relay.rooms.items():
                text = json.dumps(room.log, ensure_ascii=False)
                for word in banned:
                    if word in text:
                        leak.append((rc, word))
            check("relay.wire.audit", not leak, str(leak))

        print(f"\n中继协议测试全部通过：{len(PASSED)} 项")
    finally:
        server.should_exit = True
        thread.join(timeout=3)


if __name__ == "__main__":
    asyncio.run(main())