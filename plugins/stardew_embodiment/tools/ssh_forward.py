# -*- coding: utf-8 -*-
"""本地端口转发：把 127.0.0.1:<local> 转发到云端 <host>:<remote>（paramiko，无外部依赖）。

    python tools/ssh_forward.py --local 8090 --remote 8089

局域网/公网连不上时插件仍用本机服务，所以这个脚本是可选的加速通道。
"""
from __future__ import annotations

import argparse
import os
import select
import socket
import sys
import threading
import time

import paramiko


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=os.environ.get("CLOUD_HOST", ""))
    ap.add_argument("--port", type=int, default=int(os.environ.get("CLOUD_PORT", "22")))
    ap.add_argument("--user", default=os.environ.get("CLOUD_USER", "root"))
    ap.add_argument("--password", default=os.environ.get("CLOUD_PASS", ""))
    ap.add_argument("--local", type=int, default=8090)
    ap.add_argument("--remote", type=int, default=8089)
    ap.add_argument("--remote-host", default="127.0.0.1")
    args = ap.parse_args()
    if not args.host:
        print("missing CLOUD_HOST", file=sys.stderr)
        return 2

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(args.host, port=args.port, username=args.user, password=args.password,
                   timeout=20, banner_timeout=20, auth_timeout=20)
    transport = client.get_transport()
    assert transport is not None
    transport.set_keepalive(30)

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", args.local))
    server.listen(16)
    print(f"[forward] 127.0.0.1:{args.local} -> {args.remote_host}:{args.remote} (via {args.host})", flush=True)

    def handle(conn: socket.socket) -> None:
        try:
            chan = transport.open_channel(
                "direct-tcpip", (args.remote_host, args.remote), conn.getpeername()
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[forward] open_channel failed: {exc}", flush=True)
            conn.close()
            return
        if chan is None:
            conn.close()
            return

        def pump(src, dst):
            try:
                while True:
                    data = src.recv(4096)
                    if not data:
                        break
                    dst.sendall(data)
            except Exception:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except Exception:
                    pass

        t = threading.Thread(target=pump, args=(chan, conn), daemon=True)
        t.start()
        pump(conn, chan)
        t.join(timeout=5)
        try:
            chan.close()
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass

    while True:
        try:
            conn, _ = server.accept()
        except OSError:
            break
        threading.Thread(target=handle, args=(conn,), daemon=True).start()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
