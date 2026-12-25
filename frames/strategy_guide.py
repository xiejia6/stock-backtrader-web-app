"""在线脚本接口参考。只读取公开的接口定义，无需管理员权限或行情数据。"""

from functools import lru_cache

import streamlit as st

from frames.strategy_examples import CROSS, FIXED, TEMPLATE
from strategy.catalog import MAX_COMBINATIONS, MAX_SOURCE_LENGTH
from strategy.runtime import TIMEOUT
from strategy.script_api import script_namespace

TITLE = "策略编制指南"
INTRO = "在线 Python 策略 · 回测与定时监控共用同一份代码"
INDICATORS = "指标与工具"


def sections():
    env = script_namespace()
    builtins = "、".join(f"`{k}`" for k in env["__builtins__"] if not k.startswith("_"))
    return {
        "快速上手": f"""
### 第一份策略 · 收盘价与均线

只需定义一个顶层类 `Strategy(BaseStrategy)`，并在类里实现普通方法 `next(self)`。类名固定，页面上的策略编码可以另取。`params` 和 `__init__` 都可省略。

```python
{TEMPLATE.strip()}
```

**在策略管理中试跑**

1. 新建策略，填写编码和名称。本节示例与新建模板相同，可直接试跑。
2. 点击 **检查代码并识别参数**，确认 `period = 15`。改过参数名或默认值后再识别一次。
3. 点击 **测试回测**。默认使用模拟行情，勾选真实行情后使用侧边栏的标的和区间。试跑只用代码默认值，不发邮件。
4. 先保存草稿，或点击 **发布新版本**。发布后在回测页选中该版本，点击「开始回测」扫描参数组合。

**读懂这段代码**

- `period` 是均线周期。`__init__` 为每组参数创建一条均线，`next` 用 `[0]` 读取当前值。
- 价格高于均线且空仓时买入，低于均线且有持仓时平仓。相等时不下单。这里判断价格所在位置，无需发生穿越。
- `self.order` 用于避免重复下单。先初始化为 `None`，下单时保存返回的委托，基类在收到成交或拒绝等通知后清空它。

需要判断两条线何时交叉，或把指标交给监控邮件和 K 线图？请看「完整示例」中的双均线策略。
""".strip(),
        "必写与可选方法": """
### 必须实现什么

| 声明 | 要求 | 调用时机与用途 |
|---|---|---|
| `class Strategy(BaseStrategy)` | 必写 | 顶层只允许一个类，直接继承系统注入的 `BaseStrategy`。 |
| `next(self)` | 必写 | 指标就绪后，每根 K 线执行一次。通过委托方法表达动作，不需要返回买卖信号。 |
| `params` | 可选 | 类属性。声明需要从回测页和监控页传入的整数参数。 |
| `__init__(self)` | 可选 | 每个策略实例初始化一次。在这里构建指标、挂单标记和历史记录。 |
| `start(self)` | 可选 | 引擎准备完毕、处理行情前调用。 |
| `prenext(self)` | 可选 | 指标预热期间调用。自己聚合周线等数据时，可在这里同步推进状态。 |
| `nextstart(self)` | 可选 | 第一次满足预热要求时调用，默认转调 `next()`。覆盖后注意首根有效 K 线。 |
| `stop(self)` | 可选 | 回测结束时调用。基类会记录期末账户价值。 |

例如，只有一条 15 周期均线时，前 14 根进入 `prenext`，第 15 根进入 `nextstart` 并默认调用 `next`，此后逐根进入 `next`。交叉信号还需要上一根的指标值，首次有效时间可能更晚。
可以在类内定义自己的辅助方法。把跨 K 线保留的变量写到 `self` 上，避免不同参数组共用同一个可变对象。

**委托和交易通知**　基类已经实现以下方法。一般无需覆盖。若要扩展委托处理，请保留 `super().notify_order(order)`，否则挂单标记可能一直不清空。

| 方法 | 含义 |
|---|---|
| `notify_order(self, order)` | 委托状态变化。可检查 `order.status`、`order.isbuy()`、`order.executed.price` 和 `order.executed.size`。已提交和已接受时基类继续等待。 |
| `notify_trade(self, trade)` | 交易变化。`trade.isclosed` 表示已平仓，`trade.pnlcomm` 为扣除佣金后的盈亏。 |
| `self.log(txt, dt=None, doprint=False)` | 基类日志方法。在线脚本的日志不会直接显示在编辑器中。 |

### 项目提供的三个展示接口

| 方法和返回示例 | 读取方 | 实现要点 |
|---|---|---|
| `signal_context(self)` → `{"快线": 12.35}` | 监控邮件正文 | 返回名称到数值的字典。监控每根 K 线读取，最终保留最后一根的快照。预热期可以返回 `{}`。 |
| `overlay_periods(self)` → `[("MA15", 15)]` | 监控图 | 返回图例名和正整数周期。图表按收盘价计算简单移动平均线。 |
| `overlay_series(self)` → `[("Fast MA", {"2025-01-03": 12.35})]` | 回测 K 线和监控图 | 返回图例名和日期到数值的映射。逐根记录，结束后整批交给图表。 |

三个接口都可省略，默认分别返回 `{}`、`[]`、`[]`。不要在展示接口里下单或重复推进状态。
回测 K 线已经固定绘制 MA5、10、20、30。需要增加其他周期、指数均线或自算布林带时，用 `overlay_series()`。
图例名请用不重复的 ASCII 字符，日期用 `YYYY-MM-DD`，数值建议保留三位小数，缺失日期直接跳过。
""".strip(),
        "行情与下单": """
### 从当前 K 线读取数据

每次运行只提供当前标的一条行情序列。`self.data` 与 `self.datas[0]` 指向同一个数据源。周期由页面选择，周线上的 15 根就是 15 周。

| 写法 | 含义 |
|---|---|
| `self.data.open[0]`、`self.data.high[0]`、`self.data.low[0]`、`self.data.close[0]` | 当前开盘、最高、最低、收盘价 |
| `self.data.volume[0]` | 当前成交量，项目的真实行情已换算成手 |
| `self.data.datetime.date(0)` | 当前交易日期，调用 `.isoformat()` 可得到画图的日期键 |
| `self.data.close[-1]`、`self.ma[-1]` | 上一根收盘价、上一个均线值。手动回看前要确认历史长度和指标预热进度 |
| `len(self)` | 已处理的 K 线根数，包含当前这一根 |
| `self.p.period`、`self.params.period` | 当前参数组里的 `period` 值 |
| `self.position.size`、`self.position.price` | 当前持仓数量和持仓均价。`if self.position` 表示存在持仓 |
| `self.broker.getcash()`、`self.broker.getvalue()` | 模拟账户可用现金和账户总价值 |

区分序列和数值。构建均线时传 `self.data.close` 整条序列，交易判断时读取 `self.data.close[0]`。读取 `[-1]` 前至少要有两根数据。避免用正下标读取未来行情。

### 发出模拟委托

| 调用 | 行为 |
|---|---|
| `self.buy()` | 买入。省略 `size` 时由运行环境计算数量。 |
| `self.sell()` | 卖出指定或默认数量。它不会自动保证只卖出已有持仓。 |
| `self.close()` | 按当前持仓方向平仓，默认平掉全部持仓，空仓时返回 `None`。 |
| `self.cancel(self.order)` | 请求撤销已保存的委托。后续状态以委托通知为准。 |

`buy` 和 `sell` 支持 `size`、`price`、`exectype` 等参数，如 `self.buy(size=100, price=10, exectype=bt.Order.Limit)`。显式指定数量将覆盖默认仓位计算。市价单通常在下一根 K 线开盘时模拟成交。下单可能返回 `None`，例如可买数量为零。

> 图上的买卖点和监控信号按提交委托的日期记录。限价单即使未成交也可能出现信号。监控只看最后一根 K 线，若同一根有多笔委托，取最后一笔。

回测可用全仓或详细模式。监控独立回放历史，默认每次 100 股、佣金比例 0.001，并按行情调整起始资金。若代码依赖现金或仓位大小，两种结果可能不同。系统不会向券商发送真实订单。
""".strip(),
        INDICATORS: f"""
这里只列出指标自身声明的参数和输出线。各指标要求的行情输入不同，基类或需要额外数据源的指标不一定能直接使用。

| 在 `__init__` 中构建 | 在 `next` 中取值 |
|---|---|
| `self.ma = bt.ind.SMA(self.data.close, period=15)` | `self.ma[0]` 简单移动平均 |
| `self.ema = bt.ind.EMA(self.data.close, period=20)` | `self.ema[0]` 指数移动平均 |
| `self.rsi = bt.ind.RSI(self.data.close, period=14, safediv=True)` | `self.rsi[0]` 相对强弱指标 |
| `self.bb = bt.ind.BollingerBands(self.data.close, period=20, devfactor=2)` | `self.bb.top[0]`、`self.bb.mid[0]`、`self.bb.bot[0]` 上、中、下轨 |
| `self.macd = bt.ind.MACD(self.data.close)` | `self.macd.macd[0]`、`self.macd.signal[0]` 两条线 |
| `self.atr = bt.ind.ATR(self.data, period=14)` | `self.atr[0]` 平均真实波幅，需要高低收等数据 |
| `self.cross = bt.ind.CrossOver(self.fast_ma, self.slow_ma)` | `self.cross[0]` 上穿为 1，下穿为 -1，未交叉为 0 |

### 其他可用名称

- `bt.And(a, b)`、`bt.Or(a, b)`、`bt.If(condition, a, b)` 用于构建按 K 线计算的条件序列。在 `next` 内比较当前数值可以直接用 Python 的 `and`、`or` 和 `if`。
- `bt.Order` 提供委托类型和状态常量。`BaseStrategy` 是策略基类。脚本里的 `bt` 只开放这里列出的接口。
- `deque(maxlen=20)` 保留最近 20 个值，`sqrt(x)` 求平方根。类型注解可用 `Dict`、`List`、`Optional`、`Tuple`。

可用的 Python 内置名称　{builtins}
""".strip(),
        "参数与发布": f"""
### 声明参数和设置回测范围

编码以英文字母开头，只用英文字母、数字和下划线，最多 48 个字符，首次保存后固定。发布前填写策略名称。脚本最多 {MAX_SOURCE_LENGTH:,} 个字符。

用类属性 `params = (("fast", 5), ("slow", 20))` 声明参数。只有一个参数时，保留最外层元组的逗号，例如 `params = (("period", 15),)`。

- 最多 16 个可调参数，默认值必须为整数，绝对值不超过十亿。布尔值和浮点数不能作为可调参数默认值。需要小数时可用整数表示百分数，再在代码里除以 100。
- 参数名使用合法 Python 标识符，不能以 `_` 开头，避开关键字及 `self`、`strategy`、`return`、`dd`、`sharpe`。基类的 `printlog` 不参与配置。
- 展示名不能为空、重复或与绩效指标重名。改过代码里的参数后，重新识别并核对区间。新识别的参数默认只测试一个值。

| 参数 | 代码默认值 | 最小值 | 最大值（不含） | 步长 | 实际参与回测 |
|---|---:|---:|---:|---:|---|
| `fast` | 5 | 5 | 16 | 5 | 5、10、15 |
| `slow` | 20 | 20 | 31 | 5 | 20、25、30 |

上例共 3 × 3 = 9 组。最小值必须小于最大值，步长必须为正。一次最多 {MAX_COMBINATIONS} 组。不声明参数时固定运行一组。

### 从草稿到监控

| 操作 | 系统会做什么 |
|---|---|
| 保存草稿 | 可保存未完成的逻辑，不覆盖已发布版本。 |
| 检查代码并识别参数 | 在独立进程里加载类和读取默认值。会执行顶层代码，还没有验证每根 K 线上的交易逻辑。 |
| 测试回测 | 默认使用 360 根模拟日线，也可勾选真实行情。使用代码默认参数，不会遍历网格。 |
| 发布新版本 | 用模拟日线检查默认参数下的网格、净值和监控信号。检查通过后追加版本。首次发布自动启用，已停用的策略重新发布后仍需启用。 |
| 策略回测 | 选当前启用版本，按参数区间测试所有组合。建议同时核对交易次数、委托日期和净值曲线。 |
| 定时监控 | 新建任务时选择已发布版本，保存一组固定参数。已有任务保持绑定的版本，手动切换版本后重新核对参数。 |
| 停用或回滚 | 停用后不再供新任务或回测选择，旧任务继续运行。回滚会把历史内容发布为下一版，保留草稿。 |

> 只运行可信代码。不支持 import、global、nonlocal、文件和网络访问。除 `__init__` 外，不要访问双下划线开头的名称。未提供 pandas、NumPy 或完整的 Backtrader 模块。脚本在独立进程中运行，单次超时 {TIMEOUT} 秒，CPU 时间上限 45 秒，内存上限 1 GiB。
""".strip(),
        "完整示例": f"""
### 双均线交叉 · 同时提供监控快照和图表数据

整段复制到编辑器，识别 `fast` 和 `slow` 后试跑。快线保存在日期字典中，可在回测和监控图上显示。慢线只通过周期交给监控图计算。

```python
{CROSS.strip()}
```

### 固定规则 · 不声明参数

从第二根 K 线开始，收盘价高于前一根最高价时买入，低于前一根最低价时平仓。

```python
{FIXED.strip()}
```

### 常见问题

| 现象 | 先检查什么 |
|---|---|
| 提示类名或方法不正确 | 只保留一个顶层 `class Strategy(BaseStrategy)`，确认 `def next(self):` 缩进在类中。 |
| 提示受限名称或 `NameError` | 核对「指标与工具」的名称清单。不要写 `import`、`eval`、`exec`、`open()` 或 `.format()`。拼接文本可用 f-string。 |
| 提示代码与参数不一致 | 点击「检查代码并识别参数」，检查识别后的默认值、展示名和范围。 |
| `IndexError` 或没有信号 | 检查历史长度、指标预热期和数据周期。模拟试跑只有 360 根，周期过长可能无法完成预热。检查 `[-1]` 等回看下标。 |
| `ZeroDivisionError` | 检查除数。RSI 遇到连续平价时，可以设置 `safediv=True`。 |
| 一直不再下单 | 检查 `self.order` 是否在委托结束后清空，覆盖通知时有没有调用基类方法。 |
| 指标卡交易次数少于买卖点 | 卡片统计已平仓交易，图上标记已提交的委托。最后一根发出的委托可能尚未成交。 |
| 线上版本没变 | 确认操作是发布而非仅保存草稿。已有监控任务需在编辑任务时切换版本。 |
""".strip(),
    }


