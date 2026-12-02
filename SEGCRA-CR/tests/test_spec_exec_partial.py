"""執行驗證沒做完時,已經有的結果照樣交出來(MR 總結看得到筆數),而且不算通過。

三種停法:跑測資跑到一半時間到、LLM 判斷(仲裁)到一半時間到、LLM 判斷超過次數上限。
全部走真正的 review_mr,只換掉模型呼叫與沙盒。"""
import asyncio
import copy
import json
import os
import subprocess
import sys
import time
import types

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
    [f] = [f for f in report["findings"] if "皆符合預期" in f["title"]]
    assert "測資由程式照規格" in f["detail"] and "測資由模型" not in f["detail"]


def test_模型產生的通過時說明維持原句(review):
    plan = _plan(2)
    plan.pop("generation")
    report, _ = review(plan, _execute_as_expected)
    [f] = [f for f in report["findings"] if "皆符合預期" in f["title"]]
    assert "測資由模型依規格" in f["detail"] and "測資與驗證出自模型" in f["detail"]


def test_測資生成到一半時間到_寫出改用模型產生的原因(review):
    async def hangs(cfg, code, text, profile_name=None):
        spec_exec._note_skipped("規格有條件格式表達不了的寫法:要看近 30 天")
        await asyncio.sleep(LIMIT + 3)
    report, body = review(generate=hangs)
    assert "這份規格用不了程式產生" in body and "要看近 30 天" in body
    assert "測資共 0 筆" in body
    _not_passed(report, spec_exec.STAGE_GENERATE_NAME)


def test_測資只生到一半_生出來的照樣跑(review):
    report, body = review(_plan(4, timed_out=True), _fake_execute())
    assert "測資共 4 筆:跑了 4 筆,通過 4 筆" in body
    assert any(f.get("stage") == spec_exec.STAGE_GENERATE_NAME for f in report["findings"])
    assert ci_gate.exit_code(report) == ci_gate.EXIT_INCOMPLETE


def test_模型產生生到一半時間到_留下已經生出的案例(monkeypatch):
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
    assert len(calls) == 2, "剩的時間不夠:不再重試"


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


# ─────────────────── 這次用哪一種做法生測資,MR 上看得到 ───────────────────

_R140 = (spec_exec.PKG_ROOT / "specs" / "R-140.md").read_text(encoding="utf-8")
_MODEL_REPLY = json.dumps({
    "schema_ddl": ["CREATE TABLE txn_log (account_id VARCHAR(10))"],
    "conditions": [{"id": "C1", "desc": "x"}],
    "cases": [{"case_id": f"m{d}", "condition_id": "C1", "direction": d, "expect_flagged": d == "true",
               "rows": [["txn_log", "A"]], "note": "n"} for d in ("true", "false")]})


def _agent(structure):
    async def run(cfg, profile, system, user, hub=None, use_tools=True, verbose=True, meta=None):
        if system == spec_exec.STRUCTURE_SYSTEM:
            return json.dumps(structure, ensure_ascii=False)
        return _MODEL_REPLY
    return run


def _bad_structure(monkeypatch):
    return {"supported": True, "table": "沒有這張表"}, "模型整理出的條件跟規格或資料表對不上:"


def _unsupported(monkeypatch):
    return {"supported": False, "unsupported_reasons": ["要 join 客戶資料表\n算年齡"]}, "要 join 客戶資料表 算年齡"


def _generator_error(monkeypatch):
    def boom(*a):
        raise ValueError("內部細節")
    monkeypatch.setattr(spec_struct, "build_plan", boom)
    return spec_struct.EXAMPLE_R140, "程式產生測資時出錯(ValueError)"


def _rows_not_fit(monkeypatch):
    plan, gaps = spec_struct.build_plan(spec_struct.norm_ir(copy.deepcopy(spec_struct.EXAMPLE_R140)), _R140)
    plan["cases"][0]["rows"][0] = plan["cases"][0]["rows"][0][:2]
    monkeypatch.setattr(spec_struct, "build_plan", lambda *a: (plan, gaps))
    return spec_struct.EXAMPLE_R140, "筆測資放不進資料表"


@pytest.mark.parametrize("make", [_unsupported, _bad_structure, _generator_error, _rows_not_fit])
def test_改用模型產生時MR上寫出原因(review, monkeypatch, make):
    structure, want = make(monkeypatch)
    monkeypatch.setattr(spec_exec, "run_agent", _agent(structure))
    monkeypatch.setattr(spec_exec, "call_incomplete", lambda meta, profile: None)
    real = spec_exec.generate_cases

    async def gen(cfg, code, text):
        return await real(cfg, "R-140", _R140)
    report, body = review(generate=gen, execute=_execute_as_expected, limit=60)
    assert "測資:**模型產生**(模型直接寫出測資與預期結果)。這份規格用不了程式產生,原因:" in body and want in body
    assert "內部細節" not in body and "測資:程式產生" not in body
    assert "測資共 2 筆:跑了 2 筆" in body, "退回的測資照樣執行"
    assert "structure_skipped" in report["_spec_exec"]


