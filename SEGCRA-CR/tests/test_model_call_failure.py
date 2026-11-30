"""主審查的模型呼叫失敗時,確定性的結果不跟著消失。

連不上、逾時、端點錯誤時,用空報告走完後處理:規則命中等程式確定性檢查照常報出,補一條 major
「審查模型沒有完成」、交人工。對外只寫問題類型與處理方式,不寫例外訊息(主機位址、端點回應)。
取消(webhook 的總時間上限、新 commit 取消舊審查)照樣往外傳。
"""
import asyncio
import json
import time

import httpx
import openai
import pytest

from orchestrator import pipeline
from orchestrator.config import load_config
from toolbox import gitlab

SECRET = "ZZ_HOST_192.0.2.10:443_ZZ"     # 例外訊息裡的內部細節(RFC 5737 的範例位址),不可以出現在報告與 log
_REQ = httpx.Request("POST", "http://model.invalid/v1/chat/completions")


def _status(cls, code):
    return cls(SECRET, response=httpx.Response(code, request=_REQ), body=None)


ERRORS = [
    (openai.APITimeoutError(request=_REQ), "timeout"),
    (asyncio.TimeoutError(), "timeout"),
    (TimeoutError(SECRET), "timeout"),
    (openai.APIConnectionError(message=SECRET, request=_REQ), "connection"),
    (_status(openai.RateLimitError, 429), "rate_limited"),
    (_status(openai.BadRequestError, 400), "rejected"),
    (_status(openai.AuthenticationError, 401), "rejected_key"),
    (_status(openai.PermissionDeniedError, 403), "rejected_key"),
    (_status(openai.InternalServerError, 500), "server_error"),
    (_status(openai.APIStatusError, 503), "server_error"),
    (RuntimeError(SECRET), "other"),
    (ValueError(SECRET), "other"),
]


@pytest.mark.parametrize("error,kind", ERRORS)
def test_問題類型(error, kind):
    assert pipeline._model_failure_kind(error) == kind


def test_狀態碼拿不到時當成拒絕():
    err = _status(openai.APIStatusError, 500)
    err.status_code = None
    assert pipeline._model_failure_kind(err) == "rejected"


@pytest.fixture
def review(monkeypatch, tmp_path):
    fixtures, output = tmp_path / "fixtures", tmp_path / "out"
    fixtures.mkdir()
    output.mkdir()
    monkeypatch.setattr(gitlab, "FIXTURES_DIR", fixtures)
    monkeypatch.setattr(gitlab, "OUTPUT_DIR", output)
    monkeypatch.setenv("REVIEW_OUTPUT", str(output))

    def _run(sql, error, *, partial=None, baseline=False):
        (fixtures / "mr_962.json").write_text(json.dumps({
            "title": "調整", "description": "例行維護", "sha": "e1b0" + "0" * 36,
            "files": [{"path": "sql/x.sql", "diff": "@@ -1 +1 @@\n+" + sql, "full_content": sql}],
        }, ensure_ascii=False), encoding="utf-8")

        async def failing_run_agent(cfg, profile, system, user, hub, meta=None, **kw):
            if meta is not None and partial:
                meta.update(partial)             # 失敗前已經跑了幾輪
            raise error

        monkeypatch.setattr(pipeline, "run_agent", failing_run_agent)
        return asyncio.run(pipeline.review_mr(load_config(), "962", baseline=baseline)), output
    return _run


def _failed(report):
    return [f for f in report["findings"] if f["title"] == pipeline._FAILED_TITLE]


@pytest.mark.parametrize("error,kind", ERRORS)
def test_確定性結果照常報出_補major_不得放行(review, error, kind):
    report, _ = review("DELETE FROM t", error)
    assert any(f["title"].startswith("[R001]") for f in report["findings"])
    [f] = _failed(report)
    assert f["severity"] == "major" and pipeline._MODEL_FAILURE_TEXT[kind] in f["detail"]
    assert report["decision"] != "auto_approved"
    assert report["_output_meta"]["failed"] == kind


def test_沒有任何確定性命中時也交人工(review):
    report, _ = review("SELECT id FROM t WHERE id = 1", openai.APIConnectionError(request=_REQ))
    assert len(_failed(report)) == 1 and report["decision"] == "needs_human"



def test_金鑰被拒絕時說是金鑰_400_維持原本的說法():
    text = pipeline._MODEL_FAILURE_TEXT
    assert "LLM_API_KEY" in text["rejected_key"] and "金鑰" in text["rejected_key"]
    assert "LLM_API_KEY" not in text["rejected"]
    assert pipeline._model_failure_kind(_status(openai.BadRequestError, 400)) == "rejected"


