# 组合 NFT 整包交割账本（FastAPI + SQLite 离线 API）

> 场景：组合 NFT 整包转手后，交割员要凭**装备号 + 流水号**核对其中某一件装备
> **在该笔入账之后属于谁、装配链是什么样**。
> 本项目用 FastAPI 提供离线 API，SQLite 持久化合成装备的期初持有人与全部入账流水，
> 并保证：装配不成环、只有最外层能过户、子件随包换主、拆出件及其下属归拆出前持有人、
> 操作地址按入账时点持有人核验（无效请求整笔退回）、重启后旧账可查、
> **整包过户写入量与包内件数无关、查旧账无须从头重放**。
>
> 另支持**装备质押**：持有人（操作地址须为入账时点持有人）可把任意层级的装备质押给质权人并取得
> **质押单号**；每件装备至多一笔未解除质押；装配/拆出后质押**跟着装备走**；
> 整包过户时只要最外层或任一子件仍在质押即整笔退回、原账照旧；只有单上登记的质权人能凭单号解押；
> **过户查质押只按根装备单行主键查一次，不逐件扫包、不遍历全账质押单**；
> **装拆新增写入量不随未质押下属件数增长**；重启后仍按原单办理。

---

## 1. 需求 → 实现对照

| 需求 | 实现位置 | 说明 |
| --- | --- | --- |
| FastAPI 离线 API | `app/main.py` | 运行期不访问任何外部服务；自带 `/docs` Swagger |
| SQLite 保存期初持有人 + 入账流水 | `app/db.py`、`equipment.initial_holder`、`transactions` | 每件装备的期初持有人永久保留；每笔被接受的操作一条流水 |
| 最外层可装进同一持有人的其他装备 | `POST /api/assembly/attach`（`app/service.py:attach`） | 子件必须当前无根父边；双方根包持有人必须相同 |
| 装配不能成环 | `attach` 中的父链回溯 + `CYCLE_DETECTED(400)` | 新增边 `child→parent` 前，沿 parent 父链若能走到 child 即拒绝 |
| 只有最外层能过户，子件随包换主 | `POST /api/transfer` | 根装备存在有效父边即 `NOT_OUTERMOST(409)`；归属只挂在根上 |
| 拆出一件，它和下属归拆出前持有人 | `POST /api/assembly/detach` | 闭当前边 + 为新根写一条 `since=本笔` 的归属版本，持有人取拆出前持有人；下属边不动，整棵子树随独立 |
| 按入账时持有人核验操作地址，无效整笔退回 | 四个写接口 + `writing_conn()` | 每个请求一个 `BEGIN IMMEDIATE` 事务；任何校验失败抛 `DomainError` → ROLLBACK，流水/边/归属版本均不落库 |
| 凭装备号 + 流水号查该笔入账后的装配链与持有人 | `GET /api/query/chain`（`chain_at`/`package_at`） | 版本化边区间 + 根归属版本时点查询，返回根→目标链、每节点持有人、整包成员 |
| 重启后也能查 | SQLite 文件 + Docker 命名卷 `nft-ledger-data:/data` | 测试 `test_persistence_survives_restart` 与独立进程重启验证均通过 |
| 整包过户写入量与件数无关 | `transfer` 只 `INSERT` 一条 `root_ownership` + 一条流水 | 不遍历、不更新任何子件；测试断言过户前后 `assembly_edges` 行数不变、归属版本仅 +1 |
| 查旧账无须从头重放 | 版本化边（`attached_seq/detached_seq`）+ 归属版本表 + 索引 | 历史还原只沿目标装备自己的父链逐跳做索引查询；`EXPLAIN QUERY PLAN` 确认走索引 |
| 质押登记：装备号 + 操作地址 + 质权人 → 质押单号 | `POST /api/pledge`（`service.pledge`）、`pledges` 表 | 装备可位于整包任意层级；操作地址须为登记时点持有人；单号 `PL-<登记 seq>` |
| 每件装备至多一笔未解除质押 | 部分唯一索引 `ux_pledge_active_eq` + `PLEDGE_EXISTS(409)` | 数据库层与业务层双重保证 |
| 装配/拆出照常办理，质押跟着装备走 | `attach`/`detach` + `pledges.eq_id` 绑定装备而非根包 | 装拆不阻断；单号始终指向该装备，根包由当前父链动态推导 |
| 整包过户：最外层或任一子件在押即退回、原账照旧 | `transfer` 中的 `PACKAGE_PLEDGED(409)` | 抛错 → ROLLBACK，流水/归属/边/计数全部不变 |
| 过户核查质押不得逐件扫包或遍历全账质押单 | `pledge_counts` 每节点子树在押数，按根装备主键单行查询 | O(1)：一次主键点查；不读 `pledges`、不做无界成员查询（测试用 SQL 追踪断言） |
| 装拆新增写入量不随未质押下属件数增长 | `_adjust_ancestor_counts`：`delta==0` 直接返回 | 未质押子树 delta=0 → 计数零写入；携带质押时只沿祖先链更新 O(链深) |
| 只有单上登记的质权人能凭单号解押 | `POST /api/pledge/release` + `NOT_PLEDGEE(403)` | 与当前持有人无关；重复解押 `PLEDGE_ALREADY_RELEASED(409)` |
| 重启后仍按原单办理 | `pledges` 持久化 + `pledge_counts` 持久化；旧库自动迁移 | 测试 `test_pledge_survives_restart`；旧 4 类型 CHECK 的库启动时原地升级 |
| Docker Compose 启动 + 演示请求 | `Dockerfile`、`docker-compose.yml`、`demo.sh`、`scripts/demo.py`、`demo/requests.http` | 一条 `docker compose up --build` 起服务，`bash demo.sh` 跑完整故事并自动断言 |

