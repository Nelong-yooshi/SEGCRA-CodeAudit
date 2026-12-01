"""#56 結構路徑:模型只把規格填成結構,資料與預期值由程式產生(orchestrator/spec_struct.py)。

不呼叫真的模型、不連資料庫。結構用 spec_struct 裡手寫的兩份範例(R-140、RETAIL_M1_EVAL),
規格原文讀 specs/ 裡的同名檔。
"""
import asyncio
import copy
import datetime as dt
import functools
import json
from decimal import Decimal

import pytest

from orchestrator import spec_exec, spec_struct
from orchestrator.config import PKG_ROOT
from orchestrator.spec_struct import EXAMPLE_R140, EXAMPLE_RM1

R140_SPEC = (PKG_ROOT / "specs" / "R-140.md").read_text(encoding="utf-8")
RM1_SPEC = (PKG_ROOT / "specs" / "RETAIL_M1_EVAL.md").read_text(encoding="utf-8")


def _r140(**override):
    j = copy.deepcopy(EXAMPLE_R140)
    j.update(override)
    return j


# ─────────────────── 1. 結構檢查(validate)與一致性檢查(consistency) ───────────────────

@pytest.mark.parametrize("ir,spec", [(EXAMPLE_R140, R140_SPEC), (EXAMPLE_RM1, RM1_SPEC)],
                         ids=["R-140", "RETAIL_M1_EVAL"])
def test_手寫的兩份範例對真的規格檢查得過(ir, spec):
    """範例同時是給模型看的 few-shot:它們自己檢查不過的話,模型照抄也一定不過。"""
    assert spec_struct.validate(copy.deepcopy(ir), spec) == []


def test_不是物件或缺欄位時說出缺什麼():
    assert spec_struct.validate([], R140_SPEC) == ["不是 JSON 物件"]
    j = _r140()
    del j["branches"], j["window"]
    assert set(spec_struct.validate(j, R140_SPEC)) == {"缺少 window", "缺少 branches"}


@pytest.mark.parametrize("change,needle", [
    (lambda j: j.update(table="other"), "要是 ddl 的第一張表"),
    (lambda j: j.update(cols=list(reversed(j["cols"]))), "cols 跟資料表定義的欄位"),
    (lambda j: j.update(window={"kind": "halfopen", "col": "no_such"}), "window"),
    (lambda j: j["classes"]["cashin"].append(["no_such", "eq", "Y"]), "沒有的欄位 no_such"),
    (lambda j: j["classes"]["cashin"].append(["amount", "like", "x"]), "運算 like 不支援"),
    (lambda j: j["classes"]["cashin"].append(["op_code", "in", []]), "in 要給清單"),
    (lambda j: j["classes"]["cashin"].append(["amount", "gt", "很多"]), "gt 要給數字"),
    (lambda j: j["metrics"].update(bad=["sum", "no_class"]), "引用的類別不存在"),
    (lambda j: j["metrics"].update(r=["ratio", "total", "nope"]), "引用的指標不存在"),
    (lambda j: j["metrics"].update(eod=["last"]), "balance_col"),
    (lambda j: j["branches"].append({"id": "2", "conds": [["nope", "ge", 1]]}), "分支 2 的條件"),
    (lambda j: j["branches"].append({"id": "3", "conds": [["total", "between", 9, 1]]}), "上下限不對"),
    (lambda j: j.update(earlyjob={"table": "nope", "offset_days": -1}), "earlyjob"),
], ids=["主表", "欄位順序", "時間窗", "沒有的欄位", "運算", "空清單", "非數字", "類別引用",
        "指標引用", "last", "分支指標", "區間", "排除名單"])
def test_結構對不上資料表定義時說出哪裡不對(change, needle):
    j = _r140()
    change(j)
    problems = spec_struct.validate(j, R140_SPEC)
    assert any(needle in p for p in problems), problems


def test_門檻數字不在規格原文時抓得到_抄錯數字():
    j = _r140()
    j["branches"][0]["conds"][0] = ["total", "ge", 500001]
    assert spec_struct.validate(j, R140_SPEC) == ["條件裡的數字 500001 在規格原文找不到"]


def test_代碼不在規格原文時抓得到_多抽或抄錯代碼():
    j = _r140()
    j["classes"]["cashin"][0] = ["op_code", "in", ["OP01", "OP02", "OP99"]]
    assert spec_struct.validate(j, R140_SPEC) == ["條件裡的值 'OP99' 在規格原文找不到"]


@pytest.mark.parametrize("value,text,found", [
    ("500000", "達 500,000 元", True),
    ("0.6", "比例 0.60 以上", True),
    ("0.60", "比例 0.6 以上", True),
    ("1000", "超過 10,000 元", False),
    ("50000", "500,000", False),
])
def test_規格原文的數字比對(value, text, found):
    assert spec_struct._number_in_text(Decimal(value), text) is found


# ─────────────────── 2. 評估器:預期值由程式照結構算 ───────────────────

R140 = spec_struct.norm_ir(copy.deepcopy(EXAMPLE_R140))
T0 = dt.datetime(2026, 6, 1, 10, 0, 0)


def _row(amount, *, acct=1, t=T0, op="OP01", cash="Y", rev=None, ch=None):
    return {"account_id": acct, "tx_time": t, "op_code": op, "amount": Decimal(str(amount)),
            "cash_flag": cash, "rev_flag": rev, "channel_name": ch}


def _hit(rows, ir=R140):
    return spec_struct.evaluate(ir, {"rows": rows, "ej": []})[0]


