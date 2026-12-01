"""Streamlit review UI. Run with `streamlit run app.py`.

Playwright never runs in this process (Windows Selector event loop). The renderer and the
publisher are started as subprocesses; all cross-process state is read from SQLite.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import psutil
import streamlit as st
from pydantic import ValidationError

from src.config import JOB_LOGS_DIR, LOGS_DIR, PREVIEW_DIR, ROOT, ensure_dirs, get_settings, load_account
from src.content import pipeline
from src.content.pipeline import PipelineError
from src.content.reviser import diff_versions, version_text
from src.content.schemas import BODY_MAX, TITLE_MAX, PersonalInput, compose_post_body
from src.llm.deepseek_client import LLMError  # LLMConfigError is a subclass
from src.news import fetcher as news_fetcher
from src.news import selection as news_selection
from src.news import sources as news_sources
from src.news.models import CATEGORY_LABELS
from src.renderer.styles import STYLES, resolve_style
from src.storage import database
from src.storage.status import (
    APPROVED, AWAITING, DRAFT, EDITABLE, FAILED, FILLABLE, FILLING, LABELS, NEEDS_LOGIN, PUBLISHED,
    TransitionError,
)

PAGES = ["选题", "草稿", "风格预览", "账号与浏览器"]
PAGE_ICONS = {"选题": "💡", "草稿": "📝", "风格预览": "🎨", "账号与浏览器": "👤"}
LOGIN_LABELS = {"logged_in": "已登录", "not_logged_in": "未登录", "unknown": "未知"}
ACTION_LABELS = {"login": "登录", "check_login": "检查登录", "fill": "填写草稿"}
SEVERITY_LABELS = {"error": "错误", "warning": "警告", "info": "提示"}

st.set_page_config(page_title="小红书AI投资图文助手", layout="wide")


@st.cache_resource
def _init_storage() -> bool:
    ensure_dirs()
    database.init_db()
    return True


_init_storage()
database.reap_stale_jobs()


# ---------- helpers ----------

def _flash(kind: str, msg: str) -> None:
    st.session_state.setdefault("flash", []).append((kind, msg))


def _show_flash() -> None:
    for kind, msg in st.session_state.pop("flash", []):
        getattr(st, kind)(msg)


def _split_tags(text: str) -> list[str]:
    out: list[str] = []
    for t in re.split(r"[\s,，#]+", text or ""):
        if t and t not in out:
            out.append(t)
    return out


def _tail(path: str | Path | None, n: int = 30) -> str:
    if not path or not Path(path).exists():
        return ""
    with open(path, encoding="utf-8", errors="replace") as f:
        return "".join(f.readlines()[-n:])


def _publisher_pid_alive() -> int | None:
    """PID of a still-running publisher subprocess started by the UI, if any.

    A fill job row is finished before the publisher waits (up to PUBLISH_WAIT_MINUTES) for the
    user to click 发布, but the browser profile stays in use until the process exits.
    """
    raw = database.kv_get("publisher_pid")
    if not raw:
        return None
    pid = int(raw)
    if not psutil.pid_exists(pid):
        return None
    try:
        if "src.publisher.cli" in " ".join(psutil.Process(pid).cmdline()):
            return pid
    except (psutil.Error, OSError):
        pass
    return None


def _busy() -> bool:
    return database.get_running_job() is not None or _publisher_pid_alive() is not None


def launch_publisher(args: list[str]) -> int | None:
    """Start the publisher CLI detached. The CLI creates its own publish_jobs row."""
    database.reap_stale_jobs()
    if _busy():
        st.error("已有发布任务在运行（浏览器资料目录同一时间只能被一个任务使用），请等待其结束")
        return None
    JOB_LOGS_DIR.mkdir(parents=True, exist_ok=True)
    action = args[0].replace("-", "_")
    log_path = JOB_LOGS_DIR / f"{datetime.now():%Y%m%d-%H%M%S}_{action}.log"
    with open(log_path, "wb") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "src.publisher.cli", *args],
            cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
    database.kv_set("publisher_pid", str(proc.pid))
    database.kv_set("publisher_log", str(log_path))
    return proc.pid


def _job_line(job: dict | None) -> str:
    if not job:
        return "暂无任务记录"
    s = f"#{job['id']} {ACTION_LABELS.get(job['action'], job['action'])} · {job['status']}"
    if job.get("result"):
        s += f" · {job['result']}"
    if job.get("message"):
        s += f" · {job['message']}"
    return s + f" · 开始 {job['started_at']}" + (f" · 结束 {job['finished_at']}" if job.get("finished_at") else "")


@st.fragment(run_every=3)
def _job_monitor(draft_id: int | None, status_at_render: str | None) -> None:
    """Polls SQLite while a publisher job/process is alive; full rerun when it ends."""
    database.reap_stale_jobs()
    running = database.get_running_job()
    pid = _publisher_pid_alive()
    if draft_id is not None:
        d = database.get_draft(draft_id)
        if d and d["status"] != status_at_render:
            st.rerun()
    if running is None and pid is None:
        st.rerun()
    if running:
        st.info(f"后台任务运行中：{_job_line(running)}（PID {running['pid']}）")
    else:
        st.info(f"发布进程仍在运行（PID {pid}），浏览器保持打开，等待你手动点击「发布」")
    tail = _tail(database.kv_get("publisher_log"))
    if tail:
        st.code(tail, language=None)


# ---------- sidebar ----------

if "nav_to" in st.session_state:
    st.session_state["page"] = st.session_state.pop("nav_to")

settings = get_settings()
with st.sidebar:
    st.markdown("## 📕 小红书助手")
    st.caption("AI 投资图文 · 选题 → 草稿 → 填写")
    page = st.radio("页面", PAGES, key="page", format_func=lambda p: f"{PAGE_ICONS[p]}　{p}",
                    label_visibility="collapsed")
    st.divider()
    if settings.llm_mock:
        st.info("MOCK模式：不调用DeepSeek，使用内置示例内容")
    elif not settings.deepseek_api_key:
        st.warning("未配置 DEEPSEEK_API_KEY：请在 .env 中填写，或设置 LLM_MOCK=1 使用示例内容")
    st.caption(f"模型：{settings.deepseek_model}")
    st.caption("本工具只填写内容，不会点击「发布」，发布前请自行检查。")


# ---------- 选题 ----------

def _news_link(it: dict) -> str:
    date = (it.get("published_at") or "")[:16].replace("T", " ")
    title = it["title"].replace("[", "［").replace("]", "］")
    return f"[{title}]({it['url']}) · {it.get('source', '')} · {date}"


def _source_state_line(src, state: dict | None, ttl: int) -> str:
    """OK / failed with reason / cached at time, from the last real fetch of this source."""
    if not state:
        return "尚未抓取"
    at = state.get("fetched_at", "").replace("T", " ")
    if state.get("status") == "failed":
        last_ok = state.get("last_ok_at", "").replace("T", " ")
        return f"失败：{state.get('error', '')}（{at}）" + (f"，使用 {last_ok} 的缓存" if last_ok else "")
    line = f"OK · {state.get('count', 0)} 条 · {state.get('latency_ms') or 0} ms · 抓取于 {at}"
    if news_fetcher.is_fresh(state, src.ttl_minutes or ttl):
        line += f"（缓存中，{src.ttl_minutes or ttl} 分钟内不重复抓取）"
    return line


def _refresh_news(categories: list[str], force: bool) -> list:
    try:
        return news_fetcher.refresh(categories, force=force)
    except Exception as e:  # noqa: BLE001  config or DB problem: topics must still work without news
        st.warning(f"资讯刷新失败：{type(e).__name__}: {e}")
        return []


def _news_panel(categories: list[str], days: int) -> None:
    try:
        sources = news_sources.load_sources(enabled_only=True, categories=categories)
        ttl = news_sources.load_settings().cache_ttl_minutes
        items = news_selection.recent_items(categories, days)
    except Exception as e:  # noqa: BLE001
        st.warning(f"读取资讯配置失败：{type(e).__name__}: {e}")
        return
    status = news_fetcher.load_status()
    failed = [s for s in sources if (status.get(s.id) or {}).get("status") == "failed"]
    label = f"最近 {days} 天资讯：{len(items)} 条，{len(sources)} 个资讯源" + (f"，{len(failed)} 个失败" if failed else "")
    with st.expander(label):
        if not sources:
            st.caption("所选类别没有启用的资讯源，请在 config/news_sources.yaml 中启用。")
        for src in sources:
            mine = [i for i in items if i["source_id"] == src.id]
            st.markdown(f"**{src.name}**（{CATEGORY_LABELS[src.category]}）· {len(mine)} 条")
            st.caption(_source_state_line(src, status.get(src.id), ttl))
            for it in mine[:8]:
                st.markdown(f"- {_news_link(it)}")
            if len(mine) > 8:
                st.caption(f"……另有 {len(mine) - 8} 条")


PERSONAL_FIELDS = [
    ("experience", "我的经历", "你做过什么、踩过什么坑、犯过什么错",
     "例如：第一次用AI读财报，它把营收和净利润搞混了，我没核对就信了"),
    ("opinion", "我的观点", "你支持什么、不看好什么，原因是什么",
     "例如：我不太建议新手一上来就用AI选基金，因为……"),
    ("uncertainty", "我还不确定的地方", "你也没想清楚的问题，可以抛给读者在评论区讨论",
     "例如：AI总结的研报到底能信几成，我还在观察"),
    ("recent", "最近相关的事", "这周发生的事、读者问过你的问题",
     "例如：上次评论区有人问我，怎么核对AI给的数据"),
]


def _personal_panel(tid: int) -> dict | None:
    """Optional real-experience input for the selected topic. Returns the filled fields, or None when off/empty."""
    on = st.checkbox("加入我的真实经历或看法", key=f"use_personal_{tid}",
                     help="AI 编不出你的真实经历。写两三句，笔记会更像真人写的。默认关闭，不勾选就按原来的方式生成。")
    if not on:
        return None
    st.caption("每一项都可以不填，写两三句就够。内容会用第一人称融入正文，尽量保留你的原话；没写的部分，AI 不会替你编造经历。"
               "不要写具体赚了多少钱，写了也不会进入正文。")
    hints_key = f"hints_{tid}"
    if st.button("根据这个选题给我提示", key=f"hint_btn_{tid}"):
        with st.spinner("正在生成提示…"):
            try:
                st.session_state[hints_key] = pipeline.suggest_prompts(tid)
            except (LLMError, PipelineError) as e:
                st.error(f"生成提示失败：{e}")
    if st.session_state.get(hints_key):
        st.markdown("**可以想想这几个问题：**\n" + "\n".join(f"- {q}" for q in st.session_state[hints_key]))
    values: dict = {}
    for attr, label, direction, example in PERSONAL_FIELDS:
        values[attr] = st.text_area(label, key=f"pi_{tid}_{attr}", placeholder=example, height=90)
        st.caption(f"提示方向：{direction}")
    values["mention_ai"] = st.checkbox("在正文里说明这篇先用AI整理、我再核对改写", key=f"pi_{tid}_ai",
                                       help="如实说明用了AI，读者更容易信任你。小红书发布页如果有“含AI生成内容”的选项，建议一并勾选。")
    st.info("工具暂时不能把你的截图放进图片里。点「发布」之前，可以在小红书页面里手动加 1～2 张真实截图"
            "（放在第 2～3 张效果好），注意遮住个人信息和持仓金额。")
    personal = PersonalInput(**values)
    if personal.is_empty():
        st.caption("还没有填写内容，会按普通方式生成。")
        return None
    return personal.model_dump()


def _manual_topic_form() -> None:
    """Add a topic the author has already decided on. No DeepSeek call."""
    if st.session_state.pop("mt_reset", False):   # cleared before the widgets are created in this run
        for k in ("mt_title", "mt_angle", "mt_why"):
            st.session_state[k] = ""
    # Config entries look like "AI工具实操：用AI做…"; the topic stores only the short name before the colon.
    short = [re.split(r"[：:]", p, maxsplit=1)[0].strip() for p in load_account().content_pillars]
    pillars = ["（不指定）", *short]
    with st.expander("手动添加选题（自己已经定好的选题）"):
        st.caption("直接保存为选题，不调用 DeepSeek。保存后可以在下面的列表里选中，像生成的选题一样生成笔记。")
        with st.form("manual_topic"):
            title = st.text_input(f"选题标题（必填，不超过{pipeline.MANUAL_TITLE_MAX}字）", key="mt_title",
                                  placeholder="例如：为什么定投要坚持，而不是追涨")
            angle = st.text_input("切入角度（可选）", key="mt_angle", placeholder="例如：用一个真实的例子讲清楚")
            why = st.text_input("读者为什么关心（可选）", key="mt_why")
            pillar = st.selectbox("内容支柱（可选）", pillars, key="mt_pillar")
            submitted = st.form_submit_button("添加选题", type="primary")
        if submitted:
            try:
                topic_id = pipeline.add_manual_topic(title, angle, why,
                                                     "" if pillar == pillars[0] else pillar)
            except PipelineError as e:
                st.error(str(e))   # the inputs stay filled so the author can correct them
            else:
                _flash("success", f"已添加选题 #{topic_id}")
                st.session_state["mt_reset"] = True
                st.rerun()


def page_topics() -> None:
    st.header("选题")
    theme = st.text_input("主题（可选）", placeholder="例如：用AI工具做基金定投复盘；留空则按内容支柱自动选题")
    n = st.slider("选题数量", 1, 10, 8)
    use_news = st.checkbox("参考最近资讯", key="use_news",
                           help="把最近的AI/财经资讯标题和摘要交给模型做选题灵感，生成科普选题，不评论个股涨跌")
    categories: list[str] = []
    days = news_selection.DEFAULT_DAYS
    if use_news:
        c1, c2, c3 = st.columns([2, 1, 1])
        categories = c1.multiselect("资讯类别", list(CATEGORY_LABELS), default=list(CATEGORY_LABELS),
                                    format_func=CATEGORY_LABELS.get, key="news_categories")
        days = int(c2.number_input("回看天数", min_value=1, max_value=14, value=news_selection.DEFAULT_DAYS,
                                   key="news_days"))
        c3.write("")
        if c3.button("刷新资讯", disabled=not categories):
            with st.spinner("正在抓取资讯…"):
                res = _refresh_news(categories, force=True)
            ok = sum(1 for r in res if r.status == "ok")
            if res and ok == 0:
                st.warning("所有资讯源都抓取失败，生成选题时将不参考资讯。")
            elif res:
                st.success(f"已刷新：{ok}/{len(res)} 个资讯源成功")
        if categories:
            _news_panel(categories, days)
        else:
            st.caption("请至少选择一个资讯类别。")

    if st.button("生成选题", type="primary"):
        news_items: list[dict] = []
        if use_news and categories:
            with st.spinner("正在读取资讯…"):
                _refresh_news(categories, force=False)
                try:
                    news_items = news_selection.select_for_prompt(categories, days)
                except Exception as e:  # noqa: BLE001
                    st.warning(f"读取资讯失败：{type(e).__name__}: {e}")
            if not news_items:
                st.warning("没有拿到可用的资讯（资讯源全部失败或最近没有更新），本次按普通方式生成选题。")
        with st.spinner("正在生成选题…"):
            try:
                topics = pipeline.generate_topics(theme.strip() or None, n, news_items=news_items or None)
                based = sum(1 for t in topics if t.get("news_refs"))
                st.success(f"已生成 {len(topics)} 个选题" + (f"，其中 {based} 个参考了资讯（共提供 {len(news_items)} 条）"
                                                         if news_items else ""))
            except LLMError as e:
                st.error(f"生成失败：{e}")

    all_topics = database.list_topics(50)
    if not all_topics:
        st.info("还没有选题，点击「生成选题」开始。")
        return
    st.divider()
    head, flt = st.columns([3, 1])
    head.subheader("最近的选题")
    hide_used = flt.toggle("隐藏已使用", key="hide_used_topics")
    topics = [t for t in all_topics if not (hide_used and t["used"])]
    if not topics:
        st.info("最近的选题都已使用过，关闭「隐藏已使用」可以查看，或生成新的选题。")
        return
    by_id = {t["id"]: t for t in topics}

    def _topic_label(i: int) -> str:
        t = by_id[i]
        meta = [m for m in (t["pillar"], f"{len(t['news_refs'])}条资讯" if t["news_refs"] else "",
                            "已使用" if t["used"] else "") if m]
        return f"{t['title']}  :gray[{' · '.join(meta)}]" if meta else t["title"]

    st.caption(f"共 {len(topics)} 个，点选一个查看详情并生成笔记")
    with st.container(height=min(60 + 38 * len(topics), 340)):
        tid = st.radio("选择一个选题", list(by_id), format_func=_topic_label, label_visibility="collapsed")
    sel = by_id[tid]
    with st.container(border=True):
        st.markdown(f"#### {sel['title']}")
        if sel["angle"]:
            st.markdown(f"**切入角度**　{sel['angle']}")
        if sel.get("why"):
            st.markdown(f"**读者为什么关心**　{sel['why']}")
        if sel["pillar"]:
            st.caption(f"内容支柱：{sel['pillar']}" + ("　·　已用于生成过笔记" if sel["used"] else ""))
        if sel["news_refs"]:
            refs = news_selection.items_by_ids(sel["news_refs"])
            st.markdown("**参考资讯**\n" + "\n".join(f"- {_news_link(it)}" for it in refs)
                        if refs else "**参考资讯**：缓存中已找不到这些资讯")
    personal = _personal_panel(tid)
    if st.button("用此选题生成笔记", type="primary"):
        with st.spinner("正在生成笔记并渲染图片，请稍候…"):
            try:
                did = pipeline.create_draft_from_topic(tid, personal=personal)
            except (LLMError, PipelineError) as e:
                st.error(f"生成失败：{e}")
                return
            res = pipeline.render_draft_subprocess(did)
        if res.get("ok"):
            _flash("success", f"已生成草稿 #{did}，渲染 {res.get('count')} 张图片")
        else:
            _flash("warning", f"草稿 #{did} 已生成，但图片渲染失败：{res.get('error')}")
        st.session_state["selected_draft"] = did
        st.session_state["nav_to"] = "草稿"
        st.rerun()


# ---------- 草稿 ----------

def _clear_editor(did: int) -> None:
    prefix = f"ed_{did}_"
    for k in [k for k in st.session_state if str(k).startswith(prefix)]:
        del st.session_state[k]


def _init_key(key: str, value) -> None:
    if key not in st.session_state:
        st.session_state[key] = value


def _show_issues(issues: list[dict]) -> None:
    """Errors are always visible; warnings and tips are folded so a long list does not push the page down."""
    if not issues:
        st.success("未发现合规问题")
        return
    by_sev = {sev: [x for x in issues if x.get("severity") == sev] for sev in ("error", "warning", "info")}

    def line(sev: str, i: dict) -> str:
        excerpt = f"（「{i['excerpt']}」）" if i.get("excerpt") else ""
        return f"[{SEVERITY_LABELS[sev]}·{i.get('field', '')}] {i.get('message', '')}{excerpt}"

    st.caption("　".join(f"{SEVERITY_LABELS[s]} {len(v)}" for s, v in by_sev.items() if v))
    for i in by_sev["error"]:
        st.error(line("error", i))
    for sev, show in (("warning", st.warning), ("info", st.info)):
        if by_sev[sev]:
            with st.expander(f"{SEVERITY_LABELS[sev]}（{len(by_sev[sev])}）",
                             expanded=sev == "warning" and not by_sev["error"]):
                for i in by_sev[sev]:
                    show(line(sev, i))


def _publish_panel(d: dict, errors_unacked: bool) -> None:
    did, status = d["id"], d["status"]
    st.subheader("发布")
    busy = _busy()
    no_images = not d["image_paths"]
    can_fill = status in FILLABLE and not busy and not errors_unacked and not no_images
    if st.button("填写到小红书（不会自动发布）", disabled=not can_fill, key=f"fill_{did}"):
        _start_fill(did)
    if status not in FILLABLE:
        st.caption(f"只有「{LABELS[APPROVED]}」「{LABELS['needs_login']}」「{LABELS['failed']}」状态可以填写，"
                   f"当前为「{LABELS.get(status, status)}」。")
    elif no_images:
        st.caption("还没有图片，请先点击「重新渲染图片」。")
    elif errors_unacked:
        st.caption("存在未确认的合规错误，请修改内容或勾选人工核对后再填写。")
    elif busy:
        st.caption("已有发布任务在运行，请等待其结束。")

    if status == AWAITING:
        st.warning("内容已填写到浏览器。请在浏览器里检查后自己点击「发布」，然后回到这里标记结果。")
        c1, c2 = st.columns(2)
        if c1.button("我已在浏览器里点击发布，标记为已发布", key=f"pub_{did}"):
            _mark_published(did)
        # While the publisher still holds the browser open, a reset would let the user publish there
        # without the auto-detect being able to mark the draft published (duplicate-post risk).
        if c2.button("未发布，重置为已批准", key=f"reset_{did}", disabled=busy):
            try:
                pipeline.reset_to_approved(did)
                _flash("info", "已重置为已批准")
            except TransitionError as e:
                _flash("error", str(e))
            st.rerun()
        if busy:
            c2.caption("浏览器仍由发布进程打开。如未发布，请先关闭该浏览器窗口，再重置。")

    if d.get("last_error"):
        st.error(f"上次错误：{d['last_error']}")
    if d.get("screenshot_path") and Path(d["screenshot_path"]).exists():
        with st.expander("浏览器截图", expanded=bool(d.get("last_error"))):
            st.image(d["screenshot_path"], caption=Path(d["screenshot_path"]).name, width="stretch")
    job = database.latest_job(did)
    st.caption(f"最近任务：{_job_line(job)}")
    if busy:
        _job_monitor(did, status)
    else:
        tail = _tail(database.kv_get("publisher_log")) if job else ""
        if tail:
            with st.expander("最近任务日志（最后30行）"):
                st.code(tail, language=None)


REVISE_SCOPE_LABELS = {"all": "全部（标题、正文、话题、图片文字）", "title": "只改标题", "body": "只改正文",
                       "slides": "只改全部图片文字", "slide": "只改某一张图片"}


def _clear_prefix(prefix: str) -> None:
    for k in [k for k in st.session_state if str(k).startswith(prefix)]:
        del st.session_state[k]


def _revise_panel(d: dict, editable: bool, dirty: bool) -> None:
    """Revise the saved draft from the author's feedback (pipeline.revise_draft)."""
    did = d["id"]
    p = f"rv_{did}_"
    st.subheader("让 AI 修改")
    st.caption("对内容不满意？写下意见，AI 会在当前内容的基础上修改，只改你选的部分，其余保持原样。"
               "每次修改都会保存一个版本，可以在下面的「版本历史」里对比和恢复。")
    if not editable:
        st.info("当前状态下不能修改。")
        return
    if dirty:
        st.warning("你有还没保存的手动修改。AI 只会基于已保存的内容修改，请先点「保存修改」。")
    scope = st.radio("修改哪一部分", list(REVISE_SCOPE_LABELS), format_func=REVISE_SCOPE_LABELS.get,
                     key=p + "scope", horizontal=True)
    slide_index = None
    if scope == "slide":
        slide_index = st.selectbox("哪一张图片", list(range(len(d["slides"]))), key=p + "slide",
                                   format_func=lambda i: f"第{i + 1}张 · {d['slides'][i].get('heading', '')}")
    presets = st.multiselect("常用意见（可多选）", list(pipeline.PRESET_FEEDBACK), key=p + "presets")
    custom = st.text_area("我的意见", key=p + "custom", height=100,
                          placeholder="例如：开头太平淡，用一个具体场景开头；第三张卡片太空，加一个例子")
    feedback = "\n".join([pipeline.PRESET_FEEDBACK[x] for x in presets] + ([custom.strip()] if custom.strip() else []))
    if st.button("让 AI 修改", type="primary", disabled=dirty or not feedback, key=p + "go"):
        with st.spinner("AI 正在按意见修改…"):
            try:
                res = pipeline.revise_draft(did, feedback, scope, slide_index)
            except (LLMError, PipelineError) as e:
                st.error(f"修改失败：{e}")
                return
        _flash("success", f"已按意见修改，保存为版本 V{res.version_no}，合规检查发现 {len(res.issues)} 项。")
        if res.slides_changed:
            _flash("warning", "图片文字已修改，旧图片已清除，请点击「重新渲染图片」后再批准或填写。")
        if res.status_reset:
            _flash("info", "草稿已退回「草稿」状态，需要重新批准。")
        _clear_editor(did)
        _clear_prefix(p)
        st.rerun()