def _execute_as_expected(sql, plan, deadline=None, partial=None):
    return {"case_results": [{**_row(c), "direction": c["direction"],
                              "expect_flagged": c["expect_flagged"],
                              "actual_flagged": c["expect_flagged"]} for c in plan["cases"]],
            "mismatches": [], "sql_error": None, "testdata_error": None, "sandbox_error": None,
            "table_error": None, "engine": "stub", "timed_out": False}


def test_程式產生測資時MR上也寫(review):
    _, body = review(_plan(2), _fake_execute())
    assert "測資:程式產生(模型把規格整理成條件" in body
    assert "改用模型產生" not in body


def _drop_branch3(ir):
    ir["branches"] = ir["branches"][:2]


def _drop_balance(ir):
    b = ir["branches"][0]
    b["conds"] = [c for c in b["conds"] if c[0] != "eod_balance"]


def _drop_rev_flag(ir):
    for name, preds in ir["classes"].items():
        ir["classes"][name] = [p for p in preds if p[0] != "rev_flag"]


@pytest.mark.parametrize("example,code,drop", [
    (spec_struct.EXAMPLE_RM1, "RETAIL_M1_EVAL", _drop_branch3),
    (spec_struct.EXAMPLE_RM1, "RETAIL_M1_EVAL", _drop_balance),
    (spec_struct.EXAMPLE_R140, "R-140", _drop_rev_flag)])
def test_已知限制_結構漏掉的抓不到(example, code, drop):
    """docs/05 與 spec_struct 檔頭寫的限制:檢查只看結構寫了的在不在原文。哪天抓得到了,文件要跟著改。"""
    text = (spec_exec.PKG_ROOT / "specs" / f"{code}.md").read_text(encoding="utf-8")
    ir = copy.deepcopy(example)
    drop(ir)
    assert ir != example, "這個測試要真的拿掉東西"
    assert spec_struct.validate(ir, text) == []


def test_剩的時間不夠之後_不再問下一個(review):
    asked = []

    async def verdicts(cfg, spec_text, sql, mm, profile_name=None):
        asked.append(mm["case_id"])
        if len(asked) == 2:
            return spec_exec._arbiter_inconclusive("剩的時間不夠", spec_exec.NOT_JUDGED_TIME)
        return {"who_is_wrong": "sql", "reason": "r"}
    _, body = review(_plan(6), _fake_execute(bad=5), verdicts)
    assert asked == ["S000", "S001"] and "時間到了 4 筆" in body


def test_真的_execute_cases_跑完的逐筆寫進_partial(monkeypatch):
    """卡在一個查詢上時靠它拿已經跑完的:跑的當下就要看得到,不是回來才給。"""
    seen, partial = [], {}

    class Cur:
        description = [("c",)]
        def execute(self, sql, params=None):
            if sql == "SELECT 1":
                seen.append(len(partial["case_results"]))
        def fetchone(self): return ("16.0", "Dev")
        def fetchall(self): return [(1,)]

    class Con:
        def cursor(self): return Cur()
        def rollback(self): pass
        def close(self): pass
    fake = types.ModuleType("pymssql")
    fake.connect = lambda **kw: Con()
    monkeypatch.setitem(sys.modules, "pymssql", fake)
    monkeypatch.setattr(spec_exec, "_sandbox_params",
                        lambda: {"server": "x", "port": 1, "user": "u", "password": "p"})
    monkeypatch.setattr(spec_exec, "_drop_stale_sandbox_dbs", lambda admin: None)
    monkeypatch.setattr(spec_exec, "prepare_sql", lambda sql: sql)
    out = spec_exec.execute_cases("SELECT 1", _plan(3), None, partial)
    assert seen == [0, 1, 2] and len(out["case_results"]) == 3
    assert spec_exec._partial_result(_plan(3), partial)["case_results"] == out["case_results"]


@pytest.mark.parametrize("name,module,attr,default", [
    ("SPEC_EXEC_MAX_COMBINATIONS", "spec_struct", "MAX_FULL_COMBINATIONS", 1024),
    ("SPEC_EXEC_MAX_ARBITRATIONS", "spec_exec", "MAX_ARBITRATIONS", 5)])
def test_兩個上限可以用環境變數調(name, module, attr, default):
    """另開行程讀:值在匯入時決定。設錯的要停,不能安靜地用別的值。"""
    def run(value):
        env = {k: v for k, v in os.environ.items() if k != name}
        if value is not None:
            env[name] = value
        return subprocess.run([sys.executable, "-c", f"from orchestrator import {module} as m; print(m.{attr})"],
                              capture_output=True, text=True, env=env, cwd=spec_exec.PKG_ROOT)
    assert run(None).stdout.split()[-1] == str(default)
    assert run("7").stdout.split()[-1] == "7"
    assert run("0").returncode != 0 and name in run("abc").stderr
