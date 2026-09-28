import logging
from typing import Dict, List, NamedTuple, Optional, Tuple

import backtrader as bt
import backtrader.analyzers as btanalyzers
import pandas as pd
import streamlit as st

from .data import PAGE_ATTEMPTS, MarketData, fetch_market_data
from .feeds import FastPandasData
from .logs import logger
from .schemas import AkshareParams, BacktraderParams, StrategyBase

logging.getLogger("streamlit.runtime.scriptrunner_utils").setLevel(logging.ERROR)

# 一手 100 股：A 股的委托数量必须是它的整数倍。
# 不跟 utils/data.py 的 SHARES_PER_LOT 合用同一个常量 —— 那个说的是"接口给的成交量
# 单位是股、除以它换成手"，是取数侧的单位换算。baostock 哪天换了单位，那个常量该跟着变，
# 但委托手数不该受影响。
LOT_SIZE = 100

# 全仓买入时留的余量。市价单要到**下一根 bar 开盘**才成交，而股数是按当根 bar 的收盘价
# 算的 —— 第二天跳空就买不起了，backtrader 会把这笔单子静默作废。见 FullPositionSizer。
FULL_POSITION_HEADROOM = 0.98


def full_position_cash(stock_df: pd.DataFrame) -> float:
    """全仓买入时「买得起一手」所需的本金下限

    全仓的股数是 `cash * headroom / close` 按手截断的，本金不够一手就返回 0 股，
    而 0 股的委托**根本不会被创建**（见 FullPositionSizer）—— 于是本金能反过来决定
    「这一单到底发没发生」。把本金抬到"窗口内最贵那根 bar 上也买得起一手"，这条依赖
    就断了：便宜标的照旧全仓，贵标的（比如一手十几万的茅台）也不会因为本金填小了
    而一笔都不成交。

    和 monitor/signals.py::_build_cerebro 是同一个套路 —— 那边定死本金也是为了不让
    本金改变信号，理由写在它的 docstring 里。

    Args:
        stock_df (pd.DataFrame): 已由 utils.data.to_backtrader_df 规范化（要有 close 列）

    Returns:
        float: 本金下限。空表返回 0，调用方拿 max(用户填的, 这个值) 兜底
    """
    if stock_df.empty:
        return 0.0
    return float(stock_df["close"].max()) * LOT_SIZE / FULL_POSITION_HEADROOM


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


def clear_market_data(ak_params: AkshareParams) -> None:
    """丢掉这个参数组合的取数缓存

    给页面上的「重试」按钮用（挂在 st.button 的 on_click 上）。抽成一个函数而不是
    让页面直接调 _cached_market_data.clear()：下划线开头的是内部实现，页面不该去摸，
    测试也有个名字可以打桩。

    Args:
        ak_params (AkshareParams): 要清掉的那一组取数参数
    """
    _cached_market_data.clear(ak_params)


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


class FullPositionSizer(bt.Sizer):
    """按可用资金买入，卖出时清仓

    侧边栏「详细模式」关掉时用的就是它（那时佣金按 0 计）。

    为什么不是现成的 `bt.sizers.AllInSizerInt`：它是 `cash / close` 取整，
    **没有余量、也不按整手**。市价单要到**下一根 bar 开盘**才成交，而 size 是按
    当根 bar 的收盘价算的 —— 第二天开盘一跳高，按收盘价算出来的量就买不起了。
    backtrader 在现金不够时会把这笔单子**静默作废**
    （backtrader/brokers/bbroker.py：`opened = 0` 之后 `order.margin()`），
    于是入场被整整拖掉一根 bar，回测结果跟着变。所以：

    - headroom 默认 0.98，留 2% 的余量给跳空和佣金；
    - 按整手（100 股）截断，A 股只能整手买。

    不把"全仓"做进 strategy/*.py：那些类被 monitor/signals.py 共用，改了下单方式
    会连带改掉定时任务的信号语义。

    资金不够一手时返回 0。这种单子会**凭空消失**：Strategy.buy/sell 是
    `if size: return self.broker.buy(...)` 否则 `return None`
    （backtrader/strategy.py:932-941），0 股连 Order 对象都不会建，自然没有
    Submitted/Accepted，也不会走 notify_order。好在 MaStrategy 是
    `self.order = self.buy()`，拿到 None 就等于"这单没下成"，而 None 是假值，
    next() 顶部那个 `if self.order: return` 挡不住它 —— 每根 bar 都会重试，
    价格跌到买得起一手就成交。实测过：本金 1000、价格从 12 掉到 4，
    便宜段买进了 200 股，没有卡死。

    但"每根 bar 都重试"只是不卡死，不等于没有代价：本金一直不够一手，整个回测就
    **一笔都不成交、指标全 0**（metric_of 会把 None 收成 0），还不报错 —— 同一段
    行情、同一个策略，只因为本金填小了就成了"这策略不行"。所以**页面侧不让它有机会
    发生**：run_backtrader 在 full_position 时用 full_position_cash 把本金兜到
    "最贵那根 bar 也买得起一手"之上。这个 0 股分支留着当护栏（直接调这个 sizer
    的场合没走那层兜底）。
    """

    params = (("headroom", FULL_POSITION_HEADROOM),)

    def _getsizing(self, comminfo, cash, data, isbuy):
        if not isbuy:
            # 卖出：手上多少全卖掉（backtrader 用正数表示卖出量），和 PercentSizer 一致
            return self.broker.getposition(data).size
        price = data.close[0]
        if price <= 0:
            return 0
        return int(cash * self.p.headroom / price / LOT_SIZE) * LOT_SIZE


