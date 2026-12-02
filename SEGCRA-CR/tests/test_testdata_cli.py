"""預先生成與狀態清單的指令(tools/testdata.py),以及要生哪些規格(testdata_targets)。"""
import importlib.util
import json
import re
import types

import pytest

from orchestrator import dbt_context, pipeline, spec_exec, spec_index, testdata_store as ts, testdata_targets
from orchestrator.agent import LlmNoTimeLeft
from orchestrator.config import load_config
from tests.test_testdata_store import R140, STRUCT, UNSUPPORTED, Boom, env, model_plan  # noqa: F401

_SPEC = importlib.util.spec_from_file_location("testdata_cli", spec_exec.PKG_ROOT / "tools" / "testdata.py")
cli = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(cli)


@pytest.fixture
def two(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cli, "targets", lambda cfg, sha: [
        testdata_targets.Target("A", R140), testdata_targets.Target("B", R140 + "\n另一份"),
        testdata_targets.Target("C", None, problem="project C 沒有 model")])
    yield env
    ts.set_parallel(None)


def run(capsys, *args):
    code = cli.main(list(args))
    return code, capsys.readouterr().out


def test_全部生一次_再跑一次都跳過(two, capsys):
    m = two.llm(structure=STRUCT)
    code, out = run(capsys, "generate")
    assert code == 1 and "C:生不了:project C 沒有 model" in out, "有一份組不出來"
    assert len(two.blocks()) == 2 and all(json.loads(p.read_text())["by"] == "預先生成" for p in two.blocks())
    n = len(m.calls)
    _, out = run(capsys, "generate")
    assert len(m.calls) == n and out.count("已經有了") == 2


def test_只生指定的_審查時直接用(two, capsys):
    m = two.llm(structure=STRUCT)
    code, out = run(capsys, "generate", "A")
    assert code == 0 and len(two.blocks()) == 1 and "B" not in re.findall(r"^(\w):", out, re.M)
    n = len(m.calls)
    assert two.get(code="A").info["reused"] is True and len(m.calls) == n


def test_強制重生(two, capsys):
    m = two.llm(structure=STRUCT)
    run(capsys, "generate", "A")
    run(capsys, "generate", "A", "--force")
    assert m.calls == ["structure"] * 2


def test_指定的上限有傳進去(two, capsys, monkeypatch):
    seen = []
    real = ts.job_for
    monkeypatch.setattr(ts, "job_for", lambda *a, **k: seen.append(k["limit"]) or real(*a, **k))
    two.llm(structure=STRUCT)
    run(capsys, "generate", "A", "--limit", "7200")
    run(capsys, "generate", "B")
    assert seen == [7200.0, 3600]


def test_沒有的規格_要說出來(two, capsys):
    code, out = run(capsys, "generate", "Z")
    assert code == 1 and "Z:沒有這份規格" in out


def test_清單_每一種狀態(two, capsys):
    two.llm(structure=STRUCT)
    run(capsys, "generate", "A")
    code, out = run(capsys, "list")
    assert code == 1 and re.search(r"^A:完成;程式產生;\d+ 筆、缺口 \d+ 個;.* 預先生成,", out, re.M)
    assert "B:還沒生\n" in out

    two.llm(cases=lambda n: model_plan(1, ("C1", "C2")) if n % 2 else LlmNoTimeLeft("x"))
    run(capsys, "generate", "B")
    _, out = run(capsys, "list", "B")
    assert "B:未完成(超過生成的時間上限,連續 1 次);模型產生;2 筆" in out and "用不了程式產生:" in out
    run(capsys, "generate", "B")
    _, out = run(capsys, "list", "B")
    assert "連續 2 次,不再自動重試" in out


def test_清單_失敗的寫時間與原因_對不上的寫哪一項變了(two, capsys, monkeypatch):
    two.llm(cases=lambda n: Boom("x"))
    run(capsys, "generate", "A")
    _, out = run(capsys, "list", "A")
    assert "A:還沒生;上次生成失敗" in out and "(預先生成)" in out
    two.llm(structure=STRUCT)
    run(capsys, "generate", "A")
    monkeypatch.setattr(cli, "targets", lambda cfg, sha: [testdata_targets.Target("A", R140 + "改")])
    _, out = run(capsys, "list", "A")
    assert "A:還沒生(之前的對不上:規格 變了)" in out


