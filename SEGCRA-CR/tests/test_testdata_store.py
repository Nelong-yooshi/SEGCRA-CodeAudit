"""測資存起來重用(testdata_store):什麼變了要重生、什麼不能存、只生一次、撞到時間上限、作廢。"""
import asyncio
import copy
import json
import os
import stat
import subprocess
import sys
import threading
import time

import pytest

from orchestrator import pipeline, spec_exec, spec_struct, testdata_store as ts
from orchestrator.agent import LlmNoTimeLeft
from orchestrator.config import load_config

R140 = (spec_exec.PKG_ROOT / "specs" / "R-140.md").read_text(encoding="utf-8")
STRUCT = spec_struct.EXAMPLE_R140
UNSUPPORTED = {"supported": False, "unsupported_reasons": ["要 join"]}
DDL = "CREATE TABLE txn_log (account_id VARCHAR(10))"


def model_plan(n=1, conds=("C1",), both=True):
    return {"schema_ddl": [DDL], "conditions": [{"id": c, "desc": c} for c in conds],
            "cases": [{"case_id": f"{c}-{d}", "condition_id": c, "direction": d,
                       "expect_flagged": d == "true", "rows": [["txn_log", "A"]], "note": "n"}
                      for c in conds[:n] for d in (("true", "false") if both else ("true",))]}


class Llm:
    """假模型:照 system prompt 分辨哪一種呼叫,記下次數。回覆可以是值、例外或函式。"""

    def __init__(self, structure=UNSUPPORTED, cases=None):
        self.structure = structure
        self.cases = model_plan() if cases is None else cases
        self.calls = []

    async def __call__(self, cfg, profile, system, user, hub=None, use_tools=True, verbose=True, meta=None):
        kind = "structure" if system == spec_exec.STRUCTURE_SYSTEM else "cases"
        self.calls.append(kind)
        reply = getattr(self, kind)
        if callable(reply):
            reply = reply(sum(c == kind for c in self.calls))
        if asyncio.iscoroutine(reply):
            reply = await reply
        if isinstance(reply, BaseException):
            raise reply
        return json.dumps(reply, ensure_ascii=False)


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("TESTDATA_REUSE", "on")
    monkeypatch.setenv("TESTDATA_STORE", str(tmp_path / "store"))
    monkeypatch.setattr(spec_exec, "call_incomplete", lambda meta, profile: None)
    monkeypatch.setattr(ts, "_POLL", 0.02)

    class E:
        cfg = load_config()
        root = tmp_path / "store"

        def llm(self, **kw):
            m = Llm(**kw)
            monkeypatch.setattr(spec_exec, "run_agent", m)
            return m

        def get(self, text=R140, code="R-140", stop=None, cfg=None):
            return asyncio.run(ts.obtain(cfg or self.cfg, code, text,
                                         None if stop is None else time.monotonic() + stop))

        def req(self, text=R140, code="R-140"):
            return ts.make_request(self.cfg, code, text)

        def blocks(self):
            return [p for p in self.root.glob("*/*.json") if p.name.count(".") == 1]

        def read(self):
            [p] = self.blocks()
            return json.loads(p.read_text(encoding="utf-8"))

        def wait_jobs(self):
            for _ in range(500):
                with ts._jobs_lock:
                    if not ts._jobs:
                        return
                time.sleep(0.02)
            raise AssertionError("背景生成沒有結束")
    yield E()
    E().wait_jobs()


# ─────────────────── 重用 ───────────────────

def test_程式產生_第二次不問模型_測資一樣(env):
    m = env.llm(structure=STRUCT)
    a, b = env.get(), env.get()
    assert m.calls == ["structure"]
    assert a.plan["cases"] == b.plan["cases"] and a.gaps == b.gaps != []
    assert a.info["reused"] is False and b.info["reused"] is True
    block = env.read()
    assert "plan" not in block and block["ir"]["table"] == STRUCT["table"], "程式產生只存條件"
    assert block["status"] == "complete" and block["generation"] == "structure"


