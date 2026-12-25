"""页面和定时任务共用的策略目录。发布只追加快照，草稿永远不参与调度。"""

import inspect
import re
import sqlite3
from datetime import datetime
from functools import lru_cache
from math import prod
from pathlib import Path

from pydantic import BaseModel

from monitor import store
from utils.labels import METRIC_LABELS, display_name, strategy_name
from utils.load import load_strategy

from . import BollRsiStrategy, MaCrossStrategy, MaStrategy

BUILTINS = {"Ma": MaStrategy, "MaCross": MaCrossStrategy, "BollRsi": BollRsiStrategy}
MAX_COMBINATIONS = 256
MAX_SOURCE_LENGTH = 65536


class Definition(BaseModel):
    title: str
    description: str = ""
    source: str
    params: list[dict]

    @property
    def defaults(self):
        return {p["name"]: p["default"] for p in self.params}

    def validate_grid(self):
        if not self.title.strip():
            raise ValueError("请填写策略名称")
        labels = set(METRIC_LABELS.values())
        for p in self.params:
            label = p["label"].strip()
            if not label or label in labels:
                raise ValueError("参数展示名不能为空、重复或与绩效指标重名")
            labels.add(label)
            p["label"] = label
            if not (p["min"] < p["max"] and p["step"] > 0):
                raise ValueError(f"{label} 的最大值须大于最小值，步长须为正")
        check_grid({p["name"]: range(p["min"], p["max"], p["step"]) for p in self.params})


def check_grid(params):
    try:
        count = prod(len(v) for v in params.values())
    except OverflowError:
        count = MAX_COMBINATIONS + 1
    if not 1 <= count <= MAX_COMBINATIONS:
        raise ValueError(f"参数组合须为 1 至 {MAX_COMBINATIONS} 组，请检查上下界或调整步长")


@lru_cache
def seeds():
    config = load_strategy(str(Path(__file__).resolve().parents[1] / "config/strategy.yaml"))
    result = {}
    for code, cls in BUILTINS.items():
        module = inspect.getmodule(cls)
        # 只保留模块常量和类定义，脚本依赖由 worker 注入。
        source = inspect.getsource(module).split("from .base import BaseStrategy", 1)[1].strip()
        source = source.replace(f"class {cls.__name__}(", "class Strategy(")
        defaults = dict(cls.params._getitems())
        params = [dict(p, default=defaults[p["name"]], label=display_name(p["name"])) for p in config[code]]
        result[code] = Definition(title=strategy_name(code), source=source, params=params)
    return result


def initialize(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS strategies (
        code TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0, draft TEXT, revision INTEGER NOT NULL DEFAULT 0
    )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS strategy_versions (
        code TEXT NOT NULL, version INTEGER NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY (code, version)
    )"""
    )
    for code, definition in seeds().items():
        if conn.execute("INSERT OR IGNORE INTO strategies(code,enabled) VALUES (?,1)", (code,)).rowcount:
            _append(conn, code, definition, 1)


def _append(conn, code, definition, version):
    conn.execute(
        "INSERT INTO strategy_versions VALUES (?,?,?,?)",
        (code, version, definition.model_dump_json(), datetime.now().isoformat(timespec="seconds")),
    )


def catalog():
    with store.connect() as conn:
        rows = conn.execute(
            """SELECT s.*, v.version, v.content FROM strategies s LEFT JOIN strategy_versions v
            ON s.code=v.code AND v.version=(SELECT MAX(version) FROM strategy_versions WHERE code=s.code)
            ORDER BY s.rowid"""
        )
        return {
            r["code"]: dict(
                version=r["version"] or 0,
                enabled=bool(r["enabled"]),
                revision=r["revision"],
                draft=Definition.model_validate_json(r["draft"]) if r["draft"] else None,
                live=Definition.model_validate_json(r["content"]) if r["content"] else None,
            )
            for r in rows
        }


def active():
    return {(code, row["version"]): row["live"] for code, row in catalog().items() if row["enabled"] and row["live"]}


def history(code):
    with store.connect() as conn:
        return [
            (r["version"], r["created_at"])
            for r in conn.execute(
                "SELECT version,created_at FROM strategy_versions WHERE code=? ORDER BY version DESC", (code,)
            )
        ]


def version_of(code, version):
    with store.connect() as conn:
        row = conn.execute(
            "SELECT content FROM strategy_versions WHERE code=? AND version=?", (code, version)
        ).fetchone()
    if not row:
        raise ValueError(f"策略 {code} V{version} 不存在")
    return Definition.model_validate_json(row[0])


def _lock(conn, code, revision):
    conn.execute("BEGIN IMMEDIATE")
    if revision is None:
        try:
            conn.execute("INSERT INTO strategies(code) VALUES (?)", (code,))
        except sqlite3.IntegrityError:
            raise ValueError("策略编码已存在，请更换编码") from None
        revision = 0
    if not conn.execute(
        "UPDATE strategies SET revision=revision+1 WHERE code=? AND revision=?", (code, revision)
    ).rowcount:
        raise ValueError("策略已被其他页面修改，请重新载入后操作")


def save(code, definition, revision, publish=False):
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,47}", code):
        raise ValueError("编码须以英文字母开头，仅含字母、数字、下划线，最多 48 位")
    if len(definition.source) > MAX_SOURCE_LENGTH:
        raise ValueError(f"策略代码最多 {MAX_SOURCE_LENGTH} 个字符")
    if publish:
        definition.validate_grid()
        from .runtime import trial

        trial(definition)
    with store.connect() as conn:
        _lock(conn, code, revision)
        if publish:
            current = conn.execute(
                "SELECT COALESCE(MAX(version),0) FROM strategy_versions WHERE code=?", (code,)
            ).fetchone()[0]
            _append(conn, code, definition, current + 1)
            conn.execute(
                "UPDATE strategies SET draft=NULL, enabled=CASE WHEN ?=0 THEN 1 ELSE enabled END WHERE code=?",
                (current, code),
            )
        else:
            conn.execute("UPDATE strategies SET draft=? WHERE code=?", (definition.model_dump_json(), code))


def change(code, revision, action, version=None):
    with store.connect() as conn:
        _lock(conn, code, revision)
        if action == "delete":
            if conn.execute("SELECT 1 FROM strategy_versions WHERE code=?", (code,)).fetchone():
                raise ValueError("已发布策略请停用，历史版本需保留")
            conn.execute("DELETE FROM strategies WHERE code=?", (code,))
        elif action == "discard":
            conn.execute("UPDATE strategies SET draft=NULL WHERE code=?", (code,))
        elif action in ("enable", "disable"):
            conn.execute(
                "UPDATE strategies SET enabled=? WHERE code=? AND EXISTS (SELECT 1 FROM strategy_versions WHERE code=?)",
                (action == "enable", code, code),
            )
        elif action == "rollback":
            row = conn.execute(
                "SELECT content FROM strategy_versions WHERE code=? AND version=?", (code, version)
            ).fetchone()
            if not row:
                raise ValueError("版本不存在")
            latest = conn.execute("SELECT MAX(version) FROM strategy_versions WHERE code=?", (code,)).fetchone()[0]
            _append(conn, code, Definition.model_validate_json(row[0]), latest + 1)
        else:
            raise ValueError("无效操作")
