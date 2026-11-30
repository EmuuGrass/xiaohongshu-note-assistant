"""Compliance word lists and regexes for investment content (compiled once)."""
from __future__ import annotations

import re


def _alt(words: list[str]) -> re.Pattern:
    # Longest first so 稳赚不赔 wins over 稳赚.
    return re.compile("|".join(re.escape(w) for w in sorted(words, key=len, reverse=True)))


# error: promises of returns
GUARANTEE_WORDS = ["稳赚", "稳赚不赔", "保本", "保收益", "保证收益", "收益保证", "包赚", "躺赚", "必涨", "只涨不跌",
                   "翻倍", "翻番", "零风险", "无风险", "暴富", "闭眼买", "稳稳的收益"]
GUARANTEE_RE = _alt(GUARANTEE_WORDS)

# warning: 广告法 absolute terms
EXTREME_PATTERNS = [r"全网最", r"史上最", r"最(?:好|强|佳|优|大|低|高|便宜|赚钱|安全|靠谱|值得|牛|火|全)", r"第一",
                    r"唯一", r"绝对", r"顶级", r"极致", r"100%", r"百分之百", r"万能", r"国家级"]
EXTREME_RE = re.compile("|".join(EXTREME_PATTERNS))
# Removed from the text before EXTREME_RE runs, so ordinary words are not flagged.
EXTREME_WHITELIST = ["第一步", "第一次", "第一个", "第一天", "最近", "最后", "最早", "最终"]

TRADE_ACTIONS = ["买入", "卖出", "加仓", "减仓", "建仓", "清仓", "满仓", "梭哈", "抄底", "上车", "目标价", "止盈",
                 "止损位", "推荐买", "可以买", "赶紧买",
                 # Multi-character forms of 冲 only: a bare 冲 also matches 冲动/冲击/对冲.
                 "冲进", "冲一波", "直接冲", "赶紧冲", "可以冲", "冲了"]
TRADE_RE = _alt(TRADE_ACTIONS)

ASSET_PATTERNS = [
    r"(?<!\d)(?:sh|sz|SH|SZ)?[036]\d{5}(?!\d)",   # A-share code
    r"(?<!\d)0\d{4}(?:\.HK)?",                    # HK code
    r"\$[A-Z]{1,5}\b",                             # US ticker
    r"股票", r"个股", r"基金", r"ETF", r"比特币", r"BTC", r"ETH", r"以太坊",
    r"(?<!人民)(?<![港硬货])币",                    # crypto 币, but not 人民币/港币/硬币/货币
]
ASSET_RE = re.compile("|".join(ASSET_PATTERNS))

RECOMMEND_RE = re.compile(r"推荐.{0,6}(?:股|基金|币|ETF)")

# warning: unsourced personal returns
FAKE_RETURNS = re.compile(
    r"(?:我|本人|实盘|今年|这个月|上个月|一年).{0,12}(?:赚了|收益|盈利|回报|涨了).{0,8}(?:\d+(?:\.\d+)?%|\d+万|\d+倍)")

# info: percentage without a source
PERCENT_RE = re.compile(r"\d+(?:\.\d+)?%")
# 据 counts as a source marker (据统计/根据/据Wind) except inside 数据/占据 or in 据说.
SOURCE_RE = re.compile(r"来源|引自|报告|(?<![数占])据(?!说)")

SENTENCE_SPLIT_RE = re.compile(r"[。！？!?\n]")

# warning: raw URLs (Xiaohongshu has no external links; slide text is burned into the PNG)
URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)

# Suffixes that make an account banned word look like a security name.
_SECURITY_SUFFIXES = ("股份", "科技", "银行", "集团", "证券", "基金", "ETF", "控股", "茅台", "币")


def security_like(word: str) -> bool:
    w = word.strip()
    if not w:
        return False
    if re.fullmatch(r"(?:sh|sz|SH|SZ)?\d{5,6}(?:\.HK)?|\$?[A-Z]{1,5}", w):
        return True
    return w.endswith(_SECURITY_SUFFIXES)


def strip_whitelist(text: str) -> str:
    for w in EXTREME_WHITELIST:
        text = text.replace(w, "　" * len(w))  # keep offsets stable
    return text
