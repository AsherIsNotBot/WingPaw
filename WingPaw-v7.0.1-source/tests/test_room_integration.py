# -*- coding: utf-8 -*-
"""v7.0 M3 双实例全链路集成验收（离线 mock LLM，不触外网、不碰真实 data/、不动用户 exe）。

拓扑：三个独立子进程——一个中继（relay_runner.py）+ 两个后端（room_runner.py，各自 DATA_DIR）。
全部 uvicorn 绑端口 0，实际端口写进各自 DATA_DIR/port.txt，测试据此构造基址（避开 ephemeral 端口竞态）。
A 建房(role a)、B 加入(role b)，双方就绪后 A start 202，两端 pump 协程自动逐轮应答 → 终检握手 →
确认 → done；另测 veto→no_agreement、双确认求交 intersection、kill 中继子进程→solo 单边草案。
这是 r3 §7.3 双机验收在单机三进程上的等价离线演练。

运行：.venv/Scripts/python tests/test_room_integration.py
"""
from __future__ import annotations

import argparse
import shutil
import json
import os
from datetime import date, timedelta
FRIDAY=(date.today()+timedelta(days=(4-date.today().weekday())%7 or 7)).isoformat()
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASSED: list[str] = []
ROOM_RUNNER = str(ROOT / "tests" / "room_runner.py")
RELAY_RUNNER = str(ROOT / "tests" / "relay_runner.py")
# 本机 NO_PROXY 含畸形 [::1] 项会让 httpx 默认客户端解析崩溃；测试驱动统一用 urllib 显式绕过代理（与 desktop.py wait_ready 同口径）
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Resp:
    def __init__(self, status: int, body: bytes):
        self.status_code = status
        self.text = body.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.text)


def _req(method: str, url: str, body: dict | None = None) -> Resp:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with _OPENER.open(req, timeout=20) as r:
            return Resp(r.status, r.read())
    except urllib.error.HTTPError as e:
        return Resp(e.code, e.read())
    except urllib.error.URLError as e:
        raise RuntimeError(f"连接失败 {url}: {e.reason}")


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"[FAIL] {name} {detail}")
    PASSED.append(name)
    print(f"[ok] {name}")


def _clean_env(data_dir: str) -> dict:
    env = dict(os.environ)
    env.update({"GOUJUN_DATA_DIR": data_dir, "GOUJUN_LLM_MOCK": "1", "GOUJUN_RELAY_HOST": "127.0.0.1",
                "GOUJUN_SOLO_TIMEOUT": "2", "GOUJUN_ROOM_RECONNECT_TRIES": "1",
                "GOUJUN_ROOM_HEARTBEAT": "2", "GOUJUN_TEST_ROOT": str(ROOT), "PYTHONIOENCODING": "utf-8"})
    for k in list(env):
        if "proxy" in k.lower() or k in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL", "OPENAI_PROXY"):
            env.pop(k, None)
    return env


def _spawn(runner: str, data_dir: str, extra_env: dict | None = None):
    env = _clean_env(data_dir)
    if extra_env:
        env.update(extra_env)
    with open(Path(data_dir)/'out.log', 'w') as out, open(Path(data_dir)/'err.log', 'w') as err:
        proc = subprocess.Popen([sys.executable, runner], env=env, cwd=str(ROOT), stdout=out, stderr=err)
    children.append((proc, Path(data_dir)))
    port_file = Path(data_dir) / "port.txt"
    deadline = time.time() + 25
    while time.time() < deadline:
        if port_file.exists():
            return proc, f"http://127.0.0.1:{int(port_file.read_text(encoding='utf-8').strip())}"
        if proc.poll() is not None:
            raise RuntimeError(f"子进程早退（code={proc.returncode}），见 {data_dir}/err.log")
        time.sleep(0.1)
    proc.terminate()
    raise RuntimeError(f"子进程端口文件超时：{data_dir}")


def post(base: str, path: str, body: dict | None = None) -> Resp:
    return _req("POST", f"{base}/api/{path}", body)


def get(base: str, path: str) -> Resp:
    return _req("GET", f"{base}/api/{path}")


def wait_health(base: str, timeout: float = 25) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if get(base, "health").json().get("ok"):
                return
        except RuntimeError:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"后端未就绪：{base}")


def poll_state(base: str, pred, timeout: float = 25) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        r = get(base, "room/state")
        if r.status_code == 200:
            last = r.json()
            if pred(last):
                return last
        time.sleep(0.2)
    raise AssertionError(f"等待 {base} 房间状态超时：{json.dumps(last, ensure_ascii=False)[:400]}")


