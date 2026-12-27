"""仅供纯净版使用的 PyInstaller 运行时钩子，在后端初始化前隔离用户数据。"""
import os
from pathlib import Path

os.environ['GOUJUN_DATA_DIR'] = str(Path(os.environ.get('LOCALAPPDATA') or Path.home()) / 'WingPawClean')
# 不继承开发环境的模型配置或演示开关；仅影响本进程。
for key in ('OPENAI_BASE_URL', 'OPENAI_API_KEY', 'OPENAI_MODEL', 'OPENAI_PROXY', 'GOUJUN_LLM_MOCK'):
    os.environ.pop(key, None)
