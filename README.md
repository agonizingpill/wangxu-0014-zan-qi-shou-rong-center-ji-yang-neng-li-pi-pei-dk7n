# 暂栖 · 收容中心寄养能力匹配

石井动物收容中心的三人协调台每天根据入所卡和微信群里的志愿者回执安排短期寄养。体重上限、单独房间和安静天数抄在不同表格里，同一个家庭可能同时答应两只动物，回收动物时也容易漏销一个名额。API 接收入所卡、家庭能力和历史结果，将候选建议交给协调员，最终向交接台提供寄养及返回凭证。

| 角色 | 业务操作 |
|---|---|
| `admin` | 注册家庭，登记历史观察，核销返回，查询审计 |
| `operator` | 建入所卡，发起适配，记录家庭应答和现场交接 |
| `viewer` | 查看入所、能力、候选判断和交接凭证 |

## 运行

```sh
cp .env.example .env
docker compose up -d --build --wait
curl http://127.0.0.1:18433/health
docker compose exec -T backend python -m scripts.seed_demo
docker compose down -v --remove-orphans
```

网关端口 18433，FastAPI 端口 19433，PostgreSQL 端口 17933。接口规范为 `GET /openapi.json`。网关转发 JSON API，任务由独立 worker 从 PostgreSQL 队列领取，Redis 支撑 worker 健康探针。也可在本地 Python 3.11 安装 `backend/requirements.txt`，进入 `backend` 后设置 `DATABASE_URL`、`REDIS_URL`、`PROJECT_ID`、`JWT_SECRET`，分别运行 `uvicorn main:app` 与 `python -m core.queue_worker`。数据库迁移由 API 启动执行。样例环境启用 `SEED_DEMO`。演示账户名为 admin、operator、viewer，对应密码分别为 admin-wangxu-demo、operator-wangxu-demo、viewer-wangxu-demo。本地环境变量可用 `DEMO_ADMIN_PASSWORD`、`DEMO_OPERATOR_PASSWORD`、`DEMO_VIEWER_PASSWORD` 覆盖新建演示账户密码。

## 值班剧本

1. 08:30 查入所卡 `CAT-TAO`，4.8 kg，需要 5 天安静和单独房间。
2. 08:35 核对家庭能力。 `HOME-QIN` 有 1 位，`HOME-TAN` 无单独房间。
3. 08:40 按入所卡提交匹配，查看 worker 结果中的候选及排除理由。
4. 08:55 从同一份适配评估发出家庭邀约。若两张邀约最终争夺同一名额，只有第一份接受能占位。
5. 09:15 记录回执 `QIN-HOME`，入所卡转为预留。
6. 10:20 现场两方核对笼封 `CRATE-009`，登记 `CENTER-A` 和 `QIN-HOME`，动物转寄养。
7. 16:30 若家庭归还动物，由管理员以现场描述登记退还，释放该家庭名额。另一个尚未获接受的邀约可重新登记回执。

## 匹配与数据

40 条猫与 40 条狗的独立合成历史样本。按物种拟合固定随机种子 29 的三层决策树。输入为重量与上限之比、安静天数余量和隔离条件；输出是所在叶的完成比例，按概率降序、家庭代码升序。预测之前应用物种、体重、安静环境、隔离和容量的硬约束。每种历史需要至少 18 条且正负结果各不少于 4 条。输出保留候选、排除理由、样本数和树深。模型仅用于演示历史交接排序。

`backend/domain` 按入所、家庭、匹配、邀约和监护交接分工，`backend/core` 提供基础设施，`backend/migrations` 执行 PostgreSQL 约束。物种枚举在 `intake.py` 和入所迁移中定义，邀约状态在邀请迁移和 `offers.py`、`custody.py` 维护，角色在基础迁移及各路由声明。许可证见 LICENSE。

## 交班批量清单（600 只 / 240 户 / 80 条历史）

交班前需要把整批入所卡一次性分到名册中的家庭。旧做法逐只取“候选第一”，同一户会被反复排前，且直接拿决策树叶比例当成功数偏乐观。`domain/handoff_batch.py` 提供确定性的全局批量规划引擎，CLI、HTTP API 与 worker 共用同一套计算。