def _strategy_class(name: str):
    """按名字取策略类（"Ma" -> strategy.MaStrategy）

    动态导入是历史写法（策略名来自 config/strategy.yaml），原样保留；抽成函数是为了
    让 run_backtrader 和 run_equity_curve 对同一个坏名字报同一个错。

    Args:
        name (str): 策略名，不带 Strategy 后缀

    Returns:
        type: 策略类

    Raises:
        ValueError: 名字对应的类不存在
    """
    try:
        return getattr(__import__("strategy"), f"{name}Strategy")
    except (ImportError, AttributeError) as e:
        logger.error(f"策略导入失败: {e}")
        raise ValueError(f"无法找到策略: {name}Strategy")


def _build_cerebro(stock_df: pd.DataFrame, bt_params: BacktraderParams) -> bt.Cerebro:
    """建一个已经配好数据、本金、佣金和下单方式的 cerebro

    run_backtrader（扫参数网格）和 run_equity_curve（画单组参数的收益率曲线）都从
    这里起步 —— 本金兜底那段只有一份实现，两条路才不会跑出对不上的结果。

    Args:
        stock_df (pd.DataFrame): 已规范化的行情（英文列名 + DatetimeIndex）
        bt_params (BacktraderParams): 回测参数

    Returns:
        bt.Cerebro: 还差策略和分析器的引擎

    Raises:
        ValueError: 回测区间内一根 bar 都没有
    """
    # 回测区间和行情没有交集时（比如开始日期填到了最后一根 bar 之后），feed 里一根
    # bar 都没有，backtrader 跑起来是 `IndexError: array assignment index out of
    # range`（它往空数组里写日期），看不出是区间填错了。先看一眼，换成一句人话。
    window = stock_df.loc[bt_params.start_date : bt_params.end_date]
    if window.empty:
        raise ValueError(
            f"回测区间 {bt_params.start_date} ~ {bt_params.end_date} 内没有 K 线"
            f"（行情是 {stock_df.index[0].date()} ~ {stock_df.index[-1].date()}），换个区间再试"
        )

    # 创建数据源
    data = FastPandasData(dataname=stock_df, fromdate=bt_params.start_date, todate=bt_params.end_date)

    # 初始化回测引擎
    # stdstats=False 关掉默认的 Broker/Trades/BuySell 三个 observer：本应用只取
    # analyzer 的结果，不调 cerebro.plot()，这些 observer 每根 bar 都要跑一遍。
    cerebro = bt.Cerebro(stdstats=False)
    cerebro.adddata(data)
    # 本金：详细模式打开时就是用户填的那个数，照原样用；关着时（full_position）
    # 按行情兜底抬到"最贵那根 bar 也买得起一手"，让"能不能成交"只由策略和行情决定
    cash = bt_params.start_cash
    if bt_params.full_position:
        cash = max(cash, full_position_cash(stock_df))
    cerebro.broker.setcash(cash)
    cerebro.broker.setcommission(commission=bt_params.commission_fee)
    # 两种下单方式二选一。佣金不在这里分支：全仓那档由侧边栏直接把 commission_fee
    # 填成 0 传进来，这里照传即可
    if bt_params.full_position:
        cerebro.addsizer(FullPositionSizer)
    else:
        cerebro.addsizer(bt.sizers.FixedSize, stake=bt_params.stake)
    return cerebro


