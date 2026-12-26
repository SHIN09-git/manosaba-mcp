from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import webbrowser
from dataclasses import replace
from pathlib import Path

from .config import DEFAULT_PORT, Settings


def use_profile_temp(home: Path):
    """Only affect this server and its CLI children, never the system temp directory."""
    folder = home / "tmp"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in ("TMPDIR", "TEMP", "TMP"):
        os.environ[name] = str(folder)
    tempfile.tempdir = str(folder)


def prepare_demo(ledger):
    from .models import Guess, NewCase, Note, Observation

    ledger.switch(NewCase(title="练习 · 雨夜放映室"))
    for speaker, text, kind in [
        ("阿穗", "散场时雨还很大。我留在门厅，听见放映室的钟敲了九下。", "line"),
        ("老陈", "上个月那口钟就停了。修表的师傅昨天才来，把钟芯拆走了。", "testimony"),
        ("勘察记录", "钟面停在八点四十，钟壳里只剩下一根垂着的铜丝。", "evidence"),
        ("阿穗", "我没有上楼。钟声是从楼梯那头传来的，隔了一会儿又响了一遍。", "testimony"),
        ("前台小祁", "那天的影片里有一段报时声，预告片里也用过。", "line"),
        ("放映清单", "最后一场 20:48 结束。21:00 有一次音响测试，值班人一栏没有签名。", "evidence"),
        ("老陈", "测试用的磁带平时放在抽屉里。钥匙？小祁和我各有一把。", "line"),
    ]:
        ledger.observe(Observation(visible=True, text=text, speaker=speaker, kind=kind), "player")
    ledger.note(Note(kind="conflict", text="钟芯已拆，阿穗听见的九声钟响从哪里来？", refs=[1, 3]))
    ledger.note(
        Note(kind="hypothesis", text="也许有人重放了预告片。还要核对音响测试的内容。", refs=[5, 6])
    )
    ledger.note(Note(kind="question", text="谁在九点做过音响测试？", refs=[6]), "player")
    ledger.seal(
        Guess(suspect="未知", method="可能使用放映室的录音", motive="制造时间错觉", confidence=55),
        "partner",
    )


def open_panel(settings, demo=False):
    from .auth import make_ticket

    suffix = "" if demo else "#" + make_ticket(settings.home)
    webbrowser.open(settings.url + "/" + suffix, new=2)


def existing(settings):
    import httpx

    try:
        with httpx.Client(trust_env=False, timeout=1) as client:
            r = client.get(settings.url + "/health")
            return r.json() if r.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        return {}


def serve(settings, args):
    import uvicorn

    from .web import create_app

    live = existing(settings)
    if live.get("name") == "manosaba-mcp":
        if bool(live.get("demo")) != args.demo:
            raise SystemExit("端口已有另一种模式的服务。请更换 --port。")
        if args.open:
            open_panel(settings, args.demo)
        print(f"同席正在运行  {settings.url}")
        return
    opener = (lambda: open_panel(settings, args.demo)) if args.open else None
    app = create_app(settings, watch=args.watch, demo=args.demo, on_ready=opener)
    if args.demo:
        prepare_demo(app.state.ledger)
    print(f"同席  {settings.url}    按 Ctrl+C 停止服务")
    print("练习模式，不读取游戏或真实案件。" if args.demo else f"本机数据  {settings.home}")
    if settings.service and not args.demo:
        print(f"已启用可选模型 {settings.service}，主动提问可能计费。")
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=settings.port,
        access_log=False,
        log_level="warning",
        proxy_headers=False,
        timeout_graceful_shutdown=4,
    )


def doctor(settings):
    import asyncio
    import importlib.metadata as md

    from .capture import game_window
    from .mcp_server import build_server
    from .store import Ledger

    ledger = Ledger(settings.db)
    tools = asyncio.run(build_server(ledger).list_tools())
    print(
        f"Python {sys.version.split()[0]} | MCP {md.version('mcp')} | "
        + ", ".join(t.name for t in tools)
    )
    print("案件库可读写", settings.home)
    print("面板运行中" if existing(settings).get("name") == "manosaba-mcp" else "面板未启动")
    if os.name == "nt":
        import windows_capture  # noqa: F401

        from .ocr import Reader

        Reader()
        print(
            "本地 OCR 已加载。",
            "已发现游戏。" if game_window() else "未发现可见游戏窗口，可稍后启动。",
        )
    else:
        print("当前平台可使用 MCP、手动记录与 API。自动截图需要 Windows。")


def main():
    parser = argparse.ArgumentParser(prog="manosaba", description="同席 · 魔裁盲玩搭档")
    parser.add_argument("--home", type=Path, help="本机数据目录")
    sub = parser.add_subparsers(dest="cmd", required=False)
    sub.add_parser("stdio", help="本机 MCP。仅读取玩家启用的采集结果")
    run = sub.add_parser("serve", help="启动本机面板、HTTP MCP 和 REST API")
    run.add_argument("--watch", action="store_true", help="启动时等待游戏窗口")
    run.add_argument("--open", action="store_true", help="用一次性链接打开玩家面板")
    run.add_argument("--service", help="启用本机清单中的模型服务 ID，仅在主动提问时调用")
    run.add_argument("--demo", action="store_true", help="使用临时案件练习，不接触游戏和真实数据")
    for p in (
        run,
        sub.add_parser("open", help="重新打开本机面板"),
        sub.add_parser("doctor", help="检查安装与识别环境"),
    ):
        p.add_argument("--port", type=int, default=None)
    sub.add_parser("config", help="显示本机 MCP 配置示例，不含密钥")
    args = parser.parse_args()
    demo = getattr(args, "demo", False)
    port = getattr(args, "port", None) or (DEFAULT_PORT + 1 if demo else DEFAULT_PORT)
    if not 1024 <= port <= 65535:
        parser.error("端口应在 1024 到 65535 之间。")
    cfg = (
        Settings(port=port, home=args.home.expanduser().resolve())
        if args.home
        else Settings(port=port)
    )
    if args.cmd == "serve":
        use_profile_temp(cfg.home)
        if demo:
            with tempfile.TemporaryDirectory(prefix="manosaba-demo-") as tmp:
                return serve(replace(cfg, home=Path(tmp), service=None), args)
        return serve(replace(cfg, service=args.service or cfg.service), args)
    if args.cmd == "open":
        live = existing(cfg)
        if live.get("name") != "manosaba-mcp":
            raise SystemExit("请先启动同席服务。")
        return open_panel(cfg, live.get("demo", False))
    if args.cmd == "doctor":
        return doctor(cfg)
    if args.cmd == "config":
        params = ["-m", "manosaba_mcp"]
        if args.home:
            params += ["--home", str(cfg.home)]
        print(
            json.dumps(
                {
                    "mcpServers": {
                        "manosaba": {"command": sys.executable, "args": params + ["stdio"]}
                    }
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    from .mcp_server import build_server
    from .store import Ledger

    build_server(Ledger(cfg.db)).run(transport="stdio")
