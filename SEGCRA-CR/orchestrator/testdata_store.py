"""testdata_store — 生出來的測資存起來,規格與表定義沒變就直接用(#56 第 6 點)。

每份規格一個目錄,裡面每個版本一個區塊(檔名是 hash)。**程式產生**的區塊只存模型整理出的條件,
測資每次由程式照條件產生;**模型產生**的存整份測資。hash 分成六項(規格、表定義、prompt、模型、
生成方式、生成程式),任一項對不上就是另一個區塊,不在舊的上面補;舊的照容量上限清最久沒用的,
不是一對不上就刪(一張 MR 改了規格、另一張沒改時,兩邊不會互相清掉)。測資只照規格與表定義產生,
MR 只改 SQL 不會重生。

**存在審查服務自己的目錄,不存在沙盒資料庫**:沙盒跑的是 MR 的 SQL,存在那裡會被 MR 改掉,影響
之後別張 MR 的審查。

**生到一半的不會被當成完整的**:區塊先寫暫存檔、整份寫完才換上;帶狀態(complete / incomplete)
與內容的雜湊,讀的時候沒有狀態、雜湊對不上、檢查不過都當成沒有。被錯誤或重啟切斷的什麼都不寫
(只記在失敗紀錄);撞到自己的時間上限的存成 incomplete,審查照跑生出來的那些、記成沒跑完。

同一份只生一次:同一個行程用登記表,不同行程(服務與預先生成的指令)用檔案鎖(行程結束自動放開)。
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import contextvars
import copy
import hashlib
import inspect
import json
import os
import re
import tempfile
import textwrap
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .agent import llm_deadline
from .config import PKG_ROOT, env_bool, env_int, env_path, env_seconds
from . import spec_struct

try:
    import fcntl
except ImportError:                  # Windows 沒有:只剩同一個行程的登記表(部署端是 Linux)
    fcntl = None

VERSION = 1
COMPLETE, INCOMPLETE = "complete", "incomplete"
MODEL = "model_cases"                              # 跟 eval/testdata_cache 用同一個值
STRUCTURE = spec_struct.GENERATION_STRUCTURE
BY_REVIEW, BY_PREGENERATE = "審查時生成", "預先生成"
# 連續撞上限這麼多次就不再自動重試(第一次可能只是那時模型同時在處理別的審查)
MAX_TIMEOUTS = 2
# 同一份輸入因為「測資被判錯」最多重生幾次(每一個地方最多一次,見 void)
MAX_REGENERATE = 3
MIN_LEFT_SECONDS = 30                # 剩不到這麼多秒就不再送模型請求
_POLL = 0.2
ITEMS = ("規格", "表定義", "prompt", "模型", "生成方式", "生成程式")


def enabled() -> bool:
    """測資要不要存起來重用(TESTDATA_REUSE)。關掉時不讀也不寫,每次都重新生成。"""
    return env_bool("TESTDATA_REUSE", "on")


def generate_limit() -> float:
    """預先生成、與審查時的背景生成,一份最多花幾秒(不受審查那一段的上限限制)。"""
    return env_seconds("TESTDATA_GENERATE_SECONDS", 3600)


def generate_parallel() -> int:
    """背景(審查已經不等了)最多同時生成幾份,不能拖慢正在審的 MR。"""
    return env_int("TESTDATA_GENERATE_PARALLEL", 1, hi=16)


# ------------------------------------------------------------------ hash
def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


_CREATE = re.compile(r"CREATE\s+TABLE\b.*?(?:;|(?=^\s*```)|(?=\bCREATE\s+TABLE\b)|\Z)", re.I | re.S | re.M)


def _split_tables(spec_text: str) -> tuple[str, str]:
    """(規格去掉表定義, 表定義)。分開記只是為了看得出是哪一項變了;兩段合起來就是整份內容。"""
    tables = "\n".join(_CREATE.findall(spec_text))
    return _CREATE.sub("", spec_text), tables


# 不算進「生成程式」的:不影響生出什麼(呼叫端點的、記錄的),或另外算的
_NOT_PROGRAM = frozenset({"run_agent", "run_in_thread", "_note_best", "_note_end", "_note_skipped",
                          "_gen_gate", "_structure_plan", "_generate_cases_model"})


def _source(fn) -> str:
    """函式的內容(註解與 docstring 不算)。拿不到原始碼(替身)就用名稱。"""
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    except (OSError, TypeError, SyntaxError):
        return getattr(fn, "__qualname__", repr(fn))
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and body
                and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)):
            node.body = body[1:] or [ast.Pass()]
    return ast.dump(tree)


def _names(code) -> set:
    out = set(code.co_names)
    for c in code.co_consts:
        if inspect.iscode(c):
            out |= _names(c)
    return out


def _program_hash(*roots, skip=frozenset()) -> str:
    """這些函式、它們用到的同兩個模組(spec_exec、spec_struct)裡的函式與設定值,一起的雜湊。

    只算真的會用到的:spec_exec 裡跟生成無關的改動(仲裁、沙盒)不會讓每一份都重生。"""
    from . import spec_exec
    modules = (spec_exec, spec_struct)
    seen: dict = {}
    todo = list(roots)
    while todo:
        fn = todo.pop()
        key = f"{getattr(fn, '__module__', '')}.{getattr(fn, '__qualname__', repr(fn))}"
        if key in seen:
            continue
        seen[key] = _source(fn)
        if inspect.isclass(fn):
            codes = [f.__code__ for f in vars(fn).values() if inspect.isfunction(f)]
        else:
            codes = [fn.__code__] if hasattr(fn, "__code__") else []
        for name in sorted(set().union(*(_names(c) for c in codes)) if codes else ()):
            if name in _NOT_PROGRAM or name in skip:
                continue
            for mod in modules:
                value = getattr(mod, name, None)
                if value is None:
                    continue
                if inspect.isfunction(value) or inspect.isclass(value):
                    if getattr(value, "__module__", "") in (m.__name__ for m in modules):
                        todo.append(value)
                elif isinstance(value, (str, int, float, bool, tuple, list, dict, frozenset, re.Pattern)):
                    seen[f"{mod.__name__}.{name}"] = _stable(value)
    return _sha(json.dumps(seen, sort_keys=True, ensure_ascii=False))


def _stable(value) -> str:
    if isinstance(value, (set, frozenset)):
        return repr(sorted(map(_stable, value)))
    if isinstance(value, dict):
        return repr(sorted((_stable(k), _stable(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        return repr([_stable(v) for v in value])
    return repr(value)


def _examples() -> dict:
    out = {}
    for code, _ in spec_struct.EXAMPLES:
        with contextlib.suppress(OSError):
            out[code] = (PKG_ROOT / "specs" / f"{code}.md").read_text(encoding="utf-8")
    return out


def _model_id(profile) -> str:
    """模型名稱與會影響輸出的設定;設定檔寫了 model_version 就一起算。"""
    keys = ("model", "model_version", "temperature", "seed", "max_output_tokens", "reasoning_effort")
    return json.dumps({k: getattr(profile, k, None) for k in keys}, ensure_ascii=False)


@dataclass(frozen=True)
class Request:
    """一份規格的生成輸入:兩種生成方式各自的 hash 分項。"""
    code: str
    items: dict                     # {生成方式: {分項: 雜湊}}

    def key(self, generation: str) -> str:
        return _sha(json.dumps(self.items[generation], sort_keys=True, ensure_ascii=False))[:32]

    @property
    def id(self) -> str:
        """還不知道會用哪一種方式時的代號(鎖、失敗紀錄、作廢紀錄用)。"""
        return _sha("".join(self.key(g) for g in (STRUCTURE, MODEL)))[:32]


def make_request(cfg, code, spec_text: str) -> Request:
    from . import spec_exec
    spec, tables = _split_tables(spec_text)
    structure_prompt = spec_exec.STRUCTURE_SYSTEM + spec_struct.build_prompt("", _examples())
    structure_program = _program_hash(spec_exec._structure_plan, skip={"build_plan"})
    model_program = _program_hash(spec_exec._generate_cases_model, spec_exec._shape_check,
                                  spec_exec._rows_fit_ddl)
    model = _model_id(cfg.role_profile("testgen"))
    common = {"規格": _sha(spec), "表定義": _sha(tables), "模型": _sha(model)}
    return Request(str(code or "(沒有代號)"), {
        # 條件怎麼整理與檢查;測資由程式每次照條件產生,產生器改了自然跟著變
        STRUCTURE: {**common, "prompt": _sha(structure_prompt), "生成方式": STRUCTURE,
                    "生成程式": structure_program},
        # 用不了程式產生才會走到這裡,所以整理條件的 prompt 與檢查變了也要重新試
        MODEL: {**common, "prompt": _sha(structure_prompt + spec_exec.testgen_system()),
                "生成方式": MODEL, "生成程式": _sha(structure_program + model_program)}})


# ------------------------------------------------------------------ 存放
def _slug(code: str) -> str:
    """目錄名稱:看得懂的部分加上雜湊(代號不同但過濾後相同的不會撞在一起)。"""
    return re.sub(r"[^A-Za-z0-9_-]", "_", code)[:60] + "-" + _sha(code)[:8]


def _digest(block: dict) -> str:
    return _sha(json.dumps({k: v for k, v in block.items() if k != "digest"},
                           sort_keys=True, ensure_ascii=False))


def place(case: dict) -> str:
    """案例在驗哪一個地方:重生之後案例編號會變,用「條件|方向」認。"""
    return f"{case.get('condition_id')}|{case.get('direction')}"


class Store:
    """目錄裡的區塊。所有讀寫失敗都收斂成「沒有」或印一行,不讓審查中斷。"""

    def __init__(self, root: Path | None = None, max_bytes: int | None = None):
        self.root = Path(root) if root is not None else env_path(
            "TESTDATA_STORE", PKG_ROOT / "testdata_store")
        self.max_bytes = (max_bytes if max_bytes is not None
                          else env_int("TESTDATA_STORE_MAX_MB", 512) * 1024 * 1024)

    def dir(self, code: str) -> Path:
        return self.root / _slug(code)

    def _write(self, path: Path, data: dict) -> bool:
        tmp = None
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.parent.mkdir(mode=0o700, exist_ok=True)
            # mkstemp 開出來就是 600;整份寫完、落到磁碟才換上,當掉時留下的是舊的那份或沒有
            fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            return True
        except (OSError, TypeError, ValueError) as e:
            print(f"[testdata] 寫不進 {path.name}({type(e).__name__}),這次不存", flush=True)
            if tmp is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
            return False

    @staticmethod
    def _read(path: Path) -> dict | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    # ---- 區塊
    def _block(self, path: Path) -> dict | None:
        b = self._read(path)
        if (b is None or b.get("version") != VERSION or b.get("status") not in (COMPLETE, INCOMPLETE)
                or b.get("digest") != _digest(b)):
            return None
        return b

    def find(self, req: Request) -> dict | None:
        """這份輸入的區塊:完成的優先(程式產生、模型產生),沒有完成的才看未完成的。"""
        found = []
        for generation in (STRUCTURE, MODEL):
            path = self.dir(req.code) / f"{req.key(generation)}.json"
            b = self._block(path)
            if b is not None and b.get("items") == req.items[generation]:
                found.append((b, path))
        found.sort(key=lambda x: x[0]["status"] != COMPLETE)
        if not found:
            return None
        block, path = found[0]
        with contextlib.suppress(OSError):
            os.utime(path)                    # 清最久沒用的看這個
        return {**block, "_path": str(path)}

    def save(self, req: Request, generation: str, status: str, payload: dict, *, gaps, cases: int,
             seconds: float, by: str, structure_skipped: str | None = None, timeouts: int = 0) -> bool:
        path = self.dir(req.code) / f"{req.key(generation)}.json"
        if status == INCOMPLETE:
            old = self._block(path)
            if old is not None and old["status"] == COMPLETE:
                return False                  # 指定重生撞到上限:不蓋掉已經完成的
        block = {"version": VERSION, "spec_code": req.code, "request": req.id, "status": status,
                 "items": req.items[generation], "generation": generation,
                 "structure_skipped": structure_skipped, "coverage_gaps": list(gaps),
                 "cases": cases, "gap_count": len(gaps), "timeouts": timeouts, "by": by,
                 "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "seconds": round(seconds, 1),
                 **payload}
        block["digest"] = _digest(block)
        if not self._write(path, block):
            return False
        # 同一份輸入換了生成方式:另一種的未完成區塊不再需要
        for other in (STRUCTURE, MODEL):
            p = self.dir(req.code) / f"{req.key(other)}.json"
            if other != generation and status == COMPLETE and p.exists():
                with contextlib.suppress(OSError):
                    p.unlink()
        with contextlib.suppress(OSError):
            self._fail_path(req).unlink()
        self._evict(keep=path)
        return True

    def _evict(self, keep: Path) -> None:
        """總量超過上限就從最久沒用的清起(剛寫的那份不清)。"""
        files = []
        for p in self.root.glob("*/*.json"):
            with contextlib.suppress(OSError):
                st = p.stat()
                files.append((st.st_mtime, st.st_size, p))
        total = sum(s for _, s, _ in files)
        for _, size, p in sorted(files):
            if total <= self.max_bytes:
                break
            if p == keep:
                continue
            with contextlib.suppress(OSError):
                p.unlink()
                total -= size

    # ---- 生成失敗的紀錄(不寫進區塊)
    def _fail_path(self, req: Request) -> Path:
        return self.dir(req.code) / f"{req.id}.fail.json"

    def note_failure(self, req: Request, reason: str, by: str) -> None:
        self._write(self._fail_path(req), {"spec_code": req.code, "reason": reason[:500], "by": by,
                                           "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")})

    # ---- 作廢
    def _void_path(self, req: Request) -> Path:
        return self.dir(req.code) / f"{req.id}.void.json"

    def void_record(self, req: Request) -> dict:
        r = self._read(self._void_path(req)) or {}
        return {"regenerated": int(r.get("regenerated") or 0),
                "places": sorted(set(r.get("places") or [])), "pinned": sorted(set(r.get("pinned") or []))}

    def void(self, req: Request, places) -> bool:
        """LLM 判斷這些地方的測資是錯的:第一次作廢(刪掉區塊,下次重生一次);重生之後同一個地方
        又被判錯,或已經重生太多次,就記下來不再重生(那幾筆之後都列成缺口)。回傳有沒有作廢。"""
        places = set(places)
        if not places:
            return False
        r = self.void_record(req)
        again = places & set(r["places"])
        fresh = places - set(r["places"])
        exhausted = r["regenerated"] >= MAX_REGENERATE
        pinned = set(r["pinned"]) | again | (fresh if exhausted else set())
        drop = bool(fresh) and not exhausted
        self._write(self._void_path(req), {"regenerated": r["regenerated"] + (1 if drop else 0),
                                           "places": sorted(set(r["places"]) | fresh),
                                           "pinned": sorted(pinned)})
        if drop:
            for generation in (STRUCTURE, MODEL):
                with contextlib.suppress(OSError):
                    (self.dir(req.code) / f"{req.key(generation)}.json").unlink()
        return drop

    # ---- 鎖與清單
    @contextlib.contextmanager
    def try_lock(self, req: Request):
        """搶這份輸入的鎖(跨行程)。搶不到時 yield False。行程結束(含當掉)作業系統自動放開。"""
        if fcntl is None:
            yield True
            return
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.dir(req.code).mkdir(mode=0o700, exist_ok=True)
            fd = os.open(self.dir(req.code) / f"{req.id}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as e:
            print(f"[testdata] 開不了鎖({type(e).__name__}),照樣生成", flush=True)
            yield True
            return
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                yield False
                return
            yield True
        finally:
            os.close(fd)

    def changed_items(self, req: Request) -> list[str]:
        """沒有區塊時,跟這份規格最近一個區塊比,是哪幾項變了(從來沒有過就是空的)。"""
        blocks = []
        for p in self.dir(req.code).glob("*.json"):
            if p.name.count(".") == 1:
                b = self._block(p)
                if b is not None:
                    with contextlib.suppress(OSError):
                        blocks.append((p.stat().st_mtime, b))
        if not blocks:
            return []
        b = max(blocks, key=lambda x: x[0])[1]
        want = req.items.get(b.get("generation")) or {}
        return [k for k in ITEMS if (b.get("items") or {}).get(k) != want.get(k)]

    def failure(self, req: Request) -> dict | None:
        return self._read(self._fail_path(req))


# ------------------------------------------------------------------ 區塊 → 測資
def materialize(block: dict, spec_text: str) -> tuple[dict, list, list] | None:
    """區塊還原成 (plan, gaps, dropped)。檢查不過回 None(當成沒有,重生)。"""
    from . import spec_exec
    try:
        gaps = list(block["coverage_gaps"])
        if block["generation"] == STRUCTURE and block["status"] == COMPLETE:
            ir = copy.deepcopy(block["ir"])
            if spec_struct.validate(ir, spec_text):
                return None
            plan, gaps = spec_struct.build_plan(spec_struct.norm_ir(ir), spec_text)
            cols = spec_exec._ddl_columns(plan["schema_ddl"])
            if not plan["cases"] or any(spec_exec._rows_fit_ddl(c["rows"], cols) for c in plan["cases"]):
                return None
            return plan, gaps, []
        stored = copy.deepcopy(block["plan"])
        if not stored.get("cases"):
            if block["status"] == COMPLETE:
                return None
            plan, dropped = {"schema_ddl": [], "conditions": [], "cases": [], "call_failed": False}, []
            gaps = gaps or ["這份規格的測資在時間上限內生不完"]
        else:
            plan, new_gaps, bad = spec_exec._shape_check(stored)
            if bad or len(plan["cases"]) != len(stored["cases"]):
                return None
            gaps = list(dict.fromkeys([*gaps, *new_gaps]))      # 存的缺口讀回來不能不見
            dropped = copy.deepcopy(block.get("dropped") or [])
        if block.get("structure_skipped"):
            plan["structure_skipped"] = block["structure_skipped"]
        if block["status"] == INCOMPLETE:
            plan["timed_out"] = True
        return plan, gaps, dropped
    except Exception as e:                      # noqa: BLE001 — 讀回來壞掉當成沒有,不中斷審查
        print(f"[testdata] 存的測資讀不起來({type(e).__name__}),重新生成", flush=True)
        return None


def _pin(plan: dict, gaps: list, dropped: list, pinned) -> tuple[dict, list, list]:
    """重生之後同一個地方又被判錯的:那幾筆不跑、記成缺口交人工。"""
    pinned = set(pinned)
    bad = [c for c in plan["cases"] if place(c) in pinned]
    if not bad:
        return plan, gaps, dropped
    names = "、".join(sorted({place(c).replace("|", " 的 ") + " 向" for c in bad}))
    return ({**plan, "cases": [c for c in plan["cases"] if place(c) not in pinned]},
            [*gaps, f"重生之後測資又被判錯,不再重生:{names},該向未驗證"],
            [*dropped, *({"case": c, "reason": "重生之後同一個地方又被判測資錯"} for c in bad)])


# ------------------------------------------------------------------ 生成
class Interrupted(Exception):
    """背景生成沒有輪到(同時生成的份數已滿):沒做完,什麼都不存,也不算撞上限。"""


_slots_lock = threading.Lock()
_slots_used = 0
_parallel: int | None = None         # 預先生成的指令用 --parallel 指定的(只影響那個行程)


def set_parallel(n: int | None) -> None:
    global _parallel
    _parallel = n


def _take_slot() -> bool:
    global _slots_used
    with _slots_lock:
        if _slots_used >= (_parallel or generate_parallel()):
            return False
        _slots_used += 1
        return True


def _release_slot() -> None:
    global _slots_used
    with _slots_lock:
        _slots_used -= 1


@dataclass
class Job:
    """一份規格的生成,在自己的執行緒與事件迴圈裡跑:審查結束、被取消都不影響它做完。"""
    cfg: object
    req: Request
    spec_text: str
    store: Store
    by: str = BY_REVIEW
    limit: float = 0.0
    force: bool = False
    background: bool = False            # 審查已經不等了(或預先生成):要佔一個背景的名額
    done: threading.Event = field(default_factory=threading.Event)
    note: dict = field(default_factory=dict)
    result: tuple | None = None         # (plan, gaps, dropped)
    block: dict | None = None           # 用到或存下來的區塊(沒存就是 None)
    reused: bool = False
    error: str | None = None
    _slot: bool = False

    def start(self) -> "Job":
        threading.Thread(target=self._run, name="testdata-generate", daemon=True).start()
        return self

    def _run(self) -> None:
        try:
            self._work()
        except Interrupted as e:
            self.error = str(e)
        except BaseException as e:          # noqa: BLE001 — 背景執行緒,原因只記類型
            self.error = f"生成時出錯({type(e).__name__})"
            self.store.note_failure(self.req, self.error, self.by)
        finally:
            if self._slot:
                _release_slot()
            with _jobs_lock:
                if _jobs.get(self._key) is self:
                    _jobs.pop(self._key)
            self.done.set()

    @property
    def _key(self) -> tuple:
        return str(self.store.root), self.req.code, self.req.id

    def _load(self) -> bool:
        block = self.store.find(self.req)
        if block is None:
            return False
        got = materialize(block, self.spec_text)
        if got is None:
            return False
        self.result, self.block, self.reused = got, block, True
        return True

    def _work(self) -> None:
        end = time.monotonic() + self.limit
        while True:
            with self.store.try_lock(self.req) as mine:
                if mine:
                    if not self.force and self._load() and not self._retry_incomplete():
                        return
                    self._generate()
                    return
            # 別的行程正在生成同一份:等它(生好就用它的)
            if not self.force and self._load():
                return
            if time.monotonic() >= end:
                raise Interrupted("別的行程正在生成同一份,等到時間上限還沒好")
            time.sleep(_POLL)

    def _retry_incomplete(self) -> bool:
        """讀到的是未完成的區塊時,要不要再試一次:只有預先生成,而且還沒連續撞到上限的次數。"""
        if self.block["status"] != INCOMPLETE:
            return False
        if self.by != BY_PREGENERATE or self.block["timeouts"] >= MAX_TIMEOUTS:
            return False
        self.result = self.block = None
        self.reused = False
        return True

    async def _gate(self) -> None:
        """每次要送模型請求前:已經是背景的,先佔到一個名額。"""
        end = time.monotonic() + self.limit
        while self.background and not self._slot:
            if _take_slot():
                self._slot = True
                return
            if time.monotonic() >= end:
                raise Interrupted("同時生成的份數已滿,沒有輪到")
            await asyncio.sleep(_POLL)

    async def _call(self):
        from . import spec_exec
        self.note["gate"] = self._gate
        spec_exec._GEN_NOTE.set(self.note)
        with llm_deadline(self.limit, MIN_LEFT_SECONDS):
            return await spec_exec.generate_cases(self.cfg, self.req.code, self.spec_text)

    def _generate(self) -> None:
        t0 = time.monotonic()
        changed = self.store.changed_items(self.req)
        if changed:
            print(f"[testdata] {self.req.code} 重新生成:{'、'.join(changed)} 變了", flush=True)
        plan, gaps, dropped = contextvars.Context().run(lambda: asyncio.run(self._call()))
        self.result = plan, gaps, dropped
        self._keep(plan, gaps, dropped, time.monotonic() - t0)

    def _keep(self, plan: dict, gaps, dropped, seconds: float) -> None:
        """照怎麼結束的決定存不存。錯誤切斷的不存;撞到時間上限的存成未完成。"""
        ended = self.note.get("ended", "done")
        if plan.get("input_incomplete") or plan.get("call_failed"):
            ended = "error"
        elif plan.get("timed_out"):
            ended = "timeout"
        elif ended == "done" and not plan.get("cases"):
            ended = "error"
        if self.note.get("transient") and ended == "done":
            # 用不了程式產生是因為那次呼叫失敗,不是規格的問題:存下來就一直是模型產生
            ended = "error"
        if ended == "error":
            self.store.note_failure(self.req, self.note.get("why") or "; ".join(map(str, gaps))
                                    or "生成沒有做完", self.by)
            return
        generation = plan.get("generation") or (
            MODEL if self.note.get("structure_skipped") or plan.get("cases") else STRUCTURE)
        skipped = plan.get("structure_skipped") or self.note.get("structure_skipped")
        if generation == STRUCTURE and ended == "done":
            if "ir" not in self.note:
                return
            payload = {"ir": self.note["ir"]}
        else:
            payload = {"plan": {k: v for k, v in plan.items() if k != "timed_out"}, "dropped": list(dropped)}
        timeouts = 0
        if ended == "timeout":
            old = self.store.find(self.req)
            timeouts = 1 + (old["timeouts"] if old is not None and old["status"] == INCOMPLETE else 0)
        if self.store.save(self.req, generation, COMPLETE if ended == "done" else INCOMPLETE, payload,
                           gaps=gaps, cases=len(plan["cases"]), seconds=seconds, by=self.by,
                           structure_skipped=skipped, timeouts=timeouts):
            self.block = self.store.find(self.req)


_jobs: dict = {}
_jobs_lock = threading.Lock()


def job_for(cfg, req: Request, spec_text: str, store: Store, **kw) -> Job:
    """這份輸入的生成工作:正在跑就用同一個,沒有就開一個。"""
    key = (str(store.root), req.code, req.id)
    with _jobs_lock:
        job = _jobs.get(key)
        if job is None or job.done.is_set():
            job = Job(cfg, req, spec_text, store, **{"limit": generate_limit(), **kw})
            _jobs[key] = job
            job.start()
        return job


@dataclass
class Obtained:
    plan: dict
    gaps: list
    dropped: list
    req: Request
    store: Store
    info: dict


def _info(block: dict | None, plan: dict, gaps, *, reused: bool, background: bool = False) -> dict:
    """MR 總結與報告用的:重用的還是新生成的、哪一天生的、完成或未完成、筆數與缺口數。"""
    b = block or {}
    return {"reused": reused, "stored": block is not None, "status": b.get("status"),
            "created_at": b.get("created_at"), "by": b.get("by"), "timeouts": b.get("timeouts", 0),
            "cases": len(plan.get("cases") or []), "gaps": len(gaps), "background": background}


async def obtain(cfg, code, spec_text: str, stop: float | None) -> Obtained:
    """這份規格的測資:有區塊就用;沒有就開始生成(或等正在生成的那一個),等到 stop 為止。
    等不到時把已經生出來的交出去(plan 帶 timed_out),生成在背景做完、存起來給下一次用。"""
    from .isolation import run_in_thread
    req, store = make_request(cfg, code, spec_text), Store()
    block = store.find(req)
    got = (await run_in_thread(materialize, block, spec_text, name="testdata-load")
           if block is not None else None)
    if got is not None:
        plan, gaps, dropped = _pin(*got, store.void_record(req)["pinned"])
        return Obtained(plan, gaps, dropped, req, store, _info(block, plan, gaps, reused=True))
    job = job_for(cfg, req, spec_text, store, force=block is not None)
    while not job.done.is_set() and (stop is None or time.monotonic() < stop):
        await asyncio.sleep(min(_POLL, 0.05 if stop is None else max(0.01, stop - time.monotonic())))
    if job.done.is_set() and job.result is not None:
        plan, gaps, dropped = copy.deepcopy(job.result)
        plan, gaps, dropped = _pin(plan, gaps, dropped, store.void_record(req)["pinned"])
        return Obtained(plan, gaps, dropped, req, store,
                        _info(job.block, plan, gaps, reused=job.reused))
    if job.done.is_set():
        plan = {"schema_ddl": [], "conditions": [], "cases": [], "timed_out": False, "call_failed": True}
        gaps = [f"測資生成失敗({job.error or '生成沒有做完'})"]
        return Obtained(plan, gaps, [], req, store, _info(None, plan, gaps, reused=False))
    job.background = True
    best = job.note.get("best")
    if best is not None:
        plan, gaps, dropped = copy.deepcopy(best)
    else:
        plan, gaps, dropped = ({"schema_ddl": [], "conditions": [], "cases": [], "call_failed": False},
                               ["測資生成超過時間上限,還沒有測資可以執行(逾時)"], [])
    plan = {**plan, "timed_out": True}
    if job.note.get("structure_skipped"):
        plan["structure_skipped"] = job.note["structure_skipped"]
    return Obtained(plan, gaps, dropped, req, store, _info(None, plan, gaps, reused=False, background=True))
