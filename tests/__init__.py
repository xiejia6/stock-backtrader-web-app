"""测试包

这里**刻意不用 import 语句**把三个用例类拽进来。那会在任何人 import tests 的时候
就执行它们各自模块的顶层代码，而它们都继承 base_test.StrategyTest —— 于是
tests.data_test 这种完全离线的用例也莫名其妙挂到真实行情那条链上：一旦那条链
坏掉（比如某次换了数据源、import 不进来），四份离线用例会集体 import 失败，
而它们本来跟取数一点关系都没有。

改成 PEP 562 的按需取之后，`python -m unittest tests.MaStrategyTest` 这个入口照旧可用，
离线用例则各自独立。
"""

from importlib import import_module

# 用例类名 -> 它所在的模块（相对本包）
_STRATEGY_TESTS = {
    "BollRsiAdxStrategyTest": ".boll_rsi_adx_test",
    "MaStrategyTest": ".ma_test",
    "MaCrossStrategyTest": ".macross_test",
}

__all__ = list(_STRATEGY_TESTS)


def __getattr__(name: str):
    """按需把用例类从各自模块里取出来，见模块注释"""
    module_name = _STRATEGY_TESTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module_name, __name__), name)
