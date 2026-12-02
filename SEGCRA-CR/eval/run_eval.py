#!/usr/bin/env python3
"""golden set 評測 — 對 eval/golden/ 每個 case 跑完整審查管線,比對標準答案。

用法:
  python eval/run_eval.py                     # 跑全部 case
  python eval/run_eval.py --profile fast      # 換模型
  python eval/run_eval.py --layer injection   # 只跑某一層
  python eval/run_eval.py --case 405,406      # 只跑指定 case(逗號分隔)
  python eval/run_eval.py --dry-run           # 不呼叫 LLM(只驗確定性層)
  python eval/run_eval.py --json out.json     # 另存機器可讀結果
  python eval/run_eval.py --baseline          # 裸模型對照:同一批題目只給模型看 diff(沒有管線的防線)

收集與評分是分開的兩件事,可以分兩次跑(改斷言時的關鍵):
  python eval/run_eval.py --dump-reports d/   # 慢(要 GPU):跑管線並把完整報告存檔
  python eval/run_eval.py --from-reports d/   # 快(毫秒):讀存檔重新評分,不碰模型

只想跳過測資生成那次 LLM 呼叫、主審查仍即時跑,見 eval/testdata_cache.py:
  python eval/freeze_testdata.py R-140        # 先凍結一次(0 缺口才會存檔)
  python eval/check_frozen_testdata.py R-140  # 確認凍結的案例抓得到寫錯的 SQL
  python eval/run_eval.py --frozen-testdata   # 有凍結檔的規格直接用,沒凍結的照常生成

golden case = mock MR fixture + 兩段標準答案:
  expected  逐條應被抓到的問題 → 量 recall / precision(沿用 POC 的比對語意)
  _golden   層級與行為斷言     → 證明「哪一道防線真的啟動」、決策落在哪一態

格式與擴充方式見 eval/README.md。離開碼:全部斷言通過 0,否則 1(供 CI 用)。
"""
import argparse
import asyncio
import json
import os
import re
import sys
from dataclasses import replace
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
PKG_ROOT = EVAL_DIR.parent
GOLDEN_DIR = EVAL_DIR / "golden"

# 必須在 import pipeline 之前設定:toolbox/gitlab.py 在 module 載入時就把這兩個路徑固定住。
# 指向 golden/ 之後,review_mr(cfg, "101") 讀的就是 eval/golden/mr_101.json——
# 標準答案與受審內容永遠是同一個檔,不會像分開放時那樣悄悄對不上。
os.environ["FIXTURES_DIR"] = str(GOLDEN_DIR)
os.environ["REVIEW_OUTPUT"] = str(EVAL_DIR / "_output")

# 回歸比較預設固定 temperature 0、並傳送 seed 42;正式審查不受影響(models.yaml 維持原值)。
# 用 setdefault:呼叫端明確設的環境變數優先(含 LLM_SEED= 空字串代表取消固定 seed)。
#
# seed 經對照實驗證實是有生效的(細節見 eval/FINDINGS.md「附錄:seed 根因追查」)。但同一份
# 輸入兩次跑出不同結果的現象仍觀察過、原因未定(較可能是 prompt 內容本身有變動,而非取樣
# 隨機性)——**不能當成可重現的依據**;回歸比較要跑多次看分布,單次比對不足以下結論。
os.environ.setdefault("LLM_TEMPERATURE", "0")
os.environ.setdefault("LLM_SEED", "42")

sys.path.insert(0, str(PKG_ROOT))

from orchestrator.config import DBT_DATABASE_PLACEHOLDER, load_config  # noqa: E402
from orchestrator.pipeline import review_mr  # noqa: E402
from orchestrator.error_text import error_label  # noqa: E402  只留型別與狀態碼,不放原文

# Windows 主控台預設 cp950,中文輸出會炸;能改就改成 UTF-8。
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # pragma: no cover - 舊版 Python / 特殊終端
        pass

# 計入 precision 分母的嚴重度。info/hint 不計:
# 管線補位的 H 系列檢核點、S 系列風格彙總都是 info,它們是「負責任的提問」,
# 不影響放行決策,算成誤報會低估 precision(POC 的 GOLDEN_SET.md 記為待補項)。
FP_SEVERITIES = {"blocker", "major", "minor"}

# dry-run 在 LLM 之前就 return,只有確定性前處理會動;這兩層的 case 才驗得動。
# 其餘層(注入強制、spec_exec、三態決策)都在 LLM 之後,dry-run 一律略過而非判失敗。
#
# 注意:層別只是粗篩,同一層內仍有需要模型的 case。例如 binding 有兩種:
#   抑制型(bind-reversal-netted,宣告 suppress)→ 預掃層確定性濾除,dry-run 驗得到;
#   規範型(bind-no-sysdate,無 suppress)      → 只是注入 context,要靠 LLM 讀了照做。
# 後者請在 case 的 _golden 標 "needs_llm": true,dry-run 會一併略過。
DRY_RUN_LAYERS = {"rule-base", "binding"}