@pytest.mark.parametrize("amounts,hit", [
    ([250000, 250000], True),               # 恰 500,000 → 達(含)以上
    ([250000, 249999.99], False),           # 差一分
    ([499000, 1000], False),                # 恰 1,000 不列計(> 1000)
    ([499000, 1000.01], True),
], ids=["恰門檻", "差一分", "恰1000不列計", "1000.01列計"])
def test_門檻與排除的邊界(amounts, hit):
    assert _hit([_row(a) for a in amounts]) is hit


@pytest.mark.parametrize("kw,counted", [
    ({"rev": None}, True), ({"rev": "N"}, True), ({"rev": "Y"}, False),
    ({"ch": None}, True), ({"ch": "ATM"}, True), ({"ch": "PROMO"}, False),
    ({"cash": "N"}, False), ({"op": "OP21"}, False),
], ids=["rev NULL 列計", "rev N", "rev Y 排除", "通路 NULL 列計", "ATM", "PROMO 排除",
        "非現金", "出帳代碼"])
def test_NULL語意與排除條件(kw, counted):
    assert _hit([_row(499999), _row(1001, **kw)]) is counted


@pytest.mark.parametrize("t,counted", [
    (dt.datetime(2026, 6, 1, 0, 0, 0), True),        # 窗起點(含)
    (dt.datetime(2026, 6, 1, 23, 59, 59), True),
    (dt.datetime(2026, 6, 2, 0, 0, 0), False),       # 窗終點(不含)
    (dt.datetime(2026, 5, 31, 23, 59, 59), False),
], ids=["起點含", "當天最後一秒", "終點不含", "前一天"])
def test_時間窗是半開區間(t, counted):
    assert _hit([_row(499999), _row(1001, t=t)]) is counted


def test_不同帳號各自彙總():
    assert _hit([_row(250000, acct=1), _row(250000, acct=2)]) is False


RM1 = spec_struct.norm_ir(copy.deepcopy(EXAMPLE_RM1))


@functools.lru_cache(maxsize=None)
def _rm1_cached():
    return spec_struct.build_plan(copy.deepcopy(RM1), RM1_SPEC)


def _rm1_plan():
    """RETAIL 的計畫要產生好幾秒,只產生一次(每次給一份複本)。"""
    return copy.deepcopy(_rm1_cached())


def test_比例的分母為0時是0():
    m = spec_struct.metrics(RM1, [{"table_date": spec_struct.DAY, "posted_date": spec_struct.DAY,
                                    "txn_time": T0, "account_id": "A1", "op_code": "OP21",
                                    "direction_flag": "1", "amount": Decimal("5000"),
                                    "balance_after": Decimal("10")}])
    assert m["inbound_amt"] == 0 and m["io_ratio"] == 0


def test_排除名單比對前一日():
    """RETAIL_M1_EVAL:前一日在排除名單上的帳號,命中也不通報;名單上是別天的不算。"""
    g, cases, _ = spec_struct.generate(RM1, spec_struct.seed_for(RM1_SPEC))
    hit = next(c for _, c in cases if spec_struct.evaluate(RM1, {**c, "ej": []})[0])
    acct = hit["rows"][0]["account_id"]
    prev = {"account_id": acct, "table_date": spec_struct.DAY - dt.timedelta(days=1)}
    other = {"account_id": acct, "table_date": spec_struct.DAY - dt.timedelta(days=2)}
    assert spec_struct.evaluate(RM1, {**hit, "ej": [prev]})[0] is False
    assert spec_struct.evaluate(RM1, {**hit, "ej": [other]})[0] is True


# ─────────────────── 3. 產生器與測資計畫 ───────────────────

@pytest.mark.parametrize("ir,spec", [(EXAMPLE_R140, R140_SPEC), (EXAMPLE_RM1, RM1_SPEC)],
                         ids=["R-140", "RETAIL_M1_EVAL"])
def test_測資計畫的形狀(ir, spec):
    plan, gaps = spec_struct.build_plan(spec_struct.norm_ir(copy.deepcopy(ir)), spec)
    assert plan["generation"] == spec_struct.GENERATION_STRUCTURE
    assert plan["schema_ddl"] == ir["ddl"] and plan["structure"]
    assert {c["direction"] for c in plan["cases"]} == {"true", "false"}, "兩個方向都要有"
    assert all(c["expect_flagged"] == (c["direction"] == "true") for c in plan["cases"])
    assert [c["id"] for c in plan["conditions"]] == [f"B{b['id']}" for b in ir["branches"]]
    assert all(g.startswith("程式產生找不到能讓結果翻轉的案例") for g in gaps) and plan["structure_gaps"] == gaps


@pytest.mark.parametrize("ir,spec", [(EXAMPLE_R140, R140_SPEC), (EXAMPLE_RM1, RM1_SPEC)],
                         ids=["R-140", "RETAIL_M1_EVAL"])
def test_產生的資料灌得進資料表定義(ir, spec):
    plan, _ = spec_struct.build_plan(spec_struct.norm_ir(copy.deepcopy(ir)), spec)
    cols = spec_exec._ddl_columns(plan["schema_ddl"])
    bad = [(c["case_id"], spec_exec._rows_fit_ddl(c["rows"], cols)) for c in plan["cases"]
           if spec_exec._rows_fit_ddl(c["rows"], cols)]
    assert bad == []


def test_同一份規格每次產生同一份測資_規格變了就不同():
    ir = lambda: spec_struct.norm_ir(copy.deepcopy(EXAMPLE_R140))   # noqa: E731
    a, _ = spec_struct.build_plan(ir(), R140_SPEC)
    b, _ = spec_struct.build_plan(ir(), R140_SPEC)
    assert json.dumps(a, ensure_ascii=False) == json.dumps(b, ensure_ascii=False)
    assert spec_struct.seed_for(R140_SPEC) != spec_struct.seed_for(R140_SPEC + " ")


