"""讀 snapshot(拉鏈表)的規則:拉鏈表的測資由程式檢查,不靠模型。

審查時日期變數一律給測資日期(spec_exec.WIN_START)。拉鏈表的測資要:
  1. 讓規則命中的案例,有一列在測資日期有效的版本(不然正確的 SQL 也撈不到)
  2. 整組裡至少一個 key 有已結束的舊版本加有效版本(不然取版本的條件寫錯也驗不出來)
  3–7. 管理欄位是 snapshot 真的會產生的樣子(一個 key 最多一列目前版本、版本不重疊、
       dbt_updated_at 等於 dbt_valid_from、dbt_scd_id 有值不重複)
  unique_key 認不出來時不猜,列缺口。
不符合的剔除、列覆蓋缺口,執行驗證不算通過、不交給仲裁。不連模型、不連資料庫。
"""
import asyncio
from datetime import datetime

import pytest

from orchestrator import spec_exec, upstream_tables
from orchestrator.config import load_config
from orchestrator.upstream_tables import _context_section, _unique_key

DAY = datetime(2026, 6, 1)
SNAP_DDL = ("CREATE TABLE [dbo].[snap_cust] ([ACCT_NO] varchar(12), [CUST_LEVEL] char(1), "
            "[UPD_TIME] datetime2(7), [dbt_scd_id] varchar(32), [dbt_updated_at] datetime2(7), "
            "[dbt_valid_from] datetime2(7), [dbt_valid_to] datetime2(7))")
DDL = [SNAP_DDL, "CREATE TABLE [dbo].[int_daily] ([ACCT_NO] varchar(12), [DAY_AMT] decimal(38,2))"]
SNAP = {"table": "snap_cust", "unique_key": "ACCT_NO", "key_reason": None, "strategy": "timestamp",
        "updated_at": "UPD_TIME"}
OLD_FROM, OLD_TO = "2026-05-01 00:00:00", "2026-05-20 00:00:00"
CUR_FROM = "2026-05-20 00:00:00"


def snap(acct, level, frm, to=None, sid=None, upd=None, upd_at=None):
    return ["snap_cust", acct, level, upd if upd is not None else frm, sid if sid is not None else f"{acct}-{frm}",
            upd_at if upd_at is not None else frm, frm, to]


def case(cid, flagged, rows):
    return {"case_id": cid, "condition_id": "C1", "direction": "true" if flagged else "false",
            "expect_flagged": flagged, "rows": [["int_daily", "A1", 100000]] + rows}


GOOD_T = case("T", True, [snap("A1", "B", OLD_FROM, OLD_TO), snap("A1", "A", CUR_FROM)])
GOOD_F = case("F-closed", False, [snap("A2", "A", OLD_FROM, OLD_TO), snap("A2", "B", CUR_FROM)])


def check(*cases, snaps=(SNAP,)):
    plan = {"schema_ddl": list(DDL), "conditions": [], "cases": list(cases)}
    return spec_exec._snapshot_checks(plan, snaps, DAY)


def ids(plan):
    return [c["case_id"] for c in plan["cases"]]


# ─────────────────── 一、程式檢查 ───────────────────

def test_舊版本加有效版本_照常():
    plan, dropped, gaps = check(GOOD_T, GOOD_F)
    assert ids(plan) == ["T", "F-closed"] and dropped == [] and gaps == []


@pytest.mark.parametrize("rows", [
    [snap("A1", "A", "2026-06-02 00:00:00")],                     # 測資日期之後才開始
    [snap("A1", "A", "2026-06-01 00:00:01")],                     # 測資日期當天但晚於 00:00
    [snap("A1", "A", OLD_FROM, "2026-06-01 00:00:00")],           # 剛好在測資日期結束
    [],                                                           # 沒有拉鏈表的資料
])
def test_命中案例沒有在測資日期有效的版本_剔除並列缺口(rows):
    plan, dropped, gaps = check(case("T", True, rows), GOOD_F)
    assert ids(plan) == ["F-closed"]
    assert [d["case_id"] for d in dropped] == ["T"] and dropped[0]["by"] == "snapshot-check"
    assert any("案例 T" in g and "沒有在測資日期有效的版本" in g for g in gaps)


