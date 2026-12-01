# 双栈试连 API（内网镜像站 IPv6 实测）

内网升级镜像站开通 IPv6 后，客户端在 Happy Eyeballs 策略下实际会连到哪个地址？
本服务用 FastAPI 提供"试连"接口：对目标做 **A/AAAA 并发解析 + 双族 TCP 建连竞速**，
返回最终选中的地址与两族进展，用于网管实测验证。

另外提供**端口预约**接口：多组升级演练并行准备时，先把容器内某个 TCP 端口在
IPv4/IPv6 上同时占住并返回预约号，启用前两族连接都被拒绝；演练开始时凭预约号
在已占住的套接字上开启双栈监听，演练结束按号关闭目标。预约 30 秒内未启用自动释放。

## 竞速策略（与需求对应）

1. 同时查询 A 与 AAAA，各取**首个**地址；
2. **优先试 IPv6**；
3. 只有 A 先到时，最多等 AAAA **50ms**——到点或确认没有 AAAA 就拨 IPv4；
4. 首拨**失败**或满 **250ms** 仍未连通，就用另一族地址补试；另一族地址还没查到，
   则等 DNS 结果到了再拨；
5. 总时限内**首个 TCP 握手成功**即返回所选地址与两族进展；
6. 全部失败或超时，返回原因说明；
7. 响应不等待落选分支；本轮所有连接（含迟到才连通的）都会关闭。

## 快速开始（Docker Compose）

```bash
docker compose up -d --build
# API 在 http://127.0.0.1:8000 ，文档页 /docs
```

Compose 起 4 个容器（双协议栈网络 `172.30.0.0/24` + `fd00:probe::/64`）：

| 容器 | IPv4 | IPv6 | 作用 |
|---|---|---|---|
| api | 172.30.0.5 | fd00:probe::5 | FastAPI 试连服务（:8000） |
| mockdns | 172.30.0.53 | fd00:probe::53 | 可控延迟的模拟 DNS（UDP 53） |
| target-fast | 172.30.0.10 | fd00:probe::10 | 正常 TCP 目标（:80） |
| target-slow | 172.30.0.11 | fd00:probe::11 | netem 加 400ms 延迟，模拟慢建连 |

> 需要 Docker 支持 IPv6 网络（`enable_ipv6`）；`target-slow` 用 `cap_add: NET_ADMIN`
> 执行 `tc qdisc ... netem delay 400ms`。

## API

- `GET /healthz` 健康检查
- `GET /api/sites` 预置站点列表
- `POST /api/probe` 试连，JSON 体：
  - `site`：预置站点名（可选）
  - `host`：目标主机名/IP（可选，优先于 site；也可两者都不给时用 site）
  - `port`：目标端口（可选，默认取站点配置或 80）
  - `timeout_ms`：总超时，100–60000，默认 3000
- `GET /api/probe?site=...&timeout_ms=...` 同上（便于 curl）

响应字段：`ok`、`selected`（胜出族/地址/握手完成时刻）、`reason`/`detail`
（失败原因：`total_timeout` / `all_attempts_failed` / `dns_failed`）、
`dns`（两族解析进展）、`attempts`（每次拨号的状态与时间线）、
`elapsed_ms`、`policy`（50/250/总超时）。

## 端口预约（并行演练占端口）

`POST /api/reservations` 申请成功后返回 `reservation_id`（预约号）。占住期间：

- 两族套接字已 **bind 但未 listen**（IPv6 设 `IPV6_V6ONLY=1`，与 IPv4 独立）；
- 启用前对两族的连接一律被拒绝（内核回 RST，`/api/probe` 会报
  `all_attempts_failed`）；
- 30 秒（`RESERVATION_TTL_S`）内未启用 → 自动释放。

