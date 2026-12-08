#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓取中文星露谷 Wiki（wiki.biligame.com/stardewvalley）全部条目正文。

产出 datasets/wiki_raw/pages.jsonl 与 index.json；按标题并发单页抓取，失败退避，
支持断点续跑（已抓标题自动跳过）。
"""
from __future__ import annotations

import argparse
import concurrent.futures
import html
import json
import re
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

API = "https://wiki.biligame.com/stardewvalley/api.php"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) MeowlisisWikiCrawler/1.0"


def api(params: Dict[str, Any], retries: int = 5) -> Dict[str, Any]:
    url = API + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    last: Optional[Exception] = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(2.0 * (attempt + 1))
    raise RuntimeError(f"wiki API 失败 {url[:160]}: {last}")


def list_all_pages() -> List[str]:
    titles: List[str] = []
    cont: Dict[str, Any] = {}
    while True:
        params = {"action": "query", "list": "allpages", "apnamespace": 0,
                  "aplimit": 500, "format": "json", "formatversion": 2}
        params.update(cont)
        data = api(params)
        titles.extend(p["title"] for p in data["query"]["allpages"])
        if "continue" not in data:
            break
        cont = {k: v for k, v in data["continue"].items() if k != "continue"}
        time.sleep(0.4)
    return titles


def fetch_one(title: str) -> Optional[Dict[str, Any]]:
    data = api({"action": "parse", "page": title, "prop": "wikitext",
                "format": "json", "formatversion": 2, "redirects": 1})
    parsed = data.get("parse") or {}
    content = parsed.get("wikitext")
    if not isinstance(content, str):
        return None
    return {"title": parsed.get("title") or title, "pageid": parsed.get("pageid"), "wikitext": content}


def to_text(wikitext: str) -> str:
    text = wikitext
    text = re.sub(r"<ref[^>]*>.*?</ref>", "", text, flags=re.S)
    text = re.sub(r"<[^>]+>", "", text)
    for _ in range(4):
        text = re.sub(r"\{\{[^{}]*\}\}", "", text)
    text = re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]", r"\1", text)
    text = re.sub(r"\[https?://[^\s\]]+\s*([^\]]*)\]", r"\1", text)
    text = re.sub(r"''+", "", text)
    text = re.sub(r"^[=]+\s*(.*?)\s*[=]+$", r"\1", text, flags=re.M)
    text = re.sub(r"\[\[(?:File|文件|Image):[^\]]*\]\]", "", text, flags=re.I)
    text = html.unescape(text)
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("Category:", "分类:")):
            continue
        lines.append(line)
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="抓取 biligame 星露谷 Wiki 全部条目")
    parser.add_argument("--out-dir", type=Path,
                        default=Path(__file__).resolve().parents[2] / "datasets" / "wiki_raw")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--sleep", type=float, default=0.25)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--max-pages", type=int, default=0)
    parser.add_argument("--titles-file", type=Path, default=None, help="只抓文件里的标题（每行一个）")
    args = parser.parse_args()
    args.out_dir.mkdir(parents=True, exist_ok=True)

    path = args.out_dir / "pages.jsonl"
    done: Dict[str, Dict[str, Any]] = {}
    if args.resume and path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                done[row["title"]] = row
        print(f"[wiki] 续跑：已有 {len(done)} 条", flush=True)

    titles = ([line.strip() for line in args.titles_file.read_text(encoding="utf-8").splitlines() if line.strip()]
              if args.titles_file else list_all_pages())
    todo = [t for t in titles if t not in done]
    if args.max_pages:
        todo = todo[: args.max_pages]
    print(f"[wiki] 条目 {len(titles)}，待抓 {len(todo)}", flush=True)

    lock = threading.Lock()
    failed: List[str] = []
    mode = "a" if done else "w"
    f = path.open(mode, encoding="utf-8")
    started = time.time()
    finished = 0

    def worker(title: str) -> None:
        nonlocal finished
        time.sleep(args.sleep)
        try:
            page = fetch_one(title)
        except RuntimeError as exc:
            with lock:
                failed.append(f"{title}: {exc}")
            return
        if page is None:
            return
        text = to_text(page["wikitext"])
        if len(text.strip()) < 20:
            return
        row = {"title": page["title"], "pageid": page["pageid"],
               "wikitext": page["wikitext"], "text": text}
        with lock:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            f.flush()
            done[row["title"]] = row
            finished += 1
            if finished % 100 == 0:
                rate = finished / max(1.0, time.time() - started)
                print(f"[wiki] 新增 {finished}/{len(todo)}，{rate:.1f} 页/秒，失败 {len(failed)}", flush=True)

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(worker, todo))
    f.close()

    rows = list(done.values())
    index = {
        "source": "https://wiki.biligame.com/stardewvalley",
        "fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "pages": len(rows),
        "wikitext_chars": sum(len(r["wikitext"]) for r in rows),
        "text_chars": sum(len(r["text"]) for r in rows),
        "failed": failed,
    }
    (args.out_dir / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(index, ensure_ascii=False, indent=2)[:1000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