def test_預期值是照結構算的_不是產生器自己說的():
    """每個案例的 expect_flagged 都要等於評估器的結果(build_plan 不另外記一份)。"""
    g, cases, _ = spec_struct.generate(R140, spec_struct.seed_for(R140_SPEC))
    plan, _ = spec_struct.build_plan(spec_struct.norm_ir(copy.deepcopy(EXAMPLE_R140)), R140_SPEC)
    assert [c["expect_flagged"] for c in plan["cases"]] == \
        [spec_struct.evaluate(R140, c)[0] for _, c in cases]


def test_每一支分支都有命中的案例():
    plan, _ = _rm1_plan()
    hit_labels = " ".join(c["note"] for c in plan["cases"] if c["expect_flagged"])
    assert plan["cases"] and all(c["expect_flagged"] in (True, False) for c in plan["cases"])
    assert sum(c["expect_flagged"] for c in plan["cases"]) >= len(RM1["branches"]), hit_labels


# ─────────────────── 4. 接線:generate_cases 先走結構路徑 ───────────────────

class _Profile:
    model = "x"
    max_output_tokens = 1000
    num_ctx = 32768
    temperature = 0.0
    seed = None
    reasoning_effort = None


class _Cfg:
    endpoint = "http://x/v1"
    api_key = "k"

    def role_profile(self, _role):
        return _Profile()

    def profile(self, _name=None):
        return _Profile()


def _model(replies, *, finish="stop", boom=None, read="complete"):
    """假的 run_agent:依序回 replies;第一次呼叫丟 boom(有給的話)。記下每次的 system。"""
    calls = []

    async def run(cfg, profile, system, user, hub=None, meta=None, **kw):
        calls.append(system)
        if boom is not None and len(calls) == 1:
            raise boom
        if meta is not None and finish:
            meta["finish_reason"] = finish
            meta["input_completeness"] = read
        reply = replies[min(len(calls) - 1, len(replies) - 1)]
        return reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)
    run.calls = calls
    return run


# 模型產生(模型逐筆寫測資)第一次就給一份合法、兩向都有的計畫
_MODEL_PLAN = {"schema_ddl": ["CREATE TABLE t (id INT)"],
               "conditions": [{"id": "C1", "desc": "x"}],
               "cases": [{"case_id": "C1-T", "condition_id": "C1", "direction": "true",
                          "expect_flagged": True, "note": "", "rows": [["t", 1]]},
                         {"case_id": "C1-F", "condition_id": "C1", "direction": "false",
                          "expect_flagged": False, "note": "", "rows": [["t", 2]]}]}


def _gen(monkeypatch, run, spec=R140_SPEC, **kw):
    monkeypatch.setattr(spec_exec, "run_agent", run)
    return asyncio.run(spec_exec.generate_cases(_Cfg(), "R-140", spec, **kw))


def test_結構放得進時只呼叫模型一次_用程式產生的測資(monkeypatch):
    run = _model([EXAMPLE_R140])
    plan, gaps, dropped = _gen(monkeypatch, run)
    assert run.calls == [spec_exec.STRUCTURE_SYSTEM]
    assert plan["generation"] == spec_struct.GENERATION_STRUCTURE and plan["cases"]
    assert "structure_skipped" not in plan and dropped == []


@pytest.mark.parametrize("reply,needle", [
    ({**EXAMPLE_R140, "supported": False, "unsupported_reasons": ["要 join 帳戶主檔"]},
     "規格有條件格式表達不了的寫法:要 join 帳戶主檔"),
    ({**EXAMPLE_R140, "table": "nope"}, "模型整理出的條件跟規格或資料表對不上"),
    ("這不是 JSON", "模型整理出的條件格式不對"),
], ids=["放不進", "結構不能用", "不是JSON"])
def test_結構路徑走不通時改用模型產生並寫明原因(monkeypatch, reply, needle):
    run = _model([reply, _MODEL_PLAN])
    plan, _, _ = _gen(monkeypatch, run)
    assert len(run.calls) == 2 and run.calls[0] == spec_exec.STRUCTURE_SYSTEM
    assert plan.get("generation") != spec_struct.GENERATION_STRUCTURE and plan["cases"]
    assert needle in plan["structure_skipped"], plan["structure_skipped"]


def test_抽結構的輸出不完整時退回(monkeypatch):
    run = _model([EXAMPLE_R140, _MODEL_PLAN], finish=None)
    plan, _, _ = _gen(monkeypatch, run)
    assert "無法確認輸出完整" in plan["structure_skipped"]


@pytest.mark.parametrize("read", ["truncated", "unknown"])
def test_抽結構的輸入沒讀完_不退回不重試_記成測資生成沒跑完(monkeypatch, read):
    """只照讀到的那部分規格整理出來的條件不能用;再送一次也一樣讀不完。"""
    run = _model([EXAMPLE_R140, _MODEL_PLAN], read=read)
    plan, _, _ = _gen(monkeypatch, run)
    assert run.calls == [spec_exec.STRUCTURE_SYSTEM]
    assert plan["cases"] == [] and plan["input_incomplete"] == f"input_{read}"
    monkeypatch.setattr(spec_exec, "run_agent", _model([EXAMPLE_R140, _MODEL_PLAN], read=read))
    mr = {"files": [{"path": "sql/r140.sql", "full_content": "SELECT 1"}]}
    r = asyncio.run(spec_exec.run_spec_exec(_Cfg(), None, mr, "R-140", R140_SPEC))
    [f] = [f for f in r["findings"] if f.get("stage")]
    assert f["stage"] == spec_exec.STAGE_GENERATE_NAME and "輸入沒有讀完" in f["title"]
    assert r["passed"] is False and r["structure_skipped"]


