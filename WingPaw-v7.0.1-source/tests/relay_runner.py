"""独立回环中继。stop.flag 触发 uvicorn 正常停机，硬断由父进程独立测试。"""
import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.environ['GOUJUN_TEST_ROOT'])
import uvicorn
import relay

root = Path(os.environ['GOUJUN_RELAY_DATA_DIR'])
server = uvicorn.Server(uvicorn.Config(relay.create_app(), host='127.0.0.1', port=0,
    log_config=None, access_log=False, loop='asyncio', http='h11', lifespan='on',
    timeout_graceful_shutdown=3))
thread = threading.Thread(target=server.run, daemon=True)
thread.start()
deadline = time.monotonic() + 20
while not server.started and thread.is_alive() and time.monotonic() < deadline:
    time.sleep(.02)
if not server.started:
    raise RuntimeError('中继未就绪')
port = server.servers[0].sockets[0].getsockname()[1]
(root / 'port.tmp').write_text(str(port), encoding='utf-8')
(root / 'port.tmp').replace(root / 'port.txt')
while thread.is_alive() and not (root / 'stop.flag').exists():
    thread.join(.1)
server.should_exit = True
thread.join(8)
if thread.is_alive():
    raise RuntimeError('中继退出超时')
