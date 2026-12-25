"""脚本可用的全局名称。执行器和编制指南从这里读取同一份接口。"""

import builtins
from collections import deque
from math import sqrt
from types import SimpleNamespace
from typing import Dict, List, Optional, Tuple

import backtrader as bt

from .base import BaseStrategy


def script_namespace(module_name=__name__):
    """每次创建独立的命名空间，脚本之间不共享可变字典。"""
    names = "__build_class__ abs all any bool dict enumerate float int isinstance len list max min range round set sorted str sum super tuple zip ValueError"
    indicators = SimpleNamespace(
        **{k: v for k, v in vars(bt.indicators).items() if isinstance(v, type) and issubclass(v, bt.Indicator)}
    )
    return dict(
        __builtins__={k: getattr(builtins, k) for k in names.split()},
        __name__=module_name,
        bt=SimpleNamespace(ind=indicators, indicators=indicators, Order=bt.Order, And=bt.And, Or=bt.Or, If=bt.If),
        BaseStrategy=BaseStrategy,
        deque=deque,
        sqrt=sqrt,
        Dict=Dict,
        List=List,
        Optional=Optional,
        Tuple=Tuple,
    )
