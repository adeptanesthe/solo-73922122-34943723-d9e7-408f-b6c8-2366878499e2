"""SQLite 连接与表结构。

设计要点（对应需求中的性能/审计约束）：

1. ``assembly_edges`` 用“带生效/失效流水序号”的版本化边表示装配关系：
   - 装入：插入一条 ``attached_seq = 本笔 seq``、``detached_seq IS NULL`` 的边；
   - 拆出：把该子件当前有效边的 ``detached_seq`` 闭为本笔 seq（不删历史）；
   - 同一子件至多一条有效边（部分唯一索引保证）。
   任意历史时点 S 的装配链都能用 ``attached_seq <= S < detached_seq`` 索引条件
   沿父指针逐跳还原，只走目标装备自己的链，不需要从头重放流水。

2. ``root_ownership`` 是“最外层根装备”的持有人版本表：
   - 每件装备合成时写第一条版本（期初持有人）；
   - 整包过户只向**根装备**追加一条持有人版本，写入量 O(1)，与包内件数无关；
   - 拆出时新成为根的子件追加一条版本，持有人取拆出前持有人（同样 O(1)）；
   - 历史持有人用 ``since_seq <= S`` 的最新版本定位，索引直达。

3. ``pledges`` 是质押单：一件装备同一时刻至多一笔未解除质押（部分唯一索引）。
   质押单绑定 ``eq_id`` 而不是根包，因此装配/拆出后质押自动跟着装备走。

4. ``pledge_counts`` 是**每件装备为根的当前子树内未解除质押数**：
   - 过户前只按根装备主键查一行即可判断整包是否含质押（O(1)），
     不扫包、不遍历质押单；
   - 登记/解押时沿该装备到根的父链各 +1/-1（O(链深)）；
   - 装配/拆出时只有当子树携带质押（delta != 0）才更新祖先链，
     未质押下属件再多也不会产生额外写入；写入量与未质押下属件数无关。
   - 该表可由 ``pledges`` + 当前有效边完整重建，是纯派生状态（崩溃恢复友好）。

子件没有独立的当前持有人字段：它随所在根包换主，历史核对时由根的版本推导。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from .config import db_path

# 新版流水类型。旧账本的 transactions 表 CHECK 只允许前 4 种，启动时自动迁移。
TXN_TYPES = ("SYNTHESIZE", "ASSEMBLE", "DETACH", "TRANSFER", "PLEDGE", "RELEASE")

_TRANSACTIONS_DDL = """
CREATE TABLE IF NOT EXISTS transactions (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,  -- 内部单调序号（同时作为历史版本时点）
    txn_no      TEXT NOT NULL UNIQUE,              -- 业务流水号 TX-00000001 ...
    type        TEXT NOT NULL CHECK (type IN
                    ('SYNTHESIZE','ASSEMBLE','DETACH','TRANSFER','PLEDGE','RELEASE')),
    operator    TEXT NOT NULL,                      -- 请求中的操作地址（入账时核验主体）
    payload     TEXT NOT NULL,                      -- 请求参数 JSON 快照
    result      TEXT,                               -- 关键结果 JSON（根/持有人/链）
    created_at  TEXT NOT NULL
);
"""

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS equipment (
    eq_id           TEXT PRIMARY KEY,          -- 装备号
    name            TEXT NOT NULL,            -- 装备名称
    initial_holder  TEXT NOT NULL,            -- 期初持有人（合成时确定，永不改变）
    created_seq     INTEGER NOT NULL,          -- 合成入账的内部流水序号
    created_txn_no  TEXT NOT NULL,             -- 合成流水号
    created_at      TEXT NOT NULL
);

-- 入账流水：每笔被接受的操作一行；无效请求在事务回滚中，不会落表。
""" + _TRANSACTIONS_DDL + """
-- 版本化装配边：child_eq_id 装入 parent_eq_id（child 是子件，parent 是容器）。
CREATE TABLE IF NOT EXISTS assembly_edges (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    child_eq_id      TEXT NOT NULL REFERENCES equipment(eq_id),
    parent_eq_id     TEXT NOT NULL REFERENCES equipment(eq_id),
    attached_seq     INTEGER NOT NULL,             -- 装入该边的流水 seq
    attached_txn_no  TEXT NOT NULL,
    detached_seq     INTEGER,                      -- 拆出闭边的流水 seq；NULL=当前有效
    detached_txn_no  TEXT,
    created_at       TEXT NOT NULL
);

-- 同一子件在任一时刻至多有一条有效装配边。
CREATE UNIQUE INDEX IF NOT EXISTS ux_edge_active_child
    ON assembly_edges(child_eq_id) WHERE detached_seq IS NULL;

-- 历史时点还原：按子件查某时点有效的边。
CREATE INDEX IF NOT EXISTS ix_edge_child_time
    ON assembly_edges(child_eq_id, attached_seq, detached_seq);

-- 环检测 / 按容器查下属。
CREATE INDEX IF NOT EXISTS ix_edge_parent_time
    ON assembly_edges(parent_eq_id, attached_seq, detached_seq);

-- 根装备持有人版本：每次合成/拆出立新根、每次过户追加版本。
CREATE TABLE IF NOT EXISTS root_ownership (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    root_eq_id   TEXT NOT NULL REFERENCES equipment(eq_id),
    owner        TEXT NOT NULL,                   -- 该版本起的持有人（地址已归一为小写）
    since_seq    INTEGER NOT NULL,                -- 自该流水 seq 起生效（含本笔）
    txn_no       TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    UNIQUE (root_eq_id, since_seq)
);

CREATE INDEX IF NOT EXISTS ix_ownership_root_since
    ON root_ownership(root_eq_id, since_seq DESC, id DESC);

-- 质押单：绑定具体装备（不是根包），因此装配/拆出后质押随装备走。
CREATE TABLE IF NOT EXISTS pledges (
    pledge_no         TEXT PRIMARY KEY,              -- 质押单号 PL-00000007
    eq_id             TEXT NOT NULL REFERENCES equipment(eq_id),
    pledgor           TEXT NOT NULL,                 -- 登记时入账持有人
    pledgee           TEXT NOT NULL,                 -- 单上登记的质权人（唯一可解押人）
    registered_seq    INTEGER NOT NULL,              -- 登记流水 seq
    registered_txn_no TEXT NOT NULL,
    released_seq      INTEGER,                       -- 解押流水 seq；NULL=未解除
    released_txn_no   TEXT,
    released_by       TEXT,                          -- 实际解押操作地址
    created_at        TEXT NOT NULL
);

-- 每件装备同一时刻至多一笔未解除质押。
CREATE UNIQUE INDEX IF NOT EXISTS ux_pledge_active_eq
    ON pledges(eq_id) WHERE released_seq IS NULL;

-- 按装备查质押历史（登记/解押时点）。
CREATE INDEX IF NOT EXISTS ix_pledge_eq_time
    ON pledges(eq_id, registered_seq, released_seq);

-- 按质权人 / 状态检索。
CREATE INDEX IF NOT EXISTS ix_pledge_pledgee
    ON pledges(pledgee, released_seq);

-- 当前子树内未解除质押数（按装备节点聚合）。
-- 过户前用主键单行查询即可完成整包质押核查，不需要扫包或遍历质押单。
CREATE TABLE IF NOT EXISTS pledge_counts (
    eq_id                TEXT PRIMARY KEY REFERENCES equipment(eq_id),
    subtree_active_count INTEGER NOT NULL DEFAULT 0
                         CHECK (subtree_active_count >= 0)
);
"""