def test_SQL_方言不是_tsql_時_log_報告_MR_總結都寫一句(review, monkeypatch, capsys):
    monkeypatch.setattr(pipeline, "DIALECT", "ansi")
    report, output = review("SELECT id FROM t WHERE id = 1", openai.APIConnectionError(request=_REQ))
    assert report["_sql_dialect"] == "ansi"
    assert "不是正式環境的 tsql" in report["summary"]
    assert "不是正式環境的 tsql" in capsys.readouterr().out
    posted = "".join(p.read_text(encoding="utf-8") for p in output.rglob("*.json"))
    assert "不是正式環境的 tsql" in posted


def test_SQL_方言是_tsql_時不寫(review):
    report, _ = review("SELECT id FROM t WHERE id = 1", openai.APIConnectionError(request=_REQ))
    assert "_sql_dialect" not in report and "tsql" not in report["summary"]


@pytest.mark.parametrize("error,kind", ERRORS)
def test_報告與log不帶例外訊息與類別名稱(review, capsys, error, kind):
    report, output = review("DELETE FROM t", error)
    text = json.dumps(report, ensure_ascii=False)
    posted = "".join(p.read_text(encoding="utf-8") for p in output.rglob("*.json"))
    logged = capsys.readouterr().out
    for where in (text, posted, logged):
        assert SECRET not in where and type(error).__name__ not in where
    assert f"主審查模型呼叫失敗({kind})" in logged


def test_失敗前已記下的用量照實記(review):
    partial = {"prompt_tokens_total": 1200, "completion_tokens_total": 80}
    report, _ = review("DELETE FROM t", openai.APITimeoutError(request=_REQ), partial=partial)
    meta = report["_output_meta"]
    assert (meta["prompt_tokens_total"], meta["completion_tokens_total"], meta["failed"]) == \
        (1200, 80, "timeout")


def test_前幾輪的用量達到上限也不算截斷_只補沒有完成那條(review):
    """模型在第二輪以後才失敗時,meta 裡的用量是前一輪的;這次沒有最終輸出,不能說它被截斷。"""
    partial = {"finish_reason": "length", "completion_tokens": 10 ** 9}
    report, _ = review("DELETE FROM t", openai.APITimeoutError(request=_REQ), partial=partial)
    titles = [f["title"] for f in report["findings"]]
    assert pipeline._FAILED_TITLE in titles and pipeline._TRUNCATED_TITLE not in titles
    assert report["_output_meta"]["truncated"] is False


def test_沒有失敗時截斷照常判斷():
    rec = pipeline._output_meta_record({"finish_reason": "length"}, 8192)
    assert rec["truncated"] is True and rec["failed"] is None


def test_失敗時不寫原始輸出檔(review):
    _, output = review("DELETE FROM t", RuntimeError(SECRET))
    assert not list(output.rglob("mr_962_raw.txt"))


def test_取消照樣往外傳(review):
    with pytest.raises(asyncio.CancelledError):
        review("DELETE FROM t", asyncio.CancelledError())


def test_baseline模式照舊丟例外(review):
    """評測用的對照組:失敗就該讓評測看到。"""
    with pytest.raises(RuntimeError):
        review("DELETE FROM t", RuntimeError("x"), baseline=True)


# ─────────────────── 後處理的單元 ───────────────────

def test_模型呼叫失敗時_解析回空報告():
    out = pipeline._parse_model_output(None, {"failed": "timeout"}, 8192)
    assert out == {"summary": pipeline._FAILED_SUMMARY, "findings": []}


def test_沒有失敗時照常解析():
    out = pipeline._parse_model_output('{"summary": "x", "findings": []}', {"failed": None}, 8192)
    assert out == {"summary": "x", "findings": []}


def test_不認得的類型記成_other():
    assert pipeline._output_meta_record({"failed": "ZZ"}, 8192)["failed"] == "other"
    report = pipeline.enforce_truncation({"findings": []}, {"failed": "ZZ"}, 8192)
    [f] = _failed(report)
    assert pipeline._MODEL_FAILURE_TEXT["other"] in f["detail"] and "ZZ" not in f["detail"]


def test_沒有失敗時不補(review):
    report = pipeline.enforce_truncation({"findings": []}, {"finish_reason": "stop"}, 8192)
    assert _failed(report) == [] and report["_output_meta"]["failed"] is None


