# 设备台账 · 事务池预备语句换连接演练

Flask 演练页 + PostgreSQL，用于回答值班员的问题：**预备语句换了物理连接还能不能用。**
结论是可用的，但必须重新 PREPARE —— 页面把这件事显式展示出来。

## 快速开始

```bash
docker compose up --build
# 打开 http://127.0.0.1:8000
```

Compose 起两个服务：`db`（postgres:16-alpine）和 `web`（Flask + gunicorn）。
`web` 会等数据库健康检查通过，建 `assets` 表并灌入 12 条演示数据后再启动。

## 演练页能做什么

| 区域 | 能力 |
| --- | --- |
| 共享物理连接 | 显示两条物理连接的后端 PID、占用状态、每条连接上的预备语句（上限 2 条）；可“重连空闲连接”，也可“模拟失败”验证失败路径 |
| 逻辑会话 | 开启 / 切回 / 结束逻辑会话；会话只保存“名字 → 查询”登记，**不持有物理连接** |
| 登记查询名 | 三条预置查询（按资产号、按机柜号、按机房号）；同名再提交即改绑；不同会话可给同名绑定不同查询 |
| 执行 | 填整数参数，物理连接可选“任选（空闲优先）”或 #1 / #2；用完即归还 |
| 执行结果 | 结果表、后端 PID、本次是否做了 PREPARE（复用/新建/缓存失效后重建）、数值、绑定版本 |
| 错误框 | 参数非法、连接占用、重连失败、连接断开等都以中文说明展示 |

## 语义保证

1. **PREPARE / EXECUTE**：查询用 PostgreSQL 的 `PREPARE ps_xxx(int) AS ...`，
   执行用 `EXECUTE ps_xxx(<字面量>)`。参数按字面量内联（`EXECUTE` 不接受
   psycopg 的 `%s` 占位符），因此整数值先经过十进制整数校验再拼入。
2. **每条连接最多两条预备语句**：物理连接按 LRU 保存已预备语句；第 3 条到来时
   先 `DEALLOCATE` 最久未用的一条。页面的“预备语句 x/2”与执行结果里的
   `evicted_statements` 都会体现。
3. **命中即复用**：预备语句名由查询定义（SQL + 参数类型）哈希得出，
   所以不同逻辑会话、不同查询名只要指向同一预置查询，在同一条物理连接上就共享同一条预备语句。
4. **同名不同会话**：登记存放在会话内，互不影响。
5. **已受理请求按当时登记执行**：请求先在会话锁内解析绑定并冻结（查询定义 + 参数 +
   连接选择 + 绑定版本），之后才借连接执行；受理之后发生的改绑不影响本次结果，
   结果里的“绑定 vN”就是受理时的版本。
6. **重连**：只允许在连接空闲时进行（槽位已借出时返回 409 占用提示，让在途查询先完成）。
   候选连接先建立并做初次探测，切换前再确认一次仍然在线——即使候选在初次探测后掉线，
   也会在关闭旧连接之前被拦下：释放候选连接、旧连接（原 PID 与已有预备语句）原封不动，
   接口返回 502 并提示可重试，台账查询与会话登记均不受影响。候选确认可用后才在同一把
   状态锁内原子切换连通状态、PID、连接代次与预备语句清单，因此刷新状态时不会读到新旧
   混搭的快照；随后关闭旧连接。缓存随物理连接清零，新连接从空缓存开始，换连接后首次
   执行会重新 PREPARE。重连在途只占用目标槽位，`/api/state`、`/healthz` 与另一槽位的
   查询都可正常进行。
7. **诊断与恢复**：若预备语句在服务端被外部 `DEALLOCATE`，执行会命中
   `InvalidSqlStatementName`，此时按预置语句重建一次（结果标记 `reprepared`）；
   若连接已断开，返回 503 并提示先重连，重连可复活该连接。

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 演练页 |
| GET | `/healthz` | 两条连接都可用返回 200，否则 503 |
| GET | `/api/state` | 连接池状态 + 全部会话 |
| POST | `/api/sessions` | `{"id": "可选"}` 新建逻辑会话 |
| GET / DELETE | `/api/sessions/<sid>` | 查看 / 结束会话 |
| POST | `/api/sessions/<sid>/bindings` | `{"name","query_id"}` 登记或改绑 |
| DELETE | `/api/sessions/<sid>/bindings/<name>` | 解绑 |
| POST | `/api/sessions/<sid>/execute` | `{"name","param","slot": "auto"\|\|1\|\|2}` |
| POST | `/api/connections/<1\|2>/reconnect` | 重连空闲连接；`{"simulate_failure": true}` 演练失败 |

## 本地开发与测试

需要 Python 3.11+。测试脚本会优先用 `TEST_DATABASE_URL`，没有时自动起一个
内嵌 PostgreSQL（`pgserver`，仅用于测试），所以无需 Docker 也能验证：

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt pytest ruff pgserver
.venv/bin/python scripts/run_tests.py
```

本机运行页面（自备 PostgreSQL）：

```bash
export DATABASE_URL='postgresql://user:pass@127.0.0.1:5432/db'
.venv/bin/python -m webapp          # 默认 gunicorn，单 worker 多线程
# 调试可用 USE_GUNICORN=0 退回 Flask 开发服务器
```

> 连接池是进程内对象，必须保持单个 worker（Compose 里固定 `--workers 1 --threads 8`）。
> 多 worker 会各建两条连接，与“两条共享物理连接”的设计不符。

## 目录

```
webapp/
  app.py          Flask 路由与参数校验
  pool.py         两条物理连接、事务池式借还、连接级 PREPARE 缓存与 LRU
  sessions.py     逻辑会话与登记、受理时冻结
  catalog.py      三条预置查询定义
  seed_data.py    演示数据
  __main__.py     等库、建表灌数、启动 gunicorn
  wsgi.py         gunicorn 入口
  templates/ static/
tests/            池语义 + HTTP 层用例（含候选掉线重试、重连在途并发刷新）
scripts/run_tests.py
Dockerfile docker-compose.yml requirements.txt
```
