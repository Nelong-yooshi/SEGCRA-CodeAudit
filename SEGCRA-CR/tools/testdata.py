#!/usr/bin/env python3
"""testdata — 執行驗證的測資:預先生成、看狀態。

不在審 MR 的時候跑:部署、升版、改了共用的表定義之後,或每晚沒人用的時候。生好的存進審查服務讀的
同一個目錄(TESTDATA_STORE),審查時直接用。設定(模型、GitLab、沙盒)跟審查服務一樣,用同一個帳號跑。

用法:
  python tools/testdata.py generate                 # 全部規格;已經有的跳過
  python tools/testdata.py generate R-140 R-201     # 只生這幾份
  python tools/testdata.py generate R-140 --force --limit 7200   # 重生,可以給更長的上限
  python tools/testdata.py list                     # 每份規格的狀態

離開碼:0 = 都好了;1 = 有沒生好的(未完成、失敗、組不出來);2 = 沒辦法開始(設定或連線)。
"""
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from orchestrator import testdata_store as ts                    # noqa: E402
from orchestrator.config import load_config                      # noqa: E402
from orchestrator.testdata_targets import targets                # noqa: E402

_WAY = {ts.STRUCTURE: "程式產生", ts.MODEL: "模型產生"}


def _label(target) -> str:
    return target.code + (f"({target.model})" if target.model else "")


def _state(store, req) -> tuple[str, bool]:
    """(給人看的狀態, 好了沒有)。"""
    b = store.find(req)
    if b is not None:
        state = ("完成" if b["status"] == ts.COMPLETE
                 else f"未完成(超過生成的時間上限,連續 {b['timeouts']} 次"
                      + (",不再自動重試;要重生用 --force" if b["timeouts"] >= ts.MAX_TIMEOUTS else "") + ")")
        text = (f"{state};{_WAY[b['generation']]};{b['cases']} 筆、缺口 {b['gap_count']} 個;"
                f"{b['created_at']} {b['by']},{b['seconds']:g} 秒")
        if b.get("structure_skipped"):
            text += f";用不了程式產生:{b['structure_skipped']}"
        pinned = store.void_record(req)["pinned"]
        if pinned:
            text += f";重生後又被判錯、不再重生 {len(pinned)} 個地方"
        return text, b["status"] == ts.COMPLETE
    changed = store.changed_items(req)
    text = "還沒生" + (f"(之前的對不上:{'、'.join(changed)} 變了)" if changed else "")
    fail = store.failure(req)
    if fail:
        text += f";上次生成失敗 {fail.get('at')}({fail.get('by')}):{fail.get('reason')}"
    return text, False


def _print_states(cfg, store, chosen) -> bool:
    good = True
    for t in chosen:
        if t.text is None:
            print(f"{_label(t)}:生不了:{t.problem}")
            good = False
            continue
        text, ok = _state(store, ts.make_request(cfg, t.code, t.text))
        print(f"{_label(t)}:{text}")
        good = good and ok
    return good


def _generate(cfg, store, chosen, *, force: bool, limit: float, parallel: int) -> None:
    todo, running = [t for t in chosen if t.text is not None], []
    while todo or running:
        while todo and len(running) < parallel:
            t = todo.pop(0)
            req = ts.make_request(cfg, t.code, t.text)
            print(f"[{time.strftime('%H:%M:%S')}] {_label(t)} 開始", flush=True)
            running.append((t, ts.job_for(cfg, req, t.text, store, by=ts.BY_PREGENERATE,
                                          background=True, force=force, limit=limit)))
        for item in [x for x in running if x[1].done.is_set()]:
            running.remove(item)
            t, job = item
            how = job.error or ("已經有了" if job.reused else "生好了" if job.block else "沒有存下來")
            print(f"[{time.strftime('%H:%M:%S')}] {_label(t)} {how}", flush=True)
        time.sleep(ts._POLL)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="執行驗證的測資:預先生成、看狀態。")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, text in (("generate", "把規格的測資先生好"), ("list", "列出每份規格的狀態")):
        p = sub.add_parser(name, help=text)
        p.add_argument("codes", nargs="*", help="規格代號;不給就是全部")
        p.add_argument("--ref", default="HEAD", help="看哪個分支的規格(預設:預設分支)")
        if name == "generate":
            p.add_argument("--force", action="store_true", help="已經有的也重生")
            p.add_argument("--limit", type=float, default=None,
                           help="每份最多幾秒(預設 TESTDATA_GENERATE_SECONDS)")
            p.add_argument("--parallel", type=int, default=None,
                           help="一次生幾份(預設 TESTDATA_GENERATE_PARALLEL)")
    args = ap.parse_args(argv)
    if not ts.enabled():
        print("TESTDATA_REUSE 是關的:測資不存也不重用")
        return 2
    limit = getattr(args, "limit", None) or ts.generate_limit()
    parallel = getattr(args, "parallel", None) or ts.generate_parallel()
    if limit <= 0 or parallel < 1:
        ap.error("--limit 與 --parallel 要大於 0")
    cfg, store = load_config(), ts.Store()
    from toolbox import gitlab
    try:
        sha = gitlab.resolve_ref(args.ref) if gitlab.REAL_MODE else None
        found = targets(cfg, sha)
    except Exception as e:                   # noqa: BLE001 — 不印原文(可能帶主機位址)
        print(f"取不到規格清單({e if type(e) is RuntimeError else type(e).__name__})")
        return 2
    chosen = [t for t in found if not args.codes or t.code in args.codes]
    missing = sorted(set(args.codes) - {t.code for t in found})
    for code in missing:
        print(f"{code}:沒有這份規格")
    if args.cmd == "generate":
        if parallel > ts.generate_parallel():
            ts.set_parallel(parallel)
        _generate(cfg, store, chosen, force=args.force, limit=limit, parallel=parallel)
        print()
    good = _print_states(cfg, store, chosen)
    return 0 if good and not missing else 1


if __name__ == "__main__":
    sys.exit(main())