def _versions_panel(d: dict, editable: bool, dirty: bool) -> None:
    did = d["id"]
    versions = database.list_versions(did)
    with st.expander(f"版本历史（{len(versions)} 个）"):
        if not versions:
            st.caption("还没有版本记录。第一次让 AI 修改时会自动保存当前内容。")
            return
        labels = {v["version_no"]: f"V{v['version_no']} · {v['created_at'].replace('T', ' ')} · {v['note']}"
                  for v in versions}
        no = st.selectbox("选择版本", list(labels), format_func=labels.get, key=f"rv_{did}_ver")
        v = next(x for x in versions if x["version_no"] == no)
        if v.get("feedback"):
            st.markdown("**当时的意见：** " + v["feedback"].replace("\n", "；"))
        old = version_text(v["title"], v["body"], v["hashtags"], v["slides"])
        cur = version_text(d["title"], d["body"], d["hashtags"], d["slides"])
        if old == cur:
            st.caption("和当前内容相同。")
        else:
            st.caption("红色（-）是当前内容，绿色（+）是恢复到这个版本后的内容。")
            st.code(diff_versions(cur, old, "当前内容", f"V{no}"), language="diff")
        if st.button(f"恢复到 V{no}", disabled=not editable or dirty or old == cur, key=f"rv_{did}_restore"):
            try:
                res = pipeline.restore_version(did, no)
            except PipelineError as e:
                st.error(f"恢复失败：{e}")
                return
            _flash("success", f"已恢复到 V{no}（恢复前的内容已另存为版本），合规检查发现 {len(res.issues)} 项。")
            if res.slides_changed:
                _flash("warning", "图片文字已变化，旧图片已清除，请点击「重新渲染图片」后再批准或填写。")
            if res.status_reset:
                _flash("info", "草稿已退回「草稿」状态，需要重新批准。")
            _clear_editor(did)
            _clear_prefix(f"rv_{did}_")
            st.rerun()
        if not editable:
            st.caption("当前状态下不能恢复版本。")
        elif dirty:
            st.caption("有未保存的手动修改，请先保存再恢复。")


