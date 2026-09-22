import logging

import backtrader as bt
import backtrader.analyzers as btanalyzers
import pandas as pd
import streamlit as st

from .data import fetch_stock_df
from .feeds import FastPandasData
from .logs import logger
from .schemas import AkshareParams, BacktraderParams, StrategyBase

logging.getLogger("streamlit.runtime.scriptrunner_utils").setLevel(logging.ERROR)


def model_hash_func(x):
    return x.model_dump()


@st.cache_data(hash_funcs={AkshareParams: model_hash_func})
def gen_stock_df(ak_params: AkshareParams) -> pd.DataFrame:
    """生成股票数据（带缓存，仅供 Web UI 调用）

    Args:
        ak_params (AkshareParams): akshare 参数

    Returns:
        pd.DataFrame: 股票历史数据
    """
    return fetch_stock_df(ak_params)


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

        # 添加性能指标
        par.extend(
            [
                x[0].analyzers.returns.get_analysis()["rnorm100"],
                x[0].analyzers.drawdown.get_analysis()["max"]["drawdown"],
                x[0].analyzers.sharpe.get_analysis()["sharperatio"],
            ]
        )
        par_list.append(par)

    # 创建结果数据框
    columns = list(strategy.params.keys())
    columns.extend(["return", "dd", "sharpe"])
    par_df = pd.DataFrame(par_list, columns=columns)
    return par_df
