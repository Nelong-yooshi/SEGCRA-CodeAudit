"""MR 對到好幾份規格:每份各自用自己的測資驗對應的 SQL,全部通過才算通過。"""
import asyncio
import types

import pytest

from orchestrator import pipeline, spec_index
from orchestrator.config import load_config
from orchestrator.dbt_affected import SpecForModels
from orchestrator.dbt_context import DbtContext


def _spec(number):
    return f"# 規格\n| 欄位 | 值 |\n|---|---|\n| 序號 / 程式名稱 | {number} / X |\n"


INDEX = spec_index.build_index({"specs/a.md": _spec("P01"), "specs/b.md": _spec("P02"),
                                "specs/d1.md": _spec("P04"), "specs/d2.md": _spec("P04")})


def _f(path, old=None):
    return {"path": path, "diff": "@@ -1 +1 @@\n+SELECT 1", "full_content": "SELECT 1",
            **({"old_path": old} if old else {})}


def test_每個project的檔案分給自己的規格():
    got = spec_index.choose_each(INDEX, [_f("models/P02/y.sql"), _f("models/P01/x.sql"),
                                         _f("models/P01/z.sql"), _f("README.md")])
    assert [(p, c, [f["path"] for f in fs]) for p, c, _, fs in got] == [
        ("P01", "a", ["models/P01/x.sql", "models/P01/z.sql"]), ("P02", "b", ["models/P02/y.sql"])]


@pytest.mark.parametrize("files", [
    [_f("models/P01/x.sql")],                                              # 只有一份
    [_f("models/P01/x.sql"), _f("models/P03/y.sql")],                      # P03 沒有規格
    [_f("models/P01/x.sql"), _f("models/P04/y.sql")],                      # P04 有兩份規格
    [_f("models/P01/x.sql"), _f("models/P02/y.sql"), _f("models/z.sql")],  # 有檔案不屬於任何 project
    [_f("models/P01/x.sql"), _f("models/P02/y.sql", old="models/P05/y.sql")]])   # 搬了 project
def test_有任何一個對不到就不分開驗(files):
    assert spec_index.choose_each(INDEX, files) == ()


def _ctx(files, impact=None):
    project = types.SimpleNamespace(files=files, model_paths=("models",), macro_paths=("macros",),
                                    resource_paths=())
    return DbtContext(project=project, impact=impact)


def _units(files, specs, unchecked=(), models=()):
    affected = types.SimpleNamespace(models=models, unchecked=unchecked)
    return pipeline._exec_units({"files": [_f("macros/m.sql")]}, _ctx(files), None, None, specs, affected)


TWO = (SpecForModels("A", "# A", ("models/a_stg.sql", "models/a.sql")), SpecForModels("B", "# B", ("models/b.sql",)))
FILES = {"models/a_stg.sql": "select 1", "models/a.sql": "select * from {{ ref('a_stg') }}", "models/b.sql": "select 2"}


def test_只改macro_每份規格驗受影響的model裡最後的那一個():
    units, extra = _units(FILES, TWO)
    assert [(u.code, u.files[0]["path"], u.problem) for u in units] == [
        ("A", "models/a.sql", None), ("B", "models/b.sql", None)] and extra == ()
    assert units[0].files[0]["full_content"] == FILES["models/a.sql"]


def test_最後的model不只一個_不挑_那份記成待驗證():
    units, _ = _units({**FILES, "models/a.sql": "select 1"}, TWO)
    assert units[0].problem and units[0].files == () and units[1].problem is None


@pytest.mark.parametrize("kw", [{"unchecked": ("models/z.sql",)},
                                {"models": (types.SimpleNamespace(path="models/z.sql", spec=None),)}])
def test_有受影響的model沒有對到規格_不能算通過(kw):
    _, extra = _units(FILES, TWO, **kw)
    assert len(extra) == 1 and "1 個受影響的 model" in extra[0]


def test_只有一份規格照單份的流程():
    assert _units(FILES, TWO[:1]) == ((), ())
    assert pipeline._exec_units({"files": []}, _ctx(FILES), "# 自己的規格", None, TWO, None) == ((), ())


def _run(monkeypatch, results, units=None, extra=(), limit=1000.0):
    import time
    calls = []

    async def run(cfg, hub, mr, code, text, progress=None, deadline=None, **kw):
        calls.append((code, deadline - time.monotonic()))
        r = results[code]
        if isinstance(r, BaseException):
            raise r
        if r is None:
            await asyncio.sleep(60)
        return {"passed": r, "spec_code": code, "coverage_gaps": [] if r else ["缺口"],
                "executed_file": f"models/{code}.sql", "stage_seconds": {"測資生成": 2.0},
                "findings": [] if r else [{"title": "不過", "detail": "x", "severity": "major"}]}
    monkeypatch.setattr(pipeline, "run_spec_exec", run)
    monkeypatch.setattr(pipeline, "_with_repo_tables", lambda text, mr: (text, None))
    monkeypatch.setattr(pipeline, "_with_upstream_tables", lambda text, *a: (text, None))
    monkeypatch.setattr(pipeline, "_dbt_exec_mr", lambda mr, *a: (mr, None))
    units = units or [pipeline._ExecUnit(c, f"# {c}", (_f(f"models/{c}.sql"),)) for c in results]
    out = asyncio.run(pipeline._run_exec_units(load_config(), None, {"files": []}, units, extra, None, {},
                                               time.monotonic() + limit))
    return out, calls