def test_抽結構的輸出被截斷時改用模型產生(monkeypatch):
    calls = []

    async def run(cfg, profile, system, user, hub=None, meta=None, **kw):
        calls.append(system)
        meta.update(finish_reason="length" if len(calls) == 1 else "stop",
                    input_completeness="complete")
        return json.dumps(EXAMPLE_R140 if len(calls) == 1 else _MODEL_PLAN, ensure_ascii=False)
    plan, _, _ = _gen(monkeypatch, run)
    assert len(calls) == 2 and "generation" not in plan and "切斷" in plan["structure_skipped"]


def test_模型整理規格時呼叫失敗時退回_原因只寫類型(monkeypatch):
    run = _model([_MODEL_PLAN], boom=RuntimeError("http://10.0.0.1:11434 秘密"))
    plan, _, _ = _gen(monkeypatch, run)
    assert plan["structure_skipped"].startswith("模型整理規格時呼叫失敗")
    assert "10.0.0.1" not in plan["structure_skipped"]


def test_抽結構時剩的時間不夠_不改用模型產生_記成沒跑完(monkeypatch):
    """沒有送出的請求,退回去也一樣送不出去,只會再撞一次。"""
    from orchestrator import agent
    run = _model([_MODEL_PLAN], boom=agent.LlmNoTimeLeft("x"))
    plan, gaps, _ = _gen(monkeypatch, run)
    assert run.calls == [spec_exec.STRUCTURE_SYSTEM], "時間不夠就不再呼叫模型"
    assert plan["timed_out"] is True and plan["cases"] == []
    assert plan["structure_skipped"].startswith("模型整理規格時呼叫失敗")


def test_抽結構的請求逾時但時間還夠_照樣改用模型產生(monkeypatch):
    import httpx
    import openai
    run = _model([_MODEL_PLAN], boom=openai.APITimeoutError(request=httpx.Request("POST", "http://x")))
    plan, _, _ = _gen(monkeypatch, run)
    assert len(run.calls) == 2 and plan["cases"] and "timed_out" not in plan


def test_產生器出錯時退回_不讓執行驗證中斷(monkeypatch):
    def boom(*a, **kw):
        raise ZeroDivisionError("x")
    monkeypatch.setattr(spec_struct, "build_plan", boom)
    run = _model([EXAMPLE_R140, _MODEL_PLAN])
    plan, _, _ = _gen(monkeypatch, run)
    assert plan["structure_skipped"] == "程式產生測資時出錯(ZeroDivisionError)"


def test_接著上次的缺口補時不走結構路徑(monkeypatch):
    run = _model([_MODEL_PLAN])
    plan, _, _ = _gen(monkeypatch, run, seed_plan=copy.deepcopy(_MODEL_PLAN))
    assert spec_exec.STRUCTURE_SYSTEM not in run.calls and "structure_skipped" not in plan


def test_抽結構的prompt帶兩份範例與要轉換的規格():
    p = spec_struct.build_prompt("要轉換的規格內容", {"R-140": "範例一規格", "RETAIL_M1_EVAL": "範例二規格"})
    assert p.index("範例一規格") < p.index("範例二規格") < p.index("要轉換的規格內容")
    assert '"name": "R-140"' in p and '"name": "RETAIL_M1_EVAL"' in p


# ─────────────────── 5. 結構路徑的案例不做標籤檢查 ───────────────────

def test_結構路徑的案例不做標籤檢查_不會全部變成待驗證(monkeypatch):
    """預期值由程式照結構算,沒有判斷式可比;做標籤檢查的話每個案例都是「標籤沒有驗到」。"""
    import sys
    import types

    class Cur:
        description = [("col",)]

        def execute(self, sql, params=None):
            self.description = [("col",)] if sql.lstrip().upper().startswith("SELECT") else None

        def fetchone(self):
            return ("16.0.1000.6", "Developer Edition")

        def fetchall(self):
            return []

        def close(self):
            pass

    class Con:
        def __init__(self, **kw):
            pass

        def cursor(self):
            return Cur()

        def rollback(self):
            pass

        def close(self):
            pass

    fake = types.ModuleType("pymssql")
    fake.connect = lambda **kw: Con(**kw)
    monkeypatch.setitem(sys.modules, "pymssql", fake)
    monkeypatch.setattr(spec_exec, "_sandbox_params",
                        lambda: {"server": "x", "port": 1433, "user": "sa", "password": "pw"})
    monkeypatch.setattr(spec_exec, "_drop_stale_sandbox_dbs", lambda admin: None)
    plan, _ = spec_struct.build_plan(spec_struct.norm_ir(copy.deepcopy(EXAMPLE_R140)), R140_SPEC)
    plan["cases"] = plan["cases"][:4]
    out = spec_exec.execute_cases("SELECT account_id FROM txn_log", plan)
    assert not out.get("sandbox_error"), out.get("sandbox_error")
    assert out["case_results"] and spec_exec._unverified(out["case_results"]) == []
    assert all("label_ok" not in r for r in out["case_results"])


def test_下標籤結論那一步也不碰結構路徑的案例():
    """兩道防線各自守住:execute_cases 不算判斷式,_apply_label_checks 也不下結論(之後有人
    在別的地方補了真假向量,結構路徑的案例照樣不會被判成標籤不符)。"""
    plan, _ = spec_struct.build_plan(spec_struct.norm_ir(copy.deepcopy(EXAMPLE_R140)), R140_SPEC)
    c = plan["cases"][0]
    results = [{"case_id": c["case_id"], "condition_id": c["condition_id"],
                "direction": c["direction"], "ok": True}]
    spec_exec._apply_label_checks(plan, results, {c["case_id"]: {"B1": not c["expect_flagged"]}})
    assert "label_ok" not in results[0] and "label_mismatch" not in results[0]


