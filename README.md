# 双栈试连 API（内网镜像站 IPv6 实测）

内网升级镜像站开通 IPv6 后，客户端在 Happy Eyeballs 策略下实际会连到哪个地址？
本服务用 FastAPI 提供"试连"接口：对目标做 **A/AAAA 并发解析 + 双族 TCP 建连竞速**，
返回最终选中的地址与两族进展，用于网管实测验证。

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

# 端到端冒烟（docker 全套环境）
docker compose up -d --build
SMOKE_MODE=docker python3 scripts/smoke.py

# 无 Docker 时的本地冒烟（起 mockdns + 目标 + API 后自测，不含 netem 慢建连）
PYTHON=/path/to/python scripts/run_local.sh
```

## 目录结构

```
app/        FastAPI 应用（main.py）+ 竞速引擎（engine.py）+ 预置站点
mockdns/    可控延迟模拟 DNS（按名字/类型配置应答与 delay_ms）
target/     TCP 目标（entrypoint 可按 DELAY_MS 加 netem 延迟）
scripts/    demo.sh（演示请求）、smoke.py（冒烟）、run_local.sh（本地自测）
tests/      引擎单元测试
local/      无 Docker 本地运行的规则与站点配置
```

## 设计说明与限制

- 引擎的 `resolve`/`connect` 可注入，单测用假实现做确定性时序验证；
  生产路径用 dnspython（A/AAAA 分查、可指定 DNS 服务器）与原生非阻塞套接字。
- 每个族只取首个地址、各拨一次（按需求）；不实现 RFC 8305 的多地址轮换。
- 每轮所有套接字创建即登记，收尾统一关闭；取消中的"迟到连通"会被记录为
  `succeeded_late` 并关闭。
- 实测真实站点时，把 `DNS_SERVERS` 环境变量改为内网 DNS（或留空用系统 DNS），
  用 `host` 参数直接探测即可。
