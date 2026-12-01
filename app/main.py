"""内网镜像站双栈试连 API。

网管用于实测：镜像站开通 IPv6 后，客户端（Happy Eyeballs 策略下）
实际会连到哪个地址。覆盖 DNS 解析（A/AAAA 并发）与 TCP 建连竞速。

端点：
- GET  /healthz          健康检查
- GET  /api/sites        列出预置站点
- POST /api/probe        试连（JSON 体：site 或 host/port，timeout_ms 总超时）
- GET  /api/probe        试连（query 参数同上，便于 curl 演示）
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import dns.asyncresolver
import dns.exception
import dns.resolver
from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from engine import DnsNxdomain, DnsTimeout, HappyEyeballsProbe

BASE_DIR = Path(__file__).resolve().parent
PRESETS_FILE = os.environ.get("PRESETS_FILE", str(BASE_DIR / "presets.json"))
DNS_SERVERS = [s.strip() for s in os.environ.get("DNS_SERVERS", "").split(",") if s.strip()]
DNS_PORT = int(os.environ.get("DNS_PORT", "53"))


def _load_presets() -> dict:
    try:
        with open(PRESETS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise RuntimeError(f"预置站点文件格式错误: {PRESETS_FILE}")
    return data


PRESETS = _load_presets()

app = FastAPI(title="双栈试连 API", version="1.0.0")


class ProbeRequest(BaseModel):
    site: str | None = Field(None, description="预置站点名（见 /api/sites）")
    host: str | None = Field(None, description="目标主机名或 IP，优先于 site")
    port: int | None = Field(None, ge=1, le=65535, description="目标端口，默认取站点配置或 80")
    timeout_ms: int = Field(3000, ge=100, le=60000, description="总超时（含 DNS 与建连）")


def make_resolve(lifetime_s: float):
    """构造引擎用的 resolve(host, rdtype) -> list[str]。

    配置了 DNS_SERVERS 则直连指定 DNS（默认 compose 里的 mockdns），
    否则用系统 resolv.conf。异常翻译成引擎约定的类型。
    """
    if DNS_SERVERS:
        resolver = dns.asyncresolver.Resolver(configure=False)
        resolver.nameservers = DNS_SERVERS
        resolver.port = DNS_PORT
    else:
        resolver = dns.asyncresolver.Resolver()  # 系统 DNS
    resolver.lifetime = lifetime_s
    resolver.timeout = lifetime_s

    async def resolve(host: str, rdtype: str) -> list:
        qname = host if host.endswith(".") else host + "."  # 绝对名，避开搜索域
        try:
            answer = await resolver.resolve(qname, rdtype)
        except dns.resolver.NXDOMAIN as e:
            raise DnsNxdomain(str(e)) from e
        except dns.resolver.NoAnswer:
            return []
        except dns.exception.Timeout as e:
            raise DnsTimeout(str(e) or "DNS 查询超时") from e
        return [r.address for r in answer]

    return resolve


def _resolve_target(site: str | None, host: str | None, port: int | None):
    preset: dict = {}
    if site:
        if site not in PRESETS:
            raise HTTPException(
                status_code=404,
                detail=f"未知预置站点 {site!r}，可用: {sorted(PRESETS)}")
        preset = PRESETS[site] or {}
    final_host = host or preset.get("host")
    final_port = port or preset.get("port") or 80
    if not final_host:
        raise HTTPException(status_code=400, detail="必须提供 host 或 site")
    return final_host, int(final_port)


async def _run_probe(host: str, port: int, timeout_ms: int) -> dict:
    probe = HappyEyeballsProbe(
        host,
        port,
        total_timeout_s=timeout_ms / 1000,
        resolve=make_resolve(timeout_ms / 1000),
    )
    return await probe.run()


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/api/sites")
def list_sites():
    return PRESETS


@app.post("/api/probe")
async def probe_post(req: ProbeRequest):
    host, port = _resolve_target(req.site, req.host, req.port)
    return await _run_probe(host, port, req.timeout_ms)


@app.get("/api/probe")
async def probe_get(
    site: str | None = None,
    host: str | None = None,
    port: int | None = Query(None, ge=1, le=65535),
    timeout_ms: int = Query(3000, ge=100, le=60000),
):
    host, port = _resolve_target(site, host, port)
    return await _run_probe(host, port, timeout_ms)
