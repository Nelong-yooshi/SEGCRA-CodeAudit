"""測資生成的結構路徑:模型只把規格填成結構,資料與預期值全部由程式產生。

為什麼(實驗與數字見審查判例雛形的那次 review):模型產生是模型讀規格、逐筆寫出測資與預期值。
大規則一次生不完(RETAIL_M1_EVAL 約 70 分鐘、覆蓋不完整),剩下的錯幾乎都是模型自己算錯
數字。改成模型只做一件事——判斷規格放不放得進結構、放得進就填一份結構——資料由這裡的
產生器窮舉(條件真假、門檻邊界、每條排除條件、清單裡每個代碼、NULL 語意、時間窗外與兩端…),
**預期值由這裡的評估器照結構算**,不問模型。

流程:
  1. `extract`(呼叫模型一次)→ 結構(IR)
  2. `validate`(確定性):欄位、運算、引用都要對得上資料表定義;結構裡的門檻數字與代碼
     都要在規格原文出現過。只抓得到「結構寫了、原文沒有」(抄錯的數字、多出來的代碼);
     **原文有、結構漏掉的抓不到**(整支分支、一個條件、一條篩選),「含兩端」抽成「不含兩端」
     這種語意錯也抓不到,要靠人對照報告附的結構與規格
  3. `build_plan`(確定性)→ spec_exec 的測資計畫,`generation` 標成 `structure`

產生器以 review 附的雛形(scriptgen2)為基礎改寫:亂數種子由規格內容決定,同一份規格
每次產生同一份測資;找不到能讓結果翻轉的要素列成覆蓋缺口。

結構表達不了的規格(join 其他表、從別的表算出來的欄位、逐筆輸出、跨多日累計、排名…)由模型
標 `supported: false`,呼叫端改用模型產生(見 spec_exec.generate_cases)。
"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import random
import re
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation

from .config import env_int

# 時間窗:跟 spec_exec.WIN_START / WIN_END 同一天(tests 鎖住兩邊一致)
DAY = dt.date(2026, 6, 1)
START = dt.datetime(2026, 6, 1)
END = dt.datetime(2026, 6, 2)

GENERATION_STRUCTURE = "structure"

CLASS_OPS = frozenset({"in", "eq", "gt", "ge", "ne_null_ok", "not_contains_null_ok", "not_blank",
                       "ranges_any"})
METRIC_KINDS = frozenset({"count", "sum", "last", "ratio"})
COND_OPS = frozenset({"between", "eq", "le", "ge", "lt", "gt"})
WINDOW_KINDS = frozenset({"halfopen", "date_eq"})
# 一份結構最多幾個類別、指標、分支、每支幾個條件:模型輸出異常時不要讓產生器跑不完
MAX_CLASSES, MAX_METRICS, MAX_BRANCHES, MAX_CONDS = 12, 30, 12, 20


def D(x) -> Decimal:
    return x if isinstance(x, Decimal) else Decimal(str(x))


# ─────────────────── 小工具 ───────────────────

def _hhmmss(v) -> bool:
    return (isinstance(v, str) and len(v) == 6 and v.isdigit()
            and int(v[:2]) < 24 and int(v[2:4]) < 60 and int(v[4:]) < 60)


def _t2s(v: str) -> int:
    return int(v[:2]) * 3600 + int(v[2:4]) * 60 + int(v[4:])


def _s2t(n: int) -> str:
    n %= 86400
    return f"{n // 3600:02d}{n % 3600 // 60:02d}{n % 60:02d}"


def _decimals(typ: str) -> int:
    """欄位型別放得下幾位小數:金額與餘額的最小單位照這個,整數欄位就產生整數,放得下小數就用小數測。"""
    typ = (typ or "").upper()
    m = re.match(r"(?:DECIMAL|NUMERIC|DEC)\b(?:\s*\(\s*\d+\s*(?:,\s*(\d+)\s*)?\))?", typ)
    if m:
        return int(m.group(1) or 0)
    if re.match(r"(?:SMALL)?MONEY\b", typ):
        return 4
    if re.match(r"(?:FLOAT|REAL|DOUBLE)\b", typ):
        return 2                             # 沒有固定位數,用到分
    return 0


def _unit(ir: dict) -> Decimal:
    return Decimal(1) / (10 ** ir.get("amount_decimals", 0))


def _step_of(v, ir: dict):
    if _hhmmss(v):
        return 1
    return _unit(ir) if "." in str(v) else Decimal(1)


def _shift(v, k: int, ir: dict):
    """v 往外移 k 格(時間一秒、數字最小單位)。"""
    if _hhmmss(v):
        return _s2t(_t2s(v) + k)
    return D(v) + _step_of(v, ir) * k


def ddl_columns(ddl: str) -> dict:
    """CREATE TABLE 的 {欄位名: 型別(大寫)},照定義的順序。"""
    m = re.search(r"\((.*)\)", ddl, re.S)
    if m is None:
        return {}
    out, depth, cur = {}, 0, ""

    def add(text):
        parts = text.split()
        if parts:
            out[parts[0].strip("[]")] = " ".join(parts[1:]).upper().replace("[", "").replace("]", "")
    for ch in m.group(1):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            add(cur)
            cur = ""
        else:
            cur += ch
    add(cur)
    return out


def ddl_table(ddl: str) -> str | None:
    m = re.match(r"\s*CREATE\s+TABLE\s+(?:\[?\w+\]?\.)?\[?(\w+)\]?", ddl, re.I)
    return m.group(1) if m else None


def _blank(v) -> bool:
    return v is None or (isinstance(v, str) and v.strip() == "")


# ─────────────────── 評估器:預期值由這裡算 ───────────────────

def _ranges(arg, cls, i, pert):
    rs = [list(x) for x in arg]
    for key, f in (("range_shrink", 1), ("range_widen", -1)):
        p = pert.get(key)
        if p and p[:2] == (cls, i):
            j, side = p[2], p[3]
            k = 0 if side == "lo" else 1
            rs[j][k] = _shift(rs[j][k], f if side == "lo" else -f, {})
    drop = pert.get("drop_range")
    if drop and drop[:2] == (cls, i):
        rs = [r for k, r in enumerate(rs) if k != drop[2]]
    return rs


def _cmp_in(v, lo, hi) -> bool:
    if isinstance(lo, str) or isinstance(v, str):
        return str(lo) <= str(v) <= str(hi)
    return D(lo) <= D(v) <= D(hi)


def _pred_ok(cls, i, pred, row, pert) -> bool:
    col, op, arg = pred
    if (cls, i) in pert.get("ignore_pred", ()):
        return True
    v = row.get(col)
    flip = (cls, i) in pert.get("strict_flip", ())
    if op == "in":
        allowed = set(arg)
        drop = pert.get("drop_in")
        if drop and drop[:2] == (cls, i):
            allowed.discard(drop[2])
        return v in allowed
    if op == "eq":
        return v == arg
    if op == "gt":
        return v is not None and (D(v) >= D(arg) if flip else D(v) > D(arg))
    if op == "ge":
        return v is not None and (D(v) > D(arg) if flip else D(v) >= D(arg))
    if op == "ne_null_ok":
        if v is None:
            return (cls, i) not in pert.get("null_strict", ())
        return v != arg
    if op == "not_contains_null_ok":
        if v is None:
            return (cls, i) not in pert.get("null_strict", ())
        return arg not in v
    if op == "not_blank":
        return v is not None and v != ""
    if op == "ranges_any":
        return v is not None and any(_cmp_in(v, lo, hi) for lo, hi in _ranges(arg, cls, i, pert))
    raise ValueError(op)


def _in_window(ir, row, pert) -> bool:
    w, mode = ir["window"], pert.get("window")
    if mode == "ignore":
        return True
    v = row[w["col"]]
    if w["kind"] == "halfopen":
        s, e = (START, END) if isinstance(v, dt.datetime) else (DAY, DAY + dt.timedelta(days=1))
        lo = v > s if mode == "excl_start" else v >= s
        hi = v <= e if mode == "incl_end" else v < e
        return lo and hi
    return v == DAY


def _amt(ir, row, col=None) -> Decimal:
    return D(row[col or ir.get("amount_col", "amount")])


def metrics(ir: dict, rows: list, pert: dict | None = None) -> dict:
    pert = pert or {}
    member = {c: [r for r in rows if all(_pred_ok(c, i, p, r, pert) for i, p in enumerate(ps))]
              for c, ps in ir["classes"].items()}
    m = {}
    for name, spec in ir["metrics"].items():
        if spec[0] == "count":
            m[name] = Decimal(len(member[spec[1]]))
        elif spec[0] == "sum":
            m[name] = sum((_amt(ir, r) for r in member[spec[1]]), Decimal(0))
        elif spec[0] == "last":
            order = ir["order_cols"][-1:] if pert.get("order_ts_only") else ir["order_cols"]
            last = max(rows, key=lambda r: tuple(r[c] for c in order))
            m[name] = _amt(ir, last, ir["balance_col"])
    for name, spec in ir["metrics"].items():
        if spec[0] == "ratio":
            num, den = m[spec[1]], m[spec[2]]
            if den == 0:
                m[name] = Decimal(0)
            else:
                raw = num / den
                m[name] = raw if pert.get("ratio_no_round") else raw.quantize(Decimal("0.01"), ROUND_HALF_UP)
    return m


def cond_ok(m: dict, c) -> bool:
    name, op, *a = c
    v = m[name]
    return {"between": lambda: D(a[0]) <= v <= D(a[-1]), "eq": lambda: v == D(a[0]),
            "le": lambda: v <= D(a[0]), "ge": lambda: v >= D(a[0]),
            "lt": lambda: v < D(a[0]), "gt": lambda: v > D(a[0])}[op]()


def _group_cols(ir) -> list:
    return list(ir.get("group_by") or [ir.get("acct_col", "account_id")])


def evaluate(ir: dict, case: dict, pert: dict | None = None):
    """這個案例照結構會不會命中:(命中與否, {分組: {分支: 成立與否}})。"""
    pert = pert or {}
    acct_col = ir.get("acct_col", "account_id")
    gcols = [c for c in _group_cols(ir) if c != pert.get("group_drop")]
    groups: dict = {}
    for r in case["rows"]:
        if not _in_window(ir, r, pert):
            continue
        if ir.get("blank_excluded") and not pert.get("ignore_blank") and _blank(r[acct_col]):
            continue
        day = None
        if pert.get("window") == "ignore" and pert.get("group_by_day"):
            v = r[ir["window"]["col"]]
            day = v.date() if isinstance(v, dt.datetime) else v
        groups.setdefault((day, r[acct_col]) + tuple(r[c] for c in gcols if c != acct_col), []).append(r)
    per, out = {}, False
    for key, rs in groups.items():
        m = metrics(ir, rs, pert)
        br = {b["id"]: all(cond_ok(m, c) for c in b["conds"]) for b in ir["branches"]}
        per[key] = br
        if not any(br.values()):
            continue
        ej = ir.get("earlyjob")
        off = pert.get("ej_offset", ej["offset_days"] if ej else None)
        if ej and off is not None and any(
                e["account_id"] == key[1] and e["table_date"] == DAY + dt.timedelta(days=off)
                for e in case["ej"]):
            continue
        out = True
    return out, per


# ─────────────────── 產生器 ───────────────────

def _step(ir, name) -> Decimal:
    kind = ir["metrics"][name][0]
    if kind == "count":
        return Decimal(1)
    if kind == "ratio":
        return Decimal("0.01")
    if kind == "last":
        return Decimal(1) / (10 ** ir.get("balance_decimals", 0))
    return _unit(ir)


def _intersect(a, b):
    """兩個範圍 (下限, 上限或 None=沒有上限) 的交集;沒有交集回 None。"""
    lo = max(a[0], b[0])
    his = [h for h in (a[1], b[1]) if h is not None]
    hi = min(his) if his else None
    return None if hi is not None and hi < lo else (lo, hi)


# 比例四捨五入到小數 2 位:顯示成 r 的原始值在 r ± 0.005 之內
_ROUND = Decimal("0.005")


class Gen:
    def __init__(self, ir: dict, seed: int):
        self.notes: list = []                # 條件組合的說明(報告看)
        self.made_tries = 0
        self.unrun: list = []                # 沒跑的條件組合(覆蓋缺口)
        self.ir, self.rng = ir, random.Random(seed)
        self.n = 0
        self.seq = 0
        self.types = ddl_columns(ir["ddl"][0])
        # 小數位數只照資料表定義(不看結構裡有沒有寫)
        ir["amount_decimals"] = _decimals(self.types.get(ir.get("amount_col", "amount"), ""))
        ir["balance_decimals"] = _decimals(self.types.get(ir.get("balance_col") or "", ""))
        self.cols = ir.get("cols") or list(self.types)
        self.acct_col = ir.get("acct_col", "account_id")
        self.gcols = _group_cols(ir)
        self.base_metrics = [k for k, v in ir["metrics"].items() if v[0] != "ratio"]
        self.ratio_metrics = {k: v for k, v in ir["metrics"].items() if v[0] == "ratio"}
        thr: dict = {}
        for b in ir["branches"]:
            for name, _op, *a in b["conds"]:
                thr.setdefault(name, []).extend(D(x) for x in a)
        self.thr = thr
        self.max_amt = max([x for k, xs in thr.items() if ir["metrics"][k][0] == "sum" for x in xs]
                           or [Decimal(100000)])

    def broad(self, name):
        kind = self.ir["metrics"][name][0]
        if kind == "count":
            return Decimal(0), Decimal(5)
        if kind == "last":
            return Decimal(0), Decimal(50000)
        if kind == "ratio":
            return Decimal(0), Decimal(3)
        return Decimal(0), self.max_amt * 2

    def width(self, name, lo, hi):
        return max(hi - lo, abs(hi) * Decimal("0.5"), _step(self.ir, name) * 5)

    def t_iv(self, c):
        name, op, *a = c
        a = [D(x) for x in a]
        s = _step(self.ir, name)
        if op == "between":
            return a[0], a[-1]
        if op == "eq":
            return a[0], a[0]
        if op == "le":
            return Decimal(0), a[0]
        if op == "lt":
            return Decimal(0), a[0] - s
        if op == "gt":
            return a[0] + s, a[0] + self.width(name, a[0], a[0])
        return a[0], a[0] + self.width(name, a[0], a[0])

    def f_ivs(self, c):
        name, op, *a = c
        a = [D(x) for x in a]
        s = _step(self.ir, name)
        lo, hi = (a[0], a[-1]) if op == "between" else (a[0], a[0])
        w = self.width(name, lo, hi)
        out = []
        if op in ("between", "eq", "ge") and lo - s >= 0:
            out.append((max(Decimal(0), lo - w), lo - s))
        if op == "gt":
            out.append((max(Decimal(0), lo - w), lo))
        if op in ("between", "eq", "le"):
            out.append((hi + s, hi + w))
        if op == "lt":
            out.append((hi, hi + w))
        return out

    def ranges(self, c, truth: bool) -> list:
        """條件成立(或不成立)時指標的取值範圍,每一側一個,不截斷:(下限, 上限),上限 None 是沒有
        上限。端點落在指標的最小單位上(指標都不是負的)。"""
        name, op, *a = c
        s = _step(self.ir, name)
        a = [D(x) for x in a]

        def up(x):
            return (x / s).to_integral_value(ROUND_CEILING) * s

        def down(x):
            return (x / s).to_integral_value(ROUND_FLOOR) * s
        lo, hi = a[0], a[-1]
        below, above = (Decimal(0), up(lo) - s), (down(hi) + s, None)      # 比下限小、比上限大
        t, f = {"between": ([(up(lo), down(hi))], [below, above]),
                "eq": ([(up(lo), down(lo))], [below, above]),
                "le": ([(Decimal(0), down(hi))], [above]),
                "lt": ([below], [(up(lo), None)]),
                "ge": ([(up(lo), None)], [below]),
                "gt": ([above], [(Decimal(0), down(hi))])}[op]
        out = [(max(x, Decimal(0)), y) for x, y in (t if truth else f)]
        return [(x, y) for x, y in out if y is None or y >= x]

    def needs_negative(self, c, truth: bool) -> bool:
        """這一側只有負數才成立,而這個指標(總額、餘額)實際上可以是負的。"""
        return self.ir["metrics"][c[0]][0] in ("sum", "last") and not self.ranges(c, truth)

    def branch_true(self, b) -> dict | None:
        """這支分支全部條件成立時各指標的範圍;同一個指標的多個條件取交集,沒有交集回 None。"""
        want = {}
        for c in b["conds"]:
            got = [x for r in self.ranges(c, True)
                   if (x := _intersect(want.get(c[0], (Decimal(0), None)), r)) is not None]
            if not got:
                return None
            want[c[0]] = got[0]
        return {k: self.finite(k, v) for k, v in want.items()}

    def finite(self, name, rng):
        lo, hi = rng
        return (lo, hi) if hi is not None else (lo, lo + self.width(name, lo, lo))

    def tighten(self, want: dict) -> dict | None:
        """範圍互相牽動的收窄:比例與它的分子分母、同一個類別的筆數與總額。確定矛盾回 None;
        收窄之後沒有上限的才截成有限的(先截會把做得出來的截掉)。"""
        ir, w = self.ir, dict(want)
        free = (Decimal(0), None)

        def put(name, lo=None, hi=None):
            s = _step(ir, name)
            lo = None if lo is None else (D(lo) / s).to_integral_value(ROUND_CEILING) * s
            hi = None if hi is None else (D(hi) / s).to_integral_value(ROUND_FLOOR) * s
            got = _intersect(w.get(name, free), (max(lo or Decimal(0), Decimal(0)), hi))
            if got is None:
                return False
            if got != free:
                w[name] = got
            return True
        for _ in range(4):
            for rn, (_, num, den) in self.ratio_metrics.items():
                if rn not in w:
                    continue
                rlo, rhi = w[rn]
                (nlo, nhi), (dlo, dhi) = w.get(num, free), w.get(den, free)
                if rlo <= 0 and dlo <= 0:
                    continue                 # 分母可以是 0(比例就是 0):分子分母之間沒有限制
                if rlo > 0 and not put(den, lo=_step(ir, den)):
                    return None              # 比例大於 0,分母一定不是 0
                raw_lo = max(rlo - _ROUND, Decimal(0))
                if not put(num, lo=raw_lo * dlo,
                           hi=None if rhi is None or dhi is None else (rhi + _ROUND) * dhi):
                    return None
                if not put(den, lo=None if rhi is None else nlo / (rhi + _ROUND),
                           hi=None if nhi is None or raw_lo == 0 else nhi / raw_lo):
                    return None
            for cls, preds in ir["classes"].items():
                cnt = next((k for k, v in ir["metrics"].items() if tuple(v[:2]) == ("count", cls)), None)
                sm = next((k for k, v in ir["metrics"].items() if tuple(v[:2]) == ("sum", cls)), None)
                if cnt is None or sm is None:
                    continue
                amt = ir.get("amount_col", "amount")
                each = next((D(a) for c, op, a in preds if c == amt and op in ("gt", "ge")), Decimal(0))
                n, total = w.get(cnt, free), w.get(sm, free)
                if n[1] == 0 and not put(sm, hi=0):
                    return None              # 沒有任何一筆,總額就是 0
                if total[0] > 0 and not put(cnt, lo=1):
                    return None              # 總額大於 0,至少有一筆
                if each > 0 and n[0] > 0 and not put(sm, lo=each * n[0]):
                    return None              # 每一筆至少這麼多
                if each > 0 and total[1] is not None and not put(cnt, hi=total[1] / each):
                    return None              # 總額只裝得下這麼多筆
        return {k: self.finite(k, v) for k, v in w.items()}

    def points(self, c):
        name, op, *a = c
        a = [D(x) for x in a]
        s = _step(self.ir, name)
        pts = {"between": [(a[0], True), (a[-1], True), (a[0] - s, False), (a[-1] + s, False)],
               "eq": [(a[0], True), (a[0] - s, False), (a[0] + s, False)],
               "le": [(a[0], True), (a[0] + s, False)], "ge": [(a[0], True), (a[0] - s, False)],
               "lt": [(a[0] - s, True), (a[0], False)], "gt": [(a[0] + s, True), (a[0], False)]}[op]
        return [(v, t) for v, t in pts if v >= 0]

    def sample(self, lo, hi, step):
        units = int((hi - lo) / step)
        return lo + step * self.rng.randint(0, max(units, 0))

    def acct(self):
        self.n += 1
        t = self.types.get(self.acct_col, "")
        return 1000 + self.n if "INT" in t else f"A{1000 + self.n}"

    def key_values(self):
        return {c: f"K{self.rng.randint(10000, 99999)}" for c in self.gcols if c != self.acct_col}

    def _time(self, used):
        while True:
            s = self.rng.randint(1, 86399)
            if s not in used:
                used.add(s)
                return START + dt.timedelta(seconds=s)

    def default(self, col, t):
        typ = self.types.get(col, "")
        dom = (self.ir.get("domains") or {}).get(col)
        if dom:
            return self.rng.choice(dom)
        if "BIGINT" in typ or typ.startswith("INT"):
            self.seq += 1
            return self.seq
        if typ.startswith("DATETIME"):
            return t
        if typ.startswith("DATE"):
            return t.date()
        if re.match(r"DEC|NUMERIC|(?:SMALL)?MONEY|FLOAT|REAL", typ):
            return Decimal(self.rng.randint(2000, 200000))
        if "CHAR(6)" in typ and "TIME" in col.upper():
            return t.strftime("%H%M%S")
        m = re.search(r"\((\d+)\)", typ)
        width = int(m.group(1)) if m else 10
        return ("V" + str(self.rng.randint(10 ** 5, 10 ** 6 - 1)))[:width]

    def sat_value(self, col, op, arg):
        rng, dom = self.rng, (self.ir.get("domains") or {}).get(col) or []
        if op == "in":
            return rng.choice(arg)
        if op == "eq":
            return arg
        if op == "ne_null_ok":
            return rng.choice([v for v in dom if v != arg] or [None])
        if op == "not_contains_null_ok":
            return rng.choice([v for v in dom if v is None or arg not in v] or [None])
        if op == "ranges_any":
            lo, hi = rng.choice(arg)
            if _hhmmss(lo):
                return _s2t(rng.randint(_t2s(lo), _t2s(hi)))
            return self.sample(D(lo), D(hi), _step_of(lo, self.ir))
        return None

    def violating(self, cls, i, edge):
        col, op, arg = self.ir["classes"][cls][i]
        rng = self.rng
        dom = (self.ir.get("domains") or {}).get(col) or []
        same_col = [a for ps in self.ir["classes"].values() for c, _o, a in ps if c == col]
        if op == "in":
            pool = [v for v in dom if v not in arg]
            pool = pool or [v for a in same_col for v in (a if isinstance(a, list) else [a]) if v not in arg]
            return rng.choice(pool or ["ZZ9"])
        if op == "eq":
            pool = [v for v in dom if v != arg] or [a for a in same_col if not isinstance(a, list) and a != arg]
            return rng.choice(pool or ["Z"])
        if op == "ne_null_ok":
            return arg
        if op == "not_contains_null_ok":
            return rng.choice([v for v in dom if v and arg in v] or [f"{arg}X"])
        if op == "not_blank":
            return rng.choice([None, ""])
        s = _unit(self.ir)
        if op == "gt":
            return D(arg) if edge else self.sample(s, D(arg), s)
        if op == "ge":
            return D(arg) - s if edge else self.sample(s, D(arg) - s, s)
        if op == "ranges_any":
            ends = [(lo, -1) for lo, _ in arg] + [(hi, 1) for _, hi in arg]
            v = None
            for _ in range(50):
                if edge:
                    v, k = rng.choice(ends)
                    v = _shift(v, k, self.ir)
                else:
                    lo = arg[0][0]
                    v = _s2t(rng.randint(0, 86399)) if _hhmmss(lo) else D(lo) * rng.randint(0, 3)
                if not any(_cmp_in(v, a, b) for a, b in arg):
                    return v
            return v
        raise ValueError(op)

    def violating_all(self, cls, i):
        """這條謂詞所有「本質上不同」的違反值(例如不可空白:NULL 與空字串各一)。"""
        _col, op, _arg = self.ir["classes"][cls][i]
        if op == "not_blank":
            return [None, ""]
        return [self.violating(cls, i, edge=True)]

    def row(self, acct, cls=None, amount=None, violate=None, used=None, when=None, key=None):
        ir, rng = self.ir, self.rng
        used = used if used is not None else set()
        t = when or self._time(used)
        tt = t if isinstance(t, dt.datetime) else dt.datetime.combine(t, dt.time(12))
        r = {c: self.default(c, tt) for c in self.cols}
        r[self.acct_col] = acct
        for k, v in (key or {}).items():
            r[k] = v
        wcol = ir["window"]["col"]
        r[wcol] = tt if self.types.get(wcol, "").startswith("DATETIME") else tt.date()
        if ir["window"]["kind"] == "date_eq" and "posted_date" in r:
            r["posted_date"] = r[wcol]
        bal = ir.get("balance_col")
        if bal and bal in r:
            r[bal] = Decimal(rng.randint(2000, 200000))
        amt_col = ir.get("amount_col", "amount")
        r[amt_col] = amount if amount is not None else Decimal(rng.randint(1001, 50000))
        if cls:
            for i, (col, op, arg) in enumerate(ir["classes"][cls]):
                if violate is not None and violate[0] == i:
                    r[col] = violate[1]
                elif col == amt_col or col in (key or {}):
                    continue
                else:
                    v = self.sat_value(col, op, arg)
                    if v is not None or op in ("ne_null_ok", "not_contains_null_ok"):
                        r[col] = v
        return r

    def split(self, total, n, min_each):
        s = _unit(self.ir)
        if n == 0:
            return [] if total == 0 else None
        if total < min_each * n:
            return None
        rest = int((total - min_each * n) / s)
        cuts = sorted(self.rng.randint(0, rest) for _ in range(n - 1))
        parts = [b - a for a, b in zip([0] + cuts, cuts + [rest])]
        return [min_each + s * p for p in parts]

    def synth(self, vals):
        ir, rng = self.ir, self.rng
        acct, used, rows, key = self.acct(), set(), [], self.key_values()
        s = _unit(ir)
        amt_col = ir.get("amount_col", "amount")
        for cls, preds in ir["classes"].items():
            cnt = next((k for k, v in ir["metrics"].items() if tuple(v[:2]) == ("count", cls)), None)
            sm = next((k for k, v in ir["metrics"].items() if tuple(v[:2]) == ("sum", cls)), None)
            total = vals.get(sm, Decimal(0)) if sm else None
            gt = next((D(a) + s for c, op, a in preds if c == amt_col and op == "gt"), None)
            ge = next((D(a) for c, op, a in preds if c == amt_col and op == "ge"), None)
            min_each = gt if gt is not None else ge if ge is not None else s
            if cnt:
                n = int(vals[cnt])
            elif total:
                n = max(1, min(rng.randint(1, 4), int(total / min_each)))
            else:
                n = 0
            if total is None:
                amounts = [max(min_each, Decimal(rng.randint(1001, 50000))) for _ in range(n)]
            else:
                amounts = self.split(total, n, min_each)
                if amounts is None:
                    return None
            rows += [self.row(acct, cls, a, used=used, key=key) for a in amounts]
        if not rows:
            rows.append(self.row(acct, None, used=used, key=key))
        last = next((k for k, v in ir["metrics"].items() if v[0] == "last"), None)
        return {"subject": acct, "key": key, "rows": rows, "ej": [], "eod": vals.get(last), "used": used}

    def fix_eod(self, case):
        if case.get("eod") is None or not self.ir.get("order_cols"):
            return
        rs = [r for r in case["rows"] if r[self.acct_col] == case["subject"] and _in_window(self.ir, r, {})]
        if rs:
            last = max(rs, key=lambda r: tuple(r[c] for c in self.ir["order_cols"]))
            last[self.ir["balance_col"]] = case["eod"]

    def make_counted(self, want, tries):
        """make,另外回傳用掉幾次。"""
        self.made_tries = 0
        return self.make(want, tries), self.made_tries

    def make(self, want, tries=400, require=None):
        ir = self.ir
        for _ in range(tries):
            self.made_tries += 1
            vals = {}
            for name in self.base_metrics:
                lo, hi = want.get(name) or self.broad(name)
                vals[name] = self.sample(lo, hi, _step(ir, name))
            ok = True
            for rn, (_, num, den) in self.ratio_metrics.items():
                if rn not in want:
                    continue
                rlo, rhi = want[rn]
                dv = vals[den]
                if dv == 0:
                    ok = rlo <= 0 <= rhi
                    continue
                nlo, nhi = want.get(num) or self.broad(num)
                lo2 = max(nlo, (rlo - Decimal("0.005")) * dv)
                hi2 = min(nhi, (rhi + Decimal("0.0049")) * dv)
                if lo2 > hi2:
                    ok = False
                    break
                vals[num] = self.sample(lo2.quantize(_step(ir, num)), hi2, _step(ir, num))
            if not ok:
                continue
            case = self.synth(vals)
            if case is None:
                continue
            self.fix_eod(case)
            m = metrics(ir, [r for r in case["rows"] if _in_window(ir, r, {})])
            if not all(D(lo) <= m[k] <= D(hi) for k, (lo, hi) in want.items()):
                continue
            if self.ratio_metrics and self._tie(case):
                continue
            if require and not require(case):
                continue
            return case
        return None

    def _tie(self, case):
        m = metrics(self.ir, [r for r in case["rows"] if _in_window(self.ir, r, {})], {"ratio_no_round": True})
        return any((m[rn] * 1000) % 10 == 5 for rn in self.ratio_metrics)

    def noise(self, case):
        ir, rng = self.ir, self.rng
        acct, key = case["subject"], case["key"]
        for _ in range(rng.randint(0, 2)):
            cls = rng.choice(list(ir["classes"]))
            i = rng.randrange(len(ir["classes"][cls]))
            case["rows"].append(self.row(acct, cls, violate=(i, self.violating(cls, i, edge=False)),
                                         used=case["used"], key=key))
        if rng.random() < 0.3:
            for _ in range(rng.randint(1, 2)):
                cls = rng.choice(list(ir["classes"]))
                when = START + dt.timedelta(days=rng.choice([-1, 1]), seconds=rng.randint(1, 86399))
                case["rows"].append(self.row(acct, cls, when=when, key=key))
        if ir.get("earlyjob") and rng.random() < 0.3:
            case["ej"].append({"account_id": acct,
                               "table_date": DAY + dt.timedelta(days=rng.choice([-2, -1, 0]))})
        if ir.get("blank_excluded") and rng.random() < 0.1:
            blank = rng.choice(["", "   ", None])
            for r in case["rows"]:
                r[self.acct_col] = blank
            for e in case["ej"]:
                e["account_id"] = blank
        self.fix_eod(case)
        return case


def _other_branches_false(gen: Gen, b: dict):
    def ok(case):
        _, per = evaluate(gen.ir, case)
        return all(not v for br in per.values() for k, v in br.items() if k != b["id"])
    return ok


# 一支分支的條件真假組合:2^條件數 不超過這個數就跑完整組合,超過改用兩兩組合(任兩個條件的四種
# 真假搭配都至少出現一次)。沒跑的組合是覆蓋缺口(執行驗證不算通過)
MAX_FULL_COMBINATIONS = env_int("SPEC_EXEC_MAX_COMBINATIONS", 1024)
# 整份結構做組合案例最多試幾次(一次 = 抽一組指標值、合成一個案例)。用次數不用時間:同一份規格
# 每次產生同一份測資。用完還沒做的組合列進覆蓋缺口
MAX_COMBINATION_TRIES = 400_000


def _pairwise(k: int, rng: random.Random) -> list[tuple]:
    """k 個二元條件的兩兩組合(貪婪):每一輪挑一組真假分配,盡量多蓋掉還沒出現過的
    (條件 i, 條件 j, 真假, 真假);蓋完為止。用產生器的亂數,同一份規格每次一樣。"""
    uncovered = {(i, j, a, b) for i in range(k) for j in range(i + 1, k)
                 for a in (True, False) for b in (True, False)}
    rows: list[tuple] = []
    while uncovered:
        i, j, a, b = sorted(uncovered)[0]
        best, best_n = None, -1
        for _ in range(30):
            bits = [rng.random() < 0.5 for _ in range(k)]
            bits[i], bits[j] = a, b
            n = sum(1 for (x, y, p, q) in uncovered if bits[x] == p and bits[y] == q)
            if n > best_n:
                best, best_n = tuple(bits), n
        rows.append(best)
        uncovered -= {(x, y, p, q) for (x, y, p, q) in uncovered if best[x] == p and best[y] == q}
    return rows


def _combination_options(g: Gen, conds, bits) -> list[dict]:
    """這組真假分配下各指標可以取的範圍,列出每一種(條件不成立有兩側時每一側都列)。同一個指標的
    多個條件取交集;交集是空的、或收窄後確定矛盾的不列。回空清單 = 條件互相矛盾。"""
    import itertools
    per: dict = {}
    for c, t in zip(conds, bits):
        before = per.get(c[0], [(Decimal(0), None)])
        per[c[0]] = [x for a in before for b in g.ranges(c, t) if (x := _intersect(a, b)) is not None]
    wants = [dict(zip(per, combo)) for combo in itertools.product(*per.values())]
    for rn, (_, _num, den) in g.ratio_metrics.items():
        # 分母是 0 時比例就是 0:比例可以是 0 的,「分母是 0」與「分母大於 0」分成兩側
        zero, step = (Decimal(0), Decimal(0)), _step(g.ir, den)
        split = []
        for w in wants:
            lo, hi = w.get(den, (Decimal(0), None))
            if rn not in w or lo > 0:
                split.append(w)
                continue
            if w[rn][0] <= 0:
                split.append({**w, den: zero, rn: zero})
            if hi is None or hi >= step:
                split.append({**w, den: (step, hi)})
        wants = split
    out = []
    for w in wants:
        want = g.tighten(w)
        if want is not None and want not in out:
            out.append(want)
    return out


def _combination_cases(g: Gen, cases: list) -> list[str]:
    """每支分支的條件真假組合(不只一次改一個條件)。回傳給報告看的說明;沒跑的組合放進 g.unrun
    (覆蓋缺口)。做不出來的列出是哪幾個組合,分兩種:條件互相矛盾的(用範圍算出來確定不可能)不算
    缺口;所有不成立的範圍都試過、沒有試出來的不代表不可能,跟沒跑一樣是覆蓋缺口。"""
    import itertools
    notes = []
    left = MAX_COMBINATION_TRIES
    for b in g.ir["branches"]:
        conds = b["conds"]
        k = len(conds)
        if k < 2:
            continue
        full = 2 ** k
        if full <= MAX_FULL_COMBINATIONS:
            assigns, how = list(itertools.product((True, False), repeat=k)), "完整組合"
        else:
            assigns, how = _pairwise(k, g.rng), "兩兩組合"
        made, conflict, failed, untried = 0, [], [], []
        for bits in assigns:
            if all(bits):
                continue                     # 全部成立就是基準案例,前面已經有
            name = "".join("T" if t else "F" for t in bits)
            options = _combination_options(g, conds, bits)
            if not options:
                # 要負的總額或餘額才成立的:產生器不產生負數,是沒跑,不能說成互相矛盾
                (untried if any(g.needs_negative(c, t) for c, t in zip(conds, bits)) else conflict).append(name)
                continue
            g.rng.shuffle(options)
            case = None
            for tries in (20, 200):          # 每一側先各試一點,都不成再各多試一點
                for want in options:
                    if left <= 0:
                        break
                    case, used = g.make_counted(want, tries)
                    left -= used
                    if case:
                        break
                if case or left <= 0:
                    break
            if case:
                cases.append((f"組合 B{b['id']} {name}", case))
                made += 1
            else:
                (failed if left > 0 else untried).append(name)
        # 兩兩組合沒列到全部成立的那一組時,它由基準案例跑
        ran = len(assigns) + (0 if (True,) * k in assigns else 1)
        skipped = full - ran + len(untried)
        notes.append(f"分支 {b['id']}:{k} 個條件,{how} {ran} 個(全部 {full} 個"
                     + (f",沒跑 {skipped} 個" if skipped else "") + f");產生 {made} 個案例"
                     + (f";條件互相矛盾、做不出來 {len(conflict)} 個:{'、'.join(conflict)}" if conflict else "")
                     + (f";所有範圍都試過、做不出來 {len(failed)} 個:{'、'.join(failed)}" if failed else ""))
        if skipped:
            g.unrun.append(f"分支 {b['id']} 的條件組合沒有跑完:{k} 個條件全部 {full} 個組合,"
                           f"跑了 {full - skipped} 個,沒跑 {skipped} 個")
        if failed:
            g.unrun.append(f"分支 {b['id']} 的條件組合試過做不出來(沒有證明不可能,等於沒驗到)"
                           f" {len(failed)} 個:{'、'.join(failed)}")
    return notes


def _ratio_zero_den_cases(g: Gen, cases: list, missed: list) -> None:
    """比例指標分母為 0 的案例(規格:分母為 0 時比例是 0):先試在某支分支的其他條件成立時把分母
    做成 0,做不出來就只要求分母是 0。都做不出來列成覆蓋缺口。"""
    ir = g.ir
    for rn, (_, _num, den) in g.ratio_metrics.items():
        den_class = ir["metrics"][den][1] if len(ir["metrics"][den]) > 1 else None
        same = {k for k, v in ir["metrics"].items() if len(v) > 1 and v[1] == den_class}
        wants = [{**{k: v for k, v in (g.branch_true(b) or {}).items() if k not in same | {rn}},
                  den: (Decimal(0), Decimal(0))} for b in ir["branches"]]
        wants.append({den: (Decimal(0), Decimal(0))})
        for want in wants:
            c = g.make(want, tries=300)
            if c:
                cases.append((f"{rn} 分母 {den}=0", c))
                break
        else:
            missed.append(f"{rn} 分母為 0 的案例產生不出來")


def _random_cases(g: Gen, n_free=10, n_base=3, n_var=2) -> list:
    ir, cases = g.ir, []
    for b in ir["branches"]:
        tw = g.branch_true(b)
        if tw is None:
            continue
        for _ in range(n_base):
            c = g.make(tw)
            if c:
                cases.append((f"B{b['id']}-r", g.noise(c)))
        for cond in b["conds"]:
            for _ in range(n_var):
                ivs = g.f_ivs(cond)
                if not ivs:
                    continue
                w = dict(tw)
                w[cond[0]] = g.rng.choice(ivs)
                c = g.make(w)
                if c:
                    cases.append((f"{cond[0]}@B{b['id']}-r", g.noise(c)))
    for _ in range(n_free):
        w = {}
        for name in ir["metrics"]:
            cells = [g.t_iv(c) for b in ir["branches"] for c in b["conds"] if c[0] == name]
            cells += [iv for b in ir["branches"] for c in b["conds"] if c[0] == name for iv in g.f_ivs(c)]
            if cells and g.rng.random() < 0.8:
                w[name] = g.rng.choice(cells)
        c = g.make(w)
        if c:
            cases.append(("free-r", g.noise(c)))
    return cases


def _members(ir, cls, rows):
    preds = ir["classes"][cls]
    return [r for r in rows if all(_pred_ok(cls, j, p, r, {}) for j, p in enumerate(preds))]


def generate(ir: dict, seed: int) -> tuple[Gen, list, list[str]]:
    """照結構產生案例:(產生器, [(標籤, 案例)], 找不到案例的要素)。

    找不到案例的要素 = 沒有一個案例在「這個要素一變」時結果會翻轉,列成覆蓋缺口,不當成測到了。"""
    g = Gen(ir, seed)
    cases = _random_cases(g)
    missed: list[str] = []
    for b in ir["branches"]:
        tw = g.branch_true(b)
        if tw is None:
            missed.append(f"分支 {b['id']} 的基準案例(全部條件成立)產生不出來:同一個指標的條件互相矛盾")
            continue
        only = _other_branches_false(g, b)
        base = g.make(tw, require=only) or g.make(tw)
        if base:
            cases.append((f"B{b['id']}-base", base))
        else:
            missed.append(f"分支 {b['id']} 的基準案例(全部條件成立)產生不出來")
        for cond in b["conds"]:
            for v, _truth in g.points(cond):
                w = dict(tw)
                w[cond[0]] = (v, v)
                c = g.make(w, require=only)
                if c:
                    cases.append((f"{cond[0]}={v}@B{b['id']}", c))
                else:
                    missed.append(f"分支 {b['id']} 的 {cond[0]}={v}(門檻邊界)產生不出來")
            if ir["metrics"][cond[0]][0] == "ratio" and cond[1] == "between":
                for edge, raw in ((D(cond[3]), D(cond[3]) + Decimal("0.004")),
                                  (D(cond[2]), D(cond[2]) - Decimal("0.004"))):
                    w = dict(tw)
                    w[cond[0]] = (edge, edge)

                    def raw_ok(case, raw=raw, name=cond[0]):
                        m = metrics(ir, [r for r in case["rows"] if _in_window(ir, r, {})],
                                    {"ratio_no_round": True})
                        return abs(m[name] - raw) < Decimal("0.0006") and only(case)
                    c = g.make(w, require=raw_ok, tries=3000)
                    if c:
                        cases.append((f"{cond[0]}~{raw}@B{b['id']}", c))
                    else:
                        missed.append(f"分支 {b['id']} 的 {cond[0]} 四捨五入邊界 {raw} 產生不出來")

    _ratio_zero_den_cases(g, cases, missed)
    pool = [c for _, c in cases]             # 下面拿來改的底:不含組合案例(數量多,改起來慢)
    g.notes = _combination_cases(g, cases)

    def pivotal(case, pert):
        return evaluate(ir, case)[0] != evaluate(ir, case, pert)[0]

    def first(cands, pert, label):
        for c in cands:
            if pivotal(c, pert):
                cases.append((label, c))
                return True
        missed.append(label)
        return False

    amt_col = ir.get("amount_col", "amount")
    for cls, preds in ir["classes"].items():
        for i, (col, op, arg) in enumerate(preds):
            for bad in g.violating_all(cls, i):
                cands = []
                for c in pool:
                    for _ in range(3):
                        cc = copy.deepcopy(c)
                        v = bad if op == "not_blank" else g.violating(cls, i, edge=True)
                        cc["rows"].append(g.row(cc["subject"], cls, violate=(i, v), used=cc["used"], key=cc["key"]))
                        g.fix_eod(cc)
                        cands.append(cc)
                first(cands, {"ignore_pred": {(cls, i)}}, f"只違反 {cls}.{col} {op} {bad!r} 的一筆")
                cands = []
                for c in pool:
                    cc = copy.deepcopy(c)
                    rs = _members(ir, cls, cc["rows"])
                    for r in rs:
                        r[col] = bad if op == "not_blank" else g.violating(cls, i, edge=True)
                    if rs:
                        g.fix_eod(cc)
                        cands.append(cc)
                first(cands, {"ignore_pred": {(cls, i)}}, f"整組都違反 {cls}.{col} {op} {bad!r}")
            if op == "in":
                for v in arg:
                    cands = []
                    for c in pool:
                        cc = copy.deepcopy(c)
                        rs = _members(ir, cls, cc["rows"])
                        for r in rs:
                            r[col] = v
                        if rs:
                            cands.append(cc)
                    first(cands, {"drop_in": (cls, i, v)}, f"代碼 {cls}.{col}={v}")
            if op in ("ne_null_ok", "not_contains_null_ok"):
                cands = []
                for c in pool:
                    cc = copy.deepcopy(c)
                    for r in _members(ir, cls, cc["rows"]):
                        r[col] = None
                    cands.append(cc)
                first(cands, {"null_strict": {(cls, i)}}, f"NULL {cls}.{col}")
            if op in ("ge", "gt") and col == amt_col:
                cands = []
                for c in pool:
                    cc = copy.deepcopy(c)
                    rs = _members(ir, cls, cc["rows"])
                    if rs and op == "ge":
                        delta = D(rs[0][col]) - D(arg)
                        rs[0][col] = D(arg)
                        if len(rs) > 1:
                            rs[1][col] = D(rs[1][col]) + delta
                        cands.append(cc)
                    elif op == "gt":
                        cc["rows"].append(g.row(cc["subject"], cls, violate=(i, D(arg)), used=cc["used"], key=cc["key"]))
                        cands.append(cc)
                first(cands, {"strict_flip": {(cls, i)}}, f"剛好等於門檻 {cls}.{col} {op} {arg}")
            if op == "ranges_any":
                for j, (lo, hi) in enumerate(arg):
                    cands = []
                    for c in pool:
                        cc = copy.deepcopy(c)
                        rs = _members(ir, cls, cc["rows"])
                        for r in rs:
                            r[col] = _s2t(g.rng.randint(_t2s(lo), _t2s(hi))) if _hhmmss(lo) else lo
                        if rs:
                            cands.append(cc)
                    first(cands, {"drop_range": (cls, i, j)}, f"區間 {cls}.{col} 第 {j + 1} 段")
                    for side, endv in (("lo", lo), ("hi", hi)):
                        cands = []
                        for c in pool:
                            cc = copy.deepcopy(c)
                            rs = _members(ir, cls, cc["rows"])
                            if rs:
                                rs[0][col] = endv
                                cands.append(cc)
                        first(cands, {"range_shrink": (cls, i, j, side)},
                              f"區間 {cls}.{col} 第 {j + 1} 段的{'下' if side == 'lo' else '上'}限")
                        out = _shift(endv, -1 if side == "lo" else 1, ir)
                        if any(_cmp_in(out, a, b2) for a, b2 in arg):
                            continue
                        cands = []
                        for c in pool:
                            cc = copy.deepcopy(c)
                            cc["rows"].append(g.row(cc["subject"], cls, violate=(i, out), used=cc["used"], key=cc["key"]))
                            cands.append(cc)
                        first(cands, {"range_widen": (cls, i, j, side)},
                              f"區間 {cls}.{col} 第 {j + 1} 段{'下' if side == 'lo' else '上'}限外一格")

    for col in g.gcols:
        if col == g.acct_col:
            continue
        cands = []
        for c in pool:
            for d2 in pool[:40]:
                if d2 is c:
                    continue
                cc = copy.deepcopy(c)
                extra = copy.deepcopy(d2["rows"])
                other = f"K{g.rng.randint(10000, 99999)}"
                for r in extra:
                    r[g.acct_col] = cc["subject"]
                    r[col] = other
                cc["rows"] += extra
                cands.append(cc)
            if len(cands) > 300:
                break
        first(cands, {"group_drop": col}, f"分組欄位 {col} 拆成兩組")

    wcol = ir["window"]["col"]

    def shift(c, days):
        cc = copy.deepcopy(c)
        for r in cc["rows"]:
            r[wcol] = r[wcol] + dt.timedelta(days=days)
            if ir["window"]["kind"] == "date_eq" and "posted_date" in r:
                r["posted_date"] = r[wcol]
                if isinstance(r.get("txn_time"), dt.datetime):
                    r["txn_time"] = r["txn_time"] + dt.timedelta(days=days)
        return cc

    for days in (1, -1):
        first([shift(c, days) for c in pool], {"window": "ignore", "group_by_day": True},
              f"整組在時間窗{'後' if days > 0 else '前'}一天")
    mixed = []
    for c in pool:
        for d2 in (c2 for c2 in pool if c2 is not c):
            o = shift(d2, 1)
            cc = copy.deepcopy(c)
            for r in o["rows"]:
                r[g.acct_col] = cc["subject"]
                for k, v in cc["key"].items():
                    r[k] = v
            cc["rows"] += o["rows"]
            g.fix_eod(cc)
            mixed.append(cc)
            if len(mixed) > 200:
                break
    first(mixed, {"window": "ignore"}, "同帳戶另有時間窗外的資料")
    if ir["window"]["kind"] == "halfopen":
        is_dt = g.types.get(wcol, "").startswith("DATETIME")
        s_v, e_v = (START, END) if is_dt else (DAY, DAY + dt.timedelta(days=1))
        for pert, when, label in (({"window": "excl_start"}, s_v, "時間窗起點(要算進去)"),
                                  ({"window": "incl_end"}, e_v, "時間窗終點(不算進去)")):
            cands = []
            for c in pool:
                cc = copy.deepcopy(c)
                for r in [r for r in cc["rows"] if _in_window(ir, r, {})][:1]:
                    r[wcol] = when
                cands.append(cc)
                cc2 = copy.deepcopy(c)
                for r in cc2["rows"]:
                    if _in_window(ir, r, {}):
                        r[wcol] = when
                cands.append(cc2)
            first(cands, pert, label)

    if ir.get("blank_excluded"):
        for blank in ("", "   ", None):
            cands = []
            for c in pool:
                cc = copy.deepcopy(c)
                for r in cc["rows"]:
                    r[g.acct_col] = blank
                cands.append(cc)
            first(cands, {"ignore_blank": True}, f"空白帳號 {blank!r}")

    if ir.get("earlyjob"):
        for off in (-1, 0, -2):
            cands = []
            for c in pool:
                cc = copy.deepcopy(c)
                cc["ej"] = [{"account_id": cc["subject"], "table_date": DAY + dt.timedelta(days=off)}]
                cands.append(cc)
            pert = {"ej_offset": None} if off == -1 else {"ej_offset": off}
            first(cands, pert, f"排除名單 {off:+d} 天")

    if ir.get("order_cols") and len(ir["order_cols"]) > 1:
        cands = []
        for c in pool:
            cc = copy.deepcopy(c)
            rs = [r for r in cc["rows"] if r[g.acct_col] == cc["subject"] and _in_window(ir, r, {})]
            if len(rs) >= 2:
                o1, o2 = ir["order_cols"][0], ir["order_cols"][-1]
                rs.sort(key=lambda r: (r[o1], r[o2]))
                late = rs[0]
                late[o1] = DAY - dt.timedelta(days=1)
                if isinstance(late.get(o2), dt.datetime):
                    late[o2] = END - dt.timedelta(seconds=1)
                g.fix_eod(cc)
                cands.append(cc)
        first(cands, {"order_ts_only": True}, f"最後一筆先看 {ir['order_cols'][0]}")
    return g, cases, missed


# ─────────────────── 結構的檢查 ───────────────────

# SCHEMA_TEXT 定義的欄位(tests 鎖住兩邊一致)
IR_FIELDS = ("supported", "unsupported_reasons", "name", "ddl", "table", "cols", "acct_type",
             "group_by", "window", "domains", "classes", "metrics", "branches", "blank_excluded",
             "earlyjob", "balance_col", "order_cols")


def norm_ir(j: dict) -> dict:
    """模型給的 JSON → 產生器用的形狀(清單換成 tuple、補預設值)。只收 SCHEMA_TEXT 定義的欄位:
    模型多給的(例如指定金額的小數位數)不能改變產生器的行為。"""
    ir = {k: j[k] for k in IR_FIELDS if k in j}
    ir["classes"] = {k: [tuple(p) for p in v] for k, v in j["classes"].items()}
    ir["metrics"] = {k: tuple(v) for k, v in j["metrics"].items()}
    ir["branches"] = [{"id": str(b["id"]), "conds": [tuple(c) for c in b["conds"]]} for b in j["branches"]]
    ir["domains"] = {k: list(v) for k, v in (j.get("domains") or {}).items()}
    ir["blank_excluded"] = bool(j.get("blank_excluded"))
    ir["earlyjob"] = j.get("earlyjob") or None
    return ir


def _num(x) -> Decimal | None:
    if isinstance(x, bool):
        return None
    try:
        return D(x)
    except (InvalidOperation, ValueError, TypeError):
        return None


def _number_in_text(value: Decimal, text: str) -> bool:
    """規格原文有沒有這個數字:500000、500,000、0.60、0.6 都算;小數照規格寫的位數比。"""
    for m in re.finditer(r"\d[\d,]*(?:\.\d+)?", text):
        try:
            if D(m.group(0).replace(",", "")) == value:
                return True
        except InvalidOperation:
            continue
    return False


def validate(j, spec_text: str) -> list[str]:
    """結構能不能用:回傳問題清單(空的 = 可以用)。只做確定性的檢查,不呼叫模型。"""
    if not isinstance(j, dict):
        return ["不是 JSON 物件"]
    p: list[str] = []
    for k in ("ddl", "table", "cols", "window", "classes", "metrics", "branches"):
        if k not in j:
            p.append(f"缺少 {k}")
    if p:
        return p
    ddl = j["ddl"]
    if not (isinstance(ddl, list) and ddl and all(isinstance(d, str) for d in ddl)):
        return ["ddl 要是 CREATE TABLE 字串的清單"]
    tables = {ddl_table(d): ddl_columns(d) for d in ddl}
    if j["table"] not in tables or ddl_table(ddl[0]) != j["table"]:
        return [f"主交易表 {j['table']} 要是 ddl 的第一張表"]
    cols = tables[j["table"]]
    if list(j["cols"]) != list(cols):
        p.append("cols 跟資料表定義的欄位(名稱與順序)不同")
    w = j["window"]
    if not isinstance(w, dict) or w.get("kind") not in WINDOW_KINDS or w.get("col") not in cols:
        p.append("window 的種類或欄位不對")
    if not isinstance(j["classes"], dict) or not j["classes"] or len(j["classes"]) > MAX_CLASSES:
        return p + ["classes 要有 1 到 12 個類別"]
    for name, preds in j["classes"].items():
        if not isinstance(preds, list) or not preds:
            p.append(f"類別 {name} 沒有條件")
            continue
        for pred in preds:
            if not (isinstance(pred, (list, tuple)) and len(pred) == 3):
                p.append(f"類別 {name} 的條件 {pred!r} 不是 [欄位, 運算, 參數]")
                continue
            col, op, arg = pred
            if col not in cols:
                p.append(f"類別 {name} 用到資料表定義沒有的欄位 {col}")
            if op not in CLASS_OPS:
                p.append(f"類別 {name} 的運算 {op} 不支援")
            elif op == "in" and not (isinstance(arg, list) and arg):
                p.append(f"類別 {name} 的 in 要給清單")
            elif op in ("gt", "ge") and _num(arg) is None:
                p.append(f"類別 {name} 的 {op} 要給數字")
            elif op == "ranges_any" and not (isinstance(arg, list) and arg
                                             and all(isinstance(r, (list, tuple)) and len(r) == 2 for r in arg)):
                p.append(f"類別 {name} 的 ranges_any 要給 [[下限, 上限], ...]")
    if not isinstance(j["metrics"], dict) or not j["metrics"] or len(j["metrics"]) > MAX_METRICS:
        return p + ["metrics 要有 1 到 30 個指標"]
    for name, m in j["metrics"].items():
        if not (isinstance(m, (list, tuple)) and m and m[0] in METRIC_KINDS):
            p.append(f"指標 {name} 的定義不對")
            continue
        if m[0] in ("count", "sum") and (len(m) != 2 or m[1] not in j["classes"]):
            p.append(f"指標 {name} 引用的類別不存在")
        if m[0] == "ratio" and (len(m) != 3 or m[1] not in j["metrics"] or m[2] not in j["metrics"]):
            p.append(f"指標 {name} 引用的指標不存在")
        if m[0] == "last" and (j.get("balance_col") not in cols
                               or not j.get("order_cols") or any(c not in cols for c in j["order_cols"])):
            p.append(f"指標 {name}(最後一筆)要有 balance_col 與 order_cols,而且都在資料表定義裡")
    br = j["branches"]
    if not isinstance(br, list) or not br or len(br) > MAX_BRANCHES:
        return p + ["branches 要有 1 到 12 支"]
    for b in br:
        conds = b.get("conds") if isinstance(b, dict) else None
        if not isinstance(conds, list) or not conds or len(conds) > MAX_CONDS:
            p.append(f"分支 {b!r} 沒有條件或條件太多")
            continue
        for c in conds:
            if not (isinstance(c, (list, tuple)) and len(c) >= 3 and c[0] in j["metrics"]
                    and c[1] in COND_OPS and all(_num(x) is not None for x in c[2:])):
                p.append(f"分支 {b.get('id')} 的條件 {c!r} 不對")
            elif c[1] == "between" and (len(c) != 4 or D(c[2]) > D(c[3])):
                p.append(f"分支 {b.get('id')} 的區間 {c!r} 上下限不對")
    ej = j.get("earlyjob")
    if ej:
        if not (isinstance(ej, dict) and ej.get("table") in tables
                and isinstance(ej.get("offset_days"), int)):
            p.append("earlyjob 的表要在 ddl 裡,offset_days 要是整數")
        elif list(tables[ej["table"]]) != ["account_id", "table_date"]:
            p.append("earlyjob 的表目前只支援 (account_id, table_date) 兩欄")
    if p:
        return p
    return p + consistency(j, spec_text)


def consistency(j: dict, spec_text: str) -> list[str]:
    """結構裡的門檻數字與代碼都要在規格原文出現過:只抓得到「結構寫了、原文沒有」。

    原文有、結構漏掉的(整支分支、一個條件、一條篩選)抓不到,語意讀錯也抓不到。"""
    text = spec_text if isinstance(spec_text, str) else ""
    p = []
    numbers, codes = [], []
    for preds in j["classes"].values():
        for _col, op, arg in preds:
            if op in ("gt", "ge"):
                numbers.append(D(arg))
            elif op == "in":
                codes += [a for a in arg if isinstance(a, str)]
            elif op in ("eq", "ne_null_ok", "not_contains_null_ok") and isinstance(arg, str):
                codes.append(arg)
            elif op == "ranges_any":
                for lo, hi in arg:
                    for v in (lo, hi):
                        (codes if isinstance(v, str) else numbers).append(v if isinstance(v, str) else D(v))
    for b in j["branches"]:
        for c in b["conds"]:
            numbers += [D(x) for x in c[2:]]
    for v in sorted(set(numbers)):
        if not _number_in_text(v, text):
            p.append(f"條件裡的數字 {v} 在規格原文找不到")
    for code in sorted(set(codes)):
        if code not in text:
            p.append(f"條件裡的值 {code!r} 在規格原文找不到")
    return p


# ─────────────────── 給 spec_exec 的測資計畫 ───────────────────

def _cell(v):
    if isinstance(v, dt.datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, dt.date):
        return v.isoformat()
    if isinstance(v, Decimal):
        return format(v, "f")
    return v


def seed_for(spec_text: str) -> int:
    """亂數種子由規格內容決定:同一份規格每次產生同一份測資。"""
    return int(hashlib.sha256((spec_text or "").encode("utf-8")).hexdigest()[:8], 16)


def describe(ir: dict) -> list[str]:
    """結構的白話寫法(附在報告裡:執行驗證不符時,看的人分得出是結構讀錯還是程式寫錯)。"""
    ops = {"between": "介於(含兩端)", "eq": "等於", "le": "≤", "ge": "≥", "lt": "<", "gt": ">"}
    lines = []
    for name, preds in ir["classes"].items():
        lines.append(f"類別 {name}:" + ";".join(f"{c} {o} {a}" for c, o, a in preds))
    for name, m in ir["metrics"].items():
        lines.append(f"指標 {name}:{' '.join(str(x) for x in m)}")
    for b in ir["branches"]:
        lines.append(f"分支 {b['id']}:" + " 且 ".join(
            f"{c[0]} {ops.get(c[1], c[1])} {'~'.join(str(x) for x in c[2:])}" for c in b["conds"]))
    w = ir["window"]
    lines.append(f"時間窗:{w['col']} " + ("半開區間 [@start_date, @end_date)" if w["kind"] == "halfopen"
                                         else "等於 @start_date"))
    if ir.get("blank_excluded"):
        lines.append("排除空白帳號")
    if ir.get("earlyjob"):
        lines.append(f"排除名單:{ir['earlyjob']['table']},比對 {ir['earlyjob']['offset_days']:+d} 天")
    return lines


_LABEL_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def related_lines(structure: list, note: str) -> list[str]:
    """案例標籤對應的結構條目(白話寫法裡的那幾行):執行驗證不符時附在 finding 上,看的人才分得出
    是結構讀錯(例如把「含」讀成「不含」)還是 SQL 寫錯。

    標籤裡出現的類別名、指標名(`cashin.op_code`、`total@B1`)對到「類別 X」「指標 X」;`@B1`、
    `B1-` 對到「分支 1」;寫到時間窗的對到「時間窗」那行。對不到的回空清單。"""
    if not isinstance(note, str) or not isinstance(structure, list):
        return []
    names = set(_LABEL_NAME.findall(note))
    branches = set(re.findall(r"B(\w+)", note))
    out = []
    for line in structure:
        if not isinstance(line, str):
            continue
        head, _, _ = line.partition(":")
        kind, _, name = head.partition(" ")
        if ((kind in ("類別", "指標") and name in names)
                or (kind == "分支" and name in branches)
                or (head.startswith("時間窗") and "時間窗" in note)):
            out.append(line)
    return out


def plan_audit(plan: dict) -> dict:
    """測資計畫的生成方式與結構,原樣附進執行驗證的結果(報告的 _spec_exec)。"""
    return {k: plan[k] for k in ("generation", "structure", "combinations", "structure_skipped")
            if k in plan}


def build_plan(ir: dict, spec_text: str) -> tuple[dict, list[str]]:
    """結構 → spec_exec 的測資計畫與覆蓋缺口。預期值由 evaluate 照結構算,不問模型。"""
    g, cases, missed = generate(ir, seed_for(spec_text))
    out = []
    for k, (label, c) in enumerate(cases):
        rows = [[ir["table"]] + [_cell(r.get(col)) for col in g.cols] for r in c["rows"]]
        if ir.get("earlyjob"):
            rows += [[ir["earlyjob"]["table"], _cell(e["account_id"]), _cell(e["table_date"])]
                     for e in c["ej"]]
        flagged = evaluate(ir, c)[0]
        out.append({"case_id": f"S{k:03d}", "condition_id": label,
                    "direction": "true" if flagged else "false", "expect_flagged": flagged,
                    "rows": rows, "note": label})
    conditions = [{"id": f"B{b['id']}", "desc": line}
                  for b, line in zip(ir["branches"], [x for x in describe(ir) if x.startswith("分支")])]
    plan = {"schema_ddl": list(ir["ddl"]), "conditions": conditions, "cases": out,
            "generation": GENERATION_STRUCTURE, "structure": describe(ir),
            # 條件真假組合跑了哪些、做不出來的是哪幾個
            "combinations": list(g.notes)}
    gaps = [f"程式產生找不到能讓結果翻轉的案例:{m}" for m in missed] + list(g.unrun)
    plan["structure_gaps"] = list(gaps)      # 凍結之後讀回來,缺口不能不見(見 _shape_check_structure)
    return plan, gaps


# ─────────────────── 抽結構(呼叫模型) ───────────────────

SCHEMA_TEXT = """輸出一個 JSON 物件(只輸出 JSON,不要其他文字),欄位:
- supported:這份規格能不能完全用下面的欄位表達(true/false)。需要下面表達不了的東西時填 false,
  例如:要 join 其他資料表、要用其他表的欄位或從欄位計算出新的值來判斷、逐筆輸出而不是每組彙總後判斷、
  跨多日累計、排名或取前幾名。
