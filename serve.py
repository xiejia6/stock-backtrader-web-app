"""容器/生产启动入口：调度器后台线程 + Streamlit 服务，单进程

不直接 `streamlit run` 是因为 Streamlit 只在有浏览器会话连上来时才执行页面脚本。
如果把调度器挂在页面里懒启动，容器起来后没人打开网页，定时任务就永远不会触发 ——
对"每天收盘后自动盯盘"这种用法是致命的。

本地开发仍然可以直接 `streamlit run backtrader_app.py`：
那条路上调度器由首个页面加载兜底启动，只是必须有人打开过网页。
"""

import os
import sys

from streamlit.web import cli as stcli

from monitor.scheduler import start_scheduler
from utils.logs import logger


def main() -> None:
    start_scheduler()

    port = os.environ.get("STREAMLIT_PORT", "8501")
    address = os.environ.get("STREAMLIT_ADDRESS", "0.0.0.0")
    logger.info(f"启动 Streamlit: {address}:{port}")

    sys.argv = [
        "streamlit",
        "run",
        "backtrader_app.py",
        f"--server.port={port}",
        f"--server.address={address}",
        # 容器里没有浏览器，关掉自动开页和首次运行时的邮箱询问
        "--server.headless=true",
        # 代码在镜像里不会热改，关掉文件监视省内存和 CPU
        "--server.fileWatcherType=none",
        "--browser.gatherUsageStats=false",
    ]
    sys.exit(stcli.main())


if __name__ == "__main__":
    main()
