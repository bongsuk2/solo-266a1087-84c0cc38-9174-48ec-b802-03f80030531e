# 住户出行调查配权 API

基于 **FastAPI + SQLite + 原生 HiGHS 线性规划引擎** 的应答户权重校准服务，
支持 `docker compose` 一键启动。

## 业务规则

- 两份源表均可**整份换交**（历史版本保留，当前版本由指针切换）：
  - **应答名单**：唯一户号 `household_id`、区县 `district`、家庭人数档
    `size_band`、正数初始权重 `init_weight`；
  - **总体目标表**：两个维度（`district` / `size_band`）下各组的目标户数
    `target_count`。
- 适用批次：初始权重与目标户数均**不超过 100 万、最多六位小数**
  （最小有效差距为 1e-6）。
- 配权时每户权重限制在初始权重的 **0.5～2 倍**。
- 两阶段字典序优化（均为线性规划）：
  1. **先**最小化两个维度所有组「加权户数 − 目标户数」的**绝对差之和**；
  2. **再**在保持第一阶段最优的前提下，最小化各户权重相对初始权重的
     **绝对改动之和**。
- **配平判定（逐组严格）**：只有两个维度下**每一个组**的加权户数都等于
  其目标（第一阶段松弛量落在 2e-7 噪声带内，远小于 1e-6 的输入精度），
  批次才算「已配平」。任一组不达标即整批不可供权重——即使总绝对差很小
  也不会误判为配平。求解器可行性容差收紧到 1e-9，单户/万户、百万量级
  目标下可达目标的松弛量均为精确的 0。
- 结果分两种：
  - **能配平**（各组均达标）：下游可领取**逐户权重**；
  - **不能配平**：不提供逐户权重，只给按**该次最优解逐户汇总**的各组
    `difference = 加权户数 − 目标户数` 差额，供调查员排查缺样。
- 异常均带原因：缺表、缺分组目标、求解失败分别返回明确错误码与说明。
- **升级复核**：升级前已标为「已配平」的作业，服务启动供数前会用其绑定
  的原始两表版本复核已保存的逐户权重——
  - 仍满足 0.5～2 倍上下限且两个维度各组目标全部达标的，**保留原作业号
    继续供数**；
  - 任一条件不满足的，作业置为 `revoked`，**停供该作业的权重与差额**，
    状态提示「请用当前两表重新配权」（接口错误码 `result_revoked`），
    重新发起配权后按新作业正常产出。
- **配权期间允许换交**：换交失败（校验不过）保留原表与既有供数；
  换交成功后旧版结果立即停供，状态回到「待配权」，进行中的旧作业完成时
  其结果因版本过时而丢弃。
- 两表尚未齐备或当前版本尚未算完时返回「待配权 / 计算中」；
  所有结果查询都**附带两表版号**。

## 启动

```bash
docker compose up -d --build
```

- 服务：`http://localhost:8000`
- 交互式文档（Swagger）：`http://localhost:8000/docs`
- 健康检查：`GET /health`
- SQLite 数据持久化在命名卷 `weighting-data`（容器内 `/data/weighting.db`）。

本地开发（Python 3.11）：

```bash
pip install -r requirements.txt
WEIGHTING_DB_PATH=./weighting.db uvicorn app.main:app --reload
```

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/tables/respondents` | 整份换交应答名单（JSON） |
| POST | `/tables/respondents/csv` | 整份换交应答名单（CSV 上传） |
| POST | `/tables/targets` | 整份换交总体目标表（JSON） |
| POST | `/tables/targets/csv` | 整份换交总体目标表（CSV 上传） |
| GET | `/tables/versions` | 查看两表当前版号与内容哈希 |
| POST | `/weighting/jobs` | 对当前两表版本发起配权（后台异步） |
| GET | `/weighting/status` | 查询状态（缺表/待配权/计算中/已配平/无法配平/已停供/失败） |
| GET | `/weighting/weights` | 配平后领取逐户权重（支持 `limit`/`offset`） |
| GET | `/weighting/differences` | 领取各组加权户数减目标户数的差额 |

JSON 请求体形如：

```json
{ "records": [
  {"household_id": "H0001", "district": "Dongcheng",
   "size_band": "S1", "init_weight": 1.0}
]}
```

```json
{ "records": [
  {"dimension": "district", "group_name": "Dongcheng", "target_count": 6.0},
  {"dimension": "size_band", "group_name": "S1", "target_count": 10.0}
]}
```

CSV 表头见 `examples/`：

```bash
curl -X POST http://localhost:8000/tables/respondents/csv \
  -F "file=@examples/respondents.csv"