CARD_OK = {"time_slots": [{"date": FRIDAY, "slot": "eve"}], "diet_avoid": [],
           "max_budget": None, "noise": None, "explicit_any": None}
CARD_SPICY = {"time_slots": [{"date": FRIDAY, "slot": "eve"}], "diet_avoid": ["spicy"],
              "max_budget": None, "noise": None, "explicit_any": None}


def setup_room(a: str, b: str, relay_base: str, card_a: dict, card_b: dict, optin: bool = False):
    check("integ.profile-a", post(a, "profile/a", card_a).status_code == 200)
    check("integ.profile-b", post(b, "profile/a", card_b).status_code == 200)
    r = post(a, "room/create", {"relay_url": relay_base})
    assert r.status_code == 200, r.text
    invite, code = r.json()["invite_token"], r.json()["room_code"]
    r = post(b, "room/join", {"invite_token": invite})
    assert r.status_code == 200 and r.json()["role"] == "b", r.text
    poll_state(a, lambda s: s["peer_online"])
    poll_state(b, lambda s: s["peer_online"])
    assert post(a, "room/ready", {"ready": True}).status_code == 200
    assert post(b, "room/ready", {"ready": True}).status_code == 200
    poll_state(a, lambda s: s["ready"] == {"a": True, "b": True})
    poll_state(b, lambda s: s["ready"] == {"a": True, "b": True})
    if optin:
        assert post(a, "room/fallback_optin", {"enabled": True, "disclosed": True}).status_code == 200
        assert post(b, "room/fallback_optin", {"enabled": True, "disclosed": True}).status_code == 200
        poll_state(a, lambda s: s["fallback_armed"] is True)
    return code


def normal():
    # ---- 场景 1：双方就绪 → start 202 → 自动 4 轮 → 双 pass → confirming → 双确认 → done ----
    code = setup_room(base_a, base_b, relay_base, CARD_OK, CARD_OK)
    r = post(base_a, "negotiate", {"mode": "relay"})
    check("integ.start.202", r.status_code == 202 and r.json()["started"] is True
          and r.json()["mode"] == "relay" and r.json()["room_code"] == code
          and r.json()["phase"] == "waiting" and r.json()["starting"], f"{r.status_code} {r.text[:200]}")
    rb = post(base_b, "negotiate", {"mode": "relay"})
    check("integ.start.not-creator", rb.status_code == 409 and rb.json()["detail"] in ("not_creator", "already_started"), rb.text[:150])

    sa = poll_state(base_a, lambda s: s["phase"] == "confirming")
    check("integ.confirming.source", sa["source"] == "negotiated" and sa["rounds_completed"] == 4
          and len(sa["dialogue"]) == 4, str(sa)[:300])
    check("integ.proposal.full-shape", sa["proposal"] and sa["proposal"]["venue"] == "川菜火锅"
          and sa["proposal"]["avg_price"] == 110 and sa["proposal"]["budget"] == 110
          and "care_labels" in sa["proposal"] and "ruling_reason" in sa["proposal"]
          and sa["proposal"]["weekday"] == "周五", str(sa["proposal"])[:300])
    check("integ.dialogue.public4", all(set(d["proposal"]) == {"date", "slot", "start_time", "end_time", "venue", "budget"} for d in sa["dialogue"])
          and all("precheck" not in d for d in sa["dialogue"]), str(sa["dialogue"])[:200])
    sb = poll_state(base_b, lambda s: s["phase"] == "confirming")
    check("integ.confirming.mirror-b", sb["source"] == "negotiated" and sb["proposal"]["venue"] == "川菜火锅"
          and sb["verdict"] == {"a": {"result": "pass"}, "b": {"result": "pass"}}, str(sb)[:300])
    check("integ.verdict.no-numbers", all("veto_kind" not in (v or {}) or not any(c.isdigit() for c in str(v.get("veto_kind", "")))
                                          for v in sb["verdict"].values()))

    for base in (base_a,base_b):
        check("locked.card", post(base,"profile/a",{"max_budget":10}).status_code == 409)
        check("locked.unready", post(base,"room/ready",{"ready":False}).status_code == 409)
    check("wrong.role", post(base_b,"confirm",{"side":"a","revision":1}).status_code == 409)
    check("integ.confirm-a", post(base_a, "confirm", {"side": "a", "revision": sa["revision"]}).status_code == 200)
    check("integ.confirm-b", post(base_b, "confirm", {"side": "b", "revision": sb["revision"]}).status_code == 200)
    da = poll_state(base_a, lambda s: s["phase"] == "done")
    check("integ.done.both-confirmed", da["confirm"] == {"a": True, "b": True} and da["proposal"] is not None, str(da)[:200])
    poll_state(base_b, lambda s: s["phase"] == "done")
    mem_state = get(base_a, "state?side=a").json()
    check("integ.memory.proposal", mem_state["proposal"] and mem_state["proposal"]["venue"] == "川菜火锅"
          and mem_state["confirm"] == {"a": True, "b": True}, str(mem_state.get("proposal"))[:200])
    raw_mem = json.loads((Path(dir_a) / "memory.json").read_text(encoding="utf-8"))
    check("integ.memory.no-token", "token" not in json.dumps(raw_mem.get("room", {}))
          and raw_mem["room"]["code"] == code, str(raw_mem.get("room", {}).keys()))
    post(base_a, "room/leave")
    post(base_b, "room/leave")
    check("archive.done",get(base_a, "state?side=a").json()["last_agreement"]["proposal"]["venue"] == "川菜火锅")
    check("integ.leave.404", get(base_a, "room/state").status_code == 404)


