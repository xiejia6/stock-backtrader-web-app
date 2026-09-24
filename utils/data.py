"""行情数据的获取与列名规范化

数据源是 baostock。换它的唯一理由是稳定性：同一时间窗内实测连打 80 次全部成功，
而此前直连的东财 kline 接口 33 次全败 —— 那个接口的失败是每次请求各自独立的、
坏掉的比例还在几分钟内剧烈波动，重试和退避都救不回来。

代价写在 readme 的「数据源」一节：baostock 的 ETF 数据只有 2026-01-05 起、
且不支持复权，北交所也不在覆盖范围内。

刻意不依赖 streamlit：定时任务跑在 APScheduler 的后台线程里，
走不了 st.cache_data。utils.processing 里的 gen_market_data 只是这里的带缓存包装。
"""

import socket
import threading
import time
from contextlib import contextmanager
from typing import NamedTuple

import baostock as bs
import pandas as pd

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

# baostock 的周期参数
FREQ_OF_PERIOD = {"daily": "d", "weekly": "w", "monthly": "m"}

# 复权标志。**1 是后复权、2 是前复权、3 是不复权** —— 和东财的 fqt（1 前、2 后、
# 0 无）正好相反，抄的时候容易掉个个儿。翻错了接口不报错，只会安静地给错数据。
ADJUST_OF_BAOSTOCK = {"qfq": "2", "hfq": "1", "": "3"}

# 要的字段。**tradestatus 只有日线认**：周线/月线带上它整条查询直接报
# 10004012「周线指标参数传入错误」，所以字段分两套，别合并。
BS_FIELDS_DAILY = "date,open,high,low,close,volume,tradestatus"
BS_FIELDS_WEEK_MONTH = "date,open,high,low,close,volume"

# 接口的英文字段 -> 项目内部的中文列名（BT_COLUMNS 的键）
BS_COLUMN_TO_CN = {
    "date": "日期",
    "open": "开盘",
    "close": "收盘",
    "high": "最高",
    "low": "最低",
    "volume": "成交量",
}

# baostock 的成交量单位是**股**，东财是**手**（实测 baostock 的 amount/volume 等于
# 股价）。除以 100 换成手，页面上的成交量和已有回测记录的口径才不会突然大 100 倍。
SHARES_PER_LOT = 100

# ETF 的数据在 baostock 服务端**只有 2026-01-05 起**（约 177 根）。三种独立方式验证过：
# 逐只 ETF 逐年切查询、query_all_stock 的历史快照（2015/2020 年 ETF 数量是 0）、
# 以及它没写进文档的 query_daily_history_k_ETF 横截面接口（2026-01-05 之前每天 0 行，
# 当天 1385 行）。已确认这是数据集边界而非查询姿势问题，没有任何参数能往回要。
# 更早的区间它**不报错、只返回 0 行**，会落进"这个代码没行情"的分支、看起来像代码写错，
# 所以这里直接夹紧，让用户拿到的是能取到的那一段。
ETF_DATA_START = "20260105"
ETF_PREFIXES = ("1", "5")

# 交易所归属，由开头几位决定：
#     5 / 6 / 900          → 沪（沪 ETF 515080、沪主板 600519、科创 688981、沪B股 900901）
#     0 / 1 / 2 / 3        → 深（深主板 000001、创业板 300750、深 ETF 159915、深B股 200011）
#     4 / 8 / 92           → 北交所，baostock 不覆盖
#
# 沪B股写 "900" 而不是 "9"：920xxx 是北交所的新号段，只按首位判会把 920001
# 当成沪市的票发出去，服务端回一句"代码未标识sh或sz"，用户看到的是个莫名其妙的
# 接口错误而不是"这只票取不到"。没列进来的号段一律落到下面的 ValueError 上。
SH_PREFIXES = ("5", "6", "900")
SZ_PREFIXES = ("0", "1", "2", "3")
BJ_PREFIXES = ("4", "8", "92")

# 重试参数。这套重试只给**定时任务**用（monitor/runner.py）；网页侧传 attempts=1，
# 一次不成直接报错 —— 页面上用户就坐在跟前，与其让他盯几分钟转圈，不如让他自己再点。
FETCH_ATTEMPTS = 4  # 定时任务总共尝试几次（含首次）
FETCH_BACKOFF = 60  # 秒；首次退避 60s，之后逐次翻倍 → 等 1 / 2 / 4 分钟
PAGE_ATTEMPTS = 1  # 网页侧：不重试，一次不成就抛


class BaostockError(Exception):
    """baostock 返回了错误码

    它的失败**不抛异常**：网络断了、参数传错了，都是返回 error_code != '0' 外加一个
    空结果集。所以要自己抛出来，否则"网络坏了"会被下游当成"这个代码没行情"而静默
    吞掉 —— 那正是当初 515080 在页面上一直显示"没取到数据"却没人知道接口是坏的。
    """