---

## 2. 领域模型与核心语义

### 2.1 三张核心账本表

- **`equipment`**：装备号 `eq_id`（主键）、名称、**`initial_holder` 期初持有人**、合成流水。
- **`transactions`**：入账流水。内部单调 `seq`（同时作为历史时点）、业务流水号 `txn_no = TX-00000001…`、
  类型 `SYNTHESIZE / ASSEMBLE / DETACH / TRANSFER`、`operator` 操作地址、`payload` 请求快照、`result` 结果。
- **`assembly_edges`**：版本化装配边 `child_eq_id → parent_eq_id`。
  - 装入：插入 `attached_seq = 本笔 seq`、`detached_seq IS NULL` 的边；
  - 拆出：把该子件当前有效边的 `detached_seq` 闭为本笔 seq（**不删历史**）；
  - 部分唯一索引 `ux_edge_active_child` 保证同一子件至多一条有效边。
- **`root_ownership`**：**最外层根装备**的持有人版本 `(root_eq_id, owner, since_seq, txn_no)`。
  - 合成：每件装备出生即根，写第 1 版（期初持有人）；
  - 过户：只给当前根追加一版（O(1)）；
  - 拆出：新根（被拆子件）追加一版，owner = 拆出前持有人（O(1)）。

子件**没有**独立持有人字段：它属于所在根包，历史时点的持有人由“当时的根 + 根归属版本”推导。

### 2.2 质押模型（pledges + pledge_counts）

- **`pledges`**：一笔质押一行。`pledge_no`（主键，`PL-<登记 seq>`）、`eq_id`（**绑定装备，不绑根包**）、
  `pledgor`（登记时持有人）、`pledgee`（质权人，唯一可解押人）、`registered_seq/txn_no`、
  `released_seq/txn_no/released_by`（未解除时均为 NULL）。
  部分唯一索引保证同一装备至多一笔 `released_seq IS NULL` 的单。