@st.cache_data(hash_funcs={StrategyBase: model_hash_func, BacktraderParams: model_hash_func})
def run_backtrader(stock_df: pd.DataFrame, strategy: StrategyBase, bt_params: BacktraderParams) -> pd.DataFrame:
    """运行回测

    Args:
        stock_df (pd.DataFrame): 已由 utils.data.to_backtrader_df 规范化的股票数据
            （英文列名 + DatetimeIndex）
        strategy (StrategyBase): 策略名称和参数
        bt_params (BacktraderParams): 回测参数。full_position 为真时按可用资金全仓
            买入，stake 被忽略（侧边栏那个开关关掉时的样子，见 FullPositionSizer）；
            本金也会被抬到"买得起一手"之上，免得本金反过来决定有没有成交

    Returns:
        pd.DataFrame: 回测结果
    """
    cerebro = _build_cerebro(stock_df, bt_params)

    # 添加分析器
    cerebro.addanalyzer(btanalyzers.SharpeRatio, _name="sharpe", riskfreerate=0.0)
    cerebro.addanalyzer(btanalyzers.DrawDown, _name="drawdown")
    cerebro.addanalyzer(btanalyzers.Returns, _name="returns")

    # 策略参数是网格（config/strategy.yaml 里的 min/max/step 拼出来的 range），
    # 每组各跑一遍
    cerebro.optstrategy(_strategy_class(strategy.name), **strategy.params)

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


class CurveStats(NamedTuple):
    """选中那组参数的补充指标（页面曲线下面那排卡片）

    和 curve / trades 来自**同一次**回测。年化收益率、最大回撤走的是和 run_backtrader
    同一批分析器（Returns 的 rnorm100 / DrawDown 的 max.drawdown），所以和表格里那一
    行**逐位相同** —— 卡片和表格说的是同一个数，对不上就是 bug，测试里钉住了。

    "一笔没成交"的行情上胜率和平均持仓天数**没有定义**（没有已平仓的交易可算），给的是
    None 而不是 0.0：0% 胜率像是"每笔都亏"，"没交易过"是另一回事。页面渲染成「—」。
    """

    annual_return: float  # % 年化收益率（backtrader Returns 的 rnorm100）
    total_return: float  # % 累计收益率（曲线的最后一点）
    max_drawdown: float  # % 最大回撤（DrawDown 分析器）
    peak_return: float  # % 曲线最高点：这段区间里最多赚到过多少
    trade_count: int  # 已平仓的笔数（TradeAnalyzer 的 total.closed）
    avg_hold_days: Optional[float]  # 平均持仓日历天；没有已平仓交易时是 None
    win_rate: Optional[float]  # % 胜率；没有已平仓交易时是 None


class EquityResult(NamedTuple):
    """单组参数那一趟回测的采样结果

    四样东西来自**同一次**回测：净值曲线、策略自算的叠加线、买卖点、补充指标。分开跑
    两次的话 _build_cerebro 里"本金兜底和下单方式只有一份实现"这个前提就断了 ——
    同一条曲线和同一张 K 线可能说的不是一回事。
    """

    curve: pd.DataFrame
    # {图例名: {ISO 日期: 值}}，来自 strategy.base.overlay_series。没有自算序列的策略
    # （Ma / MaCross）就是空 dict，K 线照旧只画均线 + 买卖点
    overlays: Dict[str, Dict[str, float]]
    # date / action / price 三列，按时间序。空行情或一笔没成交时是空表
    trades: pd.DataFrame
    stats: CurveStats


def _trades_of(broker: bt.BrokerBase) -> pd.DataFrame:
    """这一趟回测里策略发出的每一笔委托 -> date / action / price

    记的是**下单那根 bar** 的收盘价（市价单下一根 bar 开盘才成交），和
    monitor/signals.py::SignalRecorder 是同一套口径 —— 邮件图和页面 K 线上的三角标
    必须落在同一根 bar 的同一个价位。

    读 broker.orders 而不是新加一个 analyzer：backtrader 在**建单时**就 append
    （backtrader/brokers/bbroker.py 的 buy()/sell()），所以最后一根 bar 上刚下的那笔
    也在里面，不需要 SignalRecorder.flush 那样的补发（那边走的是"下一根 bar 才派发"
    的通知队列，最后一笔会留在队列里）。
    """
    rows = [
        (
            bt.num2date(order.created.dt).date().isoformat(),
            "BUY" if order.isbuy() else "SELL",
            round(float(order.created.price), 3),
        )
        for order in broker.orders
    ]
    return pd.DataFrame(rows, columns=["date", "action", "price"])


