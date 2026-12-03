"""環境變數的掃描與程式設定一致性。"""
import pytest

from orchestrator.env_registry import (PKG_ROOT, scan_file, scan_repo,
                                       scan_repo_dynamic)

# 名稱算不出來的讀法要逐一列出，避免掃描漏掉參數。
# 認帳用的清單,比對 (檔案, 表達式原文) 而不是行號——行號會因為上下改動而變。
_KNOWN_DYNAMIC = {
    # helper 本體:名稱是參數,實際的名稱在呼叫端(那些是字串常值,照樣掃得到)
    ("orchestrator/config.py", "os.environ[name]"),
    ("orchestrator/config.py", "os.environ.get(name)"),
    ("orchestrator/config.py", "_env_text(name)"),           # env_text、env_int、env_path 的本體
    # 把 config/sandbox.env 的內容塞進環境:鍵來自那個檔案,不是程式寫死的
    ("orchestrator/spec_exec.py", "os.environ.setdefault(k.strip(), v.strip())"),
}


def test_名稱算不出來的讀法會被列出來(tmp_path):
    """只驗「沒有未認帳的」不夠:整個不收集的話那份清單是空的,測試照樣綠。
    這條從正面驗——這種寫法一定要出現在清單裡。"""
    from orchestrator.env_registry import _scan

    f = tmp_path / "x.py"
    f.write_text('import os\nk = "A"\na = os.getenv(f"SANDBOX_{k}")\n'
                 'b = os.environ[k]\nc = os.getenv("REAL_NAME")\n', encoding="utf-8")
    static, dynamic = _scan(f, "x.py")
    assert [r.name for r in static] == ["REAL_NAME"]
    assert len(dynamic) == 2, [r.name for r in dynamic]
    assert all(r.where.startswith("x.py:") for r in dynamic)


def test_動態讀法只有已知的那幾處():
    """`os.getenv(f"SANDBOX_{x}")` 這種寫法掃不出名稱。默默跳過的話,掃描少看一個
    參數而這裡照樣綠。新增動態讀法時需確認來源並列入清單。"""
    unknown = sorted((r.where, r.name) for r in scan_repo_dynamic()
                     if (r.where.split(":")[0], r.name) not in _KNOWN_DYNAMIC)
    assert unknown == [], f"沒認帳的動態讀法:{unknown}"


def test_掃描範圍含進入點():
    """掃描也要涵蓋部署人員直接執行的入口。"""
    from orchestrator.env_registry import SCAN_DIRS, SCAN_FILES
    assert "tools" in SCAN_DIRS and "demo.py" in SCAN_FILES
    where = [r.where for reads in scan_repo().values() for r in reads]
    assert any(w.startswith("demo.py") for w in where), "demo.py 沒有被掃到"


def test_範例設定檔裡的變數都有人讀():
    """範例設定檔只能使用程式認得的變數。"""
    names = scan_repo()
    for sample in sorted((PKG_ROOT / "config").glob("*.env.example")):
        for line in sample.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                name = line.split("=", 1)[0].strip()
                assert name in names, f"{sample.name} 的 {name} 沒有被程式讀取"


def test_同一個參數在不同地方的預設值要一致():
    """多處讀同一個參數卻寫了不同的預設值,是程式本身的不一致:實際用到哪一個要看
    誰先被 import。"""
    bad = []
    for name, reads in scan_repo().items():
        values = {r.default_value for r in reads if r.default_value is not None}
        if len(values) > 1:
            bad.append(f"{name}:{values}({[r.where for r in reads]})")
    assert bad == [], "\n".join(bad)


def test_掃描範圍不是空的():
    """路徑算錯時上面每一條都會變成永遠綠的斷言。"""
    found = scan_repo()
    assert len(found) >= 20, found


# ─────────────────── 掃描本身的行為 ───────────────────

