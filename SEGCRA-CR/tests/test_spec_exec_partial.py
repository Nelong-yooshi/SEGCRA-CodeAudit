"""執行驗證沒做完時,已經有的結果照樣交出來(MR 總結看得到筆數),而且不算通過。

三種停法:跑測資跑到一半時間到、LLM 判斷(仲裁)到一半時間到、LLM 判斷超過次數上限。
全部走真正的 review_mr,只換掉模型呼叫與沙盒。"""
import asyncio
import json
import time

import pytest

from orchestrator import ci_gate, pipeline, spec_exec, spec_struct
from orchestrator.agent import LlmNoTimeLeft
from orchestrator.config import load_config
from toolbox import gitlab

LIMIT = 6          # 整段的上限(秒);各段要比它早停


def _plan(n, **extra):
    return {"schema_ddl": ["CREATE TABLE txn_log (account_id VARCHAR(10))"],
            "conditions": [{"id": "C1", "desc": "x"}],
            "generation": spec_struct.GENERATION_STRUCTURE, "structure": [],
            "cases": [{"case_id": f"S{k:03d}", "condition_id": "C1", "direction": "true",
                       "expect_flagged": True, "note": "n", "rows": [["txn_log", "A"]]}
                      for k in range(n)], **extra}


def _row(case, ok=True):
    return {"case_id": case["case_id"], "condition_id": "C1", "direction": "true", "note": "n",
            "expect_flagged": True, "actual_flagged": ok, "actual_rows": [], "ok": ok}


def _fake_execute(bad=0, per_case=0.0, stuck_after=None):
    """照 execute_cases 的約定寫 partial、看截止時間;stuck_after 給定時卡在那之後的查詢上。"""
    def execute(sql, plan, deadline=None, partial=None):
        out = {"case_results": [], "mismatches": [], "sql_error": None, "testdata_error": None,
               "sandbox_error": None, "table_error": None, "engine": "stub", "timed_out": False}
        if partial is not None:
            partial.update(out, truth={})
            out = partial
        for k, case in enumerate(plan["cases"]):
            if deadline is not None and time.monotonic() >= deadline:
                out["timed_out"] = True
                break
            if stuck_after is not None and k >= stuck_after:
                time.sleep(LIMIT + 3)
            time.sleep(per_case)
            r = _row(case, ok=k >= bad)
            out["case_results"].append(r)
            if not r["ok"]:
                out["mismatches"].append({**r, "rows": case["rows"]})
        return out
    return execute


@pytest.fixture
def review(monkeypatch, tmp_path):
    def go(plan=None, execute=None, arbitrate=None, generate=None, limit=LIMIT, model=None):
        fixtures, output = tmp_path / "fixtures", tmp_path / "out"
        fixtures.mkdir()
        output.mkdir()
        (fixtures / "mr_951.json").write_text(json.dumps({
            "title": "R-201 調整", "description": "例行維護", "sha": "e1a1" + "0" * 36,
            "files": [{"path": "sql/x.sql", "diff": "@@ -1 +1 @@\n+SELECT 1",
                       "full_content": "SELECT account_id FROM txn_log"}]}, ensure_ascii=False),
            encoding="utf-8")
        monkeypatch.setattr(gitlab, "FIXTURES_DIR", fixtures)
        monkeypatch.setattr(gitlab, "OUTPUT_DIR", output)
        monkeypatch.setenv("REVIEW_OUTPUT", str(output))
        monkeypatch.setattr(pipeline, "SPEC_EXEC_TIMEOUT_SECONDS", limit)
        monkeypatch.setattr(pipeline, "MIN_STAGE_SECONDS", 0.05)

        async def fake_run_agent(cfg, profile, system, user, hub, verbose=True, use_tools=True,
                                 trace=None, meta=None):
            return json.dumps({"summary": "沒問題", "score": 100, "findings": [], **(model or {})},
                              ensure_ascii=False)

        async def gen(cfg, code, text, profile_name=None):
            return plan, [], []
        monkeypatch.setattr(pipeline, "run_agent", fake_run_agent)
        monkeypatch.setattr(spec_exec, "generate_cases", generate or gen)
        if execute:
            monkeypatch.setattr(spec_exec, "execute_cases", execute)
        if arbitrate:
            monkeypatch.setattr(spec_exec, "arbitrate", arbitrate)
        report = asyncio.run(pipeline.review_mr(load_config(), "951"))
        [posted] = [json.loads(p.read_text(encoding="utf-8")) for p in output.glob("*951*.json")
                    if "summary" in p.read_text(encoding="utf-8")][:1]
        return report, json.dumps(posted, ensure_ascii=False)
    return go


def _not_passed(report, stage):
    assert report["_spec_exec"]["passed"] is False
    assert any(f.get("stage") == stage for f in report["findings"]), "要記成這一環節沒跑完"
    assert report["decision"] != "auto_approved"
    assert ci_gate.exit_code(report) == ci_gate.EXIT_INCOMPLETE


