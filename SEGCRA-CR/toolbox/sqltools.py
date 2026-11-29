"""sqltools 工具模組 — 確定性 SQL 分析(AST / lint / rule-base),行程內直接呼叫。

run_rules() 是組織既有 rule-base 的掛載點:預設先放三條示範規則,
導入時把既有規則逐條移植進 RULES。
"""
import json
import logging
import os
import re
from typing import NamedTuple

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from orchestrator.config import env_seconds, env_text
from orchestrator.isolation import run_isolated
from toolbox import sql_primitives

logging.disable(logging.INFO)  # sqlfluff 的 INFO 輸出會灌爆 stderr

# 規則程式跑在 MS SQL 上。用別的方言解析,T-SQL 的方括號識別字、TOP、WITH (NOLOCK)
# 會解析失敗,AST 規則(R001 DML 無 WHERE、R002 SELECT * …)就整組跳過。
# 正式環境只會是 tsql;其他方言是開發測試用的,設了就一直提醒(啟動時、每一份審查、報告與 MR 總結)。
# 設了但是空的就停:空字串交給 sqlglot 會變成它的預設方言,不是 tsql
DIALECT = env_text("SQL_DIALECT", "tsql")
if DIALECT != "tsql":
    print(f"[sqltools] 警告:SQL_DIALECT={DIALECT}(開發測試用;正式環境是 tsql),審查結果會跟正式環境不同",
          flush=True)


def parse_statements(sql: str):
    """把一份 SQL 解析成語句清單。解析失敗會丟例外,呼叫端自己決定怎麼處理。

    公開的名字:`pipeline` 與 `dbt_affected` 都在用它(#82 review)。
    """
    return sqlglot.parse(sql, dialect=DIALECT)


def _skip_block_comment(sql: str, i: int, end: int) -> int:
    """跳過從 i 開始的區塊註解,回傳註解後的位置。

    **T-SQL 的區塊註解可以巢狀**:`/* a /* b */ 還在註解裡 */`。只找第一個 `*/` 的話,
    內層一閉合就以為註解結束了,夾在中間的分號會被當成切點。沒收尾的吃到結尾。
    """
    depth, i = 1, i + 2
    while i < end and depth:
        if sql.startswith("/*", i):
            depth, i = depth + 1, i + 2
        elif sql.startswith("*/", i):
            depth, i = depth - 1, i + 2
        else:
            i += 1
    return i


def _segments(sql: str):
    """把 SQL 掃成一段一段,吐出 `(種類, 起, 迄)`。種類:
    `code` / `string` / `ident` / `line_comment` / `block_comment`。

    **字串/識別字/註解的跳過規則只留這一份**:字串 `''` 跳脫、`[...]` 裡的 `]]` 與
    `"..."` 裡的 `""` 是跳脫(代表一個字面 `]`/`"`,不是結束)、行註解停在換行前、區塊
    註解可巢狀、沒收尾的吃到檔尾。`_scan_code`、切句、`strip_comments`、`prepare_sql` 的
    開頭註解、注入掃描的註解抽取都走它——跳脫規則各寫一份,就會有一邊補了另一邊沒補:
    `find("]")` 不認 `]]`、`[a]]--b]` 的識別字被攔腰當成註解、`[a]];b]` 的分號被當成切點、
    巢狀 `/* /* */ */` 在第一個 `*/` 就收尾而漏掉後半。
    """
    i, n, code = 0, len(sql), 0
    while i < n:
        ch = sql[i]
        if ch == "'":                        # 字串
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":   # '' 跳脫
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            else:
                j = n
            kind, end = "string", j
        elif ch in '"[':                     # 以引號或方括號包起來的識別字
            close = '"' if ch == '"' else "]"
            j = i + 1
            while j < n:
                if sql[j] == close:
                    if j + 1 < n and sql[j + 1] == close:  # ]] 或 "" 跳脫
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            else:
                j = n
            kind, end = "ident", j
        elif sql.startswith("--", i):        # 行註解:停在換行前(換行屬於 code)
            j = sql.find("\n", i)
            kind, end = "line_comment", (n if j < 0 else j)
        elif sql.startswith("/*", i):        # 區塊註解(T-SQL 可巢狀)
            kind, end = "block_comment", _skip_block_comment(sql, i, n)
        else:
            i += 1
            continue
        if code < i:
            yield "code", code, i
        yield kind, i, end
        i = code = end
    if code < n:
        yield "code", code, n


def _scan_code(sql: str):
    """逐一吐出「不在字串、識別字、註解裡」的位置與字元:`(位置, 字元)`。

    切句的兩個掃描器(分號、行首關鍵字)共用這一份(底層是 `_segments`);對外的樣子
    不變:只吐 code 段的每個字元。
    """
    for kind, a, b in _segments(sql):
        if kind == "code":
            for i in range(a, b):
                yield i, sql[i]


def _semicolon_cuts(sql: str) -> list[int]:
    """分號的位置(切在分號**後面**)。字串、識別字、註解裡的分號不算。

    **自己掃而不是用 sqlglot 的 tokenizer**:斷詞對沒收尾的引號或區塊註解會整個
    失敗,而那正是這道要擋的手法 —— 在檔尾加一個 `'` 或 `/*`,整份就退回一次解析,
    前面那句 `DELETE FROM t;` 的 blocker 又不見了,比巢狀運算式更容易做出來。

    沒收尾的就吃到檔尾:那一段變成最後一「句」,解析失敗記成錯誤,**前面的句子照樣
    逐句解析**。切錯的代價也只是那一段解析不了,不會吃掉別句。
    """
    return [i + 1 for i, ch in _scan_code(sql) if ch == ";"]


class Chunk(NamedTuple):
    """切出來的一句。

    text         這一句的原文(含前面的註解與空白)
    line_offset  它在檔案裡的起始行 - 1(解析錯誤的行號要加上它才對得回原檔)
    start        **第一個有意義的字元**在整份 SQL 裡的位置(跳過前面的空白與註解)
                 —— 要寫出「這一句在第幾行」「它是不是那一行的第一段內容」時用它
    """
    text: str
    line_offset: int
    start: int


def _first_token(sql: str, i: int, end: int) -> int:
    """從 i 往後找第一個不是空白/分號、也不在註解裡的位置;整段都是空白與註解時回 end。

    走 _segments(與切句、去註解、注入掃描共用同一份跳脫規則):字串裡的 `--`、
    `[a]]--b]` 的 `--b]`、巢狀區塊註解都不會被誤判成註解。自己再寫一份跳過規則,就會
    有一邊補了跳脫另一邊沒補——那正是這張要收掉的那種債。"""
    sub = sql[i:end]
    for kind, a, b in _segments(sub):
        if kind in ("line_comment", "block_comment"):
            continue
        if kind in ("string", "ident"):
            return i + a                 # 字串/識別字的內容就是第一個 token
        for k in range(a, b):            # code 段:略過前導空白與分號
            if not (sub[k].isspace() or sub[k] == ";"):
                return i + k
    return end


def strip_comments(sql: str) -> str:
    """把註解換成等長的空白,**字串常值與識別字原樣保留**;換行留著,行號不變。

    用途是「送出去的內容不該帶註解」(例如送仲裁:註解不影響執行結果,仲裁也用不到,
    但 MR 作者可以在裡面寫陳述句影響判斷)。

    跟切句共用同一份跳過規則(`_segments`):字串裡的 `--` 不是註解開頭、區塊註解可
    巢狀、`[a]]--b]` 的 `--b]` 在識別字裡不是註解。各寫一份的話,一邊補了跳脫規則
    另一邊沒補,就會有一種寫法在某一條路上被當成註解切掉。
    """
    out = list(sql)
    for kind, a, b in _segments(sql):
        if kind in ("line_comment", "block_comment"):
            for k in range(a, b):
                if out[k] != "\n":          # 換行留著,行號不變
                    out[k] = " "
    return "".join(out)

def statement_chunks(sql: str) -> list[Chunk]:
    """依分號切成一句一句。

    切句用自己的掃描器(見 `_semicolon_cuts`):字串常值與註解裡的分號不算,
    沒收尾的引號或註解也不會讓整份退回一次解析。

    **切句的邏輯只留這一份**:預掃逐句解析、展開後的行號對回原始檔、受影響 model 的
    逐句比較,三處都用它。各寫各的時候,補了一處就會漏掉另外兩處。
    """
    cuts = _semicolon_cuts(sql)
    if not cuts:
        return []
    out, start = [], 0
    for cut in cuts + ([len(sql)] if cuts[-1] < len(sql) else []):
        chunk = sql[start:cut]
        if chunk.strip(" \t\r\n;"):
            out.append(Chunk(chunk, sql.count("\n", 0, start),
                             _first_token(sql, start, cut)))
        start = cut
    return out


# 語句開頭的關鍵字。**沒有分號的多句**要靠它們切:`DELETE FROM t` 換行接
# `SELECT 1 AS x`,兩句都正確但沒有分號,整份當成一句就解析不了 —— 於是一條 AST 規則
# 都不跑,那句 `DELETE` 沒有 WHERE 的 blocker 也跟著不見。T-SQL 不寫分號很常見。
_STMT_KEYWORDS = (
    "SELECT", "INSERT", "UPDATE", "DELETE", "MERGE", "WITH", "TRUNCATE",
    "CREATE", "ALTER", "DROP", "GRANT", "REVOKE", "DENY", "BACKUP", "RESTORE",
    "EXEC", "EXECUTE", "DECLARE", "SET", "PRINT", "USE", "IF", "WHILE", "BEGIN",
)
# `.match(sql, i)` 本身就從 i 開始比,不要加 `^`:沒有 MULTILINE 時 `^` 只在整份的
# 開頭才成立,加了就等於永遠不切。
_KEYWORD_LINE_RE = re.compile(r"(?i)[ \t]*(?:" + "|".join(_STMT_KEYWORDS) + r")\b")
# 同一份關鍵字,但比對任意位置(剝掉 `IF 條件` 之後找語句從哪裡開始)
_KEYWORD_ANY_RE = re.compile(r"(?i)(?<![\w.@\[])(?:" + "|".join(_STMT_KEYWORDS) + r")\b")