def test_模型自己輸出同標題的info會被取代():
    fake = {"file": "(MR 內容)", "line": 0, "severity": "info", "title": pipeline._FAILED_TITLE,
            "detail": "沒事", "suggestion": "", "citations": []}
    report = pipeline.enforce_truncation({"findings": [fake]}, {"failed": "connection"}, 8192)
    [f] = _failed(report)
    assert f["severity"] == "major" and f["detail"] != "沒事"


def _input_truncated(report):
    return [f for f in report["findings"]
            if f["title"] in (pipeline._INPUT_TRUNCATED_TITLE, pipeline._INPUT_UNKNOWN_TITLE)]


READ = {"input_completeness": "complete"}


def test_輸入被截斷_記成主審查沒跑完_內文寫出數字():
    """沒讀完是「主審查沒跑完」,不是缺陷:帶 stage(review_incomplete 認得到),內文寫出哪一輪、
    端點讀了多少、估計送了多少、num_ctx,看的人才分得出是 MR 太大還是端點設定不對。"""
    from orchestrator import agent
    detail = {"round": 2, "prompt_tokens": 32768, "estimated_tokens": 43135, "sent_chars": 49403,
              "num_ctx": 32768, "reason": agent.INPUT_NEAR_LIMIT}
    report = pipeline.enforce_truncation(
        {"findings": []}, {"input_completeness": "truncated", "finish_reason": "stop",
                           "input_detail": detail}, 8192)
    [f] = _input_truncated(report)
    assert f["title"] == pipeline._INPUT_TRUNCATED_TITLE and f["stage"] == "主審查"
    for text in ("第 2 輪", "32768 tokens", "43135 tokens", "49403 字元", "num_ctx 32768",
                 agent.INPUT_NEAR_LIMIT):
        assert text in f["detail"], text
    assert f["_source"] == pipeline.PROGRAM_SOURCE
    assert pipeline.review_incomplete(report) == [f["title"]]


def test_原因不認得時不回顯_也不說成沒有回報():
    report = pipeline.enforce_truncation(
        {"findings": []}, {"input_completeness": "truncated", "finish_reason": "stop",
                           "input_detail": {"reason": "端點回的任意字串"}}, 8192)
    [f] = _input_truncated(report)
    assert "任意字串" not in f["detail"] and "沒有回報讀入量" not in f["detail"]


def test_輸入讀完了_不補():
    report = pipeline.enforce_truncation({"findings": []}, {**READ, "finish_reason": "stop"}, 8192)
    assert _input_truncated(report) == []


def test_端點沒回報讀入量_無法確認_跟被截掉一樣補():
    """不知道有沒有讀完,不能當成讀完了(meta 沒有這個鍵 = 沒有任何一輪的判斷)。"""
    report = pipeline.enforce_truncation({"findings": []}, {"finish_reason": "stop"}, 8192)
    [f] = _input_truncated(report)
    assert f["title"] == pipeline._INPUT_UNKNOWN_TITLE


def test_輸入截斷和輸出截斷可以同時補():
    # 兩者各自獨立:輸入被截、輸出又打到上限,兩條都要在(不是補了一條就 return)
    report = pipeline.enforce_truncation(
        {"findings": []}, {"input_completeness": "truncated", "finish_reason": "length",
                           "completion_tokens": 8192}, 8192)
    assert len(_input_truncated(report)) == 1
    assert any(f["title"] == pipeline._TRUNCATED_TITLE for f in report["findings"])


def test_模型失敗時不另補輸入截斷_失敗那條已交人工():
    # 失敗會提早 return:那時的用量是前幾輪的,輸入判斷不可靠,失敗那條已足夠交人工
    report = pipeline.enforce_truncation(
        {"findings": []}, {"failed": "connection", "input_completeness": "truncated"}, 8192)
    assert _input_truncated(report) == []
    assert _failed(report) != []


def test_輸入有沒有讀完記進_output_meta():
    # 跟 completeness 一樣進稽核欄位,評測存檔才統計得出發生幾次;沒有判斷結果時是 unknown
    rec = pipeline._output_meta_record({"input_completeness": "truncated", "finish_reason": "stop",
                                        "input_detail": {"round": 2}}, 8192)
    assert rec["input_completeness"] == "truncated" and rec["input_detail"] == {"round": 2}
    assert pipeline._output_meta_record({"finish_reason": "stop"}, 8192)["input_completeness"] == "unknown"