async def _says_sql(cfg, spec_text, sql, mm, profile_name=None):
    return {"who_is_wrong": "sql", "reason": "門檻寫錯"}


def test_跑測資跑到一半時間到_跑完的照樣寫出來(review):
    report, body = review(_plan(100), _fake_execute(bad=2, per_case=0.2), _says_sql)
    t = report["_spec_exec"]["tally"]
    assert 0 < t["ran"] < 100 and t["not_run"] == 100 - t["ran"]
    assert (f"測資共 100 筆:跑了 {t['ran']} 筆,通過 {t['ran'] - 2} 筆,結果跟預期不同 2 筆,"
            f"沒跑到 {t['not_run']} 筆") in body
    assert "LLM 判斷是 SQL 錯的 2 筆:S000、S001" in body, "沙盒停下來之後,仲裁要還有時間"
    _not_passed(report, spec_exec.STAGE_SANDBOX_NAME)


def test_卡在一個查詢上_跑完的照樣拿得到(review):
    """已經開始的查詢不會被截止時間打斷:等不到它回來時,前面跑完的不能跟著不見。"""
    report, body = review(_plan(10), _fake_execute(bad=1, stuck_after=3), _says_sql)
    assert "測資共 10 筆:跑了 3 筆,通過 2 筆,結果跟預期不同 1 筆,沒跑到 7 筆" in body
    assert "LLM 判斷是 SQL 錯的 1 筆:S000" in body
    _not_passed(report, spec_exec.STAGE_SANDBOX_NAME)


def test_仲裁到一半時間到_判完的照樣寫出來(review):
    async def slow(cfg, spec_text, sql, mm, profile_name=None):
        if mm["case_id"] != "S000":
            await asyncio.sleep(LIMIT + 3)
        return {"who_is_wrong": "sql", "reason": "門檻寫錯"}
    report, body = review(_plan(10), _fake_execute(bad=5), slow)
    assert "測資共 10 筆:跑了 10 筆,通過 5 筆,結果跟預期不同 5 筆,沒跑到 0 筆" in body
    assert "LLM 判斷是 SQL 錯的 1 筆:S000" in body
    assert "沒判斷到的 4 筆" in body and "時間到了 4 筆" in body
    _not_passed(report, spec_exec.STAGE_ARBITRATE_NAME)


def test_仲裁超過次數上限_其餘記成待人工確認(review, monkeypatch):
    monkeypatch.setattr(spec_exec, "MAX_ARBITRATIONS", 3)
    asked = []

    async def verdicts(cfg, spec_text, sql, mm, profile_name=None):
        asked.append(mm["case_id"])
        return [{"who_is_wrong": "sql", "reason": "r"}, {"who_is_wrong": "testdata", "reason": "r"},
                spec_exec._arbiter_inconclusive("x", "truncated")][len(asked) - 1]
    report, body = review(_plan(10), _fake_execute(bad=8), verdicts)
    assert asked == ["S000", "S001", "S002"]
    assert "LLM 判斷是 SQL 錯的 1 筆:S000" in body
    assert "LLM 判斷是測資錯的 1 筆,判斷沒有結論的 1 筆,沒判斷到的 5 筆" in body
    assert "超過判斷次數上限 5 筆" in body
    _not_passed(report, spec_exec.STAGE_ARBITRATE_NAME)


def test_全部沒問題時筆數照寫而且通過(review):
    report, body = review(_plan(4), _fake_execute())
    assert "測資共 4 筆:跑了 4 筆,通過 4 筆,結果跟預期不同 0 筆,沒跑到 0 筆" in body
    assert report["_spec_exec"]["passed"] is True


def test_測資生成到一半時間到_寫出改用原本做法的原因(review):
    async def hangs(cfg, code, text, profile_name=None):
        spec_exec._note_skipped("規格放不進結構:要看近 30 天")
        await asyncio.sleep(LIMIT + 3)
    report, body = review(generate=hangs)
    assert "改用原本的做法(模型逐筆寫測資)" in body and "要看近 30 天" in body
    assert "測資共 0 筆" in body
    _not_passed(report, spec_exec.STAGE_GENERATE_NAME)


def test_測資只生到一半_生出來的照樣跑(review):
    report, body = review(_plan(4, timed_out=True), _fake_execute())
    assert "測資共 4 筆:跑了 4 筆,通過 4 筆" in body
    assert any(f.get("stage") == spec_exec.STAGE_GENERATE_NAME for f in report["findings"])
    assert ci_gate.exit_code(report) == ci_gate.EXIT_INCOMPLETE