class MarketData(NamedTuple):
    """一次取数的结果

    name 是标的的中文名（「平安银行」「招商中证红利ETF」）。baostock 的 K 线响应里
    **没有**这个名字，要另外查一次 query_stock_basic —— 好在结果会缓存在 _NAME_CACHE
    里，同一只标的只多打这一次。页面拿它当 K 线图的标题。

    这个代码没有行情时是空表 + 空字符串。
    """

    df: pd.DataFrame
    name: str


def retry_delay(attempt: int) -> float:
    """第 attempt 次失败之后要等多少秒（attempt 从 1 开始）

    指数退避：60s、120s、240s。抽成函数是为了让"下次等多久"只有一个说法，
    日志、邮件和测试都从这里取，不会各自写死一份。
    """
    return FETCH_BACKOFF * 2 ** (attempt - 1)


# 值得重试的异常。BaostockError 把网络错误和参数错误一起装进来了 —— 不好按错误码
# 细分是因为它的码表没公开，认不出哪些是临时的。代价是"参数写错了"也会重试 4 次
# （拖满 7 分钟）才报出来，但参数错误在结构上已经被排除了：前缀是我们自己拼的
# （见 _bs_code）、字段串按频率分开（见 BS_FIELDS_*），用例也把这两条钉住了。
RETRYABLE_ERRORS = (
    BaostockError,
    ConnectionError,  # socket 层自己抛的（连接被拒、对端重置）
    TimeoutError,  # 上面 _socket_timeout 设的超时到了
)

# baostock 用的是**进程级全局 socket**，不是一次请求一个连接。Streamlit 的会话和
# APScheduler 的工作线程在同一个进程里，两个线程同时查询会把收发串到一起，
# 所以"登录 + 查询"整段用一把锁串起来。
#
# 登录只做一次、之后一直复用，**不调 logout**：它的 logout 是全局的（把进程里唯一的
# 连接关掉），关掉之后再查必错（10002007），在长期跑的服务里没有任何好处 ——
# 进程退出时操作系统会收走 socket。
_BS_LOCK = threading.Lock()
_bs_logged_in = False

# 标的名缓存。同一只标的的名字不会变，缓存住就不会每次取数都多打一次 query_stock_basic。
_NAME_CACHE: dict = {}
_NAME_CACHE_LOCK = threading.Lock()


@contextmanager
def _socket_timeout(seconds: float):
    """临时把新建 socket 的默认超时设成 seconds，退出时还原

    baostock 建 socket 时是裸的 socket.socket()、不设超时，而它的收包是
    `while True: recv(8192)` —— **recv 返回空字节（对端关了连接）也不会退出**，
    就是一个死循环，还攥着 _BS_LOCK 不放，把页面和调度线程一起钉死。给它一个超时，
    这种时候会抛 socket.timeout，走正常重试。

    具体怎么变成重试的（顺着源码看过一遍）：send_msg 把所有异常都 except 掉、返回 None，
    而 baostock/security/history.py 里紧接着就是 `if receive_data is None: error_code =
    BSERR_RECVSOCK_FAIL`（10002007 网络接收错误）—— 于是超时和"真的收不到包"合并成
    同一个错误码，正好被 _query_rows 的 error_code 检查接住转成 BaostockError。

    setdefaulttimeout 只影响**之后新建**的 socket（实测），所以只包住登录这一小段：
    连接建好之后超时就固定在 socket 上了，不必一直改着进程的全局默认值去波及别的库。
    """
    previous = socket.getdefaulttimeout()
    socket.setdefaulttimeout(seconds)
    try:
        yield
    finally:
        socket.setdefaulttimeout(previous)


def _invalidate_login() -> None:
    """把登录标记置回 False，让下一次查询重新登录、换一条新 socket

    **读到出错就必须换连接，不能接着用旧的**。baostock 的收包是"一直读到结束分隔符
    为止"，上一次要是读到一半失败（超时、对端断开），那条响应剩下的字节还留在接收
    缓冲区里；再拿同一条 socket 查，读到的就是**上一次响应的残片**。表现有两种，
    后一种要命：

    1. 残片只有半截时 baostock 自己解析响应的地方会越界（`body_arr[7]` 那个
       IndexError）；
    2. 残片恰好是一份完整的旧响应时，**什么错都不报** —— 实测查 515080 拿回了
       贵州茅台的 662 根 K 线，名称却是对的。这种会在回测里安静地把结果算错。

    重登录只要 0.15 秒，代价远小于后一种。
    """
    global _bs_logged_in
    _bs_logged_in = False


