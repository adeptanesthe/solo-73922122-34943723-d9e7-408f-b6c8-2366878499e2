# 质押功能交付说明

## 1. 本次改动

### 数据模型（`app/db.py`）
- 新增 `pledges` 表：`pledge_no`（主键 `PL-<seq>`）、`eq_id`（**绑定装备，不绑根包**）、
  `pledgor`、`pledgee`、`registered_seq/txn_no`、`released_seq/txn_no/released_by`。
  部分唯一索引 `ux_pledge_active_eq ON pledges(eq_id) WHERE released_seq IS NULL`
  保证每件装备至多一笔未解除质押。
- 新增 `pledge_counts` 表：每件装备一行 `subtree_active_count`，表示**以它为根的当前子树内**
  未解除质押数。它是派生状态，供过户 O(1) 核查。
- `transactions.type` 的 CHECK 扩展为 6 种（新增 `PLEDGE`、`RELEASE`）。
  旧库（4 种类型）启动时由 `_migrate_transactions_for_pledges()` 原地迁移：
  改名旧表 → 建新表 → 复制全部历史行 → 删旧表；历史 seq/txn_no/payload 原样保留。
- 旧库已有装备在启动时补齐 `pledge_counts` 行（`INSERT OR IGNORE`，幂等）。

### 领域逻辑（`app/service.py`）
- `pledge()`：校验装备存在 → 操作地址 == 登记时点持有人 → 无未解除质押 →
  写 `pledges` 一行 + 沿该装备祖先链 `subtree_active_count +1` → 记 `PLEDGE` 流水。
- `release()`：只有单上 `pledgee` 能解押（`NOT_PLEDGEE` 403）；重复解押 409；
  写 `released_*` + 沿祖先链 -1 → 记 `RELEASE` 流水。
- `transfer()`：增加 `PACKAGE_PLEDGED(409)` 闸门——按根装备主键**单行**读
  `pledge_counts`，`> 0` 即整笔退回（ROLLBACK，流水/归属/边/计数全部原样）。
- `attach()` / `detach()`：装拆照常，不因质押阻断；只在子树带质押时沿祖先链维护计数，
  `delta == 0` 时**零计数写入**。

### API（`app/main.py`、`app/schemas.py`）
- `POST /api/pledge` → 201，返回 `pledge_no`。
- `POST /api/pledge/release` → 200。
- `GET /api/pledges?status=`、`GET /api/pledges/{pledge_no}`。
- `GET /api/equipment/{eq_id}` 增加 `pledge`、`package_active_pledges`、`package_pledged`。
- `GET /health` 计数增加 `pledges`、`active_pledges`。

### 演示与文档
- `scripts/demo.py`：新增质押故事（89 项断言，原 51 项 + 38 项）。
- `demo/requests.http`：新增第 24–40 段质押请求。
- `README.md`：需求对照、质押模型、API、实测结果、余项均已更新。

## 2. 关键不变量与满足方式

| 要求 | 实现 | 复杂度 |
| --- | --- | --- |
| 提交装备号+操作地址+质权人得单号 | `POST /api/pledge` | O(链深) 校验+写入 |
| 操作地址须为登记时点持有人 | `current_owner(current_root(eq))` 比对 | O(链深) |
| 每件仅一笔未解除质押 | 部分唯一索引 + 业务校验 | O(1) 索引 |
| 装拆照常，质押跟装备走 | 单绑 `eq_id`；装拆仅维护计数 | O(链深) 或 0 |
| 整包任一在押件 -> 过户退回、原账照旧 | 根 `subtree_active_count > 0` 即抛错回滚 | **O(1) 单行主键点查** |
| 过户查质押不扫包/不遍历全账 | 只读 `pledge_counts` 一行，不读 `pledges` | 见测试 |
| 装拆写入量不随未质押下属件数增长 | 未质押子树 `delta=0`，零计数写入 | 常数 |
| 只有单上质权人能解押 | `operator == pledgee`；重复解押 409 | O(1) |
| 重启后仍按原单办理 | SQLite 持久化 pledges + counts | — |

## 3. 实测结果（真实执行）

- **单测：`30 passed`**（`pytest tests/ -q`，约 7s）。原 13 项 + 新增 `tests/test_pledge.py` 17 项，
  覆盖：登记/单号/出质人质权人、持有人核验、唯一在押、随装随拆、装拆不阻断、
  最外层与子件在押均拒过户、失败后计数不变、解押权限与重复解押、
  未质押子树写入量常数、携带质押只更新祖先链、过户核查仅 1 次主键点查且不读 `pledges`、
  `EXPLAIN QUERY PLAN` 走主键索引无 `SCAN`、重启持久化、旧库原地迁移。
- **随机不变量校验**：600 次随机 attach/detach/pledge/release（168/155/96/92 次成功），
  每步后 `pledge_counts` 与“按 pledges + 当前父链重算”逐件一致。
- **真实 uvicorn + HTTP 端到端：`DEMO RESULT: PASS —— 全部 89 项断言通过`**（全新库，起始计数全 0）。
  - 质押件换包后两包过户结果：同一拆出后 `P-ARMOR`（不含在押）**200 成功**，
    `P-CORE`（含在押 GEM）**409 PACKAGE_PLEDGED**。
  - 非质权人 Bob 解押 **403 NOT_PLEDGEE**；质权人 Carol 解押 **200**；解押后 `P-CORE` 过户 **200**。
- **独立进程重启**：停掉 uvicorn 后用同一 SQLite 文件起新进程，`/health` 见
  8 装备 / 21 流水 / 5 边 / 14 归属版本 / 1 质押单 / 0 在押；
  `GET /api/pledges` 返回该单（RELEASED、解押人 Carol、当前根 CORE）；流水类型
  `... DETACH / PLEDGE / RELEASE / TRANSFER` 完整可查。
- **静态检查**：`python -m compileall app scripts tests` 通过；`docker-compose.yml` YAML 解析通过；
  `/openapi.json` 含全部新路由，`PledgeIn`/`ReleaseIn` 必填字段正确。

## 4. 余项与边界

1. **Docker Compose 未在本环境实跑**（沙箱无 docker 二进制）；已校验 compose YAML、Dockerfile
   与本地运行同一入口/依赖；有 Docker 的机器按 README 4.1 执行即可。
2. `pledge_counts` 为派生状态，正常 API 全程事务内原子维护；若外部直接改库导致漂移，
   可按 README 第 8 节公式重建（本次未内置重建脚本，正常操作不需要）。
3. 质押不支持部分解押/转让质权人：一笔单一套装备整体解除；如需扩展可加版本表。
4. 地址核验仍是应用层同一性核验（== 登记时点持有人 / == 单上质权人），不含链上签名。
5. 单机 SQLite 单写者语义不变；高并发多实例需迁移 Postgres。