def _personal_material(d: dict) -> None:
    p = d.get("personal_input") or {}
    parts = [(label, p.get(attr)) for attr, label, _, _ in PERSONAL_FIELDS if p.get(attr)]
    if not parts and not p.get("mention_ai"):
        return
    with st.expander("我提供的真实素材"):
        for label, text in parts:
            st.markdown(f"**{label}：** {text}")
        if p.get("mention_ai"):
            st.markdown("**说明用了AI：** 是")
        st.caption("让 AI 修改时，这些素材会一直带上，AI 不会删掉你的真实经历。")


STATUS_ICONS = {DRAFT: "📝", APPROVED: "✅", FILLING: "⏳", AWAITING: "👆", PUBLISHED: "🎉",
                FAILED: "⚠️", NEEDS_LOGIN: "🔑"}
DRAFT_FILTERS = {"全部": None, "待处理": {DRAFT, APPROVED, FAILED, NEEDS_LOGIN}, "发布中": {FILLING, AWAITING},
                 "已发布": {PUBLISHED}}
STEPS = ["编辑", "渲染图片", "合规检查", "批准", "填写", "发布"]


DRAFT_TABS = ["✏️ 编辑", "🖼 图片预览", "🤖 AI 修改"]
IMG_TAB = DRAFT_TABS[1]


