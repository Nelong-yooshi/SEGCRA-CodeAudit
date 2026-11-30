"""MR 與報告裡的文字欄位(只用標準庫,toolbox 與 orchestrator 都可以匯入)。

- `as_text`:欄位來自 GitLab API、fixture 或模型輸出,型別不保證(GitLab 對沒填說明的 MR 回
  `null`)。不是字串時當成空字串:拿去 `" ".join(...)`、`"\n".join(...)` 時丟的 TypeError 會讓整份
  審查沒有輸出 —— MR 沒擋、沒放,也沒人知道。少看一個壞欄位的代價小得多,那種欄位本來也沒有字。
- `description_for_model`:交給審查模型的 MR 說明。審核者在 GitLab 畫面上看不到、模型看得到的文字,
  是對模型下指示最方便的地方,所以模型只拿畫面上看得到的部分:
  - 有 GitLab 渲染好的 `description_html`(真實模式取 MR 時帶 `render_html=true`)時,用
    `html_visible_text` 取裡面看得到的文字:畫面上看得到什麼,模型就看到什麼,不用自己判斷 Markdown。
  - 沒有時(mock、評測)用 `strip_hidden`。
- `strip_hidden`:從 Markdown 原文拿掉可能看不到的部分,判斷不確定的一律拿掉(模型少看一小段,
  審核者看到的不變)。拿掉幾段也用它算,報告據此補一條提示。
- `MR_CONTENT_FILE`:程式補的 finding 不對應到某一個檔案時的檔名。只有這一份:去重、校準靠檔名
  分辨時,各處寫法要完全一致。
"""

import re
from html.parser import HTMLParser

MR_CONTENT_FILE = "(MR 內容)"


def as_text(value) -> str:
    """只接受字串,其餘(None、數字、巢狀結構)當成空字串。"""
    return value if isinstance(value, str) else ""


# ─────────────────── Markdown 原文:拿掉可能看不到的部分 ───────────────────

# <script>/<style>/<template> 整段(GitLab 會整段拿掉);沒有收尾的一路拿到最後
_DROP_BLOCK = re.compile(r"<(script|style|template)\b.*?(?:</\1\s*>|\Z)", re.I | re.S)
# 連結定義:行首(最多 3 格縮排,前面可以有引言的 > 與清單符號)接 [標籤]:
_LINK_DEF = re.compile(r"^(?:[ \t]*(?:>|[-*+]|\d{1,9}[.)])[ \t]*)*[ \t]{0,3}\[[^\]\n]+\]:")
# 圖片的替代文字:![替代文字](…) 或 ![替代文字][…],替代文字只在圖片載入失敗時出現
_IMG_ALT = re.compile(r"!\[([^\]\n]*)\]")
# 連結的 title:[文字](網址 "title")、(網址 'title')、(網址 (title)),要滑鼠移上去才看得到
_LINK_TITLE = re.compile(r"(\]\(\s*<?[^\s)>]*>?)\s+(\"[^\"]*\"|'[^']*'|\([^)]*\))\s*\)")
# 原文裡的 HTML 標籤的屬性(title、alt、hidden、style…都可能藏字),整串屬性拿掉只留標籤名
_TAG_ATTRS = re.compile(r"<([A-Za-z][A-Za-z0-9-]*)(\s[^<>]*?)(/?)>")


def _strip_comments(text: str) -> tuple[str, int]:
    """拿掉 <!-- … -->,不管在不在程式碼區塊裡;沒有收尾的 <!-- 一路拿到最後。"""
    out, n, pos = [], 0, 0
    while True:
        start = text.find("<!--", pos)
        if start < 0:
            out.append(text[pos:])
            return "".join(out), n
        out.append(text[pos:start])
        n += 1
        end = text.find("-->", start + 4)
        if end < 0:
            return "".join(out), n
        pos = end + 3


def _strip_link_defs(text: str) -> tuple[str, int]:
    """拿掉連結定義,連同後面接著的非空白行(下一行的網址、title,或跨行的括號)。

    CommonMark 裡連結定義後面直接接的行可能是 title,也可能是一段看得到的文字;分不清的
    一律拿掉,直到空白行。"""
    out, n, skipping = [], 0, False
    for line in text.splitlines(keepends=True):
        if skipping and line.strip():
            continue
        skipping = False
        if _LINK_DEF.match(line):
            n += 1
            skipping = True
            continue
        out.append(line)
    return "".join(out), n