def connect() -> sqlite3.Connection:
    """打开一个连接。

    使用 autocommit（isolation_level=None），由 service 层显式
    ``BEGIN IMMEDIATE`` 控制事务，保证“校验 + 多表写入”整笔原子。
    """
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _migrate_transactions_for_pledges(conn: sqlite3.Connection) -> None:
    """把旧账本的 transactions 表原地升级，允许 PLEDGE / RELEASE 流水类型。

    旧表 CHECK 约束只允许 4 种类型，SQLite 无法直接修改 CHECK，故按
    “改名旧表 -> 建新表 -> 复制全部历史行 -> 删除旧表”迁移。历史流水
    seq / txn_no / payload 原样保留，AUTOINCREMENT 序号也会在复制后推进到最大值。
    迁移只执行一次（检测到新 CHECK 即跳过），幂等且兼容全新库。
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='transactions'"
    ).fetchone()
    if row is None:
        return
    ddl = (row["sql"] or "").upper()
    if "PLEDGE" in ddl and "RELEASE" in ddl:
        return

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("ALTER TABLE transactions RENAME TO transactions_legacy")
        conn.execute(_TRANSACTIONS_DDL)
        conn.execute(
            """INSERT INTO transactions(seq, txn_no, type, operator, payload, result, created_at)
               SELECT seq, txn_no, type, operator, payload, result, created_at
               FROM transactions_legacy"""
        )
        conn.execute("DROP TABLE transactions_legacy")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _seed_pledge_counts(conn: sqlite3.Connection) -> None:
    """为旧账本中已存在的装备补齐计数行（新库/已升级库均为幂等）。"""
    conn.execute(
        "INSERT OR IGNORE INTO pledge_counts(eq_id, subtree_active_count) "
        "SELECT eq_id, 0 FROM equipment"
    )


def init_db() -> None:
    """建表并做幂等迁移。应用启动与测试均调用。"""
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        _migrate_transactions_for_pledges(conn)
        _seed_pledge_counts(conn)
    finally:
        conn.close()


def describe_schema() -> dict[str, Any]:
    """调试辅助：返回关键表名与流水类型约束（供测试/自检使用）。"""
    conn = connect()
    try:
        tables = [
            r["name"]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall()
        ]
        return {"tables": tables, "txn_types": list(TXN_TYPES)}
    finally:
        conn.close()