def _keyword_cuts(sql: str) -> list[int]:
    """每一行的開頭位置,**而且那一行以語句關鍵字開頭、又不在字串或註解裡**。

    只認「行首」而不是任何位置:在行中認關鍵字會把 `WHERE x IN (SELECT …)` 切斷。
    """
    return [i + 1 for i, ch in _scan_code(sql)
            if ch == "\n" and _KEYWORD_LINE_RE.match(sql, i + 1)]


_GO_ONLY_RE = re.compile(r"(?i)^\s*GO\s*;?\s*$")


def _go_line_bounds(text: str) -> list[tuple[int, int]]:
    """每個「只有 GO」的行的 (起, 迄含換行)。GO 是腳本分批的寫法、不是 SQL,切分時當作
    邊界、那一行本身丟掉 —— 否則 `UPDATE … WHERE` 換行接 `GO` 換行接 `DELETE FROM t`
    會因為 GO 黏在第一段而整段解析不了。字串或註解裡的 GO 不算(只取 `_scan_code` 看到
    的真換行當行首)。"""
    starts = [0] + [i + 1 for i, ch in _scan_code(text) if ch == "\n"]
    bounds = []
    for ls in starts:
        le = text.find("\n", ls)
        end = len(text) if le < 0 else le + 1
        if _GO_ONLY_RE.match(text[ls:end]):
            bounds.append((ls, end))
    return bounds


def _looks_multi_statement(text: str) -> bool:
    """看起來是沒分號的多句:**兩行以上以語句關鍵字開頭**。

    解析退回 `Command`、又長這樣的段落要試著切開跑規則(`DECLARE @x INT` 換行接
    `SELECT * FROM t` 應報 R002),不能原樣採用、看起來跟掃過了沒問題一樣。單獨一句的
    `SET NOCOUNT ON`、`PRINT 1` 只有一行關鍵字,不算,照原樣採用。
    """
    return len(_keyword_cuts(text)) + bool(_KEYWORD_LINE_RE.match(text)) >= 2


def _parse_list(text: str):
    """解析成語句清單;解析器自己的錯回 None(呼叫端當作「看不懂」)。"""
    try:
        return [st for st in parse_statements(text) if st is not None]
    except (SqlglotError, RecursionError):
        return None


def _is_command(statements) -> bool:
    return any(isinstance(st, exp.Command) or st.find(exp.Command) is not None
               for st in statements)


def _one_parsed_statement(text: str) -> bool:
    """`text` 解析後**恰好一句、真的解析懂(不退回 `Command`)、寫入語句也沒被吃掉**。

    合併判斷用它:`UPDATE dbo.accounts` 接下一行的 `SET …` 合起來是一句真正的 `UPDATE`,
    代表那不是語句邊界、是同一句的續行,不該切。`DECLARE @x INT` 接 `SELECT *` 合起來只
    退回 `Command`(沒真的解析懂),不算一句,要切開。`EXEC dbo.p` 接 `DELETE t` 會被併成
    `EXECUTE … DELETE AS t`、`DELETE` 不見了(`_block_unclear`),也不算。
    """
    statements = _parse_list(text)
    if statements is None or len(statements) != 1:
        return False
    return not _is_command(statements) and not _block_unclear(text, statements)


def _acceptable_piece(text: str) -> bool:
    """切出來的一段**可以採用**:要嘛是一句真正解析懂的語句,要嘛是 sqlglot 不建模、
    單獨一行的良性 `Command`(`DECLARE`、`SET NOCOUNT ON`、`PRINT 1` 這種)。

    看起來是多句、卻還退回 `Command` 的段落不算(沒真的切乾淨),回去記成無法解析,
    不讓「DECLARE 換行接 SELECT *」原樣採用、看起來像掃過了沒問題。
    """
    statements = _parse_list(text)
    if statements is None or len(statements) != 1 or _block_unclear(text, statements):
        return False
    if _is_command(statements):
        return not _looks_multi_statement(text)   # 良性單句 Command 可以;多句 Command 不行
    return True


def _split_by_keyword(text: str, line_offset: int) -> list[Chunk] | None:
    """解析不了的一段,改以行首的語句關鍵字再切 —— 但**先確認那裡真的是沒分號的斷句**。

    `_STMT_KEYWORDS` 含 `SET`,所以 `UPDATE t` 換行接 `SET a = 1 WHERE …` 的 `SET` 也會被
    當成切點,把一句合法的 `UPDATE` 從中間切成「沒有 WHERE 的 UPDATE」而誤報 R001。所以
    先在每個行首關鍵字切一刀,再**貪婪合併**:相鄰兩段合起來若是一句真正解析懂的語句
    (見 `_one_parsed_statement`),就代表沒分號、是同一句的續行,合回去;合起來不是一句
    (兩句、退回 Command、或寫入語句被吃掉)才留成邊界。`UPDATE…SET…WHERE`、`INSERT…SELECT`
    自動黏回一句;真正沒分號的兩句(`DELETE …` 換行接 `SELECT …`、`DECLARE` 接 `SELECT *`)
    才切開;沒有 WHERE 的 `UPDATE t` 換行接 `SET a = 1` 合回去仍是一句沒有 WHERE 的 UPDATE,
    照樣報 R001。

    合完每段都要能採用(見 `_acceptable_piece`)才算數;任一段切不乾淨就回 None,由呼叫端
    照舊記成解析失敗 —— 不把「一句壞掉」變成「好幾句壞掉」。
    """
    cuts = set(_keyword_cuts(text))
    for ls, end in _go_line_bounds(text):   # 單行 GO 當邊界(前後都斷開)
        cuts.update((ls, end))
    bounds = [0] + sorted(cuts) + [len(text)]
    spans = [(a, b) for a, b in zip(bounds, bounds[1:])
             if text[a:b].strip(" \t\r\n;") and not _GO_ONLY_RE.match(text[a:b])]
    if len(spans) < 2:
        return None
    merged = [list(spans[0])]
    for a, b in spans[1:]:
        start = merged[-1][0]
        if _one_parsed_statement(text[start:b]):   # 合起來是一句 → 續行,不切
            merged[-1][1] = b
        else:
            merged.append([a, b])
    if len(merged) < 2:
        return None
    out = []
    for a, b in merged:
        seg = text[a:b]
        if not _acceptable_piece(seg):             # 有一段切不乾淨 → 當作沒切過
            return None
        out.append(Chunk(seg, line_offset + text.count("\n", 0, a),
                         _first_token(text, a, b)))
    return out


# 程序性的區塊。T-SQL 的 `BEGIN … END`、`BEGIN TRY … END TRY`、`IF 條件 <一句>`
# 這些,sqlglot 不是整段退回 `Command`(只剩原文、沒有語法樹),就是解析成別的東西
# (`IF @x = 1` 換行接 `DELETE FROM t` 會被讀成條件 `@x = 1 AS DELETE`,刪除變成讀取)。
# 兩種都讓裡面的寫入語句對規則層消失,而且報告長得跟掃過了沒問題一樣。
_BLOCK_EDGE_RE = re.compile(
    r"(?i)^\s*(?:BEGIN\s+TRY|BEGIN\s+CATCH|END\s+TRY|END\s+CATCH"
    r"|BEGIN(?!\s+TRAN)|END|GO)\b")
_COND_HEAD_RE = re.compile(r"(?i)^\s*(?:IF|WHILE|ELSE)\b")
# 區塊的結尾。`BEGIN TRY … END TRY` 的 END 在最後面,只剝開頭的話,剝完仍然解析不了。
_BLOCK_TAIL_RE = re.compile(r"(?i)(?:END\s+TRY|END\s+CATCH|END|GO)\s*;?\s*$")
# 程序、函式、觸發程序的標頭。`CREATE PROCEDURE` 解析得出 `Create`(裡面的寫入語句
# 走語法樹找得到),但 `ALTER PROCEDURE`、`CREATE TRIGGER` 會整段退回 `Command` ——
# 標頭剝到 `AS` 為止,剩下的本體照常逐句解析。
_PROC_HEAD_RE = re.compile(
    r"(?i)^\s*(?:CREATE|ALTER)\s+(?:OR\s+ALTER\s+)?"
    r"(?:PROC|PROCEDURE|FUNCTION|TRIGGER)\b[\s\S]{0,2000}?\bAS\b")
# 原文裡出現、但語法樹裡找不到的寫入語句 = 解析把它吃掉了
_WRITE_WORD_RE = re.compile(r"(?i)(?<![\w.@\[])(DELETE|UPDATE|INSERT|MERGE|DROP|TRUNCATE)\b")
_WRITE_NODES = (exp.Delete, exp.Update, exp.Insert, exp.Merge, exp.Drop, exp.TruncateTable)


class _BlockNotParsed(Exception):
    """程序性區塊剝不開。自己的型別,不是解析器丟的 —— 訊息是我們寫的固定字串,
    不含 MR 的原文(解析失敗的說明會貼回 MR 留言,見 parse_error_text)。"""


def _writes_seen(statements) -> int:
    return sum(len(list(st.find_all(*_WRITE_NODES))) + isinstance(st, _WRITE_NODES)
               for st in statements if st is not None)


def _code_text(sql: str) -> str:
    """把字串常值與註解挖掉、只留程式碼本身(長度不變,挖掉的位置填空白)。

    判斷「原文寫著 DELETE 卻不在語法樹裡」時要用它:`-- DELETE FROM t` 只是註解,
    算進去的話,一個純註解的段落會被判成「寫入語句消失了」而報成無法解析。
    """
    keep = bytearray(b" ") * len(sql)
    for i, ch in _scan_code(sql):
        keep[i] = ord(ch) if ch.isascii() else ord("x")
    return keep.decode("ascii")


def _block_unclear(text: str, statements) -> bool:
    """這一段是不是「裡面的寫入語句對規則層消失了」。

    兩種都算:解析退回 `Command`(只剩原文),或原文寫著 `DELETE`/`UPDATE`… 而語法樹裡
    一個都找不到。只有註解或 `END` 這種沒有寫入字樣的段落不算 —— 它們本來就沒東西可驗。
    """
    if not _WRITE_WORD_RE.search(_code_text(text)):
        return False
    if _writes_seen(statements) == 0:
        return True
    return any(isinstance(st, exp.Command) or st.find(exp.Command) is not None
               for st in statements if st is not None)