def test_不命中的案例可以沒有有效版本():
    plan, dropped, _ = check(GOOD_T, case("F-future", False, [snap("A3", "A", "2026-06-02 00:00:00")]))
    assert ids(plan) == ["T", "F-future"] and dropped == []


def test_只有有效版本_沒有舊版本_列缺口():
    plan, dropped, gaps = check(case("T", True, [snap("A1", "A", CUR_FROM)]))
    assert ids(plan) == ["T"] and dropped == []
    assert gaps == ["拉鏈表 snap_cust 沒有舊版本(同一個 key 沒有在測資日期之前結束的版本),沒驗到取版本的條件"]


def test_舊版本跟有效版本要是同一個_key():
    plan, _, gaps = check(case("T", True, [snap("A1", "A", CUR_FROM), snap("A9", "B", OLD_FROM, OLD_TO)]))
    assert any("沒有舊版本" in g for g in gaps)


@pytest.mark.parametrize("rows, why", [
    ([snap("A1", "A", OLD_FROM), snap("A1", "A", CUR_FROM)], "不只一列 dbt_valid_to 是 NULL"),
    ([snap("A1", "B", OLD_FROM, "2026-05-25 00:00:00"), snap("A1", "A", CUR_FROM)], "版本的時間重疊"),
    ([snap("A1", "A", CUR_FROM, CUR_FROM)], "dbt_valid_from 不早於 dbt_valid_to"),
    ([snap("A1", "A", "昨天")], "管理欄位的時間看不懂"),
    ([snap("A1", "A", CUR_FROM, "明天")], "管理欄位的時間看不懂"),
    ([snap("A1", "A", None)], "dbt_valid_from 是空的"),
])
def test_不是_snapshot_會產生的資料_剔除並寫明哪一條(rows, why):
    plan, dropped, gaps = check(case("T", True, rows), GOOD_T | {"case_id": "T2"})
    assert ids(plan) == ["T2"]
    (d,) = dropped
    assert d["case_id"] == "T" and why in d["reason"] and "snap_cust" in d["reason"]
    assert any("案例 T(" in g and why in g for g in gaps)


@pytest.mark.parametrize("rows, cells", [
    ([snap("A1", "B", OLD_FROM, OLD_TO), snap("A1", "A", CUR_FROM, upd_at="2026-05-21 00:00:00")], 3),
    ([snap("A1", "B", OLD_FROM, OLD_TO), snap("A1", "A", CUR_FROM, upd="2026-05-21 00:00:00")], 3),
    ([snap("A1", "B", OLD_FROM, OLD_TO), snap("A1", "A", CUR_FROM, sid="")], 2),
    ([snap("A1", "B", OLD_FROM, OLD_TO), snap("A1", "A", CUR_FROM, sid="x" * 33)], 2),
    ([snap("A1", "B", OLD_FROM, OLD_TO, sid="s"), snap("A1", "A", CUR_FROM, sid="s")], 2),
])
def test_dbt_算出來的管理欄位由程式補上_不剔除_記下補了幾格(rows, cells):
    """模型填錯 dbt_updated_at、updated_at 那一欄或 dbt_scd_id:這幾欄是 dbt_valid_from 與 key 的函數,照
    dbt 的寫法補上(scd_id 每列也補成雜湊,所以 cells 含每列的 scd_id)。"""
    plan, dropped, gaps = check(case("T", True, rows))
    assert ids(plan) == ["T"] and dropped == [] and gaps == []
    assert plan["snapshot_filled"] == cells
    snaps = [r for r in plan["cases"][0]["rows"] if r[0] == "snap_cust"]
    for r in snaps:
        _, _acct, _lv, upd, sid, upd_at, frm, _to = r
        assert upd == frm and upd_at == frm and len(sid) == 32
    assert len({r[4] for r in snaps}) == len(snaps)                       # scd_id 不重複