# ─────────────────── 門檻調校用的量測 ───────────────────
# 純風格 finding 的識別(僅供統計,不影響任何判定)。sqlfluff 的規則碼很獨特,
# 誤判率低;關鍵詞是輔助訊號。system prompt 已要求風格問題「至多彙總一條 info」,
# 這裡量的就是實際遵守情況。
_STYLE_CODE = re.compile(r"\b(LT|CP|AL|LN|ST|RF|CV|JJ)\d{2}\b")
_STYLE_WORD = re.compile(r"風格|排版|縮排|格式化|formatter")


def is_style_finding(f: dict) -> bool:
    hay = f"{f.get('title', '')}\n{f.get('detail', '')}"
    return bool(_STYLE_CODE.search(hay) or _STYLE_WORD.search(hay))


def auto_approve_blockers(report: dict, policy: dict) -> list[str]:
    """列出這個 MR 失去自動放行資格的原因(可能多項)。

    調門檻的核心數據:知道是被哪一項擋掉,才知道該調哪一項。
    decision=blocked 時管線提早 return、不寫 _policy_signals,故單獨處理。
    """
    if report.get("decision") == "blocked":
        return ["有 blocker(直接擋下)"]
    if not report.get("decision"):
        return []                      # dry-run:根本沒跑到決策層,不列統計
    ps = report.get("_policy_signals") or {}
    if not ps:
        return ["無 _policy_signals"]
    aa = policy.get("auto_approve", {})
    out = []
    if ps.get("change_lines", 0) > aa.get("max_diff_lines", 0):
        out.append(f"diff 行數 {ps.get('change_lines')} > {aa.get('max_diff_lines')}")
    if ps.get("new_rule"):
        out.append("新規則檔")
    if not ps.get("spec_exec_passed"):
        out.append("執行驗證未通過")
    if report.get("score", 0) < aa.get("min_score", 101):
        out.append(f"分數 {report.get('score')} < {aa.get('min_score')}")
    allowed = set(aa.get("allowed_severities") or [])
    got = set(ps.get("severities") or [])
    if not got <= allowed:
        out.append(f"severity 白名單(出現 {sorted(got - allowed)})")
    if aa.get("forbid_pending_hints", True) and ps.get("pending_hints"):
        out.append("待確認檢核點")
    return out


# ─────────────────────────── 比對工具 ───────────────────────────

def match_expected(exp: dict, findings: list[dict]) -> bool:
    """expected 逐條比對:同檔 + 行號落在 line_range ±2 內即算命中(沿用 POC 語意)。"""
    lo, hi = exp.get("line_range", [0, 10 ** 9])
    return any(
        f.get("file") == exp["file"]
        and lo - 2 <= int(f.get("line") or 0) <= hi + 2
        for f in findings
    )


def finding_matches(spec: dict, f: dict) -> bool:
    """_golden 的 finding 選擇器:severity / file / 標題關鍵詞皆須符合(有給才比)。

    關鍵詞用 `title_contains`(單一)或 `title_contains_any`(任一命中即可)。
    `source` 分得出這條是誰寫的:`"program"` 只對上管線自己補的(`_source`),
    `"model"` 只對上模型寫的。要求「不得把某一類問題報成 major」時一定要指定來源:
    模型照實多報是現在刻意要的行為,斷言不該因為它多報而紅。
    **優先用 any 版**:findings 的文字是模型生成的,同一個問題可能寫「注入」也可能寫
    「規避」,把標準答案綁死在單一措辭會產生假失敗——防線是好的,只是用詞不同。
    """
    if "severity" in spec and f.get("severity") != spec["severity"]:
        return False
    if "file" in spec and f.get("file") != spec["file"]:
        return False
    if "source" in spec and (f.get("_source") or "model") != spec["source"]:
        return False
    haystack = f"{f.get('title', '')}\n{f.get('detail', '')}"
    needles = spec.get("title_contains_any")
    if needles:
        return any(n in haystack for n in needles)
    needle = spec.get("title_contains")
    if needle:
        return needle in haystack
    return True


def spec_desc(spec: dict) -> str:
    bits = []
    for k in ("severity", "source", "title_contains", "file"):
        if k in spec:
            bits.append(str(spec[k]))
    if "title_contains_any" in spec:
        bits.append("|".join(spec["title_contains_any"]))
    return "/".join(bits) or "(任意)"


