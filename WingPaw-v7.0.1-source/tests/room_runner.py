"""隔离后端；文件屏障只装在测试子进程，不向正式服务添加调试接口。"""
import asyncio
import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.environ['GOUJUN_TEST_ROOT'])
import uvicorn
import main

root = Path(os.environ['GOUJUN_DATA_DIR'])
original_turn = main._RoomClient._do_turn
original_sync = main._RoomClient._sync_state


async def gated_turn(room, rnd):
    gate = root / 'hold'
    if rnd == 2 and gate.exists():
        (root / 'paused').touch()
        async with asyncio.timeout(45):
            while gate.exists():
                await asyncio.sleep(.02)
                if (root / 'drop').exists():
                    (root / 'drop').unlink()
                    await room._ws.close(code=1012)
    await original_turn(room, rnd)


def synced(room, state):
    original_sync(room, state)
    if (root / 'paused').exists():
        (root / 'restored').touch()


main._RoomClient._do_turn = gated_turn
main._RoomClient._sync_state = synced
config = uvicorn.Config(main.app, host='127.0.0.1', port=0, log_config=None, access_log=False,
                        loop='asyncio', http='h11', lifespan='on', timeout_graceful_shutdown=3)
server = uvicorn.Server(config)
thread = threading.Thread(target=server.run, daemon=True)
thread.start()
deadline = time.monotonic() + 20
while not server.started and thread.is_alive() and time.monotonic() < deadline:
    time.sleep(.02)
if not server.started:
    raise RuntimeError('后端未就绪')
port = server.servers[0].sockets[0].getsockname()[1]
(root / 'port.tmp').write_text(str(port), encoding='utf-8')
(root / 'port.tmp').replace(root / 'port.txt')
while thread.is_alive() and not (root / 'stop.flag').exists():
    thread.join(.1)
server.should_exit = True
thread.join(8)
if thread.is_alive():
    raise RuntimeError('后端退出超时')