curl -X POST http://localhost:8000/tables/targets/csv \
  -F "file=@examples/targets.csv"
```

## 典型流程

```bash
# 1. 换交两表（返回各自版号）
curl -X POST localhost:8000/tables/respondents/csv -F "file=@examples/respondents.csv"
curl -X POST localhost:8000/tables/targets/csv     -F "file=@examples/targets.csv"

# 2. 发起配权
curl -X POST localhost:8000/weighting/jobs

# 3. 轮询状态
curl localhost:8000/weighting/status

# 4a. 已配平 -> 逐户权重（响应含 respondent_version / target_version）
curl localhost:8000/weighting/weights

# 4b. 无法配平 -> 权重接口返回 409，改领差额
curl localhost:8000/weighting/differences
```

## 状态机与错误码

| HTTP / error 码 | 触发场景 |
| --- | --- |
| `409 missing_table` | 两表未齐备就发起配权或查询 |
| `409 missing_group_targets` | 名单中出现的区县/人数档在目标表中没有对应目标 |
| `409 weighting_in_progress` | 当前版本已有配权作业在跑，重复发起 |
| `409 not_ready` | 当前版本尚未算完（待配权/计算中），结果暂不可领 |
| `409 result_unavailable` | 无法配平时请求逐户权重，或作业计算失败 |
| `409 result_revoked` | 升级复核未通过，旧作业的权重与差额已停供，请用当前两表重新配权 |
| `400 invalid_payload` | 换交数据校验失败（空表、重复户号/分组、权重非正、目标为负等） |

换交校验在写入前完成，失败时数据库指针不变，旧表与旧结果继续供数；
换交成功后版号前进，旧版权重/差额立即停供。

## 状态机

作业状态：`running` → `balanced` / `unbalanced` / `failed`；升级复核未通过
的历史 `balanced` 作业转为 `revoked`（已停供）。`revoked` 不阻塞重新发起
配权，新作业按当前两表版本正常计算并产出。

## 设计要点

- **不可变版本快照 + 当前版本指针**：每次换交写入新快照并在事务内翻转指针，
  历史版本保留可审计，失败回滚不影响在线数据。
- **结果与版本对绑定**：权重/差额按 `(respondent_version, target_version)`
  存储；后台作业落库前再次校验版本对仍为当前版本，换交导致的过期结果直接丢弃。
- **逐组严格配平判定**：配平与否只看第一阶段 LP 的松弛对 `d+ − d-`。
  HiGHS 可行性容差收紧至 1e-9，目标可达时各组松弛在任意输入量级下均为
  精确的 0；判定噪声带 2e-7 远低于六位小数输入的 1e-6 最小有效差距，
  因此「两维各组加权户数都等于目标」是供权重的唯一条件。第二阶段只负责
  在第一阶段最优解中选改动最小的权重，其百万量级下的浮点噪声不参与判定。
- **两阶段 LP（原生 HiGHS）**：用非负松弛对把绝对值线性化——
  组约束 `Σw − d⁺ + d⁻ = target`（差额即 `d⁺ − d⁻`），
  户改动用 `w − v ≤ init`、`−w − v ≤ −init`；
  第二阶段增加 `Σ(d⁺+d⁻) ≤ 第一阶段最优 + 1e-8` 锁定第一目标。
  对外的组差额由该次最优解的逐户权重用 `math.fsum` 重新汇总，保证与权重
  逐户对得上，而不是直接取 LP 松弛值。
- **升级复核与轻量迁移**：旧库的 `weighting_jobs` 状态约束不含 `revoked`，
  启动时通过一次性表重建迁移（记录在 `schema_meta`）；随后对每个历史
  `balanced` 作业按其绑定的两表快照复核上下限与各组目标，结果同样记入
  `schema_meta`，重启不会重复判定。
- 3000 户规模端到端求解约 0.1 秒，万户规模约 0.5 秒。

## 测试

```bash
pip install pytest httpx
pytest -q
```

覆盖：严格逐组配平判定（单户上限误配平、百万量级 1e-6 缺口、万户批量）、
配平/不可配平两条结果路径、0.5～2 倍权重边界、两阶段最优性、
缺表与缺分组目标、换交失败保留供数、换交成功停供旧结果、
配权进行中换交的作业过期处理、旧库升级复核（停供/保留原作业号两条路径）、
CSV 上传与分页等共 35 个用例。