**每条动物恰好一个结局**：`assigned`（含 `home_code`、确定性床号 `bed_code=BED-<户>-<槽位>`、校准后 `probability`）或 `unassigned`（`reason_code` 为 `NO_ELIGIBLE_HOME` / `CAPACITY_EXHAUSTED`，附中文原因与各户排除理由）。硬约束与 `domain/eligibility.py` 一致（停用、物种、体重上限、安静天数、单独房间），容量同时扣除 `placements` 中 `accepted/handed_over` 的既有占床。

**全局均衡分配**：按合格家庭数升序（最受限的动物先分），选择键为“预测概率 − 0.18×已批占槽边际成本 − 空户开启奖励 0.06（新户再加 0.03）+ 户代码字典序”，避免同一户重复排前；随后用增广路修复把可救的未安排动物补到最大匹配，再用一次确定性交换保证“条件合格但尚无记录的新户”至少拿到一只。600/240 场景下 240 户全部用上、单户最多 4–5 只。

**保守且不歧视新户的预测**：沿用固定种子 29 的三层决策树（`max_depth=3, min_samples_leaf=4`），叶比例按物种基率做 Beta 收缩；户级历史（名册可选字段 `history_n/history_completed` 或 `history` 布尔列表）同样 Beta 收缩（先验强度 14），并按 `n/(n+10)` 与树叶率混合——3 战 3 胜的新户概率被压到约 0.72，零记录户仍拿到物种基率对应的特征预测而不是 0。另有基于 80 条历史的确定性 5 折折外审计，得到只降不升的校准系数（地板 0.75），最后乘全局安全系数 0.92 并封顶 0.90。回收结果后 `reconcile` 强制核对 `Σ预测 ≤ 实际完成×(1+5%)`，输出 `guard=PASS/FAIL`、分户比值和下一批建议系数。

**确定性与中断恢复**：批次号 `HB-<sha256(规范化输入+参数+引擎版本)前12位>`；清单不含墙钟或随机量，同输入同参数重跑逐字节一致。分配每 25 只动物把游标、负载、已提交分配原子写入检查点；进程在任意分块后中断，用同一批命令/`/resume` 从检查点续跑，最终清单、床号占床、预测数与无中断运行完全相等（`tests/test_handoff_engine.py` 与 `tests/test_handoff_cli.py` 断言）。

**性能与内存**：600 动物 × 240 户 × 80 历史在本机实测 CLI 出清单约 2.3 秒、子进程峰值 RSS 约 121 MB（要求 20 秒、512 MB）。

命令行（在 `backend/` 目录、使用安装了 `requirements.txt` 的 Python）：

```sh
# 生成 600/240/80 验收夹具并模拟回收结果
python -m scripts.scale_fixture --outdir artifacts/fixture --animals 600 \
    --homes 240 --history 80 --seed 20261208 --outcomes rule
# 出清单（写 manifest-HB-*.json / .csv 与 checkpoints/）
python -m scripts.handoff_plan plan \
    --animals artifacts/fixture/animals.json --homes artifacts/fixture/homes.json \
    --history artifacts/fixture/history.json --outdir artifacts/handoff
# 故障注入后恢复（--crash-after 137 以退出码 3 留下检查点；重跑同一命令即续跑）
python -m scripts.handoff_plan plan ... --crash-after 137
python -m scripts.handoff_plan plan ...
# 回收核对（outcomes 为 [{animal_code, completed}] 或 {动物: 布尔}）
python -m scripts.handoff_plan reconcile \
    --manifest artifacts/handoff/manifest-HB-*.json \
    --outcomes artifacts/fixture/outcomes-rule.json \
    --out artifacts/handoff/report.json

# 或直接用 DATABASE_URL 从已入库的入所卡/名册/历史快照建批（容器内同样可用）
DATABASE_URL=... python -m scripts.handoff_plan plan-db \
    [--batch-id HB-xxx] [--crash-after 137] [--outdir artifacts/handoff]
```

HTTP（经网关 `http://127.0.0.1:18433` 或直连后端 `:19433`，先 `/auth/login` 取 Bearer）：