def _open_tab(name: str) -> None:
    """Make the next draft-page run open this tab. st.tabs only applies `default` to a new element, so the
    tabs key carries a counter that changes here; while it stays the same the user's own tab choice is kept."""
    st.session_state["tabs_default"] = name
    st.session_state["tabs_nonce"] = st.session_state.get("tabs_nonce", 0) + 1


def _render_now(did: int) -> None:
    with st.spinner("正在渲染图片…"):
        res = pipeline.render_draft_subprocess(did)
    if res.get("ok"):
        _flash("success", f"已渲染 {res.get('count')} 张图片，{res.get('warnings')} 个排版警告")
    else:
        _flash("error", f"渲染失败：{res.get('error')}")
    _open_tab(IMG_TAB)   # the caller reruns; show the result


def _approve_draft(did: int) -> None:
    try:
        pipeline.approve(did)
        _flash("success", "已批准")
    except (PipelineError, TransitionError) as e:
        _flash("error", str(e))
    st.rerun()


def _start_fill(did: int) -> None:
    pid = launch_publisher(["fill", str(did)])
    if pid:
        _flash("info", f"已启动填写进程（PID {pid}），浏览器会自动打开。填写完成后请在浏览器中检查并手动点击「发布」。")
        st.rerun()


def _mark_published(did: int) -> None:
    try:
        pipeline.mark_published(did)
        _flash("success", "已标记为已发布")
    except TransitionError as e:
        _flash("error", str(e))
    st.rerun()