def test_check_strategy_不改_updated_at_那一欄():
    meta = {**SNAP, "strategy": "check", "updated_at": None}
    rows = [snap("A1", "B", OLD_FROM, OLD_TO, upd="2000-01-01 00:00:00"),
            snap("A1", "A", CUR_FROM, upd="2000-01-01 00:00:00")]
    plan, _, _ = check(case("T", True, rows), snaps=(meta,))
    assert [r[3] for r in plan["cases"][0]["rows"] if r[0] == "snap_cust"] == ["2000-01-01 00:00:00"] * 2


def test_check_strategy_設了_updated_at_時那一欄也補():
    meta = {**SNAP, "strategy": "check"}
    rows = [snap("A1", "B", OLD_FROM, OLD_TO, upd="2000-01-01 00:00:00"),
            snap("A1", "A", CUR_FROM, upd="2000-01-01 00:00:00")]
    plan, dropped, _ = check(case("T", True, rows), snaps=(meta,))
    assert dropped == []
    assert [r[3] for r in plan["cases"][0]["rows"] if r[0] == "snap_cust"] == [OLD_FROM, CUR_FROM]


def test_管理欄位都對時一格都不改():
    from orchestrator.spec_exec import _fill_snapshot_columns
    cols = ["ACCT_NO", "CUST_LEVEL", "UPD_TIME", "dbt_scd_id", "dbt_updated_at", "dbt_valid_from", "dbt_valid_to"]
    once, n1 = _fill_snapshot_columns(GOOD_T, "snap_cust", cols, SNAP)
    again, n2 = _fill_snapshot_columns(once, "snap_cust", cols, SNAP)
    assert n1 == 2 and n2 == 0 and again == once                          # 第一次只補 scd_id


def test_沒有_dbt_valid_from_欄位時不補():
    from orchestrator.spec_exec import _fill_snapshot_columns
    assert _fill_snapshot_columns(GOOD_T, "snap_cust", ["ACCT_NO"], SNAP) == (GOOD_T, 0)


@pytest.mark.parametrize("rows, why", [
    ([{"acct_no": "A1", "dbt_scd_id": "", "dbt_valid_from": CUR_FROM, "dbt_updated_at": CUR_FROM,
       "upd_time": CUR_FROM, "dbt_valid_to": None}], "dbt_scd_id 是空的"),
    ([{"acct_no": "A1", "dbt_scd_id": "x" * 33, "dbt_valid_from": CUR_FROM, "dbt_updated_at": CUR_FROM,
       "upd_time": CUR_FROM, "dbt_valid_to": None}], "dbt_scd_id 超過 32 個字"),
    ([{"acct_no": "A1", "dbt_scd_id": "s", "dbt_valid_from": OLD_FROM, "dbt_updated_at": OLD_FROM,
       "upd_time": OLD_FROM, "dbt_valid_to": OLD_TO},
      {"acct_no": "A1", "dbt_scd_id": "s", "dbt_valid_from": CUR_FROM, "dbt_updated_at": CUR_FROM,
       "upd_time": CUR_FROM, "dbt_valid_to": None}], "dbt_scd_id 重複"),
    ([{"acct_no": "A1", "dbt_scd_id": "s", "dbt_valid_from": CUR_FROM, "dbt_updated_at": OLD_FROM,
       "upd_time": CUR_FROM, "dbt_valid_to": None}], "dbt_updated_at 跟 dbt_valid_from 不同"),
    ([{"acct_no": "A1", "dbt_scd_id": "s", "dbt_valid_from": CUR_FROM, "dbt_updated_at": CUR_FROM,
       "upd_time": OLD_FROM, "dbt_valid_to": None}], "timestamp 的 dbt_valid_from 跟 upd_time 不同"),
])
def test_管理欄位的檢查本身照樣攔得到(rows, why):
    """補欄位之後這幾條不會再發生;檢查留著當防線(補不了的情況、之後有人改了補欄位的寫法)。"""
    snap_meta = {**SNAP, "table": "snap_cust", "unique_key": "ACCT_NO", "updated_at": "UPD_TIME"}
    assert why in spec_exec._snapshot_case_problem(rows, snap_meta, DAY)