- unsupported_reasons:supported 為 false 時,列出表達不了的地方(字串清單);true 時給空清單
- name:規則代號
- ddl:規格「資料表定義」段的 CREATE TABLE 陳述式,每個表一個字串,原樣照抄;主交易表放第一個
- table:主交易表名稱;cols:主交易表的欄位名稱,照 DDL 的順序
- acct_type:帳號欄位的型別,"int" 或 "str"
- group_by:彙總的分組欄位清單(只有帳號就填 ["account_id"])
- window:時間範圍。{"kind": "halfopen", "col": 欄位} 表示 欄位 >= @start_date 且 < @end_date(欄位可以是日期或日期時間);
  {"kind": "date_eq", "col": 日期欄} 表示 日期欄 = @start_date
- domains:{欄位: [值...]},生成「不符合條件」的資料時用。代碼類欄位列出規格提到的所有代碼,再加一個規格沒提到的;
  可為 NULL 的欄位要包含 null;有「含某字就排除」的欄位,要包含一個含那個字的值
- classes:{類別名: [[欄位, 運算, 參數], ...]}。一筆交易要被算進某個指標,必須同時滿足的條件。運算只能是:
  "in"(參數是清單)、"eq"、"gt"(數值 >)、"ge"(數值 >=)、
  "ne_null_ok"(不等於該值,NULL 視為不等於)、
  "not_contains_null_ok"(不含某個字,NULL 視為不含,參數是那個字)、
  "not_blank"(不是 NULL 也不是空字串,參數填 null)、
  "ranges_any"(落在任一段區間就成立,含兩端;參數是 [[下限, 上限], ...];HHMMSS 這類時間寫成字串)