NEXT_STEP_CSS = """
<style>
[data-testid="stLayoutWrapper"]:has(> .st-key-next_step) { position: sticky; top: 4rem; z-index: 99; }
.st-key-next_step { padding: 0.7rem 1rem 0.8rem;
  border-radius: 0.75rem; border: 1px solid rgba(128,128,128,0.35); background: var(--xs-bg, Canvas);
  box-shadow: 0 4px 14px rgba(0,0,0,0.12); }
.xs-bar { display: flex; align-items: center; margin-bottom: 0.55rem; }
.xs-step { display: flex; align-items: center; gap: 0.35rem; white-space: nowrap; font-size: 0.85rem; opacity: 0.55; }
.xs-dot { display: inline-flex; align-items: center; justify-content: center; width: 1.45rem; height: 1.45rem;
  border-radius: 50%; border: 2px solid currentColor; font-size: 0.75rem; font-weight: 700; }
.xs-line { flex: 1; height: 2px; min-width: 0.6rem; margin: 0 0.4rem; background: rgba(128,128,128,0.4); }
.xs-step.done { opacity: 1; color: #16a34a; }
.xs-step.done .xs-dot { background: #16a34a; border-color: #16a34a; color: #fff; }
.xs-step.cur { opacity: 1; color: #e0334c; font-weight: 700; }
.xs-step.cur .xs-dot { background: #e0334c; border-color: #e0334c; color: #fff; box-shadow: 0 0 0 4px rgba(224,51,76,0.2); }
.xs-next-title { font-size: 1.15rem; font-weight: 700; line-height: 1.4; }
</style>
"""


def _stepper_html(cur: int) -> str:
    items = []
    for i, name in enumerate(STEPS):
        cls = "done" if i < cur else ("cur" if i == cur else "todo")
        items.append(f'<div class="xs-step {cls}"><span class="xs-dot">{"✓" if i < cur else i + 1}</span>'
                     f'<span>{name}</span></div>')
    return '<div class="xs-bar">' + '<div class="xs-line"></div>'.join(items) + "</div>"