# ─────────────────── 6. 報告:附上結構,不符時標出對應的結構條目(#56 第 5 項) ───────────────────

_STRUCT = ["類別 cashin:op_code in ['OP01'];amount gt 1000", "指標 total:sum cashin",
           "分支 1:total ≥ 500000", "時間窗:tx_time 半開區間 [@start_date, @end_date)"]


@pytest.mark.parametrize("note,want", [
    ("只違反 cashin.amount gt 1000 的一筆", ["類別 cashin:op_code in ['OP01'];amount gt 1000"]),
    ("total=499999.99@B1", ["指標 total:sum cashin", "分支 1:total ≥ 500000"]),
    ("時間窗終點(不算進去)", ["時間窗:tx_time 半開區間 [@start_date, @end_date)"]),
    ("free-r", []),
])
def test_案例標籤對到結構條目(note, want):
    assert spec_struct.related_lines(_STRUCT, note) == want


def _run_exec(monkeypatch, plan, mismatch_ids=(), gaps=()):
    async def gen(cfg, code, text, profile_name=None):
        return plan, list(gaps), []

    def execute(sql, plan_):
        results = [{"case_id": c["case_id"], "condition_id": c["condition_id"], "ok": True,
                    "expect_flagged": c["expect_flagged"], "actual_flagged": c["expect_flagged"]}
                   for c in plan_["cases"]]
        mm = []
        for r, c in zip(results, plan_["cases"]):
            if c["case_id"] in mismatch_ids:
                r["ok"], r["actual_flagged"] = False, not c["expect_flagged"]
                mm.append({**r, "direction": c["direction"], "note": c["note"], "rows": c["rows"]})
        return {"engine": "stub", "sandbox_error": None, "testdata_error": None, "sql_error": None,
                "case_results": results, "mismatches": mm}

    async def arbitrate(cfg, spec_text, sql, mm, profile_name=None):
        return {"who_is_wrong": "sql", "reason": "SQL 把含門檻寫成不含"}
    monkeypatch.setattr(spec_exec, "generate_cases", gen)
    monkeypatch.setattr(spec_exec, "execute_cases", execute)
    monkeypatch.setattr(spec_exec, "arbitrate", arbitrate)
    mr = {"files": [{"path": "sql/rules/r140.sql", "full_content": "SELECT 1",
                     "diff": "@@ -1 +1 @@\n+SELECT 1"}]}
    return asyncio.run(spec_exec.run_spec_exec(None, None, mr, "R-140", R140_SPEC))


def test_執行驗證的結果附上這次用的結構(monkeypatch):
    plan, _ = spec_struct.build_plan(spec_struct.norm_ir(copy.deepcopy(EXAMPLE_R140)), R140_SPEC)
    r = _run_exec(monkeypatch, plan)
    assert r["generation"] == spec_struct.GENERATION_STRUCTURE and r["structure"] == plan["structure"]


def test_改用模型產生時附上原因(monkeypatch):
    r = _run_exec(monkeypatch, {**_MODEL_PLAN, "structure_skipped": "規格有條件格式表達不了的寫法:要 join"})
    assert r["structure_skipped"] == "規格有條件格式表達不了的寫法:要 join" and "generation" not in r


def test_結構路徑不符時標出對應的結構條目(monkeypatch):
    plan, _ = spec_struct.build_plan(spec_struct.norm_ir(copy.deepcopy(EXAMPLE_R140)), R140_SPEC)
    edge = next(c for c in plan["cases"] if c["note"].startswith("total=500000"))
    r = _run_exec(monkeypatch, plan, mismatch_ids={edge["case_id"]})
    [f] = [f for f in r["findings"] if f["title"] == "執行驗證失敗:實作與規格行為不符"]
    assert "對應的條件:" in f["detail"] and "分支 1:total ≥ 500000" in f["detail"]


# ─────────────────── 7. 評測:凍結的結構測資讀得回來(#56 第 7 項) ───────────────────

def _struct_plan():
    return spec_struct.build_plan(spec_struct.norm_ir(copy.deepcopy(EXAMPLE_R140)), R140_SPEC)[0]


def test_形狀檢查留著結構路徑的案例與生成方式():
    """結構路徑的案例標籤是結構裡的元素,不是條件編號:照模型寫的案例那套檢查會整份被剔除,
    生成方式也被丟掉,讀回來就變成模型寫的、要做標籤檢查(每個案例都成了待驗證)。"""
    plan = _struct_plan()
    got, gaps, dropped = spec_exec._shape_check(copy.deepcopy(plan))
    assert len(got["cases"]) == len(plan["cases"]) and dropped == []
    assert gaps == plan["structure_gaps"] != [], "產生時的覆蓋缺口,凍結後讀回來不能不見"
    assert got["generation"] == spec_struct.GENERATION_STRUCTURE and got["structure"] == plan["structure"]


def test_結構路徑的案例灌不進資料表定義時照樣剔除():
    plan = _struct_plan()
    plan["cases"][0]["rows"] = [["txn_log", "不是數字", "2026-06-01 10:00:00", "OP01", "1", "Y", None, None]]
    plan["cases"][1] = {"case_id": "S001"}            # 形狀不對
    got, _, dropped = spec_exec._shape_check(plan)
    assert len(got["cases"]) == len(plan["cases"]) - 2 and len(dropped) == 2


import sys as _sys                                     # noqa: E402
_sys.path.insert(0, str(PKG_ROOT / "eval"))
import testdata_cache                                   # noqa: E402


