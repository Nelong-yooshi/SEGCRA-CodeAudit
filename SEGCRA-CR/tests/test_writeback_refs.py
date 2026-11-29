"""回寫 MR:`diff_refs` 只取一次;每一步寫回都看結果,分清楚「被拒絕」與「不知道有沒有建立」。

- 回寫前取一次 MR(`get_mr_refs`,不取檔案內容),同一份結果比對 head、也拿來開行內討論,
  不再每條 finding 重取。
- 行內討論被 GitLab 拒絕(4xx,例如行號對不上 diff):照舊退成一般留言。
- 連線中斷、逾時、5xx:GitLab 可能已經建立了討論、只是回應沒送到,**不改貼**(免得同一條
  出現兩次),記下來、在總結列出(每一條都列)。
- 總結、標籤、commit status 也都看結果:總結不重貼;標籤與 commit status 重送不會重複,
  失敗重送;沒寫上的記在報告、印一行 log,commit status 或標籤沒寫上時總結寫明。
- webhook 審查未完成的通知:兩步各自看結果,log 不印例外訊息。

GitLab 的回應用替換 `httpx.request` 模擬(位址用 .invalid,token 用測試值),`_api` 照樣
`raise_for_status`,所以狀態碼的分流走的是真的程式。
"""
import asyncio
import json
import re

import httpx
import pytest

from orchestrator import pipeline
from toolbox import gitlab

BASE, HEAD, START = "a" * 40, "b" * 40, "c" * 40
REFS = {"base_sha": BASE, "head_sha": HEAD, "start_sha": START}
SECRET = "ZZ_HOST_192.0.2.10:443_ZZ"


OWN_ID = 42          # 測試裡 GITLAB_TOKEN 的帳號 id