def _progress_guide(d: dict, dirty: bool, errors_unacked: bool, act: dict) -> None:
    """Sticky "next step" bar: step progress, what to do now, and a one-click button for it.

    act maps "save" / "render" / "approve" / "fill" / "mark" to zero-argument callables.
    """
    did, status = d["id"], d["status"]
    busy = _busy()
    action = None   # (label, callback, disabled)
    link = ""
    if status == PUBLISHED:
        cur, title, detail = len(STEPS), "已发布，这篇笔记已完成 🎉", ""
    elif status == AWAITING:
        cur, title = 5, "到浏览器检查内容，自己点击「发布」"
        detail = "发布后回来点右边的按钮标记结果。没发布的话，在下方「发布」区重置。"
        action = ("我已发布，标记结果", act["mark"], False)
    elif status == FILLING:
        cur, title, detail = 4, "正在填写到小红书…", "浏览器会自动打开，请稍候。"
    elif dirty:
        cur, title, detail = 0, "先保存你的修改", "AI 修改、批准都只认已保存的内容。"
        action = ("立即保存", act["save"], False)
    elif not d["image_paths"]:
        cur, title, detail = 1, "渲染图片", "文字已就绪，生成图片后才能批准。"
        action = ("渲染图片", act["render"], False)
    elif errors_unacked:
        cur, title = 2, "处理合规错误"
        detail = "修改内容后保存，或在「合规检查」里勾选人工核对。"
        link = "[查看合规问题 ↓](#compliance)"
    elif status == DRAFT:
        cur, title, detail = 3, "批准这篇草稿", "内容和图片都已就绪。批准后才能填写到小红书。"
        action = ("批准", act["approve"], False)
    elif status == NEEDS_LOGIN:
        cur, title = 4, "先登录小红书，再重新填写"
        detail = "到「账号与浏览器」页登录，然后回来点右边的按钮。"
        action = ("开始填写", act["fill"], busy)
    elif status == FAILED:
        cur, title = 4, "上次填写失败，可以重试"
        detail = "失败原因见下方「发布」区。"
        action = ("重试填写", act["fill"], busy)
    else:   # APPROVED
        cur, title = 4, "填写到小红书"
        detail = "会自动打开浏览器填入内容，不会自动发布，检查后由你自己点发布。"
        action = ("开始填写", act["fill"], busy)
    if action and action[2] and busy:
        detail += "（已有发布任务在运行，请等待其结束）"

    st.html(NEXT_STEP_CSS + _stepper_html(cur))
    text_col, btn_col = st.columns([3, 1], vertical_alignment="center")
    with text_col:
        st.markdown(f'<div class="xs-next-title">{STATUS_ICONS.get(status, "")} 下一步：{title}</div>',
                    unsafe_allow_html=True)
        if detail:
            st.caption(detail)
        if link:
            st.markdown(link)
    if action:
        label, callback, disabled = action
        if btn_col.button(label, type="primary", disabled=disabled, key=f"next_{did}", width="stretch"):
            callback()