class EquityRecorder(bt.Analyzer):
    """每根 bar 记一次账户状态：净值 + 持仓股数

    backtrader 自己不存净值序列（stdstats=False 之后连 Broker observer 都没有），
    "收益率随时间怎么走"只能自己记。持仓是顺带的 —— 平均持仓天数要按"进出场区间"算，
    而区间只能从每根 bar 的持仓状态推。

    只实现 next() 就够：Analyzer 的 prenext / nextstart 默认就是转调 next()
    （backtrader/analyzer.py:223-235），所以窗口里第一根 bar 也在内 —— 策略的热身期
    （minperiod）里它一笔都不会成交，那几根画出来就是平的 0%。

    持仓取的是 next() 时刻的：市价单在建单的**下一根 bar 开盘**成交，而 broker 每轮
    开头先派发一次（Cerebro._runnext 里的 _brokernotify），所以这里读到的持仓已经包含
    了这根 bar 开盘的成交。
    """

    def start(self):
        self.dates: List[str] = []
        self.values: List[float] = []
        self.sizes: List[int] = []

    def next(self):
        self.dates.append(self.strategy.data.datetime.date(0).isoformat())
        # 收盘时刻的净值：这根 bar 走完之后账户值多少钱
        self.values.append(float(self.strategy.broker.getvalue()))
        self.sizes.append(int(self.strategy.position.size))


def _stat(analysis: dict, *path: str, default: float = 0.0):
    """从 AutoOrderedDict 里按路径取值，取不到就用 default

    "一笔没成交"的分析器结果**不是**各项填 0，而是**整个键都不给**：TradeAnalyzer 在
    没交易的行情上就长 `{'total': {'total': 0}}`，`won` / `len` 这些组连出现都不出现，
    连 `total.closed` 都没有。而 AutoOrderedDict 的 __missing__ 是直接
    raise KeyError（backtrader/utils/autodict.py:94），`ta.total.closed` 会当场抛 ——
    所以只能 .get 着往下走，不能想当然地当普通字典访问（普通字典反而是 KeyError 更早）。
    """
    node = analysis
    for key in path:
        if not hasattr(node, "get"):
            return default
        node = node.get(key)
        if node is None:
            return default
    return node


def _avg_hold_days(dates: List[str], sizes: List[int]) -> Optional[float]:
    """平均持仓日历天：进了又出了的那些区间，从买入那根 bar 到卖出那根 bar 的天数平均

    最后一段如果还拿着就不算 —— 它没有卖点，天数只到窗口末尾，和"已平仓的交易"不是
    一回事（交易次数取的是 TradeAnalyzer 的 closed，两者在"一进一出"的策略上对得上，
    测试里把这两个数一起钉住了）。一笔都没平仓时返回 None，页面渲染成「—」。
    """
    spans: List[Tuple[str, str]] = []
    entry = None
    for date, size in zip(dates, sizes):
        if size and entry is None:
            entry = date
        elif not size and entry is not None:
            spans.append((entry, date))
            entry = None
    if not spans:
        return None
    return sum((pd.Timestamp(out) - pd.Timestamp(in_)).days for in_, out in spans) / len(spans)


def _stats_of(strat: bt.Strategy, recorder: EquityRecorder, curve: pd.DataFrame) -> CurveStats:
    """把这趟回测的分析器结果收成卡片上的七个数（见 CurveStats）

    Args:
        strat (bt.Strategy): cerebro.run() 返回的策略实例，分析器都挂在它身上
        recorder (EquityRecorder): 逐 bar 的净值与持仓（平均持仓天数要用）
        curve (pd.DataFrame): 上面那张曲线的 DataFrame。空行情时是空表，那时没有曲线
            可算，总收益和最高收益给 0（理论上到不了，见 run_equity_curve）
    """
    ta = strat.analyzers.trades.get_analysis()
    closed = int(_stat(ta, "total", "closed"))
    cum = curve["cum_return"]

    return CurveStats(
        annual_return=metric_of(strat.analyzers.returns.get_analysis().get("rnorm100")),
        total_return=metric_of(cum.iloc[-1]) if not cum.empty else 0.0,
        max_drawdown=metric_of(_stat(strat.analyzers.drawdown.get_analysis(), "max", "drawdown")),
        peak_return=metric_of(cum.max()) if not cum.empty else 0.0,
        trade_count=closed,
        avg_hold_days=_avg_hold_days(recorder.dates, recorder.sizes),
        # 一笔都没平仓时没有胜率可算，给 None 让页面渲染成「—」（不是 0%，见 CurveStats）
        win_rate=(int(_stat(ta, "won", "total")) / closed * 100) if closed else None,
    )


