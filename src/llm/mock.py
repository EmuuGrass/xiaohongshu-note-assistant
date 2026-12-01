"""Canned DeepSeek replies for LLM_MOCK=1 (no network, no key)."""
from __future__ import annotations

import json
import re

_TOPICS = [
    {"title": "用AI读懂财报的3个步骤", "angle": "把AI当阅读助手，拆解财报里的关键信息",
     "why": "新手看财报容易被术语劝退", "pillar": "AI工具实操"},
    {"title": "复利到底有多重要", "angle": "用通俗例子解释复利和时间的关系",
     "why": "长期主义是投资入门的基础认知", "pillar": "投资认知"},
    {"title": "大模型产业链科普", "angle": "从算力、模型到应用，讲清产业分工",
     "why": "AI热度高但多数人不清楚链条结构", "pillar": "AI行业观察"},
    {"title": "上班族的记账与预算法", "angle": "用AI自动分类账单，建立月度预算",
     "why": "理财的起点是看清自己的现金流", "pillar": "理财习惯"},
    {"title": "如何识别荐股骗局", "angle": "总结常见话术和识别方法",
     "why": "帮助新手远离高风险陷阱", "pillar": "避坑指南"},
    {"title": "用AI整理投资笔记", "angle": "把零散信息整理成可复盘的笔记模板",
     "why": "记录和复盘能减少情绪化决策", "pillar": "AI工具实操"},
    {"title": "资产配置的基本思路", "angle": "用生活化比喻讲风险分散",
     "why": "很多人只关注收益忽略风险", "pillar": "投资认知"},
    {"title": "投资中的情绪管理", "angle": "认识贪婪与恐惧，建立自己的纪律",
     "why": "行为偏差是普通人亏钱的常见原因", "pillar": "理财习惯"},
]

# Extra topics for repeated generations: titles already listed in the prompt history are skipped.
_EXTRA_SUBJECTS = [("指数基金", "投资认知"), ("通货膨胀", "投资认知"), ("AI写作助手", "AI工具实操"),
                   ("大模型幻觉", "AI行业观察"), ("应急备用金", "理财习惯"), ("杠杆风险", "避坑指南")]
_EXTRA_FORMS = ["入门指南", "常见误区", "新手必问", "一张图看懂"]

_BODY = (
    "很多朋友说想学投资，但一打开财报就头大📊 密密麻麻的数字和术语，看半天也抓不住重点。\n\n"
    "其实现在用AI做阅读助手，能帮我们把门槛降下来不少。我自己摸索了一套简单的方法，分享给同样在入门的你👇\n\n"
    "第一步：先让AI帮你读目录。把财报的目录或摘要发给AI，让它用大白话解释每个部分讲什么，"
    "先建立整体框架，再决定重点看哪里。\n\n"
    "第二步：带着问题去提问。不要让AI直接给结论，而是问具体的问题，比如收入主要来自哪些业务、"
    "现金流和利润是否匹配、负债结构有什么变化。问题越具体，回答越有参考价值。\n\n"
    "第三步：交叉核对原文。AI偶尔会出现理解偏差，所以关键数字一定要回到原文核对，"
    "并记下数据所在的页码，养成有出处的习惯✍️\n\n"
    "最后，把每次的阅读结果整理成一份投资笔记：公司做什么、靠什么赚钱、有哪些风险、我还有哪些疑问。"
    "坚持一段时间，你会发现自己的阅读速度和理解深度都在慢慢提升🌱\n\n"
    "AI是提升效率的工具，不能替代独立思考。投资决策还是要基于自己的研究和风险承受能力，慢慢来，比较快。\n\n"
    "你平时会用AI辅助学习投资吗？欢迎在评论区聊聊你的方法💬"
)

_NOTE = {
    "title_options": ["用AI读懂财报的3个步骤📊", "新手看财报，AI帮你划重点", "财报看不懂？试试AI阅读法"],
    "body": _BODY,
    "hashtags": ["AI工具", "理财入门", "投资认知", "财报阅读"],
    "slides": [
        {"template": "cover", "heading": "用AI读懂财报的3个步骤", "subheading": "新手也能看懂的阅读方法",
         "bullets": ["AI工具", "投资入门", "学习笔记"]},
        {"template": "card", "heading": "先让AI读目录", "subheading": "STEP 1 建立框架",
         "bullets": ["把**目录或摘要**发给AI", "让它用**大白话**解释每个部分", "先看整体，再定**重点**"]},
        {"template": "card", "heading": "带着问题去提问", "subheading": "STEP 2 具体提问",
         "bullets": ["**收入**主要来自哪些业务", "**现金流**和利润是否匹配", "**负债结构**有什么变化", "不要让AI直接给**结论**"]},
        {"template": "card", "heading": "回到原文核对", "subheading": "STEP 3 交叉验证",
         "bullets": ["关键数字一定要核对原文", "记下数据所在的页码", "养成有出处的好习惯"]},
        {"template": "card", "heading": "整理成投资笔记", "subheading": "复盘才有积累",
         "bullets": ["公司做什么、靠什么赚钱", "主要风险有哪些", "我还有哪些疑问", "定期回顾，持续更新"]},
        {"template": "summary", "heading": "今日小结",
         "bullets": ["AI是**阅读助手**，不是决策者", "带着**问题**提问更有效", "关键数据要**回原文核对**", "笔记复盘让**认知积累**"],
         "footer": "关注我，一起用AI做更理性的投资"},
    ],
}