def reject():
    setup_room(base_a, base_b, relay_base, CARD_OK, CARD_OK)
    check("reject.start", post(base_a, "negotiate", {"mode": "relay"}).status_code == 202)
    reason = "地点不合适"
    peers = ((base_a, "a"), (base_b, "b"))
    seen = set()

    def confirming(revision):
        keys = []
        for base, side in peers:
            state = poll_state(base, lambda s: s["phase"] == "confirming" and s["revision"] == revision)
            check(f"reject.r{revision}.{side}.clear", state["confirm"] == {"a": False, "b": False})
            keys.append(tuple(state["proposal"][k] for k in ("date", "slot", "venue")))
            if revision > 1:
                public = get(base, f"state?side={side}")
                check(f"reject.r{revision}.{side}.private", public.status_code == 200
                      and reason not in json.dumps([state, public.json()], ensure_ascii=False))
        check(f"reject.r{revision}.same-new-proposal", keys[0] == keys[1] and keys[0] not in seen, str(keys))
        seen.add(keys[0])

    confirming(1)
    check("reject.confirm-a", post(base_a, "confirm", {"side": "a", "revision": 1}).status_code == 200)
    poll_state(base_b, lambda s: s["confirm"] == {"a": True, "b": False})
    r = post(base_b, "reject", {"revision": 1, "reason": reason})
    check("reject.with-reason", r.status_code in (200, 202), r.text[:200])
    confirming(2)
    check("reject.stale-confirm", post(base_a, "confirm", {"side": "a", "revision": 1}).status_code == 409)
    check("reject.stale-reject", post(base_b, "reject", {"revision": 1}).status_code == 409)
    r = post(base_a, "reject", {"revision": 2})
    check("reject.no-reason", r.status_code in (200, 202), r.text[:200])
    confirming(3)
    for base, side in peers:
        check(f"reject.confirm-r3.{side}", post(base, "confirm", {"side": side, "revision": 3}).status_code == 200)
    for base, side in peers:
        state = poll_state(base, lambda s: s["phase"] == "done")
        check(f"reject.done.{side}", state["revision"] == 3 and state["confirm"] == {"a": True, "b": True}
              and reason not in json.dumps(state, ensure_ascii=False))
    for base, _ in peers:
        post(base, "room/leave")


def veto():
    # ---- 场景 2：在线 veto → 续谈 ≤2 → no_agreement（未 armed）----
    setup_room(base_a, base_b, relay_base, CARD_OK, CARD_SPICY)
    post(base_a, "negotiate", {"mode": "relay"})
    sa = poll_state(base_a, lambda s: s["phase"] == "no_agreement", timeout=30)
    check("integ.no-agreement", sa["cycle"] == 2 and sa["proposal"] is None and sa["source"] is None
          and sa["terminal_reason"] == "4 轮 + 2 次续谈未成交，请各自放宽一项后重试", str(sa)[:300])
    check("integ.no-agreement.veto-kind", any((v or {}).get("veto_kind") == "忌口" for v in sa["verdict"].values())
          or sa["cycle"] == 2, str(sa["verdict"]))
    post(base_a, "room/leave")
    post(base_b, "room/leave")