- **`pledge_counts`**：每件装备一行 `subtree_active_count` = 以它为根的**当前子树**内未解除质押数。
  - 登记：装备及其当前所有祖先 +1；解押：-1。只沿父链，O(链深)。
  - 装配：`child` 子树并入 `parent` 包，把 `child` 的计数加到 `parent` 及其祖先；
    拆出：反向减去。`delta == 0`（子树无质押）时**一条计数写入都不发生**。
  - 过户前：按根装备 `eq_id` 主键点查一行，`> 0` 即整包含在押件 → 退回。
    无需枚举包成员，也无需查 `pledges` 全表。
  - 该表是**纯派生状态**，可由 `pledges` + 当前有效边完整重建；升级/恢复时按需重建。

“质押跟着装备走”由此自然成立：单绑定 `eq_id` 而非根包，装拆只改父链，
质押单与计数在不被装拆触碰的下属件上保持原样。

### 2.3 历史时点如何还原（不重放）

对流水 `TX-…`（内部 seq = S）之后的状态：

- 某条边在 S 时点有效 ⇔ `attached_seq <= S AND (detached_seq IS NULL OR detached_seq > S)`
  （拆出笔本身之后，被闭的边立即失效）。
- 从目标装备沿“当时有效边”的父指针逐跳到根，即得**装配链**（根 → 目标）。
- 根在 S 时点的持有人 = `root_ownership` 中 `root_eq_id = 根 AND since_seq <= S` 的最新一版。

整条路径是 O(链深) 次索引查询，与流水总量、包内总件数无关。

### 2.4 一笔典型业务时间线（演示数据）

| 流水 | 操作 | 结果 |
| --- | --- | --- |
| TX-00000001~05 | Alice 合成 ARMOR/CORE/GEM/CLOAK，Bob 合成 RING | 各装备期初持有人入账 |
| TX-00000006 | CORE 装入 ARMOR | ARMOR→CORE |
| TX-00000007 | GEM 装入 CORE | ARMOR→CORE→GEM（三层链） |
| TX-00000008 | CLOAK 装入 ARMOR | ARMOR→{CORE→GEM, CLOAK} |
| TX-00000009 | Alice 把 ARMOR 整包过户给 Bob | 仅 ARMOR 加归属版本；CORE/GEM/CLOAK 随包归 Bob |
| TX-00000010 | Bob 拆出 CORE | CORE+GEM 成为独立根包，持有人仍是拆出前的 Bob；ARMOR+CLOAK 仍归 Bob |
| TX-00000011 | Bob 把 CORE 包过户给 Carol | CORE→GEM 归 Carol |

交割员查 `EQ-GEM`：

- `txn_no=TX-00000007` → 链 `ARMOR→CORE→GEM`，持有人 **Alice**
- `txn_no=TX-00000009` → 链不变，持有人 **Bob**
- `txn_no=TX-00000010` → 链 `CORE→GEM`，持有人 **Bob**
- `txn_no=TX-00000011` → 链 `CORE→GEM`，持有人 **Carol**

---

## 3. API 一览

所有写接口均为 JSON；错误统一为：

