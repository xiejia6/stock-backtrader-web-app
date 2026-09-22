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


def fetch_stock_df(ak_params: AkshareParams) -> pd.DataFrame:
    """从 akshare 拉取股票历史行情（不带缓存，带重试）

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
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            df = ak.stock_zh_a_hist(**ak_params.model_dump())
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
    return df[list(BT_COLUMNS)].copy()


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