@pytest.mark.parametrize("src,want", [
    ('import os\nx = os.environ["A_VAR"]', "A_VAR"),
    ('import os\nx = os.environ.get("B_VAR", "d")', "B_VAR"),
    ('import os\nx = os.getenv("C_VAR")', "C_VAR"),
    ('from os import getenv\nx = getenv("D_VAR")', "D_VAR"),
    # import 的寫法換一種就掃不到的話,新增的參數會靜悄悄繞過文件要求
    ('from os import environ\nx = environ.get("D1_VAR")', "D1_VAR"),
    ('from os import environ\nx = environ["D2_VAR"]', "D2_VAR"),
    ('import os as o\nx = o.environ.get("D3_VAR")', "D3_VAR"),
    ('import os as o\nx = o.getenv("D4_VAR")', "D4_VAR"),
    ('import os as o\nx = o.environ["D5_VAR"]', "D5_VAR"),
    ('import os\nos.environ.setdefault("E_VAR", "1")', "E_VAR"),
    ('x = env_seconds("F_VAR", 60)', "F_VAR"),          # helper:檔案裡沒有 os.environ
    ('x = _env_float("G_VAR", 0, 1)', "G_VAR"),
    ('from .config import env_seconds\nx = config.env_seconds("H_VAR", 1)', "H_VAR"),
])
def test_各種讀法都掃得到(tmp_path, src, want):
    f = tmp_path / "m.py"
    f.write_text(src, encoding="utf-8")
    assert [r.name for r in scan_file(f)] == [want]


@pytest.mark.parametrize("src", [
    'x = os.environ.get(name)',                  # 變數,不是常值:列不出名字
    'x = some_other("I_VAR", 1)',                # 不是讀環境變數的 helper
    'x = "J_VAR"',
])
def test_不是讀環境變數的不算(tmp_path, src):
    f = tmp_path / "m.py"
    f.write_text("import os\n" + src, encoding="utf-8")
    assert scan_file(f) == []


def test_語法壞掉的檔案不讓整個掃描炸掉(tmp_path):
    f = tmp_path / "broken.py"
    f.write_text("def (((", encoding="utf-8")
    assert scan_file(f) == []


def test_預設值算得出來與算不出來分得出(tmp_path):
    f = tmp_path / "m.py"
    f.write_text('import os\n'
                 'a = os.environ.get("LIT", "60")\n'
                 'b = os.environ.get("FOLDED", str(1024 * 1024))\n'
                 'c = os.environ.get("DERIVED", PKG_ROOT / "x")\n', encoding="utf-8")
    got = {r.name: r.default_value for r in scan_file(f)}
    assert got == {"LIT": "60", "FOLDED": "1048576", "DERIVED": None}


def test_setdefault_設的值不算預設值(tmp_path):
    """評測在 run_eval.py 把 LLM_SEED 設成 42;那是評測要的固定值,不是程式的預設值。
    名稱照樣要收 —— 它也是一個可以設的參數。"""
    f = tmp_path / "m.py"
    f.write_text('import os\nos.environ.setdefault("SEEDY", "42")\n', encoding="utf-8")
    read = scan_file(f)[0]
    assert read.name == "SEEDY" and read.default_value is None


# 直接讀、沒有值時退到別的東西的地方,每一個都要有理由。新加的環境變數用 config.py 的 helper
# (設了但是空的:文字、整數、路徑就停;秒數、開關警告並用預設)。
DIRECT_FALLBACK_OK = {
    "GITLAB_WEBHOOK_SECRET": "空的或沒設時 webhook 那條路一律 401(等於停用),不會退到別的密鑰",
    "SANDBOX_MSSQL_PASSWORD": "空的或沒設時沙盒登入失敗、執行驗證記無法完成,不會退到別的帳密",
    "SEGCRA_DUMP_PROMPTS": "開發除錯用的開關,空的等於沒開",
}


def test_直接讀環境變數又退到預設值的地方_每一個都有理由():
    from orchestrator.env_registry import scan_repo_fallbacks
    found = scan_repo_fallbacks()
    names = {name for name, _ in found}
    unexplained = sorted((n, w) for n, w in found if n not in DIRECT_FALLBACK_OK)
    assert not unexplained, f"改用 config.py 的 helper,或寫進 DIRECT_FALLBACK_OK 並寫理由:{unexplained}"
    assert set(DIRECT_FALLBACK_OK) <= names, f"已經不直接讀了,從清單拿掉:{set(DIRECT_FALLBACK_OK) - names}"


@pytest.mark.parametrize("src", ['os.environ.get("X", "d")', 'os.environ.get("X") or "d"',
                                 'os.getenv("X", "d")'])
def test_退到預設值的寫法都掃得到(tmp_path, src):
    from orchestrator.env_registry import _fallback_reads
    f = tmp_path / "m.py"
    f.write_text(f"import os\nv = {src}\n", encoding="utf-8")
    assert [n for n, _ in _fallback_reads(f, "m.py")] == ["X"]