def page_drafts() -> None:
    st.header("草稿")
    all_drafts = database.list_drafts()
    if not all_drafts:
        st.info("还没有草稿，请先在「选题」页生成笔记。")
        return
    flt = st.segmented_control("筛选", list(DRAFT_FILTERS), default="全部", key="draft_filter",
                               label_visibility="collapsed") or "全部"
    allowed = DRAFT_FILTERS[flt]
    drafts = [x for x in all_drafts if allowed is None or x["status"] in allowed]
    if not drafts:
        st.info(f"没有「{flt}」的草稿。")
        return
    ids = [x["id"] for x in drafts]
    sel = st.session_state.get("selected_draft")
    titles = {x["id"]: f"{STATUS_ICONS.get(x['status'], '')} #{x['id']} {x['title']}（{LABELS.get(x['status'], x['status'])}）"
              for x in drafts}
    pick_col, del_col = st.columns([7, 1])
    with pick_col:
        did = st.selectbox("选择草稿", ids, index=ids.index(sel) if sel in ids else 0, format_func=titles.get)
    st.session_state["selected_draft"] = did
    d = database.get_draft(did)
    status = d["status"]
    editable = status in EDITABLE
    k = f"ed_{did}_"

    with del_col:
        st.write("")
        with st.popover("🗑", help="删除这篇草稿", width="stretch"):
            st.markdown(f"删除草稿 #{did}？")
            st.caption("会同时删除版本历史和已渲染的图片，无法恢复。已发布到小红书的笔记不受影响。")
            if st.button("确认删除", type="primary", key=f"del_{did}", disabled=status in {FILLING, AWAITING}):
                try:
                    pipeline.delete_draft(did)
                except PipelineError as e:
                    st.error(str(e))
                else:
                    _clear_editor(did)
                    _clear_prefix(f"rv_{did}_")
                    st.session_state.pop("selected_draft", None)
                    _flash("success", f"已删除草稿 #{did}")
                    st.rerun()
            if status in {FILLING, AWAITING}:
                st.caption("填写中或待手动发布的草稿不能删除。")

    issues = pipeline.merged_issues(d)
    has_errors = any(i.get("severity") == "error" for i in issues)
    errors_unacked = has_errors and not d["compliance_ack"]
    guide = st.container(key="next_step")   # filled below, once we know whether there are unsaved edits
    if not editable:
        st.info("当前状态下内容只读（填写中 / 待手动发布 / 已发布）。")

    left, right = st.columns([3, 2])
    with left:
        tab_edit, tab_img, tab_ai = st.tabs(
            DRAFT_TABS, default=st.session_state.get("tabs_default"),
            key=f"draft_tabs_{st.session_state.get('tabs_nonce', 0)}")

    with tab_edit:
        # Title
        def _pick_title() -> None:
            st.session_state[k + "title"] = st.session_state[k + "title_opt"]

        st.selectbox("备选标题", d["title_options"], index=None, placeholder="从备选标题中选择…",
                     key=k + "title_opt", on_change=_pick_title, disabled=not editable)
        _init_key(k + "title", d["title"])
        title = st.text_input("标题", key=k + "title", disabled=not editable)
        st.caption(f"{len(title)}/{TITLE_MAX} 字")
        if len(title) > TITLE_MAX:
            st.warning(f"标题超过{TITLE_MAX}字，小红书可能无法填写")

        # Body + hashtags
        _init_key(k + "body", d["body"])
        body = st.text_area("正文（免责声明会自动保留在末尾）", key=k + "body", height=320, disabled=not editable)
        _init_key(k + "tags", " ".join("#" + t for t in d["hashtags"]))
        tags_text = st.text_input("话题标签（空格、逗号或#分隔）", key=k + "tags", disabled=not editable)
        tags = _split_tags(tags_text)
        composed = len(compose_post_body(body, tags))
        st.caption(f"正文+话题 {composed}/{BODY_MAX} 字")
        if composed > BODY_MAX:
            st.warning(f"正文加话题超过{BODY_MAX}字，请删减")

        # Slides
        st.markdown("**图片文字**")
        slides: list[dict] = []
        for i, s in enumerate(d["slides"]):
            with st.expander(f"第{i + 1}张 · {s['template']} · {s['heading']}"):
                st.caption(f"模板：{s['template']}")
                _init_key(f"{k}s{i}_heading", s.get("heading", ""))
                _init_key(f"{k}s{i}_sub", s.get("subheading", ""))
                _init_key(f"{k}s{i}_bullets", "\n".join(s.get("bullets") or []))
                heading = st.text_input("标题", key=f"{k}s{i}_heading", disabled=not editable)
                sub = st.text_input("副标题", key=f"{k}s{i}_sub", disabled=not editable)
                bullets = st.text_area("要点（每行一条）", key=f"{k}s{i}_bullets", disabled=not editable,
                                       help="用两个星号包住重点词，图片里会加粗高亮，例如：先看**现金流**再看利润。"
                                            "只在卡片和总结页的要点里生效。")
                footer = s.get("footer", "")
                if s["template"] == "summary":
                    _init_key(f"{k}s{i}_footer", footer)
                    footer = st.text_input("结尾引导语", key=f"{k}s{i}_footer", disabled=not editable)
                slides.append({"template": s["template"], "heading": heading, "subheading": sub,
                               "bullets": [b.strip() for b in bullets.splitlines() if b.strip()],
                               "footer": footer})

        def _norm_slide(s: dict) -> tuple:
            return (s.get("template", ""), (s.get("heading") or "").strip(), (s.get("subheading") or "").strip(),
                    tuple(b.strip() for b in (s.get("bullets") or []) if b.strip()), (s.get("footer") or "").strip())

        # Unsaved manual edits: AI revisions and version restores work on the saved content only.
        dirty = (title != d["title"] or body.replace("\r\n", "\n") != d["body"].replace("\r\n", "\n")
                 or tags != d["hashtags"]
                 or [_norm_slide(s) for s in slides] != [_norm_slide(s) for s in d["slides"]])

        def _save(render_after: bool) -> None:
            try:
                saved_issues = pipeline.save_edits(did, title, body, tags_text, slides)
            except (PipelineError, ValidationError) as e:
                st.error(f"保存失败：{e}")
                return
            _flash("success", f"已保存，合规检查发现 {len(saved_issues)} 项。")
            if status in FILLABLE:
                _flash("info", "内容已修改，草稿已退回「草稿」状态，需要重新批准。")
            if render_after:
                _render_now(did)
            elif d["image_paths"] and not database.get_draft(did)["image_paths"]:
                _flash("warning", "图片文字已修改，旧图片已清除，请点击「保存并渲染图片」或到「图片预览」重新渲染后再批准或填写。")
            _clear_editor(did)
            st.rerun()

        st.caption(":orange[● 有未保存的修改]" if dirty else ":gray[✓ 内容已保存]")
        c1, c2 = st.columns(2)
        if c1.button("保存修改", type="primary", disabled=not editable, key=f"save_{did}"):
            _save(False)
        if c2.button("保存并渲染图片", disabled=not editable, key=f"save_render_{did}",
                     help="保存文字修改，并立即用当前风格重新渲染全部图片"):
            _save(True)

    with tab_img:
        st.subheader("图片预览")
        account_style = load_account().style.default_style
        style_ids = list(STYLES)
        cur_style = resolve_style(d.get("style"), account_style)

        def _change_style() -> None:
            new = st.session_state[f"style_{did}"]
            try:
                if pipeline.set_draft_style(did, new):
                    msg = f"已切换为「{STYLES[new].name}」，旧图片已清除，请点击「重新渲染图片」后再批准或填写。"
                    if status in FILLABLE:
                        msg += "草稿已退回「草稿」状态，需要重新批准。"
                    _flash("warning", msg)
                    st.session_state.pop(k + "ack", None)
            except PipelineError as e:
                _flash("error", str(e))

        if st.session_state.get(f"style_{did}") != cur_style:   # follow the DB (CLI or another tab may change it)
            st.session_state[f"style_{did}"] = cur_style
        s1, s2 = st.columns([3, 2])
        s1.selectbox("图片风格", style_ids, key=f"style_{did}",
                     format_func=lambda s: STYLES[s].name + ("（默认）" if s == resolve_style(account_style) else ""),
                     on_change=_change_style, disabled=not editable,
                     help="切换风格会清除旧图片，需要重新渲染并批准。可在「风格预览」页对比全部风格。")
        s2.write("")
        if s2.button("重新渲染图片", disabled=not editable, key=f"render_{did}", width="stretch"):
            _render_now(did)
            st.rerun()
        paths = [p for p in d["image_paths"] if Path(p).exists()]
        if not paths:
            st.info("还没有图片，请点击「重新渲染图片」。")
        else:
            st.caption(f"风格：{STYLES[cur_style].name}，共 {len(paths)} 张。预览基于已保存并已渲染的内容。")
            cols = st.columns(3)
            for i, p in enumerate(paths):
                cols[i % 3].image(p, caption=f"第{i + 1}张", width="stretch")

    with tab_ai:
        _revise_panel(d, editable, dirty)
        _versions_panel(d, editable, dirty)

    def _next_render() -> None:
        _render_now(did)
        st.rerun()

    with guide:
        _progress_guide(d, dirty, errors_unacked, {
            "save": lambda: _save(False), "render": _next_render, "approve": lambda: _approve_draft(did),
            "fill": lambda: _start_fill(did), "mark": lambda: _mark_published(did)})

    with right:
        _personal_material(d)
        if d.get("news_sources"):
            st.subheader("参考资讯")
            st.caption("这篇笔记参考了以下资讯。批准前请点开原文核对正文里的事实、数字和日期。")
            st.markdown("\n".join(f"- {_news_link(it)}" for it in d["news_sources"]))
        st.subheader("合规检查", anchor="compliance")
        _show_issues(issues)
        if has_errors:
            def _set_ack() -> None:
                database.set_ack(did, bool(st.session_state[k + "ack"]))

            _init_key(k + "ack", d["compliance_ack"])
            st.checkbox("我已人工核对以上风险项，自行承担发布责任", key=k + "ack", on_change=_set_ack,
                        disabled=not editable)
        use_llm = st.checkbox("使用DeepSeek复核", key=f"llm_{did}", disabled=not editable)
        if st.button("合规复查", disabled=not editable, key=f"recheck_{did}"):
            with st.spinner("正在复查…"):
                try:
                    res = pipeline.recheck(did, use_llm)
                    _flash("success", f"复查完成，发现 {len(res.issues)} 项（基于已保存的内容）")
                    if res.new_errors:
                        msg = f"复查发现 {len(res.new_errors)} 个新的合规错误"
                        if res.ack_reset:
                            msg += "，已取消人工核对确认"
                        if res.status_reset:
                            msg += "。草稿已退回「草稿」状态，需要重新批准"
                        _flash("warning", msg + "。")
                        st.session_state.pop(k + "ack", None)
                except PipelineError as e:
                    _flash("error", str(e))
            st.rerun()

        with st.container(border=True):
            if status == DRAFT:
                no_images = not d["image_paths"]
                if st.button("批准", disabled=errors_unacked or no_images, key=f"approve_{did}"):
                    _approve_draft(did)
                reasons = (["还没有渲染图片"] if no_images else []) + \
                          (["有未确认的合规错误（修改内容，或勾选人工核对）"] if errors_unacked else [])
                if reasons:
                    st.caption("暂时不能批准：" + "；".join(reasons))
                elif dirty:
                    st.caption("注意：有未保存的修改，批准的是已保存的版本。")
            elif status == APPROVED:
                if st.button("撤回批准", key=f"unapprove_{did}"):
                    try:
                        pipeline.unapprove(did)
                        _flash("info", "已撤回批准")
                    except TransitionError as e:
                        _flash("error", str(e))
                    st.rerun()
            _publish_panel(d, errors_unacked)