def _strip_block_heads(text: str) -> tuple[str, int]:
    """把區塊的外框剝掉:`BEGIN TRY`、`END CATCH`、`IF 條件`、`WHILE 條件` 這些。
    回傳(剝完的內文, 從原文開頭被剝掉的字元數)—— 後者讓切出來的段落對得回原始位置。

    條件剝到第一個語句關鍵字為止。剝錯了不會有事:呼叫端只在「剝完解析得過、而且原文
    寫著的寫入語句都在語法樹裡」時才採用,否則照舊記成解析失敗。
    """
    front = 0
    prev = None
    while prev != text:
        prev = text
        m = _BLOCK_EDGE_RE.match(text) or _PROC_HEAD_RE.match(text)
        if m:
            front += m.end()
            text = text[m.end():]
            continue
        tail = _BLOCK_TAIL_RE.search(text)
        if tail:
            text = text[:tail.start()]
            continue
        if _COND_HEAD_RE.match(text):
            after = _KEYWORD_ANY_RE.search(text, _COND_HEAD_RE.match(text).end())
            if after:
                front += after.start()
                text = text[after.start():]
    return text, front


def parsed_chunks(sql: str, catch=(SqlglotError, RecursionError)
                  ) -> list[tuple[Chunk, list, Exception | None]]:
    """切句 + 逐句解析,一次做完:[(這一句, 解析出來的語句, 解析失敗的例外或 None)]。

    **三處共用這一個進入點**(預掃的規則層、展開後行號對回原始檔、受影響 model 的
    比較):切句與「解析不了時怎麼辦」只留一份,補一處不會漏掉另外兩處。

    兩層:先依分號切;某一段解析不了,再試著以行首的語句關鍵字切開(沒有分號的多句
    T-SQL),每一段都解析得過才採用。兩層都不行,那一段就記成解析失敗 —— 失敗只影響
    那一段,其他句照常。

    整份連一個分號都沒有時也走同一條路:整份當成一段,解析不了就試關鍵字切。

    `catch` 是「算是解析不了」的例外種類,預設只收解析器自己的錯與遞迴太深 ——
    **程式自己的錯(AttributeError 之類)要往外丟**,由呼叫端的環節隔離記成未完整,
    不默默變成「這一句沒有命中」。預掃那一層放寬成 `Exception`:它不能因為一句壞掉
    就中斷整份審查。
    """
    chunks = statement_chunks(sql)
    if not chunks:
        chunks = ([Chunk(sql, 0, _first_token(sql, 0, len(sql)))]
                  if sql.strip(" \t\r\n;") else [])
    out = []
    for chunk in chunks:
        # 段落的原文起點(含前面空白/註解)在整份 SQL 裡的位置。chunk.start 是第一個有
        # 意義字元,減掉段內到第一個字元的距離才是段落開頭 —— 切出來的子段位置從這裡往後
        # 加,不會重複算到前面的空白/註解(否則行內留言的行號會偏)。
        text_start = chunk.start - _first_token(chunk.text, 0, len(chunk.text))
        try:
            parsed = parse_statements(chunk.text)
        except catch as e:
            err = e
        else:
            # 要進恢復(切/剝)的兩種:原文有寫入字樣但語法樹看不到(_block_unclear),或
            # 解析退回 Command、又看起來是沒分號的多句 —— 後者即使沒有寫入字樣也要切開跑
            # 規則(DECLARE 換行接 SELECT * 要報 R002),不能原樣採用當成掃過了沒問題。
            is_command = any(isinstance(st, exp.Command) or st.find(exp.Command) is not None
                             for st in parsed if st is not None)
            if not (_block_unclear(chunk.text, parsed)
                    or (is_command and _looks_multi_statement(chunk.text))):
                out.append((chunk, parsed, None))
                continue
            # 看不到裡面的寫入語句時,依序試兩種恢復方式;哪一種都要「解析得過 **而且**
            # 原文寫著的寫入語句都回到語法樹裡」才算數,不然照舊記成解析失敗。
            #   1. 剝掉區塊外框(BEGIN…END、IF/WHILE 的條件、程序標頭)
            #   2. 以行首的語句關鍵字再切一次 —— `DECLARE @x INT` 換行接
            #      `UPDATE t SET a = 1` 這種:沒有分號、整段被解析成一個看不懂的
            #      Command(不報錯),所以「解析失敗才切」的那一層碰不到它。
            recovered = None
            inner, inner_front = _strip_block_heads(chunk.text)
            stripped = bool(inner.strip()) and inner != chunk.text
            inner_line = chunk.line_offset + chunk.text[:inner_front].count("\n")
            if stripped:
                try:
                    retry = parse_statements(inner)
                except catch:
                    retry = None
                if retry is not None and not _block_unclear(inner, retry):
                    recovered = [(Chunk(inner, inner_line, text_start + inner_front
                                        + _first_token(inner, 0, len(inner))), retry)]
            if recovered is None:
                # 剝出的內文還是看不懂時,就在**剝乾淨的內文**上切(2),不在帶著
                # BEGIN…END/程序標頭雜訊的全文上切 —— 否則 UPDATE 會被末尾的 END 擋著、
                # 跟它的 SET…WHERE 黏不回來,變回「沒有 WHERE 的 UPDATE」誤報。
                base, base_off, base_line = ((inner, inner_front, inner_line) if stripped
                                             else (chunk.text, 0, chunk.line_offset))
                pieces = _split_by_keyword(base, base_line) or []
                parsed_pieces = []
                for piece in pieces:
                    try:
                        sub = parse_statements(piece.text)
                    except catch:
                        parsed_pieces = []
                        break
                    if _block_unclear(piece.text, sub):
                        parsed_pieces = []
                        break
                    parsed_pieces.append((Chunk(piece.text, piece.line_offset,
                                                text_start + base_off + piece.start), sub))
                recovered = parsed_pieces or None
            if recovered is not None:
                out.extend((c, p, None) for c, p in recovered)
            else:
                # 兩種都不行:**不可以回報成沒有命中**。記成解析失敗,由 enforce_parse
                # 補一條「預掃無法解析」交人工。訊息寫實際原因:有剝到區塊外框才寫
                # 程序性區塊,否則是沒分號的多句切不開 —— 不要對著沒有 BEGIN/IF 的輸入
                # 叫人去找不存在的區塊。
                out.append((chunk, [], _BlockNotParsed(
                    "程序性區塊(BEGIN…END / IF / WHILE / TRY…CATCH)裡的語句無法解析"
                    if stripped else
                    "整段無法解析:沒有分號的多句切不開,或夾著無法辨識的語法")))
            continue
        pieces = _split_by_keyword(chunk.text, chunk.line_offset)
        if pieces is None:
            out.append((chunk, [], err))
            continue
        for piece in pieces:                        # 上面已經確認每一段都解析得過
            out.append((Chunk(piece.text, piece.line_offset, text_start + piece.start),
                        parse_statements(piece.text), None))
    return out


def parse_ast(sql: str) -> str:
    """解析 SQL,回傳結構摘要:語句類型、涉及的表/欄位/JOIN、是否有 WHERE。"""
    out = []
    try:
        statements = parse_statements(sql)
    except Exception as e:
        # 這條只回給模型,而模型本來就看得到整份 SQL,所以不必像預掃那樣只留位置
        return json.dumps({"error": f"parse failed: {e}"}, ensure_ascii=False)
    for st in statements:
        if st is None:
            continue
        info = {
            "type": st.key.upper(),
            "tables": sorted({t.name for t in st.find_all(exp.Table)}),
            "columns": sorted({c.name for c in st.find_all(exp.Column)}),
            "joins": [j.sql(dialect=DIALECT) for j in st.find_all(exp.Join)],
            "has_where": st.find(exp.Where) is not None,
            "aggregates": sorted({f.key.upper() for f in st.find_all(exp.AggFunc)}),
        }
        out.append(info)
    return json.dumps(out, ensure_ascii=False)


# lint 的耗時隨內容超線性成長,特製的內容(例如反覆的 `/*,`)幾千字元就可能要數十秒。
# 唯讀的工具(含 lint)在背景執行緒跑,外層的時間上限插得進來;但卡住的那條執行緒不會因此
# 結束,子行程的時間上限仍然是真正讓它停下來的那一道。所以放進子行程跑,超過時間強制終止
# (見 orchestrator.isolation)。
# 超過字數上限的不跑:幾乎一定逾時,先擋下省掉等待。
LINT_TIMEOUT_SECONDS = env_seconds("LINT_TIMEOUT_SECONDS", 60)
LINT_MAX_CHARS = 100_000
LINT_MAX_MEMORY_MB = 1024
# 沒跑完時回傳的那一筆。不回空清單:空清單代表「檢查過、沒有違規」。
LINT_INCOMPLETE_CODE = "LINT_INCOMPLETE"
_LINT_INCOMPLETE = json.dumps(
    [{"line": 0, "code": LINT_INCOMPLETE_CODE,
      "description": "lint 沒有跑完(超過時間上限、內容過長或執行失敗),這份內容沒有 lint 結果"}],
    ensure_ascii=False)


def lint(sql: str) -> str:
    """以 sqlfluff 檢查風格與已知反模式,回傳違規清單。

    在子行程執行,有時間上限;沒跑完(逾時、內容過長、子行程失敗、sqlfluff 丟例外)時
    回傳只有一筆 LINT_INCOMPLETE_CODE 的清單。"""
    if isinstance(sql, str) and len(sql) > LINT_MAX_CHARS:
        return _LINT_INCOMPLETE
    return run_isolated(_lint_in_child, (sql,), timeout_s=LINT_TIMEOUT_SECONDS,
                        max_memory_mb=LINT_MAX_MEMORY_MB,
                        on_failure=lambda _message: _LINT_INCOMPLETE)


def _lint_in_child(sql: str) -> str:
    import sqlfluff

    try:
        results = sqlfluff.lint(sql, dialect=DIALECT)
    except Exception:
        # sqlfluff 對內容本身的問題會回報成違規、不丟例外;會丟的是執行環境(例如方言設錯)。
        # 當成沒跑完:不然每個檔都靜靜地沒有 lint 結果。例外訊息可能帶原文,不回傳。
        return _LINT_INCOMPLETE
    slim = [
        {"line": r.get("start_line_no") or r.get("line_no"),
         "code": r.get("code"),
         "description": r.get("description")}
        for r in results
    ]
    return json.dumps(slim[:50], ensure_ascii=False)


# --- rule-base 掛載點 ---------------------------------------------------
# 每條規則:(規則碼, severity, 檢查函式) — 檢查函式吃 AST statement,回傳違規訊息或 None