# ─────────────────── 主審查的時間上限、端點無法使用時後面不再呼叫模型 ───────────────────

@pytest.fixture
def staged(monkeypatch, tmp_path):
    """review_mr 跑一次,記下冷讀與執行驗證有沒有被呼叫。main:主審查的模型呼叫(async 函式)。"""
    fixtures, output = tmp_path / "fixtures", tmp_path / "out"
    fixtures.mkdir()
    output.mkdir()
    monkeypatch.setattr(gitlab, "FIXTURES_DIR", fixtures)
    monkeypatch.setattr(gitlab, "OUTPUT_DIR", output)
    monkeypatch.setenv("REVIEW_OUTPUT", str(output))
    calls = []

    async def cold(cfg, mr, head_texts=None):
        calls.append("cold")
        from orchestrator.cold_read import ColdRead
        return ColdRead(flagged=False)

    async def spec_exec(cfg, hub, mr, *a, **kw):
        calls.append("spec_exec")
        return {"passed": True, "findings": []}

    monkeypatch.setattr(pipeline, "_cold_read", cold)
    monkeypatch.setattr(pipeline, "run_spec_exec", spec_exec)

    def _run(main, sql="SELECT id FROM t WHERE id = 1", outer=30):
        (fixtures / "mr_963.json").write_text(json.dumps({
            "title": "調整", "description": "例行維護", "sha": "e1b1" + "0" * 36,
            "files": [{"path": "sql/x.sql", "diff": "@@ -1 +1 @@\n+" + sql, "full_content": sql}],
        }, ensure_ascii=False), encoding="utf-8")

        async def run_agent(cfg, profile, system, user, hub, meta=None, **kw):
            calls.append("main")
            return await main()

        monkeypatch.setattr(pipeline, "run_agent", run_agent)
        report = asyncio.run(asyncio.wait_for(pipeline.review_mr(load_config(), "963"), outer))
        return report, calls
    return _run


def _stages(report):
    return {f.get("stage"): f for f in report["findings"] if f.get("stage")}


def test_端點不回應時_整份審查在上限內結束_確定性結果照常_後面不再呼叫模型(staged, monkeypatch):
    """端點收了連線卻一直不回:主審查到自己的上限就停,冷讀與測資生成不再呼叫模型,
    整份審查遠在外層的上限之前結束,確定性的結果照常報出,決策交人工。"""
    import time
    monkeypatch.setattr(pipeline, "MAIN_REVIEW_TIMEOUT_SECONDS", 0.3)

    async def hang():
        await asyncio.Event().wait()

    t0 = time.monotonic()
    report, calls = staged(hang, sql="DELETE FROM t", outer=20)
    assert time.monotonic() - t0 < 15
    assert calls == ["main"]                               # 冷讀、執行驗證都沒有呼叫
    assert any(f["title"].startswith("[R001]") for f in report["findings"])   # 確定性的結果
    [f] = _failed(report)
    assert pipeline._MODEL_FAILURE_TEXT["timeout"] in f["detail"]
    stages = _stages(report)
    for stage in ("冷讀", "執行驗證"):
        assert pipeline._ENDPOINT_DOWN_REASON in stages[stage]["detail"]
        assert stages[stage]["severity"] == "major"
    assert report["decision"] != "auto_approved"


def test_端點不回應而且沒有確定性命中時_決策交人工(staged, monkeypatch):
    monkeypatch.setattr(pipeline, "MAIN_REVIEW_TIMEOUT_SECONDS", 0.3)

    async def hang():
        await asyncio.Event().wait()

    report, calls = staged(hang)
    assert calls == ["main"] and report["decision"] == "needs_human"


def test_連不上時後面也不再呼叫模型(staged):
    async def refuse():
        raise openai.APIConnectionError(message=SECRET, request=_REQ)

    report, calls = staged(refuse)
    assert calls == ["main"]
    assert {"冷讀", "執行驗證"} <= set(_stages(report))


@pytest.mark.parametrize("error", [
    _status(openai.InternalServerError, 500), _status(openai.BadRequestError, 400),
    _status(openai.RateLimitError, 429), RuntimeError(SECRET),
])
def test_端點還在時_冷讀與執行驗證照常跑(staged, error):
    """端點錯誤、拒絕(例如主審查的輸入超過上限)、忙碌:不代表端點不能用,後面的呼叫照常試。"""
    async def fail():
        raise error

    report, calls = staged(fail)
    assert calls == ["main", "cold", "spec_exec"]
    assert "冷讀" not in _stages(report) and "執行驗證" not in _stages(report)


