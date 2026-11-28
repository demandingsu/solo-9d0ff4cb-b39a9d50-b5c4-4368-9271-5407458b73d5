# 青训换人表核对 API

FastAPI + SQLite 服务：录入比赛名单、首发、总秒数、换人与本队进球，
核对某名球员是否踢够指定秒数。名字看不清的换人可填两对候选，
服务会枚举全部**可行记录**：结论一致就直接判定，否则一次给出
**最少需要回看的换人片段**及判定表。另可将两位助教对同场比赛的
两份换人表合并成一张可查询、可补记的新表。

## 启动（Docker Compose）

```bash
docker compose up --build -d
```

打开 <http://localhost:8000/docs> 交互式演示（OpenAPI 描述里带请求示例）。

数据持久化在名为 `check-data` 的卷中，容器重建不丢记录。
默认数据库路径 `/data/check.db`，可用环境变量 `CHECK_DB_PATH` 覆盖。

## 演示流程

```bash
bash examples/demo.sh          # 需要本机 curl + python3
bash examples/merge_demo.sh    # 合表示例
```

或用 `/docs` 手工操作：

1. `POST /submissions` 提交 `examples/sheet.json`（含两笔双候选换人）。
2. 响应 `status = needs_confirmation`，`result.clips` 给出最少回看片段，
   `result.decision_table` 给出“核实出哪组结果 → 判定如何”。
3. `POST /submissions/{id}/confirmations` 提交 `examples/confirmation.json`
   补记某笔换人的确定选项，服务重算并返回新结果。
4. 任何无可行记录的提交返回 422，且不落库。
5. 合表：`POST /submissions` 提交 `examples/merge_main.json` 与
   `examples/merge_secondary.json`，再把两个编号交给 `POST /merges`。

## 规则与语义

* 比赛从第 0 秒到 `total_seconds` 秒（含端点），时间按**整秒**计。
* 事件按时刻排序回放；**同秒事件按提交顺序处理**（进球与换人一起排序）。
* 某球员上场时间是他在场区间的长度之和。
* 每笔换人填 1 对 `(下场, 上场)`，或 2 对候选（二选一）。
  下场者换人前必须在场，上场者必须在场下；进球者进球时必须在场。
* 约束：最多 12 名球员、16 笔换人、8 笔双候选换人、单笔至多 2 对候选。
* 可行记录 = 为每笔双候选换人选定一对、并满足全部换人与进球约束的完整记录。
  * 全部可行记录都达标 → `passed`；都不达标 → `failed`；
  * 混合 → `needs_confirmation`，`min_confirmations` 与 `clips` 给出
    **最小**核实集合（碰集：任一“达标记录 vs 未达标记录”的差异都至少
    覆盖集合中一笔），`alternative_sets` 列出其他同样最小的方案；
  * `decision_table` 固定最小片段中的候选组合，报告其余模糊项任意取值时
    的一致结论；不可行的组合标记为 `infeasible`。
* 补记冲突：事件不存在/不是换人/只有一对候选 → 422；重复补记 → 409；
  补记后无可行记录 → 422，**原记录与结果保持不变**。

## 合表规则

`POST /merges` 由教练指定两条已保存的提交记录：主表与副表。

* **前置条件**：两表的球员名单（集合）、首发（集合）和 `total_seconds`
  必须一致；每表最多 **6 笔换人**；主表与副表不能是同一条记录。
  不满足时 422，`detail.code = "incompatible_sheets"`。
* **可配对**：一笔主表换人与一笔副表换人，时刻相差 ≤ 3 秒（含 3 秒），
  且两笔的候选球员对取交集后非空。每笔换人最多用一次；配对在两表各自的
  回放顺序（先时刻、同秒按录入顺序）中**不得交叉**。
* **已补记的只认确认项**：`selected_option` 非空的换人，其候选只用被确认
  的那一对，配对与取交集都据此计算。
* **合并结果**：配上的换人采用主表时刻，候选取两表交集；其余主表事件照录，
  副表未配上的换人照录，进球只取主表。同秒先列主表事件，各表内沿用录入
  顺序。目标球员与达标秒数取自主表。
* **合格方案**：合并表须通过原表单的全部限制（`SubmissionCreate` 校验），
  并且至少存在一组候选能按原规则完整回放（`solver.has_feasible`）。
  不合格的方案（例如配上后进球者不在场）直接淘汰。
* 在合格方案中选**配对数最多**者。最优配对唯一 → 另存为普通提交记录，
  `201` 返回新编号 `id`，可继续 `GET /submissions/{id}` 或补记；
  两份原表不变（修订号不增加）。
* 最优配对并列（配对数相同但配对的事件下标不同，例如副表里有两笔都能与同一笔
  主表事件配对）→ `422`，`detail.code = "ambiguous_pairing"`，`pairings`
  每组给出 `main_event_indexes` / `secondary_event_indexes` 及逐笔明细，
  下标即两份原表 `events[].index`，不另存新表。
* 无合格方案 → `422`，`detail.code = "no_valid_merge"`，`reasons` 说明原因。
* `GET /merges/{id}` 返回合并记录、合并表内容以及两份原表的完整事件，
  选手可据此知道新表事件对应原表哪一条。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/submissions` | 提交换人表并核对（201） |
| GET | `/submissions` | 列出提交记录 |
| GET | `/submissions/{id}` | 查看记录与结果 |
| POST | `/submissions/{id}/confirmations` | 补记某笔换人并重算 |
| POST | `/merges` | 合并两份换人表（201，或 422 说明并列/无解） |
| GET | `/merges/{id}` | 查看合并记录及两份原表 |

错误约定：请求校验失败 422（FastAPI 默认结构）；无可行记录 422，
`detail.code = "infeasible"` 并附可行记录失败原因；合表无法进行 422，
`detail.code` 为 `incompatible_sheets` / `ambiguous_pairing` / `no_valid_merge`；
不存在 404；重复补记 409。

## 本地开发与测试

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q
python -m tests.scenarios   # 两类合表边界场景的实测输出
```

测试覆盖：时间轴回放、同秒顺序、进球约束、双候选枚举、
最小碰集正确性与最小性（随机穷举对照）、补记重算、无解拒绝不落库、
SQLite 重启持久化、上限与边界（0 秒、总时长端点、正好达标）；
合表覆盖配对/交集/不交叉/已补记只认确认项/6 笔上限/原表不变，
以及“配对最多却无法回放需退而求其次”和“最优配对并列”两类边界。

## 文件结构

```
app/main.py      FastAPI 路由与错误映射
app/schemas.py   Pydantic 校验（上限、名单、事件形状、合表请求/响应）
app/service.py   记录/事件转换、结果渲染、合表调度
app/solver.py    时间轴模拟、可行记录枚举、最小核实集合、快速可行性检查
app/merge.py     合表配对枚举、交集、顺序与最优/并列/无解判定
app/store.py     SQLite 持久化（提交、事件、合并来源三张表）
tests/           求解器、API 与合表测试
examples/        演示请求、demo.sh 与 merge_demo.sh
```