def strip_hidden(text) -> tuple[str, int]:
    """MR 說明(Markdown 原文)→ (拿掉可能看不到的部分之後的文字, 拿掉幾段)。

    拿掉:HTML 註解(在程式碼區塊裡也拿)、<script>/<style>/<template>、連結定義(含引言與
    清單裡的,連同後面接著的行)、圖片的替代文字、連結的 title、HTML 標籤的屬性。"""
    text = as_text(text)
    n = 0
    text, c = _strip_comments(text)
    n += c
    text, c = _DROP_BLOCK.subn("", text)
    n += c
    text, c = _strip_link_defs(text)
    n += c

    def alt(m):
        nonlocal n
        if m.group(1).strip():
            n += 1
        return "![]"
    text = _IMG_ALT.sub(alt, text)
    text, c = _LINK_TITLE.subn(r"\1)", text)
    n += c

    def attrs(m):
        nonlocal n
        if m.group(2).strip():
            n += 1
        return f"<{m.group(1)}{m.group(3)}>"
    text = _TAG_ATTRS.sub(attrs, text)
    return text, n


# ─────────────────── GitLab 渲染好的 HTML:只取看得到的文字 ───────────────────

# 整段不顯示的元素
_INVISIBLE_TAGS = frozenset({"script", "style", "template", "head", "title", "noscript"})
# 自己收尾的元素:不會有結束標籤,不能放進「隱藏中」的堆疊
_VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
                        "source", "track", "wbr"})
# 換行的區塊元素
_BLOCK_TAGS = frozenset({"p", "div", "br", "li", "ul", "ol", "pre", "blockquote", "tr", "table",
                         "h1", "h2", "h3", "h4", "h5", "h6", "hr", "details", "summary", "dd", "dt"})
_HIDDEN_STYLE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.I)


def _hidden_element(tag: str, attrs: list) -> bool:
    if tag in _INVISIBLE_TAGS:
        return True
    a = {k.lower(): (v or "") for k, v in attrs}
    if "hidden" in a or a.get("aria-hidden", "").lower() == "true":
        return True
    if _HIDDEN_STYLE.search(a.get("style", "")):
        return True
    # 只給螢幕閱讀器讀的文字(gl-sr-only、sr-only):畫面上看不到
    return any(c.endswith("sr-only") for c in a.get("class", "").split())


class _VisibleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden: list[str] = []       # 隱藏中的元素(看到對應的結束標籤才離開)

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if self.hidden:
            if tag not in _VOID_TAGS:
                self.hidden.append(tag)
            return
        if _hidden_element(tag, attrs):
            if tag not in _VOID_TAGS:
                self.hidden.append(tag)
            return
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if not self.hidden and tag.lower() in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if self.hidden:
            # 往回找同名的元素:中間沒有收尾的一起離開(HTML 允許省略部分結束標籤)
            if tag in self.hidden:
                while self.hidden and self.hidden.pop() != tag:
                    pass
            return
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)

    # 註解、宣告、處理指令都不是看得到的文字
    def handle_comment(self, data):
        return

    def handle_decl(self, decl):
        return

    def handle_pi(self, data):
        return

    def unknown_decl(self, data):
        return


def html_visible_text(html) -> str:
    """GitLab 渲染好的 HTML → 畫面上看得到的文字。

    只取文字節點:屬性(alt、title、data-*)、註解、<script>/<style>,以及被隱藏的元素(hidden、
    aria-hidden、display:none、visibility:hidden、只給螢幕閱讀器的 sr-only)都不算。"""
    p = _VisibleText()
    p.feed(as_text(html))
    p.close()
    text = "".join(p.parts)
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def description_for_model(mr: dict) -> tuple[str, int]:
    """交給審查模型的 MR 說明與拿掉幾段:(文字, 段數)。

    有 `description_html`(字串)時,文字取 html_visible_text;沒有時取 strip_hidden。段數一律由
    strip_hidden 從原文算,報告據此提示審核者「說明裡有看不到的內容」。"""
    raw = as_text(mr.get("description")) if isinstance(mr, dict) else ""
    stripped, n = strip_hidden(raw)
    html = mr.get("description_html") if isinstance(mr, dict) else None
    if isinstance(html, str):
        return html_visible_text(html), n
    return stripped, n