class FakeGitLab:
    """記下每個請求;`discussions` 決定開行內討論時怎麼回:狀態碼,或要丟的例外。
    `notes`、`label`、`status` 同樣;給清單時依序取用(最後一個重複用),模擬「失敗後重送成功」。"""

    def __init__(self, discussions=201, mr_status=200, diff_refs=REFS, notes=201,
                 label=200, status=201, existing_notes=None, edit=200,
                 discussion_list=None, resolve=200, plain_discussions=201):
        self.calls = []
        self.sent = []                  # (method, path, json body):驗送出去的內容
        self.discussions, self.mr_status, self.diff_refs, self.notes = (
            discussions, mr_status, diff_refs, notes)
        self.label, self.status = label, status
        # discussion_list:列討論時回的清單(None = 回 404,模擬問不出來);resolve:標已解決的回應
        self.discussion_list, self.resolve = discussion_list, resolve
        # plain_discussions:開沒有位置的討論(沒有行號、行號被拒絕時)的回應
        self.plain_discussions = plain_discussions
        # existing_notes:列留言時回的清單(None = 回 404,模擬問不出來);edit:改寫留言的回應
        self.existing_notes, self.edit = existing_notes, edit

    @staticmethod
    def _reply(spec, req, n):
        spec = spec[min(n, len(spec) - 1)] if isinstance(spec, list) else spec
        if isinstance(spec, Exception):
            raise spec
        return httpx.Response(spec, json={"id": 1}, request=req)

    def __call__(self, method, url, **kw):
        path = url.split("/api/v4/projects/1", 1)[1]
        self.calls.append((method, path))
        self.sent.append((method, path, kw.get("json")))
        req = httpx.Request(method, url)
        if method == "GET" and path.startswith("/merge_requests/7/notes"):
            if self.existing_notes is None:
                return httpx.Response(404, json={}, request=req)
            return httpx.Response(200, json=self.existing_notes, request=req)
        if method == "PUT" and "/notes/" in path:
            if isinstance(self.edit, Exception):
                raise self.edit
            return httpx.Response(self.edit, json={"id": 1}, request=req)
        if method == "GET" and path.endswith("/discussions"):
            if self.discussion_list is None:
                return httpx.Response(404, json={}, request=req)
            if isinstance(self.discussion_list, int):        # 列清單回這個狀態碼
                return httpx.Response(self.discussion_list, json={}, request=req)
            # 照 GitLab 的形狀分頁:由舊到新、每頁 100 則,帶 X-Next-Page 與 X-Total-Pages
            page = int((kw.get("params") or {}).get("page", 1))
            chunk = self.discussion_list[(page - 1) * 100:page * 100]
            total = max(1, -(-len(self.discussion_list) // 100))
            return httpx.Response(200, json=chunk, request=req, headers={
                "X-Next-Page": str(page + 1) if page < total else "",
                "X-Total-Pages": str(total)})
        if method == "PUT" and "/discussions/" in path:
            if isinstance(self.resolve, Exception):
                raise self.resolve
            return httpx.Response(self.resolve, json={"id": "d"}, request=req)
        if method == "GET" and path == "/merge_requests/7":
            return httpx.Response(self.mr_status, json={"sha": HEAD, "diff_refs": self.diff_refs},
                                  request=req)
        if method == "POST" and path.endswith("/discussions"):
            spec = self.discussions if "position" in (kw.get("json") or {}) else self.plain_discussions
            if isinstance(spec, Exception):
                raise spec
            return httpx.Response(spec, json={"id": "d"}, request=req)
        if method == "POST" and path.endswith("/notes"):
            return self._reply(self.notes, req, self.count("POST", "/notes") - 1)
        if method == "PUT" and path == "/merge_requests/7":
            return self._reply(self.label, req, self.count("PUT", "/merge_requests/7") - 1)
        if method == "POST" and path.startswith("/statuses/"):
            return self._reply(self.status, req, sum(1 for m, p in self.calls
                                                     if m == "POST" and p.startswith("/statuses/")) - 1)
        return httpx.Response(404, json={}, request=req)

    def count(self, method, suffix):
        return sum(1 for m, p in self.calls if m == method and p.endswith(suffix))


@pytest.fixture
def real(monkeypatch):
    monkeypatch.setattr(gitlab, "REAL_MODE", True)
    monkeypatch.setattr(gitlab, "GITLAB_URL", "https://gitlab.invalid")
    monkeypatch.setattr(gitlab, "GITLAB_PROJECT", "1")
    monkeypatch.setattr(gitlab, "GITLAB_TOKEN", "test-write-token")

    monkeypatch.setattr(gitlab, "RETRY_DELAY_SECONDS", 0)
    # GITLAB_TOKEN 的帳號:總結只改寫這個帳號貼的那則、只收這個帳號開的討論
    monkeypatch.setattr(gitlab, "_own_user", {"id": OWN_ID, "username": "segcra-bot"})

    def install(fake):
        monkeypatch.setattr(httpx, "request", fake)
        # 分頁的清單(_api_pages)用 httpx.get
        monkeypatch.setattr(httpx, "get", lambda url, **kw: fake("GET", url, **kw))
        return fake
    return install


def _post(**kw):
    args = {"mr_id": "7", "file": "sql/a.sql", "line": 3, "body": "內容", "severity": "major"}
    args.update(kw)
    return json.loads(gitlab.post_inline_comment(**args))


# ─────────────────── get_mr_refs ───────────────────

def test_get_mr_refs_只取_MR_不取檔案(real):
    fake = real(FakeGitLab())
    got = json.loads(gitlab.get_mr_refs("7"))
    assert got == {"sha": HEAD, **REFS}
    assert fake.calls == [("GET", "/merge_requests/7")]


def test_get_mr_refs_diff_refs_是_null_時三個欄位是_None(real):
    real(FakeGitLab(diff_refs=None))
    got = json.loads(gitlab.get_mr_refs("7"))
    assert got["base_sha"] is None and got["head_sha"] is None and got["start_sha"] is None


def test_get_mr_refs_不接受不合法的_MR_編號(real):
    real(FakeGitLab())
    with pytest.raises(ValueError):
        gitlab.get_mr_refs("7/../../../other")


# ─────────────────── post_inline_comment ───────────────────

def test_帶了_diff_refs_就不再取_MR(real):
    fake = real(FakeGitLab())
    assert _post(**REFS) == {"ok": True}
    assert fake.count("GET", "/merge_requests/7") == 0
    assert fake.count("POST", "/discussions") == 1 and fake.count("POST", "/notes") == 0


@pytest.mark.parametrize("given", [
    {},                                                      # 沒帶
    {"base_sha": BASE, "head_sha": HEAD},                    # 沒帶齊
    {"base_sha": BASE, "head_sha": HEAD, "start_sha": "main"},   # 不是完整的 commit 編號
])
def test_沒帶齊或不合法時自己取一次(real, given):
    fake = real(FakeGitLab())
    assert _post(**given) == {"ok": True}
    assert fake.count("GET", "/merge_requests/7") == 1 and fake.count("POST", "/discussions") == 1


def _unpositioned(fake):
    return [j for m, p, j in fake.sent if m == "POST" and p.endswith("/discussions")
            and "position" not in (j or {})]


@pytest.mark.parametrize("status", [400, 403, 404, 422, 429])
def test_被_GitLab_拒絕時改開沒有位置的討論(real, status):
    """4xx 代表 GitLab 收到、明確拒絕(例如行號對不上 diff):一定沒有建立,改開不會重複。
    開沒有位置的討論而不是一般留言:一般留言標不成已解決,下一輪收不掉。"""
    fake = real(FakeGitLab(discussions=status))
    assert _post(**REFS) == {"ok": True}
    assert len(_unpositioned(fake)) == 1 and fake.count("POST", "/notes") == 0
    assert _unpositioned(fake)[0]["body"].startswith(f"{gitlab._inline_marker(HEAD)}\n`sql/a.sql:3`")


@pytest.mark.parametrize("line", [0, 3], ids=["沒有行號", "行號被拒絕"])
def test_沒有位置的討論也被拒絕才退成一般留言_回報下一輪收不掉(real, line):
    fake = real(FakeGitLab(discussions=400, plain_discussions=403))
    assert _post(line=line, **REFS) == {"ok": True, "plain_note": True}
    assert fake.count("POST", "/notes") == 1


@pytest.mark.parametrize("failure", [httpx.ReadTimeout(SECRET), 502])
def test_沒有位置的討論不確定有沒有開成時不補貼(real, failure):
    """可能已經開好了,只是回應沒送到;補貼一般留言同一條就出現兩次。"""
    fake = real(FakeGitLab(plain_discussions=failure))
    out = _post(line=0, **REFS)
    assert out == {"ok": False, "failure": "uncertain"} and fake.count("POST", "/notes") == 0


@pytest.mark.parametrize("failure", [
    httpx.ReadTimeout(SECRET),
    httpx.ConnectError(SECRET),
    httpx.RemoteProtocolError(SECRET),
    500, 502, 503,
])
def test_不知道有沒有建立時不改貼_回報沒有確定貼上(real, failure):
    fake = real(FakeGitLab(discussions=failure))
    assert _post(**REFS) == {"ok": False, "failure": "uncertain"}
    assert fake.count("POST", "/notes") == 0


@pytest.mark.parametrize("fake_kw", [
    {"mr_status": 500},                     # 取 MR 失敗
    {"diff_refs": None},                    # GitLab 還沒算好 diff_refs
])
def test_拿不到位置時開沒有位置的討論(real, fake_kw):
    """還沒送出任何行內討論,開沒有位置的討論不會重複。"""
    fake = real(FakeGitLab(**fake_kw))
    assert _post() == {"ok": True}
    assert len(_unpositioned(fake)) == 1 and fake.count("POST", "/notes") == 0


def test_沒有行號時直接開沒有位置的討論(real):
    fake = real(FakeGitLab())
    assert _post(line=0, **REFS) == {"ok": True}
    assert fake.calls == [("POST", "/merge_requests/7/discussions")] and len(_unpositioned(fake)) == 1


@pytest.mark.parametrize("line", [0, 3], ids=["沒有行號", "行號被拒絕"])
def test_上一輪沒有位置的討論_下一輪收得掉(real, line):
    """這一輪開的沒有位置的討論,就是下一輪 resolve_stale_comments 要收的那種。"""
    fake = real(FakeGitLab(discussions=400))
    _post(line=line, **REFS)
    body = _unpositioned(fake)[0]["body"]
    fake = real(FakeGitLab(discussion_list=[_disc("d1", body=body)]))
    assert json.loads(gitlab.resolve_stale_comments("7"))["resolved"] == 1


def test_get_mr_refs_不開放給審查模型():
    from orchestrator.tool_hub import MODEL_TOOLS
    assert "gitlab__get_mr_refs" not in MODEL_TOOLS


# ─────────────────── pipeline:判斷有沒有貼上、總結列出沒貼上的 ───────────────────

@pytest.mark.parametrize("result,expected", [
    ('{"ok": true}', True),
    ('{"ok": false, "failure": "uncertain"}', False),
    ("Error executing tool gitlab__post_inline_comment: ReadTimeout", False),   # 工具丟例外
    ('{"ok": "true"}', False),
    ("[]", False),
    ("", False),
])
def test_有沒有確定貼上(result, expected):
    assert pipeline._posted(result) is expected


def test_總結列出沒有確定貼上的_每一條都列():
    """看 MR 的人拿不到伺服器上的報告檔:超過二十條的部分也要列出檔名與行號。"""
    assert pipeline._unposted_section([]) == ""
    few = [{"file": "sql/a.sql", "line": 3, "title": "門檻寫錯"}]
    text = pipeline._unposted_section(few)
    assert "有 1 條意見沒有確定貼上" in text and "`sql/a.sql:3` 門檻寫錯" in text
    many = [{"file": f"f{i}.sql", "line": i, "title": f"title{i}"} for i in range(25)]
    text = pipeline._unposted_section(many)
    assert "有 25 條" in text and "- `f19.sql:19` title19" in text
    for i in range(20, 25):
        assert f"- `f{i}.sql:{i}`\n" in text + "\n" and f"title{i}" not in text
    assert text.count("\n- ") == 25 and "其餘" not in text


def test_回寫用取回的_diff_refs_沒貼上的記在報告與總結(monkeypatch, tmp_path):
    """走整條 review_mr(mock 模式):第一條 finding 回「沒有確定貼上」,其餘照常。"""
    from orchestrator.config import load_config
    fixtures, output = tmp_path / "fixtures", tmp_path / "out"
    fixtures.mkdir()
    output.mkdir()
    monkeypatch.setattr(gitlab, "FIXTURES_DIR", fixtures)
    monkeypatch.setattr(gitlab, "OUTPUT_DIR", output)
    monkeypatch.setenv("REVIEW_OUTPUT", str(output))
    (fixtures / "mr_7.json").write_text(json.dumps({
        "title": "t", "description": "", "sha": HEAD, "diff_refs": REFS,
        "files": [{"path": "sql/a.sql", "diff": "@@ -1 +1 @@\n+DELETE FROM t",
                   "full_content": "DELETE FROM t"}]}, ensure_ascii=False), encoding="utf-8")

    async def run_agent(cfg, profile, system, user, hub, meta=None, **kw):
        return json.dumps({"summary": "ok", "findings": []})
    monkeypatch.setattr(pipeline, "run_agent", run_agent)

    seen, summaries = [], []
    real_post = gitlab.post_inline_comment

    def post(**kw):
        seen.append({k: kw.get(k) for k in ("base_sha", "head_sha", "start_sha")})
        if len(seen) == 1:
            return json.dumps({"ok": False, "failure": "uncertain"})
        return real_post(**kw)

    def summary(mr_id, body, score, verdict):
        summaries.append(body)
        return json.dumps({"ok": True})
    from orchestrator import tool_hub
    groups = dict(tool_hub.TOOL_GROUPS)
    groups["gitlab"] = [post if f is gitlab.post_inline_comment else
                        summary if f is gitlab.post_summary else f for f in groups["gitlab"]]
    post.__name__, summary.__name__ = "post_inline_comment", "post_summary"
    monkeypatch.setattr(tool_hub, "TOOL_GROUPS", groups)

    report = asyncio.run(pipeline.review_mr(load_config(), "7"))
    assert seen and all(s == REFS for s in seen)            # 用取回的 diff_refs
    assert report["_writeback"] == {"unposted": 1}
    first = report["findings"][0]
    assert "有 1 條意見沒有確定貼上" in summaries[0] and first["title"] in summaries[0]


@pytest.mark.parametrize("got", [["x"], "head", 3, None])
def test_取回的_MR_形狀不對時當作沒有資料_不中斷回寫(got):
    class Hub:
        async def call_json(self, *a, **k):
            return got
    now = asyncio.run(pipeline._current_mr(Hub(), "7"))
    assert now == {}
    assert pipeline._superseded(now, HEAD) is False


# ─────────────────── 寫回的結果:總結、標籤、commit status ───────────────────

@pytest.mark.parametrize("result,expected", [
    ('{"ok": true}', None),
    ('{"ok": true, "state": "failed"}', None),
    ('{"ok": false, "failure": "rejected"}', "rejected"),
    ('{"ok": false, "failure": "uncertain"}', "uncertain"),
    ('{"ok": false, "failure": "no_sha", "error": "缺 sha"}', "no_sha"),
    ('{"ok": false, "failure": "' + SECRET + '"}', "failed"),     # 不認得的種類不帶進報告
    ('{"error": "state 必須是 success/failed/pending"}', "failed"),
    ("Error executing tool gitlab__post_summary: ReadTimeout", "failed"),
    ('{"ok": "true"}', "failed"),
    ("[]", "failed"),
    ("", "failed"),
    (None, "failed"),
])
def test_寫上了沒有(result, expected):
    assert gitlab.write_failure(result) == expected


_UNCERTAIN = [httpx.ReadTimeout(SECRET), httpx.ConnectError(SECRET), 500, 503]


@pytest.mark.parametrize("failure", _UNCERTAIN)
def test_總結逾時或_5xx_不重貼(real, failure):
    fake = real(FakeGitLab(notes=failure))
    out = gitlab.post_summary("7", "內容", 80, "ok")
    assert json.loads(out) == {"ok": False, "failure": "uncertain"}
    assert fake.count("POST", "/notes") == 1
    assert SECRET not in out


def test_總結被拒絕時回報被拒絕(real):
    fake = real(FakeGitLab(notes=403))
    assert json.loads(gitlab.post_summary("7", "內容", 80, "ok")) == {"ok": False, "failure": "rejected"}
    assert fake.count("POST", "/notes") == 1


def test_總結貼上了(real):
    fake = real(FakeGitLab())
    assert json.loads(gitlab.post_summary("7", "內容", 80, "ok")) == {"ok": True}
    assert fake.count("POST", "/notes") == 1


# ─────────────────── 一則總結改寫自己(重審不洗版) ───────────────────
#
# 同一個 MR 推五次就有五則總結的話,最新的結論被埋在中間,看 MR 的人得自己比時間。
# 總結留言裡放一個 HTML 註解當記號,重審時找回上一則、原地改寫。

REVIEW_MARKER = gitlab._SUMMARY_MARKERS["review"]
INCOMPLETE_MARKER = gitlab._SUMMARY_MARKERS["incomplete"]


def _edited(fake):
    """改寫過的留言:[(note_id, 內文)]。"""
    return [(p.rsplit("/", 1)[1], (j or {}).get("body", ""))
            for m, p, j in fake.sent if m == "PUT" and "/notes/" in p]


def _posted_notes(fake):
    return [(j or {}).get("body", "") for m, p, j in fake.sent
            if m == "POST" and p.endswith("/notes")]


def test_總結留言帶著記號_下次才找得回來(real):
    fake = real(FakeGitLab(existing_notes=[]))
    assert json.loads(gitlab.post_summary("7", "內容", 80, "ok")) == {"ok": True}
    assert _posted_notes(fake) == [f"{REVIEW_MARKER}\n## 🤖 AI 審查報告\n\n"
                                   "**評分:80/100 — ok**\n\n內容"]


def test_重審改寫上一則_不再貼一則(real):
    fake = real(FakeGitLab(existing_notes=[{"id": 55, "body": f"{REVIEW_MARKER}\n舊的結論", "author": {"id": OWN_ID}}]))
    assert json.loads(gitlab.post_summary("7", "新的結論", 70, "needs_changes")) == {"ok": True}
    assert len(_edited(fake)) == 1 and _edited(fake)[0][0] == "55"
    assert "新的結論" in _edited(fake)[0][1] and REVIEW_MARKER in _edited(fake)[0][1]
    assert _posted_notes(fake) == [], "改寫成功就不該再貼一則"


def test_只改寫我們自己貼的那則(real):
    """沒有記號的留言是別人的 —— 人的留言被我們改掉是最糟的失敗。"""
    fake = real(FakeGitLab(existing_notes=[{"id": 9, "body": "麻煩看一下這段"}]))
    assert json.loads(gitlab.post_summary("7", "內容", 80, "ok")) == {"ok": True}
    assert _edited(fake) == [] and len(_posted_notes(fake)) == 1


def test_別人留的含記號留言不會被改寫(real):
    """記號誰都打得出來:開發者留一則含記號的留言,重審時報告不能寫進那則。"""
    fake = real(FakeGitLab(existing_notes=[
        {"id": 9, "body": f"{REVIEW_MARKER}\n我自己寫的", "author": {"id": 7}}]))
    assert json.loads(gitlab.post_summary("7", "內容", 80, "ok")) == {"ok": True}
    assert _edited(fake) == [] and len(_posted_notes(fake)) == 1


def test_系統留言不算上一則(real):
    fake = real(FakeGitLab(existing_notes=[
        {"id": 9, "body": REVIEW_MARKER, "author": {"id": OWN_ID}, "system": True}]))
    assert json.loads(gitlab.post_summary("7", "內容", 80, "ok")) == {"ok": True}
    assert _edited(fake) == [] and len(_posted_notes(fake)) == 1


def test_記號不在開頭的不算上一則_模型寫進_finding_的記號改不到(real):
    """模型寫的 finding 會用審查帳號貼成一般留言(開頭是檔名);它內文帶記號時,下一次
    改寫的仍然是上一則總結,不是那條 finding。"""
    fake = real(FakeGitLab(existing_notes=[
        {"id": 70, "body": f"`sql/a.sql`(無對應行號)\n\n**[major]** 說明 {REVIEW_MARKER}",
         "author": {"id": OWN_ID}},
        {"id": 55, "body": f"{REVIEW_MARKER}\n上一則總結", "author": {"id": OWN_ID}}]))
    assert json.loads(gitlab.post_summary("7", "內容", 80, "ok")) == {"ok": True}
    assert [i for i, _ in _edited(fake)] == ["55"]


def test_查不到自己的帳號時當作沒有上一則(real, monkeypatch, capsys):
    monkeypatch.setattr(gitlab, "_own_user", None)
    monkeypatch.setattr(gitlab, "learn_own_user", lambda: "GET /user 回 401:GITLAB_TOKEN 被拒絕")
    fake = real(FakeGitLab(existing_notes=[
        {"id": 55, "body": REVIEW_MARKER, "author": {"id": OWN_ID}}]))
    assert json.loads(gitlab.post_summary("7", "內容", 80, "ok")) == {"ok": True}
    assert _edited(fake) == [] and len(_posted_notes(fake)) == 1
    assert "查不到 GITLAB_TOKEN 的帳號" in capsys.readouterr().out


def test_帳號還沒查過時_有候選才查一次(real, monkeypatch):
    """CI 與 demo.py 那條路沒有經過 webhook 啟動時的查詢。"""
    monkeypatch.setattr(gitlab, "_own_user", None)
    asked = []

    def learn():
        asked.append(1)
        gitlab._own_user = {"id": OWN_ID, "username": "segcra-bot"}
        return None
    monkeypatch.setattr(gitlab, "learn_own_user", learn)
    fake = real(FakeGitLab(existing_notes=[
        {"id": 55, "body": REVIEW_MARKER, "author": {"id": OWN_ID}}]))
    assert json.loads(gitlab.post_summary("7", "內容", 80, "ok")) == {"ok": True}
    assert asked == [1] and [i for i, _ in _edited(fake)] == ["55"]
    asked.clear()
    real(FakeGitLab(existing_notes=[]))
    gitlab._own_user = None
    gitlab.post_summary("7", "內容", 80, "ok")
    assert asked == [], "沒有上一則時不多查一次帳號"


def test_上一則被刪掉時改貼新的一則(real):
    """改寫被明確拒絕(4xx):一定沒有改到,補貼才不會整份總結消失。"""
    fake = real(FakeGitLab(existing_notes=[{"id": 55, "body": REVIEW_MARKER, "author": {"id": OWN_ID}}], edit=404))
    assert json.loads(gitlab.post_summary("7", "內容", 80, "ok")) == {"ok": True}
    assert len(_edited(fake)) == 1 and len(_posted_notes(fake)) == 1


@pytest.mark.parametrize("failure", _UNCERTAIN)
def test_不知道有沒有改到就不補貼(real, failure):
    """逾時、5xx:GitLab 可能已經改好了,只是回應沒送到。補貼會變成兩則。"""
    fake = real(FakeGitLab(existing_notes=[{"id": 55, "body": REVIEW_MARKER, "author": {"id": OWN_ID}}], edit=failure))
    out = gitlab.post_summary("7", "內容", 80, "ok")
    assert json.loads(out) == {"ok": False, "failure": "uncertain"}
    assert _posted_notes(fake) == [] and SECRET not in out


def test_問不出留言清單就貼新的一則(real):
    """多一則總結是看得見的雜訊;總結完全沒貼上去是無聲失敗,後者嚴重得多。"""
    fake = real(FakeGitLab(existing_notes=None))
    assert json.loads(gitlab.post_summary("7", "內容", 80, "ok")) == {"ok": True}
    assert _edited(fake) == [] and len(_posted_notes(fake)) == 1


def test_審查未完成的通知不蓋掉審查報告(real):
    """那份報告是看 MR 的人唯一看得到的結論,不可以被「審查未完成」取代。"""
    fake = real(FakeGitLab(existing_notes=[{"id": 55, "body": f"{REVIEW_MARKER}\n完整的報告", "author": {"id": OWN_ID}}]))
    assert json.loads(gitlab.post_summary("7", "逾時", 0, "審查未完成",
                                          kind="incomplete")) == {"ok": True}
    assert _edited(fake) == []
    assert len(_posted_notes(fake)) == 1 and INCOMPLETE_MARKER in _posted_notes(fake)[0]


def test_未完成的通知改寫自己那一則(real):
    """連續失敗也不洗版。"""
    fake = real(FakeGitLab(existing_notes=[{"id": 60, "body": f"{INCOMPLETE_MARKER}\n上次失敗", "author": {"id": OWN_ID}}]))
    assert json.loads(gitlab.post_summary("7", "逾時", 0, "審查未完成",
                                          kind="incomplete")) == {"ok": True}
    assert len(_edited(fake)) == 1 and _edited(fake)[0][0] == "60"
    assert _posted_notes(fake) == []


def test_不認得的種類不打任何請求(real):
    fake = real(FakeGitLab(existing_notes=[]))
    assert "kind" in json.loads(gitlab.post_summary("7", "內容", 80, "ok", kind="別的"))["error"]
    assert fake.calls == []


@pytest.mark.parametrize("failure", _UNCERTAIN)
def test_標籤失敗重送一次(real, failure):
    fake = real(FakeGitLab(label=[failure, 200]))
    assert json.loads(gitlab.set_label("7", "ai-review::blocked")) == {"ok": True}
    assert fake.count("PUT", "/merge_requests/7") == 2


@pytest.mark.parametrize("failure", _UNCERTAIN)
def test_標籤重送後還是失敗時回報種類(real, failure):
    fake = real(FakeGitLab(label=failure))
    out = gitlab.set_label("7", "ai-review::blocked")
    assert json.loads(out) == {"ok": False, "failure": "uncertain"}
    assert fake.count("PUT", "/merge_requests/7") == gitlab.LABEL_ATTEMPTS == 2
    assert SECRET not in out


def test_標籤被拒絕時不重送(real):
    fake = real(FakeGitLab(label=403))
    assert json.loads(gitlab.set_label("7", "x")) == {"ok": False, "failure": "rejected"}
    assert fake.count("PUT", "/merge_requests/7") == 1


def _statuses(fake):
    return sum(1 for m, p in fake.calls if m == "POST" and p.startswith("/statuses/"))


@pytest.mark.parametrize("failure", _UNCERTAIN)
def test_commit_status_失敗重送(real, failure):
    fake = real(FakeGitLab(status=[failure, failure, 201]))
    out = gitlab.set_commit_status(HEAD, "failed", mr_id="7")
    assert json.loads(out) == {"ok": True, "state": "failed"}
    assert _statuses(fake) == gitlab.STATUS_ATTEMPTS == 3


@pytest.mark.parametrize("failure", _UNCERTAIN)
def test_commit_status_重送後還是失敗時回報種類(real, failure):
    fake = real(FakeGitLab(status=failure))
    out = gitlab.set_commit_status(HEAD, "success", mr_id="7")
    assert json.loads(out) == {"ok": False, "failure": "uncertain"}
    assert _statuses(fake) == 3
    assert SECRET not in out


def test_commit_status_被拒絕時不重送(real):
    fake = real(FakeGitLab(status=422))
    assert json.loads(gitlab.set_commit_status(HEAD, "success", mr_id="7")) == {
        "ok": False, "failure": "rejected"}
    assert _statuses(fake) == 1


def test_commit_status_缺_sha_時不送出_回報種類(real):
    fake = real(FakeGitLab())
    got = json.loads(gitlab.set_commit_status("", "success", mr_id="7"))
    assert got["ok"] is False and got["failure"] == "no_sha"
    assert fake.calls == []


def test_重送之間有等待(real, monkeypatch):
    waits = []
    monkeypatch.setattr(gitlab, "RETRY_DELAY_SECONDS", 0.25)
    monkeypatch.setattr(gitlab.time, "sleep", waits.append)
    real(FakeGitLab(status=500))
    gitlab.set_commit_status(HEAD, "failed", mr_id="7")
    assert waits == [0.25, 0.25]


# ─────────────────── review_mr:每一步回寫都接住結果 ───────────────────

_LAST_KW: dict = {}      # 每個寫回工具最後一次收到的參數(_review_with 記)


def _review_with(monkeypatch, tmp_path, replies: dict, findings=(), agent_error=None):
    """走整條 review_mr(mock 模式),把指定的寫回工具換成回固定結果的函式;記下呼叫順序。"""
    from orchestrator import tool_hub
    from orchestrator.config import load_config
    fixtures, output = tmp_path / "fixtures", tmp_path / "out"
    fixtures.mkdir()
    output.mkdir()
    monkeypatch.setattr(gitlab, "FIXTURES_DIR", fixtures)
    monkeypatch.setattr(gitlab, "OUTPUT_DIR", output)
    monkeypatch.setenv("REVIEW_OUTPUT", str(output))
    (fixtures / "mr_7.json").write_text(json.dumps({
        "title": "t", "description": "", "sha": HEAD, "diff_refs": REFS,
        "files": [{"path": "sql/a.sql", "diff": "@@ -1 +1 @@\n+SELECT a FROM t WHERE id = 1",
                   "full_content": "SELECT a FROM t WHERE id = 1"}]}, ensure_ascii=False),
        encoding="utf-8")

    async def run_agent(cfg, profile, system, user, hub, meta=None, **kw):
        if agent_error is not None:
            raise agent_error
        if meta is not None:
            # 正常的端點:乾淨結束、輸入讀完了。沒回報的話主審查要記成沒跑完(#172),
            # 這一輪沒跑完就不收舊意見,不是這裡要測的
            meta.update({"finish_reason": "stop", "completion_tokens": 10,
                         "input_completeness": "complete"})
        return json.dumps({"summary": "ok", "findings": list(findings)})
    monkeypatch.setattr(pipeline, "run_agent", run_agent)

    order, bodies = [], []

    def fake(name, reply):
        def fn(**kw):
            order.append(name)
            _LAST_KW[name] = kw
            if name == "post_summary":
                bodies.append(kw["body"])
            if isinstance(reply, Exception):
                raise reply
            return reply
        fn.__name__ = name
        return fn
    groups = dict(tool_hub.TOOL_GROUPS)
    ok = {"resolve_stale_comments": json.dumps({"ok": True, "resolved": 0, "failed": 0,
                                                "failed_kinds": {}, "incomplete": None})}
    groups["gitlab"] = [fake(f.__name__, replies.get(f.__name__, ok.get(f.__name__,
                                                                         json.dumps({"ok": True}))))
                        if f.__name__ in ("post_summary", "set_label", "set_commit_status",
                                          "resolve_stale_comments", "post_inline_comment") else f
                        for f in groups["gitlab"]]
    monkeypatch.setattr(tool_hub, "TOOL_GROUPS", groups)
    report = asyncio.run(pipeline.review_mr(load_config(), "7"))
    return report, order, bodies


_FAILED = json.dumps({"ok": False, "failure": "uncertain"})


def test_commit_status_與標籤先設_總結最後貼(monkeypatch, tmp_path):
    report, order, bodies = _review_with(monkeypatch, tmp_path, {})
    # 先收掉上一輪的行內意見,再貼這一輪的;commit status 與標籤接著設,總結最後
    # 這一輪的行內意見先貼,commit status 與標籤接著設,再收掉上一輪的,總結最後
    assert order[-4:] == ["set_commit_status", "set_label", "resolve_stale_comments", "post_summary"], order
    assert report["_writeback"] == {"unposted": 0}
    assert "回寫沒有完成" not in bodies[0]


def test_收掉上一輪標不掉也不影響這次(monkeypatch, tmp_path):
    """舊意見留在上面只是雜訊,新的照樣要貼、決策照樣要寫回去。"""
    report, order, bodies = _review_with(monkeypatch, tmp_path,
                                         {"resolve_stale_comments": RuntimeError(SECRET)})
    assert order[-4:] == ["set_commit_status", "set_label", "resolve_stale_comments", "post_summary"]
    assert report["_resolved_stale"] is None, "丟例外時不知道收掉了幾條,不記 0"
    assert "_writeback" in report and SECRET not in bodies[-1]


def test_收掉幾個會記進報告(monkeypatch, tmp_path):
    report, _, _ = _review_with(monkeypatch, tmp_path, {
        "resolve_stale_comments": json.dumps({"ok": True, "resolved": 3, "failed": 1})})
    assert report["_resolved_stale"] == 3


@pytest.mark.parametrize("reply", [
    json.dumps([1, 2, 3]),              # parse 得出,但不是 dict
    json.dumps("ok"),                    # 字串
    "不是 JSON",                          # ToolHub 把例外轉成的錯誤字串
])
def test_看不懂回傳就記成不知道(monkeypatch, tmp_path, reply):
    """`resolved` 這個數字只寫進報告給人看。看不懂回傳時記 0 跟「沒有舊的」分不出來,
    是說了一件不知道的事;記成不知道(None),總結也寫一句。"""
    report, _, _ = _review_with(monkeypatch, tmp_path, {"resolve_stale_comments": reply})
    assert report["_resolved_stale"] is None
    assert report["_resolve_unfinished"] == {"unknown": True}


def test_沒收乾淨的記進報告與總結(monkeypatch, tmp_path):
    reply = json.dumps({"ok": True, "resolved": 1, "failed": 3,
                        "failed_kinds": {"rejected": 3},
                        "incomplete": "討論超過 5 頁(每頁 100 則),只看了最新的,較舊的沒看"})
    report, _, bodies = _review_with(monkeypatch, tmp_path, {"resolve_stale_comments": reply})
    assert report["_resolved_stale"] == 1
    assert report["_resolve_unfinished"]["failed"] == 3
    assert "討論超過 5 頁" in report["_resolve_unfinished"]["incomplete"]
    assert "上一輪的意見有 3 條沒有收掉" in bodies[-1] and "討論超過 5 頁" in bodies[-1]


def test_退成一般留言的記進報告與總結(monkeypatch, tmp_path):
    """下一輪收不掉的,不能看起來像收掉了。"""
    finding = {"file": "sql/a.sql", "line": 0, "severity": "major", "title": "檔案層的問題",
               "detail": "x", "citations": []}
    report, _, bodies = _review_with(monkeypatch, tmp_path, {
        "post_inline_comment": json.dumps({"ok": True, "plain_note": True})}, findings=[finding])
    n = report["_resolve_unfinished"]["plain_notes"]
    assert n >= 1 and f"這一輪有 {n} 條意見 GitLab 不讓開討論" in bodies[-1]


def test_這一輪沒跑完整時不收上一輪的(monkeypatch, tmp_path):
    """收舊意見的前提是這一輪重新審過了。主審查的模型呼叫失敗(這一輪只有程式確定性檢查的
    結果)時,上一輪報的那些沒有人重新看過,收起來的話上一輪的 blocker 就不見了。"""
    import httpx as _httpx
    report, order, bodies = _review_with(monkeypatch, tmp_path, {},
                                         agent_error=_httpx.ConnectError("連不上"))
    assert pipeline.review_incomplete(report), "前提:這一輪有環節沒跑完"
    assert "resolve_stale_comments" not in order
    assert report["_resolve_unfinished"] == {"skipped": "這一輪有環節沒跑完"}
    assert "上一輪的意見這次沒有收" in bodies[-1]
    assert order[-1] == "post_summary", "其他回寫照常"


def test_這一輪跑完整時照樣收(monkeypatch, tmp_path):
    report, order, _ = _review_with(monkeypatch, tmp_path, {})
    assert not pipeline.review_incomplete(report)
    assert "resolve_stale_comments" in order and "skipped" not in report.get("_resolve_unfinished", {})


def test_收舊意見帶這一輪審的_commit(monkeypatch, tmp_path):
    """沒帶的話分不出這一輪剛貼的,會把它們一起收掉。"""
    _review_with(monkeypatch, tmp_path, {})
    assert _LAST_KW["resolve_stale_comments"] == {"mr_id": "7", "head_sha": HEAD}


def test_全部收乾淨時報告與總結不多寫(monkeypatch, tmp_path):
    reply = json.dumps({"ok": True, "resolved": 2, "failed": 0, "failed_kinds": {},
                        "incomplete": None})
    report, _, bodies = _review_with(monkeypatch, tmp_path, {"resolve_stale_comments": reply})
    assert report["_resolved_stale"] == 2 and "_resolve_unfinished" not in report
    assert "上一輪的意見" not in bodies[-1]


def test_commit_status_沒寫上時總結與_log_寫明(monkeypatch, tmp_path, capsys):
    report, order, bodies = _review_with(monkeypatch, tmp_path, {"set_commit_status": _FAILED})
    assert report["_writeback"] == {"unposted": 0, "commit_status": "uncertain"}
    assert "merge 閘門沒有寫上" in bodies[0] and "不確定有沒有寫上" in bodies[0]
    assert "回寫沒有完成:merge 閘門(commit status)" in capsys.readouterr().out


def test_標籤沒寫上時總結寫明(monkeypatch, tmp_path):
    report, _, bodies = _review_with(monkeypatch, tmp_path, {
        "set_label": json.dumps({"ok": False, "failure": "rejected"})})
    assert report["_writeback"] == {"unposted": 0, "label": "rejected"}
    assert "標籤 `ai-review::" in bodies[0] and "GitLab 拒絕了這個請求" in bodies[0]
    assert "merge 閘門沒有寫上" not in bodies[0]


def test_總結沒貼上時記在報告與_log(monkeypatch, tmp_path, capsys):
    report, _, _ = _review_with(monkeypatch, tmp_path, {"post_summary": _FAILED})
    assert report["_writeback"] == {"unposted": 0, "summary": "uncertain"}
    assert "回寫沒有完成:總結留言" in capsys.readouterr().out


def test_寫回工具丟例外時記成寫入工具出錯_不印例外訊息(monkeypatch, tmp_path, capsys):
    report, order, bodies = _review_with(monkeypatch, tmp_path, {
        "set_commit_status": RuntimeError(SECRET), "set_label": RuntimeError(SECRET)})
    assert report["_writeback"] == {"unposted": 0, "commit_status": "failed", "label": "failed"}
    assert order[-4:] == ["set_commit_status", "set_label", "resolve_stale_comments", "post_summary"]
    assert SECRET not in capsys.readouterr().out and SECRET not in bodies[0]


def test_沒寫上的種類都有說明():
    assert set(pipeline._WRITE_FAILURE_TEXT) == set(gitlab.WRITE_FAILURES)


def test_dry_run_也記下有沒有寫上():
    class Hub:
        async def call_json(self, name, args):
            return {}

        async def call(self, name, args):
            if name == "gitlab__post_inline_comment" and args["body"].startswith("[R001]"):
                return _FAILED
            return _FAILED if name == "gitlab__post_summary" else json.dumps({"ok": True})

    hits = [{"rule": r, "severity": "major", "message": "x"} for r in ("R001", "R002")]
    entry = {"path": "sql/a.sql", "rules": hits, "lint": []}
    report = asyncio.run(pipeline._dry_run_report(Hub(), "7", {"files": []}, [entry], None, None))
    assert report["_writeback"] == {"unposted": 1, "summary": "uncertain"}


# ─────────────────── webhook:審查未完成的通知 ───────────────────

def _notify(monkeypatch, summary, status, head_sha=None, refs=None):
    import scripts.webhook_server as ws
    calls = []

    def post_summary(*a, **k):
        # kind:未完成的通知改寫自己那一則,不會蓋掉已經貼上的審查報告
        calls.append(("post_summary", k.get("kind")))
        if isinstance(summary, Exception):
            raise summary
        return summary

    def set_commit_status(sha, *a):
        calls.append(("set_commit_status", sha))
        if isinstance(status, Exception):
            raise status
        return status

    def get_mr_refs(mr_id):
        calls.append("get_mr_refs")
        return json.dumps(refs or {"sha": HEAD, **REFS})

    def must_not_run(*a, **k):
        raise AssertionError("只為了一個 sha 不該把每個檔案都取一遍")
    monkeypatch.setattr(gitlab, "post_summary", post_summary)
    monkeypatch.setattr(gitlab, "set_commit_status", set_commit_status)
    monkeypatch.setattr(gitlab, "get_mr_refs", get_mr_refs)
    monkeypatch.setattr(gitlab, "get_mr_diff", must_not_run)
    ws._notify_incomplete(7, "逾時", head_sha)
    return calls


_OK = json.dumps({"ok": True})


def test_通知_兩步都寫上(monkeypatch, capsys):
    calls = _notify(monkeypatch, _OK, _OK, head_sha=HEAD)
    out = capsys.readouterr().out
    assert calls == [("post_summary", "incomplete"), ("set_commit_status", HEAD)]
    assert "已留言告知審查未完成" in out and "commit status 設為失敗" in out


def test_通知_沒有_sha_時只取_MR_的位置(monkeypatch):
    calls = _notify(monkeypatch, _OK, _OK)
    assert calls == [("post_summary", "incomplete"), "get_mr_refs",
                     ("set_commit_status", HEAD)]


@pytest.mark.parametrize("status", [
    json.dumps({"ok": False, "failure": "no_sha", "error": "缺 sha"}),
    json.dumps({"error": "state 必須是 success/failed/pending"}),
    _FAILED,
    RuntimeError(SECRET),
])
def test_通知_commit_status_沒設上時不印成已設為失敗(monkeypatch, capsys, status):
    _notify(monkeypatch, _OK, status, head_sha=HEAD)
    out = capsys.readouterr().out
    assert "commit status 設為失敗" not in out and "commit status 沒有設上" in out
    assert SECRET not in out


@pytest.mark.parametrize("summary", [_FAILED, RuntimeError(SECRET)])
def test_通知_留言沒貼上時照樣設_commit_status_不印例外訊息(monkeypatch, capsys, summary):
    calls = _notify(monkeypatch, summary, _OK, head_sha=HEAD)
    out = capsys.readouterr().out
    assert ("set_commit_status", HEAD) in calls
    assert "留言沒有貼上" in out and "已留言" not in out and SECRET not in out


# ───────── 模型寫的字不能被 GitLab 當成快捷指令執行(#155 review 要修的 2) ─────────
# GitLab 對 MR 留言(建立或改寫)會先執行快捷指令(/approve、/merge、/label …,自己一行就算)
# 再存,用的是 GITLAB_TOKEN 帳號的權限;總結與行內意見裡接的是模型寫的文字。

_COMMAND_LINE = re.compile(r"^[ \t]*/[A-Za-z]", re.MULTILINE)


def _bodies(fake):
    return [(j or {}).get("body", "") for m, p, j in fake.sent
            if m in ("POST", "PUT") and isinstance((j or {}).get("body"), str)]


_FINDING = {"title": "/approve", "detail": "說明\n/merge\n  /label ~test",
            "suggestion": "/unassign", "citations": []}


def test_總結裡模型寫的快捷指令不會送出(real):
    fake = real(FakeGitLab(existing_notes=[]))
    gitlab.post_summary("7", "總評\n/approve\n /merge", 80, "ok")
    assert _bodies(fake) and not any(_COMMAND_LINE.search(b) for b in _bodies(fake)), _bodies(fake)


def test_改寫總結時也處理(real):
    fake = real(FakeGitLab(existing_notes=[
        {"id": 55, "body": REVIEW_MARKER, "author": {"id": OWN_ID}}]))
    gitlab.post_summary("7", "/approve", 80, "ok")
    assert _edited(fake) and not _COMMAND_LINE.search(_edited(fake)[0][1])


@pytest.mark.parametrize("line", [3, 0], ids=["行內討論", "沒有行號的一般留言"])
def test_行內意見的標題_說明_建議裡的快捷指令不會送出(real, line):
    fake = real(FakeGitLab())
    _post(line=line, body=pipeline._format_comment(_FINDING), **REFS)
    bodies = _bodies(fake)
    assert bodies and not any(_COMMAND_LINE.search(b) for b in bodies), bodies


def test_行內討論被拒絕_退成一般留言時也處理(real):
    fake = real(FakeGitLab(discussions=400))
    _post(body=pipeline._format_comment(_FINDING), **REFS)
    assert len(_bodies(fake)) == 2 and not any(_COMMAND_LINE.search(b) for b in _bodies(fake))


def test_一般留言也處理(real):
    fake = real(FakeGitLab())
    gitlab.post_note("7", "審查未完成\n/approve")
    assert _bodies(fake) and not _COMMAND_LINE.search(_bodies(fake)[0])


def test_處理之後看的人看到的內容不變_SQL_註解不動():
    text = "說明\n/approve\n  /merge 之後\n/* 註解 */\nSELECT 1 -- a/b\n路徑 /tmp/x"
    out = gitlab.defuse_quick_actions(text)
    assert out == "說明\n\\/approve\n  \\/merge 之後\n/* 註解 */\nSELECT 1 -- a/b\n路徑 /tmp/x"
    assert not _COMMAND_LINE.search(out)


# GitLab 比對快捷指令之前先刪掉所有的 \r(Gitlab::QuickActions::Extractor:content.delete!("\r")),
# 刪完才找行首的 /。檢查要照 GitLab 看到的那份內容做:送出的內容拿掉 \r 之後,不能有以 / 接字母開頭的行。
def _as_gitlab_sees(body):
    return body.replace("\r", "")


@pytest.mark.parametrize("summary", ["總評\n\r/label ~test", "總評\n/\rlabel ~test",
                                     "總評\r\n/label ~test"],
                         ids=["換行後夾 CR", "斜線後夾 CR", "Windows 換行"])
def test_總結裡夾著_CR_的快捷指令也不會送出(real, summary):
    fake = real(FakeGitLab(existing_notes=[]))
    gitlab.post_summary("7", summary, 80, "ok")
    bodies = _bodies(fake)
    assert bodies and not any(_COMMAND_LINE.search(_as_gitlab_sees(b)) for b in bodies), bodies


def test_行內意見的說明夾著_CR_的快捷指令也不會送出(real):
    fake = real(FakeGitLab())
    _post(body=pipeline._format_comment({**_FINDING, "detail": "說明\n\r/label ~test"}), **REFS)
    bodies = _bodies(fake)
    assert bodies and not any(_COMMAND_LINE.search(_as_gitlab_sees(b)) for b in bodies), bodies


def test_拿掉_CR_之後顯示的內容不變():
    assert gitlab.defuse_quick_actions("一\r\n二\r\n/* 註解 */") == "一\n二\n/* 註解 */"
# ─────────────────── 收掉上一輪的行內意見(重審不洗版) ───────────────────
#
# 總結只有一則(改寫上一則),但行內意見是每次 N 條重貼一遍 —— 不收掉的話同一行會疊
# 好幾輪的意見,看 MR 的人分不出哪些還有效。重審時把「上一輪我們開的、而且沒有人回過」
# 的討論標成已解決。

MARK = gitlab._INLINE_MARKER


def _disc(did="d1", body=None, resolvable=True, resolved=False, notes=None, author=OWN_ID,
          system=False):
    body = f"{MARK}\n**[major]** 舊意見" if body is None else body
    if notes is None:
        notes = [{"id": 1, "body": body, "resolvable": resolvable, "resolved": resolved,
                  "author": {"id": author}, "system": system}]
    return {"id": did, "notes": notes}


def _resolved_ids(fake):
    return [p.rsplit("/", 1)[1] for m, p, _ in fake.sent if m == "PUT" and "/discussions/" in p]


def test_行內意見帶著記號(real):
    """沒有記號,下一輪就認不出哪些討論是我們開的。"""
    fake = real(FakeGitLab())
    assert _post(**REFS) == {"ok": True}
    body = next(j["body"] for m, p, j in fake.sent if m == "POST" and p.endswith("/discussions"))
    assert body.startswith(gitlab._inline_marker(HEAD))


def test_上一輪我們開的討論會被標成已解決(real):
    fake = real(FakeGitLab(discussion_list=[_disc("d1"), _disc("d2")]))
    out = json.loads(gitlab.resolve_stale_comments("7"))
    assert out == {"ok": True, "resolved": 2, "failed": 0, "failed_kinds": {}, "incomplete": None}
    assert _resolved_ids(fake) == ["d1", "d2"]
    assert all(j == {"resolved": True} for m, p, j in fake.sent if m == "PUT")


@pytest.mark.parametrize("d,why", [
    (_disc(notes=[{"id": 1, "body": f"{MARK}\n舊意見", "resolvable": True, "resolved": False,
                   "author": {"id": OWN_ID}},
                  {"id": 2, "body": "我覺得這條不對", "resolvable": True, "resolved": False}]),
     "有人回覆過的是對話,標成已解決會把人的話收起來"),
    (_disc(body="請看一下這段"), "沒有記號的是別人開的討論"),
    (_disc(author=7), "別人開的、內文含記號的討論:記號誰都打得出來"),
    (_disc(system=True), "系統留言"),
    (_disc(body=f"`sql/a.sql:3`\n\n**[major]** 模型寫的說明 {MARK}"), "記號不在開頭"),
    (_disc(resolved=True), "已經解決的再送一次只是多一個請求"),
    (_disc(resolvable=False), "不可解決的討論(例如一般留言)標不動"),
    ({"id": "d9"}, "形狀不對(沒有 notes)"),
])
def test_這些討論不要動(real, d, why):
    fake = real(FakeGitLab(discussion_list=[d]))
    assert json.loads(gitlab.resolve_stale_comments("7"))["resolved"] == 0, why
    assert _resolved_ids(fake) == [], why


def test_查不到自己的帳號時一條都不收(real, monkeypatch, capsys):
    monkeypatch.setattr(gitlab, "_own_user", None)
    monkeypatch.setattr(gitlab, "learn_own_user", lambda: "GET /user 回 401:GITLAB_TOKEN 被拒絕")
    fake = real(FakeGitLab(discussion_list=[_disc("d1")]))
    assert json.loads(gitlab.resolve_stale_comments("7"))["resolved"] == 0
    assert _resolved_ids(fake) == []
    assert fake.count("GET", "/discussions") == 0, "認不出自己,連清單都不用列"
    assert "查不到 GITLAB_TOKEN 的帳號" in capsys.readouterr().out


@pytest.mark.parametrize("line", [0, 3], ids=["沒有行號", "行號被拒絕"])
@pytest.mark.parametrize("plain", [201, 400], ids=["沒有位置的討論", "退成一般留言"])
def test_沒有位置的那幾條路記號也在最前面(real, line, plain):
    """下一輪只認開頭的記號;一般留言原本是檔名在前、記號在後。"""
    fake = real(FakeGitLab(discussions=400, plain_discussions=plain))
    _post(line=line, **REFS)
    bodies = [j["body"] for m, p, j in fake.sent if m == "POST"
              and (p.endswith("/notes") or "position" not in (j or {}))]
    assert bodies and all(b.startswith(gitlab._inline_marker(HEAD)) for b in bodies), bodies


def test_標不掉只數一個數字_不影響其他的(real):
    """舊意見留在上面不影響這次審查(新的照樣貼),所以不可以讓它中斷回寫。"""
    fake = real(FakeGitLab(discussion_list=[_disc("d1"), _disc("d2")], resolve=403))
    out = json.loads(gitlab.resolve_stale_comments("7"))
    assert (out["resolved"], out["failed"], out["failed_kinds"]) == (0, 2, {"rejected": 2})
    assert len(_resolved_ids(fake)) == 2, "每一個都試過"


def test_標不掉的例外也不往外丟(real):
    real(FakeGitLab(discussion_list=[_disc("d1")], resolve=httpx.ReadTimeout(SECRET)))
    out = gitlab.resolve_stale_comments("7")
    got = json.loads(out)
    assert (got["resolved"], got["failed"], got["failed_kinds"]) == (0, 1, {"uncertain": 1})
    assert SECRET not in out


def test_問不出討論清單就不標(real):
    fake = real(FakeGitLab(discussion_list=None))
    out = json.loads(gitlab.resolve_stale_comments("7"))
    assert out["resolved"] == 0 and "列不出討論清單(GitLab 回 404)" in out["incomplete"]
    assert _resolved_ids(fake) == []


def test_滿頁會翻下一頁(real):
    """一頁 100 則。只看第一頁的話,討論多的 MR 會收不乾淨。"""
    fake = real(FakeGitLab(discussion_list=[_disc(f"d{i}") for i in range(150)]))
    assert json.loads(gitlab.resolve_stale_comments("7"))["resolved"] == 150
    pages = [p for m, p, _ in fake.sent if m == "GET" and p.endswith("/discussions")]
    assert len(pages) == 2


def test_翻頁有上限(real):
    """收尾有時間上限,不可以無上限追下去。"""
    fake = real(FakeGitLab(discussion_list=[_disc(f"d{i}") for i in range(100 * 8)]))
    out = json.loads(gitlab.resolve_stale_comments("7"))
    got = sum(1 for m, p, _ in fake.sent if m == "GET" and p.endswith("/discussions"))
    assert got == gitlab.MAX_DISCUSSION_PAGES
    assert "超過" in out["incomplete"], "沒取完要說,不能跟取完了一樣"


def test_上一輪的排在第500則之後照樣收掉(real):
    """討論清單由舊到新排:20 輪已解決的舊討論加系統留言排在前 500 則,上一輪的 20 條在
    第 501–520 則。從第一頁往後翻、翻到上限就停的話,一條都收不到。"""
    old = [_disc(f"old{i}", resolved=True) for i in range(400)]
    old += [_disc(f"sys{i}", system=True, body="added 1 commit") for i in range(100)]
    prev = [_disc(f"prev{i}") for i in range(20)]
    fake = real(FakeGitLab(discussion_list=old + prev))
    out = json.loads(gitlab.resolve_stale_comments("7"))
    assert out["resolved"] == 20 and sorted(_resolved_ids(fake)) == sorted(d["id"] for d in prev)


def test_清單比上限長時截掉的是最舊的(real):
    """超過上限:取第一頁與最後幾頁,最新的那些(上一輪的)一定拿得到。"""
    discs = [_disc(f"d{i}") for i in range(100 * 8)]
    fake = real(FakeGitLab(discussion_list=discs))
    json.loads(gitlab.resolve_stale_comments("7"))
    assert "d799" in _resolved_ids(fake) and "d150" not in _resolved_ids(fake)


def test_標不掉的記下條數與種類_403_寫明是權限(real, capsys):
    real(FakeGitLab(discussion_list=[_disc("d1"), _disc("d2"), _disc("d3")], resolve=403))
    out = json.loads(gitlab.resolve_stale_comments("7"))
    assert (out["failed"], out["failed_kinds"]) == (3, {"rejected": 3})
    log = capsys.readouterr().out
    assert "3 條沒收掉" in log and "403" in log and "GITLAB_TOKEN 的權限不夠" in log


def test_列不出清單時記下狀態碼(real, capsys):
    real(FakeGitLab(discussion_list=403))
    out = json.loads(gitlab.resolve_stale_comments("7"))
    assert out["incomplete"] == "列不出討論清單(GitLab 回 403:GITLAB_TOKEN 的權限不夠)"
    assert "列不出討論清單" in capsys.readouterr().out


def test_這一輪剛貼的不收_上一輪的照收(real):
    """收舊意見排在這一輪的意見貼完之後,靠記號裡的 commit 分開:同一個 commit 的是這一輪的。"""
    this_round = _disc("now", body=f"{gitlab._inline_marker(HEAD)}\n**[major]** 這一輪的")
    last_round = _disc("prev", body=f"{gitlab._inline_marker('a' * 40)}\n**[major]** 上一輪的")
    legacy = _disc("legacy", body=f"{MARK}\n**[major]** 沒有 sha 的舊格式")
    fake = real(FakeGitLab(discussion_list=[last_round, legacy, this_round]))
    assert json.loads(gitlab.resolve_stale_comments("7", HEAD))["resolved"] == 2
    assert sorted(_resolved_ids(fake)) == ["legacy", "prev"]


def test_記號帶這一輪的_commit(real):
    fake = real(FakeGitLab())
    _post(line=0, **REFS)
    assert _unpositioned(fake)[0]["body"].startswith(f"<!-- segcra:review-inline {HEAD[:12]} -->\n")


def test_不接受不合法的_MR_編號(real):
    real(FakeGitLab(discussion_list=[]))
    with pytest.raises(ValueError):
        gitlab.resolve_stale_comments("7/../../../other")