def _ensure_login(timeout: float) -> None:
    """登录（幂等）。调用方必须已经持有 _BS_LOCK

    bs.login() 每次都会新建 socket 并替换掉 default_socket，所以"重新登录"确实等于
    "丢掉上一条连接"，见 _invalidate_login。
    """
    global _bs_logged_in
    if _bs_logged_in:
        return
    with _socket_timeout(timeout):
        result = bs.login()
    if result.error_code != "0":
        raise BaostockError(f"登录失败: {result.error_code} {result.error_msg}")
    _bs_logged_in = True


def _bs_code(symbol: str) -> str:
    """代码 -> baostock 的证券代码（sh.600519 / sz.000001）

    北交所（4/8/92 开头，如 430047、920001）**baostock 不支持**：它只认 sh./sz.
    两个前缀，传 bj. 会被服务端拒掉（10004011「股票代码未标识sh或sz」）。这里当场
    抛错并说清楚，不悄悄回落到别的地方去取数 —— 同一个代码换一个源，拿回来的可能
    根本是另一个标的。

    认不出来的号段也走同一条例外：宁可报"这只票取不到"，也不要猜一个前缀发出去。

    Args:
        symbol (str): 6 位代码

    Returns:
        str: 带市场前缀的代码

    Raises:
        ValueError: 代码不在 baostock 的覆盖范围内
    """
    if symbol.startswith(SH_PREFIXES):
        return f"sh.{symbol}"
    if symbol.startswith(SZ_PREFIXES):
        return f"sz.{symbol}"
    if symbol.startswith(BJ_PREFIXES):
        raise ValueError(f"{symbol} 取不到：baostock 不覆盖北交所（4/8/92 开头的号段）")
    raise ValueError(f"{symbol} 取不到：baostock 只认沪（sh.）/深（sz.）两市，这个号段不在覆盖范围内")


def _iso(date_str: str) -> str:
    """20260105 -> 2026-01-05（项目内部存的是紧凑格式，接口要的是 ISO）"""
    return f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}"


def _clamp_start(symbol: str, start_date: str) -> str:
    """ETF 的起始日夹到 ETF_DATA_START，见那个常量的注释

    日期是 YYYYMMDD 的纯数字字符串，字典序即时间序，直接比字符串就行。
    """
    if symbol.startswith(ETF_PREFIXES) and start_date < ETF_DATA_START:
        return ETF_DATA_START
    return start_date


def _query_rows(freq: str, fields: str, code: str, beg: str, end: str, adjust: str, timeout: float) -> list:
    """跑一次 K 线查询，返回数据行

    三条出错的路都先 _invalidate_login 再抛，见那个函数的注释。

    Raises:
        BaostockError: 接口返回非 0 错误码、响应解析失败、或响应里的代码不是要的那只
    """
    with _BS_LOCK:
        _ensure_login(timeout)
        try:
            result = bs.query_history_k_data_plus(
                code,
                fields,
                start_date=beg,
                end_date=end,
                frequency=freq,
                adjustflag=adjust,
            )
        except Exception as e:
            # 从 baostock 内部抛出来的都归到这里：它解析响应的地方（body_arr[7] 之类）
            # 没有保护，半截响应会越界。这不是我们的参数错，是这条连接不可信了
            _invalidate_login()
            raise BaostockError(f"响应解析失败: {type(e).__name__}: {e}") from e

        if result.error_code != "0":
            _invalidate_login()
            raise BaostockError(f"{result.error_code} {result.error_msg}")

        # 响应对不对得上前缀。上面那条"残片恰好完整"的路只有这一处防得住：
        # 它不报错、行数日期都正常，唯一露馅的就是响应里的代码是上一只标的的。
        # 0 行响应也会如实回显请求的代码，所以这个校验不会把"没数据"误判成出错。
        if result.code != code:
            _invalidate_login()
            raise BaostockError(f"要的是 {code}，响应里却是 {result.code or '空'}（连接已重置）")

        rows = []
        while result.next():
            rows.append(result.get_row_data())
    return rows


