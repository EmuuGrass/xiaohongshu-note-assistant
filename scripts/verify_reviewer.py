"""Assert-based check of the rule-based compliance reviewer. Prints REVIEWER OK."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.config import load_account  # noqa: E402
from src.content.reviewer import ensure_disclaimer, rule_check  # noqa: E402

account = load_account()
D = account.disclaimer


def body_issues(text: str):
    # Body with disclaimer so only the fixture text is judged.
    return [i for i in rule_check("标题", ensure_disclaimer(text, D), ["AI工具", "理财", "投资"], [], account)
            if i.rule_id != "missing_disclaimer"]


def hits(text: str, rule_id: str):
    return [i for i in body_issues(text) if i.rule_id == rule_id]


r = hits("建议明天买入600519，目标价2000", "stock_pick")
assert r and all(i.severity == "error" for i in r), r

r = hits("推荐这只基金", "recommend_asset")
assert r and r[0].severity == "error", r

r = hits("这个策略保本稳赚，一年翻倍", "guarantee")
words = {i.message.split("「")[1].split("」")[0] for i in r}
assert {"保本", "稳赚", "翻倍"} <= words and all(i.severity == "error" for i in r), words

r = hits("全网最好用的AI理财工具，绝对第一", "extreme")
words = {i.message.split("「")[1].split("」")[0] for i in r}
assert {"全网最", "绝对", "第一"} <= words and all(i.severity == "warning" for i in r), words

r = hits("我今年实盘赚了85%", "unsourced_returns")
assert r and r[0].severity == "warning", r

r = hits("第一步先打开软件，最近很火", "extreme")
assert not r, r

once = ensure_disclaimer("正文内容", D)
twice = ensure_disclaimer(once, D)
assert once == twice and once.count(D) == 1 and once.endswith(D), repr(twice)

r = [i for i in rule_check("标题", "没有免责声明的正文", ["AI工具", "理财", "投资"], [], account)
     if i.rule_id == "missing_disclaimer"]
assert r and r[0].severity == "error", r

# Single-character tokens must not misfire: 冲动 is not 冲, 人民币 is not crypto 币.
r = hits("别冲动买基金，先想清楚", "stock_pick")
assert not r, r
r = hits("用人民币买入美元资产要考虑汇率", "stock_pick")
assert not r, r
r = hits("别犹豫，直接冲这只基金", "stock_pick")
assert r and r[0].severity == "error", r
r = hits("这个币可以买入", "stock_pick")
assert r and r[0].severity == "error", r

# 数据 is not a source marker; 据统计 is.
r = hits("数据显示收益率5%", "unsourced_data")
assert r and r[0].severity == "info", r
r = hits("据统计，收益率5%", "unsourced_data")
assert not r, r

# Clean text produces no error/warning.
clean = [i for i in body_issues("用AI整理阅读笔记，先建立整体框架。") if i.severity != "info"]
assert not clean, clean

print("REVIEWER OK")