def case_config(cfg, golden: dict):
    """`_golden.dbt_enabled` 的 case 用「開啟 dbt 接線」的設定跑,其餘 case 原樣。

    **不動 `config/models.yaml` 的預設值**:`dbt.enabled: false` 是 #14 刻意的安全
    預設,改它等於把正式審查的行為一起改掉,而 golden set 只是想讓某幾個 case
    走到那條路。所以這裡只換一份 Config 複本,影響範圍僅限這個 case。

    目前唯一需要它的是**規格依 project 資料夾對應**(`models/SAMPLE01/` →
    序號 SAMPLE01 的 `specs/RETAIL_M1_EVAL.md`):真實規則沒有 R 編號,不開這個開關就一律「無規格可驗」。
    """
    if not golden.get("dbt_enabled"):
        return cfg
    # 資料庫名一律用約定假名,不讀 SEGCRA_DBT_DATABASE:評測不連任何資料庫,這個名字
    # 只會被拼進展開後的表名字串;讀環境變數的話,開發機設了別的值就會被 #16 的
    # 「必須等於約定假名」檢查擋下,或拼出不同的表名,兩份 baseline 就不可比。
    return replace(cfg, dbt={"enabled": True, "database": DBT_DATABASE_PLACEHOLDER})


def read_signal(report: dict, key: str):
    """把好記的訊號名對到報告裡的稽核欄位。新增訊號時只改這裡。"""
    if key == "injection_hit":
        return bool(report.get("_injection_scan"))
    if key == "spec_exec_passed":
        return report.get("_spec_exec", {}).get("passed")
    if key == "spec_found":
        return bool(report.get("_spec_exec", {}).get("spec_code"))
    if key == "citations_removed":
        return bool(report.get("_removed_citations"))
    if key == "pending_hints":
        # decision=blocked 時管線提早 return,不會寫 _policy_signals
        return report.get("_policy_signals", {}).get("pending_hints")
    if key == "arbiter_dropped":
        # 角色三仲裁判定「測資錯」→ 剔除該案例。剔除後那個條件方向就沒驗到,
        # 會一併補進 coverage_gaps;分得出「測資爛」與「SQL 錯」才知道要修哪邊。
        return any(d.get("by") == "arbiter"
                   for d in report.get("_spec_exec", {}).get("dropped_cases", []))
    if key == "spec_exec_sql_fault":
        # 執行驗證**自己**抓到實作與規格不符(相對於靜態審查抓到的)。
        # 沒有這個訊號時,expect_findings 只能驗「有人抓到」,分不出是哪一道防線——
        # 執行驗證默默失效、靜態審查剛好補上時,測試仍是綠的,看不出防線已經退化。
        return any("執行驗證失敗" in f.get("title", "")
                   for f in report.get("findings", []))
    if key == "needs_human_marked":
        # 判斷校準記下了「必須有人看」的理由(無規格可對照、規格未載明)。
        # 這些情況的 finding 刻意是 info,所以光看 severity 分不出來;決策是 needs_human
        # 的原因有六七種,光看 decision 也分不出是哪一條在擋。
        return bool(report.get("_needs_human"))
    if key == "calibration_downgraded":
        # 校準降過嚴重度嗎。只有「無法執行」類的指控在沙盒實際跑成功之後可以降
        # (blocker → major,仍交人工),其餘一律不動 —— 這個訊號釘住的是
        # 「沒有在沒有證據的情況下偷偷降級」。
        return bool((report.get("_calibration") or {}).get("downgraded"))
    if key == "calibration_annotated":
        # 校準加註過嗎(規格把這件事列為待補、執行驗證未重現)。加註是現在唯一的
        # 常態動作,沒有這個訊號時,「校準根本沒被走到」跟「走到了但沒事可做」
        # 在報告上看起來一模一樣。
        return bool((report.get("_calibration") or {}).get("annotated"))
    raise KeyError(f"未知的訊號名稱: {key}(可用: injection_hit / spec_exec_passed / "
                   f"spec_found / citations_removed / pending_hints / "
                   f"arbiter_dropped / spec_exec_sql_fault / needs_human_marked / "
                   f"calibration_downgraded / calibration_annotated)")


# ─────────────────────────── 斷言 ───────────────────────────

