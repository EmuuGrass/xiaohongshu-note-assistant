"""Mock-mode check of topic de-duplication against history. Prints TOPICS OK."""
import os
import sys
import tempfile
from pathlib import Path

# Must be set before any src import: config.py reads XHS_DATA_DIR at import time.
os.environ["LLM_MOCK"] = "1"
os.environ.pop("LLM_MOCK_MALFORMED", None)
TMP = Path(tempfile.mkdtemp(prefix="xhs_verify_topics_"))
os.environ["XHS_DATA_DIR"] = str(TMP)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from src import config  # noqa: E402
from src.config import ensure_dirs, load_account  # noqa: E402
from src.content import pipeline  # noqa: E402
from src.content.prompts import topics_prompt  # noqa: E402
from src.content.schemas import Topic  # noqa: E402
from src.content.topic_planner import HISTORY_TITLES, filter_duplicates, normalize_title  # noqa: E402
from src.storage import database  # noqa: E402

assert config.DATA_DIR == TMP.resolve(), config.DATA_DIR

ensure_dirs()
database.init_db()
account = load_account()

# (a) after a first generation, the prompt carries the existing titles
first = pipeline.generate_topics(None, 8)
assert len(first) == 8, len(first)
history = database.recent_titles(HISTORY_TITLES)
assert {t["title"] for t in first} <= set(history), history
_, user = topics_prompt(account, None, 8, history)
assert "以下是已经策划过的选题" in user
assert all(t["title"] in user for t in first), user
_, user_empty = topics_prompt(account, None, 8)
assert "已经策划过" not in user_empty

# A second generation must not repeat any first-batch title
second = pipeline.generate_topics(None, 8)
assert second, "second generation returned nothing"
first_norm = {normalize_title(t["title"]) for t in first}
assert not [t for t in second if normalize_title(t["title"]) in first_norm], second
print(f"first: {len(first)}, second: {len(second)} (no repeats), history in prompt: {len(history)}")

# (b) the local filter drops exact, punctuation/emoji variants and near duplicates
def T(title):
    return Topic(title=title, angle="a", why="w", pillar="p")


existing = ["用AI读懂财报的3个步骤", "复利到底有多重要"]
batch = [T("用AI读懂财报的3个步骤！📊"),   # same after normalization
         T("复利到底有多么重要"),            # near duplicate
         T("指数基金入门指南"),
         T("指数基金 入门指南"),            # duplicate inside the batch
         T("杠杆风险常见误区")]
kept, dropped = filter_duplicates(batch, existing)
assert [t.title for t in kept] == ["指数基金入门指南", "杠杆风险常见误区"], [t.title for t in kept]
assert dropped == 3, dropped
print(f"filter: kept {[t.title for t in kept]}, dropped {dropped}")
print("TOPICS OK")
