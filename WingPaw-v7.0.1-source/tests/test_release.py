"""Exercise two copies of the exact Windows release with isolated, disposable profiles."""
import ctypes
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from ctypes import wintypes
from datetime import date, timedelta
from pathlib import Path

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def api(base, path, data=None):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(base + '/api/' + path, data=body, headers={'Content-Type': 'application/json'})
    with opener.open(req, timeout=8) as response:
        return json.load(response)


def wait(fn, timeout=30):
    deadline = time.monotonic()+timeout
    while time.monotonic()<deadline:
        value = fn()
        if value:
            return value
        time.sleep(.1)
    raise TimeoutError(str(fn))


def window_of(exe):
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    user = ctypes.WinDLL('user32')
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE,wintypes.DWORD,wintypes.LPWSTR,ctypes.POINTER(wintypes.DWORD))
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    user.GetWindowThreadProcessId.argtypes = (wintypes.HWND,ctypes.POINTER(wintypes.DWORD))
    user.GetWindowTextW.argtypes = (wintypes.HWND,wintypes.LPWSTR,ctypes.c_int)
    matches = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL,wintypes.HWND,wintypes.LPARAM)
    def collect(hwnd,_):
        title = ctypes.create_unicode_buffer(512)
        user.GetWindowTextW(hwnd,title,len(title))
        if title.value != "WingPaw":
            return True
        pid = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd,ctypes.byref(pid))
        handle = kernel.OpenProcess(0x1000,False,pid.value)
        if handle:
            try:
                name = ctypes.create_unicode_buffer(32768)
                size = wintypes.DWORD(len(name))
                if kernel.QueryFullProcessImageNameW(handle,0,name,ctypes.byref(size)) and Path(name.value) == exe:
                    matches.append(hwnd)
            finally:
                kernel.CloseHandle(handle)
        return True
    user.EnumWindows(collect,0)
    return next(iter(matches),None)


