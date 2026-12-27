# WingPaw 7.0.1

本版修复了本机档案归属、聊天和记忆保留、精确时间及硬条件、双端确认、断线和预览流程。用户操作见 [使用说明](使用说明.md)，独立中继见 [中继部署](中继部署.md)。

## 构建和运行

本次使用 Windows x64、Python 3.11.18 和 PyInstaller 6.22.3。在源码根目录打开 PowerShell，使用独立环境。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm build_onefile.spec -- --clean-profile
```

生成的 `dist\WingPaw-Clean.exe` 可改名为 `WingPaw-v7.0.1.exe`。发布包使用 `clean_profile.py`，沿用 `%LOCALAPPDATA%\WingPawClean`，忽略外部模型环境变量和模拟模式。省略纯净版开关会改变数据路径。标准源码入口为 `desktop.py`，开发时建议将 `GOUJUN_DATA_DIR` 指向隔离测试目录。运行时依赖范围见 `requirements.txt`。

## 验证

以下脚本各自使用虚构数据和隔离目录。桌面用例需要 Windows 和 WebView2。

```powershell
$python = '.\.venv\Scripts\python.exe'
foreach ($suite in 'p0','backend','v7_backend','relay','v7_room','room_integration','desktop_m3') {
    & $python "tests/test_$suite.py"
    if ($LASTEXITCODE -ne 0) { throw $suite }
}
& $python tests/test_release.py .\dist\WingPaw-Clean.exe
```

`tests/smoke_real_gateway.py` 会调用真实网关，未纳入上述测试。

## 维护要点

- `main.py` 提供本机 FastAPI 服务。两端都使用本机 A 档案，房主和受邀方只在协议操作中使用角色。原 B 档案仍可单独选择迁入。旧的本机排练只供源码调试。
- `planning.py` 是客户端和中继共用的时间及协议规则。单个时段按起止时间确定，只有交集时长大于零才有效。空活动集合代表无可接受项。
- `relay.py` 管理顺序、版本、求交、终检与双确认。客户端建房及加入前核对协议，v2 使用 WP2 口令。两端均授权并进入求交阶段才提交集合。求交结果仍要经过双方复核。
- `fronted/index.html` 和 `fronted/style.css` 由内置 WebView2 加载。目录名保留现有拼写，避免破坏构建路径。
- `desktop.py` 负责本机服务和桌面窗口生命周期。发布包使用单文件构建配置，目录版构建配置一并保留。