def test_凍結的結構測資讀回來還是結構路徑(monkeypatch, tmp_path):
    monkeypatch.setattr(testdata_cache, "CACHE_DIR", tmp_path)
    plan = _struct_plan()
    testdata_cache.save("R-140", R140_SPEC, plan, [], profile="testgen", model="m", generation="structure")
    assert testdata_cache.load("R-140", R140_SPEC, model="m") == plan

    async def never(*a, **kw):
        raise AssertionError("有凍結檔就不該現場生成")

    class Cfg:
        def role_profile(self, _):
            return type("P", (), {"model": "m"})()

    got, gaps, _ = asyncio.run(testdata_cache.wrap(never)(Cfg(), "R-140", R140_SPEC))
    assert got["generation"] == spec_struct.GENERATION_STRUCTURE and len(got["cases"]) == len(plan["cases"])


def test_凍結檔的_prompt_雜湊照生成方式選(monkeypatch, tmp_path):
    """改了抽結構的 prompt,只有結構路徑的凍結檔對不上;改了 TESTGEN 的,只有模型寫的對不上。"""
    monkeypatch.setattr(testdata_cache, "CACHE_DIR", tmp_path)
    testdata_cache.save("R-140", R140_SPEC, _struct_plan(), [], profile="t", model="m", generation="structure")
    model_plan = {**_MODEL_PLAN}
    testdata_cache.save("R-999", "規格", model_plan, [], profile="t", model="m", generation="model_cases")
    monkeypatch.setattr(spec_struct, "SCHEMA_TEXT", spec_struct.SCHEMA_TEXT + "(改過)")
    assert testdata_cache.load("R-140", R140_SPEC, model="m") is None
    assert "測資生成 prompt" in testdata_cache.stale_reason("R-140", R140_SPEC, model="m")
    assert testdata_cache.load("R-999", "規格", model="m") == model_plan


import check_frozen_testdata                            # noqa: E402  (eval/,上面已加進 sys.path)


def test_評測腳本可以改用結構路徑的測資():
    """check_frozen_testdata --structure:不讀凍結檔,用手寫或模型抽的結構產生測資(沙盒驗證用)。"""
    plan, gaps, dropped = check_frozen_testdata.structure_plan("R-140", "手寫")
    assert plan["generation"] == spec_struct.GENERATION_STRUCTURE and len(plan["cases"]) > 0
    assert dropped == []


def test_評測腳本讀模型抽的結構_檢查不過時說原因(tmp_path, capsys):
    good = tmp_path / "raw.txt"
    good.write_text("```json\n" + json.dumps(EXAMPLE_R140, ensure_ascii=False) + "\n```", encoding="utf-8")
    assert check_frozen_testdata.structure_plan("R-140", str(good))[0]["cases"]
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({**EXAMPLE_R140, "table": "nope"}), encoding="utf-8")
    assert check_frozen_testdata.structure_plan("R-140", str(bad))[0] is None
    assert "結構檢查不過" in capsys.readouterr().out


# ─────────────────── 8. 條件真假的組合與比例分母為 0(#56 第 4 項) ───────────────────

@pytest.mark.parametrize("k", [3, 7, 10])
def test_兩兩組合蓋住任兩個條件的四種真假搭配(k):
    import random
    rows = spec_struct._pairwise(k, random.Random(1))
    for i in range(k):
        for j in range(i + 1, k):
            assert {(r[i], r[j]) for r in rows} == {(True, True), (True, False), (False, True), (False, False)}
    assert len(rows) < 2 ** k
    assert rows == spec_struct._pairwise(k, random.Random(1)), "同一個種子每次一樣"


def _combo(plan, branch):
    pre = f"組合 B{branch} "
    return {c["note"][len(pre):]: c for c in plan["cases"] if c["note"].startswith(pre)}


def _unrun(gaps):
    return [g for g in gaps if "條件組合沒有跑完" in g]


def test_門檻內跑完整組合_沒有缺口():
    """RETAIL 三支分支(7、7、6 個條件)都在門檻內,每一個組合都做得出來。「介於」不成立有兩側,
    只試一側的話會有一堆被說成做不出來(例如 TTTTTFT:比例低於 0.60 跟出帳、入帳矛盾,高於 1.20 可以)。"""
    plan, gaps = _rm1_plan()
    assert spec_struct.MAX_FULL_COMBINATIONS >= 1024, "單支 10 個條件要跑完整組合"
    assert [len(_combo(plan, b)) for b in (1, 2, 3)] == [127, 127, 63]
    assert "TTTTTFT" in _combo(plan, 1) and "TTTTTFT" in _combo(plan, 2)
    assert _unrun(gaps) == [] and not any("做不出來" in n for n in plan["combinations"])


def test_組合的案例真的是那組真假():
    g, cases, _ = spec_struct.generate(RM1, spec_struct.seed_for(RM1_SPEC))
    conds = RM1["branches"][0]["conds"]
    for label, c in cases:
        if label.startswith("組合 B1 "):
            m = spec_struct.metrics(RM1, [r for r in c["rows"] if spec_struct._in_window(RM1, r, {})])
            assert "".join("T" if spec_struct.cond_ok(m, x) else "F" for x in conds) == label[-7:]


def test_超過門檻改兩兩組合_沒跑的列進覆蓋缺口_執行驗證不算通過(monkeypatch):
    monkeypatch.setattr(spec_struct, "MAX_FULL_COMBINATIONS", 64)
    plan, gaps = spec_struct.build_plan(copy.deepcopy(RM1), RM1_SPEC)
    unrun = _unrun(gaps)
    assert [g[:4] for g in unrun] == ["分支 1", "分支 2"]
    assert all("全部 128 個組合" in g and "沒跑" in g for g in unrun)
    plan = {**plan, "cases": plan["cases"][:3]}
    r = _run_exec(monkeypatch, plan, gaps=unrun)
    assert r["passed"] is False and set(unrun) <= set(r["coverage_gaps"])
    ok = _run_exec(monkeypatch, plan)
    assert ok["passed"] is True, "對照:同樣的案例、沒有缺口時會通過"


