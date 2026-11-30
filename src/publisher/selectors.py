"""Every assumption about the 小红书 creator site's page structure lives here.

Entries marked VERIFIED 2026-11-30 were checked against the live, logged-in publish page with
scripts/probe_publish_page.py. Entries marked UNVERIFIED have not been seen on the live site yet
and may need updating. Text locators are preferred over CSS because class names change often.
"""

# VERIFIED 2026-11-30: creator platform home.
CREATOR_HOME = "https://creator.xiaohongshu.com"
# VERIFIED 2026-11-30: note publish page; redirects to /login?...redirectReason=401 when not logged in.
PUBLISH_URL = "https://creator.xiaohongshu.com/publish/publish?source=official"

# VERIFIED 2026-11-30 ("/login"): URL fragments seen after a redirect to the login page.
# "website-login" and "passport" are UNVERIFIED extras.
LOGIN_URL_PATTERNS = ["/login", "website-login", "passport"]
# UNVERIFIED: visible texts on the login form.
LOGIN_FORM_TEXTS = ["扫码登录", "短信登录", "手机号登录", "APP扫一扫登录"]
# UNVERIFIED: login form inputs.
LOGIN_FORM_CSS = ['input[placeholder*="手机号"]']

# UNVERIFIED: URL fragments of captcha / security-check pages.
VERIFY_URL_PATTERNS = ["captcha", "verify", "security-check"]
# UNVERIFIED: texts on captcha / risk-control pages. The tool stops when it sees any of them.
VERIFY_TEXTS = ["安全验证", "请完成验证", "滑动验证", "拖动滑块", "访问频繁", "账号存在风险", "操作频繁"]

# VERIFIED 2026-11-30: texts that prove we are on the logged-in publish page.
PUBLISH_PAGE_MARKERS = ["上传图文", "上传视频", "发布笔记"]

# VERIFIED 2026-11-30: tab that switches the publish page to image notes. The page renders THREE
# elements with this text: one in a div.creator-tab at left:-9999px (Playwright click times out with
# "element is outside of the viewport"), one covered overlay copy, and the real tab. The publisher
# picks the uncovered on-screen one (see xhs_publisher._click_upload_tab).
# The tool's only clicks are this tab, focusing the body editor, and optionally a hashtag suggestion.
UPLOAD_IMAGE_TAB_TEXT = "上传图文"
# VERIFIED 2026-11-30: file inputs have class "upload-input". Before the tab click the only input is
# the video one (accept=".mp4,.mov,..."); after it the image input has accept=".jpg,.jpeg,.png,.webp"
# and the multiple attribute.
FILE_INPUT_CSS = 'input[type="file"]'
# Substrings of the file input's accept attribute that mark it as the IMAGE input. The video tab's
# input accepts video types only, so it is never used for images.
IMAGE_ACCEPT_HINTS = [".jpg", ".jpeg", ".png", ".webp", "image"]
# VERIFIED 2026-11-30: uploaded thumbnail items; 0 before upload, 1 after uploading 1 image.
# Corrected: the former extras ".image-item" (never matched) and '[class*="img-container"]' were
# removed; the latter matched a second element per image, so the combined selector counted 2 for
# 1 image and the upload wait could finish early.
IMAGE_ITEM_CSS = '.img-preview-area .pr'
# UNVERIFIED: text shown while images are still uploading (a single PNG finished too fast to see it).
UPLOADING_TEXTS = ["上传中"]

# VERIFIED 2026-11-30: title input (placeholder "填写标题会有更多赞哦").
TITLE_INPUT_CSS = 'input[placeholder*="标题"]'
# VERIFIED 2026-11-30: body rich-text editor is div.tiptap.ProseMirror (contenteditable).
# "div.ql-editor" is an UNVERIFIED fallback for an older editor.
BODY_EDITOR_CSS = 'div.tiptap.ProseMirror, div.ql-editor, [contenteditable="true"]'
# VERIFIED 2026-11-30 (popup appears, items match): hashtag suggestion popup items after typing "#xx".
# Item text is "<#topic>\n<views>", or "<#typed>\n新建话题" for a topic that does not exist yet.
# Clicking an item is still UNVERIFIED (the probe never clicks it). The second CSS is an UNVERIFIED
# fallback (matched nothing).
TOPIC_SUGGESTION_CSS = '#creator-editor-topic-container .item, [class*="topic"] [class*="item"]'
# VERIFIED 2026-11-30: label on the suggestion item that would create a brand-new topic; never clicked.
TOPIC_NEW_TEXT = "新建话题"

# UNVERIFIED: signals that the USER clicked 发布 and it succeeded.
SUCCESS_URL_PATTERNS = ["published=true", "/publish/success"]
SUCCESS_TEXTS = ["发布成功"]

# NOTE: intentionally NO selector for the final 「发布」 button. v1 is confirm-before-publish:
# the user reviews the filled form and clicks 发布 themselves. Do not add one.
