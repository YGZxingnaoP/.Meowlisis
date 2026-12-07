# -*- coding: utf-8 -*-
"""
ModelScope 模型下载脚本（多线程分块 + 断点续传）。

云端 4090 上目标：4B/2B 模型 1~2 分钟内下完，不把时间耗在下载上。

    python download_modelscope.py --model Qwen/Qwen3.5-2B --out artifacts/models --threads 16
    python download_modelscope.py --model Qwen/Qwen3.5-2B --list-only

没装 modelscope 包也能用：纯 HTTP，Range 分块并发，`os.pwrite` 直接写指定偏移，
每块完成写进 `.state` 文件，中断后只补没下完的块。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "common"))
from _paths import ARTIFACTS_DIR  # noqa: E402

API = "https://modelscope.cn/api/v1/models/{repo}/repo/files?Revision={rev}&Recursive=true"
RESOLVE = "https://modelscope.cn/models/{repo}/resolve/{rev}/{path}"
UA = {"User-Agent": "python-urllib/3.11"}

_print_lock = threading.Lock()


def log(msg: str) -> None:
    with _print_lock:
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def list_files(repo: str, rev: str) -> list:
    with urllib.request.urlopen(API.format(repo=repo, rev=rev), timeout=30) as resp:
        data = json.load(resp)
    return [(f["Path"], int(f.get("Size") or 0)) for f in data["Data"]["Files"]]


def _fetch_range(url: str, start: int, end: int, retries: int = 5) -> bytes:
    """取 [start, end] 闭区间；失败重试。"""
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={**UA, "Range": f"bytes={start}-{end}"})
            with urllib.request.urlopen(req, timeout=90) as resp:
                data = resp.read()
            if len(data) != end - start + 1:
                raise IOError(f"服务端未按 Range 返回：{len(data)} != {end - start + 1}")
            return data
        except Exception as exc:
            last = exc
            time.sleep(1.0 + attempt)
    raise last


def download_file(repo: str, rev: str, name: str, size: int, out_dir: Path,
                  threads: int, chunk_mb: int) -> None:
    target = out_dir / name
    if size and target.exists() and target.stat().st_size == size:
        log(f"跳过 {name}（已完整 {size/2**20:.1f}MB）")
        return
    url = RESOLVE.format(repo=repo, rev=rev, path=name)
    part = target.with_suffix(target.suffix + ".part")
    state_path = Path(str(part) + ".state")

    if not size:
        # 小文件/拿不到大小的，直接单流下
        with urllib.request.urlopen(url, timeout=90) as resp, open(part, "wb") as fp:
            fp.write(resp.read())
        part.replace(target)
        log(f"完成 {name} {target.stat().st_size/2**20:.1f}MB")
        return

    chunk = max(1, chunk_mb) * 1024 * 1024
    chunks = [(i, i * chunk, min(size - 1, (i + 1) * chunk - 1)) for i in range((size + chunk - 1) // chunk)]
    done = set()
    if state_path.exists() and part.exists() and part.stat().st_size == size:
        try:
            done = set(json.loads(state_path.read_text())["done"])
        except Exception:
            done = set()

    fd = os.open(part, os.O_RDWR | os.O_CREAT, 0o644)
    if os.fstat(fd).st_size != size:
        os.ftruncate(fd, size)
        done = set()
    if not done:
        os.ftruncate(fd, size)

    lock = threading.Lock()
    total = len(chunks)
    started = time.time()
    counter = {"bytes": len(done) * chunk, "last": 0.0}

    def work(item):
        idx, start, end = item
        data = _fetch_range(url, start, end)
        os.pwrite(fd, data, start)
        with lock:
            done.add(idx)
            counter["bytes"] += len(data)
            now = time.time()
            if now - counter["last"] >= 5:
                counter["last"] = now
                speed = counter["bytes"] / 2**20 / max(0.1, now - started)
                log(f"  {name} {len(done)}/{total} 块 · {counter['bytes']/2**20:.0f}/{size/2**20:.0f}MB · {speed:.1f}MB/s")
        return idx

    try:
        with ThreadPoolExecutor(max_workers=max(1, threads)) as pool:
            futures = [pool.submit(work, c) for c in chunks if c[0] not in done]
            for fut in as_completed(futures):
                fut.result()
    finally:
        os.close(fd)
        state_path.write_text(json.dumps({"done": sorted(done)}))

    if part.stat().st_size != size:
        raise IOError(f"{name} 大小不符 {part.stat().st_size} != {size}")
    part.replace(target)
    state_path.unlink(missing_ok=True)
    log(f"完成 {name} {size/2**20:.1f}MB，用时 {time.time()-started:.1f}s")


def main() -> None:
    parser = argparse.ArgumentParser(description="ModelScope 多线程下载")
    parser.add_argument("--model", action="append", required=True, help="仓库 id，可重复")
    parser.add_argument("--out", type=Path, default=ARTIFACTS_DIR / "models")
    parser.add_argument("--revision", default="master")
    parser.add_argument("--threads", type=int, default=8, help="每个文件的分块并发数")
    parser.add_argument("--chunk-mb", type=int, default=16, help="分块大小 MB")
    parser.add_argument("--list-only", action="store_true")
    parser.add_argument("--skip-pattern", action="append", default=[],
                        help="跳过包含该子串的文件，如 --skip-pattern .git")
    args = parser.parse_args()

    for repo in args.model:
        files = list_files(repo, args.revision)
        total = sum(size for _, size in files)
        log(f"{repo}：{len(files)} 个文件，共 {total/2**30:.2f}GB")
        if args.list_only:
            for name, size in files:
                log(f"  {name} {size/2**20:.1f}MB")
            continue
        out_dir = args.out / repo.split("/")[-1]
        out_dir.mkdir(parents=True, exist_ok=True)
        big = [(n, s) for n, s in files if s and not any(p in n for p in args.skip_pattern)]
        # 大文件先下，小文件收尾，总体更快
        for name, size in sorted(big, key=lambda x: -x[1]):
            download_file(repo, args.revision, name, size, out_dir, args.threads, args.chunk_mb)
        log(f"{repo} 全部完成 -> {out_dir}")


if __name__ == "__main__":
    main()