def test_嘗試次數用完_還沒做的組合列進覆蓋缺口(monkeypatch):
    monkeypatch.setattr(spec_struct, "MAX_COMBINATION_TRIES", 0)
    _, gaps = spec_struct.build_plan(copy.deepcopy(RM1), RM1_SPEC)
    assert len(_unrun(gaps)) == 3


def _two_on_total(*conds):
    ir = copy.deepcopy(EXAMPLE_R140)
    ir["branches"] = [{"id": "1", "conds": [["total", *c] for c in conds]}]
    return spec_struct.norm_ir(ir)


def _total(case, ir):
    rows = [r for r in case["rows"] if spec_struct._in_window(ir, r, {})]
    return spec_struct.metrics(ir, rows)["total"]


def test_同一個指標的兩個條件取交集_矛盾的說是哪一個組合():
    """後一個條件蓋掉前一個的話,不可能的「兩個都不成立」會做出一個其實是「成立、不成立」的案例。"""
    ir = _two_on_total(("ge", 500000), ("le", 900000))
    g, cases, missed = spec_struct.generate(ir, 1)
    by = dict(cases)
    assert "組合 B1 FF" not in by
    assert any("條件互相矛盾、做不出來 1 個:FF" in n for n in g.notes) and g.unrun == []
    assert _total(by["組合 B1 TF"], ir) > 900000 and _total(by["組合 B1 FT"], ir) < 500000
    assert 500000 <= _total(by["B1-base"], ir) <= 900000


def test_沒有上限的範圍取交集前不截斷():
    """>= 1000 先截成 [1000, 1500] 的話,跟「大於 900000」就沒有交集,被說成矛盾。"""
    ir = _two_on_total(("ge", 1000), ("le", 900000))
    g, cases, _ = spec_struct.generate(ir, 1)
    assert _total(dict(cases)["組合 B1 TF"], ir) > 900000


def test_比例與分子分母收窄_分母要很大才成立的組合做得出來():
    """分子 90000~110000、比例低於 0.40:分母要大於 222222,只在分母條件附近抽樣會抽不到。"""
    ir = copy.deepcopy(EXAMPLE_RM1)
    ir["branches"] = [{"id": "1", "conds": [["outbound_amt", "between", 90000, 110000],
                                            ["inbound_amt", "le", 80000],
                                            ["io_ratio", "ge", "0.40"]]}]
    ir = spec_struct.norm_ir(ir)
    g, cases, _ = spec_struct.generate(ir, 1)
    by = dict(cases)
    assert "組合 B1 TFF" in by, g.notes
    # 分母 <= 80000 而且比例低於 0.40:只有分母是 0(比例算成 0)做得出來,隨機抽抽不到剛好 0
    m = spec_struct.metrics(ir, [r for r in by["組合 B1 TTF"]["rows"] if spec_struct._in_window(ir, r, {})])
    assert m["inbound_amt"] == 0 and m["io_ratio"] == 0
    assert not any("做不出來" in n for n in g.notes), g.notes


def test_比例與分子分母真的矛盾時說是條件互相矛盾():
    """分子 >= 90000、分母 1 ~ 80000,比例一定大於 1.1:低於 0.40 不可能。"""
    ir = copy.deepcopy(EXAMPLE_RM1)
    ir["branches"] = [{"id": "1", "conds": [["outbound_amt", "between", 90000, 110000],
                                            ["inbound_amt", "between", 1, 80000],
                                            ["io_ratio", "ge", "0.40"]]}]
    g, _, _ = spec_struct.generate(spec_struct.norm_ir(ir), 1)
    assert any("條件互相矛盾、做不出來 1 個:TTF" in n for n in g.notes), g.notes


def test_所有範圍都試過才說做不出來_列出是哪幾個組合(monkeypatch):
    tried = []

    def never(self, want, tries):
        tried.append(dict(want))
        return None, tries
    monkeypatch.setattr(spec_struct.Gen, "make_counted", never)
    ir = _two_on_total(("between", 500000, 900000), ("ge", 1000))
    g, _, _ = spec_struct.generate(ir, 1)
    assert any("所有範圍都試過、做不出來" in n and "FT" in n for n in g.notes), g.notes
    lows = [w["total"][0] for w in tried]
    assert any(x < 500000 for x in lows) and any(x > 900000 for x in lows), "不成立的兩側都要試"


def test_試過做不出來的組合列進覆蓋缺口_不算通過(monkeypatch):
    """沒做出來、又沒證明不可能,就是沒驗到。這份結構裡有 5 個組合亂數試不出來,實際上都做得出來。"""
    ir = copy.deepcopy(EXAMPLE_RM1)
    ir["branches"] = [{"id": "1", "conds": [
        ["kiosk_outbound_amt", "le", 5000], ["kiosk_outbound_cnt", "lt", 10],
        ["inbound_amt", "between", 5000, 100000], ["io_ratio", "gt", "1.20"],
        ["inbound_cnt", "le", 5], ["eod_balance", "between", 1000, 5000]]}]
    plan, gaps = spec_struct.build_plan(spec_struct.norm_ir(ir), RM1_SPEC)
    made = set(_combo(plan, 1))
    [gap] = [g for g in gaps if "試過做不出來" in g]
    names = gap.split(":")[1].split("、")
    assert gap.startswith("分支 1 ") and f"{len(names)} 個:" in gap and "TTTTFF" in names
    assert not made & set(names), "列成缺口的不能同時有案例"
    r = _run_exec(monkeypatch, {**plan, "cases": plan["cases"][:3]}, gaps=[gap])
    assert r["passed"] is False and gap in r["coverage_gaps"]