def test_模型產生_存整份與原因_讀回來缺口還在(env):
    plan = model_plan(conds=("C1", "C2"))            # C2 沒有案例 → 有缺口
    m = env.llm(cases=lambda n: plan)
    a = env.get()
    n = len(m.calls)
    b = env.get()
    assert len(m.calls) == n and b.plan["cases"] == a.plan["cases"]
    assert a.gaps and set(a.gaps) <= set(b.gaps)
    block = env.read()
    assert block["generation"] == "model_cases" and "要 join" in block["structure_skipped"]
    assert b.plan["structure_skipped"] == block["structure_skipped"]
    assert block["gap_count"] == len(a.gaps) and block["cases"] == len(a.plan["cases"])
    assert set(block["items"]) == set(ts.ITEMS) and block["by"] == ts.BY_REVIEW
    assert block["created_at"] and block["seconds"] >= 0


def test_存的缺口讀回來不能不見_就算重算不出來(env):
    env.llm(cases=lambda n: model_plan(conds=("C1", "C2")))
    env.get()
    [p] = env.blocks()
    b = json.loads(p.read_text())
    b["coverage_gaps"] = ["只有生成時才知道的缺口"]
    b["digest"] = ts._digest(b)
    p.write_text(json.dumps(b))
    assert "只有生成時才知道的缺口" in env.get().gaps


def test_關掉時每次都重生_不讀也不寫(env, monkeypatch):
    m = env.llm(structure=STRUCT)
    mr = {"files": [{"path": "a.sql", "full_content": "SELECT 1"}]}
    monkeypatch.setattr(spec_exec, "execute_cases", _all_ok)
    for value, calls in (("off", 2), ("on", 1)):
        monkeypatch.setenv("TESTDATA_REUSE", value)
        m.calls.clear()
        for _ in range(2):
            asyncio.run(spec_exec.run_spec_exec(env.cfg, None, mr, "R-140", R140))
        assert len(m.calls) == calls
        assert bool(env.blocks()) is (value == "on")


def _all_ok(sql, plan, deadline=None, partial=None):
    return {"case_results": [{"case_id": c["case_id"], "condition_id": c["condition_id"],
                              "direction": c["direction"], "note": "", "expect_flagged": c["expect_flagged"],
                              "actual_flagged": c["expect_flagged"], "actual_rows": [], "ok": True}
                             for c in plan["cases"]],
            "mismatches": [], "sql_error": None, "testdata_error": None, "sandbox_error": None,
            "table_error": None, "engine": "stub", "timed_out": False}


def test_只改SQL不重生(env, monkeypatch):
    m = env.llm(structure=STRUCT)
    monkeypatch.setattr(spec_exec, "execute_cases", _all_ok)
    for sql in ("SELECT 1", "SELECT 2 FROM x"):
        r = asyncio.run(spec_exec.run_spec_exec(
            env.cfg, None, {"files": [{"path": "a.sql", "full_content": sql}]}, "R-140", R140))
    assert m.calls == ["structure"] and r["testdata"]["reused"] is True


# ─────────────────── 什麼變了要重生 ───────────────────

def _changed(env, req_before, req_after):
    """兩種生成方式各自有哪幾項不同。"""
    return {g: {k for k in ts.ITEMS if req_before.items[g][k] != req_after.items[g][k]}
            for g in (ts.STRUCTURE, ts.MODEL)}


@pytest.mark.parametrize("old,new", [
    ("amount", "amount "), ("CREATE TABLE", "create table")])
def test_規格或表定義的內容變了_key就不同(env, old, new):
    assert env.req().key("structure") != env.req(R140.replace(old, new, 1)).key("structure")


@pytest.mark.parametrize("change", [
    lambda d: d.replace("(", "(extra_col INT, ", 1),                       # 多一個欄位
    lambda d: d.replace("account_id VARCHAR(10), ", ""),                   # 少一個欄位
    lambda d: d.replace("VARCHAR(10)", "VARCHAR(11)"),                     # 改長度
    lambda d: d.replace("b INT", "b BIGINT"),                              # 改型別
    lambda d: d.replace("b INT", "b INT NOT NULL")])                       # 改可不可以 NULL
def test_表定義的每一種變動_只有表定義那一項不同(env, change):
    ddl = "CREATE TABLE t (account_id VARCHAR(10), b INT);"
    text = "# 規格\n```sql\n{}\n```\n門檻 500"
    a, b = env.req(text.format(ddl)), env.req(text.format(change(ddl)))
    assert change(ddl) != ddl
    assert _changed(env, a, b) == {g: {"表定義"} for g in (ts.STRUCTURE, ts.MODEL)}