```json
{ "ok": false, "error": { "code": "OPERATOR_NOT_HOLDER", "message": "…", "details": {} } }
```

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 + 各表计数 |
| POST | `/api/equipment/synthesize` | 合成登记：`{eq_id,name,initial_holder,operator}`（operator 须等于期初持有人） |
| POST | `/api/assembly/attach` | 装配：`{child_eq_id,parent_eq_id,operator}` |
| POST | `/api/assembly/detach` | 拆出：`{eq_id,operator}` |
| POST | `/api/transfer` | 整包过户：`{root_eq_id,operator,to_address}`；整包含在押件时 409 退回 |
| POST | `/api/pledge` | **质押登记**：`{eq_id,operator,pledgee}` → `pledge_no`；operator 须为登记时点持有人 |
| POST | `/api/pledge/release` | **解押**：`{pledge_no,operator}`；operator 须为单上质权人 |
| GET | `/api/pledges?status=&limit=&offset=` | 质押单列表（可按 `ACTIVE`/`RELEASED` 过滤） |
| GET | `/api/pledges/{pledge_no}` | 凭质押单号查详情（含当前根包与持有人） |
| GET | `/api/query/chain?equipment_id=&txn_no=` | **历史装配链与持有人核对** |
| GET | `/api/equipment/{eq_id}` | 装备当前根包/持有人/当前链 + 质押状态 |
| GET | `/api/equipment?limit=&offset=` | 装备台账 |
| GET | `/api/transactions?limit=&offset=` | 流水列表（倒序） |
| GET | `/api/transactions/{txn_no}` | 单笔流水详情 |
| GET | `/docs` | Swagger 交互文档 |

常见错误码：`EQUIPMENT_NOT_FOUND(404)`、`TXN_NOT_FOUND(404)`、`PLEDGE_NOT_FOUND(404)`、
`EQUIPMENT_NOT_YET_BOOKED(409)`、`EQUIPMENT_EXISTS(409)`、`CHILD_NOT_OUTERMOST(409)`、
`NOT_ASSEMBLED(409)`、`NOT_OUTERMOST(409)`、`PLEDGE_EXISTS(409)`、`PLEDGE_ALREADY_RELEASED(409)`、
`PACKAGE_PLEDGED(409)`、`HOLDER_MISMATCH(403)`、`OPERATOR_NOT_HOLDER(403)`、`NOT_PLEDGEE(403)`、
`CYCLE_DETECTED(400)`、`SELF_ASSEMBLY(400)`、`INVALID_ADDRESS/INVALID_REQUEST/INVALID_STATUS(422)`、
`DB_BUSY(503)`。

历史核对响应节选（`GET /api/query/chain?equipment_id=EQ-GEM&txn_no=TX-00000009`）：

```json
{
  "ok": true,
  "txn": { "seq": 9, "txn_no": "TX-00000009", "type": "TRANSFER",
           "operator": "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" },
  "query": { "equipment_id": "EQ-GEM", "txn_no": "TX-00000009" },
  "equipment_id": "EQ-GEM", "as_of_seq": 9,
  "root_eq_id": "EQ-ARMOR", "holder": "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "chain": [
    { "eq_id": "EQ-ARMOR", "parent_eq_id": null, "holder": "0xbbbb…bbbb" },
    { "eq_id": "EQ-CORE",  "parent_eq_id": "EQ-ARMOR", "holder": "0xbbbb…bbbb" },
    { "eq_id": "EQ-GEM",   "parent_eq_id": "EQ-CORE",  "holder": "0xbbbb…bbbb" }
  ],
  "package": { "root_eq_id": "EQ-ARMOR", "owner": "0xbbbb…bbbb", "member_count": 4,
               "members": [ … ARMOR/CORE/GEM/CLOAK … ] }
}
```

地址说明：离线账本不校验链上签名，只做“请求操作地址 == 入账时点持有人”的同一性核验；
地址接受 EVM 风格 `0x…` 或 `alice`、`holder-1` 等字符串，服务端统一 trim + 小写归一
（`Alice` 与 `alice` 视为同一地址）。

---

## 4. 快速开始

### 4.1 Docker Compose（交付主推方式）

```bash
# 在仓库根目录 /workspace
docker compose up --build -d          # 构建并后台启动，首次需拉 python:3.12-slim 与 pip 依赖
docker compose ps                     # 健康检查通过后即可访问
curl -s http://127.0.0.1:8000/health  # 期望 status=ok

bash demo.sh                          # 跑完整演示 + 51 项自动断言（可用 BASE_URL 改地址）
```

