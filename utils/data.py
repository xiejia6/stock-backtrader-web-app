"""行情数据的获取与列名规范化

刻意不依赖 streamlit：定时任务跑在 APScheduler 的后台线程里，
走不了 st.cache_data。utils.processing 里的 gen_stock_df 只是这里的带缓存包装。
"""

import json
import time

import akshare as ak
import pandas as pd
import requests

from .logs import logger
from .schemas import AkshareParams

# akshare 返回中文列名，回测侧要的是英文列名。
# 顺序与 akshare 返回一致，draw_pro_kline 按列名取数，不依赖这个顺序。
BT_COLUMNS = {
    "日期": "date",
    "开盘": "open",
    "收盘": "close",
    "最高": "high",
    "最低": "low",
    "成交量": "volume",
}

# 行情接口（东方财富）的连接被对端掐断是常态：
#   requests.exceptions.ConnectionError: ('Connection aborted.',
#       RemoteDisconnected('Remote end closed connection without response'))
# 这既不是收盘也不是代码写错了 —— 收盘只影响数据更不更新，连接照样能建。真实原因
# 通常是接口侧限流/瞬时限流、服务端节点被摘、或中间网络设备切连接。单发一枪很容易
# 正好撞上，重试几次基本就过去了。
FETCH_ATTEMPTS = 3
FETCH_BACKOFF = 1.5  # 秒；第 N 次失败后等 FETCH_BACKOFF * N 再试

# 值得重试的异常。"连接类"和"解析类"都要重试，但别的一律不该重试 ——
# 比如列名变了会抛 KeyError，重试三次只是把同一个错误拖慢三倍。
RETRYABLE_ERRORS = (
    requests.exceptions.RequestException,  # 连不上/被掐断/超时/DNS 失败，RemoteDisconnected 也归这里
    json.JSONDecodeError,  # akshare 不做 raise_for_status，错误页会一路走到 r.json()
    ConnectionError,
    TimeoutError,
)


def _resolve_fetcher(ak_params: AkshareParams):
    """按代码挑接口，并备好各自的参数

    沪市基金（ETF/LOF/货币/黄金）必须走 fund_etf_hist_em：stock_zh_a_hist 内部的市场号是
        market_code = 1 if symbol.startswith("6") else 0
    只认 6 开头的沪市，5 开头的沪市基金会被当成深市，secid 拼成 0.515080（不存在）。
    接口此时正常返回，只是 klines 为空 —— 表现就是「这只 ETF 没数据」。
    A 股没有 5 开头的代码（沪市 6xx、深市 0xx/3xx、北交所 4xx/8xx），所以按首字符分流是安全的。

    反过来的坑也记一下：别拿 fund_etf_hist_em 兜底重试股票代码。它查不到时会退到
    market_code=1，000001 会被解析成上证指数而不是平安银行 —— 拿到的是另一个标的，
    而且非空，比返回空表更危险。

    timeout 只有 stock_zh_a_hist 认；fund_etf_hist_em 没这个形参，多传一个直接 TypeError。
    后者的超时是源码里写死的 15 秒，不需要也不接受外部传入。
    """
    params = ak_params.model_dump()
    if ak_params.symbol.startswith("5"):
        params.pop("timeout")
        return ak.fund_etf_hist_em, params
    return ak.stock_zh_a_hist, params


def fetch_stock_df(ak_params: AkshareParams) -> pd.DataFrame:
    """从 akshare 拉取历史行情（不带缓存，带重试）

    股票和沪市基金（ETF）都从这里走，按代码自动选接口，见 _resolve_fetcher。

    Args:
        ak_params (AkshareParams): akshare 参数

    Returns:
        pd.DataFrame: 中文列名的行情数据，取不到时返回空 DataFrame

    Raises:
        requests.exceptions.RequestException: 重试到顶仍连不上行情接口

    Note:
        重试必须放在这一层。utils.processing.gen_stock_df 是 @st.cache_data 包起来的，
        放在它外面（页面里）的重试会被缓存挡住，第二次点根本不会执行。
    """
    fetch, kwargs = _resolve_fetcher(ak_params)
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            df = fetch(**kwargs)
            break
        except RETRYABLE_ERRORS as e:
            if attempt == FETCH_ATTEMPTS:
                logger.error(f"{ak_params.symbol} 取数失败（已重试 {FETCH_ATTEMPTS} 次）: {type(e).__name__}: {e}")
                raise
            delay = FETCH_BACKOFF * attempt
            logger.warning(
                f"{ak_params.symbol} 取数第 {attempt} 次失败（{type(e).__name__}: {e}），{delay:.1f}s 后重试"
            )

            time.sleep(delay)
    if df.empty:
        return pd.DataFrame()
    # 显式 copy：draw_pro_kline 会往这个 DataFrame 上写 index / rise 列
    result = df[list(BT_COLUMNS)].copy()
    # 两个接口的日期类型不一样：stock_zh_a_hist 给 datetime.date，fund_etf_hist_em 给字符串。
    # 统一成 date，下游就不必猜数据是从哪条路取来的。
    result["日期"] = pd.to_datetime(result["日期"]).dt.date
    return result


def to_backtrader_df(stock_df: pd.DataFrame) -> pd.DataFrame:
    """中文列名转英文，并把日期设为索引

    Args:
        stock_df (pd.DataFrame): fetch_stock_df 的返回值

    Returns:
        pd.DataFrame: 可直接喂给 FastPandasData 的 DataFrame
    """
    df = stock_df.rename(columns=BT_COLUMNS)
    df.index = pd.to_datetime(df["date"])
    return df
