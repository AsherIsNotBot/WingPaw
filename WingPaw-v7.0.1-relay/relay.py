# -*- coding: utf-8 -*-
"""WingPaw Relay · 狗头军师 v7.0 跨端中继（独立小服务，纯内存，无数据库、无内容日志）。

信任模型（产品规划 r3 §2.1）：中继 = 不可信信使，但负责秩序。
  - 只搬运设计上允许公开的内容：脱敏台词、方案核心字段（场地公开元数据 + 谈定时间）、
    介入/终检/确认/就绪布尔、房间元数据；armed 后的求交接受集（条件过线，见下）。
  - 不信任客户端自报身份与轮次：角色由 member_token 反查 stamped；expected_turn 只仲裁 type=turn；
    confirm / reject 按方案 revision 仲裁，双方确认成交前任一方可否决重谈。
  - client_msg_id 幂等；seq 由中继单调分配；poll?since=seq 回放补齐。
  - 底牌（profile/记忆/预检文本/care_labels/ruling_reason/预算数值/忌口原文）在客户端发送前剥离；
    中继侧 schema 白名单 + 金额正则审计为纵深防御。

求交接受集隐私收口（实现级精度，优于 r3 字面）：accept_sets 只发给中继、**不广播给对端**；
中继按确定性规则（场地按目录序、时间按最早）求交后只广播结果方案（source=intersection）。
两端客户端再用己方接受集 + 己方底牌本地复核该方案，恶意中继撒谎会被本机校验识破。
这样对端连原始接受集都看不到，比「两端交换集合各自求交」暴露面更小。

部署：
  独立运行（VPS / 本机调试）：  python relay.py            # 默认 0.0.0.0:8790
  LAN 房主内嵌：                main.py 懒加载单例线程调用 create_app()（同一套代码）
  打包：                        pyinstaller relay.spec --noconfirm   （≤5MB 目标）

运维硬约束：纯内存 + TTL 24h 清扫；进程重启 = 房间自然焚毁（客户端按「房间已结束」降级）；
日志只记 seq/type/字节数/错误码，绝不记台词正文、提案数值以外的内容、Key。
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
import re
import secrets
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect

from planning import PROTOCOL_V, SLOT_ENUM, default_window, overlaps, upcoming, window
DEFAULT_PORT = int(os.environ.get("GOUJUN_RELAY_PORT", "8790"))
ROOM_TTL_SECONDS = 24 * 3600
TERMINAL_GRACE_SECONDS = 120      # 终态房间保留一小段，让轮询端读到最终状态后再焚
MAX_ROOMS = 500
MAX_LOG_PER_ROOM = 200
LINE_MAX_CHARS = 200              # 中继 schema 上限（客户端自律 ≤40 字；这里是纵深防御）
HEARTBEAT_SECONDS = 15
JOIN_RATE_PER_MIN = 5
CREATE_RATE_PER_MIN = 10
POLL_WAIT_SECONDS = 25

PHASES = ("waiting", "negotiating", "confirming", "done", "no_agreement", "expired", "aborted")
TERMINAL_PHASES = ("done", "no_agreement", "expired", "aborted")
# r3 类型表 + 实现补全：ready（就绪栅栏必须有一条上行通道）；start 不单独设类型——
# 创建者的第一个合法 turn 即把 waiting 推进到 negotiating（与「发起方协程发 Turn 1」一致）。
MSG_TYPES = ("turn", "verdict", "fallback_ready", "accept_sets", "confirm", "reject", "invalid", "leave", "heartbeat", "ready")
VETO_KINDS = ("超预算", "忌口", "环境", "时段")
WEEKDAY_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
# 提案核心字段白名单：场地公开元数据 + 谈定时间。任何底牌/推导字段一律拒收。
PROPOSAL_KEYS = {"date", "weekday", "slot", "start_time", "end_time", "venue", "avg_price", "noise"}
BANNED_KEYS = {"precheck", "care_labels", "ruling_reason", "profile", "diet_avoid", "max_budget",
               "time_slots", "explicit_any_note", "memory", "foreshadowings", "budget_cap"}

# 金额正则（与客户端 _line_leaks_budget 同口径的紧凑版，独立实现，不 import main）
_MONEY_RE = re.compile(
    r"[¥￥]\s*\d+"
    r"|\d+\s*(?:元|块(?!儿)|块钱|rmb|RMB)"
    r"|[零一二两三四五六七八九十百千]+\s*(?:元|块(?!儿))"
)
_BUDGET_WORD_RE = re.compile(r"(?:预算|上限|控制在|不超过|最多|兜里|口袋里)[^\d]{0,4}(\d+|[零一二两三四五六七八九十百千]+)")
_AMOUNT_TAIL_RE = re.compile(r"(\d+|[零一二两三四五六七八九十百千]+)[^\d]{0,2}(?:以内|之内|以下|左右|上下|封顶)")
_TIME_AFTER_RE = re.compile(r"\s*(?:[:：]|(?:点|时|分|号|日|月))")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CLOCK_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # base32 去掉易混淆的 I/O/0/1

logger = logging.getLogger("wingpaw.relay")


def _line_leaks(line: str) -> bool:
    if _MONEY_RE.search(line):
        return True
    for pattern in (_BUDGET_WORD_RE, _AMOUNT_TAIL_RE):
        for m in pattern.finditer(line):
            if not _TIME_AFTER_RE.match(line[m.end(1):]):
                return True
    return False


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _new_code() -> str:
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))


def _new_secret() -> str:
    return secrets.token_hex(16)      # 32 位小写 hex = 128 bit


def _new_token() -> str:
    return secrets.token_urlsafe(24)


def _valid_catalog(catalog: Any) -> bool:
    """公开场地目录白名单：names 字符串数组 + meta（场地公开元数据，不含任何个人底牌）。"""
    if not isinstance(catalog, dict) or set(catalog) != {"names", "meta"}:
        return False
    names = catalog.get("names")
    meta = catalog.get("meta")
    if not isinstance(names, list) or not names or not all(isinstance(n, str) and 0 < len(n) <= 40 for n in names):
        return False
    if not isinstance(meta, dict):
        return False
    for name, m in meta.items():
        if name not in names or not isinstance(m, dict):
            return False
        if set(m) - {"venue_type", "avg_price", "noise", "diet_flags", "category"}:
            return False
        price = m.get("avg_price")
        if price is not None and (not isinstance(price, int) or isinstance(price, bool) or not 0 <= price <= 100000):
            return False
        flags = m.get("diet_flags")
        if flags is not None and (not isinstance(flags, list) or not all(isinstance(f, str) for f in flags)):
            return False
    return True


def _valid_slot_item(s: Any) -> bool:
    return (window(s) is not None and set(s) == {"date", "slot", "start_time", "end_time"})


class Room:
    """一个房间的内存状态。public log 只存允许公开的内容；accept_sets 单独存放、不进 log。"""

    def __init__(self, code: str, join_secret: str, creator_token: str):
        self.code = code
        self.join_secret = join_secret
        self.created = time.monotonic()
        self.expires = self.created + ROOM_TTL_SECONDS
        self.terminal_at: Optional[float] = None
        self.phase = "waiting"
        self.members: dict[str, str] = {creator_token: "a"}   # token → role
        self.creator_token = creator_token
        self.joined: set[str] = {"a"}
        self.last_seen: dict[str, float] = {"a": time.monotonic(), "b": 0.0}
        self.ws: dict[str, WebSocket] = {}
        self.ready = {"a": False, "b": False}
        self.revision = 1
        self.rejected: list[dict] = []
        self.reset_negotiation()
        self.seq = 0
        self.log: list[dict] = []
        self.msg_ids: set[str] = set()
        self.catalog: Optional[dict] = None      # 公开场地目录（names + meta），start 时由创建者随 phase 消息带入
        self.terminal_reason: Optional[str] = None
        self.join_attempts: list[float] = []
        self.cond = asyncio.Condition()
        # 串行化本房间所有出站 WS 发送：broadcast/unicast/ack 可能来自不同协程（A 的 turn handler 给 B 发、
        # B 的 verdict handler 给 A 发、心跳 presence 等），并发 send 同一连接会让 uvicorn sansio 报错并把对端误判离线。
        self.send_lock = asyncio.Lock()
        self.dispatch = asyncio.Lock()
        self.swept = False

    def reset_negotiation(self) -> None:
        """只初始化本版谈判，保留双方就绪、目录、回放日志和消息去重记录。"""
        self.proposal: Optional[dict] = None
        self.source: Optional[str] = None
        self.verdict: dict[str, Optional[dict]] = {"a": None, "b": None}
        self.confirm = {"a": False, "b": False}
        self.fallback_optin = {"a": False, "b": False}
        self.fallback_armed = False
        self.accept_sets: dict[str, Optional[dict]] = {"a": None, "b": None}
        self.rules_used = False
        self.cycle = 0
        self.round = 0
        self.stage_turns = 4           # 初始 stage 4 轮；续谈 stage 2 轮
        self.turns_in_stage = 0
        self.expected_turn: Optional[str] = "a"
        self.verdict_open = False
        self.settling = False

    # ---- 在线状态 ----
    def peer_of(self, role: str) -> str:
        return "b" if role == "a" else "a"

    def online(self, role: str) -> bool:
        return role in self.joined and (time.monotonic() - self.last_seen.get(role, 0.0)) <= HEARTBEAT_SECONDS

    def presence(self) -> dict:
        return {"a": self.online("a"), "b": self.online("b")}

    def touch(self, role: str) -> None:
        self.last_seen[role] = time.monotonic()

    # ---- 信封与广播 ----
    def stamp(self, role: Optional[str], mtype: str, payload: dict, client_msg_id: Optional[str] = None) -> dict:
        self.seq += 1
        if mtype in ("phase", "turn", "confirm"):
            payload = {**payload, "revision": self.revision}
        env = {
            "v": PROTOCOL_V, "room": self.code, "seq": self.seq, "ts": _now(),
            "type": mtype, "from": role, "payload": payload,
        }
        if client_msg_id:
            env["client_msg_id"] = client_msg_id
        return env

    def append_log(self, env: dict) -> None:
        self.log.append(env)
        if len(self.log) > MAX_LOG_PER_ROOM:
            self.log = self.log[-MAX_LOG_PER_ROOM:]
        # 运维日志：只记 seq/type/字节数，不记内容
        logger.info("room=%s seq=%s type=%s bytes=%s", self.code, env["seq"], env["type"],
                    len(str(env.get("payload", ""))))

    async def broadcast(self, env: dict, log: bool = True) -> None:
        if log:
            self.append_log(env)
        async with self.cond:
            self.cond.notify_all()
        # 单次发送失败不立即把成员踢出 ws 表（瞬时背压/并发抖动可能误判离线，导致后续广播漏发）；
        # 连接真正关闭由 WS handler 的 finally 清理，在线状态由 last_seen + 心跳判定。
        async with self.send_lock:
            for role, ws in list(self.ws.items()):
                try:
                    await ws.send_json(env)
                except Exception:  # noqa: BLE001
                    logger.info("room=%s broadcast_send_fail role=%s seq=%s", self.code, role, env.get("seq"))

    async def send_locked(self, ws: WebSocket, env: dict) -> None:
        """单播也要走房间发送锁，避免与广播并发写同一连接。"""
        async with self.send_lock:
            await ws.send_json(env)

    async def send_error(self, ws: WebSocket, code: str, detail: str, client_msg_id: Optional[str] = None) -> None:
        logger.info("room=%s error=%s", self.code, code)
        try:
            await self.send_locked(ws, {"v": PROTOCOL_V, "room": self.code, "type": "error",
                                        "code": code, "detail": detail, "client_msg_id": client_msg_id})
        except Exception:  # noqa: BLE001
            pass

    def set_terminal(self, phase: str, reason: Optional[str] = None) -> None:
        self.phase = phase
        self.terminal_reason = reason
        self.terminal_at = time.monotonic()
        self.expected_turn = None
        self.verdict_open = False
        self.settling = False
        # 只有 done 承载已成交方案；no_agreement/expired/aborted 没有成交结果，proposal/source 归 null
        if phase != "done":
            self.proposal = None
            self.source = None

    # ---- 公开状态镜像（state 接口与 WS hello 共用）----
    def public_state(self, role: str) -> dict:
        dialogue = []
        for env in self.log:
            if env["type"] == "turn" and env["payload"]["revision"] == self.revision:
                p = env["payload"]
                prop = p.get("proposal") or {}
                dialogue.append({
                    "round": p.get("round"), "side": env.get("from"), "line": p.get("line"),
                    "proposal": {"date": prop.get("date"), "slot": prop.get("slot"),
                                 "start_time": prop.get("start_time"), "end_time": prop.get("end_time"),
                                 "venue": prop.get("venue"), "budget": prop.get("avg_price")},
                    "intervened": bool(p.get("intervened_prev")),
                })
        return {
            "ok": True, "code": self.code, "role": role, "phase": self.phase, "cycle": self.cycle,
            "revision": self.revision, "rejected": [dict(p) for p in self.rejected],
            "peer_online": self.online(self.peer_of(role)),
            "ready": dict(self.ready), "verdict": dict(self.verdict), "confirm": dict(self.confirm),
            "fallback_optin": dict(self.fallback_optin), "fallback_armed": self.fallback_armed,
            "seq": self.seq, "dialogue": dialogue, "proposal": self.proposal, "source": self.source,
            "rounds_completed": self.round, "terminal_reason": self.terminal_reason,
            "online": self.presence(), "catalog": self.catalog, "rules_used": self.rules_used,
            "submitted": {k: v is not None for k, v in self.accept_sets.items()},
            # 秩序状态（公开元信息，供客户端断线重连后精确恢复 pump；不含任何底牌）
            "expected_turn": self.expected_turn, "verdict_open": self.verdict_open, "settling": self.settling,
        }


class Relay:
    """房间表 + 限速 + TTL 清扫。进程重启即全部焚毁（设计如此）。"""

    def __init__(self) -> None:
        self.rooms: dict[str, Room] = {}
        self.create_attempts: dict[str, list[float]] = {}
        self._sweep_task: Optional[asyncio.Task] = None

    def _rate_ok(self, bucket: list[float], limit: int) -> bool:
        now = time.monotonic()
        bucket[:] = [t for t in bucket if now - t < 60]
        if len(bucket) >= limit:
            return False
        bucket.append(now)
        return True

    def get(self, code: str) -> Room:
        room = self.rooms.get(code.upper())
        if room is None:
            raise HTTPException(404, "房间不存在或已焚毁")
        if time.monotonic() > room.expires and room.phase not in TERMINAL_PHASES:
            room.set_terminal("expired", "房间超过 24 小时有效期")
        return room

    def auth(self, room: Room, token: str) -> str:
        for known, role in room.members.items():
            if hmac.compare_digest(known, token or ""):
                return role
        raise HTTPException(403, "成员令牌无效")

    async def sweep(self) -> None:
        while True:
            await asyncio.sleep(30)
            now = time.monotonic()
            for code, room in list(self.rooms.items()):
                expired = now > room.expires
                grace_over = room.terminal_at is not None and now - room.terminal_at > TERMINAL_GRACE_SECONDS
                both_gone = room.phase in TERMINAL_PHASES and not room.ws
                if expired or (grace_over and both_gone):
                    self.rooms.pop(code, None)
                    logger.info("room=%s swept", code)


relay = Relay()


def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # 独立运行时配控制台日志；内嵌进客户端时 root 已有 handler，basicConfig 自动 no-op。
        # --noconsole 冻结包里 sys.stderr 为 None，不能往 None 写日志。
        if not logging.getLogger().handlers:
            if sys.stderr is not None:
                logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
            else:
                logging.getLogger().addHandler(logging.NullHandler())
        relay._sweep_task = asyncio.create_task(relay.sweep())
        try:
            yield
        finally:
            if relay._sweep_task:
                relay._sweep_task.cancel()
            # 中继关停时主动关闭所有成员 WS，让客户端立刻探测断连（重连失败 → solo），而不是干等 ping 超时
            for room in list(relay.rooms.values()):
                for ws in list(room.ws.values()):
                    try:
                        await ws.close(code=1001, reason="中继服务关停")
                    except Exception:  # noqa: BLE001
                        pass
                room.ws.clear()

    app = FastAPI(title="WingPaw Relay", version="7.0.0", lifespan=lifespan)

    @app.get("/health")
    def health() -> dict:
        return {"ok": True, "service": "wingpaw-relay", "v": PROTOCOL_V, "rooms": len(relay.rooms)}

    @app.post("/rooms")
    async def create_room(request: Request) -> dict:
        if request.headers.get("X-WingPaw-Protocol") != str(PROTOCOL_V):
            raise HTTPException(400, "请双方升级至支持精确时间的 WingPaw v7.0.1 或更新版。")
        ip = request.client.host if request.client else "?"
        bucket = relay.create_attempts.setdefault(ip, [])
        if not relay._rate_ok(bucket, CREATE_RATE_PER_MIN):
            raise HTTPException(429, "建房过于频繁，请稍后再试")
        if len(relay.rooms) >= MAX_ROOMS:
            raise HTTPException(503, "中继房间已满，请稍后再试")
        code = _new_code()
        while code in relay.rooms:
            code = _new_code()
        secret, token = _new_secret(), _new_token()
        room = Room(code, secret, token)
        relay.rooms[code] = room
        logger.info("room=%s created", code)
        return {"ok": True, "v": PROTOCOL_V, "room_code": code, "join_secret": secret,
                "token": token, "role": "a", "phase": room.phase}

    @app.post("/rooms/{code}/join")
    async def join_room(code: str, request: Request) -> dict:
        if request.headers.get("X-WingPaw-Protocol") != str(PROTOCOL_V):
            raise HTTPException(400, "请双方升级至支持精确时间的 WingPaw v7.0.1 或更新版。")
        room = relay.get(code)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            raise HTTPException(400, "请求体不是合法 JSON")
        secret = str((body or {}).get("secret") or (body or {}).get("join_secret") or "")
        if not relay._rate_ok(room.join_attempts, JOIN_RATE_PER_MIN):
            raise HTTPException(429, "加入尝试过于频繁（每房每分钟 5 次），请稍后再试")
        if room.phase != "waiting":
            raise HTTPException(409, f"房间已在 {room.phase} 阶段，无法加入")
        if not hmac.compare_digest(room.join_secret, secret):
            raise HTTPException(403, "加入密钥错误")
        if len(room.joined) >= 2:
            raise HTTPException(403, "房间已满（每房最多 2 人）")
        token = _new_token()
        room.members[token] = "b"
        room.joined.add("b")
        room.touch("b")
        logger.info("room=%s joined role=b", room.code)
        await room.broadcast(room.stamp("b", "presence", {"online": room.presence()}))
        return {"ok": True, "v": PROTOCOL_V, "token": token, "role": "b",
                "phase": room.phase, "peer_online": room.online("a")}

    @app.get("/rooms/{code}/state")
    async def room_state(code: str, token: str = Query("")) -> dict:
        room = relay.get(code)
        role = relay.auth(room, token)
        room.touch(role)
        return room.public_state(role)

    @app.get("/rooms/{code}/poll")
    async def room_poll(code: str, since: int = Query(0), token: str = Query("")) -> dict:
        room = relay.get(code)
        role = relay.auth(room, token)
        room.touch(role)
        deadline = time.monotonic() + POLL_WAIT_SECONDS
        while True:
            messages = [e for e in room.log if e["seq"] > since]
            if messages or time.monotonic() >= deadline or room.phase in TERMINAL_PHASES:
                return {"ok": True, "seq": room.seq, "messages": messages, "phase": room.phase}
            async with room.cond:
                try:
                    await asyncio.wait_for(room.cond.wait(), timeout=max(0.1, deadline - time.monotonic()))
                except asyncio.TimeoutError:
                    pass

    @app.delete("/rooms/{code}")
    async def burn_room(code: str, token: str = Query("")) -> dict:
        room = relay.get(code)
        role = relay.auth(room, token)
        if room.phase not in TERMINAL_PHASES:
            room.set_terminal("aborted", "成员焚毁了房间")
            await room.broadcast(room.stamp(role, "phase", {"phase": room.phase, "terminal_reason": room.terminal_reason}))
        return {"ok": True, "phase": room.phase}

    # ---------------------------------------------------------------- WS 主通道

    async def _handle_turn(room: Room, role: str, ws: WebSocket, payload: dict, cmid: Optional[str]) -> None:
        if room.phase == "waiting":
            # 创建者的第一个合法 turn = start（只有建房者能 start；双方必须都已就绪）
            if role != "a":
                await room.send_error(ws, "not_creator", "只有建房者能发起谈判", cmid)
                return
            if not room.ready["a"]:
                await room.send_error(ws, "own_not_ready", "己方尚未就绪", cmid)
                return
            if not room.ready["b"]:
                await room.send_error(ws, "peer_not_ready", "对方尚未就绪", cmid)
                return
            if not room.online("b"):
                await room.send_error(ws, "peer_offline", "对方已离线，等待重新连接后再发起", cmid)
                return
            catalog = payload.get("catalog")
            if catalog is not None:
                if not _valid_catalog(catalog):
                    await room.send_error(ws, "schema", "catalog 必须是公开场地目录 {names,meta}", cmid)
                    return
            else:
                await room.send_error(ws, "schema", "缺少活动目录", cmid)
                return
        elif room.phase != "negotiating":
            await room.send_error(ws, "phase", f"当前阶段 {room.phase} 不接受 turn", cmid)
            return
        if room.verdict_open or room.settling:
            await room.send_error(ws, "verdict_pending", "等待双方终检回执，不接受新 turn", cmid)
            return
        if role != room.expected_turn:
            await room.send_error(ws, "not_your_turn", f"现在轮到 {room.expected_turn} 方发言", cmid)
            return
        expected_round = room.round + 1
        if payload.get("round") != expected_round:
            await room.send_error(ws, "out_of_order", f"轮次应为 {expected_round}", cmid)
            return
        line = payload.get("line")
        prop = payload.get("proposal")
        if not isinstance(line, str) or not line.strip() or len(line) > LINE_MAX_CHARS:
            await room.send_error(ws, "schema", "line 缺失或超长", cmid)
            return
        if _line_leaks(line):
            await room.send_error(ws, "money_leak", "台词含金额，已被中继审计拦截", cmid)
            return
        if not isinstance(prop, dict) or not prop:
            await room.send_error(ws, "schema", "proposal 缺失", cmid)
            return
        banned = BANNED_KEYS & set(prop)
        extra = set(prop) - PROPOSAL_KEYS - {"budget"}
        if banned or extra:
            await room.send_error(ws, "schema", f"proposal 含非白名单字段：{sorted(banned | extra)}", cmid)
            return
        if not upcoming(window(prop)) or not all(k in prop for k in ("start_time", "end_time")):
            await room.send_error(ws, "schema", "proposal.date/slot 非法", cmid)
            return
        if not isinstance(payload.get("intervened_prev"), bool):
            await room.send_error(ws, "schema", "intervened_prev 必须是布尔", cmid)
            return
        catalog = payload["catalog"] if room.phase == "waiting" else room.catalog
        name = prop.get("venue")
        if name not in catalog["names"]:
            await room.send_error(ws, "schema", "活动不在本轮目录内", cmid)
            return
        meta = catalog["meta"].get(name, {})
        clean_prop = {k: prop[k] for k in PROPOSAL_KEYS if k in prop}
        clean_prop.update(avg_price=meta.get("avg_price"), noise=meta.get("noise"),
                          weekday=WEEKDAY_CN[datetime.fromisoformat(prop["date"]).weekday()])
        if room.phase == "waiting":
            room.catalog = catalog
            room.phase = "negotiating"
            # The first accepted turn and the catalog are one state transition.
            await room.broadcast(room.stamp(None, "phase", {
                "phase": "negotiating", "cycle": 0, "catalog": room.catalog, "expected_turn": "a",
            }))
        room.rules_used |= payload.get("rule_based") is True
        room.round = expected_round
        room.turns_in_stage += 1
        room.expected_turn = room.peer_of(role)
        room.proposal = dict(clean_prop)
        env = room.stamp(role, "turn", {"round": expected_round, "line": line[:LINE_MAX_CHARS],
                                        "proposal": clean_prop, "rules_used": room.rules_used, "intervened_prev": payload["intervened_prev"]}, cmid)
        await room.broadcast(env)
        if room.turns_in_stage >= room.stage_turns:
            room.verdict_open = True
            room.expected_turn = None
            await room.broadcast(room.stamp(None, "phase", {
                "phase": "negotiating", "verdict_open": True, "cycle": room.cycle,
                "proposal": room.proposal, "rounds_completed": room.round,
            }))

    async def _settle(room: Room) -> None:
        """cycle 到顶：armed 且双接受集齐 → 求交；armed 缺集 → 等（settling）；未 armed → no_agreement。"""
        if room.fallback_armed:
            if room.accept_sets["a"] is not None and room.accept_sets["b"] is not None:
                await _intersect(room)
            else:
                room.verdict_open = False
                room.settling = True
                await room.broadcast(room.stamp(None, "phase", {
                    "phase": "negotiating", "settling": True, "verdict_open": False, "fallback_armed": True, "cycle": room.cycle,
                }))
        else:
            room.set_terminal("no_agreement", "4 轮 + 2 次续谈未成交，请各自放宽一项后重试")
            await room.broadcast(room.stamp(None, "phase", {"phase": room.phase, "terminal_reason": room.terminal_reason}))

    async def _intersect(room: Room) -> None:
        sa, sb = room.accept_sets["a"], room.accept_sets["b"]
        meta = room.catalog["meta"]
        venues = set(sa["venues"]) & set(sb["venues"])
        times = overlaps(sa["slots"], sb["slots"])
        if not sa["slots"] and not sb["slots"]:
            times = [default_window(datetime.now().date())]
        excluded = {(p["date"], p["start_time"], p["end_time"], p["venue"]) for p in room.rejected}
        choice = next(((w, v) for v in room.catalog["names"] if v in venues for w in times
                       if upcoming(w) and (*w[:3], v) not in excluded), None)
        if choice is None:
            room.set_terminal("no_agreement", "硬条件无交集，请各自放宽一项")
            await room.broadcast(room.stamp(None, "phase", {"phase": room.phase, "terminal_reason": room.terminal_reason}))
            return
        (date_s, start, end, slot), venue = choice
        vmeta = meta.get(venue) or {}
        room.proposal = {
            "date": date_s, "weekday": WEEKDAY_CN[datetime.strptime(date_s, "%Y-%m-%d").weekday()],
            "slot": slot, "start_time": start, "end_time": end, "venue": venue,
            "avg_price": vmeta.get("avg_price"), "noise": vmeta.get("noise"),
        }
        room.source = "intersection"
        room.settling = False
        room.verdict = {"a": None, "b": None}
        room.verdict_open = True
        await room.broadcast(room.stamp(None, "phase", {
            "phase": "negotiating", "source": "intersection", "proposal": room.proposal,
            "verdict_open": True, "settling": False, "fallback_armed": True, "cycle": room.cycle,
        }))

    async def _handle_verdict(room: Room, role: str, ws: WebSocket, payload: dict, cmid: Optional[str]) -> None:
        if room.phase != "negotiating" or not room.verdict_open:
            await room.send_error(ws, "phase", "当前不在终检窗口", cmid)
            return
        result = payload.get("result")
        if result not in ("pass", "veto"):
            await room.send_error(ws, "schema", "verdict.result 必须是 pass|veto", cmid)
            return
        kind = payload.get("veto_kind")
        if result == "veto":
            if kind not in VETO_KINDS:
                await room.send_error(ws, "schema", f"veto_kind 只允许类别词 {VETO_KINDS}", cmid)
                return
            if re.search(r"\d", str(kind)):
                await room.send_error(ws, "money_leak", "veto_kind 不许带数值", cmid)
                return
        value = {"result": result} if result == "pass" else {"result": "veto", "veto_kind": kind}
        existing = room.verdict[role]
        if existing is not None:
            if existing == value:
                await room.send_locked(ws, {"v": PROTOCOL_V, "room": room.code, "type": "ack", "client_msg_id": cmid, "idempotent": True})
                return
            await room.send_error(ws, "conflict", "终检回执每人限交一次，且不得改值", cmid)
            return
        room.verdict[role] = value
        # 只有补齐回执的一方推进阶段，避免先提交者在广播返回后重复推进。
        complete = room.verdict[room.peer_of(role)] is not None
        await room.broadcast(room.stamp(role, "verdict", value, cmid))
        if complete and room.phase == "negotiating" and room.verdict_open:
            if room.verdict["a"]["result"] == "pass" and room.verdict["b"]["result"] == "pass":
                room.phase = "confirming"
                room.source = room.source or ("rules" if room.rules_used else "negotiated")
                room.verdict_open = False
                await room.broadcast(room.stamp(None, "phase", {
                    "phase": "confirming", "source": room.source, "proposal": room.proposal,
                    "cycle": room.cycle, "rounds_completed": room.round,
                }))
            else:
                veto = next(v for v in room.verdict.values() if v and v["result"] == "veto")
                if room.source == "intersection":
                    room.set_terminal("no_agreement", "共同候选未通过双方复核，请调整偏好再试。")
                    await room.broadcast(room.stamp(None, "phase", {"phase": room.phase,
                                                                   "terminal_reason": room.terminal_reason}))
                elif room.cycle < 2:
                    room.cycle += 1
                    room.stage_turns = 2
                    room.turns_in_stage = 0
                    room.verdict = {"a": None, "b": None}
                    room.verdict_open = False
                    room.expected_turn = "a"
                    await room.broadcast(room.stamp(None, "phase", {
                        "phase": "negotiating", "cycle": room.cycle, "veto_kind": veto.get("veto_kind"),
                        "verdict_open": False, "expected_turn": "a",
                    }))
                else:
                    await _settle(room)

    async def _handle_decision(room: Room, role: str, ws: WebSocket, mtype: str,
                               payload: dict, cmid: Optional[str]) -> None:
        revision = payload.get("revision", 1 if mtype == "confirm" else None)
        if set(payload) - {"revision"} or type(revision) is not int or revision < 1:
            await room.send_error(ws, "schema", "仅允许正整数 revision", cmid)
            return
        if revision != room.revision:
            await room.send_error(ws, "stale_revision", "方案版本不匹配", cmid)
            return
        if mtype == 'confirm' and room.confirm[role] and room.phase in ('confirming', 'done'):
            await room.send_locked(ws, {'v': PROTOCOL_V, 'room': room.code, 'type': 'ack',
                                        'client_msg_id': cmid, 'idempotent': True})
            return
        if room.phase != "confirming" or room.proposal is None:
            await room.send_error(ws, "phase", "当前不在确认阶段", cmid)
            return
        if (cmid and cmid in room.msg_ids) or (mtype == "confirm" and room.confirm[role]):
            await room.send_error(ws, "conflict", "请勿重复提交", cmid)
            return
        # 校验到提交之间不 await：否决换版和双确认成交只能有一个先落定。
        if cmid:
            room.msg_ids.add(cmid)
        if mtype == "reject":
            room.rejected.append(dict(room.proposal))
            room.revision += 1
            room.reset_negotiation()
            room.phase = "negotiating"
            await room.broadcast(room.stamp(None, "phase", {
                "phase": room.phase, "catalog": room.catalog, "ready": dict(room.ready),
                "rejected": [dict(p) for p in room.rejected], "expected_turn": room.expected_turn,
                "rounds_completed": room.round, "cycle": room.cycle, "dialogue": [],
                "proposal": None, "source": None, "confirm": dict(room.confirm),
                "verdict": dict(room.verdict), "verdict_open": False, "settling": False,
                "fallback_optin": dict(room.fallback_optin), "fallback_armed": False,
            }, cmid))
            return
        if not upcoming(window(room.proposal)):
            room.set_terminal("no_agreement", "方案时间已过，请重新协商。")
            await room.broadcast(room.stamp(None, "phase", {"phase": room.phase, "terminal_reason": room.terminal_reason}))
            return
        room.confirm[role] = True
        both = all(room.confirm.values())
        if both:
            room.set_terminal("done")
        await room.broadcast(room.stamp(role, "confirm", {"confirm": dict(room.confirm), "both_confirmed": both}, cmid))
        if both:
            await room.broadcast(room.stamp(None, "phase", {"phase": "done", "confirm": dict(room.confirm), "both_confirmed": True}))

    async def _handle_fallback_ready(room: Room, role: str, ws: WebSocket, payload: dict, cmid: Optional[str]) -> None:
        if room.phase not in ("waiting", "negotiating"):
            await room.send_error(ws, "phase", "当前阶段不能变更求交意愿", cmid)
            return
        if room.fallback_armed:
            await room.send_error(ws, "already_armed", "双方均已授权，本版不可撤回", cmid)
            return
        ready = payload.get("ready")
        if not isinstance(ready, bool):
            await room.send_error(ws, "schema", "fallback_ready.ready 必须是布尔", cmid)
            return
        if room.fallback_optin[role] == ready:
            await room.send_locked(ws, {"v": PROTOCOL_V, "room": room.code, "type": "ack", "client_msg_id": cmid, "idempotent": True})
            return
        room.fallback_optin[role] = ready      # armed 前允许撤回（披露文案承诺「可随时撤回」）
        await room.broadcast(room.stamp(role, "fallback_ready", {"fallback_optin": dict(room.fallback_optin)}, cmid))
        if room.fallback_optin["a"] and room.fallback_optin["b"]:
            room.fallback_armed = True
            await room.broadcast(room.stamp(None, "phase", {"fallback_armed": True, "phase": room.phase}))

    async def _handle_accept_sets(room: Room, role: str, ws: WebSocket, payload: dict, cmid: Optional[str]) -> None:
        if not room.fallback_armed:
            await room.send_error(ws, "not_armed", "双方都确认求交意愿后才允许提交接受集", cmid)
            return
        if room.phase in TERMINAL_PHASES:
            await room.send_error(ws, "phase", "房间已终态", cmid)
            return
        if room.phase != "negotiating" or not room.settling or not room.catalog:
            await room.send_error(ws, "phase", "尚未进入本轮求交阶段", cmid)
            return
        venues = payload.get("venues")
        slots = payload.get("slots")
        ea = payload.get("explicit_any")
        if not isinstance(venues, list) or not all(isinstance(v, str) for v in venues):
            await room.send_error(ws, "schema", "accept_sets.venues 必须是字符串数组", cmid)
            return
        if not isinstance(slots, list) or not all(_valid_slot_item(s) for s in slots):
            await room.send_error(ws, "schema", "求交时段必须包含日期和精确起止时间", cmid)
            return
        if not isinstance(ea, bool):
            await room.send_error(ws, "schema", "accept_sets.explicit_any 必须是布尔", cmid)
            return
        if set(payload) - {"venues", "slots", "explicit_any"}:
            await room.send_error(ws, "schema", "accept_sets 含非白名单字段（数值底牌一律拒收）", cmid)
            return
        names = set((room.catalog or {}).get("names") or [])
        if names and not set(venues) <= names:
            await room.send_error(ws, "schema", "venues 含目录外场地", cmid)
            return
        value = {"venues": sorted(set(venues)), "slots": slots, "explicit_any": ea}
        existing = room.accept_sets[role]
        if existing is not None:
            if existing == value:
                await room.send_locked(ws, {"v": PROTOCOL_V, "room": room.code, "type": "ack", "client_msg_id": cmid, "idempotent": True})
                return
            await room.send_error(ws, "conflict", "接受集每人限交一次，且不得改值", cmid)
            return
        room.accept_sets[role] = value
        # 接受集是偏好前沿：只存中继私有字段，绝不广播给对端、绝不进公开 log（只记「已提交」事实）
        await room.broadcast(room.stamp(role, "accept_sets", {"submitted": True}, cmid))
        if room.settling and room.accept_sets["a"] is not None and room.accept_sets["b"] is not None:
            await _intersect(room)

    async def _handle_ready(room: Room, role: str, ws: WebSocket, payload: dict, cmid: Optional[str]) -> None:
        if room.phase != "waiting":
            await room.send_error(ws, "phase", "协商开始后不能变更就绪状态", cmid)
            return
        ready = payload.get("ready")
        if not isinstance(ready, bool):
            await room.send_error(ws, "schema", "ready 必须是布尔", cmid)
            return
        if room.ready[role] == ready:
            await room.send_locked(ws, {"v": PROTOCOL_V, "room": room.code, "type": "ack", "client_msg_id": cmid, "idempotent": True})
            return
        room.ready[role] = ready
        await room.broadcast(room.stamp(role, "ready", {"ready": dict(room.ready)}, cmid))

    async def _handle_leave(room: Room, role: str, ws: WebSocket, cmid: Optional[str]) -> None:
        room.last_seen[role] = 0.0
        if room.phase not in TERMINAL_PHASES:
            room.set_terminal("aborted", "一方离开了房间")
        await room.broadcast(room.stamp(role, "phase", {"phase": room.phase, "terminal_reason": room.terminal_reason,
                                                        "online": room.presence()}, cmid))

    @app.websocket("/rooms/{code}/ws")
    async def room_ws(websocket: WebSocket, code: str, token: str = Query("")) -> None:
        try:
            room = relay.get(code)
            role = relay.auth(room, token)
        except HTTPException as exc:
            await websocket.close(code=4403 if exc.status_code == 403 else 4404, reason=str(exc.detail)[:120])
            return
        if room.phase in TERMINAL_PHASES:
            await websocket.close(code=4404, reason=f"房间已终态：{room.phase}")
            return
        await websocket.accept()
        room.ws[role] = websocket
        room.joined.add(role)
        room.touch(role)
        try:
            await room.send_locked(websocket, {"v": PROTOCOL_V, "room": room.code, "type": "hello",
                                               "state": room.public_state(role)})
            await room.broadcast(room.stamp(role, "presence", {"online": room.presence()}), log=False)
            while True:
                try:
                    msg = await websocket.receive_json()
                except WebSocketDisconnect:
                    break
                except Exception:  # noqa: BLE001  非 JSON / 连接异常
                    break
                room.touch(role)
                if not isinstance(msg, dict):
                    await room.send_error(websocket, "schema", "信封必须是 JSON 对象")
                    continue
                if msg.get("v") != PROTOCOL_V:
                    await room.send_error(websocket, "version", f"协议版本不匹配（需要 v={PROTOCOL_V}），请升级客户端")
                    continue
                if str(msg.get("room") or "").upper() != room.code:
                    await room.send_error(websocket, "schema", "room 与连接房间不符")
                    continue
                mtype = msg.get("type")
                if mtype not in MSG_TYPES:
                    await room.send_error(websocket, "schema", f"未知消息类型 {mtype!r}")
                    continue
                cmid = msg.get("client_msg_id")
                if cmid is not None and not isinstance(cmid, str):
                    await room.send_error(websocket, "schema", "client_msg_id 必须是字符串")
                    continue
                payload = msg.get("payload")
                if mtype != "heartbeat" and mtype != "leave" and not isinstance(payload, dict):
                    await room.send_error(websocket, "schema", "payload 必须是对象", cmid)
                    continue
                async with room.dispatch:
                    if room.ws.get(role) is not websocket:
                        break
                    if mtype in ("turn", "verdict", "accept_sets", "fallback_ready") and msg.get("revision") != room.revision:
                        await room.send_error(websocket, "stale_revision", "本轮方案已更新", cmid)
                        continue
                    if mtype == "verdict" and (msg.get("cycle"), bool(msg.get("intersection"))) != (room.cycle, room.source == "intersection"):
                        await room.send_error(websocket, "stale_revision", "本轮终检已更新", cmid)
                        continue
                    if mtype == "invalid":
                        if room.phase == "confirming" and payload == {"revision": room.revision}:
                            room.set_terminal("no_agreement", "方案已过期或未通过本机复核，请重新协商。")
                            await room.broadcast(room.stamp(None, "phase", {"phase": room.phase,
                                                                          "terminal_reason": room.terminal_reason}))
                        continue
                    if mtype in ("confirm", "reject"):
                        await _handle_decision(room, role, websocket, mtype, payload, cmid)
                        continue
                    if cmid and cmid in room.msg_ids:
                        await room.send_locked(websocket, {"v": PROTOCOL_V, "room": room.code, "type": "ack",
                                                           "client_msg_id": cmid, "idempotent": True})
                        continue
                    if cmid:
                        room.msg_ids.add(cmid)
                    if mtype == "heartbeat":
                        before = room.presence()
                        room.touch(role)
                        if room.presence() != before:
                            await room.broadcast(room.stamp(None, "presence", {"online": room.presence()}), log=False)
                        continue
                    if mtype == "turn":
                        await _handle_turn(room, role, websocket, payload, cmid)
                    elif mtype == "ready":
                        await _handle_ready(room, role, websocket, payload, cmid)
                    elif mtype == "verdict":
                        await _handle_verdict(room, role, websocket, payload, cmid)
                    elif mtype == "fallback_ready":
                        await _handle_fallback_ready(room, role, websocket, payload, cmid)
                    elif mtype == "accept_sets":
                        await _handle_accept_sets(room, role, websocket, payload, cmid)
                    elif mtype == "leave":
                        await _handle_leave(room, role, websocket, cmid)
                        break
        except WebSocketDisconnect:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.info("room=%s ws_error=%s", room.code, type(exc).__name__)
        finally:
            # 新连接可能已接替同一角色，旧连接退出不能把它标成离线。
            if room.ws.get(role) is websocket:
                room.ws.pop(role, None)
                room.last_seen[role] = 0.0
                try:
                    await room.broadcast(room.stamp(None, "presence", {"online": room.presence()}), log=False)
                except Exception:  # noqa: BLE001
                    pass

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=DEFAULT_PORT, log_config=None, access_log=False)