- metrics:{指標名: 定義}。定義只能是 ["count", 類別]、["sum", 類別](加總 amount)、["last"](當日最後一筆的餘額)、
  ["ratio", 分子指標, 分母指標](分母為 0 時為 0,四捨五入到小數 2 位)
- branches:[{"id": "1", "conds": [[指標, 運算, 參數...], ...]}]。分支之間是 OR、分支內是 AND。
  運算只能是 "between"(含兩端,兩個參數)、"eq"、"le"(<=)、"ge"(>=)、"lt"(<)、"gt"(>)。小數寫成字串,例如 "0.60"
- blank_excluded:規格是否排除空白帳號(true/false)
- earlyjob:沒有就 null;有的話 {"table": 表名, "offset_days": 比對日相對交易日的天數(前一日 = -1)}
- balance_col、order_cols:有 "last" 指標時,取哪一欄、依哪些欄位遞減排序取第一筆;沒有就不要這兩個欄位
規格沒寫的不要自己補;「含」「不含」「達」「超過」要照規格分清楚是 ge 還是 gt。"""

# 範例(few-shot)的結構:review 雛形裡手寫的兩份,對應 specs/R-140.md 與 specs/RETAIL_M1_EVAL.md
EXAMPLE_R140 = {
    "supported": True, "unsupported_reasons": [], "name": "R-140",
    "ddl": ["CREATE TABLE txn_log(account_id INT, tx_time DATETIME2, op_code NVARCHAR(10), "
            "amount DECIMAL(14,2), cash_flag NVARCHAR(10), rev_flag NVARCHAR(10), channel_name NVARCHAR(50))"],
    "table": "txn_log",
    "cols": ["account_id", "tx_time", "op_code", "amount", "cash_flag", "rev_flag", "channel_name"],
    "acct_type": "int", "group_by": ["account_id"],
    "window": {"kind": "halfopen", "col": "tx_time"},
    "domains": {"op_code": ["OP01", "OP02", "OP03", "OP04", "OP21", "OP22"],
                "cash_flag": ["Y", "N"], "rev_flag": [None, "N", "Y"],
                "channel_name": [None, "ATM", "BRANCH", "PROMO"]},
    "classes": {"cashin": [["op_code", "in", ["OP01", "OP02", "OP03"]], ["cash_flag", "eq", "Y"],
                           ["rev_flag", "ne_null_ok", "Y"], ["amount", "gt", 1000],
                           ["channel_name", "ne_null_ok", "PROMO"]]},
    "metrics": {"total": ["sum", "cashin"]},
    "branches": [{"id": "1", "conds": [["total", "ge", 500000]]}],
    "blank_excluded": False, "earlyjob": None,
}
EXAMPLE_RM1 = {
    "supported": True, "unsupported_reasons": [], "name": "RETAIL_M1_EVAL",
    "ddl": ["CREATE TABLE txn_log_net(table_date DATE, posted_date DATE, txn_time DATETIME2, "
            "account_id NVARCHAR(20), op_code NVARCHAR(10), direction_flag NVARCHAR(1), "
            "amount DECIMAL(14,2), balance_after DECIMAL(14,2))",
            "CREATE TABLE retail_m1_earlyjob(account_id NVARCHAR(20), table_date DATE)"],
    "table": "txn_log_net",
    "cols": ["table_date", "posted_date", "txn_time", "account_id", "op_code", "direction_flag",
             "amount", "balance_after"],
    "acct_type": "str", "group_by": ["account_id"],
    "window": {"kind": "date_eq", "col": "table_date"},
    "domains": {"op_code": ["OP01", "OP02", "OP03", "OP04", "OP11", "OP12", "OP13",
                            "OP21", "OP22", "OP23", "OP24"],
                "direction_flag": ["0", "1"]},
    "classes": {
        "inbound": [["direction_flag", "eq", "0"], ["op_code", "in", ["OP01", "OP02", "OP03"]],
                    ["amount", "gt", 1000]],
        "kiosk": [["direction_flag", "eq", "1"], ["op_code", "in", ["OP11", "OP12"]]],
        "outbound": [["direction_flag", "eq", "1"], ["op_code", "in", ["OP21", "OP22", "OP23"]]],
    },
    "metrics": {
        "inbound_cnt": ["count", "inbound"], "inbound_amt": ["sum", "inbound"],
        "kiosk_outbound_cnt": ["count", "kiosk"], "kiosk_outbound_amt": ["sum", "kiosk"],
        "outbound_amt": ["sum", "outbound"], "eod_balance": ["last"],
        "io_ratio": ["ratio", "outbound_amt", "inbound_amt"],
    },
    "branches": [
        {"id": "1", "conds": [["kiosk_outbound_cnt", "between", 2, 3],
                              ["kiosk_outbound_amt", "between", 50000, 100000],
                              ["outbound_amt", "between", 90000, 110000],
                              ["inbound_amt", "between", 80000, 100000],
                              ["inbound_cnt", "eq", 2],
                              ["io_ratio", "between", "0.60", "1.20"],
                              ["eod_balance", "le", 1000]]},
        {"id": "2", "conds": [["kiosk_outbound_cnt", "between", 3, 4],
                              ["kiosk_outbound_amt", "between", 50000, 100000],
                              ["outbound_amt", "between", 90000, 110000],
                              ["inbound_amt", "between", 80000, 120000],
                              ["inbound_cnt", "between", 3, 8],
                              ["io_ratio", "between", "0.60", "1.20"],
                              ["eod_balance", "le", 1000]]},
        {"id": "3", "conds": [["kiosk_outbound_cnt", "between", 4, 10],
                              ["kiosk_outbound_amt", "between", 90000, 100000],
                              ["inbound_amt", "between", 80000, 100000],
                              ["inbound_cnt", "between", 2, 3],
                              ["io_ratio", "between", "1.00", "1.50"],
                              ["eod_balance", "le", 1000]]},
    ],
    "blank_excluded": True,
    "earlyjob": {"table": "retail_m1_earlyjob", "offset_days": -1},
    "balance_col": "balance_after", "order_cols": ["posted_date", "txn_time"],
}
EXAMPLES = (("R-140", EXAMPLE_R140), ("RETAIL_M1_EVAL", EXAMPLE_RM1))


def build_prompt(spec_text: str, example_specs: dict) -> str:
    """抽結構的 prompt:欄位說明 + 兩份範例(規格與結構)+ 要轉換的規格。"""
    parts = ["把規則規格轉成結構化的 JSON。", SCHEMA_TEXT]
    for k, (code, ex) in enumerate(EXAMPLES, 1):
        if example_specs.get(code):
            parts += [f"## 範例{k}:規格\n\n{example_specs[code]}",
                      f"## 範例{k}:輸出\n\n{json.dumps(ex, ensure_ascii=False, indent=1)}"]
    parts += [f"## 要轉換的規格\n\n{spec_text}", "## 輸出"]
    return "\n\n".join(parts) + "\n"


@dataclass
class StructResult:
    """抽結構的結果。plan 不是 None 時直接用;否則 reason 寫明為什麼沒走結構路徑。"""
    plan: dict | None = None
    gaps: list = field(default_factory=list)
    reason: str | None = None
    timed_out: bool = False
    # 這次呼叫失敗(不是規格的問題):改用模型產生的結果不存,下次再試程式產生
    transient: bool = False
    # 剩的時間不夠、抽結構的請求沒有送出:改用模型產生也一樣送不出去(呼叫端據此不退)
    no_time: bool = False
    # 抽結構那次呼叫的輸入沒有讀完(agent.CALL_INPUT_KINDS 的其中一種):不採用結構,也不退回、
    # 不重試,呼叫端記成測資生成沒跑完
    input_incomplete: str | None = None
