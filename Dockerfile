# 只支持 linux/amd64：akshare 在 Linux 上依赖 py-mini-racer，而它只发布了
# manylinux1_x86_64 的 wheel，没有 aarch64 版本，arm 机器上装不上。
FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai \
    MONITOR_DB=/app/data/monitor.db

WORKDIR /app

# tzdata 供 zoneinfo 用：APScheduler 的 cron 按 Asia/Shanghai 解释
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

# 依赖单独一层，改代码不会让 pip 重装
COPY requirements.txt ./
RUN pip install -r requirements.txt

COPY . .

RUN mkdir -p /app/data /app/logs

EXPOSE 8501

# 用 python 而不是 curl：slim 镜像里没有 curl
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8501/_stcore/health', timeout=3)"

# 走 serve.py 而不是 streamlit run：调度器要在 Streamlit 之前起来，
# 否则没人打开网页时定时任务不会触发。见 serve.py 的模块注释。
CMD ["python", "serve.py"]
