"""Windows 桌面双实例验收：真实隐藏 WebView2 窗口，隔离目录，内嵌中继只绑定回环。"""
import json
import os
from datetime import date, timedelta
FRIDAY=(date.today()+timedelta(days=(4-date.today().weekday())%7 or 7)).isoformat()
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def child():
    import desktop
    import webview
    folder = Path(os.environ['GOUJUN_DATA_DIR'])
    create, start = webview.create_window, webview.start
    windows = []

    def hidden(title, url, **kw):
        w = create(title, url, hidden=True, focus=False, **kw)
        windows.append((w, url))
        return w

    def monitor():
        w, url = windows[0]
        deadline = time.monotonic() + 75
        try:
            while time.monotonic() < deadline and not (folder/'stop').exists():
                if w.events.loaded.is_set():
                    check_import_ui(w, folder)
                    check_file_and_card(w, folder)
                    (folder/'url').write_text(url.rstrip('/'), encoding='utf8')
                    break
                time.sleep(.1)
            checked = False
            while time.monotonic() < deadline and not (folder/'stop').exists():
                if (folder/'refresh').exists() and not checked:
                    checked = True
                    w.evaluate_js("location.reload()")
                    wait_for(lambda: w.evaluate_js("document.querySelector('#role')?.textContent") in ("房主","受邀方"), 12)
                    if folder.name == 'B':
                        assert w.evaluate_js("!document.querySelector('#imports').hidden && document.querySelector('#role').textContent==='受邀方' && document.querySelector('#summary').textContent.includes('UI test')")
                    (folder/'ui-loaded').touch()
                if (folder/'respond').exists() and not (folder/'responded').exists():
                    wait_for(lambda: w.evaluate_js("!!document.querySelector('#plan [data-act=confirm]:enabled')"), 12)
                    assert w.evaluate_js("document.querySelectorAll('#talk .speech').length === 4")
                    w.evaluate_js("document.querySelector('#plan [data-act=confirm]').click()")
                    (folder/'responded').touch()
                time.sleep(.1)
        except Exception as exc:
            info = w.evaluate_js("""(() => ({dialogs:[...document.querySelectorAll('dialog[open]')].map(d=>d.id), 
                summary:document.querySelector('#summary')?.textContent, accept:document.querySelector('#decision')?.returnValue,
                errors:[...document.querySelectorAll('.feedback')].map(el=>el.innerText).filter(Boolean),
                warnings:window.testErrors, toast:document.querySelector('#toast')?.innerText}))()""")
            print('UI failure', json.dumps(info),flush=True)
            (folder/'ui-error').write_text(repr(exc), encoding='utf8')
            raise
        finally:
            w.destroy()

    def alert(message):
        if '已经在运行' not in message:
            raise RuntimeError(message)
        (folder/'duplicate').touch()

    desktop._alert = alert
    webview.create_window = hidden
    webview.start = lambda: start(monitor, gui='edgechromium', storage_path=str(folder/'browser'))
    return desktop.main()


def check_import_ui(w, folder):
    js = w.evaluate_js
    wait_for(lambda: js("!!document.querySelector('#imports:enabled') && !!document.querySelector('#actions [data-act=shot]:enabled')"), 12)
    js("window.testErrors=[];window.addEventListener('error',e=>testErrors.push(e.message));window.addEventListener('unhandledrejection',e=>testErrors.push(String(e.reason)));document.querySelector('#imports').click()")
    for mode in ("select", "paste", "drop"):
        js("""(() => {
            const c = document.createElement('canvas');
            c.width = 400; c.height = 320;
            c.getContext('2d').fillText('WingPaw test', 20, 20);
            const bytes = Uint8Array.from(atob(c.toDataURL().split(',')[1]), b=>b.charCodeAt(0));
            const dt = new DataTransfer();
            dt.items.add(new File([bytes], 'test.png', {type:'image/png'}));
            const mode = '%s';
            if (mode==='select') {
                const el=document.querySelector('#shotFile');
                el.files=dt.files; el.dispatchEvent(new Event('change'));
            } else if (mode==='paste') {
                document.querySelector('#intake').dispatchEvent(new ClipboardEvent('paste',{clipboardData:dt,bubbles:true}));
            } else {
                document.querySelector('#intake').dispatchEvent(new DragEvent('drop',{dataTransfer:dt,bubbles:true}));
            }
            return true;
        })()""" % mode)
        wait_for(lambda: js("!!document.querySelector('#preview[open] .pv-row')"), 10)
        js("document.querySelector('#preview [data-act=dismiss-preview]').click()")
        wait_for(lambda: js("!document.querySelector('#preview').open"))
    js("document.querySelector('#importBox').close()")
    assert not (folder/'memory.json').exists() or not json.loads((folder/'memory.json').read_text(encoding='utf8')).get('messages')