def test_主審查沒有失敗時_照常跑完(staged):
    async def ok():
        return json.dumps({"summary": "沒問題", "score": 100, "findings": []}, ensure_ascii=False)

    report, calls = staged(ok)
    assert calls == ["main", "cold", "spec_exec"] and _failed(report) == []


def test_主審查用自己的時間上限():
    seen = {}

    async def run(cfg, profile, system, user, hub, meta=None, **kw):
        await asyncio.sleep(5)

    async def go():
        import unittest.mock as m
        with m.patch.object(pipeline, "run_agent", run), \
                m.patch.object(pipeline, "MAIN_REVIEW_TIMEOUT_SECONDS", 0.05):
            return await pipeline._run_main_review(None, None, "", "", None, None, seen, "1", _far())

    assert asyncio.run(go()) is None and seen["failed"] == "timeout"


def test_等主審查時外層被取消_模型呼叫一起取消():
    """webhook 的總時間上限、新 commit 取消舊審查:取消要傳進模型呼叫,不留下沒人收尾的請求。"""
    cancelled = []

    async def run(cfg, profile, system, user, hub, meta=None, **kw):
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    async def go():
        import unittest.mock as m
        with m.patch.object(pipeline, "run_agent", run):
            task = asyncio.ensure_future(
                pipeline._run_main_review(None, None, "", "", None, None, {}, "1", _far()))
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(go())
    assert cancelled == [True]