- 账本文件在命名卷 `nft-ledger-data` 内的 `/data/nft.db`；`docker compose restart nft-ledger`
  重启后历史账仍在；`docker compose down` 保留卷，`docker compose down -v` 才删除账本。
- 宿主机端口可用 `NFT_HOST_PORT=8001 docker compose up --build` 修改。
- 也可用 VS Code REST Client 逐段发送 `demo/requests.http`（其中按全新库编号了 TX-00000001…011）。

### 4.2 本地直接运行（无 Docker 时）

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
NFT_DB_PATH=./data/nft.db uvicorn app.main:app --host 0.0.0.0 --port 8000
# 另开终端：
bash demo.sh
```

### 4.3 跑测试

```bash
pip install -r requirements-dev.txt   # pytest + httpx（TestClient）
python -m pytest tests/ -q
```

---

## 5. 演示请求

- **`demo.sh` → `scripts/demo.py`**：纯 Python 标准库的端到端脚本，自动等待健康检查，
  按第 2.4 节时间线发请求，打印每个请求/响应，并对链结构、持有人、负例错误码做断言；
  额外走一遍质押故事（深层 GEM 质押 → 随 CORE 换包 → 两包过户结果不同 → 非质权人解押被拒 →
  质权人解押 → 解押后过户）；装备号带时间戳批次后缀，可对同一服务反复运行；退出码 0 = 全部通过。
- **`demo/requests.http`**：可手工发送的 HTTP 请求（含装配/过户/质押全流程、全部负例与交割核对查询）。
- 手工核对示例：

```bash
curl -s "http://127.0.0.1:8000/api/query/chain?equipment_id=EQ-GEM&txn_no=TX-00000011" | python3 -m json.tool
curl -s "http://127.0.0.1:8000/api/pledges/PL-00000012" | python3 -m json.tool
```

### 5.1 质押相关请求示例

```bash
# 1) 登记质押：GEM 作担保，操作地址 Alice 须为持有人，质权人 Carol -> 返回 pledge_no
curl -s -X POST http://127.0.0.1:8000/api/pledge -H 'Content-Type: application/json' -d '{
  "eq_id": "EQ-GEM", "operator": "alice", "pledgee": "carol"
}'
# => {"ok":true,"txn_no":"TX-00000012","pledge_no":"PL-00000012","result":{...,"status":"ACTIVE"}}

# 2) 此时整包 ARMOR 内含在押 GEM，过户被整笔退回、原账不变
curl -s -X POST http://127.0.0.1:8000/api/transfer -H 'Content-Type: application/json' -d '{
  "root_eq_id": "EQ-ARMOR", "operator": "alice", "to_address": "bob"
}'
# => 409 {"error":{"code":"PACKAGE_PLEDGED", ...}}

# 3) 装拆照常：把 CORE（含 GEM）拆出后，GEM 的质押随 CORE 走；旧包可过户、新包仍被拒
curl -s -X POST http://127.0.0.1:8000/api/assembly/detach -H 'Content-Type: application/json' -d '{
  "eq_id": "EQ-CORE", "operator": "alice"
}'
curl -s -X POST http://127.0.0.1:8000/api/transfer -H 'Content-Type: application/json' -d '{
  "root_eq_id": "EQ-ARMOR", "operator": "alice", "to_address": "bob"     # 200 成功
}'
curl -s -X POST http://127.0.0.1:8000/api/transfer -H 'Content-Type: application/json' -d '{
  "root_eq_id": "EQ-CORE", "operator": "alice", "to_address": "bob"      # 409 PACKAGE_PLEDGED
}'

