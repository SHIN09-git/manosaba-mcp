"""Read new co-detective records from this computer. Ctrl+C stops the client."""

from __future__ import annotations

import argparse
import json
import time

import httpx

from manosaba_mcp.config import Settings


def events(lines):
    """Yield complete SSE events only. A dropped connection can replay an unfinished one."""
    kind = cursor = ""
    body = []
    for line in lines:
        if not line:
            if kind == "reset":
                raise SystemExit("案件已切换。请清空旧案上下文，再重新订阅。")
            if kind == "record" and cursor and body:
                yield cursor, json.loads("\n".join(body))
            kind = cursor = ""
            body = []
        elif line.startswith("id:"):
            cursor = line[3:].strip()
        elif line.startswith("event:"):
            kind = line[6:].strip()
        elif line.startswith("data:"):
            body.append(line[5:].lstrip(" "))


def subscribe(cfg: Settings, after=None):
    headers = {"Authorization": "Bearer " + cfg.token}
    with httpx.Client(base_url=cfg.url, headers=headers, timeout=35, trust_env=False) as client:
        if after in (None, "0"):
            try:
                first = client.get("/v1/sync", params={"limit": 1}).raise_for_status().json()
            except httpx.HTTPError as exc:
                raise SystemExit("请检查服务和本地 API 令牌。") from exc
            after = f"{first['case_id']}:0" if after == "0" else first["cursor"]
        delay = 1
        while True:
            try:
                with client.stream("GET", "/v1/stream", headers={"Last-Event-ID": after}) as resp:
                    if resp.status_code == 409:
                        raise SystemExit("案件已切换。请清空旧案上下文，再重新订阅。")
                    if resp.status_code != 200:
                        raise SystemExit(f"HTTP {resp.status_code}，请检查令牌和游标。")
                    for cursor, record in events(resp.iter_lines()):
                        yield cursor, record
                        after = cursor
                        delay = 1
            except httpx.TransportError:
                pass
            time.sleep(delay)
            delay = min(delay * 2, 15)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="订阅本机同席手记")
    parser.add_argument("--after", help="默认只读新增，0 从本案第一条开始，也可传 1:12")
    parser.add_argument("--port", type=int, default=31040)
    args = parser.parse_args()
    try:
        for position, item in subscribe(Settings(port=args.port), args.after):
            print(position, item["kind"], item["speaker"], item["text"], flush=True)
    except KeyboardInterrupt:
        pass