def test_門檻改了只有規格那一項不同(env):
    text = "# 規格\n```sql\nCREATE TABLE t (a INT);\n```\n門檻 500"
    assert _changed(env, env.req(text), env.req(text.replace("500", "501"))) == {
        g: {"規格"} for g in (ts.STRUCTURE, ts.MODEL)}


@pytest.mark.parametrize("name,only", [("STRUCTURE_SYSTEM", None), ("TESTGEN_SYSTEM", "model_cases")])
def test_prompt改了(env, monkeypatch, name, only):
    before = env.req()
    monkeypatch.setattr(spec_exec, name, getattr(spec_exec, name) + "多一句")
    got = _changed(env, before, env.req())
    assert "prompt" in got["model_cases"]
    assert ("prompt" in got["structure"]) is (only is None), "模型產生的 prompt 改了,程式產生的不用重生"


def test_prompt附的範例規格改了(env, monkeypatch):
    before = env.req()
    monkeypatch.setattr(ts, "_examples", lambda: {"R-140": "改過的範例", "RETAIL_M1_EVAL": "x"})
    assert all("prompt" in c for c in _changed(env, before, env.req()).values())


def test_模型改了(env):
    before = env.req()
    other = copy.deepcopy(env.cfg)
    for p in other.profiles.values():
        p["model"] = "別的模型"
    after = ts.make_request(other, "R-140", R140)
    assert _changed(env, before, after) == {g: {"模型"} for g in (ts.STRUCTURE, ts.MODEL)}


def test_設定檔寫的模型版本改了也重生(env):
    before = env.req()
    other = copy.deepcopy(env.cfg)
    for p in other.profiles.values():
        p["model_version"] = "2"
    assert _changed(env, before, ts.make_request(other, "R-140", R140)) == {
        g: {"模型"} for g in (ts.STRUCTURE, ts.MODEL)}


def test_生成程式改了(env, monkeypatch):
    before = env.req()
    monkeypatch.setattr(spec_exec, "_FILL_ROUNDS", 1)
    got = _changed(env, before, env.req())
    assert got == {"structure": set(), "model_cases": {"生成程式"}}


@pytest.mark.parametrize("module,name", [(spec_exec, "_rows_fit_ddl"), (spec_exec, "_shape_check")])
def test_形狀檢查改了_模型產生要重生(env, monkeypatch, module, name):
    before = env.req()
    real = getattr(module, name)

    def changed(*a, **k):
        return real(*a, **k)
    changed.__module__ = module.__name__
    monkeypatch.setattr(module, name, changed)
    assert "生成程式" in _changed(env, before, env.req())["model_cases"]


def test_整理條件的檢查改了_兩種都要重生(env, monkeypatch):
    before = env.req()

    def validate(ir, text):
        return []
    validate.__module__ = spec_struct.__name__
    monkeypatch.setattr(spec_struct, "validate", validate)
    assert all("生成程式" in c for c in _changed(env, before, env.req()).values())


def test_時間窗改了_模型產生要重生(env, monkeypatch):
    before = env.req()
    monkeypatch.setattr(spec_exec, "WIN_START", "2027-01-01")
    got = _changed(env, before, env.req())["model_cases"]
    assert got & {"生成程式", "prompt"}


def test_產生器的設定改了_不問模型_測資跟著變(env, monkeypatch):
    """R-140 只有一支單條件的分支,沒有組合;換成時間窗外的案例數會變的設定:種子。"""
    m = env.llm(structure=STRUCT)
    a = env.get()
    monkeypatch.setattr(spec_struct, "seed_for", lambda text: 7)
    b = env.get()
    assert m.calls == ["structure"] and b.info["reused"] is True
    assert [c["rows"] for c in a.plan["cases"]] != [c["rows"] for c in b.plan["cases"]]


def test_跟生成無關的程式改了_不用重生(env, monkeypatch):
    before = env.req()
    monkeypatch.setattr(spec_exec, "MAX_ARBITRATIONS", 99)
    monkeypatch.setattr(spec_exec, "ARBITER_SYSTEM", "x")
    assert env.req().items == before.items


def test_只重生改到的那一份(env):
    m = env.llm(structure=STRUCT)
    env.get(code="A")
    env.get(code="B")
    m.calls.clear()
    env.get(code="A", text=R140 + "\n改了")
    env.get(code="B")
    assert m.calls == ["structure"]


