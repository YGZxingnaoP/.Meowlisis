# -*- coding: utf-8 -*-
"""多线程下载 llama.cpp Windows CUDA 预编译包。"""
from __future__ import annotations

import concurrent.futures as cf
import os
import sys
import time
import urllib.request
from pathlib import Path

BASE = "https://github.com/ggml-org/llama.cpp/releases/download/b13030/"
FILES = ["llama-b13030-bin-win-cuda-13.5-x64.zip", "cudart-llama-bin-win-cuda-13.5-x64.zip"]
DEST = Path(r"D:\.Meowlisis\plugins\stardew_embodiment\tools\llama.cpp")
THREADS = 16
CHUNK = 8 * 1024 * 1024


def size_of(url: str) -> int:
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return int(resp.headers.get("Content-Length") or 0)


def fetch_range(url: str, path: Path, start: int, end: int) -> int:
    req = urllib.request.Request(
        url, headers={"Range": f"bytes={start}-{end}", "User-Agent": "Mozilla/5.0"}
    )
    got = 0
    with urllib.request.urlopen(req, timeout=120) as resp:
        with open(path, "r+b") as fh:
            fh.seek(start)
            while True:
                block = resp.read(1024 * 256)
                if not block:
                    break
                fh.write(block)
                got += len(block)
    return got


def download(name: str) -> None:
    url = BASE + name
    out = DEST / name
    total = size_of(url)
    print(f"[dl] {name} {total/1e6:.1f} MB", flush=True)
    with open(out, "wb") as fh:
        fh.truncate(total)
    ranges = [(s, min(s + CHUNK - 1, total - 1)) for s in range(0, total, CHUNK)]
    t0 = time.time()
    done = 0
    with cf.ThreadPoolExecutor(max_workers=THREADS) as pool:
        futures = [pool.submit(fetch_range, url, out, s, e) for s, e in ranges]
        for fut in cf.as_completed(futures):
            done += fut.result()
            pct = done / total * 100
            speed = done / 1e6 / max(0.1, time.time() - t0)
            print(f"  {pct:5.1f}%  {done/1e6:7.1f}/{total/1e6:.1f} MB  {speed:5.1f} MB/s", flush=True)
    print(f"[dl] done {name} in {time.time()-t0:.0f}s", flush=True)


DEST.mkdir(parents=True, exist_ok=True)
for f in FILES:
    if (DEST / f).exists() and (DEST / f).stat().st_size > 1_000_000:
        print("[dl] skip existing", f, flush=True)
        continue
    download(f)
print("ALL DONE")