@st.cache_data(hash_funcs={StrategyBase: model_hash_func, BacktraderParams: model_hash_func})
def run_equity_curve(stock_df: pd.DataFrame, strategy: StrategyBase, bt_params: BacktraderParams) -> EquityResult:
    """跑单组参数，返回逐 bar 的净值曲线 + 策略自算的叠加线 + 买卖点 + 补充指标

    页面上「收益率随时间」那张图、K 线图上叠的带子、曲线下面那排卡片都从这一次回测里
    取。**不是**从 run_backtrader 的结果里取的：那边走 optstrategy 扫参数网格，只把最后的总指标
    带回来，逐 bar 的净值在 cerebro.run() 返回时就没了；要让网格里每组都记一条，又得
    多存 20 倍的数据。这里为**一组**参数再跑一遍，几十毫秒，和网格那次一起被缓存住。

    本金、佣金、下单方式都走同一个 _build_cerebro，所以曲线换算出来的收益率和表格里
    那一行是同一套口径（注意表格列是**年化**收益率，曲线是**累计**收益率，数值不等）。

    叠加线**不在**这里重算：策略自己算的那份才是判信号用的那份（周线聚合只在策略里
    实现一次），跑完直接问策略要，见 strategy/base.py 的 overlay_series。

    Args:
        stock_df (pd.DataFrame): 已规范化的行情（英文列名 + DatetimeIndex）
        strategy (StrategyBase): 策略名和**一组**参数值，比如 {"maperiod": 15}。
            传 range 进来会报错 —— 这里不做参数扫描
        bt_params (BacktraderParams): 回测参数，同 run_backtrader

    Returns:
        EquityResult: 见它的字段说明。注意 overlays / trades 只覆盖**回测区间**，
            而 K 线画的是取数区间，两者可以不一样
    """
    cerebro = _build_cerebro(stock_df, bt_params)
    cerebro.addstrategy(_strategy_class(strategy.name), **strategy.params)
    cerebro.addanalyzer(EquityRecorder, _name="equity")
    # 卡片上的年化收益率和最大回撤必须和表格里那一行**逐位相同**，所以这两个数用的
    # 是 run_backtrader 的同一批分析器（Returns 的 rnorm100 / DrawDown 的 max.drawdown），
    # **不是**自己从曲线上反算（反算出来是累计口径，和表格对不上）
    cerebro.addanalyzer(btanalyzers.Returns, _name="returns")
    cerebro.addanalyzer(btanalyzers.DrawDown, _name="drawdown")
    cerebro.addanalyzer(btanalyzers.TradeAnalyzer, _name="trades")
    strat = cerebro.run(maxcpus=1)[0]

    recorder: EquityRecorder = strat.analyzers.equity
    # 策略自算的序列：收尾时一次性取（逐 bar 取等于把同一份字典搬几百次）。
    # 没有实现 overlay_series 的策略这里就是空 dict
    overlays = dict(strat.overlay_series())
    trades = _trades_of(cerebro.broker)

    value = pd.Series(recorder.values, index=pd.to_datetime(recorder.dates), name="value")
    if value.empty:
        # _build_cerebro 已经挡掉了"区间里一根 bar 都没有"，这里只是不让下面的
        # value.iloc[0] 在别的调用姿势下抛
        empty = pd.DataFrame({"value": [], "cum_return": []}, index=pd.DatetimeIndex([]))
        return EquityResult(curve=empty, overlays=overlays, trades=trades, stats=_stats_of(strat, recorder, empty))
    # 收益率相对**第一根 bar 的净值**算（也就是期初本金），第一点恒为 0
    curve = pd.DataFrame({"value": value, "cum_return": (value / value.iloc[0] - 1) * 100})
    return EquityResult(curve=curve, overlays=overlays, trades=trades, stats=_stats_of(strat, recorder, curve))
