"""可控延迟的模拟 DNS 服务器（UDP），用于重现慢解析场景。

规则来自 RULES_FILE（JSON）：
{
  "name.probe.test": {
    "A":    {"addrs": ["172.30.0.10"], "delay_ms": 0},
    "AAAA": {"addrs": ["fd00:probe::10"], "delay_ms": 200}
  }
}
- addrs 为空列表 → NODATA（NOERROR 空应答）；
- "rcode": "NXDOMAIN" → 域名不存在；
- 未配置的名字 → NXDOMAIN；名字存在但类型未配置 → NODATA；
- delay_ms 按查询类型分别控制应答延迟。
"""

import asyncio
import json
import os
import time

import dns.flags
import dns.message
import dns.rcode
import dns.rdatatype
import dns.rrset

HERE = os.path.dirname(os.path.abspath(__file__))
RULES_FILE = os.environ.get("RULES_FILE", os.path.join(HERE, "rules.json"))
LISTEN_HOST = os.environ.get("LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "53"))

with open(RULES_FILE, encoding="utf-8") as f:
    RULES = json.load(f)


def log(msg: str) -> None:
    print(f"[mockdns {time.strftime('%H:%M:%S')}] {msg}", flush=True)


class DnsProtocol(asyncio.DatagramProtocol):
    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        asyncio.create_task(self.safe_handle(data, addr))

    async def safe_handle(self, data, addr):
        try:
            await self.handle(data, addr)
        except Exception as e:  # noqa: BLE001 - 测试工具，记录即可
            log(f"handle error: {type(e).__name__}: {e}")

    async def handle(self, data, addr):
        try:
            query = dns.message.from_wire(data)
            q = query.question[0]
            qname = str(q.name).rstrip(".").lower()
            qtype = dns.rdatatype.to_text(q.rdtype)
        except Exception:
            return
        resp = dns.message.make_response(query)
        resp.flags |= dns.flags.RA
        rule = RULES.get(qname)
        if rule is None:
            resp.set_rcode(dns.rcode.NXDOMAIN)
            log(f"{qname} {qtype} <- {addr[0]} -> NXDOMAIN")
        elif qtype not in ("A", "AAAA"):
            resp.set_rcode(dns.rcode.NOTIMP)
            log(f"{qname} {qtype} -> NOTIMP")
        else:
            r = rule.get(qtype) or {"addrs": []}
            delay_ms = int(r.get("delay_ms", 0))
            if delay_ms > 0:
                await asyncio.sleep(delay_ms / 1000)
            if r.get("rcode") == "NXDOMAIN":
                resp.set_rcode(dns.rcode.NXDOMAIN)
                log(f"{qname} {qtype} -> NXDOMAIN (delay {delay_ms}ms)")
            else:
                addrs = r.get("addrs", [])
                if addrs:
                    resp.answer.append(
                        dns.rrset.from_text(str(q.name), 60, "IN", qtype, *addrs))
                log(f"{qname} {qtype} -> {addrs or 'NODATA'} (delay {delay_ms}ms)")
        self.transport.sendto(resp.to_wire(), addr)


async def main():
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(
        DnsProtocol, local_addr=(LISTEN_HOST, LISTEN_PORT))
    log(f"listening on {LISTEN_HOST}:{LISTEN_PORT}/udp, {len(RULES)} names from {RULES_FILE}")
    try:
        await asyncio.Future()
    finally:
        transport.close()


if __name__ == "__main__":
    asyncio.run(main())