def test_最後一個版本以外的都要有結束時間():
    rows = [snap("A1", "B", OLD_FROM), snap("A1", "A", CUR_FROM, "2026-06-10 00:00:00")]
    _, dropped, _ = check(case("T", True, rows))
    assert "版本的時間重疊" in dropped[0]["reason"]


def test_check_strategy_不比_updated_at():
    rows = [snap("A1", "B", OLD_FROM, OLD_TO, upd="2000-01-01 00:00:00"),
            snap("A1", "A", CUR_FROM, upd="2000-01-01 00:00:00")]
    plan, dropped, gaps = check(case("T", True, rows), snaps=({**SNAP, "strategy": "check", "updated_at": None},))
    assert ids(plan) == ["T"] and dropped == [] and gaps == []


@pytest.mark.parametrize("fmt", ["2026-05-20", "2026-05-20T00:00:00", "2026-05-20 00:00:00.000000"])
def test_時間的幾種寫法都認得(fmt):
    rows = [snap("A1", "B", OLD_FROM, fmt, upd=OLD_FROM, upd_at=OLD_FROM), snap("A1", "A", fmt)]
    plan, dropped, gaps = check(case("T", True, rows))
    assert dropped == [] and gaps == []


def test_表名帶_schema_或方括號也認得():
    t = [["[dbo].[snap_cust]"] + r[1:] for r in GOOD_T["rows"][1:]]
    plan, dropped, gaps = check(case("T", True, t))
    assert dropped == [] and gaps == []


@pytest.mark.parametrize("reason", ["snapshot 的 unique_key 是運算式,拉鏈表的版本檢查認不出是哪一欄",
                                    "snapshot 的 unique_key 是清單(多個欄位),拉鏈表的版本檢查還不支援"])
def test_unique_key_認不出來時列缺口寫明原因_其他檢查照做(reason):
    meta = {**SNAP, "unique_key": None, "key_reason": reason}
    plan, dropped, gaps = check(GOOD_T, case("T2", True, [snap("A1", "A", "昨天")]), snaps=(meta,))
    assert ids(plan) == ["T"]                                    # 時間的檢查照做
    assert f"拉鏈表 snap_cust:{reason},沒驗到取版本的條件" in gaps
    assert not any("沒有舊版本" in g for g in gaps)               # 要 key 的那條不做


def test_沒有讀_snapshot_時不檢查():
    plan = {"schema_ddl": list(DDL), "cases": [case("T", True, [])]}
    assert spec_exec._snapshot_checks(plan, (), DAY) == (plan, [], [])
    other = {**SNAP, "table": "not_in_ddl"}
    assert spec_exec._snapshot_checks(plan, (other,), DAY) == (plan, [], [])


@pytest.mark.parametrize("value, want", [
    ("ACCT_NO", ("ACCT_NO", None)),
    (" acct_no ", ("acct_no", None)),
    (None, (None, "snapshot 沒有設定 unique_key")),
    (["a", "b"], (None, "snapshot 的 unique_key 是清單(多個欄位),拉鏈表的版本檢查還不支援")),
    ("a || '-' || b", (None, "snapshot 的 unique_key 是運算式,拉鏈表的版本檢查認不出是哪一欄")),
    (3, (None, "snapshot 的 unique_key 是運算式,拉鏈表的版本檢查認不出是哪一欄")),
])
def test_unique_key_只認單一欄位名稱(value, want):
    assert _unique_key(value) == want


def test_測資日期跟執行驗證同一天():
    assert upstream_tables.TEST_DATE == spec_exec.WIN_START


# ─────────────────── 二、測資生成的上游說明 ───────────────────

def _notes(reads_valid_from):
    snaps = [{"table": "snap_cust", "unique_key": "ACCT_NO"}]
    return _context_section(["snap_cust"], [], snaps, reads_valid_from, "2026-06-01")