def indicator_info(cls):
    params = ", ".join(f"{k}={getattr(v,'__name__',repr(v))}" for k, v in cls.params._getitems())
    return params, cls.lines.getlinealiases()


def indicator_picker():
    classes = vars(script_namespace()["bt"].ind)
    st.subheader("查询已开放的指标")
    st.caption(f"直接读取当前脚本环境，共 {len(classes)} 个名称，包含别名和基类。可输入英文名称筛选。")
    names = sorted(classes, key=str.casefold)
    name = st.selectbox("指标名称", names, index=names.index("SMA"))
    cls = classes[name]
    params, lines = indicator_info(cls)
    # Backtrader 会为别名创建子类，类对象的身份并不相同。
    canonical = cls.aliased or cls.__name__
    aliases = sorted(k for k, v in classes.items() if (v.aliased or v.__name__) == canonical and k != name)
    with st.container(border=True):
        st.markdown(f"**`bt.ind.{name}`**　也可用 `bt.indicators.{name}`")
        st.write("默认参数　" + (params or "没有声明参数"))
        st.write("输出线　" + ("、".join(lines) or "没有固定输出线，可能是基类"))
        if aliases:
            st.write("其他名称　" + "、".join(aliases))
        if lines:
            st.caption(f"若把指标保存在 self.indicator，读取第一条输出线可写 self.indicator.lines.{lines[0]}[0]。")