| 方法与路径 | 作用 |
|---|---|
| `POST /api/reservations` | 申请，JSON 体 `{"port": 19500}`；成功 201，冲突 409 |
| `GET /api/reservations` | 列出当前有效预约 |
| `GET /api/reservations/{id}` | 查询状态；过期/已关闭返回 410 |
| `POST /api/reservations/{id}/activate` | 在已占住的套接字上开启 IPv4/IPv6 双栈监听 |
| `POST /api/reservations/{id}/release` | 关闭监听、关闭套接字、释放端口 |
错误约定：

- `409 port_conflict`：任一族绑定失败。响应列出 `family`（冲突族）与
  `released`（本次已占、已回滚释放的族）；同端口已有有效预约也返回 409。
- `410 reservation_expired` / `reservation_closed`：终态预约号，不能再启用或关闭，
  响应附 `reservation` 快照。**即使同一端口已分给新预约，旧号也绝不会碰到新预约。**
- `404 reservation_not_found`：预约号不存在（终态预约号会被保留一段时间，返回 410 而非 404）。
- 启用失败（如建监听器异常）→ 500 `activation_failed`，并已彻底释放端口。

```bash
# 冲突：8000 是 API 自己的监听端口 → 409，并报告已回滚的族
curl -sS -X POST http://127.0.0.1:8000/api/reservations \
  -H 'Content-Type: application/json' -d '{"port":8000}' | jq

# 申请 → 启用前两族拒绝 → 启用 → 双栈连通 → 按号关闭
RID=$(curl -sS -X POST http://127.0.0.1:8000/api/reservations \
  -H 'Content-Type: application/json' -d '{"port":19500}' | jq -r .reservation_id)
curl -sS --get http://127.0.0.1:8000/api/probe \
  --data-urlencode 'host=127.0.0.1' --data 'port=19500' | jq '.ok,.reason'   # false
curl -sS --get http://127.0.0.1:8000/api/probe \
  --data-urlencode 'host=::1' --data 'port=19500' | jq '.ok,.reason'         # false
curl -sS -X POST "http://127.0.0.1:8000/api/reservations/$RID/activate" | jq
curl -sS --get http://127.0.0.1:8000/api/probe \
  --data-urlencode 'host=127.0.0.1' --data 'port=19500' | jq '.selected'     # 成功
curl -sS --get http://127.0.0.1:8000/api/probe \
  --data-urlencode 'host=::1' --data 'port=19500' | jq '.selected'           # 成功
curl -sS -X POST "http://127.0.0.1:8000/api/reservations/$RID/release" | jq '.state'  # closed
curl -sS -o /dev/null -w '%{http_code}\n' -X POST \
  "http://127.0.0.1:8000/api/reservations/$RID/activate"                   # 410
```

过期复用（申请后**不启用**，等满 30 秒）：

```bash
EXID=$(curl -sS -X POST http://127.0.0.1:8000/api/reservations \
  -H 'Content-Type: application/json' -d '{"port":19501}' | jq -r .reservation_id)
sleep 31   # 30 秒未启用 → 自动释放
curl -sS -o /dev/null -w '%{http_code}\n' "http://127.0.0.1:8000/api/reservations/$EXID"  # 410
# 同端口重新分给另一组演练
NEW=$(curl -sS -X POST http://127.0.0.1:8000/api/reservations \
  -H 'Content-Type: application/json' -d '{"port":19501}' | jq -r .reservation_id)
curl -sS -o /dev/null -w '%{http_code}\n' -X POST \
  "http://127.0.0.1:8000/api/reservations/$EXID/activate"   # 410，旧号不能启用
curl -sS -o /dev/null -w '%{http_code}\n' -X POST \
  "http://127.0.0.1:8000/api/reservations/$EXID/release"    # 410，旧号不能关闭新目标
curl -sS -X POST "http://127.0.0.1:8000/api/reservations/$NEW/activate" | jq '.state'   # active
```

`scripts/demo.sh` 的第 8–12 节包含上述三类请求（冲突、双栈连通、过期复用），
按脚本运行即可复现。

