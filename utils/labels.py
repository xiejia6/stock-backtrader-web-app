"""展示层的中文标签映射

内部 DataFrame 的列名保持英文（策略参数名 / 指标名），只在展示时做映射。
run_backtrader 与 draw_result_line 都是按列位置切分参数列和指标列的
（见 charts/results.py 的 n_scors），因此不要改动列名本身。
"""

PARAM_LABELS = {
    "maperiod": "均线周期",
    "fast_length": "快线周期",
    "slow_length": "慢线周期",
    # 布林带的周期单位是"周"（策略自己从日线聚合出来的），标出来免得当成日线调
    "bb_period": "布林带周期(周)",
    "bb_devfactor": "布林带倍数",
    "rsi_period": "RSI 周期",
    "rsi_threshold": "RSI 阈值",
    "adx_period": "ADX 周期",
    "adx_threshold": "ADX 阈值",
}

METRIC_LABELS = {
    # backtrader 的 Returns 分析器给的是 rnorm100 —— 已乘 100 的"年化"收益率，
    # 不是区间总收益；最大值由 DrawDown 分析器给出（drawdown.py:103）。
    # 三者单位不同，不要在展示层做换算，否则会出现 100 倍误差。
    "return": "年化收益率(%)",
    "dd": "最大回撤(%)",
    "sharpe": "夏普比率",
}

LABELS = {**PARAM_LABELS, **METRIC_LABELS}

# 策略名与行情选项的中文展示名。这些值是回测和取数的**入参**（config/strategy.yaml
# 的键要拼成 MaStrategy 类名，period/adjust 直接透传给取数接口），所以只能在展示层
# 映射，不能改值本身：下拉框配 st.selectbox(..., format_func=...) 用它。
STRATEGY_LABELS = {
    "Ma": "单均线",
    "MaCross": "双均线交叉",
    "BollRsiAdx": "周布林+RSI+ADX",
}

PERIOD_LABELS = {
    "daily": "日线",
    "weekly": "周线",
    "monthly": "月线",
}

ADJUST_LABELS = {
    "qfq": "前复权",
    "hfq": "后复权",
    "": "不复权",
}


def strategy_name(name: str) -> str:
    """策略的中文展示名，未收录时原样返回"""
    return STRATEGY_LABELS.get(name, name)


# 结果表末尾指标列的个数。processing.py 按列位置切分参数列/指标列，
# 这里从 METRIC_LABELS 派生，避免加了指标却忘了同步硬编码的 3。
N_METRICS = len(METRIC_LABELS)

# 指标列的展示精度：原始值是 float64，不截断会显示成 0.03303148642689645
METRIC_PRECISION = 3


def display_name(column: str) -> str:
    """返回列名的中文展示名，未收录时原样返回"""
    return LABELS.get(column, column)