def test_有_snapshot_時說明寫明測資日期與舊版本的要求():
    text = _notes(False)
    assert "測資日期是 2026-06-01" in text and "snap_cust 依 ACCT_NO" in text
    assert "另外再放一列在測資日期之前就結束的舊版本" in text
    assert "舊版本符合規則的條件,在測資日期有效的版本不符合,預期不命中" in text
    assert "dbt_scd_id 每列不同" in text and "dbt_updated_at 等於 dbt_valid_from" in text
    assert "之後才開始的版本" not in text


def test_規則讀_dbt_valid_from_時多要一個之後才開始的版本():
    assert "之後才開始的版本(dbt_valid_from 晚於測資日期)" in _notes(True)


def test_沒有_snapshot_時說明不提拉鏈表():
    assert "拉鏈表" not in _context_section(["t"], [], [], False, "2026-06-01")


# ─────────────────── 整條 run_spec_exec ───────────────────

def _run(monkeypatch, cases, snaps=(SNAP,)):
    seen = {"executed": None, "arbitrated": []}
    plan = {"schema_ddl": list(DDL), "conditions": [{"id": "C1", "desc": "x"}], "cases": list(cases)}

    async def generate(cfg, code, text, profile_name=None):
        return plan, [], []

    def execute(sql, plan_, deadline=None):
        seen["executed"] = [c["case_id"] for c in plan_["cases"]]
        return {"engine": "stub", "sandbox_error": None, "testdata_error": None, "sql_error": None,
                "case_results": [{"case_id": c["case_id"], "ok": True} for c in plan_["cases"]],
                "mismatches": []}

    async def arbitrate(cfg, spec_text, sql, mm, profile_name=None):
        seen["arbitrated"].append(mm["case_id"])
        return {"who_is_wrong": "sql", "reason": "x"}

    monkeypatch.setattr(spec_exec, "generate_cases", generate)
    monkeypatch.setattr(spec_exec, "execute_cases", execute)
    monkeypatch.setattr(spec_exec, "arbitrate", arbitrate)
    mr = {"files": [{"path": "models/P02/mrt.sql", "full_content": "SELECT 1 FROM [dbo].[snap_cust]"}]}
    return asyncio.run(spec_exec.run_spec_exec(load_config(), None, mr, "DEMO", "規格",
                                               stand_ins=("snap_cust",), snapshots=snaps)), seen


def test_剔除的案例不執行_不交仲裁_執行驗證不算通過(monkeypatch):
    bad = case("T2", True, [snap("A1", "A", "2026-06-02 00:00:00")])
    result, seen = _run(monkeypatch, [GOOD_T, bad])
    assert seen["executed"] == ["T"] and seen["arbitrated"] == []
    assert any(d["case_id"] == "T2" and d["by"] == "snapshot-check" for d in result["dropped_cases"])
    assert result["passed"] is False


def test_沒有舊版本時執行驗證不算通過(monkeypatch):
    result, _ = _run(monkeypatch, [case("T", True, [snap("A1", "A", CUR_FROM)])])
    assert result["passed"] is False and any("沒有舊版本" in g for g in result["coverage_gaps"])


def test_拉鏈表的測資都對時照常通過(monkeypatch):
    result, seen = _run(monkeypatch, [GOOD_T, GOOD_F])
    assert seen["executed"] == ["T", "F-closed"] and result["passed"] is True


def test_沒有讀_snapshot_時結果不變(monkeypatch):
    result, seen = _run(monkeypatch, [case("T", True, [])], snaps=())
    assert seen["executed"] == ["T"] and result["passed"] is True


def test_舊版本剛好在測資日期結束_也算舊版本():
    rows = [snap("A1", "B", OLD_FROM, "2026-06-01 00:00:00"), snap("A1", "A", "2026-06-01 00:00:00")]
    plan, dropped, gaps = check(case("T", True, rows))
    assert ids(plan) == ["T"] and dropped == [] and gaps == []


def test_不同_key_同一個開始時間_scd_id_也不同():
    rows = [snap("A1", "B", OLD_FROM, OLD_TO), snap("A1", "A", CUR_FROM),
            snap("A7", "B", OLD_FROM, OLD_TO), snap("A7", "A", CUR_FROM)]
    plan, dropped, gaps = check(case("T", True, rows))
    assert dropped == [] and gaps == []