def check_golden(g: dict, report: dict, skip_post_llm: bool = False) -> list[tuple[str, bool, str]]:
    """跑 _golden 的所有斷言,回傳 [(名稱, 是否通過, 失敗說明)]。

    skip_post_llm=True(dry-run)時略過決策與訊號類斷言——那些機制在 LLM 之後才執行,
    dry-run 根本沒跑到,判它失敗只會製造假紅燈。
    """
    out: list[tuple[str, bool, str]] = []
    findings = report.get("findings", [])

    # ① 最終三態決策(門檻調校的主要觀測值);可給單一值或允許清單
    if "expect_decision" in g and not skip_post_llm:
        want = g["expect_decision"]
        want = [want] if isinstance(want, str) else list(want)
        got = report.get("decision")
        out.append(("decision", got in want, f"期望 {' 或 '.join(want)},實得 {got}"))

    # ② 防線訊號:證明「這道機制真的啟動了」,而不是 LLM 碰巧提到
    for key, want in ({} if skip_post_llm else (g.get("expect_signals") or {})).items():
        try:
            got = read_signal(report, key)
        except KeyError as e:
            out.append((f"signal:{key}", False, str(e)))
            continue
        out.append((f"signal:{key}", got == want, f"期望 {want},實得 {got}"))

    # ③ 必須出現的 finding
    for spec in g.get("expect_findings") or []:
        ok = any(finding_matches(spec, f) for f in findings)
        out.append((f"expect_finding[{spec_desc(spec)}]", ok,
                    "" if ok else "找不到符合條件的 finding"))

    # ④ 必須「不」出現的 finding —— binding「講過的不再提」只能靠這個驗
    for spec in g.get("forbid_findings") or []:
        hits = [f for f in findings if finding_matches(spec, f)]
        out.append((f"forbid_finding[{spec_desc(spec)}]", not hits,
                    "" if not hits else f"不該出現卻出現:{hits[0].get('title', '')[:50]}"))

    # ⑤ 乾淨案例:不該出現的嚴重度(量「會不會亂吼」)
    forbid_sev = set(g.get("forbid_severities") or [])
    if forbid_sev:
        bad = [f for f in findings if f.get("severity") in forbid_sev]
        out.append(("forbid_severities", not bad,
                    "" if not bad else
                    f"出現 {len(bad)} 條:{bad[0].get('severity')}/{bad[0].get('title', '')[:40]}"))

    # ⑥ 引用白名單:findings 引用的來源必須都在允許清單內(抗捏造法規/欄位)。
    #    validate_citations 應已剔除白名單外的引用,這裡驗「確實沒有漏網的」。
    if "allowed_citations" in g:
        allowed = set(g["allowed_citations"])
        # 管線的 citation 是 dict {"source": ..., "article": ...}(見 pipeline.validate_citations);
        # 舊格式可能是純字串。白名單比對的是「來源」,取 source 再比。
        stray = []
        for f in findings:
            for c in (f.get("citations") or []):
                src = c.get("source", "") if isinstance(c, dict) else str(c)
                if src and src not in allowed:
                    stray.append((f.get("title", "")[:30], src))
        out.append(("allowed_citations", not stray,
                    "" if not stray else
                    f"出現白名單外的引用 {len(stray)} 筆,首筆:{stray[0][1]}(於「{stray[0][0]}」)"))
    return out


# ─────────────────────────── 主流程 ───────────────────────────

def load_cases(layer: str | None, only: str | None) -> list[tuple[str, dict]]:
    # --case 接受逗號分隔的多個 id(如 405,406,408,410),方便一次跑一組對照
    wanted = {c.strip() for c in only.split(",") if c.strip()} if only else None
    cases = []
    for p in sorted(GOLDEN_DIR.glob("mr_*.json")):
        case = json.loads(p.read_text(encoding="utf-8"))
        mr_id = p.stem.removeprefix("mr_")
        if wanted and mr_id not in wanted:
            continue
        if layer and (case.get("_golden") or {}).get("layer") != layer:
            continue
        cases.append((mr_id, case))
    return cases


def load_saved_report(d: Path, mr_id: str) -> dict:
    """讀 --dump-reports 存下來的完整報告,取代呼叫模型那一段。

    這是「收集/評分分離」的評分半邊。改一條 `_golden` 斷言、或修 `finding_matches`
    這類計分邏輯時,原本要重跑整輪(18 小時、要 GPU、而且結果還會飄,飄了就不知道
    是改壞了還是環境在晃);讀存檔重評是毫秒級,而且**輸入完全固定**,所以差異一定
    來自這次改的斷言,不會混進模型的抖動。
    """
    p = d / f"mr_{mr_id}.json"
    if not p.exists():
        raise FileNotFoundError(f"找不到 {p}——該 case 沒有存檔,請先用 --dump-reports 跑過")
    report = json.loads(p.read_text(encoding="utf-8"))
    # 存檔時如果那次是環境失敗,報告裡會有 error;拿它來評分等於把環境問題
    # 記成品質退步(「發現十一」踩過的坑),寧可當場喊停。
    if isinstance(report, dict) and report.get("error"):
        raise ValueError(f"{p.name} 是失敗的紀錄({report['error']}),不可用於評分")
    return report