def test_同一份規格的兩個版本不會互相清掉(env):
    m = env.llm(structure=STRUCT)
    for _ in range(2):
        env.get()
        env.get(text=R140 + "\n另一版")
    assert len(m.calls) == 2 and len(env.blocks()) == 2


def test_對不上時說得出是哪一項變了(env):
    env.llm(structure=STRUCT)
    env.get()
    assert ts.Store().changed_items(env.req(R140 + "\n改了")) == ["規格"]
    assert ts.Store().changed_items(env.req()) == []


# ─────────────────── 不能存的 ───────────────────

class Boom(Exception):
    pass


@pytest.mark.parametrize("cases", [
    lambda n: Boom("x"),                                                   # 每次都失敗
    lambda n: model_plan(1, ("C1", "C2")) if n == 1 else Boom("x"),        # 生了一部分之後失敗
    lambda n: {"不是": "計畫"}], ids=["每次失敗", "生一半失敗", "內容不能用"])
def test_被錯誤切斷的不存_下次重生_記在失敗紀錄(env, cases):
    m = env.llm(cases=cases)
    env.get()
    assert env.blocks() == []
    fail = ts.Store().failure(env.req())
    assert fail["reason"] and fail["at"] and fail["by"] == ts.BY_REVIEW
    n = len(m.calls)
    env.get()
    assert len(m.calls) > n, "下次要重生"


def test_失敗之後成功_失敗紀錄拿掉(env):
    env.llm(cases=lambda n: Boom("x"))
    env.get()
    env.llm(structure=STRUCT)
    env.get()
    assert ts.Store().failure(env.req()) is None and len(env.blocks()) == 1


def test_整理規格那次呼叫失敗_模型產生的結果不存(env):
    """不是規格的問題,存下來就永遠是模型產生。"""
    env.llm(structure=lambda n: Boom("x"))
    assert env.get().plan["cases"] and env.blocks() == []


@pytest.mark.parametrize("why", ["output_truncated", "input"])
def test_輸出被截斷或輸入沒讀完的不存(env, monkeypatch, why):
    kind = (spec_exec.CALL_OUTPUT_TRUNCATED if why == "output_truncated"
            else sorted(spec_exec.CALL_INPUT_KINDS)[0])
    monkeypatch.setattr(spec_exec, "call_incomplete", lambda meta, profile: kind)
    env.llm()
    env.get()
    assert env.blocks() == []


def test_靠修補救回來的不存(env, monkeypatch):
    real = spec_exec.extract_json

    def repaired(raw, meta=None):
        if meta is not None:
            meta["repaired"] = True
        return real(raw)
    monkeypatch.setattr(spec_exec, "extract_json", repaired)
    env.llm()
    assert env.get().plan["cases"] and env.blocks() == []


