#!/usr/bin/env python3
"""可选极简 TCP 转发桥：供容器单向访问局域网内的 HTTP/SOCKS 代理服务。"""
from __future__ import annotations

import asyncio
import os

LISTEN_HOST = os.getenv("BRIDGE_LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.getenv("BRIDGE_LISTEN_PORT", "7891"))
TARGET_HOST = os.getenv("BRIDGE_TARGET_HOST", "127.0.0.1")
TARGET_PORT = int(os.getenv("BRIDGE_TARGET_PORT", "7891"))


async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def handle(client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter) -> None:
    try:
        target_r, target_w = await asyncio.wait_for(
            asyncio.open_connection(TARGET_HOST, TARGET_PORT), timeout=8.0
        )
    except Exception:
        client_w.close()
        return
    await asyncio.gather(pipe(client_r, target_w), pipe(target_r, client_w))


async def main() -> None:
    srv = await asyncio.start_server(handle, LISTEN_HOST, LISTEN_PORT)
    print(f"Proxy bridge listening {LISTEN_HOST}:{LISTEN_PORT} -> {TARGET_HOST}:{TARGET_PORT}", flush=True)
    async with srv:
        await srv.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