def test_試過做不出來的逐支列_互相矛盾的不算(monkeypatch):
    monkeypatch.setattr(spec_struct.Gen, "make_counted", lambda self, want, tries: (None, tries))
    ir = _two_on_total(("ge", 500000), ("le", 900000))
    g, _, _ = spec_struct.generate(ir, 1)
    [gap] = [x for x in g.unrun if "試過做不出來" in x]
    assert gap.endswith("2 個:TF、FT"), "FF 是互相矛盾,不列"


def test_要負數才成立的組合是沒跑_不說成矛盾():
    """產生器不產生負數;餘額實際上可以是負的,「餘額 >= 0 不成立」不是不可能。"""
    ir = copy.deepcopy(EXAMPLE_RM1)
    ir["branches"] = [{"id": "1", "conds": [["eod_balance", "ge", 0], ["inbound_cnt", "ge", 2]]}]
    plan, gaps = spec_struct.build_plan(spec_struct.norm_ir(ir), RM1_SPEC)
    assert "互相矛盾" not in plan["combinations"][0]
    assert len(_unrun(gaps)) == 1 and "沒跑 2 個" in gaps[-1], gaps


def test_零筆的總額就是0_不用碰運氣():
    """筆數限定 0 筆、總額沒限定時,總額要跟著是 0(隨機抽幾乎抽不到)。"""
    g = spec_struct.Gen(copy.deepcopy(RM1), 1)
    zero = (Decimal(0), Decimal(0))
    assert g.tighten({"inbound_cnt": zero})["inbound_amt"] == zero
    assert g.tighten({"inbound_cnt": zero, "inbound_amt": (Decimal(1), None)}) is None
    assert g.tighten({"inbound_cnt": (Decimal(90), None), "inbound_amt": (Decimal(0), Decimal(80000))}) is None


def test_最後一筆的指標叫什麼名字都做得出來():
    ir = json.loads(json.dumps(EXAMPLE_RM1).replace("eod_balance", "final_bal"))
    plan, _ = spec_struct.build_plan(spec_struct.norm_ir(ir), RM1_SPEC)
    assert len(_combo(plan, 3)) == 63


def test_單一條件的分支不另外做組合():
    plan, _ = spec_struct.build_plan(spec_struct.norm_ir(copy.deepcopy(EXAMPLE_R140)), R140_SPEC)
    assert plan["combinations"] == [] and not any(c["note"].startswith("組合") for c in plan["cases"])


def test_比例指標有分母為0的案例_預期值照規格算成0():
    g, cases, missed = spec_struct.generate(RM1, spec_struct.seed_for(RM1_SPEC))
    [(label, case)] = [(l, c) for l, c in cases if "分母" in l]
    rows = [r for r in case["rows"] if spec_struct._in_window(RM1, r, {})
            and r["account_id"] == case["subject"]]
    m = spec_struct.metrics(RM1, rows)
    assert m["inbound_amt"] == 0 and m["io_ratio"] == 0
    assert not any("分母" in x for x in missed)


def test_組合的取捨附進報告_形狀檢查也留著():
    plan, _ = _rm1_plan()
    assert spec_struct.plan_audit(plan)["combinations"] == plan["combinations"]
    assert spec_exec._shape_check(copy.deepcopy(plan))[0]["combinations"] == plan["combinations"]


def _amounts(plan, table="txn_log_net", col=7):
    return [Decimal(str(r[col])) for c in plan["cases"] for r in c["rows"] if r[0] == table]


@pytest.mark.parametrize("extra", [{"amount_decimals": 0}, {"amount_cast_int": True}, {"amount_col": "op_code"}])
def test_模型多給的欄位不收_金額照資料表定義帶小數(extra):
    """norm_ir 整份留著模型輸出的話,模型多給一個欄位就能把金額全部變成整數,結構檢查照樣通過。"""
    ir = {**copy.deepcopy(EXAMPLE_RM1), **extra}
    assert spec_struct.validate(copy.deepcopy(ir), RM1_SPEC) == []
    plan, _ = spec_struct.build_plan(spec_struct.norm_ir(ir), RM1_SPEC)
    want, _ = _rm1_plan()
    assert plan == want
    amounts = _amounts(plan)
    assert sum(a != int(a) for a in amounts) > len(amounts) / 2


def test_收的欄位跟_SCHEMA_TEXT_一致():
    import re
    named = {w for line in re.findall(r"^- ([^:]+):|;(cols):", spec_struct.SCHEMA_TEXT, re.M)
             for w in re.findall(r"[a-z_]+", " ".join(line))}
    named |= {"cols"}
    assert named == set(spec_struct.IR_FIELDS)


@pytest.mark.parametrize("typ,want", [
    ("DECIMAL(14,2)", 2), ("NUMERIC(18, 3)", 3), ("decimal(10)", 0), ("DECIMAL", 0), ("BIGINT", 0),
    ("INT", 0), ("MONEY", 4), ("DECIMAL(14,2) NOT NULL", 2), ("FLOAT", 2)])
def test_金額的小數位數照欄位型別(typ, want):
    assert spec_struct._decimals(typ) == want


def test_欄位是整數就產生整數():
    ir = copy.deepcopy(EXAMPLE_R140)
    ir["ddl"] = [ir["ddl"][0].replace("amount DECIMAL(14,2)", "amount BIGINT")]
    plan, _ = spec_struct.build_plan(spec_struct.norm_ir(ir), R140_SPEC)
    amounts = _amounts(plan, "txn_log", 4)
    assert amounts and all(a == int(a) for a in amounts)
    assert any(c["note"] == "total=499999@B1" for c in plan["cases"])
