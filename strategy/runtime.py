"""策略执行入口。只有内容与随包源文件一致的内置策略在主进程运行。"""

import json
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pandas as pd

from utils.schemas import BacktraderParams, StrategyBase

from .catalog import BUILTINS, MAX_SOURCE_LENGTH, check_grid, seeds, version_of

TIMEOUT = 60


def model_for(code, version, params, definition=None):
    if definition is None:
        try:
            definition = version_of(code, version)
        except ValueError as exc:
            raise KeyError(str(exc)) from exc
    return StrategyBase(name=code, version=version, params=params, source=definition.source)


def execute(mode, frame, params, settings, cls):
    if mode == "signal":
        from monitor.signals import compute_signal

        return compute_signal(frame, cls, params)
    from utils.processing import compute_equity, compute_grid

    strategy = StrategyBase(name=cls.__name__, params=params)
    compute = compute_grid if mode == "grid" else compute_equity
    return compute(frame, strategy, settings, cls)


def run(mode, frame, strategy, settings=None):
    code = strategy.name
    if mode == "grid":
        check_grid(strategy.params)
    if strategy.source is None and (strategy.version != 1 or code not in BUILTINS):
        strategy = model_for(code, strategy.version, strategy.params)
    if code in BUILTINS and (strategy.source is None or strategy.source == seeds()[code].source):
        return execute(mode, frame, strategy.params, settings, BUILTINS[code])
    if not strategy.source:
        raise ValueError(f"无法找到策略: {code}")
    params = {k: list(v) for k, v in strategy.params.items()} if mode == "grid" else strategy.params
    result = request(
        mode,
        strategy.source,
        frame=frame.to_dict(orient="split"),
        params=params,
        settings=settings.model_dump(mode="json") if settings else None,
    )
    if mode == "signal":
        from monitor.schemas import SignalResult

        return SignalResult.model_validate(result)
    if mode == "grid":
        return pd.DataFrame(**result)
    from utils.processing import CurveStats, EquityResult

    curve = pd.DataFrame(**result["curve"])
    curve.index = pd.to_datetime(curve.index)
    return EquityResult(
        curve,
        result["overlays"],
        pd.DataFrame(**result["trades"]).reset_index(drop=True),
        CurveStats(**result["stats"]),
    )


def request(mode, source, **inputs):
    if len(source) > MAX_SOURCE_LENGTH:
        raise ValueError(f"策略代码最多 {MAX_SOURCE_LENGTH} 个字符")
    payload = json.dumps(dict(mode=mode, source=source, **inputs), default=str).encode()
    worker = Path(__file__).with_name("worker.py").resolve()
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "SYSTEMDRIVE") if k in os.environ}
    env.update(OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1")
    with tempfile.TemporaryDirectory() as directory:
        env.update(TMP=directory, TEMP=directory, HOME=directory, USERPROFILE=directory)
        try:
            response = subprocess.run(
                [sys.executable, "-I", "-B", str(worker)],
                cwd=directory,
                input=payload,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
                timeout=TIMEOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            raise ValueError(f"策略运行超过 {TIMEOUT} 秒，已终止") from None
    try:
        message = json.loads(response.stdout)
    except (ValueError, RecursionError):
        raise ValueError("策略进程异常退出，请检查运行环境或资源限制") from None
    if "error" in message:
        raise ValueError(message["error"])
    return message["result"]


def trial(definition):
    """发布前用同一份离线日线验证默认参数、净值和监控，绝不触发取数或发信。"""
    return request("trial", definition.source, params=definition.defaults)


def sample():
    index = pd.bdate_range("2023-01-02", periods=360)
    close = [20 + math.sin(i / 7) * 2 + math.sin(i / 23) + i / 100 for i in range(len(index))]
    frame = pd.DataFrame(dict(open=close, close=close, volume=10000), index=index)
    frame["high"] = frame.close + 0.2
    frame["low"] = frame.close - 0.2
    settings = BacktraderParams(
        start_date=index[0].date(), end_date=index[-1].date(), start_cash=100000, commission_fee=0.001, stake=100
    )
    return frame, settings