def check_file_and_card(w, folder):
    js=w.evaluate_js
    js("""(() => {
        document.querySelector('#imports').click();
        const dt=new DataTransfer();
        dt.items.add(new File(['[%s 09:00] 我: wingpaw-ui'], 'test.txt', {type:'text/plain'}));
        const f=document.querySelector('#chatFile');
        f.files=dt.files;
        f.dispatchEvent(new Event('change'));
    })()""" % date.today())
    wait_for(lambda:js("!!document.querySelector('#preview[open] .pv-row')"))
    js("document.querySelector('#pvName').value='UI test';document.querySelector('[data-act=pv-confirm]').click()")
    wait_for(lambda:js("document.querySelector('#decision').open"))
    assert js("document.querySelector('#askText').textContent.includes('新增 1 条')")
    js("document.querySelector('#accept').click()")
    wait_for(lambda:js("!document.querySelector('#preview').open && document.querySelector('#summary').textContent.includes('UI test')"))
    js("document.querySelector('#importBox').close()")
    wait_for(lambda:js("!!document.querySelector('[data-act=card]:enabled')"))
    js("document.querySelector('[data-act=card]').click()")
    js("document.querySelector('#access [name=date]').value='%s';document.querySelector('#saveCard').click()" % FRIDAY)
    wait_for(lambda:js("!document.querySelector('#access').open && !!document.querySelector('[data-act=card]:enabled')"))
    js("document.querySelector('[data-act=card]').click()")
    assert js("document.querySelector('#access [name=date]').value")==FRIDAY
    js("document.querySelector('#access [name=max_budget]').value='190';document.querySelector('#saveCard').click()")
    wait_for(lambda:js("!document.querySelector('#access').open && !!document.querySelector('[data-act=card]:enabled')"))
    profile=json.loads((folder/'profile_a.json').read_text(encoding='utf8'))
    assert len(profile['time_slots'])==1 and profile['max_budget']['value']==190


def wait_for(predicate, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.1)
    raise TimeoutError('桌面验收超时')


opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def api(base, route, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(base+'/api/'+route, data=data, headers={'Content-Type':'application/json'})
    with opener.open(req, timeout=12) as response:
        return json.load(response)


def run(root):
    children = []
    a, b = root/'A', root/'B'
    a.mkdir()
    b.mkdir()
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]

    def spawn(folder):
        env = {k:v for k,v in os.environ.items() if 'proxy' not in k.lower() and not k.startswith('OPENAI_')}
        env.update(GOUJUN_DATA_DIR=str(folder), GOUJUN_LLM_MOCK='1', GOUJUN_RELAY_HOST='127.0.0.1',
                   GOUJUN_RELAY_PORT=str(port), PYTHONIOENCODING='utf-8')
        proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'child'], cwd=ROOT, env=env)
        children.append(proc)
        return proc

    try:
        pa, pb = spawn(a), spawn(b)
        for folder, proc in ((a,pa), (b,pb)):
            wait_for(lambda: (folder/'url').exists() or proc.poll() is not None)
            assert proc.poll() is None, (folder/'ui-error').read_text(encoding='utf8') if (folder/'ui-error').exists() else str(proc.returncode)
        urls = [(d/'url').read_text(encoding='utf8') for d in (a,b)]
        assert urls[0] != urls[1] and all(api(url,'health')['ok'] for url in urls)
        print('[ok] 两个独立 WebView2 窗口已加载，端口不同，选图、粘贴、拖放均到达预览，取消未写入')
        assert spawn(a).wait(timeout=15) == 0 and (a/'duplicate').exists()
        print('[ok] 相同数据目录拒绝重复启动')
        for url in urls:
            s=api(url,'state')
            assert s['messages_count']==1 and len(s['profile']['time_slots'])==1
        print('[ok] 文件导入预览与确认，偏好回显和只改预算保留时段')
        room = api(urls[0], 'room/create', {'host_lan':True, 'lan_ip':'127.0.0.1'})
        api(urls[1], 'room/join', {'invite_token':room['invite_token']})
        for folder in (a,b):
            (folder/'refresh').touch()
        for folder in (a,b):
            wait_for(lambda: (folder/'ui-loaded').exists())
        for url in urls:
            api(url,'room/ready',{'ready':True})
        wait_for(lambda: all(api(urls[0],'room/state')['ready'].values()))
        api(urls[0],'negotiate',{'mode':'relay'})
        for folder in (a,b):
            (folder/'respond').touch()
        for url in urls:
            wait_for(lambda: api(url,'room/state')['phase']=='done')
        print('[ok] 内嵌中继、双端谈判、双确认')
    finally:
        for folder in (b,a):
            (folder/'stop').touch()
        for proc in children:
            try:
                proc.wait(timeout=16)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
    assert all(p.returncode == 0 for p in children)
    for number in [port] + [int(url.rsplit(':',1)[1]) for url in urls]:
        with socket.socket() as sock:
            sock.settimeout(.5)
            assert sock.connect_ex(('127.0.0.1', number)) != 0
    print('[ok] 关窗后两个主服务和内嵌中继均停止监听')


if __name__ == '__main__':
    if os.name != 'nt':
        raise SystemExit('需要 Windows 和 WebView2')
    if sys.argv[1:] == ['child']:
        raise SystemExit(child())
    with tempfile.TemporaryDirectory(prefix='gj_desktop_', ignore_cleanup_errors=True) as directory:
        run(Path(directory))
