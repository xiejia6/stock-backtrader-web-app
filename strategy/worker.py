"""只能通过 runtime.request 启动。stdin/stdout 用 JSON，主进程不反序列化脚本对象。"""

import ast
import builtins
import json
import keyword
import sys
from collections import deque
from math import sqrt
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List, Optional, Tuple

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import backtrader as bt
import pandas as pd

from strategy.base import BaseStrategy
from strategy.catalog import BUILTINS
from strategy.limits import restrict
from strategy.runtime import execute, sample
from utils.labels import METRIC_LABELS
from utils.schemas import BacktraderParams


class Invalid(ValueError):
    pass


def compile_strategy(source):
    tree = ast.parse(source, "<strategy>")
    classes = [node for node in tree.body if isinstance(node, ast.ClassDef)]
    if (
        len(classes) != 1
        or classes[0].name != "Strategy"
        or [getattr(b, "id", None) for b in classes[0].bases] != ["BaseStrategy"]
    ):
        raise Invalid("请定义一个 class Strategy(BaseStrategy)")
    if not any(isinstance(n, ast.FunctionDef) and n.name == "next" for n in classes[0].body):
        raise Invalid("请实现 next(self) 方法")
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal)):
            raise Invalid(f"第 {node.lineno} 行不支持导入或修改外部变量")
        if isinstance(node, (ast.Name, ast.Attribute)):
            key = node.id if isinstance(node, ast.Name) else node.attr
            if (
                (key.startswith("__") and key != "__init__")
                or key in {"eval", "exec", "compile", "format", "format_map"}
                or (key == "open" and isinstance(node, ast.Name))
            ):
                raise Invalid(f"第 {node.lineno} 行使用了受限名称")
    names = "__build_class__ abs all any bool dict enumerate float int isinstance len list max min range round set sorted str sum super tuple zip ValueError"
    indicators = SimpleNamespace(
        **{k: v for k, v in vars(bt.indicators).items() if isinstance(v, type) and issubclass(v, bt.Indicator)}
    )
    env = dict(
        __builtins__={k: getattr(builtins, k) for k in names.split()},
        __name__=__name__,
        bt=SimpleNamespace(ind=indicators, indicators=indicators, Order=bt.Order, And=bt.And, Or=bt.Or, If=bt.If),
        BaseStrategy=BaseStrategy,
        deque=deque,
        sqrt=sqrt,
        Dict=Dict,
        List=List,
        Optional=Optional,
        Tuple=Tuple,
    )
    exec(compile(tree, "<strategy>", "exec"), env)
    cls = env["Strategy"]
    if not isinstance(cls, type) or not issubclass(cls, BaseStrategy):
        raise Invalid("策略必须继承 BaseStrategy")
    defaults = {k: v for k, v in cls.params._getitems() if k != "printlog"}
    if len(defaults) > 16:
        raise Invalid("最多支持 16 个参数")
    for k, v in defaults.items():
        if (
            not k.isidentifier()
            or keyword.iskeyword(k)
            or k.startswith("_")
            or k in {"self", "strategy"}
            or k in METRIC_LABELS
            or type(v) is not int
            or abs(v) > 10**9
        ):
            raise Invalid("参数名须为有效标识符且不能与绩效列重名，默认值须为整数（绝对值不超过十亿）")
    return cls, defaults


def main():
    data = json.loads(sys.stdin.buffer.read())
    mode = data["mode"]
    params = data.get("params", {})
    if mode != "check":
        # 预载 pandas、Backtrader 和 Streamlit 的延迟依赖，之后禁止文件访问。
        warm, config = sample()
        warm.to_dict(orient="split")
        warm["close"].max()  # 全仓模式按最高收盘价计算本金，预载 pandas 归约函数
        for action in ["grid", "equity", "signal"] if mode == "trial" else [mode]:
            execute(action, warm, {"maperiod": [15] if action == "grid" else 15}, config, BUILTINS["Ma"])
        if mode != "trial":
            frame = pd.DataFrame(**data["frame"])
            frame.index = pd.to_datetime(frame.index)
            settings = BacktraderParams.model_validate(data["settings"]) if data["settings"] else None
    try:
        restrict()
    except Exception:
        raise Invalid("无法启用进程保护，请检查 Windows 作业对象或 Linux libseccomp2") from None
    cls, defaults = compile_strategy(data["source"])
    if mode == "check":
        return defaults
    if mode == "trial":
        if defaults != params:
            raise Invalid("代码与参数不一致，请重新识别参数")
        execute("grid", warm, {k: [v] for k, v in params.items()}, config, cls)
        equity = execute("equity", warm, params, config, cls)
        signal = execute("signal", warm, params, config, cls)
        return dict(
            curve=equity.curve.to_dict(orient="split"),
            trades=equity.trades.to_dict(orient="split"),
            stats=equity.stats._asdict(),
            signal=signal.signal,
        )
    result = execute(mode, frame, params, settings, cls)
    if mode == "signal":
        return result.model_dump()
    if mode == "grid":
        return result.to_dict(orient="split")
    return dict(
        curve=result.curve.to_dict(orient="split"),
        overlays=result.overlays,
        trades=result.trades.to_dict(orient="split"),
        stats=result.stats._asdict(),
    )


if __name__ == "__main__":
    try:
        output = json.dumps({"result": main()}, default=str, allow_nan=False)
        if len(output) > 16 * 1024**2:
            raise Invalid("策略输出过大")
    except Invalid as exc:
        output = json.dumps({"error": str(exc)})
    except SyntaxError as exc:
        output = json.dumps({"error": f"第 {exc.lineno} 行语法错误：{exc.msg}"})
    except BaseException as exc:
        tb = exc.__traceback__
        line = ""
        while tb:
            if tb.tb_frame.f_code.co_filename == "<strategy>":
                line = f"第 {tb.tb_lineno} 行"
            tb = tb.tb_next
        output = json.dumps({"error": f"策略执行失败 {line} {type(exc).__name__}"})
    sys.stdout.write(output)