def test_原本的做法生到一半時間到_留下已經生出的案例(monkeypatch):
    plan = {"schema_ddl": ["CREATE TABLE t (a INT)"],
            "conditions": [{"id": "C1", "desc": "x"}, {"id": "C2", "desc": "y"}],
            "cases": [{"case_id": "1", "condition_id": "C1", "direction": "true",
                       "expect_flagged": True, "rows": [["t", 1]], "note": ""}]}
    calls = []

    async def agent(cfg, profile, system, user, hub=None, use_tools=True, verbose=True, meta=None):
        calls.append(1)
        if len(calls) > 1:
            raise LlmNoTimeLeft("x")
        return json.dumps(plan)

    class P:
        max_output_tokens = 100
    class Cfg:
        def role_profile(self, name): return P()
    monkeypatch.setattr(spec_exec, "run_agent", agent)
    monkeypatch.setattr(spec_exec, "call_incomplete", lambda meta, profile: None)
    got, gaps, _ = asyncio.run(spec_exec._generate_cases_model(Cfg(), "R-1", "規格"))
    assert len(got["cases"]) == 1 and got["timed_out"] is True and gaps


def test_第二次仲裁沒送出_不說成改判(monkeypatch):
    async def call(cfg, profile, spec_text, sql, mm, *, mask):
        return (spec_exec._arbiter_inconclusive("x", spec_exec.NOT_JUDGED_TIME) if mask
                else {"who_is_wrong": "testdata", "reason": "r"})

    class Cfg:
        def role_profile(self, name): return None
    monkeypatch.setattr(spec_exec, "_arbitrate_call", call)
    v = asyncio.run(spec_exec.arbitrate(Cfg(), "", "", {}))
    assert v["who_is_wrong"] is None and v["why_kind"] == spec_exec.NOT_JUDGED_TIME


def test_剩的時間不夠的仲裁記成沒判斷到(monkeypatch):
    async def agent(*a, **k):
        raise LlmNoTimeLeft("x")
    monkeypatch.setattr(spec_exec, "run_agent", agent)
    mm = {"case_id": "1", "condition_id": "C1", "direction": "true", "rows": [],
          "expect_flagged": True, "actual_flagged": False}
    v = asyncio.run(spec_exec._arbitrate_call(None, None, "", "SELECT 1", mm, mask=False))
    assert v["why_kind"] == spec_exec.NOT_JUDGED_TIME


@pytest.mark.parametrize("total", [1200, 600, 60, 10])
def test_各段都比外層早停_順序固定(total):
    stops = [spec_exec._stop_at(1000.0 + total, 1000.0, b) for b in
             (spec_exec.GENERATE_STOP_BEFORE, spec_exec.SANDBOX_STOP_BEFORE,
              spec_exec.SANDBOX_HARD_BEFORE, spec_exec.RESULT_BEFORE)]
    assert stops == sorted(set(stops)) and stops[0] > 1000.0 and stops[-1] < 1000.0 + total
    assert spec_exec._stop_at(None, 0.0, spec_exec.RESULT_BEFORE) is None


def test_有一筆不同或沒跑到就不算通過():
    plan = _plan(2)
    ok = [_row(c) for c in plan["cases"]]
    assert spec_exec.gaps_and_passed(plan, {"case_results": ok})[1] is True
    assert spec_exec.gaps_and_passed(plan, {"case_results": ok[:1]})[1] is False
    assert spec_exec.gaps_and_passed(plan, {"case_results": [ok[0], _row(plan["cases"][1], False)]})[1] is False


def test_沙盒中途出錯時_跑完的照樣寫出來(review):
    def execute(sql, plan, deadline=None, partial=None):
        rows = [_row(c) for c in plan["cases"][:2]]
        return {"case_results": rows, "mismatches": [], "sql_error": None, "testdata_error": None,
                "sandbox_error": "沙盒執行異常:x", "table_error": None, "engine": None,
                "timed_out": False}
    report, body = review(_plan(5), execute)
    assert "測資共 5 筆:跑了 2 筆,通過 2 筆,結果跟預期不同 0 筆,沒跑到 3 筆" in body
    _not_passed(report, spec_exec.STAGE_SANDBOX_NAME)


def test_模型自己輸出的執行驗證欄位不算數(review, monkeypatch):
    """整段沒有結果時,報告裡不能留著模型自己寫的「通過」。"""
    async def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(pipeline, "run_spec_exec", boom)
    report, body = review(model={"_spec_exec": {"passed": True, "structure_skipped": "假的"},
                                 "_spec_exec_partial": {"structure_skipped": "假的"}})
    assert "_spec_exec" not in report and "假的" not in body
    assert report["decision"] != "auto_approved"


def test_原因只佔一行_不改變排版():
    got = pipeline._one_line("a\n# 標題\n`code` <b>" + "x" * 400)
    assert "\n" not in got and "`" not in got and "<" not in got and len(got) <= 301
