"""Draft status machine. Every status change goes through transition()."""
from __future__ import annotations

from src.storage import database

DRAFT, APPROVED, FILLING, AWAITING, PUBLISHED, FAILED, NEEDS_LOGIN = (
    "draft", "approved", "filling", "awaiting_user_confirm", "published", "failed", "needs_login",
)

LABELS = {
    DRAFT: "草稿",
    APPROVED: "已批准",
    FILLING: "填写中",
    AWAITING: "待手动发布",
    PUBLISHED: "已发布",
    FAILED: "失败",
    NEEDS_LOGIN: "需要登录",
}

EDITABLE = {DRAFT, APPROVED, FAILED, NEEDS_LOGIN}
FILLABLE = {APPROVED, NEEDS_LOGIN, FAILED}      # idempotency guard: never from published/awaiting/filling/draft
ALLOWED = {
    DRAFT:       {APPROVED},
    APPROVED:    {DRAFT, FILLING},
    FILLING:     {AWAITING, NEEDS_LOGIN, FAILED},
    AWAITING:    {PUBLISHED, APPROVED, FAILED},   # APPROVED = user "未发布，重置"
    NEEDS_LOGIN: {FILLING, APPROVED, DRAFT},
    FAILED:      {FILLING, APPROVED, DRAFT},
    PUBLISHED:   set(),                           # terminal
}


class TransitionError(Exception):
    pass


def apply_transition(conn, draft_id: int, to_status: str, note: str = "") -> str:
    """Move a draft to `to_status` inside the caller's transaction; returns the previous status.

    Checks ALLOWED, does a compare-and-swap UPDATE and records status_history. Raises TransitionError.
    """
    ts = database.now()
    row = conn.execute("SELECT status FROM drafts WHERE id=?", (draft_id,)).fetchone()
    if row is None:
        raise TransitionError(f"草稿 {draft_id} 不存在")
    cur = row["status"]
    if to_status not in ALLOWED.get(cur, set()):
        raise TransitionError(f"不允许的状态变更：{cur} → {to_status}")
    res = conn.execute(
        "UPDATE drafts SET status=?, updated_at=?, "
        "published_at=CASE WHEN ?='published' THEN ? ELSE published_at END "
        "WHERE id=? AND status=?",
        (to_status, ts, to_status, ts, draft_id, cur),
    )
    if res.rowcount == 0:
        raise TransitionError(f"状态已被其他进程修改（草稿 {draft_id}）")
    conn.execute(
        "INSERT INTO status_history(draft_id,from_status,to_status,note,created_at) VALUES (?,?,?,?,?)",
        (draft_id, cur, to_status, note, ts),
    )
    return cur


def transition(draft_id: int, to_status: str, note: str = "") -> str:
    """Atomically move a draft to `to_status`; returns the previous status."""
    with database.connect() as conn:
        return apply_transition(conn, draft_id, to_status, note)