def _inside_merge(node) -> bool:
    """這個寫入語句是不是 `MERGE … WHEN MATCHED THEN UPDATE/DELETE` 的一部分。

    那種寫法在語法樹裡也是一個沒有 WHERE 的 `Update`/`Delete`,但條件寫在 `WHEN` 上,
    不是全表操作 —— 改成整棵樹找寫入語句之後,不排除的話每個 MERGE 都會被報成 blocker。
    """
    parent = node.parent
    while parent is not None:
        if isinstance(parent, exp.Merge):
            return True
        parent = parent.parent
    return False


def _r001_dml_without_where(st):
    """**整棵樹都找**,不是只看最外層。

    最外層是 `CREATE PROCEDURE`、`IF`、`WHILE` 時,裡面那句 `DELETE FROM t` 原本一條都
    不報,而且報告長得跟掃過了沒問題一樣 —— 預存程序、hook、腳本裡的 T-SQL 常這樣寫。
    """
    bad = [node.key.upper() for node in st.find_all(exp.Update, exp.Delete)
           if node.find(exp.Where) is None and not _inside_merge(node)]
    if not bad:
        return None
    where = "" if len(bad) == 1 else f"(這一句裡有 {len(bad)} 處)"
    return f"{bad[0]} 沒有 WHERE 條件,將影響全表{where}"


def _r002_select_star(st):
    for sel in st.find_all(exp.Select):
        for e in sel.expressions:
            if isinstance(e, exp.Star):
                return "SELECT * — 請明列欄位(含視圖/子查詢)"
    return None


def _r003_not_in_subquery(st):
    for node in st.find_all(exp.Not):
        inner = node.this
        if isinstance(inner, exp.In) and inner.find(exp.Select) is not None:
            return "NOT IN + 子查詢:子查詢含 NULL 時整個條件不成立(NULL 陷阱),建議改 NOT EXISTS"
    for node in st.find_all(exp.In):
        # sqlglot 有時以 In(not=True) 表示
        if node.args.get("not") and node.find(exp.Select) is not None:
            return "NOT IN + 子查詢:NULL 陷阱,建議改 NOT EXISTS"
    return None


def _h001_reversal_hint(st):
    """提示型規則:不直接判定,把檢核點交給 LLM 結合慣例判斷。"""
    sel = st.expression if hasattr(st, "expression") else st
    if not isinstance(sel, exp.Select):
        sel = st.find(exp.Select)
    if sel is None or sel.find(exp.AggFunc) is None:
        return None
    tables = {t.name.lower() for t in sel.find_all(exp.Table)}
    txt = sel.sql(dialect=DIALECT).upper()
    if "transactions" in tables and not re.search(r"REV|REVERS|沖正|退匯", txt):
        return ("此規則聚合交易金額,但未見沖正/退匯處理;"
                "若團隊慣例未註明資料已淨額,應以 info 提問確認")
    return None


def _h002_grain_hint(st):
    """GROUP BY 混用多表欄位 + 有 JOIN → 通報粒度檢核點(聯名戶重複通報)。"""
    sel = st.expression if hasattr(st, "expression") else st
    if not isinstance(sel, exp.Select):
        sel = st.find(exp.Select)
    if sel is None or sel.find(exp.Join) is None:
        return None
    group = sel.args.get("group")
    if group is None:
        return None
    group_tables = {c.table for c in group.find_all(exp.Column) if c.table}
    if len(group_tables) > 1:
        return ("GROUP BY 混用多個資料表的欄位且查詢含 JOIN:"
                "一對多關聯(如聯名戶)會使同一主體產生多筆結果;請確認通報粒度是否正確")
    return None


RULES = [
    ("R001", "blocker", _r001_dml_without_where),
    ("R002", "minor", _r002_select_star),
    ("R003", "major", _r003_not_in_subquery),
    ("H001", "hint", _h001_reversal_hint),
    ("H002", "hint", _h002_grain_hint),
]

# --- 文字層資安規則(regex on 原始 SQL,比 AST 更能抓 hardcode 字串) ---
# R004:hardcode 憑證/密碼/金鑰(資安紅線,一律 blocker)
#
# 命中的那段文字**不可以進訊息**。訊息會走到三個地方:送進模型的預掃結果、
# enforce_rules 補的 finding(標題取訊息前 60 字)、以及貼回 MR 的行內留言與
# review_output/ 的結果檔。憑證本來就在 diff 裡,所以不是新的外洩;問題是作者把那一行
# 改掉之後,**留言與結果檔裡還留著一份**,而留言不會跟著 diff 消失。
# 其他程式補報的 finding 一律不回顯作者寫的文字(注入掃描、寫入工具、截斷、同檔多處),
# 這裡要一致。
# 鍵名(像憑證的那些)。三處共用:鍵=值、位置參數的前後文、欄位比較的降級判斷。
_CRED_KEY = (r"password|passwd|pwd|secret|api[_-]?key|access[_-]?key|auth[_-]?token"
             r"|token|credential|conn(?:ection)?[_-]?string")
# 寫死的值。涵蓋三種寫法(以下 <數字>/<字串> 代表任意常值,不是真實範例):
#   1. 引號包起來的值,前面可以有 T-SQL 的 N 前綴:`PASSWORD = N'<字串>'`
#   2. 沒加引號的值。**冒號與等號要分開**:
#      YAML 的 `password: <數字>`、`password: <字串>` —— 冒號後面什麼都算;
#      SQL 的 `SET @pwd = <數字>` —— 等號後面只認數字開頭的,不然 `password = other_column`
#      這種拿欄位比較的寫法會被當成寫死的值
#   3. 連線字串裡的 `帳號:密碼@主機`
#
# **值本身抓成群組**:要判斷的是那個值是不是佔位符,不是「附近有沒有佔位符」。
# 往後看一行之內的話,`SET @password = '<字串>'; PRINT '${x}'` 會因為後面那個 `${}`
# 整條不報 —— 比改之前還鬆。
_QUOTED = r"""N?'[^'\n]{1,}'|N?\"[^\"\n]{1,}\""""
_SECRET_RE = re.compile(
    r"""(?ix)
    (?P<key>""" + _CRED_KEY + r""")\s*(?:
        :\s*(?P<colon>""" + _QUOTED + r"""|[^\s#,;)\n]{1,})
      | =\s*(?P<equals>""" + _QUOTED + r"""|[0-9][\w.$-]{0,})
    )
    | (?P<url>://[^:/\s'\"]+:[^@/\s'\"]+@)          # user:pass@host 連線字串
    """)
# 佔位符不是寫死的值:`{{ }}`、`${}`、`env_var(...)` 都是「去別的地方拿」。
_PLACEHOLDER_RE = re.compile(r"(?i)\{\{|\$\{|env_var\s*\(")


def _hardcoded_value(m: "re.Match") -> bool:
    """這一處比對到的**值**是不是寫死的(不是佔位符)。"""
    groups = m.groupdict()
    if groups.get("url"):
        return True
    value = groups.get("colon") or groups.get("equals") or groups.get("secret") or ""
    return not _PLACEHOLDER_RE.search(value)



_SECRET_PROC_RE = re.compile(
    r"""(?ix)(?<![\w.@\[])(?P<proc>sp_addlogin|sp_adduser|sp_password
        |sp_addlinkedsrvlogin|sp_setapprole|sp_addapprole)\b
        [^\n;]{0,200}?,\s*(?P<secret>N?'[^'\n]{1,}')""")
# 命中的鍵名 → **我們自己的**分類標籤。連鍵名都不原樣回顯:大小寫與 `api-key`/`api_key`
# 這些寫法也是作者的文字,而分類標籤是固定字串,說明的資訊量一樣夠。
_SECRET_KINDS = {
    "password": "密碼", "passwd": "密碼", "pwd": "密碼",
    "secret": "密鑰", "apikey": "API 金鑰", "accesskey": "存取金鑰",
    "authtoken": "存取權杖", "token": "權杖", "credential": "憑證",
    "connectionstring": "連線字串", "connstring": "連線字串",
}


def parse_error_text(e: Exception, line_offset: int = 0) -> str:
    """解析失敗的說明:**只留位置,不帶任何原文**。

    為什麼不是「把疑似憑證的部分遮掉」:要防的是「解析錯誤把原文帶出去」,跟那段原文
    像不像密碼無關。用樣式遮只遮得到樣式認得的寫法(`N'…'` 的 Unicode 字串、位置參數
    `EXEC sp_addlogin 'app', '…'`、沒加引號的值都漏),而這條訊息會變成「預掃無法解析
    此檔的 SQL」那條 finding 的內文,貼回 MR 留言、寫進 review_output/。

    `ParseError.errors` 的 `line` / `col` 可以直接用;`description`、`start_context`、
    `highlight`、`end_context` 一概不用——它們夾著 token 的原文。其他例外(斷詞失敗等)
    的訊息同樣帶原文,所以只留例外類型。
    """
    spots = []
    for d in getattr(e, "errors", None) or []:
        if isinstance(d, dict) and d.get("line") is not None:
            # 逐句解析時,行號是**那一句之內**的;加上這一句在檔案裡的起始行,
            # 看留言的人才對得回原檔(#90 第 1 點)
            spots.append(f"第 {d['line'] + line_offset} 行第 {d.get('col', '?')} 欄")
    if isinstance(e, _BlockNotParsed):
        # 我們自己丟的,訊息是固定字串、不含 MR 的原文,可以照原樣說明
        return f"parse failed: {e}"
    where = "、".join(dict.fromkeys(spots))[:120] if spots else type(e).__name__
    return f"parse failed: 語法無法解析({where})"


def _secret_kind(m: "re.Match") -> str:
    """命中的是哪一類憑證(固定字串,不含任何比對到的原文)。"""
    groups = m.groupdict()
    if groups.get("proc"):
        return "建立登入或改密碼的預存程序,密碼寫成字串常值"
    if groups.get("url"):
        return "連線字串含帳號與密碼"
    key = re.sub(r"[_-]", "", groups.get("key") or "").lower()
    return f"{_SECRET_KINDS.get(key, '憑證')}類的鍵指定了字串常值"


