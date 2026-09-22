# 只支持 linux/amd64：akshare 在 Linux 上依赖 py-mini-racer，而它只发布了
# manylinux1_x86_64 的 wheel，没有 aarch64 版本，arm 机器上装不上。
#
# 两段式构建：依赖在带编译器的 builder 里装进 venv，运行时镜像只拷贝这个 venv。
# python:3.14-slim 里没有 gcc，而 akshare 的依赖树大半没锁版本（lxml、aiohttp），
# 一旦某个包只发布了 sdist 就会在 "gcc: not found" 上直接构建失败。builder 里
# 备好编译器和 lxml 需要的头文件，这种事就不会把构建搞挂；编译产物又不会进最终镜像。

FROM python:3.14-slim AS builder

# 国内镜像源。默认走清华/阿里，网络在墙外或想用官方源就在 compose 里覆盖：
#   build.args.APT_MIRROR / PIP_INDEX
ARG APT_MIRROR=mirrors.aliyun.com
ARG PIP_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Debian 12 起源文件是 deb822 格式的 debian.sources，老的 sources.list 已经不用了；
# 两个都 sed 一遍，免得换基础镜像时静默失效（改不到就白改了，apt 照样连官方源）
RUN set -eux; \
    for f in /etc/apt/sources.list /etc/apt/sources.list.d/debian.sources; do \
        if [ -f "$f" ]; then sed -i "s|deb.debian.org|${APT_MIRROR}|g" "$f"; fi; \
    done; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        build-essential \
        libxml2-dev \
        libxslt1-dev; \
    rm -rf /var/lib/apt/lists/*

# venv 的路径在下一段里保持一致，脚本的 shebang 才不会指错解释器
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH

# 依赖单独一层，改代码不会让 pip 重装
COPY requirements.txt ./
RUN pip install -i "${PIP_INDEX}" -r requirements.txt


FROM python:3.14-slim AS runtime

# tzdata 供 zoneinfo 用：APScheduler 的 cron 按 Asia/Shanghai 解释
ARG APT_MIRROR=mirrors.aliyun.com
RUN set -eux; \
    for f in /etc/apt/sources.list /etc/apt/sources.list.d/debian.sources; do \
        if [ -f "$f" ]; then sed -i "s|deb.debian.org|${APT_MIRROR}|g" "$f"; fi; \
    done; \
    apt-get update; \
    apt-get install -y --no-install-recommends tzdata; \
    rm -rf /var/lib/apt/lists/*

COPY --from=builder /opt/venv /opt/venv

ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai \
    MONITOR_DB=/app/data/monitor.db

WORKDIR /app

COPY . .

# data/ 和 logs/ 被 .dockerignore 排除了，得自己建；同时交出属主给非 root 用户 ——
# data/ 是 bind mount，容器里以 root 写出来的文件在 Linux 宿主上就是 root 属主
RUN mkdir -p /app/data /app/logs \
    && useradd --create-home --uid 1000 appuser \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8501

# 用 python 而不是 curl：slim 镜像里没有 curl
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8501/_stcore/health', timeout=3)"

# 走 serve.py 而不是 streamlit run：调度器要在 Streamlit 之前起来，
# 否则没人打开网页时定时任务不会触发。见 serve.py 的模块注释。
CMD ["python", "serve.py"]
