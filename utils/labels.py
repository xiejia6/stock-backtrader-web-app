"""展示层的中文标签映射

内部 DataFrame 的列名保持英文（策略参数名 / 指标名），只在展示时做映射。
run_backtrader 的结果表是按**列位置**切分参数列和指标列的（末尾 N_METRICS 列是指标，
见 backtrader_app.py），因此不要改动列名本身。
"""

from typing import Sequence

import pandas as pd

PARAM_LABELS = {
    "maperiod": "均线周期",
    "fast_length": "快线周期",
    "slow_length": "慢线周期",
    # 布林带的周期单位是"周"（策略自己从日线聚合出来的），标出来免得当成日线调
    "bb_period": "布林带周期(周)",
    "bb_devfactor": "布林带倍数",
    "rsi_period": "RSI 周期",
    "rsi_threshold": "RSI 阈值",
}

METRIC_LABELS = {
    # backtrader 的 Returns 分析器给的是 rnorm100 —— 已乘 100 的"年化"收益率，
    # 不是区间总收益；最大值由 DrawDown 分析器给出（drawdown.py:103）。
    # 三者单位不同，不要在展示层做换算，否则会出现 100 倍误差。
    "return": "年化收益率(%)",
    "dd": "最大回撤(%)",
    "sharpe": "夏普比率",
}

# 净值曲线图上的列名（utils/processing.run_equity_curve 的输出）。
# **不能并进 METRIC_LABELS** —— 那里同时是"结果表末尾几列是指标列"的依据
# （N_METRICS 由它的长度派生），混进去会让结果表把参数列当成指标列来格式化。
CURVE_LABELS = {
    "value": "净值",
    # 相对期初的累计收益率，和上面那个**年化**收益率不是一回事
    "cum_return": "累计收益率(%)",
}

# 策略自算叠加线（strategy/base.overlay_series）的中文名，键是策略交出来的 ASCII
# 图例名。**只能用在这张图是浏览器渲染的 pyecharts 上**：邮件图由 matplotlib 画，
# 容器里没有中文字体，中文会渲染成方块，所以邮件图的图例名必须保持 ASCII（见
# charts/email_chart.py 的模块说明）。未收录的名字由 display_name 原样返回。
OVERLAY_LABELS = {
    "BB mid": "周布林中轨",
    "BB low": "周布林下轨",
}

LABELS = {**PARAM_LABELS, **METRIC_LABELS, **CURVE_LABELS, **OVERLAY_LABELS}

# 策略名与行情选项的中文展示名。这些值是回测和取数的**入参**（config/strategy.yaml
# 的键要拼成 MaStrategy 类名，period/adjust 直接透传给取数接口），所以只能在展示层
# 映射，不能改值本身：下拉框配 st.selectbox(..., format_func=...) 用它。
STRATEGY_LABELS = {
    "Ma": "单均线",
    "MaCross": "双均线交叉",
    "BollRsi": "周布林+RSI",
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


def combo_label(row: pd.Series, param_columns: Sequence[str]) -> str:
    """结果表一行的展示标签，形如 `均线周期=15`

    「净值曲线画哪一组参数」的下拉框用它 —— 下拉里看到的和表格里那一行是同一套中文
    列名、同一个说法（都走 display_name），对得上号。

    Args:
        row (pd.Series): par_df 的一行
        param_columns (Sequence[str]): 参数列名（末尾的指标列不算）

    Returns:
        str: 展示标签
    """

    def value_of(value) -> str:
        # iterrows() 给出来的行是一个 Series，dtype 得同时装下参数和指标，整数参数会
        # 被抬成 float —— 直接用会显示成「均线周期=15.0」，而表格里那一列是 15。
        # :g 去掉整数值的小数点，2.5 这种真小数照旧。
        return f"{value:g}" if isinstance(value, float) else str(value)

    return " · ".join(f"{display_name(col)}={value_of(row[col])}" for col in param_columns)
