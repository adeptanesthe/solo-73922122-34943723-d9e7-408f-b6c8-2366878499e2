"""质押（pledge）功能自测：规则、质押随装备走、整包过户拦截、写入量、重启与迁移。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import service
from app.main import create_app

ALICE = "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
BOB = "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
CAROL = "0xcccccccccccccccccccccccccccccccccccccccc"
DEAD = "0xdddddddddddddddddddddddddddddddddddddddd"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("NFT_DB_PATH", str(tmp_path / "nft-pledge.db"))
    app = create_app()
    with TestClient(app) as c:
        yield c


# ---------------------------------------------------------------- 辅助

def synth(client, eq_id, holder=ALICE, operator=None):
    return client.post("/api/equipment/synthesize", json={
        "eq_id": eq_id, "name": f"装备-{eq_id}",
        "initial_holder": holder,
        "operator": operator if operator is not None else holder,
    })


def attach(client, child, parent, operator=ALICE):
    return client.post("/api/assembly/attach", json={
        "child_eq_id": child, "parent_eq_id": parent, "operator": operator})


def detach(client, eq_id, operator):
    return client.post("/api/assembly/detach", json={"eq_id": eq_id, "operator": operator})


def transfer(client, root, operator, to):
    return client.post("/api/transfer", json={
        "root_eq_id": root, "operator": operator, "to_address": to})


def pledge(client, eq_id, operator, pledgee):
    return client.post("/api/pledge", json={
        "eq_id": eq_id, "operator": operator, "pledgee": pledgee})


def release(client, pledge_no, operator):
    return client.post("/api/pledge/release", json={
        "pledge_no": pledge_no, "operator": operator})


def err(resp) -> str:
    return resp.json()["error"]["code"]


# ---------------------------------------------------------------- 基本登记

def test_pledge_registration_returns_no_and_records_holder(client):
    synth(client, "EQ-A", ALICE)
    r = pledge(client, "EQ-A", ALICE, CAROL)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["pledge_no"].startswith("PL-")
    assert body["type"] == "PLEDGE"
    assert body["result"]["status"] == "ACTIVE"
    assert body["result"]["pledgor"] == ALICE
    assert body["result"]["pledgee"] == CAROL
    assert body["result"]["current_holder"] == ALICE

    # 可凭单号查询
    q = client.get(f"/api/pledges/{body['pledge_no']}").json()["pledge"]
    assert q["eq_id"] == "EQ-A" and q["pledgee"] == CAROL and q["status"] == "ACTIVE"

    # 流水也记录了 PLEDGE
    txn = client.get(f"/api/transactions/{body['txn_no']}").json()["transaction"]
    assert txn["type"] == "PLEDGE"
    assert txn["payload"]["eq_id"] == "EQ-A"

    # 装备当前状态带质押信息
    cur = client.get("/api/equipment/EQ-A").json()
    assert cur["pledge"]["pledge_no"] == body["pledge_no"]
    assert cur["package_pledged"] is True


def test_operator_must_be_holder_at_booking_time(client):
    synth(client, "EQ-A", ALICE)
    r = pledge(client, "EQ-A", BOB, CAROL)
    assert r.status_code == 403 and err(r) == "OPERATOR_NOT_HOLDER"
    # 未落任何流水（合成 1 笔 + 失败 0 笔）
    assert client.get("/api/transactions?limit=10").json()["total"] == 1
    assert client.get("/api/pledges").json()["total"] == 0


def test_operator_must_be_current_holder_after_transfer(client):
    synth(client, "EQ-A", ALICE)
    assert transfer(client, "EQ-A", ALICE, BOB).status_code == 200
    # Alice 已不是持有人，不能再质押
    r = pledge(client, "EQ-A", ALICE, CAROL)
    assert r.status_code == 403 and err(r) == "OPERATOR_NOT_HOLDER"
    # Bob 可以
    r = pledge(client, "EQ-A", BOB, CAROL)
    assert r.status_code == 201, r.text
    assert r.json()["result"]["pledgor"] == BOB


def test_only_one_active_pledge_per_equipment(client):
    synth(client, "EQ-A", ALICE)
    p1 = pledge(client, "EQ-A", ALICE, CAROL)
    assert p1.status_code == 201
    p2 = pledge(client, "EQ-A", ALICE, BOB)
    assert p2.status_code == 409 and err(p2) == "PLEDGE_EXISTS"
    assert p2.json()["error"]["details"]["active_pledge_no"] == p1.json()["pledge_no"]
    # 非持有人先撞核验错误（不泄露质押存在性），再由持有人得到重复质押 409
    p3 = pledge(client, "EQ-A", BOB, BOB)
    assert p3.status_code == 403 and err(p3) == "OPERATOR_NOT_HOLDER"
    # 解押后可再次质押
    assert release(client, p1.json()["pledge_no"], CAROL).status_code == 200
    assert pledge(client, "EQ-A", ALICE, CAROL).status_code == 201


# ---------------------------------------------------------------- 质押随装备走

def test_pledge_follows_equipment_through_attach(client):
    """子件先质押，再装入别人的包：质押仍挂在该装备上。"""
    synth(client, "ROOT", ALICE)
    synth(client, "CHILD", ALICE)
    p = pledge(client, "CHILD", ALICE, CAROL).json()
    assert attach(client, "CHILD", "ROOT", ALICE).status_code == 200

    q = client.get(f"/api/pledges/{p['pledge_no']}").json()["pledge"]
    assert q["eq_id"] == "CHILD"
    assert q["current_root_eq_id"] == "ROOT"   # 现在随包位于 ROOT 内
    assert q["status"] == "ACTIVE"

    # 整包（因含有在押子件）不能过户
    r = transfer(client, "ROOT", ALICE, BOB)
    assert r.status_code == 409 and err(r) == "PACKAGE_PLEDGED"


def test_pledge_follows_equipment_through_detach_and_old_package_clears(client):
    """整包过户后再拆出在押子件：质押随子件走，旧包恢复可过户。"""
    for eq in ("ARMOR", "CORE", "GEM"):
        synth(client, eq, ALICE)
    assert attach(client, "CORE", "ARMOR", ALICE).status_code == 200
    assert attach(client, "GEM", "CORE", ALICE).status_code == 200

    # GEM（深层子件）质押给 Carol
    p = pledge(client, "GEM", ALICE, CAROL).json()
    assert p["result"]["current_root_eq_id"] == "ARMOR"

    # 整包包含 GEM，过户被拒
    r = transfer(client, "ARMOR", ALICE, BOB)
    assert r.status_code == 409 and err(r) == "PACKAGE_PLEDGED"

    # 拆出 CORE（含 GEM）照常办理；质押跟着 CORE 子树
    d = detach(client, "CORE", ALICE)
    assert d.status_code == 200, d.text
    q = client.get(f"/api/pledges/{p['pledge_no']}").json()["pledge"]
    assert q["current_root_eq_id"] == "CORE"

    # 旧包 ARMOR 已不含在押件，可以过户
    r = transfer(client, "ARMOR", ALICE, BOB)
    assert r.status_code == 200, r.text

    # CORE 包仍含 GEM 在押，过户仍被拒
    r = transfer(client, "CORE", ALICE, BOB)
    assert r.status_code == 409 and err(r) == "PACKAGE_PLEDGED"


def test_attach_and_detach_are_not_blocked_by_pledge(client):
    """装拆照常办理：质押只阻止过户，不阻止装配/拆出。"""
    synth(client, "R", ALICE)
    synth(client, "A", ALICE)
    synth(client, "B", ALICE)
    assert attach(client, "A", "R", ALICE).status_code == 200
    assert pledge(client, "A", ALICE, CAROL).status_code == 201
    # A 被质押后仍可再装入子件 B
    assert attach(client, "B", "A", ALICE).status_code == 200
    # 也可拆出
    assert detach(client, "B", ALICE).status_code == 200


# ---------------------------------------------------------------- 过户拦截 + 原账照旧

def test_transfer_rejected_when_outermost_itself_pledged_and_ledger_intact(client):
    synth(client, "ARMOR", ALICE)
    synth(client, "CORE", ALICE)
    assert attach(client, "CORE", "ARMOR", ALICE).status_code == 200
    p = pledge(client, "ARMOR", ALICE, CAROL).json()

    before = client.get("/health").json()["counts"]
    r = transfer(client, "ARMOR", ALICE, BOB)
    after = client.get("/health").json()["counts"]

    assert r.status_code == 409 and err(r) == "PACKAGE_PLEDGED"
    assert r.json()["error"]["details"]["active_pledges"] == 1
    assert after == before  # 流水、归属版本、边、质押计数全部原样
    assert client.get("/api/equipment/ARMOR").json()["current_holder"] == ALICE
    # 质押单仍在
    assert client.get(f"/api/pledges/{p['pledge_no']}").json()["pledge"]["status"] == "ACTIVE"


def test_transfer_after_release_succeeds(client):
    synth(client, "ARMOR", ALICE)
    synth(client, "CORE", ALICE)
    assert attach(client, "CORE", "ARMOR", ALICE).status_code == 200
    p = pledge(client, "CORE", ALICE, CAROL).json()

    assert transfer(client, "ARMOR", ALICE, BOB).status_code == 409
    assert release(client, p["pledge_no"], CAROL).status_code == 200
    r = transfer(client, "ARMOR", ALICE, BOB)
    assert r.status_code == 200, r.text
    assert r.json()["result"]["holder"] == BOB


# ---------------------------------------------------------------- 解押权限

def test_only_registered_pledgee_can_release(client):
    synth(client, "EQ-A", ALICE)
    p = pledge(client, "EQ-A", ALICE, CAROL).json()

    for who in (ALICE, BOB, DEAD):
        r = release(client, p["pledge_no"], who)
        assert r.status_code == 403 and err(r) == "NOT_PLEDGEE"
    # 失败尝试不改状态、不落流水
    assert client.get(f"/api/pledges/{p['pledge_no']}").json()["pledge"]["status"] == "ACTIVE"
    total_before = client.get("/api/transactions?limit=10").json()["total"]
    assert total_before == 2  # synth + pledge

    # 质权人本人可解押
    r = release(client, p["pledge_no"], CAROL)
    assert r.status_code == 200, r.text
    assert r.json()["result"]["status"] == "RELEASED"
    assert r.json()["result"]["released_by"] == CAROL

    # 重复解押被拒
    r = release(client, p["pledge_no"], CAROL)
    assert r.status_code == 409 and err(r) == "PLEDGE_ALREADY_RELEASED"

    # 未知单号 404
    r = release(client, "PL-99999999", CAROL)
    assert r.status_code == 404 and err(r) == "PLEDGE_NOT_FOUND"


def test_release_works_after_holder_changed(client):
    """持有人变更不影响解押权限：只认单上登记的质权人。"""
    synth(client, "EQ-A", ALICE)
    p = pledge(client, "EQ-A", ALICE, CAROL).json()
    assert release(client, p["pledge_no"], CAROL).status_code == 200
    assert transfer(client, "EQ-A", ALICE, BOB).status_code == 200

    # 反向：质押后再过户被拒，但质权人仍可解押，然后新持有人过户
    synth(client, "EQ-B", ALICE)
    assert transfer(client, "EQ-B", ALICE, BOB).status_code == 200
    p2 = pledge(client, "EQ-B", BOB, CAROL).json()
    assert release(client, p2["pledge_no"], CAROL).status_code == 200
    assert transfer(client, "EQ-B", BOB, ALICE).status_code == 200


# ---------------------------------------------------------------- 写入量 / 性能约束

class StatementCounter:
    """把 service.connect 包一层，记录发往 SQLite 的全部语句。"""

    def __init__(self, monkeypatch):
        self.statements: list[str] = []
        real_connect = service.connect

        def traced_connect():
            conn = real_connect()
            conn.set_trace_callback(lambda sql: self.statements.append(" ".join(sql.split())))
            return conn

        monkeypatch.setattr(service, "connect", traced_connect)

    def reset(self) -> None:
        self.statements.clear()

    def count(self, predicate) -> int:
        return sum(1 for s in self.statements if predicate(s.upper()))


def _build_package(client, n_children: int) -> None:
    synth(client, "ROOT", ALICE)
    synth(client, "SPINE", ALICE)
    assert attach(client, "SPINE", "ROOT", ALICE).status_code == 200
    prev = "SPINE"
    for i in range(n_children):
        eq = f"L{i}"
        synth(client, eq, ALICE)
        assert attach(client, eq, prev, ALICE).status_code == 200
        prev = eq


def test_attach_write_volume_constant_for_unpledged_subtree(client, monkeypatch):
    counter = StatementCounter(monkeypatch)
    _build_package(client, 5)
    # 另备一个含 40 件未质押下属的包，以及一个单件包
    _build_package_small = None
    synth(client, "BIG", ALICE)
    synth(client, "HOST", ALICE)
    prev = "BIG"
    for i in range(40):
        eq = f"B{i}"
        synth(client, eq, ALICE)
        assert attach(client, eq, prev, ALICE).status_code == 200
        prev = eq
    synth(client, "SINGLE", ALICE)

    counter.reset()
    assert attach(client, "SINGLE", "HOST", ALICE).status_code == 200
    single_writes = counter.count(lambda s: s.startswith(("INSERT", "UPDATE", "DELETE")))

    counter.reset()
    assert attach(client, "BIG", "HOST", ALICE).status_code == 200
    big_writes = counter.count(lambda s: s.startswith(("INSERT", "UPDATE", "DELETE")))

    # 40 件未质押下属的包 vs 单件：装拆新增写入量相同
    assert single_writes == big_writes
    # 且没有任何 pledge_counts 更新（未质押子树 delta=0）
    counter.reset()
    synth(client, "S2", ALICE)
    assert attach(client, "S2", "HOST", ALICE).status_code == 200
    assert counter.count(lambda s: "PLEDGE_COUNTS" in s and s.startswith("UPDATE")) == 0


def test_pledged_attach_updates_only_ancestor_chain_not_descendants(client, monkeypatch):
    """含质押的子树装入时，只沿祖先链更新计数，不触碰下属件。"""
    counter = StatementCounter(monkeypatch)
    synth(client, "PKG", ALICE)
    synth(client, "DEEP", ALICE)
    assert attach(client, "DEEP", "PKG", ALICE).status_code == 200
    for i in range(30):
        synth(client, f"U{i}", ALICE)
        assert attach(client, f"U{i}", "PKG", ALICE).status_code == 200
    assert pledge(client, "DEEP", ALICE, CAROL).status_code == 201

    synth(client, "HOST2", ALICE)
    counter.reset()
    assert attach(client, "PKG", "HOST2", ALICE).status_code == 200
    # 仅 HOST2 这一个新祖先节点被 +1；PKG 自身的计数在质押登记时已是 1，
    # 不需要再改，更不会触碰 PKG 下 30 个下属件。
    updates = counter.count(lambda s: s.startswith("UPDATE") and "PLEDGE_COUNTS" in s)
    assert updates == 1


def test_transfer_pledge_check_is_single_indexed_lookup(client, monkeypatch):
    """过户核查质押只按根装备主键读一行 pledge_counts，不扫包、不遍历质押单。"""
    _build_package(client, 20)
    p = pledge(client, "L10", ALICE, CAROL).json()
    counter = StatementCounter(monkeypatch)

    counter.reset()
    r = transfer(client, "ROOT", ALICE, BOB)
    assert r.status_code == 409 and err(r) == "PACKAGE_PLEDGED"

    # 拒绝路径的质押核查：一次 pledge_counts 主键查询，且完全不读 pledges 表
    count_lookups = [
        s for s in counter.statements
        if "FROM PLEDGE_COUNTS" in s.upper()
    ]
    assert len(count_lookups) == 1
    assert "WHERE EQ_ID = 'ROOT'" in count_lookups[0].upper()
    assert counter.count(lambda s: "FROM PLEDGES" in s) == 0
    # 唯一的 assembly_edges 访问是最外层判定（按 eq_id 点查当前父边），
    # 没有任何“按 parent 扫全部子件/整包成员”的无界查询。
    edge_queries = [s for s in counter.statements if "FROM ASSEMBLY_EDGES" in s.upper()]
    assert len(edge_queries) == 1
    assert edge_queries[0].upper().startswith("SELECT")
    assert "WHERE CHILD_EQ_ID = 'ROOT'" in edge_queries[0].upper()
    assert "PARENT_EQ_ID = ?" not in edge_queries[0].upper()


def test_query_plan_uses_primary_key_for_pledge_count(client):
    conn = sqlite3.connect(str(Path(service.db_path())), isolation_level=None)
    try:
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT subtree_active_count FROM pledge_counts WHERE eq_id = ?",
            ("ROOT",),
        ).fetchall()
    finally:
        conn.close()
    detail = " ".join(str(row[3]) for row in plan).upper()
    # eq_id 是 pledge_counts 的 TEXT 主键，非 INTEGER 主键，故走主键唯一索引；
    # 关键是“按主键索引点查”，不是全表扫描。
    assert "USING" in detail and "INDEX" in detail
    assert "SCAN" not in detail


# ---------------------------------------------------------------- 重启持久化

def test_pledge_survives_restart(tmp_path, monkeypatch):
    db_file = tmp_path / "nft-pledge-restart.db"
    monkeypatch.setenv("NFT_DB_PATH", str(db_file))

    with TestClient(create_app()) as c1:
        synth(c1, "ROOT", ALICE)
        synth(c1, "CORE", ALICE)
        assert attach(c1, "CORE", "ROOT", ALICE).status_code == 200
        p = pledge(c1, "CORE", ALICE, CAROL).json()
        pledge_no = p["pledge_no"]
        assert transfer(c1, "ROOT", ALICE, BOB).status_code == 409

    # 全新应用实例打开同一 SQLite 文件
    with TestClient(create_app()) as c2:
        q = c2.get(f"/api/pledges/{pledge_no}").json()["pledge"]
        assert q["status"] == "ACTIVE"
        assert q["eq_id"] == "CORE"
        assert q["current_root_eq_id"] == "ROOT"
        # 重启后仍拒绝过户
        assert transfer(c2, "ROOT", ALICE, BOB).status_code == 409
        # 重启后质权人仍可解押，解押后可过户
        assert release(c2, pledge_no, CAROL).status_code == 200
        assert transfer(c2, "ROOT", ALICE, BOB).status_code == 200
        # 历史流水类型可查
        txn = c2.get(f"/api/transactions/{q['registered_txn_no']}").json()["transaction"]
        assert txn["type"] == "PLEDGE"


# ---------------------------------------------------------------- 旧库迁移

OLD_SCHEMA = """
CREATE TABLE equipment (
    eq_id TEXT PRIMARY KEY, name TEXT NOT NULL, initial_holder TEXT NOT NULL,
    created_seq INTEGER NOT NULL, created_txn_no TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE transactions (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, txn_no TEXT NOT NULL UNIQUE,
    type TEXT NOT NULL CHECK (type IN ('SYNTHESIZE','ASSEMBLE','DETACH','TRANSFER')),
    operator TEXT NOT NULL, payload TEXT NOT NULL, result TEXT, created_at TEXT NOT NULL);
CREATE TABLE assembly_edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    child_eq_id TEXT NOT NULL REFERENCES equipment(eq_id),
    parent_eq_id TEXT NOT NULL REFERENCES equipment(eq_id),
    attached_seq INTEGER NOT NULL, attached_txn_no TEXT NOT NULL,
    detached_seq INTEGER, detached_txn_no TEXT, created_at TEXT NOT NULL);