| 方法与路径 | 角色 | 说明 |
|---|---|---|
| `POST /handoff-batches` | admin/operator | 从数据库入所卡/名册/历史快照建批并运行；body 可空，或 `{"batch_id","params","crash_after","force"}`；已完成同指纹批次幂等返回 |
| `GET /handoff-batches` | 任意登录角色 | 批次列表 |
| `GET /handoff-batches/{id}` | 任意登录角色 | 批次状态、摘要与完整清单 |
| `GET /handoff-batches/{id}/manifest` | 任意登录角色 | 清单 JSON |
| `GET /handoff-batches/{id}/manifest.csv` | 任意登录角色 | 清单 CSV 下载 |
| `POST /handoff-batches/{id}/resume` | admin/operator | 从持久化检查点续跑同一批 |
| `POST /handoff-batches/{id}/reconcile` | admin/operator | 提交回收结果（裸列表或 `{"outcomes":[...],"tolerance":0.05}`），返回 5% 守卫报告并留痕 |
| `GET /handoff-batches/{id}/reconciliations` | 任意登录角色 | 历次核对报告 |

持久化由迁移 `migrations/040_handoff_batches.sql` 建立 `handoff_batches`、`handoff_batch_items`、`handoff_reconciliations` 三张表；worker 注册了 `plan_handoff_batch` 任务（`domain/tasks.py`）。

测试：`pytest tests/`（17 项，覆盖规模 SLA/内存、约束、均衡对比、确定性、检查点恢复、5% 校准、新户收缩与机会、CLI 子进程）。PostgreSQL 集成测试在设置 `HANDOFF_TEST_DATABASE_URL`（或 `DATABASE_URL`）且可达时运行，会在同一服务器上自建并销毁临时库；无数据库时自动跳过。

## 目录结构

```text
├── backend/                 FastAPI 应用、业务处理和后台任务
│   ├── main.py              应用入口，注册 API 路由并在启动时执行数据库迁移
│   ├── Dockerfile           构建 API 和 worker 共用的 Python 镜像
│   ├── requirements.txt     Python 依赖清单
│   ├── core/                运行配置、权限、数据库、审计与任务队列
│   │   ├── config.py        读取数据库、Redis 和应用运行配置
│   │   ├── auth_routes.py   登录和身份查询接口
│   │   ├── jobs.py          后台任务入队与状态查询
│   │   └── queue_worker.py  从 PostgreSQL 取任务，执行后记录结果并更新 Redis 心跳
│   ├── domain/              动物入所、寄养家庭能力、邀约、交接、返还与交班批量清单
│   │   ├── routes.py        业务 API 的路由入口
│   │   ├── eligibility.py   筛查体重、隔离空间等家养条件
│   │   ├── ranker.py        利用历史结果为寄养候选排序
│   │   ├── handoff_batch.py 交班批量引擎：均衡分配、收缩校准、检查点恢复与回收核对
│   │   ├── handoff_store.py 批量批次/清单/核对的 PostgreSQL 持久化与编排
│   │   ├── handoff_routes.py 交班批次 REST 接口
│   │   ├── handoff.py       handoff_batch 的简短导入别名
│   │   ├── offers.py        管理寄养邀约与答复
│   │   ├── custody.py       记录寄养交接和归还凭证
│   │   ├── tasks.py         为 worker 注册本项目的异步任务（含 plan_handoff_batch）
│   │   └── seed.py          准备业务演示数据
│   ├── migrations/          按编号执行的 PostgreSQL 迁移，覆盖动物和家庭档案、寄养邀约、交接、交班批次
│   │   ├── 001_core.sql     创建账号、审计事件和任务队列表
│   │   └── 040_handoff_batches.sql 交班批次、逐动物清单与回收核对表
│   └── scripts/             演示环境初始化与交班工具
│       ├── seed_demo.py     初始化演示账号并导入业务样例
│       ├── handoff_plan.py  交班清单 CLI（fixture 数据可选；plan / reconcile，支持崩溃续跑）
│       └── scale_fixture.py 生成 600/240/80 验收夹具与模拟回收结果
├── tests/                   pytest 不变量、CLI 子进程与 PostgreSQL 集成测试
├── gateway/                 Nginx 网关配置
│   └── default.conf         转发 HTTP 请求到 API，并限制登录频率
├── .env.example             本地启动所需的环境变量示例
└── docker-compose.yml       编排网关、API、worker、PostgreSQL 与 Redis
```