def test_生成時丟出例外_沒有區塊(env, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("內部細節")
    monkeypatch.setattr(spec_exec, "generate_cases", boom)
    got = env.get()
    assert got.plan["cases"] == [] and env.blocks() == []
    assert "內部細節" not in json.dumps([got.gaps, ts.Store().failure(env.req())], ensure_ascii=False)


# ─────────────────── 讀寫 ───────────────────

def _corrupt(text):
    return [text[: len(text) // 2], "", "[]", "{}", "不是 JSON",
            json.dumps({**json.loads(text), "status": None}),
            json.dumps({k: v for k, v in json.loads(text).items() if k != "status"}),
            json.dumps({**json.loads(text), "coverage_gaps": []}),          # 內容被改,雜湊對不上
            json.dumps({**json.loads(text), "version": 0})]


@pytest.mark.parametrize("k", range(9))
def test_讀回來壞掉當成沒有_重生(env, k):
    m = env.llm(structure=STRUCT)
    env.get()
    [p] = env.blocks()
    p.write_text(_corrupt(p.read_text(encoding="utf-8"))[k], encoding="utf-8")
    got = env.get()
    assert len(m.calls) == 2 and got.plan["cases"] and env.read()["status"] == "complete"


@pytest.mark.parametrize("structure", [STRUCT, UNSUPPORTED], ids=["程式產生", "模型產生"])
def test_檢查不過的當成沒有(env, structure):
    m = env.llm(structure=structure)
    env.get()
    n = len(m.calls)
    [p] = env.blocks()
    b = json.loads(p.read_text(encoding="utf-8"))
    if "ir" in b:
        b["ir"]["table"] = "沒有這張表"
    else:
        b["plan"]["cases"][0]["rows"] = [["txn_log", "A", "多一格"]]
    b["digest"] = ts._digest(b)
    p.write_text(json.dumps(b), encoding="utf-8")
    assert env.get().plan["cases"] and len(m.calls) > n


def test_寫到一半當掉_留下舊的那份(env, monkeypatch):
    env.llm(structure=STRUCT)
    env.get()
    [p] = env.blocks()
    before = p.read_text(encoding="utf-8")

    def crash(*a, **k):
        raise OSError("當掉")
    monkeypatch.setattr(ts.os, "replace", crash)
    assert ts.Store()._write(p, {"x": 1}) is False
    assert p.read_text(encoding="utf-8") == before
    assert not list(p.parent.glob(".tmp-*")), "暫存檔要收掉"


def test_沒有寫完的暫存檔不會被當成區塊(env):
    m = env.llm(structure=STRUCT)
    d = ts.Store().dir("R-140")
    d.mkdir(parents=True)
    (d / ".tmp-abc").write_text('{"version": 1')
    env.get()
    assert m.calls == ["structure"]


def test_目錄寫不進去_審查照常只是不存(env, monkeypatch):
    blocker = env.root.parent / "file"
    blocker.write_text("x")
    monkeypatch.setenv("TESTDATA_STORE", str(blocker / "sub"))
    env.llm(structure=STRUCT)
    got = env.get()
    assert got.plan["cases"] and got.info["stored"] is False


def test_權限_只有自己讀得到(env):
    env.llm(structure=STRUCT)
    env.get()
    [p] = env.blocks()
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert stat.S_IMODE(p.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(env.root.stat().st_mode) == 0o700


def test_代號不能跑出目錄(env):
    env.llm(structure=STRUCT)
    env.get(code="../../etc/x")
    [p] = env.blocks()
    assert env.root in p.parents
    assert ts._slug("a/b") != ts._slug("a_b"), "過濾之後相同的不能撞在一起"


def test_超過容量清最久沒用的(env):
    env.llm(structure=STRUCT)
    for code in ("A", "B", "C"):
        env.get(code=code)
        time.sleep(0.02)
    env.get(code="A")                                   # A 最近用過
    size = sum(p.stat().st_size for p in env.blocks())
    store = ts.Store(max_bytes=int(size * 1.1))
    req = env.req(code="D")
    store.save(req, "structure", "complete", {"ir": STRUCT}, gaps=[], cases=1, seconds=1, by="x")
    left = {json.loads(p.read_text())["spec_code"] for p in env.blocks()}
    assert left == {"A", "C", "D"}, "最久沒用的 B 先清,剛寫的不清"


# ─────────────────── 時間上限與背景生成 ───────────────────

def _slow_then(first, rest):
    """第一次回 first,之後等 rest 那麼久再回完整的計畫。"""
    async def wait():
        await asyncio.sleep(rest)
        return model_plan(2, ("C1", "C2"))
    return lambda n: first if n == 1 else wait()


def test_審查等不到_先交出已經生的_背景做完存起來下次直接用(env):
    m = env.llm(cases=_slow_then(model_plan(1, ("C1", "C2")), 1.5))
    got = env.get(stop=0.6)
    assert got.plan["timed_out"] is True and len(got.plan["cases"]) == 2 and got.info["background"] is True
    assert "要 join" in got.plan["structure_skipped"] and env.blocks() == []
    env.wait_jobs()
    n = len(m.calls)
    again = env.get()
    assert len(m.calls) == n and again.info["reused"] is True
    assert len(again.plan["cases"]) == 4 and not again.plan.get("timed_out")


def test_審查的事件迴圈關掉了_背景照樣做完(env):
    """服務的每份審查是自己的事件迴圈,審查結束就關掉。"""
    env.llm(cases=_slow_then(model_plan(1, ("C1", "C2")), 0.8))
    loop = asyncio.new_event_loop()
    task = loop.create_task(ts.obtain(env.cfg, "R-140", R140, None))
    loop.call_later(0.3, task.cancel)
    with pytest.raises(asyncio.CancelledError):
        loop.run_until_complete(task)
    loop.close()
    env.wait_jobs()
    assert env.read()["status"] == "complete"


def test_兩張MR同時要同一份_只生一次(env):
    async def wait():
        await asyncio.sleep(0.5)
        return STRUCT
    m = env.llm(structure=lambda n: wait())

    async def both():
        return await asyncio.gather(*(ts.obtain(env.cfg, "R-140", R140, None) for _ in range(2)))
    a, b = asyncio.run(both())
    assert m.calls == ["structure"] and a.plan["cases"] == b.plan["cases"] != []


def test_別的行程正在生成_就等它(env):
    """預先生成的指令是另一個行程:拿著鎖,生好之後寫進同一個目錄。"""
    m = env.llm(structure=STRUCT)
    req, store = env.req(), ts.Store()
    held, release = threading.Event(), threading.Event()

    def other():
        with store.try_lock(req) as mine:
            assert mine
            held.set()
            release.wait(5)
            store.save(req, "structure", "complete", {"ir": STRUCT}, gaps=[], cases=1, seconds=1,
                       by=ts.BY_PREGENERATE)
    t = threading.Thread(target=other)
    t.start()
    held.wait(5)
    threading.Timer(0.4, release.set).start()
    got = env.get()
    t.join()
    assert m.calls == [] and got.plan["cases"] and got.info["by"] == ts.BY_PREGENERATE


def test_等到這次的上限還沒好_記成沒跑完_不另外生(env):
    m = env.llm(structure=STRUCT)
    req, store = env.req(), ts.Store()
    with store.try_lock(req) as mine:
        assert mine
        got = env.get(stop=0.3)
        assert got.plan["timed_out"] is True and m.calls == []
    env.wait_jobs()


def test_行程死掉鎖自動放開(env):
    req, store = env.req(), ts.Store()
    code = ("import sys,os; sys.path.insert(0,'.')\n"
            "from orchestrator import testdata_store as t\nfrom pathlib import Path\n"
            f"s=t.Store(Path({str(env.root)!r}), 10**9)\n"
            f"r=t.Request('R-140', {req.items!r})\n"
            "c=s.try_lock(r); print(c.__enter__(), flush=True); os._exit(1)\n")
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=spec_exec.PKG_ROOT)
    assert p.stdout.strip() == "True", p.stderr
    with store.try_lock(req) as mine:
        assert mine


def _hits_limit():
    """每一輪:先生出一部分,接著時間就不夠了。"""
    return lambda n: model_plan(1, ("C1", "C2")) if n % 2 else LlmNoTimeLeft("x")


def test_撞到時間上限_存成未完成_審查照跑但沒跑完_不再生(env, monkeypatch):
    m = env.llm(cases=_hits_limit())
    env.get()
    b = env.read()
    assert b["status"] == "incomplete" and b["timeouts"] == 1 and b["cases"] == 2 and b["gap_count"] > 0
    n = len(m.calls)
    monkeypatch.setattr(spec_exec, "execute_cases", _all_ok)
    r = asyncio.run(spec_exec.run_spec_exec(
        env.cfg, None, {"files": [{"path": "a.sql", "full_content": "SELECT 1"}]}, "R-140", R140))
    assert len(m.calls) == n, "預先生成都生不完,審查時不再生一次"
    assert r["passed"] is False and r["tally"]["ran"] == 2
    [f] = [f for f in r["findings"] if f.get("stage")]
    assert "時間上限內生不完" in f["detail"] and r["testdata"]["status"] == "incomplete"


def test_一筆都沒生出來的_直接記成沒跑完(env):
    env.llm(structure=lambda n: LlmNoTimeLeft("x"))
    env.get()
    assert env.read()["status"] == "incomplete" and env.read()["cases"] == 0
    r = asyncio.run(spec_exec.run_spec_exec(
        env.cfg, None, {"files": [{"path": "a.sql", "full_content": "SELECT 1"}]}, "R-140", R140))
    [f] = [f for f in r["findings"] if f.get("stage")]
    assert "這份規格的測資在時間上限內生不完" in f["detail"] and r["passed"] is False


def _pregenerate(env, **kw):
    job = ts.job_for(env.cfg, env.req(), R140, ts.Store(), by=ts.BY_PREGENERATE, background=True, **kw)
    assert job.done.wait(10)
    return job


def test_連續兩次撞上限就不再自動重試_指定重生可以(env):
    m = env.llm(cases=_hits_limit())
    _pregenerate(env)
    assert env.read()["timeouts"] == 1
    _pregenerate(env)
    assert env.read()["timeouts"] == 2, "第一次撞上限,下一次預先生成再試一次"
    n = len(m.calls)
    job = _pregenerate(env)
    assert len(m.calls) == n and job.reused and env.read()["timeouts"] == 2, "連續兩次就不再試"
    env.llm(structure=STRUCT)
    _pregenerate(env, force=True)
    assert env.read()["status"] == "complete"


def test_hash變了就重新試(env):
    m = env.llm(cases=_hits_limit())
    _pregenerate(env)
    _pregenerate(env)
    n = len(m.calls)
    env.get(text=R140 + "\n改了")
    assert len(m.calls) > n


def test_指定重生撞到上限_不蓋掉已經完成的(env):
    env.llm(structure=STRUCT)
    env.get()
    env.llm(structure=lambda n: LlmNoTimeLeft("x"))
    _pregenerate(env, force=True)
    assert env.read()["status"] == "complete"


def test_背景同時生成的份數有上限(env, monkeypatch):
    monkeypatch.setenv("TESTDATA_GENERATE_PARALLEL", "1")
    running, peak = [], []

    async def wait():
        running.append(1)
        peak.append(len(running))
        await asyncio.sleep(0.2)
        running.pop()
        return STRUCT
    env.llm(structure=lambda n: wait())
    jobs = [ts.job_for(env.cfg, env.req(code=c), R140, ts.Store(), by=ts.BY_PREGENERATE, background=True)
            for c in "ABC"]
    assert all(j.done.wait(10) for j in jobs)
    assert max(peak) == 1 and len(env.blocks()) == 3 and ts._slots_used == 0


def test_沒輪到的什麼都不存_也不算撞上限(env, monkeypatch):
    monkeypatch.setenv("TESTDATA_GENERATE_SECONDS", "0.2")
    m = env.llm(structure=STRUCT)
    assert ts._take_slot()
    try:
        job = _pregenerate(env)
    finally:
        ts._release_slot()
    assert m.calls == [] and env.blocks() == [] and job.error
    assert ts.Store().failure(env.req()) is None


def test_審查正在等的不佔背景名額(env):
    """背景滿了也不能讓正在審的 MR 生不了測資。"""
    env.llm(structure=STRUCT)
    assert ts._take_slot()
    try:
        assert env.get(stop=5).plan["cases"]
    finally:
        ts._release_slot()


# ─────────────────── 作廢 ───────────────────

def _bad_testdata(env, monkeypatch, n=1, places=1):
    """仲裁一律判測資錯。跑一次執行驗證。"""
    def execute(sql, plan, deadline=None, partial=None):
        out = _all_ok(sql, plan)
        for r, c in list(zip(out["case_results"], plan["cases"]))[:n]:
            r["ok"], r["actual_flagged"] = False, not r["expect_flagged"]
            out["mismatches"].append({**r, "rows": c["rows"]})
        return out

    async def arbitrate(cfg, text, sql, mm, profile_name=None):
        return {"who_is_wrong": "testdata", "reason": "r"}
    monkeypatch.setattr(spec_exec, "execute_cases", execute)
    monkeypatch.setattr(spec_exec, "arbitrate", arbitrate)
    return asyncio.run(spec_exec.run_spec_exec(
        env.cfg, None, {"files": [{"path": "a.sql", "full_content": "SELECT 1"}]}, "R-140", R140))


def test_判成測資錯的作廢_只重生一次_同一個地方又錯就記成缺口(env, monkeypatch):
    m = env.llm(cases=lambda n: model_plan())
    _bad_testdata(env, monkeypatch)
    assert env.blocks() == [], "作廢"
    n = len(m.calls)
    _bad_testdata(env, monkeypatch)
    assert len(m.calls) > n and len(env.blocks()) == 1, "重生一次;同一個地方又被判錯,不再作廢"
    n = len(m.calls)
    r = _bad_testdata(env, monkeypatch)
    assert len(m.calls) == n, "不再重生"
    assert any("不再重生" in g and "C1 的 true 向" in g for g in r["coverage_gaps"])
    assert r["passed"] is False and r["tally"]["planned"] == 1, "那一筆不跑"


def test_重生次數有總上限(env):
    req, store = env.req(), ts.Store()
    for k in range(ts.MAX_REGENERATE):
        assert store.void(req, [f"C{k}|true"]) is True
    assert store.void(req, ["C9|true"]) is False
    assert store.void_record(req)["pinned"] == ["C9|true"]


def test_判成SQL錯的不作廢(env, monkeypatch):
    env.llm(cases=lambda n: model_plan())
    _bad_testdata(env, monkeypatch, n=0)
    assert len(env.blocks()) == 1


# ─────────────────── MR 總結 ───────────────────

def _section(info):
    return pipeline._spec_exec_section({"_spec_exec": {"testdata": info}})


def test_總結寫重用或新生成_完成或未完成_筆數與缺口數(env):
    env.llm(structure=STRUCT)
    first, again = env.get(), env.get()
    n, g = len(first.plan["cases"]), len(first.gaps)
    assert "這次新生成(審查時生成);完成;" + f"{n} 筆、覆蓋缺口 {g} 個" in _section(first.info)
    assert f"重用 {again.info['created_at']} 生成的" in _section(again.info)


def test_總結寫未完成與背景生成(env):
    env.llm(cases=_hits_limit())
    got = env.get()
    assert "未完成(超過生成的時間上限,連續 1 次)" in _section(got.info)
    assert "生成在背景繼續" in _section({**got.info, "background": True})
    assert "沒有存起來" in _section({**got.info, "stored": False})


def test_預設是開的(monkeypatch):
    monkeypatch.delenv("TESTDATA_REUSE")
    assert ts.enabled() is True
    monkeypatch.setenv("TESTDATA_REUSE", "off")
    assert ts.enabled() is False
    assert os.environ["TESTDATA_REUSE"] == "off"


def test_評測預設不重用():
    text = (spec_exec.PKG_ROOT / "eval" / "run_eval.py").read_text(encoding="utf-8")
    assert 'os.environ.setdefault("TESTDATA_REUSE", "off")' in text


def _edit(env, change):
    """改區塊的內容,雜湊重算(看的是雜湊以外的檢查)。"""
    [p] = env.blocks()
    b = json.loads(p.read_text(encoding="utf-8"))
    change(b)
    b["digest"] = ts._digest(b)
    p.write_text(json.dumps(b), encoding="utf-8")


@pytest.mark.parametrize("status", [None, "", "怪的", "missing"])
def test_沒有狀態的當成沒有_就算雜湊對得上(env, status):
    m = env.llm(structure=STRUCT)
    env.get()
    _edit(env, lambda b: b.pop("status") if status == "missing" else b.update(status=status))
    env.get()
    assert len(m.calls) == 2


def test_程式產生的條件跟規格對不上_當成沒有(env):
    """條件本身產生得出測資,但門檻不是規格寫的:讀回來要再檢查一次。"""
    m = env.llm(structure=STRUCT)
    env.get()
    _edit(env, lambda b: b["ir"]["branches"][0]["conds"][0].__setitem__(2, 123457))
    env.get()
    assert len(m.calls) == 2


def test_直接寫檔時目錄也只有自己讀得到(env):
    store = ts.Store()
    assert store._write(store.dir("X") / "a.json", {}) is True
    assert stat.S_IMODE(env.root.stat().st_mode) == 0o700


def test_剛寫的就超過上限_也留著(env):
    env.llm(structure=STRUCT)
    req = env.req()
    ts.Store(max_bytes=1).save(req, "structure", "complete", {"ir": STRUCT}, gaps=[], cases=1,
                               seconds=1, by="x")
    assert len(env.blocks()) == 1


def test_審查的工作遇到未完成的_不再生一次(env):
    """等別的行程生的時候,拿到的可能是未完成的:審查照用,不另外再生。"""
    env.llm(cases=_hits_limit())
    _pregenerate(env)
    m = env.llm(structure=STRUCT)
    job = ts.job_for(env.cfg, env.req(), R140, ts.Store())
    assert job.done.wait(10)
    assert m.calls == [] and job.reused and env.read()["status"] == "incomplete"


def test_同一個行程正在生成時_共用同一個工作_不靠檔案鎖(env, monkeypatch):
    """沒有檔案鎖的平台(或鎖開不了)也只生一次。"""
    monkeypatch.setattr(ts, "fcntl", None)

    async def wait():
        await asyncio.sleep(0.3)
        return STRUCT
    m = env.llm(structure=lambda n: wait())
    jobs = [ts.job_for(env.cfg, env.req(), R140, ts.Store()) for _ in range(2)]
    assert jobs[0] is jobs[1] and jobs[0].done.wait(10) and m.calls == ["structure"]