# ---------- 风格预览 ----------

PREVIEW_SHOTS = [("01_cover.png", "封面"), ("02_card.png", "卡片")]


def page_preview() -> None:
    st.header("风格预览")
    default = resolve_style(load_account().style.default_style)
    st.caption("把一篇草稿（或内置示例笔记）的封面和第一张卡片渲染成全部风格，方便对比。"
               "预览图保存在 data/preview/，不会改动草稿的图片和状态。要使用某个风格，请在「草稿」页的「图片风格」里选择；"
               "默认风格在 config/account.yaml 的 style.default_style 中设置。")
    st.markdown("\n".join(f"- **{s.name}**（`{s.id}`{'，默认' if s.id == default else ''}）：{s.description}"
                          for s in STYLES.values()))
    drafts = database.list_drafts()
    titles = {x["id"]: f"#{x['id']} {x['title']}" for x in drafts}
    options: list[int | None] = [None, *titles]
    sel = st.session_state.get("selected_draft")
    target = st.selectbox("预览内容", options, index=options.index(sel) if sel in options else 0,
                          format_func=lambda i: "内置示例笔记" if i is None else titles[i], key="preview_target")
    if st.button("生成风格预览", type="primary"):
        with st.spinner("正在渲染 6 种风格的预览，约需 20 秒…"):
            res = pipeline.preview_styles_subprocess(target)
        if res.get("ok"):
            n_warn = sum((res.get("warnings") or {}).values())
            st.success("预览已生成" + (f"，共 {n_warn} 个排版警告（文字过多时会缩小或溢出）" if n_warn else ""))
        else:
            st.error(f"预览失败：{res.get('error')}")

    folder = PREVIEW_DIR / ("sample" if target is None else f"draft_{target}")
    if not any((folder / sid / name).exists() for sid in STYLES for name, _ in PREVIEW_SHOTS):
        st.info("还没有这篇内容的预览，点击「生成风格预览」。")
        return
    for name, label in PREVIEW_SHOTS:
        cols = st.columns(len(STYLES))
        for col, (sid, info) in zip(cols, STYLES.items()):
            p = folder / sid / name
            if p.exists():
                col.image(str(p), caption=f"{info.name} · {label}", width="stretch")
            else:
                col.caption(f"{info.name} · {label}：未生成")


# ---------- 账号与浏览器 ----------

def page_account() -> None:
    st.header("账号与浏览器")
    st.caption("浏览器资料目录只保存在本机 data/browser-profile/。本工具不保存密码，也不导出 Cookie。")
    busy = _busy()
    c1, c2 = st.columns(2)
    if c1.button("登录小红书（打开浏览器扫码）", type="primary", disabled=busy):
        pid = launch_publisher(["login"])
        if pid:
            _flash("info", f"已打开浏览器（PID {pid}），请用小红书App扫码登录。")
            st.rerun()
    if c2.button("检查登录状态", disabled=busy):
        pid = launch_publisher(["check-login"])
        if pid:
            _flash("info", f"正在检查登录状态（PID {pid}）…")
            st.rerun()

    state = database.kv_get("login_state")
    st.metric("登录状态", LOGIN_LABELS.get(state, "未检查") if state else "未检查")
    running = database.get_running_job()
    st.write(f"运行中的任务：{_job_line(running)}（PID {running['pid']}）" if running else "运行中的任务：无")
    st.caption(f"最近任务：{_job_line(database.latest_job())}")
    if busy:
        _job_monitor(None, None)
    st.subheader("publisher.log（最后30行）")
    tail = _tail(LOGS_DIR / "publisher.log")
    if tail:
        st.code(tail, language=None)
    else:
        st.caption("暂无日志")
    _news_health()


def _news_health() -> None:
    st.subheader("资讯源状态（最近一次抓取）")
    try:
        sources = news_sources.load_sources(enabled_only=True)
        ttl = news_sources.load_settings().cache_ttl_minutes
    except Exception as e:  # noqa: BLE001
        st.warning(f"读取 config/news_sources.yaml 失败：{type(e).__name__}: {e}")
        return
    status = news_fetcher.load_status()
    st.dataframe(
        [{"资讯源": s.name, "类别": CATEGORY_LABELS[s.category],
          "状态": {"ok": "OK", "failed": "失败"}.get((status.get(s.id) or {}).get("status"), "未抓取"),
          "说明": _source_state_line(s, status.get(s.id), ttl)} for s in sources],
        hide_index=True,
    )
    st.caption("在 config/news_sources.yaml 中启用或停用资讯源；运行 scripts/check_news_sources.py 可检测所有候选源。")


_show_flash()
{"选题": page_topics, "草稿": page_drafts, "风格预览": page_preview, "账号与浏览器": page_account}[page]()
