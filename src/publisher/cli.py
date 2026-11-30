"""`python -m src.publisher.cli {login|check-login|fill <draft_id>}`. Never clicks 发布."""
from __future__ import annotations

import argparse
import sys

from src.config import ensure_dirs
from src.logging_setup import setup_logging
from src.storage.database import init_db


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="src.publisher.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login", help="打开浏览器扫码登录小红书创作者中心")
    sub.add_parser("check-login", help="检查登录状态")
    f = sub.add_parser("fill", help="填写草稿到发布页面（不会点击发布）")
    f.add_argument("draft_id", type=int)
    args = parser.parse_args(argv)

    ensure_dirs()
    init_db()
    # Must run before importing modules that call setup_logging at import time.
    setup_logging("publisher", "publisher.log")
    try:
        sys.stdout.reconfigure(errors="backslashreplace")  # type: ignore[attr-defined]
    except Exception:
        pass

    from src.publisher import xhs_publisher

    if args.cmd == "login":
        code = xhs_publisher.login()
    elif args.cmd == "check-login":
        code = xhs_publisher.check_login_once()
    else:
        code = xhs_publisher.fill_draft(args.draft_id)
    sys.exit(code)


if __name__ == "__main__":
    main()
