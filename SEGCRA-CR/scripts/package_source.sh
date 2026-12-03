#!/usr/bin/env bash
set -euo pipefail

if (( $# > 1 )); then
    printf '用法：bash %s [Git 版本]\n' "${0##*/}" >&2
    exit 2
fi

repo_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
commit="$(git -C "$repo_dir" rev-parse --verify --end-of-options "${1:-HEAD}^{commit}")"
output="segcra-cr-${commit:0:12}.tar.gz"

# 從 Git 版本取檔，避免把本機設定及測試輸出帶進交付包。
# specs/、skills/ 等執行時會讀取的檔案隨程式交付。
set -o noclobber
git -C "$repo_dir" archive --format=tar.gz "$commit" -- \
    LICENSE SEGCRA-CR ':(exclude)SEGCRA-CR/docs' > "$output"
printf '%s\n' "$output"