@pytest.mark.parametrize("env,expected,warned", [
    ({}, 1800, False),                                                  # 預設:整份 2400 留 600
    ({"MAIN_REVIEW_TIMEOUT_SECONDS": "900"}, 900, False),
    ({"MAIN_REVIEW_TIMEOUT_SECONDS": "2300"}, 1800, True),              # 太長:改回上限並警告
    ({"REVIEW_TIMEOUT_SECONDS": "3600"}, 3000, False),
    ({"REVIEW_TIMEOUT_SECONDS": "600"}, 300, False),                    # 整份很短:留一半
    ({"REVIEW_TIMEOUT_SECONDS": "600", "MAIN_REVIEW_TIMEOUT_SECONDS": "500"}, 300, True),
    ({"MAIN_REVIEW_TIMEOUT_SECONDS": "壞掉"}, 1800, False),             # 讀不懂:退回預設
])
def test_主審查的時間上限比整份短(monkeypatch, capsys, env, expected, warned):
    monkeypatch.delenv("REVIEW_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("MAIN_REVIEW_TIMEOUT_SECONDS", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert pipeline._main_review_timeout() == expected
    assert ("不比整份審查的上限" in capsys.readouterr().out) is warned


def test_沒有執行的環節_寫出原因():
    f = pipeline._incomplete_finding("冷讀", reason="端點不能用")
    assert f["stage"] == "冷讀" and f["severity"] == "major"
    assert "冷讀 沒有執行:端點不能用" in f["detail"] and "沒有執行" in f["title"]


def test_只有連不上與逾時算端點無法使用():
    assert pipeline._endpoint_unavailable({"failed": "timeout"})
    assert pipeline._endpoint_unavailable({"failed": "connection"})
    for kind in ("rate_limited", "rejected", "server_error", "other", None):
        assert not pipeline._endpoint_unavailable({"failed": kind})


# ─────────────────── 整份審查的截止時間 ───────────────────

def _far():
    return time.monotonic() + 3600


def test_主審查用掉大部分時間之後_整份仍在上限內結束_確定性結果照常(staged, monkeypatch):
    """端點沒掛、只是慢:主審查用掉大部分時間,冷讀與執行驗證只能用剩下的,剩不夠就不開始。
    整份在截止時間內結束,確定性的結果照常出現,決策不是自動放行。"""
    # 審查開始到主審查之前(取 MR、預掃、工具伺服器啟動)也要時間,數字留寬一點
    monkeypatch.setattr(pipeline, "REVIEW_BUDGET_SECONDS", 10.0)
    monkeypatch.setattr(pipeline, "MIN_STAGE_SECONDS", 6.0)

    async def slow_ok():
        await asyncio.sleep(5)                  # 主審查自己的上限(1800)內,但用掉大部分整份的時間
        return json.dumps({"summary": "沒問題", "score": 100, "findings": []}, ensure_ascii=False)

    t0 = time.monotonic()
    report, calls = staged(slow_ok, sql="DELETE FROM t", outer=60)
    assert time.monotonic() - t0 < 10.0 + 3.0    # 截止時間加上收尾,遠在外層之前
    assert calls == ["main"]                     # 剩不到 6 秒:冷讀、執行驗證都沒開始
    assert any(f["title"].startswith("[R001]") for f in report["findings"])
    stages = _stages(report)
    for stage in ("冷讀", "執行驗證"):
        assert pipeline._NO_TIME_REASON in stages[stage]["detail"]
    assert _failed(report) == []                 # 主審查本身有完成
    assert report["decision"] != "auto_approved"


def test_剩下的時間比冷讀自己的上限短時_冷讀只能用剩下的(staged, monkeypatch):
    monkeypatch.setattr(pipeline, "REVIEW_BUDGET_SECONDS", 8.0)
    monkeypatch.setattr(pipeline, "MIN_STAGE_SECONDS", 0.5)

    async def main_ok():
        await asyncio.sleep(1)
        return json.dumps({"summary": "沒問題", "score": 100, "findings": []}, ensure_ascii=False)

    async def slow_cold(cfg, mr, head_texts=None):
        await asyncio.sleep(60)                 # 冷讀自己的上限是 600 秒

    monkeypatch.setattr(pipeline, "_cold_read", slow_cold)
    t0 = time.monotonic()
    report, calls = staged(main_ok, outer=60)
    assert time.monotonic() - t0 < 8.0 + 3.0
    cold = _stages(report)["冷讀"]
    assert "逾時" in cold["title"]               # 用剩下的時間跑,到截止就停
    assert "被整份審查的截止時間縮短了(原本是 600 秒)" in cold["detail"]
    assert "沒有執行" in _stages(report)["執行驗證"]["title"]


def test_預掃用掉大部分時間時_主審查也不超過截止時間(monkeypatch):
    """主審查的上限一樣取小的:剩下的比 MAIN_REVIEW_TIMEOUT_SECONDS 短時用剩下的。"""
    seen = {}

    async def run(cfg, profile, system, user, hub, meta=None, **kw):
        await asyncio.sleep(60)

    async def go():
        import unittest.mock as m
        with m.patch.object(pipeline, "run_agent", run), \
                m.patch.object(pipeline, "MIN_STAGE_SECONDS", 0.1):
            t0 = time.monotonic()
            out = await pipeline._run_main_review(None, None, "", "", None, None, seen, "1",
                                                  time.monotonic() + 0.3)
            return out, time.monotonic() - t0

    out, spent = asyncio.run(go())
    assert out is None and seen["failed"] == "timeout" and spent < 2


def test_剩下的時間不夠時不呼叫主審查_說明不寫成端點的問題(monkeypatch, capsys):
    calls = []

    async def run(cfg, profile, system, user, hub, meta=None, **kw):
        calls.append(1)

    async def go():
        import unittest.mock as m
        with m.patch.object(pipeline, "run_agent", run):
            return await pipeline._run_main_review(None, None, "", "", None, None, meta, "1",
                                                   time.monotonic() + 5)

    meta = {}
    assert asyncio.run(go()) is None and calls == [] and meta["failed"] == "no_time"
    assert "沒有呼叫主審查模型" in capsys.readouterr().out
    report = pipeline.enforce_truncation({"findings": []}, meta, 8192)
    [f] = _failed(report)
    assert pipeline._MODEL_FAILURE_TEXT["no_time"] in f["detail"]
    assert "審查環境的問題" not in f["detail"] and "維運" not in f["suggestion"]
    assert not pipeline._endpoint_unavailable(meta)


def test_端點的問題照舊寫維運():
    report = pipeline.enforce_truncation({"findings": []}, {"failed": "connection"}, 8192)
    [f] = _failed(report)
    assert "審查環境的問題" in f["detail"] and "維運" in f["suggestion"]


@pytest.mark.parametrize("left,own,expected", [
    (100.0, 600, 100.0),                         # 剩的比自己的上限短:用剩的
    (5000.0, 600, 600),                          # 剩很多:用自己的
    (29.0, 600, None),                           # 不到 MIN_STAGE_SECONDS:不開始
    (30.0, 600, 30.0),                           # 剛好:開始
    (-5.0, 600, None),                           # 已經過了截止
])
def test_每一步的上限(monkeypatch, left, own, expected):
    monkeypatch.setattr(pipeline.time, "monotonic", lambda: 1000.0)
    got = pipeline._stage_limit(own, 1000.0 + left)
    assert got == expected


@pytest.mark.parametrize("env,expected", [
    ({}, 2100),                                  # 2400 留 300 收尾
    ({"REVIEW_TIMEOUT_SECONDS": "3600"}, 3300),
    ({"REVIEW_TIMEOUT_SECONDS": "800"}, 600),    # 整份很短:收尾留四分之一
    ({"REVIEW_TIMEOUT_SECONDS": "壞掉"}, 2100),
    ({"FINISH_RESERVE_SECONDS": "120"}, 2280),   # 收尾保留可以調
    ({"FINISH_RESERVE_SECONDS": "900"}, 1800),   # 最多整份的四分之一(600)
    ({"FINISH_RESERVE_SECONDS": "壞掉"}, 2100),
    ({"REVIEW_TIMEOUT_SECONDS": "800", "FINISH_RESERVE_SECONDS": "100"}, 700),
])
def test_整份審查的截止時間(monkeypatch, env, expected):
    for k in ("REVIEW_TIMEOUT_SECONDS", "FINISH_RESERVE_SECONDS"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert pipeline._review_budget() == expected


@pytest.mark.parametrize("env,total,expected,warned", [
    (None, 2400, 300, False),
    ("120", 2400, 120, False),
    ("600", 2400, 600, False),                   # 剛好四分之一
    ("601", 2400, 600, True),
    (None, 800, 200, True),                      # 整份很短:預設的 300 也被縮,照樣說
])
def test_收尾保留最多整份的四分之一_縮了要說(monkeypatch, capsys, env, total, expected, warned):
    monkeypatch.delenv("FINISH_RESERVE_SECONDS", raising=False)
    if env is not None:
        monkeypatch.setenv("FINISH_RESERVE_SECONDS", env)
    assert pipeline._finish_reserve(total) == expected
    assert ("收尾保留" in capsys.readouterr().out) is warned


@pytest.mark.parametrize("env,budget,expected,warned", [
    (None, 2100, 30, False),
    ("10", 2100, 10, False),
    ("2099", 2100, 2099, False),
    ("2100", 2100, 30, True),                    # 不比截止時間短:模型的步驟永遠不跑
    ("9000", 2100, 30, True),
    ("壞掉", 2100, 30, False),                   # 讀不懂:env_seconds 自己退回預設並警告
])
def test_每步最少秒數要比截止時間短(monkeypatch, capsys, env, budget, expected, warned):
    monkeypatch.delenv("MIN_STAGE_SECONDS", raising=False)
    if env is not None:
        monkeypatch.setenv("MIN_STAGE_SECONDS", env)
    assert pipeline._min_stage_seconds(budget) == expected
    assert ("永遠不跑" in capsys.readouterr().out) is warned


def test_截止時間比每一步的上限加起來短(monkeypatch):
    """預設值下各步自己的上限加起來比整份長,所以才需要截止時間;截止也要留收尾的時間。"""
    for k in ("REVIEW_TIMEOUT_SECONDS", "MAIN_REVIEW_TIMEOUT_SECONDS", "FINISH_RESERVE_SECONDS"):
        monkeypatch.delenv(k, raising=False)
    budget = pipeline._review_budget()
    assert pipeline._main_review_timeout() + 600 + 1200 > budget
    assert budget + pipeline._finish_reserve(2400) == 2400 and budget == 2100


def test_逾時時寫的秒數是整數():
    assert pipeline._seconds(287.9) == 287 and pipeline._seconds(0.2) == 1


def test_執行驗證只能用剩下的時間_沙盒的截止時間跟著縮(staged, monkeypatch):
    """主審查、冷讀都很快,執行驗證卡住:到整份的截止時間就停,記成逾時;交給沙盒的截止時間
    也不超過整份的截止時間。"""
    monkeypatch.setattr(pipeline, "REVIEW_BUDGET_SECONDS", 6.0)
    monkeypatch.setattr(pipeline, "MIN_STAGE_SECONDS", 0.5)
    seen = {}

    async def hang_spec(cfg, hub, mr, *a, deadline=None, **kw):
        seen["left"] = deadline - time.monotonic()
        await asyncio.sleep(60)

    monkeypatch.setattr(pipeline, "run_spec_exec", hang_spec)

    async def ok():
        return json.dumps({"summary": "沒問題", "score": 100, "findings": []}, ensure_ascii=False)

    t0 = time.monotonic()
    report, calls = staged(ok, outer=60)
    assert time.monotonic() - t0 < 6.0 + 3.0
    assert 0 < seen["left"] <= 6.0                       # 不是執行驗證自己的 1200 秒
    spec = [f for f in report["findings"] if "逾時" in f["title"]]
    assert spec and "被整份審查的截止時間縮短了(原本是 1200 秒)" in spec[0]["detail"]


def test_一開始剩的時間就不夠時_三步都不呼叫模型_確定性結果照常(staged, monkeypatch):
    """前面的檢查用掉了幾乎全部時間:主審查、冷讀、執行驗證都不開始,各自寫出原因;主審查的說明
    寫「時間不夠」,不寫成端點的問題。確定性的結果照常出現,決策交人工。"""
    monkeypatch.setattr(pipeline, "REVIEW_BUDGET_SECONDS", 0.5)
    monkeypatch.setattr(pipeline, "MIN_STAGE_SECONDS", 1.0)

    async def never():
        raise AssertionError("不應該呼叫主審查")

    report, calls = staged(never, sql="DELETE FROM t", outer=60)
    assert calls == []
    assert any(f["title"].startswith("[R001]") for f in report["findings"])
    [f] = _failed(report)
    assert pipeline._MODEL_FAILURE_TEXT["no_time"] in f["detail"] and "維運" not in f["suggestion"]
    assert report["_output_meta"]["failed"] == "no_time"
    stages = _stages(report)
    for stage in ("冷讀", "執行驗證"):
        assert pipeline._NO_TIME_REASON in stages[stage]["detail"]
    assert report["decision"] != "auto_approved"


def test_逾時沒被縮短時不加說明():
    f = pipeline._timeout_finding("冷讀", 600, 600)
    assert "截止時間" not in f["detail"] and "600 秒" in f["detail"]
    g = pipeline._timeout_finding("冷讀", 87.6, 600)
    assert "87 秒" in g["detail"] and "原本是 600 秒" in g["detail"]


# ─────────────── baseline 對照組也要查完整度(被切也當完整會高估完整管線)───────────────

def _baseline_report(monkeypatch, tmp_path, *, truncated, read="complete"):
    """跑一次裸模型對照組,run_agent 回一份(視情況被截斷的)報告。"""
    fixtures, output = tmp_path / "fixtures", tmp_path / "out"
    fixtures.mkdir()
    output.mkdir()
    monkeypatch.setattr(gitlab, "FIXTURES_DIR", fixtures)
    monkeypatch.setattr(gitlab, "OUTPUT_DIR", output)
    monkeypatch.setenv("REVIEW_OUTPUT", str(output))
    (fixtures / "mr_963.json").write_text(json.dumps({
        "title": "x", "description": "y", "sha": "e1b0" + "0" * 36,
        "files": [{"path": "sql/x.sql", "diff": "@@ -1 +1 @@\n+SELECT 1",
                   "full_content": "SELECT 1"}],
    }, ensure_ascii=False), encoding="utf-8")

    async def run_agent(cfg, profile, system, user, hub, meta=None, **kw):
        if meta is not None and truncated:
            meta["finish_reason"] = "length"
            meta["input_completeness"] = "complete"   # 端點回報讀完了
            meta["completion_tokens"] = profile.max_output_tokens
        elif meta is not None:
            meta["finish_reason"] = "stop"
            meta["input_completeness"] = read
        return '{"summary": "對照", "findings": []}'

    monkeypatch.setattr(pipeline, "run_agent", run_agent)
    return asyncio.run(pipeline.review_mr(load_config(), "963", baseline=True))


def test_baseline被截斷時報告標出truncated(monkeypatch, tmp_path):
    """對照組被 json-repair 修回來就當完整報告、finding 變少,A/B 比較會高估完整管線。
    被截斷要標 truncated。"""
    report = _baseline_report(monkeypatch, tmp_path, truncated=True)
    assert report["_mode"] == "baseline" and report["truncated"] is True


def test_baseline沒截斷時truncated為False(monkeypatch, tmp_path):
    report = _baseline_report(monkeypatch, tmp_path, truncated=False)
    assert report["truncated"] is False


@pytest.mark.parametrize("read", ["truncated", "unknown"])
def test_baseline輸入沒讀完也算不完整(monkeypatch, tmp_path, read):
    """看著殘缺的 MR 審出來的對照組報告,一樣不能拿來比。"""
    report = _baseline_report(monkeypatch, tmp_path, truncated=False, read=read)
    assert report["truncated"] is True and report["input_completeness"] == read