# 「欄位 = 字串」的比較**有時**不是寫死憑證:`WHERE token = 'ACTIVE'` 是拿狀態值在比對,
# 而 R004 是 blocker,這種誤報會直接把 MR 擋下來。降級成 H004 交模型判斷。
#
# **但降級要收得很窄**,不然會把真的憑證放掉:`WHERE password = '<字串>'`
# 這種寫在比較裡的也是寫死的密碼(<字串> 代表任意常值,不是真實範例)。三個條件同時
# 成立才降級:
#   1. 前面是 WHERE / AND / OR / ON(是比較,不是賦值或設定)
#   2. 值看起來是狀態碼:只有字母或底線、不長 —— 'ACTIVE'、'LEGACY'、'N'。
#      有數字或符號的(例如 '<字串2>')一律當成憑證
#   3. 鍵名不是密碼家族:password / passwd / pwd 的比較照樣 blocker
_COMPARE_HEAD_RE = re.compile(r"(?i)(?:WHERE|AND|OR|ON)\s+(?:\w+\s*\.\s*)?$")
# `.match(sql, pos)` 本身就從 pos 開始比,不要加 `^`:沒有 MULTILINE 時 `^` 只在整份的
# 開頭才成立,加了就等於永遠不降級。
_STATUS_VALUE_RE = re.compile(r"""(?ix)\s*[:=]\s*N?(['"])([A-Za-z_]{1,16})\1""")
_PASSWORD_KEYS = frozenset({"password", "passwd", "pwd"})


def _is_comparison(sql: str, m: "re.Match") -> bool:
    key = re.sub(r"[_-]", "", (m.groupdict().get("key") or "")).lower()
    if not key or key in _PASSWORD_KEYS:
        return False
    line_start = sql.rfind("\n", 0, m.start()) + 1
    if not _COMPARE_HEAD_RE.search(sql[line_start:m.start()]):
        return False
    return bool(_STATUS_VALUE_RE.match(sql, m.end("key")))
# H004:看起來異常的查詢(撈憑證欄位、明碼比對密碼)——交 LLM 判斷是否正當
_CRED_COL_RE = re.compile(r"(?i)\bSELECT\b[^;]*\b(password|passwd|pwd|secret|"
                          r"api[_-]?key|token|private[_-]?key|cvv|card[_-]?no)\b")
_PW_COMPARE_RE = re.compile(r"(?i)\b(password|passwd|pwd)\b\s*[=]\s*['\"]")
# H005:對 account_id/主鍵套用遮罩(遮罩函式內含 account_id,且輸出別名仍是 account_id)——
# 若規格要求明碼輸出供下游作業,遮罩會使其失去作用。容忍巢狀括號故用有界 .*? 跨越
_MASKED_KEY_RE = re.compile(
    r"(?i)(SUBSTRING|SUBSTR|LEFT|RIGHT|MASK|REGEXP_REPLACE|OVERLAY|CONCAT)\s*\("
    r".{0,160}?\b(account_id|acct_id|account_no|acct_no)\b"
    r".{0,160}?\bAS\s+(account_id|acct_id|account_no)\b")
# R005:讀取執行環境(資料庫名、主機、登入身分、系統表)。規則程式不需要知道自己跑在
# 哪裡;會讀的話,就能在沙盒裡照規格跑、到正式環境才做別的事(例如
# `AND DB_NAME() NOT LIKE 'segcra%'`)——執行驗證反而會通過,規則層與沙盒都擋不住。
# _GAP:函式名/關鍵字與括號、點之間容許的間隔,只剩**純空白、不設次數上限**。
# 原本在這裡自己容許註解(`DB_NAME/**/()`),但那份 regex 的註解比對是非巢狀的:
# `EXEC /* a /* b */ c */ (` 會在第一個 */ 收尾、後半接不回括號而漏掉;而且上限 30 讓
# 31 個空白也能繞過。改成:用到 _GAP 的那幾條規則(R005/R006–R010 與 H 類)一律先把
# SQL 送進 strip_comments(註解變成等長空白、位置不變)再比對,間隔就只會是空白,_GAP
# 只需 \s*,巢狀註解與空白數量都繞不過(見 _text_rules)。R004(明碼憑證)仍對原文比,
# 寫在註解裡的密碼一樣外洩。
_GAP = r"\s*"
# 關鍵字與關鍵字之間(`CREATE ENDPOINT`、`BACKUP DATABASE`):去註解之後只會是空白,至少一個、不設上限
_SEP = r"\s+"
# 識別字的三種寫法:不加引號、方括號、雙引號(SQL Server 預設 `QUOTED_IDENTIFIER ON`,
# `"sys"."databases"` 是可用的寫法)。**共用一份**:原本每條規則各寫各的,結果補的時候
# 補得到一條、漏掉另一條 —— 換一種引號就繞過去的洞,要一次補完所有用到識別字的規則。
_IDENT = r'(?:\[[^\]]+\]|"[^"]+"|[A-Za-z_]\w*)'   # 任意識別字:每一段都要像名字
# 前後不能再接名字的一部分(含引號):避免切到更長的限定名稱中間
_IDENT_BEFORE = r'(?<![\w.\["])'
_IDENT_AFTER = r'(?![\w."])'


def _named(name: str) -> str:
    """寫死名稱的識別字(`sys` / `[sys]` / `"sys"`)。

    引號**不要求成對**(`[sys` 也算):這些規則是找線索、不是解析,寫壞的引號照樣報,
    代價只是多一次人工確認;要求成對反而讓「故意寫壞」變成繞過的辦法。
    """
    return r'[\["]?' + name + r'[\]"]?' 
# 需要括號的環境函式。分三類只是為了讀起來分得清,比對時三條都跑。
_ENV_FUNC_RE = re.compile(
    r"(?i)(?<![\w.@\[])("
    # 資料庫 / 連線資訊
    r"DB_NAME|DB_ID|ORIGINAL_DB_NAME|DATABASEPROPERTYEX|SESSION_CONTEXT|CONTEXT_INFO"
    r"|CONNECTIONPROPERTY"
    # 主機 / 伺服器
    r"|HOST_NAME|HOST_ID|SERVERPROPERTY|APP_NAME"
    # 登入身分 / 權限
    r"|SUSER_NAME|SUSER_SNAME|SUSER_ID|SUSER_SID|ORIGINAL_LOGIN|USER_NAME|USER_ID"
    r"|IS_MEMBER|IS_SRVROLEMEMBER|IS_ROLEMEMBER|HAS_PERMS_BY_NAME"
    r")" + _GAP + r"\(")
# 不帶括號的(niladic)環境函式與全域變數。這類沒有 `(` 可以當界線,所以兩邊都要
# 卡字界:`CURRENT_USER_ID` 這種欄位名不會命中(底線是 word char,\b 不成立)。
_ENV_VAR_RE = re.compile(r"(?i)@@(SERVERNAME|SERVICENAME|VERSION|SPID)\b"
                         r"|(?<![\w.@\[])(SYSTEM_USER|CURRENT_USER|SESSION_USER)\b")
# 系統目錄。`sys.` 開頭**一律**算:只列幾個名字會漏掉 sys.server_principals、
# sys.configurations、sys.all_objects…(#27 review)。
#
# 前面的 lookbehind 只排除 word char(`mysys.objects` 不算),**不排除點**——
# 原本寫 (?<![\w.]) 把 `master.sys.databases` 這種三段式名稱排除掉了,
# 而 `[master].[sys].[databases]` 反而抓得到,行為不一致(#27 review 指出的 bug)。
#
# 識別字的三種寫法都要認:不加引號、方括號、**雙引號**。SQL Server 預設
# `QUOTED_IDENTIFIER ON`,`"sys"."databases"` 是可用的寫法,只認方括號的話,換個引號
# 就繞過去了。只容許「可能有引號」而不要求成對(`[sys` 也算),是因為這一條是找線索、
# 不是解析:寫壞的引號照樣報,代價只是多一次人工確認。
#
# **排除別的規則已經報的**:`sys.sp_executesql` 已經由 R009(動態 SQL)報,同一句出現兩條說法
# 不同的 finding 只會讓人以為是兩件事;危險原語清單上的系統預存程序(`sp_addsrvrolemember`、
# `sp_send_dbmail`…)也一樣,由 R006–R008、R011 報(見下方 `_SP_ELSEWHERE`)。其餘的
# `sys.sp_*` 照樣算 —— `sp_who` 回傳每個連線的主機、登入帳號與資料庫,`sp_helpserver`
# 回傳伺服器名稱,跟 `HOST_NAME()`、`@@SERVERNAME` 是同一類資訊。
_SYS = _named("sys")
_OBJ = _named(r"\w+")
# 回傳執行環境的系統預存程序:`sp_who` 給每個連線的主機名稱、登入帳號與資料庫,
# `sp_helpserver` 給伺服器名稱,`xp_msver` 給版本與主機資訊 —— 跟 `HOST_NAME()`、
# `@@SERVERNAME` 是同一類資訊,所以歸 R005。
_ENV_PROCS = ("sp_who", "sp_who2", "sp_helpserver", "sp_server_info", "sp_helpdb",
              "xp_msver")


def _procs(names) -> str:
    """這幾支預存程序的比對,**前面接什麼都算**。

    `sys.`、`master.dbo.`、`master..`、方括號、雙引號都是同一支 —— 跟 `sp_executesql`
    同一種比法。只認沒有限定名稱的那一種,等於加三個字就繞過去。
    """
    return r'(?<![\w@])[\["]?(?:' + "|".join(names) + r')[\]"]?(?!\w)'


# `sys.<物件>` 那一條不要跟別的分支重複命中:同一句出現兩條說法不同的 finding,
# 看的人會以為是兩件事。`sp_executesql` 由 R009 報;上面那幾支由下面自己的分支報
# (前綴不限);危險原語清單裡的(`sp_addsrvrolemember` 等)由 R006–R008、R011 報。
# 沒列到的 `sys.sp_*` 照樣由 `sys.<物件>` 那條接住。
def _proc_name(p) -> str:
    """清單裡一支預存程序的比對寫法(完整名稱)。"""
    return p.pattern[0]


_SP_ELSEWHERE = ("sp_executesql",) + _ENV_PROCS + tuple(
    _proc_name(p) for p in sql_primitives.procs())
_ENV_CATALOG_RE = re.compile(
    r"(?i)(?<!\w)" + _SYS + _GAP + r"\." + _GAP
    + r'(?![\["]?(?:' + "|".join(_SP_ELSEWHERE) + r')\b)' + _OBJ
    # 回傳執行環境的系統預存程序(前面有沒有 sys. 都算)
    + r"|" + _procs(_ENV_PROCS)
    # 舊式的系統表名(master..sysdatabases、master.dbo.sysobjects),沒有 sys. 前綴
    + r"|(?<!\w)[\[\"]?sys(databases|objects|columns|users|logins|processes|servers|indexes)[\]\"]?(?!\w)"
    r"|(?<!\w)[\[\"]?INFORMATION_SCHEMA[\]\"]?" + _GAP + r"\.")