## 重现慢解析与慢建连（本地 API 请求）

```bash
# 慢解析：AAAA 晚到 200ms → 等满 50ms 宽限后拨 IPv4
curl -s http://127.0.0.1:8000/api/probe -H 'Content-Type: application/json' \
  -d '{"site":"slowdns","timeout_ms":2000}' | jq

# 慢建连：IPv6 目标握手约 400ms → 250ms 未连通，IPv4 补试胜出
curl -s http://127.0.0.1:8000/api/probe -H 'Content-Type: application/json' \
  -d '{"site":"slowv6","timeout_ms":3000}' | jq
```

更多场景（v6 拒绝补试、黑洞超时、全部失败等）见 `scripts/demo.sh`，
预置站点与 mockdns 规则的对应关系见 `app/presets.json` 与 `mockdns/rules.json`。

## 自测

```bash
# 引擎单元测试（仅标准库，14 个用例：50ms 宽限、250ms 补试、迟到连通关闭等）
python3 tests/test_engine.py

# 端口预约单元测试（真实套接字，12 个用例：冲突回滚、双栈监听、过期复用等）
python3 tests/test_reservations.py

# 端到端冒烟（docker 全套环境）
docker compose up -d --build
SMOKE_MODE=docker python3 scripts/smoke.py

# 冒烟含过期复用场景（需等满 30 秒）
SMOKE_MODE=docker SMOKE_EXPIRY=1 python3 scripts/smoke.py

# 无 Docker 时的本地冒烟（起 mockdns + 目标 + API 后自测，不含 netem 慢建连）
PYTHON=/path/to/python scripts/run_local.sh
```

## 目录结构

```
app/        FastAPI 应用（main.py）+ 竞速引擎（engine.py）+ 端口预约（reservations.py）+ 预置站点
mockdns/    可控延迟模拟 DNS（按名字/类型配置应答与 delay_ms）
target/     TCP 目标（entrypoint 可按 DELAY_MS 加 netem 延迟）
scripts/    demo.sh（演示请求）、smoke.py（冒烟）、run_local.sh（本地自测）
tests/      引擎与端口预约单元测试
local/      无 Docker 本地运行的规则与站点配置
```

## 设计说明与限制

- 引擎的 `resolve`/`connect` 可注入，单测用假实现做确定性时序验证；
  生产路径用 dnspython（A/AAAA 分查、可指定 DNS 服务器）与原生非阻塞套接字。
- 每个族只取首个地址、各拨一次（按需求）；不实现 RFC 8305 的多地址轮换。
- 每轮所有套接字创建即登记，收尾统一关闭；取消中的"迟到连通"会被记录为
  `succeeded_late` 并关闭。
- 端口预约表在 **API 进程内**：compose 里 api 为单实例单 worker，适用；
  若要扩成多 worker/多副本，预约与冲突检测需要外部协调（如按端口加文件锁、
  或独立的占位进程/服务）。
- 预约的占位套接字设置 `SO_REUSEADDR`，目的是演练结束后能在 TIME_WAIT 期间
  立刻复用同一端口；对**正在监听**该端口的进程（nginx、API 自身等，无论其
  选项如何）绑定仍会失败，冲突可检出。已知盲区：对方也是「只 bind 未 listen
  且设置了 SO_REUSEADDR」的套接字时，内核允许两者共存，冲突检测不到。
- 过期的预约号会保留在内存中一段时间（上限 1000 条，超出后淘汰最旧），
  以便区分 `410`（过期/已关闭）与 `404`（从未存在）。
- 测试需 Linux IPv6 栈（compose 已启用 `enable_ipv6`；本地自测机要有 `::1`）。
- 实测真实站点时，把 `DNS_SERVERS` 环境变量改为内网 DNS（或留空用系统 DNS），
  用 `host` 参数直接探测即可。