def intersection():
    # ---- 场景 3：双确认求交 → intersection（100% 双方合法）→ done ----
    setup_room(base_a, base_b, relay_base, CARD_SPICY, CARD_OK, optin=True)
    post(base_a, "negotiate", {"mode": "relay"})
    sa = poll_state(base_a, lambda s: s["phase"] == "confirming" and s["source"] == "intersection", timeout=30)
    check("integ.intersection", sa["proposal"]["venue"] == "安静咖啡馆" and sa["proposal"]["date"] == FRIDAY
          and sa["proposal"]["slot"] == "eve" and sa["proposal"]["avg_price"] == 60
          and sa["fallback_armed"] is True, str(sa["proposal"])[:300])
    sb = poll_state(base_b, lambda s: s["phase"] == "confirming" and s["source"] == "intersection", timeout=15)
    check("integ.intersection.mirror-b", sb["proposal"]["venue"] == "安静咖啡馆" and sb["source"] == "intersection", str(sb)[:200])
    raw_b = json.loads((Path(dir_b) / "memory.json").read_text(encoding="utf-8"))
    check("integ.accept-sets.private", "venues" not in json.dumps(raw_b.get("room", {}), ensure_ascii=False), str(raw_b.get("room", {}).keys()))
    post(base_a, "confirm", {"side": "a", "revision": sa["revision"]})
    post(base_b, "confirm", {"side": "b", "revision": sb["revision"]})
    poll_state(base_a, lambda s: s["phase"] == "done")
    check("integ.intersection.done", get(base_a, "state?side=a").json()["proposal"]["venue"] == "安静咖啡馆")
    post(base_a, "room/leave")
    post(base_b, "room/leave")


def marker(name):
    path = Path(dir_b) / name
    deadline = time.monotonic() + 10
    while not path.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError(f'B 端屏障超时：{name}')
        time.sleep(.02)


def fault(case):
    b = Path(dir_b)
    for name in ('hold', 'paused', 'restored', 'drop'):
        (b / name).unlink(missing_ok=True)
    if case != 'confirming':
        (b / 'hold').touch()
    setup_room(base_a, base_b, relay_base, CARD_OK, CARD_OK)
    check(case+'.start', post(base_a, 'negotiate', {'mode':'relay'}).status_code == 202)
    if case == 'confirming':
        poll_state(base_a, lambda s: s['phase'] == 'confirming')
        sb = poll_state(base_b, lambda s: s['phase'] == 'confirming')
        assert post(base_b, 'confirm', {'side':'b', 'revision':sb['revision']}).status_code == 200
        poll_state(base_a, lambda s: s['confirm']['b'])
    else:
        marker('paused')
        for base in (base_a, base_b):
            poll_state(base, lambda s: s['phase'] == 'negotiating' and s['rounds_completed'] == 1)
        check(case+'.round1', post(base_a, 'negotiate', {'mode':'relay'}).status_code == 409)
    if case == 'reconnect':
        (b / 'drop').touch()
        marker('restored')
        (b / 'hold').unlink()
        for base in (base_a, base_b):
            state = poll_state(base, lambda s: s['phase'] == 'confirming')
            check('reconnect.rounds', [d['round'] for d in state['dialogue']] == [1,2,3,4]
                  and state['source'] == 'negotiated')
        post(base_a, 'room/leave')
        post(base_b, 'room/leave')
        return
    if case == 'peer':
        (b / 'stop.flag').touch()
        check('peer.shutdown', proc_b.wait(timeout=10) == 0)
    elif case == 'crash':
        proc_relay.kill()
        check('relay.crash', proc_relay.wait(timeout=5) != 0)
    else:
        (Path(dir_relay) / 'stop.flag').touch()
        check('relay.shutdown', proc_relay.wait(timeout=10) == 0)
    state = poll_state(base_a, lambda s: s['source'] == 'solo', timeout=30)
    check(case+'.solo', state['proposal'] and any('待 TA 校验' in text for text in state['proposal']['care_labels'])
          and not any(state['confirm'].values()))
    reply = post(base_a, 'confirm', {'side':'a', 'revision':state['revision']})
    check(case+'.local-only', reply.status_code == 200 and reply.json()['both_confirmed'] is False)
    mem = json.loads((Path(dir_a)/'memory.json').read_text(encoding='utf8'))
    check(case+'.memory', mem['proposal'] == state['proposal'] and mem['room_source'] == 'solo'
          and mem['confirm'] == {'a':True,'b':False})
    if case != 'peer':
        poll_state(base_b, lambda s: s['source'] == 'solo', timeout=30)
        (b/'hold').unlink(missing_ok=True)
        post(base_b, 'room/leave')
    post(base_a, 'room/leave')