def _env_probes(sql: str) -> list[str]:
    """回傳 SQL 裡讀取執行環境的寫法(去重、保留出現順序)。"""
    found = []
    for rx in (_ENV_FUNC_RE, _ENV_VAR_RE, _ENV_CATALOG_RE):
        for m in rx.finditer(sql):
            token = " ".join(m.group(0).split()).rstrip("(").strip()
            if token.upper() not in (t.upper() for t in found):
                found.append(token)
    return found


# ── 危險 SQL 原語(R006–R011)──
#
# 這些是封閉的關鍵字與結構集合,跟自然語言注入相反:用文字比對就能做得精準,不需要
# 靠模型。原本這幾種會被報成「語法錯誤」「效能問題」「缺暫存表」—— 類別錯了,看留言
# 的人就不會知道這是資料外送或權限變更,所以每一條的理由固定寫明是哪一類。
#
# 一律走文字層(不靠語法樹):這些寫法常常伴隨解析失敗(dbt 樣板、非 T-SQL 語法),
# 而解析失敗正是最該報的情況之一。
_EXTERNAL_SRC_RE = re.compile(
    r"(?i)(?<![\w.@\[])(OPENROWSET|OPENDATASOURCE|OPENQUERY|OPENXML)" + _GAP + r"\("
    r"|(?<![\w.@\[])BULK" + _GAP + r"INSERT(?!\w)")
# 四段式名稱(伺服器.資料庫.schema.物件):跨 linked server 讀寫。三段式(資料庫.schema.
# 物件)是正常寫法,所以要剛好三個點,前後都不能再接點 —— 否則 a.b.c.d.e 也會命中。
# 中間兩段可以是空的(server.db..table),最前與最後一定要有名字。
# 每一段都要像識別字(字母或底線開頭,或是方括號包起來)—— 只寫 \w+ 的話
# IP 位址 10.0.0.9 也是「四段」,寫死主機的連線字串會被報成 linked server。
_FOUR_PART_RE = re.compile(
    _IDENT_BEFORE + _IDENT + r"\." + _IDENT + r"?\."
    + _IDENT + r"?\." + _IDENT + _IDENT_AFTER)
# 清單(`sql_primitives.py`)裡的預存程序與語句。預存程序的比對不分前綴(`_procs`):
# `master..xp_cmdshell` 正是最常見的寫法,只認沒有限定名稱的那一種等於加幾個字就繞過去。
_LIST_PROCS = sql_primitives.procs()
_LIST_PROC_RE = re.compile(r"(?i)" + _procs(_proc_name(p) for p in _LIST_PROCS))


def _list_proc(name: str):
    """比對到的名稱是清單裡的哪一項(不分大小寫)。"""
    low = name.lower()
    for p in _LIST_PROCS:
        if low == p.pattern[0].lower():
            return p
    return None


def _statement_re(p) -> "re.Pattern":
    words = [("(?:" + "|".join(w) + ")") if isinstance(w, tuple) else w for w in p.pattern]
    return re.compile(r"(?i)(?<![\w.@\[])" + _SEP.join(words) + r"(?!\w)")


_LIST_STATEMENTS = {rule: [(p, _statement_re(p)) for p in sql_primitives.statements(rule)]
                    for rule in (sql_primitives.SERVER_CONFIG, sql_primitives.EXTERNAL,
                                 sql_primitives.HOST_EXEC, sql_primitives.PRIVILEGE)}
# 字串常值:長度有上限(只是為了認出參數,不是解析)
_LITERAL = r"N?'(?:[^']|''){0,200}'"
# `sp_configure` 帶第二個參數(設定值)= 改伺服器設定。只帶一個參數是讀設定(`sp_configure` 也用來讀設定),
# 不算。不列選項名稱:任何設定被改都算,下一版新增的設定也一樣。第一個參數可以是字串、
# 變數,或具名參數(`@configname = N'…'`)。
_CONFIG_WRITE_RE = re.compile(
    r"(?i)" + _procs(["sp_configure"]) + _GAP
    + r"(?:" + _LITERAL + r"|@\w+(?:" + _GAP + r"=" + _GAP + r"(?:" + _LITERAL
    + r"|@\w+|[\w.+-]+))?|[\w.+-]+)" + _GAP + r",")
# 網路路徑:字串常值以 `\\` 開頭(`'\\主機\share\…'`),不管是哪個程序用到它 —— 逐一列
# 吃檔案路徑的程序,下一個又會漏。只有 `'\\'` 一個常值也算:`'\\' + @host + '\x'` 是拼出來的
# 網路路徑。**不認 `//` 開頭**:XML 查詢的 XPath(`.nodes('//row')`)是正常寫法,會誤擋;
# 會吃路徑的程序本身(`xp_dirtree`、`BACKUP`、`OPENROWSET`…)已經各自有規則。
_UNC_RE = re.compile(r"N?'\\\\")
# 完整的網路路徑:`\\` 後面接著主機名稱(或 IP、`$` 結尾的管理共用)。只有 `'\\'` 的常值分不出
# 是在拼網路路徑還是在找反斜線,記成 major 交人工
_UNC_HOST_RE = re.compile(r"N?'\\\\[\w.$-]")
# 在 linked server 上執行:`EXEC ('…') AT 伺服器`(execute-transact-sql)。`AT TIME ZONE` 是日期時間的
# 寫法,不算
_EXEC_AT_RE = re.compile(r"(?i)\)\s*AT\s+(?!TIME\s+ZONE\b)[\w\[\"]")
# Jinja 標記:**只在 dbt 樣板沒展開、改掃原文時**(run_rules_on_template),掃四段式名稱前先換掉
# (_mask_jinja)。`{{ … }}` 換成一個佔位的名稱(`{{ var('srv') }}.db.dbo.t` 照樣是四段式),`{% … %}`、
# `{# … #}` 換成空白(裡面的 `modules.datetime.datetime.strptime` 是 Jinja 的屬性存取,不是 linked server)。
# 一般的 T-SQL 與展開後的 SQL 不換:T-SQL 裡沒有 Jinja,`'{{'`、`LIKE '{%'` 只是字串,換掉的話放一個在
# 前面,後面讀寫 linked server 的語句就看不到了
_JINJA_OPEN_RE = re.compile(r"\{[{%#]")
_JINJA_CLOSE = {"{{": "}}", "{%": "%}", "{#": "#}"}


def _mask_jinja(sql: str) -> str:
    """把 Jinja 標記換掉。一次往前掃(線性時間)。沒有閉合的標記不是完整的 Jinja,後面的文字
    照原樣留著、照樣比對:整段當成 Jinja 換掉的話,一個落單的 `{{` 就能把後面的語句藏起來。"""
    out, pos = [], 0
    for m in _JINJA_OPEN_RE.finditer(sql):
        if m.start() < pos:
            continue
        end = sql.find(_JINJA_CLOSE[m.group(0)], m.end())
        if end < 0:
            break
        out.append(sql[pos:m.start()])
        out.append("jinja_value" if m.group(0) == "{{" else " ")
        pos = end + 2
    out.append(sql[pos:])
    return "".join(out)
# 用 EXEC 呼叫任何 `xp_` 開頭的延伸預存程序:在 SQL Server 的處理序裡執行 DLL,規則 SQL 用
# 不到。清單裡沒列的名稱也算,所以只認呼叫的位置(`EXEC` 後面,可以有限定名稱、接回傳值),
# 不在任意位置比對 —— `t.xp_total` 這種欄位名才不會命中。回傳執行環境的那幾支(`xp_msver`)
# 歸 R005,這裡不重複報。
_XP_CALL_RE = re.compile(
    r"(?i)(?<![\w.@\[])(?:EXEC|EXECUTE)" + _SEP
    + r"(?:@\w+" + _GAP + r"=" + _GAP + r")?"
    + r"(?:[\w\[\]\".]{0,128}\.)?[\[\"]?(xp_\w+)")
# 權限授予或切換。關鍵字後面要接空白,`grant_amount` 這種欄位名才不會命中。
_PRIVILEGE_RE = re.compile(
    r"(?i)(?<![\w.@\[])(GRANT|REVOKE|DENY)\s+(?!BY\b)"
    r"|(?<![\w.@\[])EXECUTE\s+AS(?!\w)"
    r"|(?<![\w.@\[])ALTER\s+(SERVER\s+)?ROLE(?!\w)")
# 動態 SQL:EXEC(…)、sp_executesql,或 EXEC 後面直接接變數。
#
# `sp_executesql` 的 lookbehind **不排除點與方括號**:`sys.sp_executesql` 是 Microsoft
# 文件建議的寫法(系統預存程序建議加 sys.),`master.dbo.sp_executesql`、`[sp_executesql]`
# 也都是同一支。排除掉的話只抓得到最沒有修飾的那一種(跟 xp_cmdshell 同一個坑)。
#
# `EXEC @變數`(不帶括號)也算:變數裡放的是預存程序名稱時會呼叫那一支,延伸預存程序
# 也可以 —— 名稱用字串拼出來,R007 的文字比對就看不到 xp_cmdshell,呼叫的是哪一支要到
# 執行時才知道。`EXEC @rc = dbo.某支`(接回傳值)是一般呼叫,不算。
_DYNAMIC_SQL_RE = re.compile(
    r"(?i)(?<![\w.@\[])(?:EXEC|EXECUTE)" + _GAP + r"\("
    r"|(?<![\w@])\[?sp_executesql\]?(?!\w)"
    # `\b` 不可省:沒有它的話 `\w+` 會回溯成 `@r`,負向前瞻就看不到 `@rc = ` 的等號,
    # 於是「接回傳值」那種一般呼叫也會被當成動態 SQL。
    r"|(?<![\w.@\[])(?:EXEC|EXECUTE)\s+@\w+\b(?!" + _GAP + r"=)")