def test_全部通過才算通過(monkeypatch):
    (r, _, executed), _ = _run(monkeypatch, {"A": True, "B": True})
    assert r["passed"] is True and executed == {"models/A.sql", "models/B.sql"}
    assert r["stage_seconds"] == {"測資生成": 4.0}


def test_一份不過就不算通過_缺口與說明寫是哪一份(monkeypatch):
    (r, _, _), _ = _run(monkeypatch, {"A": True, "B": False})
    assert r["passed"] is False and r["coverage_gaps"] == ["B:缺口"]
    assert r["findings"][0]["detail"] == "規格 B:x"
    assert {s["spec_code"]: s["passed"] for s in r["specs"]} == {"A": True, "B": False}


@pytest.mark.parametrize("bad", [RuntimeError("內部細節")])
def test_一份出錯_其他份照跑_不算通過(monkeypatch, bad):
    (r, _, _), calls = _run(monkeypatch, {"A": bad, "B": True})
    assert [c for c, _ in calls] == ["A", "B"] and r["passed"] is False
    [f] = r["findings"]
    assert f["stage"] and "內部細節" not in f["detail"]


def test_一份逾時_其他份照跑(monkeypatch):
    monkeypatch.setattr(pipeline, "MIN_STAGE_SECONDS", 0.05)
    (r, _, _), calls = _run(monkeypatch, {"A": None, "B": True}, limit=1.0)
    assert len(calls) == 2 and r["passed"] is False and r["specs"][1]["passed"] is True
    assert any("逾時" in f["title"] for f in r["findings"])


def test_時間照剩下的份數平分_沒用完的讓給後面(monkeypatch):
    _, calls = _run(monkeypatch, {"A": True, "B": True}, limit=1000.0)
    assert 490 < calls[0][1] <= 500 and 990 < calls[1][1] <= 1000


def test_時間不夠的那份記成沒有執行(monkeypatch):
    (r, _, _), calls = _run(monkeypatch, {"A": True, "B": True}, limit=5.0)
    assert calls == [] and r["passed"] is False and all(f["stage"] for f in r["findings"])


def test_沒有東西可以驗的那份與額外的原因_都不算通過(monkeypatch):
    unit = pipeline._ExecUnit("A", "# A", problem="不只一個")
    ok = pipeline._ExecUnit("B", "# B", (_f("models/B.sql"),))
    (r, _, _), calls = _run(monkeypatch, {"B": True}, units=[unit, ok])
    assert r["passed"] is False and [c for c, _ in calls] == ["B"]
    assert any("不只一個" in f["detail"] and f["stage"] for f in r["findings"])
    (r, _, _), _ = _run(monkeypatch, {"B": True}, units=[ok], extra=("另有 1 個",))
    assert r["passed"] is False and any("另有 1 個" in f["detail"] for f in r["findings"])


def test_有測資的先跑(monkeypatch):
    from orchestrator import testdata_store as ts
    monkeypatch.setenv("TESTDATA_REUSE", "on")
    monkeypatch.setattr(ts.Store, "find", lambda self, req: {"x": 1} if req.code == "B" else None)
    monkeypatch.setattr(ts, "make_request", lambda cfg, code, text: types.SimpleNamespace(code=code))
    _, calls = _run(monkeypatch, {"A": True, "B": True})
    assert [c for c, _ in calls] == ["B", "A"]


def test_執行過的檔案不算沒有執行_剩下的照樣看():
    mr = {"files": [_f("models/A.sql"), _f("models/B.sql"), _f("macros/m.sql")]}
    assert [f["path"] for f in pipeline._without_files(mr, {"models/A.sql", "models/B.sql"})["files"]] == ["macros/m.sql"]
    assert pipeline._without_files(mr, set()) is mr


def test_各份的說明併成一條():
    rec = [({"tables": [{"name": "t1"}], "notes": ["甲"]}, {"tables": [], "reason": "推不出來一"}, None),
           ({"tables": [{"name": "t2"}], "notes": ["乙"]}, {"tables": [], "reason": "推不出來二"}, None)]
    out = pipeline._enforce_unit_records({"findings": []}, rec)
    assert [t["name"] for t in out["_repo_tables"]["tables"]] == ["t1", "t2"]
    text = "".join(f["detail"] for f in out["findings"])
    assert all(x in text for x in ("甲", "乙", "推不出來一", "推不出來二"))