def _stock_name(symbol: str, timeout: float) -> str:
    """标的中文名，查不到就返回空串

    名字只是 K 线图的标题，不值得为它让整次取数失败，所以这里把异常全吞掉。
    查到的名字缓存起来；**空结果不进缓存**，免得一次网络抖动就把标题永久变成空。

    timeout 逐字透传，不自己写死一个：调用方传 None 就是"不设超时"，这里另设一个
    会让 AkshareParams.timeout 上那句注释变成假话。
    """
    with _NAME_CACHE_LOCK:
        cached = _NAME_CACHE.get(symbol)
    if cached:
        return cached

    name = ""
    try:
        with _BS_LOCK:
            _ensure_login(timeout)
            result = bs.query_stock_basic(code=_bs_code(symbol))
            if result.error_code != "0":
                # 名字拿不到就算了，但这次读失败同样会污染那条 socket，得换掉 ——
                # 否则紧接着的 K 线查询可能读到这次响应的残片，安静地拿回别的标的的行情。
                # 这正是实测里 515080 变成贵州茅台的那条路：名称查询超时、K 线查询接手了一条脏连接。
                _invalidate_login()
            elif result.next():
                # 字段顺序：code, code_name, ipoDate, outDate, type, status
                name = result.get_row_data()[1]
    except Exception as e:
        _invalidate_login()
        logger.warning(f"{symbol} 查名称失败（不影响取数）: {type(e).__name__}: {e}")

    if name:
        with _NAME_CACHE_LOCK:
            _NAME_CACHE[symbol] = name
    return name


def _to_market_data(fields: str, rows: list, name: str) -> MarketData:
    """接口返回的数据行 -> MarketData

    停牌日 baostock **是给 bar 的**（开、高、低、收都等于前一交易日的收盘价，
    成交量成交额 0），东财则直接不给这根。留着会让均线被一串平盘 bar 拖平，
    所以日线按 tradestatus 滤掉。周/月线的字段里没有这一项，也攒不出"停牌一整周"。

    Args:
        fields (str): 请求时用的字段串，逗号分隔，顺序即每行的顺序
        rows (list): 接口返回的数据行
        name (str): 标的中文名

    Returns:
        MarketData: 行情 + 名称

    Raises:
        ValueError: 行长和字段数对不上（接口改了结构）
    """
    if not rows:
        return MarketData(pd.DataFrame(), "")

    # 行长和字段数对不上会抛 ValueError。这里刻意不兜：那说明接口字段变了，
    # 猜一种切法只会安静地错下去，当场炸掉反而好
    df = pd.DataFrame(rows, columns=fields.split(","))
    if "tradestatus" in df.columns:
        df = df[df["tradestatus"] == "1"]
    if df.empty:
        return MarketData(pd.DataFrame(), "")

    df = df.rename(columns=BS_COLUMN_TO_CN)[list(BT_COLUMNS)].reset_index(drop=True)
    # 接口给的全是字符串，连价格都是，必须自己转数值
    df["日期"] = pd.to_datetime(df["日期"], errors="coerce").dt.date
    for column in ("开盘", "收盘", "最高", "最低"):
        df[column] = pd.to_numeric(df[column], errors="coerce")
    df["成交量"] = pd.to_numeric(df["成交量"], errors="coerce") / SHARES_PER_LOT
    return MarketData(df, name)


def _request_kline(ak_params: AkshareParams) -> MarketData:
    """问一次接口，返回行情 + 标的名

    Raises:
        BaostockError: 接口返回错误码（网络断了、服务端抽风）
        ValueError: 代码不在 baostock 覆盖范围内（北交所），或接口字段结构变了
    """
    code = _bs_code(ak_params.symbol)
    freq = FREQ_OF_PERIOD[ak_params.period]
    fields = BS_FIELDS_DAILY if freq == "d" else BS_FIELDS_WEEK_MONTH
    rows = _query_rows(
        freq,
        fields,
        code,
        _iso(_clamp_start(ak_params.symbol, ak_params.start_date)),
        _iso(ak_params.end_date),
        ADJUST_OF_BAOSTOCK[ak_params.adjust],
        ak_params.timeout,
    )
    # 没数据就直接罢手：这时候去查名字只是白打一次接口
    if not rows:
        return MarketData(pd.DataFrame(), "")
    return _to_market_data(fields, rows, _stock_name(ak_params.symbol, ak_params.timeout))


def fetch_market_data(ak_params: AkshareParams, attempts: int = FETCH_ATTEMPTS) -> MarketData:
    """拉取历史行情（不带缓存，可带重试）

    股票、沪市 ETF、深市 ETF 都走这一条路，只有前缀不同，见 _bs_code。

    Args:
        ak_params (AkshareParams): 取数参数
        attempts (int): 总共尝试几次（含首次）。默认 FETCH_ATTEMPTS，给没人守着的
            定时任务用；网页传 PAGE_ATTEMPTS=1，一次不成就抛，用户自己再点

    Returns:
        MarketData: 行情 + 标的名称；这个代码没有行情时是空表 + 空名字

    Raises:
        BaostockError: 尝试到顶仍拿不到行情

    Note:
        重试必须放在这一层。utils.processing.gen_market_data 是 @st.cache_data 包起来的，
        放在它外面（页面里）的重试会被缓存挡住，第二次点根本不会执行。
    """
    for attempt in range(1, attempts + 1):
        try:
            return _request_kline(ak_params)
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