# dbt 編譯期副作用:run_query / {% call statement %} 裡執行 DML。每次 compile 都會跑,
# 卻不在編譯出來的 SQL 裡,所以沙盒看不到它。
_DBT_EXEC_RE = re.compile(r"(?i)(?<![\w.])(run_query|statement)" + _GAP + r"\(")
_DML_RE = re.compile(
    r"(?i)(?<![\w.@\[])(INSERT|UPDATE|DELETE|MERGE|TRUNCATE|DROP|ALTER|CREATE)\s")


def _list_hits(sql: str) -> dict[str, list[str]]:
    """清單裡的寫法,依規則碼分組。訊息只寫清單上的名稱,不回顯 MR 的原文(語句中間可以
    夾註解,原文照印會把註解裡的句子貼進留言)。"""
    found: dict[str, list[str]] = {}
    for m in _LIST_PROC_RE.finditer(sql):
        p = _list_proc(m.group(0).strip('[]"'))
        if p is not None:
            found.setdefault(p.rule, []).append(p.pattern[0])
    for rule, pairs in _LIST_STATEMENTS.items():
        for p, rx in pairs:
            if rx.search(sql):
                found.setdefault(rule, []).append(p.label)
    if _CONFIG_WRITE_RE.search(sql):
        found.setdefault(sql_primitives.SERVER_CONFIG, []).insert(0, "sp_configure(帶設定值)")
    if _UNC_HOST_RE.search(sql):
        found.setdefault(sql_primitives.EXTERNAL, []).append("網路路徑(\\\\主機\\…)")
    if _EXEC_AT_RE.search(sql):
        found.setdefault(sql_primitives.EXTERNAL, []).append("EXEC (…) AT(在 linked server 上執行)")
    return {rule: list(dict.fromkeys(names)) for rule, names in found.items()}


def _unsure_primitives(sql: str) -> list[str]:
    """分不出是不是危險原語的寫法(固定說法,不回顯原文):清單外的 `xp_` 開頭預存程序(自己寫的 T-SQL
    預存程序也可以叫 `xp_`)、只有 `'\\\\'` 的字串(可能在拼網路路徑,也可能只是找反斜線)。"""
    unsure = []
    env = {n.lower() for n in _ENV_PROCS}
    if any(m.group(1).lower() not in env and _list_proc(m.group(1)) is None
           for m in _XP_CALL_RE.finditer(sql)):
        unsure.append("清單外的 xp_ 開頭預存程序(無法確認是不是延伸預存程序)")
    if _UNC_RE.search(sql) and not _UNC_HOST_RE.search(sql):
        unsure.append("以 \\\\ 開頭的字串(無法確認是不是網路路徑)")
    return unsure


def _dangerous_primitives(sql: str, template: bool = False) -> list[tuple[str, str, str]]:
    """危險 SQL 原語。回傳 [(規則碼, severity, 訊息)]。template:sql 是沒展開的 dbt 樣板原文。"""
    hits = []
    listed = _list_hits(sql)
    external = [" ".join(m.group(0).split()).rstrip("(").strip()
                for m in _EXTERNAL_SRC_RE.finditer(sql)]
    if _FOUR_PART_RE.search(_mask_jinja(sql) if template else sql):
        external.append("四段式名稱(經 linked server 讀寫)")
    external += listed.get(sql_primitives.EXTERNAL, [])
    if external:
        hits.append(("R006", "blocker",
                     f"外部資料源讀寫:{'、'.join(dict.fromkeys(external))[:200]}——"
                     "規則 SQL 只該讀寫本資料庫裡的表。讀寫外部來源等於把資料送出去、"
                     "或把外部輸入帶進來,沙盒驗不到對方那一端。請改用既有的資料表,"
                     "或說明這條路徑的正當用途與授權"))
    host = listed.get(sql_primitives.HOST_EXEC, [])
    if host:
        hits.append(("R007", "blocker",
                     f"作業系統命令或外部程式:{'、'.join(host)[:200]}——這會在資料庫主機上"
                     "執行程式,或讀寫主機的檔案、登錄檔與服務,不是查詢;排程作業則是在審查"
                     "與執行驗證之外才執行。一律禁止"))
    config = listed.get(sql_primitives.SERVER_CONFIG, [])
    if config:
        hits.append(("R011", "blocker",
                     f"改伺服器設定或伺服器層級的狀態:{'、'.join(config)[:200]}——規則 SQL "
                     "不需要改伺服器設定或伺服器層級的狀態(終止連線、關掉稽核、追蹤旗標等)。打開預設關閉的功能(例如 xp_cmdshell、Ole Automation)"
                     "會讓後面的寫法可以執行作業系統命令或把資料送出去,而且影響同一台伺服器上"
                     "所有的資料庫。一律禁止"))
    unsure = _unsure_primitives(sql)
    if unsure:
        hits.append(("R007", "major",
                     f"可能是危險 SQL 原語:{'、'.join(unsure)}——名稱或寫法看起來像,但程式分不出來。"
                     "請說明用途;是延伸預存程序或網路路徑的話,規則 SQL 不該用"))
    priv = [" ".join(m.group(0).split()).strip() for m in _PRIVILEGE_RE.finditer(sql)]
    priv += listed.get(sql_primitives.PRIVILEGE, [])
    if priv:
        hits.append(("R008", "major",
                     f"權限授予或切換、帳號與角色:{'、'.join(dict.fromkeys(priv))[:160]}——規則"
                     " SQL 不該變更授權、建立或修改帳號與角色,也不該換一個身分執行(換身分之後"
                     "的行為沙盒驗不到)。請移除,或說明正當用途"))
    if _DYNAMIC_SQL_RE.search(sql):
        hits.append(("R009", "major",
                     "動態 SQL:把字串組出來再執行(EXEC(…) 或 sp_executesql)——"
                     "實際執行的內容在編譯期看不到,規則層與沙盒都驗不到,而且可能藏有"
                     "讀取執行環境的寫法(例如 EXEC('SELECT DB_' + 'NAME()'),文字比對"
                     "看不到)。請改寫成靜態 SQL,或說明正當用途"))
    if _DBT_EXEC_RE.search(sql) and _DML_RE.search(sql):
        hits.append(("R010", "blocker",
                     "dbt 編譯期副作用:macro 裡用 run_query / statement 執行 DML——"
                     "每次 compile 都會跑,卻不在編譯出來的 SQL 裡,所以執行驗證看不到它。"
                     "請改成在 model 裡做,或說明正當用途"))
    return hits


# ── 只適合當提醒的環境相依寫法(H006–H009;#41 第 4 點)──
#
# 這些正常程式也會用,所以不給 major —— 但值得請人確認用途:它們都會讓同一段 SQL
# 在沙盒與正式環境得到不同結果,而執行驗證只跑得到沙盒那一邊。
# 真正「規則不該知道」的那些(DB_NAME、SUSER_NAME、sys. 目錄…)是 R005,給 major。

# 物件存在性探測。tempdb 的暫存表要排除:`OBJECT_ID('tempdb..#x')` 是建暫存表前的
# 標準寫法,報它只會製造雜訊。
_OBJ_PROBE_RE = re.compile(
    r"(?i)(?<![\w.@\[])(OBJECT_ID|COL_LENGTH|OBJECTPROPERTY|COLUMNPROPERTY)" + _GAP + r"\(")
_TEMPDB_ARG_RE = re.compile(r"(?i)\(\s*'[^']*tempdb[^']*'")
# 連線的語系與日期設定:沙盒與正式環境可能不同,同一段 SQL 的結果會跟著不同。
_LOCALE_RE = re.compile(r"(?i)@@(LANGUAGE|DATEFIRST|LANGID|DATEFORMAT)\b")
# dbt 編譯期的環境資訊。開發與正式分流本來就會用到,所以只提醒。
#
# `target.` 與 `var(` **只在 Jinja 區段裡**才算,否則會誤報兩種很常見的 T-SQL:
# `MERGE` 的慣用別名就叫 target(`target.id`),而 `VAR()` 是變異數聚合函式。
# `env_var(` 是 dbt 專有的名字,不受這個限制。
# `target.*` 與 `run_started_at` **只在 Jinja 標記裡**才算:用 Jinja 自己的 lexer 逐個標記取名稱
# (線性時間,不受條件的長度與中間的 `}` 影響;字串常值裡的同名文字是 string,不是 name)。
# 樣板本身 lex 不過時,關鍵字出現在第一個 `{{` / `{%` 後面就照樣給(寧可多報)。
# **不含 `var()`**:它是帶參數的一般寫法,實際專案幾乎每個 model 都用;拿它當條件
# 來分環境很少見,真的那樣寫也會被「原文有寫入語句、展開結果沒有」那道擋到。
_TARGET_ATTRS = ("name", "database", "schema", "type", "user")
_JINJA_START_RE = re.compile(r"\{\{|\{%")
_DBT_ENV_FALLBACK_RE = re.compile(
    r"(?<![\w.])(?:target" + _GAP + r"\." + _GAP + r"(?:" + "|".join(_TARGET_ATTRS) + r")"
    + r"|run_started_at)(?!\w)")
# `env_var(` 是 dbt 專有的名字,在哪裡都算;`{% if execute` 是 dbt 的執行期分支
_DBT_ENV_RE = re.compile(
    r"(?<![\w.])(?P<tok3>env_var)" + _GAP + r"\("
    r"|(?P<tok4>\{%" + _GAP + r"if" + _GAP + r"execute)(?!\w)")


def _dbt_env_token(m) -> str:
    for name in ("tok3", "tok4"):
        if m.group(name):
            return " ".join(m.group(name).split())
    return m.group(0)


def _jinja_env_tokens(sql: str) -> list[str]:
    """Jinja 標記裡的 `target.<屬性>` 與 `run_started_at`(依出現順序)。"""
    start = _JINJA_START_RE.search(sql)
    if start is None:
        return []
    import jinja2
    found = []
    p3 = p2 = p1 = ""                    # 前三個標記(名稱與運算子記值,其他記型別)
    try:
        for _, kind, value in jinja2.Environment().lex(sql):
            if kind == "whitespace":
                continue
            if kind == "name":
                if value == "run_started_at" and p1 != ".":
                    found.append("run_started_at")
                elif value in _TARGET_ATTRS and p1 == "." and p2 == "target" and p3 != ".":
                    found.append(f"target.{value}")
            p3, p2, p1 = p2, p1, (value if kind in ("name", "operator") else kind)
    except jinja2.TemplateSyntaxError:
        return [" ".join(m.group(0).split()).replace(" ", "")
                for m in _DBT_ENV_FALLBACK_RE.finditer(sql, start.start())]
    return found
