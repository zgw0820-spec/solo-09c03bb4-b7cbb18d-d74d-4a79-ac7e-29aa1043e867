"""双栈试连引擎（Happy Eyeballs 风格竞速）。

策略（与需求一一对应）：
- 同时查询 A 与 AAAA，各取首个地址；
- 优先试 IPv6；
- 只有 A 先到时，最多等 AAAA ``aaaa_grace_s``（默认 50ms），
  到点或确认没有 AAAA 就拨 IPv4；
- 首拨失败或满 ``hedge_s``（默认 250ms）仍未连通，就用另一族地址补试；
  另一族地址还没查到，则等 DNS 结果到了再拨；
- 总时限内首个 TCP 握手成功即返回所选地址与两族进展；
- 全部失败或超时给出原因；
- 返回不等待落选分支，但本轮所有连接（含迟到才连通的）都要关闭。

``resolve`` / ``connect`` 均可注入，便于用假实现做确定性单测。
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional


# ---------------------------------------------------------------------------
# 可注入的底层操作
# ---------------------------------------------------------------------------

class DnsNxdomain(Exception):
    """域名不存在（NXDOMAIN）。"""


class DnsTimeout(Exception):
    """DNS 查询超时。"""


# resolve(host, rdtype) -> list[str]
#   有记录返回地址列表（引擎取首个）；无记录返回 []；
#   失败抛 DnsNxdomain / DnsTimeout / 其他异常。
ResolveFn = Callable[[str, str], Awaitable[list]]

# connect(family, address, port, registry) -> 套接字对象
#   family 为 "ipv4" / "ipv6"；registry 用于登记本轮创建的所有套接字，
#   以便结束时统一关闭（含迟到连通的）。
ConnectFn = Callable[[str, str, int, set], Awaitable[object]]


async def default_connect(family: str, address: str, port: int, registry: set):
    """真实 TCP 建连。

    套接字创建即登记；失败或被取消即自行关闭并从登记中移除；
    成功的套接字留在登记表里，由引擎收尾统一关闭。
    """
    fam = socket.AF_INET6 if family == "ipv6" else socket.AF_INET
    sock = socket.socket(fam, socket.SOCK_STREAM)
    sock.setblocking(False)
    registry.add(sock)
    loop = asyncio.get_running_loop()
    try:
        await loop.sock_connect(sock, (address, port))
    except BaseException:
        try:
            sock.close()
        finally:
            registry.discard(sock)
        raise
    return sock


# ---------------------------------------------------------------------------
# 结果记录
# ---------------------------------------------------------------------------

@dataclass
class DnsOutcome:
    family: str
    status: str = "pending"  # pending/ok/nodata/nxdomain/dns_timeout/dns_error/cancelled/skipped
    address: Optional[str] = None
    elapsed_ms: Optional[float] = None
    detail: Optional[str] = None

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "address": self.address,
            "elapsed_ms": self.elapsed_ms,
            "detail": self.detail,
        }


@dataclass
class Attempt:
    family: str
    address: str
    started_ms: float
    status: str = "running"  # running/success/succeeded_late/failed/cancelled
    finished_ms: Optional[float] = None
    detail: Optional[str] = None
    sock: object = field(default=None, repr=False, compare=False)

    def as_dict(self) -> dict:
        return {
            "family": self.family,
            "address": self.address,
            "status": self.status,
            "started_ms": self.started_ms,
            "finished_ms": self.finished_ms,
            "detail": self.detail,
        }


# ---------------------------------------------------------------------------
# 引擎
# ---------------------------------------------------------------------------

class HappyEyeballsProbe:
    def __init__(
        self,
        host: str,
        port: int,
        *,
        total_timeout_s: float,
        resolve: ResolveFn,
        connect: ConnectFn = default_connect,
        aaaa_grace_s: float = 0.05,
        hedge_s: float = 0.25,
    ):
        self.host = host
        self.port = port
        self.total_timeout_s = total_timeout_s
        self.resolve = resolve
        self.connect = connect
        self.aaaa_grace_s = aaaa_grace_s
        self.hedge_s = hedge_s

        self.registry: set = set()  # 本轮创建过的全部套接字（收尾统一关闭）
        self.dns = {"ipv4": DnsOutcome("ipv4"), "ipv6": DnsOutcome("ipv6")}
        self.attempts: list[Attempt] = []
        self.dial_tasks: dict[str, asyncio.Task] = {}
        self.task_kind: dict[asyncio.Task, tuple] = {}
        self.all_tasks: set[asyncio.Task] = set()

        self.winner: Optional[Attempt] = None
        self.reason: Optional[str] = None
        self.detail: Optional[str] = None

        self.aaaa_grace_at: Optional[float] = None  # A 先到时 AAAA 的宽限截止
        self.hedge_at: Optional[float] = None       # 首拨的 250ms 补试时刻
        self.backup_pending = False                 # 另一族地址未到、拿到再拨

        self._t0: float = 0.0
        self._finished_ms: float = 0.0

    # ------------------------------------------------------------------ 主流程

    async def run(self) -> dict:
        loop = asyncio.get_running_loop()
        self._t0 = loop.time()
        deadline = self._t0 + self.total_timeout_s

        literal_family = self._ip_literal()
        if literal_family is not None:
            other = "ipv6" if literal_family == "ipv4" else "ipv4"
            self.dns[literal_family] = DnsOutcome(
                literal_family, "ok", self.host, 0.0, "目标为 IP 字面量，无需解析")
            self.dns[other] = DnsOutcome(
                other, "skipped", None, 0.0, "目标为 IP 字面量，未查询")
        else:
            for fam, rdtype in (("ipv4", "A"), ("ipv6", "AAAA")):
                t = asyncio.create_task(
                    self._resolve_family(fam, rdtype), name=f"dns-{rdtype}")
                self.task_kind[t] = ("dns", fam)
                self.all_tasks.add(t)

        while True:
            now = loop.time()
            if self.winner is None and self.reason is None and now >= deadline:
                self.reason = "total_timeout"
                self.detail = (
                    f"总时限 {self.total_timeout_s * 1000:.0f}ms 内未完成任何 TCP 握手；"
                    + self._progress_summary())
                break
            self._decide(now)
            if self.winner is not None or self.reason is not None:
                break
            now = loop.time()
            timers = [deadline]
            if self.aaaa_grace_at is not None:
                timers.append(self.aaaa_grace_at)
            if self.hedge_at is not None:
                timers.append(self.hedge_at)
            wait_s = max(0.0, min(timers) - now)
            if not self.all_tasks:
                # 无任务可等、只剩计时器（正常逻辑不会走到，防御性处理）
                if wait_s > 0:
                    await asyncio.sleep(wait_s)
                continue
            done, _ = await asyncio.wait(
                self.all_tasks, timeout=wait_s,
                return_when=asyncio.FIRST_COMPLETED)
            self._process_done(done)

        await self._cleanup()
        self._finished_ms = self._ms(loop.time())
        return self._report()

    # ------------------------------------------------------------------ 决策

    def _decide(self, now: float) -> None:
        a = self.dns["ipv4"]
        aaaa = self.dns["ipv6"]

        # 1) 尚未开拨：决定首拨哪一族
        if not self.attempts:
            if aaaa.status == "ok":
                self._start_dial("ipv6", now)                      # 优先 IPv6
            elif a.status == "ok" and aaaa.status != "pending":
                self._start_dial("ipv4", now)                      # 确认没有 AAAA
            elif a.status == "ok" and aaaa.status == "pending":
                if self.aaaa_grace_at is None:
                    self.aaaa_grace_at = now + self.aaaa_grace_s   # 最多等 50ms
                elif now >= self.aaaa_grace_at:
                    self._start_dial("ipv4", now)                  # 宽限到点
            elif a.status != "pending" and aaaa.status != "pending":
                self.reason = "dns_failed"
                self.detail = (
                    "两族 DNS 均未取得地址："
                    f"A={a.status}（{a.detail}），AAAA={aaaa.status}（{aaaa.detail}）")
            if self.attempts:
                self.hedge_at = now + self.hedge_s
                self.aaaa_grace_at = None
            return

        # 2) 已有首拨：失败或满 250ms 未连通 → 补试另一族（地址未到则等它到了再拨）
        if len(self.attempts) == 1:
            first = self.attempts[0]
            other = "ipv6" if first.family == "ipv4" else "ipv4"
            other_dns = self.dns[other]
            first_running = first.family in self.dial_tasks
            if first.status == "failed" or (
                first_running and self.hedge_at is not None and now >= self.hedge_at
            ):
                self.backup_pending = True
                self.hedge_at = None
            if self.backup_pending and other_dns.status != "pending":
                self.backup_pending = False
                if other_dns.status == "ok":
                    self._start_dial(other, now)

        # 3) 终局判定：没有在途拨号，也不会再有新地址
        if not self.dial_tasks and self.winner is None and self.reason is None:
            can_progress = any(
                not any(at.family == fam for at in self.attempts)
                and self.dns[fam].status in ("pending", "ok")
                for fam in ("ipv4", "ipv6")
            )
            if not can_progress:
                if self.attempts:
                    self.reason = "all_attempts_failed"
                    parts = [
                        f"{at.family}→{at.address}:{self.port} 失败（{at.detail}）"
                        for at in self.attempts if at.status == "failed"
                    ]
                    self.detail = "；".join(parts) or "所有拨号均未成功"
                else:
                    self.reason = "dns_failed"
                    self.detail = (
                        "两族 DNS 均未取得地址："
                        f"A={a.status}（{a.detail}），AAAA={aaaa.status}（{aaaa.detail}）")

    # ------------------------------------------------------------------ 子任务

    async def _resolve_family(self, family: str, rdtype: str) -> DnsOutcome:
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            addrs = await self.resolve(self.host, rdtype)
        except asyncio.CancelledError:
            raise
        except DnsNxdomain as e:
            return DnsOutcome(family, "nxdomain", None, self._ms(started),
                              str(e) or "域名不存在")
        except DnsTimeout as e:
            return DnsOutcome(family, "dns_timeout", None, self._ms(started),
                              str(e) or "DNS 查询超时")
        except Exception as e:  # noqa: BLE001 - 如实记录为 dns_error
            return DnsOutcome(family, "dns_error", None, self._ms(started),
                              f"{type(e).__name__}: {e}")
        if addrs:
            return DnsOutcome(family, "ok", str(addrs[0]), self._ms(started),
                              f"取得 {len(addrs)} 个地址，使用首个")
        return DnsOutcome(family, "nodata", None, self._ms(started),
                          "查询成功但无该类型记录")

    def _start_dial(self, family: str, now: float) -> None:
        addr = self.dns[family].address
        att = Attempt(family, addr, started_ms=self._ms(now))
        self.attempts.append(att)
        t = asyncio.create_task(self._dial(att), name=f"dial-{family}")
        self.dial_tasks[family] = t
        self.task_kind[t] = ("dial", family)
        self.all_tasks.add(t)

    async def _dial(self, att: Attempt) -> None:
        loop = asyncio.get_running_loop()
        try:
            sock = await self.connect(att.family, att.address, self.port, self.registry)
        except asyncio.CancelledError:
            att.status = "cancelled"
            att.finished_ms = self._ms(loop.time())
            att.detail = "已取消（另一族先连通或本轮结束）"
            raise
        except Exception as e:  # noqa: BLE001 - 拨号失败是正常结果
            att.status = "failed"
            att.finished_ms = self._ms(loop.time())
            att.detail = f"{type(e).__name__}: {e}"
            return
        att.status = "success"
        att.finished_ms = self._ms(loop.time())
        att.sock = sock

    # -------------------------------------------------------------- 事件处理

    def _process_done(self, done: set) -> None:
        for t in done:
            self.all_tasks.discard(t)
            kind = self.task_kind.get(t)
            if kind is None:
                continue
            what, fam = kind
            if what == "dns":
                if t.cancelled():
                    if self.dns[fam].status == "pending":
                        self.dns[fam] = DnsOutcome(fam, "cancelled", None, None,
                                                   "本轮结束时仍在查询")
                elif t.exception() is not None:
                    self.dns[fam] = DnsOutcome(fam, "dns_error", None, None,
                                               str(t.exception()))
                else:
                    self.dns[fam] = t.result()
            else:
                self.dial_tasks.pop(fam, None)
                if not t.cancelled() and t.exception() is not None:
                    att = self._attempt_of(fam)
                    if att is not None and att.status == "running":
                        att.status = "failed"
                        att.detail = f"内部错误: {t.exception()}"
        # 同一批可能完成多个成功拨号：取完成时间最早者，其余记为迟到连通
        if self.winner is None:
            succ = [a for a in self.attempts if a.status == "success"]
            if succ:
                succ.sort(key=lambda a: a.finished_ms)
                self.winner = succ[0]
                for a in succ[1:]:
                    a.status = "succeeded_late"
                    a.detail = "迟到连通，已关闭"

    # ------------------------------------------------------------------ 收尾

    async def _cleanup(self) -> None:
        # 取消落选分支与未完成的 DNS，响应不等待它们自然结束
        for t in list(self.all_tasks):
            t.cancel()
        if self.all_tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*self.all_tasks, return_exceptions=True),
                    timeout=1.0)
            except asyncio.TimeoutError:
                pass
        # 收尾窗口内落地的 DNS 结果 / 迟到连通，如实记录
        for t in list(self.all_tasks):
            kind = self.task_kind.get(t)
            if kind is None or not t.done():
                continue
            what, fam = kind
            if what == "dns":
                if t.cancelled():
                    if self.dns[fam].status == "pending":
                        self.dns[fam] = DnsOutcome(fam, "cancelled", None, None,
                                                   "响应返回前已取消")
                elif t.exception() is None and self.dns[fam].status == "pending":
                    self.dns[fam] = t.result()
            else:
                self.dial_tasks.pop(fam, None)
                att = self._attempt_of(fam)
                if att is None:
                    continue
                if att.status == "success" and att is not self.winner:
                    att.status = "succeeded_late"   # 迟到连通
                    att.detail = "迟到连通，已关闭"
                elif att.status == "running":
                    att.status = "cancelled"
                    att.detail = "响应返回前已取消并关闭"
        # 关闭本轮所有登记过的套接字：胜者、迟到连通者、漏网者，一个不留
        for s in list(self.registry):
            try:
                s.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响收尾
                pass
        self.registry.clear()
        self.all_tasks.clear()

    # ------------------------------------------------------------------ 报告

    def _report(self) -> dict:
        selected = None
        if self.winner is not None:
            selected = {
                "family": self.winner.family,
                "address": self.winner.address,
                "connected_ms": self.winner.finished_ms,
            }
        attempts = []
        for at in self.attempts:
            d = at.as_dict()
            if at is self.winner and not d["detail"]:
                d["detail"] = "握手成功，本轮连接已关闭"
            attempts.append(d)
        return {
            "ok": self.winner is not None,
            "host": self.host,
            "port": self.port,
            "selected": selected,
            "reason": self.reason,
            "detail": self.detail,
            "elapsed_ms": self._finished_ms,
            "dns": {fam: o.as_dict() for fam, o in self.dns.items()},
            "attempts": attempts,
            "policy": {
                "aaaa_grace_ms": round(self.aaaa_grace_s * 1000),
                "hedge_ms": round(self.hedge_s * 1000),
                "total_timeout_ms": round(self.total_timeout_s * 1000),
            },
        }

    def _progress_summary(self) -> str:
        parts = []
        for fam in ("ipv4", "ipv6"):
            o = self.dns[fam]
            parts.append(f"{fam} DNS={o.status}")
        for at in self.attempts:
            parts.append(f"{at.family} 拨号={at.status}")
        return "，".join(parts) if parts else "尚无进展"

    # ------------------------------------------------------------------ 工具

    def _ip_literal(self) -> Optional[str]:
        try:
            ip = ipaddress.ip_address(self.host.strip("[]"))
        except ValueError:
            return None
        return "ipv6" if ip.version == 6 else "ipv4"

    def _attempt_of(self, family: str) -> Optional[Attempt]:
        for at in self.attempts:
            if at.family == family:
                return at
        return None

    def _ms(self, ts: float) -> float:
        return round((ts - self._t0) * 1000, 2)
