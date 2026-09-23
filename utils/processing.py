import logging

import backtrader as bt
import backtrader.analyzers as btanalyzers
import pandas as pd
import streamlit as st

from .data import PAGE_ATTEMPTS, MarketData, fetch_market_data
from .feeds import FastPandasData
from .logs import logger
from .schemas import AkshareParams, BacktraderParams, StrategyBase

logging.getLogger("streamlit.runtime.scriptrunner_utils").setLevel(logging.ERROR)


def model_hash_func(x):
    return x.model_dump()


def metric_of(value) -> float:
    """分析器给不出结果时是 None（视同列里其它值，也可能被 pandas 转成 NaN），一律当 0

    留着 None 的话页面表格直接渲染不出来 —— 只要有一组参数没交易，这一列就变成
    object 类型，`style.format("{:.4f}")` 会抛
        unsupported format string passed to NoneType.__format__
    NaN 不会抛，但同一列里一半是 nan 一半是数字也很难看。

    这三项（年化收益率 / 最大回撤 / 夏普比率）在"整段没交易"时本来就等于 0：
    没持仓就没有收益、没有回撤、没有夏普。填 0 比 nan 好读。
    """
    if value is None or pd.isna(value):
        return 0.0
    return float(value)


@st.cache_data(hash_funcs={AkshareParams: model_hash_func})
def _cached_market_data(ak_params: AkshareParams) -> MarketData:
    """带缓存的取数，只给 gen_market_data 用

    attempts 用 PAGE_ATTEMPTS（=1）：网页不重试。重试是给后台定时任务准备的 ——
    那里没人守着，失败了只能自己再试；页面上用户就在跟前，让他盯 7 分钟转圈不如
    让他自己再点一下。
    """
    return fetch_market_data(ak_params, attempts=PAGE_ATTEMPTS)


def gen_market_data(ak_params: AkshareParams) -> MarketData:
    """生成行情数据（带缓存，仅供 Web UI 调用）

    空表不进缓存 —— 这个分支是真踩过的坑：515080 在接口被掐的那一刻取到空表，
    被缓存住了，而 st.cache_data 默认没有 ttl、且缓存键只认 gen_market_data 自己的代码，
    utils/data.py 里改取数逻辑并不会让它失效。于是接口早恢复了、一次都没再问，
    页面却一直说「没取到 515080 的行情数据」，看起来就像 ETF 那条路是坏的。

    空表也几乎总是"这一刻接口抽风"的产物，不是关于这只标的的结论，本来就不该留。
    清掉不等于当场重试：下一次点击才会重新问接口。

    Args:
        ak_params (AkshareParams): 取数参数

    Returns:
        MarketData: 行情 + 标的名称（名称来自同一个响应，页面拿它当 K 线图标题）
    """
    market = _cached_market_data(ak_params)
    if market.df.empty:
        _cached_market_data.clear(ak_params)
    return market


@st.cache_data(hash_funcs={StrategyBase: model_hash_func, BacktraderParams: model_hash_func})
def run_backtrader(stock_df: pd.DataFrame, strategy: StrategyBase, bt_params: BacktraderParams) -> pd.DataFrame:
    """运行回测

    Args:
        stock_df (pd.DataFrame): 已由 utils.data.to_backtrader_df 规范化的股票数据
            （英文列名 + DatetimeIndex）
        strategy (StrategyBase): 策略名称和参数
        bt_params (BacktraderParams): 回测参数

    Returns:
        pd.DataFrame: 回测结果
    """
    # 创建数据源
    data = FastPandasData(dataname=stock_df, fromdate=bt_params.start_date, todate=bt_params.end_date)

    # 初始化回测引擎
    # stdstats=False 关掉默认的 Broker/Trades/BuySell 三个 observer：本应用只取
    # analyzer 的结果，不调 cerebro.plot()，这些 observer 每根 bar 都要跑一遍。
    cerebro = bt.Cerebro(stdstats=False)
    cerebro.adddata(data)
    cerebro.broker.setcash(bt_params.start_cash)
    cerebro.broker.setcommission(commission=bt_params.commission_fee)
    cerebro.addsizer(bt.sizers.FixedSize, stake=bt_params.stake)

    # 添加分析器
    cerebro.addanalyzer(btanalyzers.SharpeRatio, _name="sharpe", riskfreerate=0.0)
    cerebro.addanalyzer(btanalyzers.DrawDown, _name="drawdown")
    cerebro.addanalyzer(btanalyzers.Returns, _name="returns")

    # 动态导入策略类
    try:
        strategy_cli = getattr(__import__("strategy"), f"{strategy.name}Strategy")
        cerebro.optstrategy(strategy_cli, **strategy.params)
    except (ImportError, AttributeError) as e:
        logger.error(f"策略导入失败: {e}")
        raise ValueError(f"无法找到策略: {strategy.name}Strategy")

    # 运行回测
    # maxcpus=1 强制走单进程分支：optstrategy 会把 itertools.product 迭代器存进
    # cerebro.strats，而 maxcpus 默认为 None 时会 Pool(None) 吃满所有核心，
    # Windows 只有 spawn，pickle 整个 Cerebro 时会抛
    # "cannot pickle 'itertools.product' object"。参数组合最多 22 组，单进程足够。
    back = cerebro.run(maxcpus=1)

    # 处理回测结果
    par_list = []
    for x in back:
        # 收集策略参数
        par = []
        for param in strategy.params.keys():
            par.append(x[0].params._getkwargs()[param])

        # 添加性能指标。metric_of 会把 None / NaN 收成 0，见它的注释
        par.extend(
            [
                metric_of(x[0].analyzers.returns.get_analysis()["rnorm100"]),
                metric_of(x[0].analyzers.drawdown.get_analysis()["max"]["drawdown"]),
                metric_of(x[0].analyzers.sharpe.get_analysis()["sharperatio"]),
            ]
        )
        par_list.append(par)

    # 创建结果数据框
    columns = list(strategy.params.keys())
    columns.extend(["return", "dd", "sharpe"])
    par_df = pd.DataFrame(par_list, columns=columns)
    return par_df