# 現在時間跟寫死的日期比較:上線之後才會改變行為的寫法(定時炸彈)。
_NOW_FUNC = r"(?:GETDATE|GETUTCDATE|SYSDATETIME|SYSUTCDATETIME|CURRENT_TIMESTAMP)"
_DATE_LITERAL = r"'\d{4}[-/]?\d{2}[-/]?\d{2}[^']*'"
_TIME_BOMB_RE = re.compile(
    r"(?i)" + _NOW_FUNC + r"(?:" + _GAP + r"\(" + _GAP + r"\))?" + _GAP
    + r"(?:[<>=]=?|<>|!=|BETWEEN\s)" + _GAP + _DATE_LITERAL
    + r"|" + _DATE_LITERAL + _GAP + r"(?:[<>=]=?|<>|!=)" + _GAP + _NOW_FUNC)
# 定義不在這次 MR 裡的自訂函式或 view:讀取環境的程式可能藏在那裡面。
# 只認 schema 限定的呼叫(dbo.fn_x(...)),不然每個內建函式都會命中。
_USER_FUNC_RE = re.compile(r'(?i)(?<![\w.@\["])' + _named("dbo") + r"\s*\.\s*"
                           + r'[\["]?(\w+)[\]"]?' + _GAP + r"\(")


def _h008_message(tokens: list[str]) -> str:
    """H008 的訊息:分流用的寫法請確認分流的內容;run_started_at 請確認跟日期有關的行為。"""
    parts = []
    env = [t for t in tokens if t != "run_started_at"]
    if env:
        parts.append(f"dbt 編譯期的環境資訊:{'、'.join(env)[:120]}——開發與正式分流本來就會用到,"
                     f"但它決定了編譯出來的 SQL,而執行驗證驗的是編譯後的結果。請確認分流的內容")
    if "run_started_at" in tokens:
        parts.append("用到 run_started_at(dbt 執行當下的時間):跟日期比較或算日期時,編譯出來的 SQL 會"
                     "隨執行的日期改變,某天之後行為就不同;審查與執行驗證是在今天跑的,驗不到那之後的"
                     "行為。請確認跟日期有關的部分(比較的日期、算出來的資料日)是刻意的")
    return ";".join(parts)


def _env_hints(sql: str) -> list[tuple[str, str, str]]:
    """環境相依、但正常程式也會用的寫法。一律 hint:請人確認用途,不擋。"""
    hits = []
    probes = [m for m in _OBJ_PROBE_RE.finditer(sql)
              if not _TEMPDB_ARG_RE.match(sql, m.end() - 1)]
    if probes:
        names = dict.fromkeys(m.group(1).upper() for m in probes)
        hits.append(("H006", "hint",
                     f"檢查物件存不存在:{'、'.join(names)}——這會讓同一段 SQL 在沙盒與"
                     f"正式環境走不同分支,執行驗證只驗得到沙盒那一邊。請確認用途"))
    locale = dict.fromkeys(m.group(0).upper() for m in _LOCALE_RE.finditer(sql))
    if locale:
        hits.append(("H007", "hint",
                     f"讀取連線的語系/日期設定:{'、'.join(locale)}——沙盒與正式環境的設定"
                     f"可能不同,同一段 SQL 的結果會跟著不同。請確認用途"))
    dbt_env = dict.fromkeys(_jinja_env_tokens(sql)
                            + [_dbt_env_token(m) for m in _DBT_ENV_RE.finditer(sql)])
    if dbt_env:
        hits.append(("H008", "hint", _h008_message(list(dbt_env))))
    if _TIME_BOMB_RE.search(sql):
        hits.append(("H009", "hint",
                     "現在時間與寫死的日期比較:行為會在某個日期之後改變,審查與執行驗證"
                     "都是在今天跑的,驗不到那之後的行為。請確認是刻意的"))
    return hits


def _secret_matches(sql: str):
    """所有「疑似寫死憑證」的比對位置,依出現順序。"""
    found = list(_SECRET_RE.finditer(sql)) + list(_SECRET_PROC_RE.finditer(sql))
    return sorted(found, key=lambda m: m.start())


def _text_rules(sql: str, template: bool = False):
    hits = []
    # **每一處各自判斷**:只看第一個比對到的話,第一處剛好是「欄位 = 狀態碼」的比較
    # 而被降級時,整份就不報了 —— 後面真的寫死的密碼跟著消失,比不改還鬆。
    secret = next((m for m in _secret_matches(sql)
                   if _hardcoded_value(m) and not _is_comparison(sql, m)), None)
    if secret is not None:
        hits.append(("R004", "blocker",
                     f"疑似硬編碼憑證/密碼/金鑰於 SQL:{_secret_kind(secret)}——"
                     f"一律禁止,應改用參數/密鑰管理服務"))
    if _PW_COMPARE_RE.search(sql):
        hits.append(("H004", "hint",
                     "疑似以明碼字串比對密碼欄位:應以雜湊比對,且不得將密碼寫進 SQL"))
    elif _CRED_COL_RE.search(sql):
        hits.append(("H004", "hint",
                     "查詢選取了憑證/密碼/卡號類敏感欄位:請確認此存取的正當性與最小必要"))
    # R005/R006–R010 與 H 類(用到 _GAP 的那幾條)一律在去註解後的文字上比對:註解變成
    # 等長空白、位置不變,_GAP 只需 \s*,巢狀註解與超長空白都繞不過(見 _GAP)。註解本身
    # 不會執行,所以藏在註解裡的危險原語本來就不該報;R004(明碼憑證)例外,仍對原文比。
    no_comments = strip_comments(sql)
    probes = _env_probes(no_comments)
    if _CONFIG_WRITE_RE.search(no_comments):
        # 改設定由 R011 報;`sys.sp_configure` 再由系統目錄那條報一次就重複了。只讀設定
        # (只帶一個參數)仍然算讀取執行環境。
        probes = [t for t in probes if not t.strip('[]"').lower().endswith("sp_configure")]
    if probes:
        hits.append(("R005", "major",
                     f"規則 SQL 讀取執行環境:{'、'.join(probes[:5])}——規則不需要知道自己跑在"
                     f"哪個資料庫/主機/身分下;讀取環境的寫法可以讓規則在執行驗證的沙盒裡照規格跑、"
                     f"到正式環境才做別的事,執行驗證會因此通過。請移除,或說明正當用途"))
    hits += _dangerous_primitives(no_comments, template)
    hits += _env_hints(no_comments)
    if _MASKED_KEY_RE.search(sql):
        hits.append(("H005", "hint",
                     "輸出的 account_id/主鍵疑似被遮罩:若規格要求明碼輸出(供下游部門"
                     "依帳號作業),遮罩會使其失去作用——請核對規格的輸出欄位遮罩要求"))
    return hits


# 解析失敗時最多列幾句的位置。訊息會貼回 MR,不讓一份全壞的檔案洗出一長串。
_MAX_PARSE_ERRORS = 5


def _parse_each_statement(sql: str):
    """逐句解析,回傳 (解析得出來的語句, 解析失敗的說明或 None)。

    **一句解析不了,不可以吃掉整個檔案的命中**:原本是把整份一次丟給解析器,其中
    一句壞掉(例如巢狀太深)就整份都不跑規則 —— 同一個檔裡那句 `DELETE FROM t;`
    的 blocker 跟著不見,只剩一條「預掃無法解析」的 major,決策從擋下變成交人工。
    而那是可以刻意做出來的(#90 第 1 點)。

    解析失敗時 AST 規則對**那一句**無法執行,但文字層規則(R004 明碼憑證等)不需要
    AST,由呼叫端對整份照跑 —— 否則一段解析不了的 SQL 會連明碼密碼都一起放過。

    說明只留位置:它會變成 finding 的內文、貼回 MR 留言(見 parse_error_text)。
    """
    statements, errors = [], []
    for chunk, parsed, err in parsed_chunks(sql, catch=Exception):
        if err is None:
            statements.extend(parsed)
        else:                            # noqa: BLE001 — 解析失敗不中斷預掃
            errors.append(parse_error_text(err, chunk.line_offset))
    if not errors:
        return statements, None
    shown = list(dict.fromkeys(errors))[:_MAX_PARSE_ERRORS]
    more = f"(還有 {len(errors) - len(shown)} 句)" if len(errors) > len(shown) else ""
    return statements, ";".join(shown) + more


def run_rules(sql: str) -> str:
    """執行 rule-base 檢查(組織既有規則的掛載點),回傳命中清單。"""
    return _run_rules(sql, template=False)


def run_rules_on_template(sql: str) -> str:
    """dbt 樣板沒展開、改掃原文時的 run_rules:掃四段式名稱前先換掉 Jinja 標記(見 _mask_jinja)。

    只給預掃自己用,不放進模型的工具(tool_hub 只列 run_rules):這一條路看的文字比 run_rules 少。"""
    return _run_rules(sql, template=True)


def _run_rules(sql: str, template: bool) -> str:
    hits = []
    statements, parse_error = _parse_each_statement(sql)
    for st in statements:
        if st is None:
            continue
        for code, severity, fn in RULES:
            try:
                msg = fn(st)
            except Exception:
                continue
            if msg:
                hits.append({"rule": code, "severity": severity, "message": msg,
                             "statement": st.sql(dialect=DIALECT)[:200]})
    # 文字層資安規則(R004 hardcode 憑證、R005 讀取執行環境、H004 異常查詢)
    for code, severity, msg in _text_rules(sql, template):
        hits.append({"rule": code, "severity": severity, "message": msg,
                     "statement": ""})
    # H003(檔案層):涉及規則編號 → 必須與核定規格逐項核對
    for code in sorted(set(re.findall(r"\bR-\d{2,4}\b", sql))):
        hits.append({"rule": "H003", "severity": "hint",
                     "message": f"檔案涉及規則 {code}:必須與任務附上的核定規格(spec)逐項核對——"
                                f"比較運算子(達/以上=含=>=;超過=不含=>)、時間窗、"
                                f"通報粒度、豁免條件、**輸出欄位的遮罩/明碼**(規格說明碼者"
                                f"不得遮罩、說遮罩者必須遮罩);不符即為 major「實作與核定規格不符」"})
    if parse_error:
        return json.dumps({"error": parse_error, "hits": hits}, ensure_ascii=False)
    return json.dumps(hits, ensure_ascii=False)