# 4) 只有质权人 Carol 能凭单号解押（Bob 解押 -> 403 NOT_PLEDGEE）
curl -s -X POST http://127.0.0.1:8000/api/pledge/release -H 'Content-Type: application/json' -d '{
  "pledge_no": "PL-00000012", "operator": "carol"                         # 200 RELEASED
}'
# 5) 解押后 CORE 包可正常过户
curl -s -X POST http://127.0.0.1:8000/api/transfer -H 'Content-Type: application/json' -d '{
  "root_eq_id": "EQ-CORE", "operator": "alice", "to_address": "bob"       # 200 成功
}'
```

---

## 6. 本次交付的实测结果（真实执行记录）

> 交付环境为 Linux + Python 3.11.2，**未安装 Docker**（`docker: command not found`），
> 因此本机未能实际执行 `docker compose build/up`；已用 PyYAML 校验 compose 语法，
> 并用与容器内完全相同的 `uvicorn app.main:app` ASGI 入口做了等价的真实 HTTP 实测。
> Docker 路径在有 Docker 的机器上按第 4.1 节执行即可。

1. **单元/接口测试：`30 passed`**（`pytest tests/ -q`，约 6.8s），在原有 13 项之外新增 17 项质押测试：
   - 质押登记返回 `PL-…` 单号、记录出质人/质权人/登记流水，可按单号与列表查询；
   - 操作地址必须为**登记时点持有人**（非持有人 403、过户后旧持有人 403，均不落流水）；
   - 每件装备仅一笔未解除质押（第二笔 409，解押后可再押）；
   - **质押随装备走**：先押后装、装后拆，单上的根包随之变化（`current_root_eq_id` 从 ARMOR→CORE）；
   - **装拆不被质押阻断**；装拆后两包的过户结果不同（旧包 200、含在押件的新包 409）；
   - 整包在押（最外层自身或任一子件）过户被 409 `PACKAGE_PLEDGED`，且健康计数前后完全一致；
   - **解押权限**：只有单上质权人能解押，出质人/旁人/陌生地址均 403 `NOT_PLEDGEE`，重复解押 409；
   - **写入量与件数无关**：单件包装入 vs 40 件未质押子树的包装入，数据写入语句数相同；
     未质押子树的装拆对 `pledge_counts` 零更新；携带质押的包装入只更新祖先链（本例 1 行）；
   - **过户质押核查**：SQL 追踪确认仅 1 次 `pledge_counts` 主键点查，**不读 `pledges` 表**、
     无按 parent 的无界成员查询；`EXPLAIN QUERY PLAN` 走主键索引、无 `SCAN`；
   - **重启持久化**：新应用实例打开同一文件后单仍在、仍拒绝过户、质权人仍可解押、解押后可过户；
   - **旧库迁移**：手工建旧版 4 类型 CHECK 的库，启动后历史流水/装备原样保留，可继续质押并正确续号。
   - 另有一次性随机不变量校验（600 次随机 attach/detach/pledge/release，168+155+96+92 次成功操作）：
     每步后把 `pledge_counts` 与“按 `pledges` + 当前父链重算”的结果逐件比对，全部一致。
2. **真实 uvicorn + HTTP 端到端：`DEMO RESULT: PASS —— 全部 89 项断言通过`**
   （全新库启动时各表计数为 0；含 11 项质押断言与原有装配/过户/历史核对断言）。
   四个交割核对时点实测持有人依次为 `Alice → Bob → Bob → Carol`；
   质押故事中同一装拆后两包过户结果为“旧包成功 / 在押包 409”，解押后成功。
3. **独立进程重启验证**：停掉 uvicorn 后用**同一 SQLite 文件**起新进程，
   `/health` 即见 8 装备 / 21 流水 / 5 边 / 14 归属版本 / 1 质押单 / 0 在押，
   `GET /api/pledges` 返回该单（`RELEASED`，解押人 Carol，当前根 CORE）——重启后按原单可查、可办。
4. **查询计划**（`EXPLAIN QUERY PLAN`）：
   - 持有人版本定位：`SEARCH root_ownership USING INDEX ix_ownership_root_since`；
   - 历史边还原：`SEARCH assembly_edges USING INDEX ix_edge_child_time`；
   - 质押计数点查：`SEARCH pledge_counts USING INDEX sqlite_autoindex_pledge_counts_1 (eq_id=?)`；
   - 流水号：走 `transactions` 的唯一索引。
5. **静态检查**：`python -m compileall app scripts tests` 全部通过；`docker-compose.yml` YAML 解析通过。

---

## 7. 交付物清单

```
app/
  __init__.py        包信息
  config.py          NFT_DB_PATH / NFT_HOST / NFT_PORT 环境配置
  errors.py          DomainError（状态码 + 错误码 + 消息）
  db.py              SQLite 连接、WAL、建表与索引（幂等 init_db、旧库迁移、计数播种）
  schemas.py         Pydantic 请求模型与字段约束（含 PledgeIn / ReleaseIn）
  service.py         全部领域规则、事务边界、历史链还原、质押与计数维护
  main.py            FastAPI 工厂、路由、统一错误处理、 lifespan 建表