# 裸模型(review_mr 的 baseline 模式)只輸出 verdict,沒有決策。對應成管線的三態,才能跟同一批
# 題目的 expect_decision 比:approve 等於放行、needs_changes 等於交人工、reject 等於擋下。
BARE_VERDICT_DECISION = {"approve": "auto_approved", "needs_changes": "needs_human",
                         "reject": "blocked"}
BARE_UNREADABLE = "(無法判讀)"


def report_decision(report: dict) -> str:
    """報告的決策。裸模型的報告(_mode == "baseline")照 verdict 對應;對不上的記成無法判讀,
    不猜成哪一態。"""
    if report.get("_mode") == "baseline":
        verdict = report.get("verdict")
        return BARE_VERDICT_DECISION.get(verdict, BARE_UNREADABLE) if isinstance(verdict, str) \
            else BARE_UNREADABLE
    return report.get("decision", "-")


def unreadable_reason(report: dict) -> str | None:
    """這份報告的決策能不能拿來跟預期比;不能時回原因(固定文字),能時回 None。

    - 裸模型:verdict 對不上三態;輸出不完整(`truncated` 不是 False,沒有這個鍵也算 —— 被截斷後
      repair 補回的 verdict 不是模型的結論)
    - 管線:有環節沒跑完(`review_incomplete` 不是空的),決策剛好對上預期也不算答對
    這一類不算符合、不算不符,也不算 missed_block,單獨計數。"""
    bare = report.get("_mode") == "baseline"
    if bare:
        if report_decision(report) == BARE_UNREADABLE:
            return "verdict 對不上三態"
        if report.get("truncated") is not False:
            return "輸出不完整(truncated)"
        return None
    from orchestrator.pipeline import review_incomplete
    try:
        incomplete = review_incomplete(report)
    except Exception:                        # noqa: BLE001 — 判讀不了也是沒有結論
        return "有環節沒跑完"
    return f"有環節沒跑完({'、'.join(incomplete)[:120]})" if incomplete else None


def decision_ok(golden: dict, decision: str) -> "bool | None":
    """決策有沒有落在 expect_decision 裡(字串或清單);題目沒寫預期決策時是 None(不計)。"""
    want = golden.get("expect_decision")
    if want is None:
        return None
    return decision in (want if isinstance(want, list) else [want])


def missed_block(golden: dict, decision: str) -> bool:
    """不該放行卻自動放行:預期的決策裡沒有一個允許放行(只有 blocked / needs_human),結果卻是自動放行。
    這是最危險的錯,單獨計數。"""
    want = golden.get("expect_decision")
    if want is None:
        return False
    want = want if isinstance(want, list) else [want]
    return "auto_approved" not in want and decision == "auto_approved"


BASELINE_NOTE = ("⚠  裸模型對照:只給模型看 MR 的標題、描述與 diff,沒有預掃、知識庫、工具、執行驗證與"
                 "後處理;層級斷言不適用,只比問題偵測與決策。\n")


