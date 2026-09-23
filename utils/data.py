"""行情数据的获取与列名规范化

刻意不依赖 streamlit：定时任务跑在 APScheduler 的后台线程里，
走不了 st.cache_data。utils.processing 里的 gen_market_data 只是这里的带缓存包装。

也刻意不经手 akshare：kline 接口本来就是公开的，akshare 只是在外面包了一层，
而它给 ETF 包的那一层代价太大 —— 见 _secid 的注释。
"""

import json
import time
from typing import NamedTuple

import pandas as pd
import requests

from .logs import logger
from .schemas import AkshareParams

# 接口返回中文列名，回测侧要的是英文列名。
# 顺序与接口返回一致，draw_pro_kline 按列名取数，不依赖这个顺序。
BT_COLUMNS = {
    "日期": "date",
    "开盘": "open",
    "收盘": "close",
    "最高": "high",
    "最低": "low",
    "成交量": "volume",
}

KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
# 接口的固定参数，原样抄自 akshare 的 stock_zh_a_hist（ut 是它网页端的常量，接口不校验）
KLINE_UT = "7eea3edcaed734bea9cbfc24409ed989"
KLINE_FIELDS1 = "f1,f2,f3,f4,f5,f6"
KLINE_FIELDS2 = "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f116"
KLT_OF_PERIOD = {"daily": "101", "weekly": "102", "monthly": "103"}
FQT_OF_ADJUST = {"qfq": "1", "hfq": "2", "": "0"}

# klines 里每个元素是逗号拼的一行，字段顺序与 fields2 一一对应。
# 只用前六个，但**按名字取、不按位置取**：切错了不会报错，只会安静地画出一条
# 看着挺合理的假 K 线（比如把最高价当收盘价）。
KLINE_ALL_FIELDS = (
    "日期",
    "开盘",
    "收盘",
    "最高",
    "最低",
    "成交量",
    "成交额",
    "振幅",
    "涨跌幅",
    "涨跌额",
    "换手率",
)
KLINE_FIELDS = KLINE_ALL_FIELDS[: len(BT_COLUMNS)]

# 市场号：沪市 1、深市 0
SH_MARKET = 1
SZ_MARKET = 0
SH_PREFIXES = ("5", "6", "9")


class MarketData(NamedTuple):
    """一次取数的结果

    name 是东财的 data.name（「平安银行」「中证红利ETF招商」），和 K 线在**同一个响应**里，
    所以捎上它不额外发请求 —— 算是绕开 akshare 的顺手收益：akshare 只取走了 data.klines，
    把同一个响应里的名字丢掉了。页面拿它当 K 线图的标题。

    这个代码没有行情时是空表 + 空字符串。
    """

    df: pd.DataFrame
    name: str


# 行情接口（东方财富）的连接被对端掐断是常态：
#   requests.exceptions.ConnectionError: ('Connection aborted.',
#       RemoteDisconnected('Remote end closed connection without response'))
# 这既不是收盘也不是代码写错了 —— 收盘只影响数据更不更新，连接照样能建。
#
# 实测过它的脾气：**失败是每次请求各自独立的**。同一秒里两种写法交替打，结果是
# OK/FAIL 交替；换标的、加 UA 和 Referer、复用连接，都不改变结果。坏掉的比例本身
# 却在几分钟内剧烈波动 —— 同一场会话里既测到过连打 10 次全败，也测到过中位数第 1 次
# 就成功。像是服务端一批后端里有坏的、请求随机落到上面，而不是"我们发得太快被限流"。
#
# 退避按**分钟**走、逐次翻倍（60 / 120 / 240s）。实测"立刻重试"同样有效、往往几次就成，
# 所以这个等待不是必需的，是刻意留的余量 —— 坏掉的比例本身就以分钟为单位在变。
#
# 这套重试只给**定时任务**用（monitor/runner.py）。网页侧传 attempts=1，一次不成就
# 直接报错 —— 页面上用户就坐在跟前，与其让他盯 7 分钟转圈，不如让他自己再点一下。
FETCH_ATTEMPTS = 4  # 定时任务总共尝试几次（含首次）
FETCH_BACKOFF = 60  # 秒；首次退避 60s，之后逐次翻倍 → 等 1 / 2 / 4 分钟
PAGE_ATTEMPTS = 1  # 网页侧：不重试，一次不成就抛


def retry_delay(attempt: int) -> float:
    """第 attempt 次失败之后要等多少秒（attempt 从 1 开始）

    指数退避：60s、120s、240s。抽成函数是为了让"下次等多久"只有一个说法，
    日志、邮件和测试都从这里取，不会各自写死一份。
    """
    return FETCH_BACKOFF * 2 ** (attempt - 1)


# 值得重试的异常。"连接类"和"解析类"都要重试，但别的一律不该重试 ——
# 比如列名变了会抛 KeyError，重试几次只是把同一个错误拖慢几倍。
RETRYABLE_ERRORS = (
    requests.exceptions.RequestException,  # 连不上/被掐断/超时/DNS 失败，RemoteDisconnected 也归这里
    json.JSONDecodeError,  # 不做 raise_for_status 的话，错误页会一路走到 r.json()
    ConnectionError,
    TimeoutError,
)