# Topics prompt lists news as "[#<id>] 来源 | 日期 | 标题"; the note prompt as "1. 标题：…\n   来源：…\n   日期：…".
_NEWS_ID_RE = re.compile(r"^\[#(\d+)\]", re.M)
_NOTE_NEWS_RE = re.compile(r"^\d+\. 标题：(.+)\n\s+来源：(.*)\n\s+日期：(.*)$", re.M)


_CURRENT_RE = re.compile(r"当前内容（JSON）：\n(\{.*\})\n\n修改范围", re.S)
_FEEDBACK_RE = re.compile(r"本次修改意见：(.*)")


def _personal_parts(user: str) -> tuple[str, str]:
    """Lead / tail paragraphs built from the "我的真实素材" block of a note prompt (empty without it)."""
    def grab(label: str) -> str:
        m = re.search(rf"【{label}】(.*)", user)
        return m.group(1).strip() if m else ""

    lead = ""
    if grab("我的经历"):
        lead += f"说个我自己的事：{grab('我的经历')}\n\n"
    if grab("我的观点"):
        lead += f"我的看法是：{grab('我的观点')}\n\n"
    if grab("最近相关的事"):
        lead += f"最近遇到的事：{grab('最近相关的事')}\n\n"
    tail = ""
    if "【说明】" in user:
        lead += "这篇先让AI帮我整理，我再逐条核对改写。\n\n"
    if grab("我还不确定的地方"):
        tail = f"\n\n还有一点我也没想清楚：{grab('我还不确定的地方')}，欢迎在评论区聊聊。"
    return lead, tail


def mock_response(kind: str, user: str) -> str:
    """Return a JSON string for the given request kind."""
    if kind == "topics":
        pool = _TOPICS + [
            {"title": f"{subject}{form}", "angle": f"用通俗例子讲{subject}",
             "why": "新手常见困惑", "pillar": pillar}
            for form in _EXTRA_FORMS for subject, pillar in _EXTRA_SUBJECTS
        ]
        fresh = [dict(t) for t in pool if t["title"] not in user][:len(_TOPICS)]
        news_ids = [int(i) for i in _NEWS_ID_RE.findall(user)]
        if news_ids:
            # First three topics cite news; the first also cites an id that was not offered (must be dropped).
            for k, t in enumerate(fresh[:3]):
                t["news_refs"] = news_ids[k:k + 2] + ([max(news_ids) + 1000] if k == 0 else [])
                t["why"] = "结合最近资讯，讲清背后的通用知识"
        return json.dumps({"topics": fresh}, ensure_ascii=False)
    if kind == "note":
        lead, tail = _personal_parts(user)
        m = _NOTE_NEWS_RE.search(user)
        if m:
            title, source, day = (g.strip() for g in m.groups())
            md = f"{int(day[5:7])}月{int(day[8:10])}日" if len(day) >= 10 else ""
            lead += f"据{source}{md}报道，「{title}」。这条消息背后有个值得新手了解的知识点👇\n\n"
        if lead or tail:
            return json.dumps({**_NOTE, "body": lead + _BODY + tail}, ensure_ascii=False)
        return json.dumps(_NOTE, ensure_ascii=False)
    if kind == "hints":
        return json.dumps({"questions": [
            "你第一次接触这个话题是什么时候？当时是什么情况？",
            "你在这件事上踩过什么坑，或者犯过什么错？",
            "后来你是怎么发现问题、怎么调整的？",
            "现在回头看，你的看法和当时有什么不同？",
            "有哪一点你到现在还没想清楚？"]}, ensure_ascii=False)
    if kind == "revise":
        m = _CURRENT_RE.search(user)
        if not m:
            raise ValueError("mock revise: current content not found in prompt")
        cur = json.loads(m.group(1))
        fb = (_FEEDBACK_RE.search(user).group(1) if _FEEDBACK_RE.search(user) else "").strip()
        # Change every part on purpose: the merge step must keep the parts outside the scope untouched.
        cur["title_options"] = [t + "（改）" for t in cur["title_options"]]
        cur["body"] = cur["body"].rstrip() + f"\n\n【已按意见修改：{fb[:30]}】"
        if "修改版" not in cur["hashtags"] and len(cur["hashtags"]) < 8:
            cur["hashtags"] = cur["hashtags"] + ["修改版"]
        for s in cur["slides"]:
            s["heading"] = s["heading"] + "·改"
        return json.dumps(cur, ensure_ascii=False)
    if kind == "compliance":
        return json.dumps({"issues": []}, ensure_ascii=False)
    raise ValueError(f"unknown mock kind: {kind}")
