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
│   ├── domain/              动物入所、寄养家庭能力、邀约、交接和返还
│   │   ├── routes.py        业务 API 的路由入口
│   │   ├── eligibility.py   筛查体重、隔离空间等家养条件
│   │   ├── ranker.py        利用历史结果为寄养候选排序
│   │   ├── offers.py        管理寄养邀约与答复
│   │   ├── custody.py       记录寄养交接和归还凭证
│   │   ├── tasks.py         为 worker 注册本项目的异步任务
│   │   └── seed.py          准备业务演示数据
│   ├── migrations/          按编号执行的 PostgreSQL 迁移，覆盖动物和家庭档案、寄养邀约及交接
│   │   └── 001_core.sql     创建账号、审计事件和任务队列表
│   └── scripts/             演示环境初始化命令
│       └── seed_demo.py     初始化演示账号并导入业务样例
├── gateway/                 Nginx 网关配置
│   └── default.conf         转发 HTTP 请求到 API，并限制登录频率
├── .env.example             本地启动所需的环境变量示例
└── docker-compose.yml       编排网关、API、worker、PostgreSQL 与 Redis
```