def _secid(symbol: str) -> str:
    """代码 -> 东财的 secid

    市场号只由首位决定，十种品种逐个实测过：
        600519 601398 688981 515080 510300 900901 → 1.xxxxxx（沪主板/科创/沪基金/沪B股）
        000001 300750 159915 200011 430047        → 0.xxxxxx（深主板/创业板/深基金/深B股/北交所）
    没有一次落错。

    **为什么不做"两个市场号都试一遍"兜底** —— 因为猜错时拿到的可能是个**别的标的**，
    而且事后分不出来：
        secid=1.000001 → code='000001'、name='上证指数'
        secid=0.000001 → code='000001'、name='平安银行'
    响应里的 code 和请求的代码一模一样，靠它根本区分不了这两者（只有 name 不同，
    而 name 没法当判据）。所以猜错会安静地画出一条上证指数的 K 线 —— 比返回"没数据"
    危险得多。宁可失败，也不要拿错标的。

    也正是这条规则让我们可以绕开 akshare。fund_etf_hist_em 为了把市场号查准，会先拉
    一份全市场 ETF 代码表：实测 1619 只、每页 100 条，也就是 **17 个串行请求**，而且
    必须全部成功，才轮到 kline 那一次。单次请求被掐的概率不低（见上面那段），17 次
    全中的概率约等于 0 —— 这就是 515080 在页面上从来没查出来过、而 000001 常常能查
    出来的原因：后者只要 1 次请求。而那 17 次失败本身还在给接口添柴。
    """
    market = SH_MARKET if symbol.startswith(SH_PREFIXES) else SZ_MARKET
    return f"{market}.{symbol}"


def _request_kline(ak_params: AkshareParams) -> dict:
    """问一次接口，返回响应里的 data 段（没有这个代码时是 None）

    Raises:
        requests.exceptions.RequestException: 连不上 / 被对端掐断 / 超时
        json.JSONDecodeError: 返回的不是 JSON
    """
    response = requests.get(
        KLINE_URL,
        params={
            "fields1": KLINE_FIELDS1,
            "fields2": KLINE_FIELDS2,
            "ut": KLINE_UT,
            "klt": KLT_OF_PERIOD[ak_params.period],
            "fqt": FQT_OF_ADJUST[ak_params.adjust],
            "secid": _secid(ak_params.symbol),
            "beg": ak_params.start_date,
            "end": ak_params.end_date,
        },
        # 超时必须真的传：requests 收到 timeout=None 会**一直等下去**，
        # 一个卡住的连接就能把调用线程永久钉住（页面里是会话，任务里是调度线程）
        timeout=ak_params.timeout,
    )
    return response.json().get("data")


def _to_market_data(payload: dict) -> MarketData:
    """响应里的 data 段 -> MarketData

    代码不存在、或者区间里没有交易日时，klines 是空的（data 甚至整个是 null），
    两种情况都返回空表 + 空名字：这是"这个代码没行情"的结论，不是错误。
    """
    klines = (payload or {}).get("klines") or []
    if not klines:
        return MarketData(pd.DataFrame(), "")

    # 行长和字段数对不上会抛 ValueError。这里刻意不兜：那说明接口字段变了，
    # 猜一种切法只会安静地错下去，当场炸掉反而好
    df = pd.DataFrame([row.split(",") for row in klines], columns=list(KLINE_ALL_FIELDS))[list(KLINE_FIELDS)]
    df["日期"] = pd.to_datetime(df["日期"], errors="coerce").dt.date
    for column in KLINE_FIELDS[1:]:
        df[column] = pd.to_numeric(df[column], errors="coerce")
    return MarketData(df, (payload or {}).get("name") or "")


def fetch_market_data(ak_params: AkshareParams, attempts: int = FETCH_ATTEMPTS) -> MarketData:
    """拉取历史行情（不带缓存，可带重试）

    股票、沪市 ETF、深市 ETF 都走这一条路：接口本来就是同一个，只有 secid 不同，
    见 _secid。

    Args:
        ak_params (AkshareParams): 取数参数
        attempts (int): 总共尝试几次（含首次）。默认 FETCH_ATTEMPTS，给没人守着的
            定时任务用；网页传 PAGE_ATTEMPTS=1，一次不成就抛，用户自己再点

    Returns:
        MarketData: 行情 + 标的名称；这个代码没有行情时是空表 + 空名字

    Raises:
        requests.exceptions.RequestException: 尝试到顶仍连不上行情接口

    Note:
        重试必须放在这一层。utils.processing.gen_market_data 是 @st.cache_data 包起来的，
        放在它外面（页面里）的重试会被缓存挡住，第二次点根本不会执行。
    """
    for attempt in range(1, attempts + 1):
        try:
            return _to_market_data(_request_kline(ak_params))
        except RETRYABLE_ERRORS as e:
            if attempt == attempts:
                logger.error(f"{ak_params.symbol} 取数失败（已尝试 {attempts} 次）: {type(e).__name__}: {e}")
                raise
            delay = retry_delay(attempt)
            logger.warning(
                f"{ak_params.symbol} 取数第 {attempt} 次失败（{type(e).__name__}: {e}），" f"{delay / 60:g} 分钟后重试"
            )

            time.sleep(delay)


def to_backtrader_df(stock_df: pd.DataFrame) -> pd.DataFrame:
    """中文列名转英文，并把日期设为索引

    Args:
        stock_df (pd.DataFrame): fetch_market_data 的返回值里的行情表

    Returns:
        pd.DataFrame: 可直接喂给 FastPandasData 的 DataFrame
    """
    df = stock_df.rename(columns=BT_COLUMNS)
    df.index = pd.to_datetime(df["date"])
    return df