def exercise(original, root):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        port=sock.getsockname()[1]
    copies=[]
    urls=[]
    day=(date.today()+timedelta(days=3)).isoformat()
    try:
        for label in 'AB':
            folder=root/label
            folder.mkdir()
            profile=folder/'WingPawClean'
            profile.mkdir()
            legacy={'side':'b','updated_at':'2026-01-01 00:00:00','max_budget':{'value':88,'source':'card'}}
            (profile/'profile_b.json').write_text(json.dumps(legacy),encoding='utf-8')
            exe=folder/'WingPaw.exe'
            shutil.copyfile(original,exe)
            env = {k:v for k,v in os.environ.items() if 'proxy' not in k.lower() and not k.startswith(('GOUJUN_','OPENAI_'))}
            env.update(LOCALAPPDATA=str(folder), APPDATA=str(folder), TEMP=str(folder), TMP=str(folder),
                       WEBVIEW2_USER_DATA_FOLDER=str(folder/'browser'), GOUJUN_RELAY_HOST='127.0.0.1',
                       GOUJUN_RELAY_PORT=str(port))
            startup = subprocess.STARTUPINFO()
            startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startup.wShowWindow = subprocess.SW_HIDE
            proc=subprocess.Popen([str(exe)],cwd=folder,env=env,startupinfo=startup)
            copies.append((proc,exe))
            log=profile/'logs'/'app.log'

            def read_port():
                assert proc.poll() is None, (label, proc.returncode)
                if log.exists():
                    return re.search(r'http://127\.0\.0\.1:(\d+)/',log.read_text(encoding='utf8'))
            base='http://127.0.0.1:'+wait(read_port).group(1)
            urls.append(base)
            health=api(base,'health')
            assert health['version']=='7.0.1' and health['protocol']==2
            assert Path(health['data_dir'])==profile and health['frozen'] and not health['llm_configured'] and not health['mock_mode']
            wait(lambda:window_of(exe))
            assert api(base,'state')['legacy_available']
            assert api(base,'legacy-profile')['values']['max_budget']=='88'
            times=('19:00','20:10') if label=='A' else ('19:40','21:00')
            api(base,'profile/a',dict(time_slots=[dict(date=day,slot='eve',start_time=times[0],end_time=times[1])]))
            assert json.loads((profile/'profile_b.json').read_text(encoding='utf-8'))==legacy
            assert (profile/'profile_b.json.pre-p0').exists() or not (profile/'memory.json').exists()
            print('[ok] frozen profile',label,flush=True)
        a,b=urls
        inv=api(a,'room/create',dict(host_lan=True,lan_ip='127.0.0.1'))
        assert inv['invite_token'].startswith('WP2:')
        api(b,'room/join',dict(invite_token=inv['invite_token']))
        for base in urls:
            api(base,'room/ready',dict(ready=True))
        wait(lambda: all(api(a,'room/state')['ready'].values()))
        assert api(a,'negotiate',dict(mode='relay'))['starting']
        for base,role in zip(urls,'ab'):
            wait(lambda:api(base,'room/state')['phase'] in ['confirming','no_agreement'])
            st=api(base,'room/state')
            assert st['phase']=='confirming' and st['source']=='rules' and st['rules_used'], st['phase']
            assert len(set(line['line'] for line in st['dialogue']))==4
            p=st['proposal']
            assert (p['date'],p['start_time'],p['end_time'])==(day,'19:40','20:10')
            if role == 'b':
                api(base,'room/reconnect',{})
                wait(lambda:api(base,'room/state')['connected'] and api(a,'room/state')['peer_online'])
                restored=api(base,'room/state')
                assert restored['phase']=='confirming' and restored['proposal']==p
                assert restored['revision']==st['revision'] and restored['confirm']['a']
                print('[ok] confirmed peer, proposal and revision recovered on reconnect',flush=True)
            api(base,'confirm',dict(side=role,revision=st['revision']))
        for base in urls:
            wait(lambda:api(base,'room/state')['phase']=='done')
        for base in urls:
            api(base,'room/leave',{})
            assert api(base,'state')['last_agreement']['proposal']['start_time']=='19:40'
        # Swap room roles and connect to the already running LAN relay.
        api(a,'profile/a',{'max_budget':10,'explicit_any':True})
        invitation=api(b,'room/create',dict(relay_url=inv['relay_url']))
        api(a,'room/join',dict(invite_token=invitation['invite_token']))
        for base,role in ((a,'b'),(b,'a')):
            assert api(base,'room/state')['role']==role
            profile=api(base,'state')['profile']
            assert profile['side']=='a' and profile['time_slots'][0]['date']==day
            api(base,'room/ready',dict(ready=True))
            api(base,'room/fallback_optin',dict(enabled=True,disclosed=True))
        wait(lambda:api(b,'room/state')['fallback_armed'])
        api(b,'negotiate',dict(mode='relay'))
        for base in urls:
            wait(lambda:api(base,'room/state')['phase']=='no_agreement')
            assert api(base,'room/state')['proposal'] is None
            assert api(base,'state')['last_agreement']['proposal']['start_time']=='19:40'
            api(base,'room/leave',{})
        print('[ok] swapped roles, retained local preferences, synchronized no agreement',flush=True)
        for proc,exe in copies:
            profile=exe.parent/'WingPawClean'
            assert (profile/'profile_b.json.pre-p0').exists()
            assert 'token=' not in (profile/'logs'/'app.log').read_text(encoding='utf8').replace('token=***','')
        print('[ok] internal relay, rule labels, precise overlap, confirmations and local archive',flush=True)
    finally:
        for proc,exe in reversed(copies):
            hwnd=window_of(exe)
            if hwnd:
                ctypes.windll.user32.PostMessageW(wintypes.HWND(hwnd),0x0010,0,0)
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                subprocess.run(['taskkill','/PID',str(proc.pid),'/T','/F'],capture_output=True)
                proc.wait(timeout=10)
    assert all(proc.returncode == 0 for proc,_ in copies)
    print('[ok] release exited cleanly')


if __name__ == '__main__':
    if os.name!='nt' or len(sys.argv)!=2:
        raise SystemExit('Run on Windows with the release EXE path.')
    with tempfile.TemporaryDirectory(prefix='wingpaw-exe-',ignore_cleanup_errors=True) as temp:
        exercise(Path(sys.argv[1]).resolve(),Path(temp).resolve())