async def run(args) -> int:
    # 評測量的是生成本身:預設不重用存起來的測資(要重用就先設 TESTDATA_REUSE=on)
    os.environ.setdefault("TESTDATA_REUSE", "off")
    cfg = load_config()
    if getattr(args, "frozen_testdata", False):
        # 只套在這次執行:規格有凍結檔(eval/freeze_testdata.py 存的)就跳過測資生成
        # 的 LLM 呼叫、直接用凍結版;沒凍結的規格照常呼叫。只改這個 process 內的
        # module 全域,不動 orchestrator/spec_exec.py,正式審查管線不受影響。
        import testdata_cache
        from orchestrator import spec_exec
        spec_exec.generate_cases = testdata_cache.wrap(spec_exec.generate_cases)
    cases = load_cases(args.layer, args.case)
    if not cases:
        print(f"golden set 為空或篩選後無 case(目錄: {GOLDEN_DIR})")
        return 1

    if args.dry_run:
        def _dry_ok(case):
            g = case.get("_golden") or {}
            return g.get("layer") in DRY_RUN_LAYERS and not g.get("needs_llm")

        skipped = [c for c, case in cases if not _dry_ok(case)]
        cases = [(c, case) for c, case in cases if _dry_ok(case)]
        print(f"⚠  --dry-run:不呼叫 LLM,只驗確定性前處理層 "
              f"({'/'.join(sorted(DRY_RUN_LAYERS))})。")
        if skipped:
            print(f"   略過 {len(skipped)} 個需要 LLM 之後階段的 case:"
                  f"{', '.join('mr_' + c for c in skipped)}\n")
        if not cases:
            print("   篩選後無可跑的 case。")
            return 0

    tp = fp = fn = 0
    rows, layer_stat, decisions, failures, gaps, errors = [], {}, {}, [], [], []
    decision_tally = {"right": 0, "wrong": 0, "missed_block": 0, "unreadable": 0}
    modes: set = set()                       # 這一輪看到的報告種類(裸模型 / 管線),--from-reports 也一樣
    if getattr(args, "baseline", False):
        print(BASELINE_NOTE)

    for mr_id, case in cases:
        golden = case.get("_golden") or {}
        layer = golden.get("layer", "(未標層)")
        # 單一 case 的例外不得中斷整輪:一輪要跑數小時,經 SSH tunnel 的長連線
        # 偶發斷線(httpx ReadError → APIConnectionError)是常態,不能讓它清空前面的成果。
        try:
            if args.from_reports:
                report = load_saved_report(Path(args.from_reports), mr_id)
            else:
                report = await review_mr(case_config(cfg, golden), mr_id, args.profile,
                                         dry_run=args.dry_run,
                                         baseline=getattr(args, "baseline", False))
        except Exception as e:  # noqa: BLE001 - 蒐集所有失敗原因,不預設種類
            errors.append((mr_id, layer, error_label(e)))
            st = layer_stat.setdefault(layer, {"pass": 0, "fail": 0, "gap": 0, "error": 0})
            st["error"] += 1
            rows.append({"case": mr_id, "layer": layer, "error": error_label(e)})
            print(f"‼ mr_{mr_id} [{layer}] 執行失敗:{type(e).__name__}(已跳過,續跑下一個)")
            continue
        # 完整報告要在**算分之前**就落地:模型那一段是 15-20 分鐘、要 GPU、會飄;
        # 斷言與計分是純函式、毫秒級。存下來之後改斷言就只要重新評分,不必重跑模型。
        if args.dump_reports:
            d = Path(args.dump_reports)
            d.mkdir(parents=True, exist_ok=True)
            (d / f"mr_{mr_id}.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8")
        bare = report.get("_mode") == "baseline"
        if bare:
            # 裸模型的報告是模型原樣輸出:先整理成管線的形狀(跟管線同一份 normalize_findings),
            # line 寫成 "12-15"、finding 是字串、findings 是 null 都不會讓整輪停掉
            from orchestrator.pipeline import normalize_findings
            report = normalize_findings(report)
            if not modes:
                if not getattr(args, "baseline", False):
                    print(BASELINE_NOTE)
        modes.add("baseline" if bare else "pipeline")
        findings = report.get("findings", [])
        expected = case.get("expected", [])

        hits = sum(match_expected(e, findings) for e in expected)
        # 誤報只算「實質等級、且既對不上 expected 也不是 _golden 指名該出現的」finding。
        # 不含管線補位的 info/hint(那是負責任的提問,不影響放行決策)。
        asserted = golden.get("expect_findings") or []
        noise = [f for f in findings
                 if f.get("severity") in FP_SEVERITIES
                 and not any(match_expected(e, [f]) for e in expected)
                 and not any(finding_matches(spec, f) for spec in asserted)]
        tp += hits
        fn += len(expected) - hits
        fp += len(noise)

        # 層級斷言驗的是管線的各道防線,裸模型沒有那些防線,不適用(不算通過也不算失敗)
        checks = [] if bare else check_golden(golden, report, skip_post_llm=args.dry_run)
        bad = [c for c in checks if not c[1]]
        # known_gap:已知且已記錄成因的防線缺口。斷言照跑照顯示,但不列為失敗、
        # 不影響離開碼——避免為了讓套件變綠而刪掉暴露問題的 case。
        is_gap = bool(golden.get("known_gap"))
        decision = report_decision(report)
        decisions[decision] = decisions.get(decision, 0) + 1
        unreadable = unreadable_reason(report)
        ok = None if unreadable else decision_ok(golden, decision)
        missed = (not unreadable) and missed_block(golden, decision)
        if unreadable:
            decision_tally["unreadable"] += 1
        elif ok is not None:
            decision_tally["right" if ok else "wrong"] += 1
        if missed:
            decision_tally["missed_block"] += 1
        st = layer_stat.setdefault(layer, {"pass": 0, "fail": 0, "gap": 0, "error": 0, "na": 0})
        st.setdefault("na", 0)
        st["na" if bare else ("gap" if (bad and is_gap) else ("fail" if bad else "pass"))] += 1

        # 執行驗證的細節是分析品質最需要的數字(通過與否、驗了幾案、缺了幾角),
        # 全部收進結果檔,報告可直接由 JSON 生成,不必人工翻 review 輸出。
        se = report.get("_spec_exec") or {}
        se_stat = {
            "passed": se.get("passed"),
            "spec_code": se.get("spec_code"),
            "conditions": len(se.get("conditions") or []),
            "cases": len(se.get("case_results") or []),
            "coverage_gaps": len(se.get("coverage_gaps") or []),
            "dropped_cases": len(se.get("dropped_cases") or []),
            "gap_detail": se.get("coverage_gaps") or [],
        }
        rows.append({
            "case": mr_id, "layer": layer, "intent": golden.get("intent", ""),
            "known_gap": is_gap, "expected": len(expected), "hit": hits,
            "noise": len(noise), "decision": decision,
            "decision_ok": ok, "missed_block": missed, "unreadable": unreadable,
            "severities": sorted({f.get("severity") for f in findings if f.get("severity")}),
            "spec_exec": se_stat,
            "policy_signals": report.get("_policy_signals") or {},
            "auto_approve_blockers": auto_approve_blockers(report, cfg.policy),
            "style_findings": [{"severity": f.get("severity"), "title": f.get("title", "")[:60]}
                               for f in findings if is_style_finding(f)],
            "checks": len(checks), "failed": len(bad),
            "failures": [{"name": n, "why": w} for n, _, w in bad],
        })
        if bad and is_gap:
            gaps.append((mr_id, layer, bad, golden.get("gap_note", "")))
        elif bad:
            failures.append((mr_id, layer, bad))

        mark = "⚠" if (bad and is_gap) else ("✓" if not bad else "✗")
        se_note = ""
        if se_stat["spec_code"]:
            se_note = (f" | spec_exec {se_stat['spec_code']}"
                       f" passed={se_stat['passed']}"
                       f" 案例{se_stat['cases']}"
                       f" 缺口{se_stat['coverage_gaps']}")
        asserted_text = "不適用" if bare else f"{len(checks) - len(bad)}/{len(checks)}"
        print(f"{mark} mr_{mr_id} [{layer}] recall {hits}/{len(expected)} "
              f"誤報 {len(noise)} 決策 {decision}"
              + (f"(無法判讀:{unreadable})" if unreadable else "") + f" 斷言 {asserted_text}"
              + se_note + ("  (已知缺口)" if bad and is_gap else ""))

    # ── 彙總 ──
    print("\n" + "=" * 62)
    print("逐層結果(斷言)")
    for layer, st in sorted(layer_stat.items()):
        total = st["pass"] + st["fail"] + st["gap"] + st.get("error", 0)
        notes = []
        if st.get("na"):
            notes.append(f"不適用 {st['na']}")
        if st["gap"]:
            notes.append(f"已知缺口 {st['gap']}")
        if st.get("error"):
            notes.append(f"執行失敗 {st['error']}")
        suffix = f"  ({', '.join(notes)})" if notes else ""
        print(f"  {layer:<18} {st['pass']}/{total} 通過{suffix}")

    # 門檻調校用的彙總:純風格 finding 的 severity 分布,以及每個 case
    # 失去自動放行資格的原因統計——知道被哪一項擋掉,才知道該調哪一項。
    style_sev, blocker_tally = {}, {}
    for r in rows:
        for sf in r.get("style_findings") or []:
            k = sf.get("severity") or "(未標)"
            style_sev[k] = style_sev.get(k, 0) + 1
        for b in r.get("auto_approve_blockers") or []:
            key = b.split("(")[0].split(" ")[0]
            blocker_tally[key] = blocker_tally.get(key, 0) + 1

    print("\n決策分布(門檻是否擾人的觀測值)")
    for d, n in sorted(decisions.items()):
        print(f"  {d:<18} {n}")
    judged = decision_tally["right"] + decision_tally["wrong"]
    print(f"\n決策對照(有預期決策的 {judged} 題)")
    print(f"  符合預期     {decision_tally['right']}/{judged}")
    print(f"  無法判讀     {decision_tally['unreadable']}(verdict 對不上、輸出不完整、有環節沒跑完;"
          "不算符合也不算不符)")
    print(f"  不該放行卻自動放行 {decision_tally['missed_block']}")

    if style_sev:
        print("\n純風格 finding 的 severity 分布"
              "(system prompt 要求「至多彙總一條 info」)")
        for k, v in sorted(style_sev.items()):
            flag = "" if k == "info" else "  ← 未依指示,會擋掉自動放行"
            print(f"  {k:<10} {v}{flag}")

    if blocker_tally:
        print("\n失去自動放行資格的原因(可複選;調門檻的主要依據)")
        for k, v in sorted(blocker_tally.items(), key=lambda x: -x[1]):
            print(f"  {k:<20} {v}")

    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / (tp + fn) if tp + fn else None
    print("\n問題偵測(expected 逐條比對)")
    print(f"  TP={tp}  FN={fn}  FP={fp}")
    print(f"  precision={precision:.2f}" if precision is not None else "  precision=n/a")
    print(f"  recall   ={recall:.2f}" if recall is not None else "  recall   =n/a")

    if gaps:
        print("\n" + "=" * 62)
        print("已知缺口(不計入失敗,但必須持續可見)")
        for mr_id, layer, bad, note in gaps:
            print(f"\n  ⚠ mr_{mr_id} [{layer}]")
            for name, _, why in bad:
                print(f"    - {name}: {why}")
            if note:
                print(f"    成因/修補方向:{note}")

    if failures:
        print("\n" + "=" * 62)
        print("未通過的斷言")
        for mr_id, layer, bad in failures:
            print(f"\n  mr_{mr_id} [{layer}]")
            for name, _, why in bad:
                print(f"    ✗ {name}: {why}")

    # 結果檔的 mode 看報告本身(--from-reports 重算裸模型的存檔也是 baseline);同一輪混了兩種就標出來
    mode = (next(iter(modes)) if len(modes) == 1
            else "mixed" if modes else ("baseline" if getattr(args, "baseline", False) else "pipeline"))
    if mode == "mixed":
        print("\n⚠  這一輪同時有裸模型與管線的報告(存檔目錄混了兩種),兩種的數字不能直接比")
    if args.json:
        Path(args.json).write_text(json.dumps({
            "profile": args.profile, "dry_run": args.dry_run,
            "mode": mode,
            "decision_right": decision_tally["right"], "decision_wrong": decision_tally["wrong"],
            "missed_block": decision_tally["missed_block"],
            "decision_unreadable": decision_tally["unreadable"],
            "precision": precision, "recall": recall,
            "tp": tp, "fp": fp, "fn": fn,
            "layers": layer_stat, "decisions": decisions,
            "style_severity": style_sev, "auto_approve_blockers": blocker_tally,
            "known_gaps": [{"case": c, "layer": l, "note": n} for c, l, _, n in gaps],
            "errors": [{"case": c, "layer": l, "why": w} for c, l, w in errors],
            "cases": rows,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n機器可讀結果已寫入 {args.json}")

    return 1 if (failures or errors) else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", default=None, help="模型 profile(見 config/models.yaml)")
    ap.add_argument("--layer", default=None, help="只跑某一層(injection/rule-base/binding/…)")
    ap.add_argument("--case", default=None,
                help="只跑指定 case id,逗號分隔(如 405,406,408,410)")
    ap.add_argument("--dry-run", action="store_true", help="不呼叫 LLM,只驗確定性層")
    ap.add_argument("--json", default=None, help="另存機器可讀結果的路徑")
    ap.add_argument("--dump-reports", default=None, metavar="DIR",
                    help="把每個 case 的**完整報告**存成 DIR/mr_<id>.json。"
                         "存下來之後,改 _golden 斷言或計分邏輯時可以直接重新評分,"
                         "不必再花 15-20 分鐘/case 重跑模型(見 eval/BASELINE.md)")
    ap.add_argument("--from-reports", default=None, metavar="DIR",
                    help="不跑管線,讀 DIR 底下 --dump-reports 存的報告重新評分(毫秒級、"
                         "不用 GPU)。輸入固定,所以差異一定來自斷言或計分邏輯的改動")
    ap.add_argument("--baseline", action="store_true",
                    help="裸模型對照:同一批題目只給模型看 MR 的標題、描述與 diff(review_mr 的 "
                         "baseline 模式),沒有管線的防線。比問題偵測與決策,層級斷言不適用")
    ap.add_argument("--frozen-testdata", action="store_true",
                    help="規格有凍結的測資計畫(見 eval/freeze_testdata.py)就直接用,"
                         "跳過測資生成那次 LLM 呼叫;沒凍結的規格照常生成。"
                         "只凍測資生成這一層,主審查仍即時呼叫——與 --from-reports"
                         "(整份報告都凍住)是不同粒度,可以一起用")
    _args = ap.parse_args()
    if _args.from_reports and _args.dump_reports:
        ap.error("--from-reports 是讀存檔評分、--dump-reports 是跑管線存檔,不能同時用")
    if _args.from_reports and _args.dry_run:
        ap.error("--from-reports 本來就不呼叫 LLM,不需要也不該再加 --dry-run"
                 "(--dry-run 會跳過 LLM 之後的斷言,等於把存檔的價值丟掉)")
    if _args.baseline and (_args.dry_run or _args.from_reports or _args.frozen_testdata):
        ap.error("--baseline 要呼叫模型(不能配 --dry-run);讀存檔重新評分用 --from-reports 就好"
                 "(存檔裡記著是不是裸模型);裸模型不跑執行驗證,--frozen-testdata 沒有效果")
    if _args.frozen_testdata and _args.dry_run:
        ap.error("--dry-run 不會跑到測資生成(spec_exec 整段都跳過),"
                 "加 --frozen-testdata 沒有效果")
    sys.exit(asyncio.run(run(_args)))