def test_關掉時不跑(two, capsys, monkeypatch):
    monkeypatch.setenv("TESTDATA_REUSE", "off")
    assert run(capsys, "generate")[0] == 2


def test_取不到規格_不印原文(two, capsys, monkeypatch):
    def boom(cfg, sha):
        raise ValueError("http://內部主機/")
    monkeypatch.setattr(cli, "targets", boom)
    code, out = run(capsys, "list")
    assert code == 2 and "內部主機" not in out and "ValueError" in out


def test_parallel指定的份數有用(two, capsys, monkeypatch):
    import asyncio
    running, peak = [], []

    async def wait():
        running.append(1)
        peak.append(len(running))
        await asyncio.sleep(0.4)
        running.pop()
        return STRUCT
    two.llm(structure=lambda n: wait())
    run(capsys, "generate", "--parallel", "2")
    assert max(peak) == 2


# ─────────────────── 要生哪些規格 ───────────────────

def test_dbt關閉_specs的每一份():
    cfg = load_config()
    assert cfg.dbt.get("enabled") is not True
    got = {t.code: t for t in testdata_targets.targets(cfg, None)}
    assert got["R-140"].text == R140 and "RETAIL_M1_EVAL" in got


def _dbt(monkeypatch, files, specs, upstream=lambda text: (text, None)):
    cfg = load_config()
    cfg.dbt = {**cfg.dbt, "enabled": True}
    project = types.SimpleNamespace(files=files, model_paths=("models",), macro_paths=("macros",),
                                    resource_paths=())
    ctx = dbt_context.DbtContext(project=project)
    monkeypatch.setattr(dbt_context, "project_context", lambda sha, dbt: ctx)
    index = spec_index.build_index(specs)
    monkeypatch.setattr(pipeline, "_load_spec_index", lambda mr, dbt, c: index)
    seen = []

    def with_upstream(text, mr, c, dbt):
        seen.append((mr["files"][0]["path"], mr["files"][0]["full_content"]))
        return upstream(text)
    monkeypatch.setattr(pipeline, "_with_upstream_tables", with_upstream)
    return testdata_targets.targets(cfg, "a" * 40), seen


def _spec(number):
    return f"# 規格\n| 欄位 | 值 |\n|---|---|\n| 序號 / 程式名稱 | {number} / X |\n"


def test_dbt開啟_取資料夾裡最後的model(monkeypatch):
    files = {"models/P01/stg.sql": "select 1", "models/P01/final.sql": "select * from {{ ref('stg') }}",
             "models/P02/x.sql": "select 1", "macros/m.sql": "x"}
    got, seen = _dbt(monkeypatch, files, {"specs/a.md": _spec("P01"), "specs/b.md": _spec("P02")})
    assert [(t.code, t.model) for t in got] == [("a", "models/P01/final.sql"), ("b", "models/P02/x.sql")]
    assert seen[0] == ("models/P01/final.sql", files["models/P01/final.sql"])
    assert spec_index.current_index() is None, "用完要解除"


def test_dbt開啟_組不出來的寫原因(monkeypatch):
    specs = {"specs/a.md": _spec("P01"), "specs/b.md": _spec("P02"), "specs/b2.md": _spec("P02"),
             "specs/c.md": _spec("P03")}
    got, _ = _dbt(monkeypatch, {"models/P01/x.sql": "select 1"}, specs,
                  upstream=lambda text: (text, {"reason": "沙盒連不上"}))
    why = {t.code: t.problem for t in got}
    assert why["a"] == "上游表推不出來:沙盒連不上" and "有 2 份規格" in why["b"]
    assert "沒有 model" in why["c"] and all(t.text is None for t in got)


def test_dbt專案取不回來_說原因(monkeypatch):
    cfg = load_config()
    cfg.dbt = {**cfg.dbt, "enabled": True}
    monkeypatch.setattr(dbt_context, "project_context", lambda sha, dbt: dbt_context.DbtContext(error="壞了"))
    with pytest.raises(RuntimeError, match="壞了"):
        testdata_targets.targets(cfg, "a" * 40)
