"""Renderer subprocess; the last stdout line is a JSON summary.

    python -m src.renderer.cli render <draft_id> [--style STYLE_ID]
    python -m src.renderer.cli preview [--draft ID]
"""
from __future__ import annotations

import argparse
import json
import sys

from src.config import IMAGES_DIR, PREVIEW_DIR, ensure_dirs, load_account
from src.logging_setup import setup_logging
from src.renderer.styles import STYLES, masthead, resolve_style, sample_slides
from src.storage import database


def _branding(account, issue_no: int) -> dict:
    st = account.style
    return {**st.model_dump(), "disclaimer": account.disclaimer, "masthead": masthead(st.brand, st.masthead),
            "issue_no": issue_no}


def render_draft(draft_id: int, style_id: str | None = None) -> dict:
    """Render a draft in its stored style (drafts.style, else the account default).

    style_id: first store it on the draft (same rules as the 草稿 page: a change clears the old
    images, resets the compliance acknowledgement and sends approved/failed/needs_login back to
    draft), so the images on disk always match drafts.style.
    """
    if database.get_draft(draft_id) is None:
        raise ValueError(f"草稿 {draft_id} 不存在")
    if style_id is not None:
        from src.content import pipeline

        pipeline.set_draft_style(draft_id, style_id)
    draft = database.get_draft(draft_id)
    account = load_account()
    sid = resolve_style(draft.get("style"), account.style.default_style)
    from src.renderer.renderer import render_slides

    result = render_slides(draft["slides"], IMAGES_DIR / str(draft_id), _branding(account, draft_id), style_id=sid)
    database.set_images(draft_id, result.paths, result.warnings)
    return {"ok": True, "count": len(result.paths), "warnings": len(result.warnings), "style": sid}


def preview_styles(draft_id: int | None = None) -> dict:
    """Cover + first card of a draft (or the built-in sample note) in every style.

    Output: PREVIEW_DIR/(draft_<id>|sample)/<style_id>/NN_<template>.png. Never writes to drafts.
    """
    account = load_account()
    if draft_id is None:
        slides, folder, issue_no = sample_slides(), "sample", 1
    else:
        draft = database.get_draft(draft_id)
        if draft is None:
            raise ValueError(f"草稿 {draft_id} 不存在")
        slides, folder, issue_no = draft["slides"], f"draft_{draft_id}", draft_id
    only = {0, 1} if len(slides) > 1 else {0}
    from src.renderer.renderer import render_slides

    out: dict[str, list[str]] = {}
    warnings: dict[str, int] = {}
    for sid in STYLES:
        res = render_slides(slides, PREVIEW_DIR / folder / sid, _branding(account, issue_no), style_id=sid, only=only)
        out[sid] = [str(p) for p in res.paths]
        warnings[sid] = len(res.warnings)
    return {"ok": True, "dir": str(PREVIEW_DIR / folder), "styles": out, "warnings": warnings}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="src.renderer.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("render", help="渲染草稿图片")
    r.add_argument("draft_id", type=int)
    r.add_argument("--style", choices=list(STYLES), help="先把草稿的图片风格改为该风格再渲染")
    pv = sub.add_parser("preview", help="把草稿（或内置示例）的封面和第一张卡片渲染成全部风格的预览")
    pv.add_argument("--draft", type=int, default=None)
    args = parser.parse_args(argv)

    ensure_dirs()
    database.init_db()
    log = setup_logging("renderer")
    try:
        if args.cmd == "render":
            summary = render_draft(args.draft_id, args.style)
        else:
            summary = preview_styles(args.draft)
    except Exception as e:
        log.exception("%s failed args=%s", args.cmd, vars(args))
        print(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}), flush=True)
        return 1
    print(json.dumps(summary), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
