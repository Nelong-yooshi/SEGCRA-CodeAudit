"""testdata_targets — 預先生成測資時,有哪些規格要生、各自送給生成的內容是什麼。

送出的內容要跟審查時一樣(hash 才對得上),所以用審查同一份程式組:

- dbt 開啟:某個 commit 的 `specs/` 與 dbt 專案。每份規格照 project 資料夾對到 model,取資料夾裡
  沒有被同資料夾其他 model ref() 的那幾個(規則最後的輸出);各自補上表定義與上游表(沿 ref() 推,
  要連得到沙盒)。一份規格有好幾個這種 model 時各一份。
- dbt 關閉:`specs/` 的每一份規格原樣。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from . import dbt_context, pipeline, spec_index

_REF = re.compile(r"\bref\(\s*(?:['\"][^'\"]*['\"]\s*,\s*)?['\"]([^'\"]+)['\"]")


@dataclass(frozen=True)
class Target:
    code: str
    text: str | None                     # 送給生成的規格;None = 這次組不出來
    model: str | None = None
    problem: str | None = None


def _final_models(project, index, number: str) -> list[str]:
    """這個 project 資料夾裡、沒有被同資料夾其他 model ref() 的 model(專案內的相對路徑)。"""
    mine = {}
    for rel, text in project.files.items():
        path = f"{index.prefix}/{rel}" if index.prefix else rel
        if rel.endswith(".sql") and spec_index.project_of(path, index)[0] == number:
            mine[rel] = text
    used = {name for text in mine.values() for name in _REF.findall(text)}
    return sorted(rel for rel in mine if rel.rsplit("/", 1)[-1][:-len(".sql")] not in used)


def _dbt_targets(cfg, sha: str) -> list[Target]:
    ctx = dbt_context.project_context(sha, cfg.dbt)
    if ctx.error is not None or ctx.project is None:
        raise RuntimeError(f"取不回 dbt 專案:{ctx.error}")
    index = pipeline._load_spec_index({"files": []}, cfg.dbt, ctx)
    if index.error:
        raise RuntimeError(f"取不到規格:{index.error}")
    spec_index.use_index(index)
    out = []
    try:
        for number, codes in sorted(index.by_project.items()):
            if len(codes) != 1:
                out += [Target(c, None, problem=f"project {number} 有 {len(codes)} 份規格") for c in codes]
                continue
            code, models = codes[0], _final_models(ctx.project, index, number)
            if not models:
                out.append(Target(code, None, problem=f"project {number} 沒有 model"))
            for rel in models:
                path = f"{index.prefix}/{rel}" if index.prefix else rel
                mr = {"files": [{"path": path, "full_content": ctx.project.files[rel]}]}
                exec_mr = pipeline._mr_for_spec_exec(mr, ctx)
                text, _ = pipeline._with_repo_tables(index.specs[code], exec_mr)
                text, upstream = pipeline._with_upstream_tables(text, exec_mr, ctx, cfg.dbt)
                reason = (upstream or {}).get("reason")
                out.append(Target(code, None if reason else text, rel,
                                  f"上游表推不出來:{reason}" if reason else None))
    finally:
        spec_index.use_index(None)
    return out


def targets(cfg, sha: str | None) -> list[Target]:
    """sha:要看哪個 commit(真實 GitLab 模式一定要有)。取不回來時丟 RuntimeError(原因是固定文字)。"""
    from toolbox import gitlab
    gitlab.pin_review_ref(sha)
    try:
        if cfg.dbt.get("enabled") is True:
            return _dbt_targets(cfg, sha)
        index = spec_index.load_index({})
        if index.error:
            raise RuntimeError(f"取不到規格:{index.error}")
        return [Target(code, text) for code, text in sorted(index.specs.items())]
    finally:
        gitlab.pin_review_ref(None)