@lru_cache(maxsize=1)
def guide_markdown():
    """导出所有章节和指标，内容与当前搜索选项、策略草稿、登录状态无关。"""
    blocks = [f"# {TITLE}", INTRO]
    for title, content in sections().items():
        blocks.extend([f"## {title}", content])
    classes = vars(script_namespace()["bt"].ind)
    blocks.extend(
        [
            "## 附录 · 全部指标",
            f"共 {len(classes)} 个名称，包含别名和基类。下表按名称排序，使用 `bt.ind.名称` 或 `bt.indicators.名称` 访问。",
        ]
    )
    rows = ["| 名称 | 默认参数 | 输出线 |", "|---|---|---|"]
    for name in sorted(classes, key=str.casefold):
        params, lines = indicator_info(classes[name])
        rows.append(f"| `{name}` | `{params or '—'}` | `{', '.join(lines) or '—'}` |")
    blocks.append("\n".join(rows))
    return "\n\n".join(blocks) + "\n"


def download_guide():
    st.download_button(
        "下载 Markdown (.md)",
        data=guide_markdown().encode("utf-8"),
        file_name=f"{TITLE}.md",
        mime="text/markdown",
        on_click="ignore",
        type="tertiary",
        icon=":material/download:",
    )


def render_guide():
    heading, download = st.columns([3, 1], vertical_alignment="center")
    with heading:
        st.caption("策略管理 / 编制指南")
        st.title(TITLE)
    with download:
        download_guide()
    st.caption(INTRO)
    content = sections()
    for tab, (name, body) in zip(st.tabs(list(content)), content.items()):
        with tab:
            if name == INDICATORS:
                indicator_picker()
            # 保留 Streamlit 代码块的行号、换行和复制按钮。
            for i, block in enumerate(body.split("```")):
                if i % 2:
                    st.code(
                        block.removeprefix("python\n").rstrip(), language="python", line_numbers=True, wrap_lines=True
                    )
                elif block.strip():
                    st.markdown(block.strip())