CREATE TABLE root_ownership (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    root_eq_id TEXT NOT NULL REFERENCES equipment(eq_id), owner TEXT NOT NULL,
    since_seq INTEGER NOT NULL, txn_no TEXT NOT NULL, created_at TEXT NOT NULL,
    UNIQUE (root_eq_id, since_seq));
"""


def test_old_ledger_migrates_and_keeps_history(tmp_path, monkeypatch):
    db_file = tmp_path / "legacy.db"
    monkeypatch.setenv("NFT_DB_PATH", str(db_file))
    conn = sqlite3.connect(str(db_file), isolation_level=None)
    conn.executescript(OLD_SCHEMA)
    now = "2026-01-01T00:00:00Z"
    conn.execute("INSERT INTO equipment VALUES ('OLD', '旧装备', ?, 1, 'TX-00000001', ?)", (ALICE, now))
    conn.execute(
        "INSERT INTO transactions(seq, txn_no, type, operator, payload, created_at) "
        "VALUES (1, 'TX-00000001', 'SYNTHESIZE', ?, '{\"eq_id\":\"OLD\"}', ?)",
        (ALICE, now),
    )
    conn.execute(
        "INSERT INTO root_ownership(root_eq_id, owner, since_seq, txn_no, created_at) "
        "VALUES ('OLD', ?, 1, 'TX-00000001', ?)", (ALICE, now),
    )
    conn.close()

    with TestClient(create_app()) as c:
        # 旧流水仍在
        assert c.get("/api/transactions/TX-00000001").json()["transaction"]["type"] == "SYNTHESIZE"
        assert c.get("/api/equipment/OLD").json()["current_holder"] == ALICE
        # 迁移后可正常质押/解押与继续编号
        p = pledge(c, "OLD", ALICE, CAROL)
        assert p.status_code == 201, p.text
        assert p.json()["txn_no"] == "TX-00000002"
        assert p.json()["pledge_no"] == "PL-00000002"
        assert release(c, p.json()["pledge_no"], CAROL).status_code == 200
        assert c.get("/api/transactions?limit=1").json()["total"] == 3