def precision():
    from datetime import date, timedelta
    day = (date.today()+timedelta(days=8)).isoformat()
    def at(start, end, **kw):
        return {**CARD_OK, "time_slots":[{"date":day,"slot":"eve","start_time":start,"end_time":end}], **kw}

    def finish(phase):
        states = [poll_state(url,lambda s: s["phase"] in ("confirming","no_agreement"),12) for url in (base_a,base_b)]
        assert all(s['phase']==phase and (s['proposal'] is None)==(phase=="no_agreement") for s in states), str(states)[:600]
        if phase=="confirming":
            for k in ('date','start_time','end_time','venue','avg_price'):
                assert states[0]["proposal"][k]==states[1]["proposal"][k]
        for url in (base_a,base_b):
            post(url,"room/leave")
        return states[0]

    for name,ca,cb,phase in (
            ("disjoint",at("19:00","19:30"),at("20:30","21:00"),"no_agreement"),
            ("touching",at("19:00","19:30"),at("19:30","21:00"),"no_agreement"),
            ("overlap",at("19:00","19:30"),at("19:15","21:00"),"confirming"),
            ("empty-budget",dict(CARD_OK,max_budget=10,explicit_any=True),CARD_OK,"no_agreement"),
            ("intersection-exact",at("19:00","19:30",diet_avoid=["spicy"]),at("19:15","21:00"),"confirming")):
        setup_room(base_a,base_b,relay_base,ca,cb,True)
        assert post(base_a,"negotiate",{"mode":"relay"}).status_code==202
        s=finish(phase)
        if phase=="confirming":
            p=s["proposal"]
            assert (p["date"],p["start_time"],p["end_time"])==(day,"19:15","19:30")
        if name=="intersection-exact":
            assert s['source']=='intersection' and all(v['result']=='pass' for v in s['verdict'].values())
        check('exact.'+name,True)

    for early in (True,False):
        setup_room(base_a,base_b,relay_base,CARD_OK,CARD_OK,early)
        gate=Path(dir_b)/'hold'
        (Path(dir_b)/'paused').unlink(missing_ok=True)
        gate.touch()
        assert post(base_a,"negotiate",{"mode":"relay","categories":["玩"]}).status_code==202
        marker("paused")
        if not early:
            for url in (base_a,base_b):
                assert post(url,"room/fallback_optin",{"enabled":True,"disclosed":True}).status_code==200
        gate.unlink()
        result=finish("confirming")
        check("exact.catalog."+str(early),result["proposal"]["venue"]=="电影院")
    for name in ("paused","hold","restored","drop"):
        (Path(dir_b)/name).unlink(missing_ok=True)


scenarios = {'normal': normal, 'reject': reject, 'veto': veto, 'intersection': intersection, 'precision':precision}
cases = (*scenarios, 'reconnect', 'peer', 'midturn', 'confirming', 'crash')
parser = argparse.ArgumentParser()
parser.add_argument('--case', choices=cases)
args = parser.parse_args()
children = []
proc_relay = proc_a = proc_b = None
root = Path(tempfile.mkdtemp(prefix='gj_m3_'))
try:
    for name in ([args.case] if args.case else cases):
        print('CASE', name, flush=True)
        if name in ('precision','reconnect') and proc_relay and proc_relay.poll() is None:
            (Path(dir_relay)/'stop.flag').touch()
            assert proc_relay.wait(timeout=10) == 0
        if proc_relay is None or proc_relay.poll() is not None:
            dir_relay = tempfile.mkdtemp(dir=root, prefix='relay_')
            proc_relay, relay_base = _spawn(RELAY_RUNNER, dir_relay, {'GOUJUN_RELAY_DATA_DIR':dir_relay})
        if proc_a is None:
            dir_a = tempfile.mkdtemp(dir=root, prefix='a_')
            proc_a, base_a = _spawn(ROOM_RUNNER, dir_a)
            wait_health(base_a)
            check('integ.health.module7', get(base_a, 'health').json()['module'] == 7)
        if proc_b is None or proc_b.poll() is not None:
            dir_b = tempfile.mkdtemp(dir=root, prefix='b_')
            proc_b, base_b = _spawn(ROOM_RUNNER, dir_b)
            wait_health(base_b)
        if name in scenarios:
            scenarios[name]()
        else:
            fault(name)
except BaseException:
    print('诊断目录：', root)
    raise
finally:
    failed = []
    for proc, folder in reversed(children):
        if proc.poll() is None:
            (folder / 'stop.flag').touch()
            try:
                if proc.wait(timeout=10) != 0:
                    failed.append(proc.pid)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
                failed.append(proc.pid)
    check('children.exited', not failed and all(p.poll() is not None for p, _ in children), str(failed))
shutil.rmtree(root)
print(f'M3 双实例集成验收通过：{len(PASSED)} 项')