tests/
  conftest.py        隔离临时库配置
  test_api.py        13 个原有 pytest 用例（装配/过户/历史/重启）
  test_pledge.py     17 个质押用例（规则/随包/拦截/写入量/重启/旧库迁移）
scripts/demo.py      标准库端到端演示 + 89 项断言（含质押故事）
demo.sh              演示入口包装
demo/requests.http   可手工发送的 REST Client 请求
Dockerfile           python:3.12-slim + uvicorn + 健康检查
docker-compose.yml   服务 + 命名卷持久化 + 端口/环境变量
requirements.txt      运行依赖（fastapi / uvicorn / pydantic）
requirements-dev.txt 测试依赖（+ pytest / httpx）
.dockerignore .gitignore
README.md            本文档
```

---

## 8. 余项与边界（如实说明）

1. **Docker Compose 未在本环境实跑**（环境无 docker 二进制且无 root 安装条件）；
   已验证 compose 文件语法、Dockerfile 与本地 uvicorn 运行的是同一入口与依赖集合。
   首次 `docker compose up --build` 需要联网拉基础镜像与 pip 包；**服务运行本身完全离线**。
2. **地址核验是应用层同一性核验**（请求地址 == 入账时点持有人），不含链上签名/nonce/重放保护；
   若面向不可信客户端，应在前置网关加签名验签或对接链上只读节点。
3. **单机 SQLite 单写者**：`BEGIN IMMEDIATE` + `busy_timeout=30s` 保证并发写串行与原子性，
   适合离线交割台/演示/小规模台账；多实例高并发需迁移 Postgres（service 层 SQL 均为标准写法）。
4. **未做客户端幂等键**：网络重试导致的重复提交会生成多笔流水（业务上每笔都是独立入账）；
   如需幂等可在 `transactions` 增加 `idempotency_key UNIQUE`。
5. **无认证/鉴权/操作审计登录**，API 假定运行在受信任的本地或内网；未提供前端页面
   （可用 `/docs`、`demo/requests.http` 或 `demo.sh` 操作）。
6. 历史查询返回目标装备的根→目标链与当时根包完整成员平铺；超大规模包的成员列表可再加分页/懒加载。
7. **质押计数是派生状态**：`pledge_counts` 由 `pledges` + 当前有效边推导。所有写路径在同一
   `BEGIN IMMEDIATE` 事务内原子维护，正常流程不会漂移；若历史数据被外部直接改动，可按下式重建：
   `UPDATE pledge_counts SET subtree_active_count = 0;` 然后对每笔未解除质押沿父链 +1。
   本次未内置重建脚本（正常 API 操作无需它）。
8. **质押不支持部分解押/变更质权人**：一笔质押单与一件装备一一对应，解押需质权人整单解除；
   如需部分担保或转让质权，可在 `pledges` 上扩展版本（当前范围未包含）。
9. **质押单号与登记流水 seq 同源**（`PL-<seq>`），不单独维护计数器；单号只增不复用。
