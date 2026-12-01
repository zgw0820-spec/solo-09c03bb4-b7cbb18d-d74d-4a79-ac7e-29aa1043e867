"""试连目标：在 IPv4 + IPv6 上监听同一端口，接受连接即满足。

试连只关心 TCP 握手是否完成，因此服务端接受后简单读一点数据就关闭。
慢建连场景由容器启动脚本用 tc netem 在网卡上加延迟实现（见 entrypoint.sh）。
"""

import asyncio
import os
import socket

PORT = int(os.environ.get("PORT", "80"))
BIND_V4 = os.environ.get("BIND_V4", "1") != "0"
BIND_V6 = os.environ.get("BIND_V6", "1") != "0"


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    peer = writer.get_extra_info("peername")
    print(f"[target] connection from {peer}", flush=True)
    try:
        await asyncio.wait_for(reader.read(64), timeout=5)
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


def make_listen_sockets(port: int):
    socks = []
    if BIND_V4:
        s4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s4.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s4.bind(("0.0.0.0", port))
        s4.listen(128)
        s4.setblocking(False)
        socks.append(s4)
    if BIND_V6:
        try:
            s6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            s6.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            s6.bind(("::", port))
            s6.listen(128)
            s6.setblocking(False)
            socks.append(s6)
        except OSError as e:
            print(f"[target] IPv6 listen failed: {e}", flush=True)
    return socks


async def main():
    servers = [
        await asyncio.start_server(handle, sock=s) for s in make_listen_sockets(PORT)
    ]
    print(f"[target] listening on port {PORT} ({len(servers)} sockets)", flush=True)
    await asyncio.gather(*(s.serve_forever() for s in servers))


if __name__ == "__main__":
    asyncio.run(main())
