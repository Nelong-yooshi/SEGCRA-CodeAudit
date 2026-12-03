# 09-dbt 展開與 macro 反查

## 在幹嘛(一段白話)

規則程式的實際形狀是 dbt 模型:SQL 裡夾著 Jinja 樣板(`{{ ref() }}`、`{{ var() }}`、macro),
關鍵條件(門檻、代碼清單)寫在 macro 與 config 註冊表裡,model 只負責呼叫。

這兩個模組處理由此而來的兩件事:

- **`orchestrator/dbt_render.py`**:把 model 展開成純 T-SQL,讓既有的 rule-base 預掃與
  執行驗證拿得到可解析、可執行的 SQL;同時建立「展開後行號 → 原始檔行號」的對應,
  行內留言才會落在原始檔的正確位置。
- **`orchestrator/dbt_impact.py`**:MR 只改 macro 或 config 註冊表時,反查出呼叫它的
  model(diff 裡看不到那些檔案)。
- **`orchestrator/spec_index.py`**:依 model 所在的 project 資料夾對應到核定規格(見「規格依
  project 資料夾對應」)。

兩者共用 **`orchestrator/isolation.py`**(子行程隔離:逾時、記憶體上限、拿不到 token 與密碼、結果只用 JSON 傳回;
子行程裡實際跑的那一側在 `orchestrator/isolation_child.py`)。

對應 Issue #7 的四點。接進審查管線的部分以 `config/models.yaml` 的 `dbt.enabled`
控制,**預設關閉**(見下方「接線狀態」)。

## 防的是什麼

| 失敗模式 | 沒有這個模組時會怎樣 | 對應機制 |
|---|---|---|
| 樣板檔完全沒被檢查 | 預掃在 `{% set %}` 解析失敗 → 整份檔案 0 條規則命中(靠 `enforce_parse` 擋下自動放行,但等於全部要人工看) | 展開成純 SQL 再送進預掃 |
| 改 macro 的 MR 看起來「沒動到 model」 | diff 只有 macro 檔,受影響的 model 不會被審查、也不會做執行驗證 | macro 反查 |
| 留言落在錯的行 | 展開後行數與原始檔不同 | 哨兵標記行號對應 |
| 找不到核定規格,或送審者自己挑規格 | 真實規格沒有 R 編號;MR 文字寫的編號等於送審者自己決定用哪份規格 | 依 project 資料夾對應規格 |
| **審查機被待審內容攻擊** | 樣板本質是可執行程式:可取得任意程式執行、讀檔、吃光資源 | 沙箱 + 不掛載入器 + 資源上限 + 子行程隔離 |
| **刻意隱藏 macro 呼叫躲過反查** | 反查回報「沒有影響」,MR 逃過審查 | 一律 fail closed(見下方) |

## 怎麼建的

### 一、展開(dbt_render)

自己用 Jinja2 展開,不呼叫 dbt。兩個理由:dbt 的 SQL Server 轉接器即使只編譯也要實際
連線;dbt 執行樣板時**不在沙箱內**,不適合拿來處理待審的 MR 內容。

代價是「會不會跟 dbt 不一樣」,所以驗收方式是**以 dbt 官方編譯結果為標準答案逐字比對**
(`tests/dbt_reference/` → `tests/fixtures/dbt_compiled/`),不拿自己寫的預期值比。

1. **`build_env()`**:建立含 dbt 樁的 `SandboxedEnvironment`。
   - `ref()` / `source()` 展開成 `"<資料庫>"."<綱要>"."<表>"`(資料庫名由呼叫端傳入,不猜);
     沒有專案資訊時綱要固定為 `dbo`,有專案資訊時見下方「`ref()` / `source()` 的精確度」
   - `config()` 回傳空字串、`var()` 取呼叫端給的值、`execute` 為 True、
     `is_incremental()` 預設為 False(比照 compile 期)。`var()` 的值照 dbt 的順序:設定檔的 `dbt.vars`
     與 `dbt.run_date_vars`(見 10 篇;等於排程的 `--vars`)> `dbt_project.yml` 最外層的 `vars` > `var()`
     的預設值;都沒有就展開失敗(dbt 也是)。`dbt_project.yml` 的值是樣板、或 `vars` 裡有子區塊(專案或
     套件層級,哪個 model 吃到哪個值不判斷)時無法確定,用到就展開失敗並寫原因。正式環境由排程每次
     傳入的變數(例如 `target_date`)審查時沒有人傳;日期變數一律給執行驗證測資的日期,展開出來的 SQL
     才撈得到沙盒裡的測資。一份審查開始時記下這組值(`start_review_invocation`),之後的展開都帶同一組。
     `modules` 只提供 `modules.datetime`(`datetime`、`date`、`timedelta`):用日期變數算前一天、上個月的
     寫法展得開;`now()`、`today()`、`utcnow()`、`fromtimestamp()` 這類看主機時間的擋下(跟 `run_started_at`
     同一道防線)。其他模組(`pytz`、`re`、`itertools`)不提供,用到就展開失敗並寫出是哪一個以 `incremental=True` 展開時回 True;
     `RenderResult.incremental_checked` 說明樣板(含它呼叫的 macro)有沒有呼叫 `is_incremental()`
   - `this`:跟 dbt 一樣兩種模式都提供(這個 model 自己的表,規則與 `ref()` 相同),所以
     `{% if this is defined %}` 裡的 SQL 一般模式就展開得出來,非增量的 model 直接寫 `{{ this }}`
     (例如自我 join)也不會展開失敗。沒有 database、或 model 名稱不能當表名(例如有連字號、點、數字開頭,dbt 都接受)時給不出值:仍然算有定義(`this is defined` 為 True,跟 dbt 一樣,否則寫在裡面的語句會被藏起來),但任何使用都失敗,錯誤訊息不帶檔名;沒用到的 model 照常展開。
     用到時帶表名提醒:增量模式一律算;一般模式看 model 本身有沒有寫到 `this`(只看語法樹,寫在
     沒進去的分支裡也算),或呼叫了定義裡寫到 `this` 的 macro(macro 檔最外層的程式碼不算)
   - `run_started_at`:帶 UTC 時區的 datetime,值是審查開始的真實時間,一份審查裡的展開共用一個
     (見 `start_review_invocation`)。dbt-core 1.12 是 `datetime.now(tz=pytz.utc)`,時區物件是 pytz 的
     `UTC`,這裡是 `datetime.timezone.utc`:兩者的屬性與部分方法的結果不同,所以**它與從它算出來的值
     (date / time / timedelta)只放行照實模擬、結果跟 dbt 相同的屬性與方法**(`_TIME_ATTRS_ALLOWED`:年月日
     時分秒、`weekday()`、`isoformat()`、`strftime()`、`date()`、`time()`、`timestamp()`、`utcoffset()`、
     `tzname()`、`replace()`、相減得到的 timedelta 的 `days` / `seconds` / `total_seconds()` 等),直接輸出也
     跟 dbt 相同。其他一律展開失敗、交人工(`is defined` 也是,比照表名物件),例如 `tzinfo`、`dst()`、
     `timetuple()`、`min` / `max`、`now()` / `today()` / `utcnow()` / `fromtimestamp()` 這類類別方法、
     `astimezone()`(不給時區時換成主機的時區;給時區要有時區物件,拿不到)。`pprint` 遇到時間值也展開
     失敗(帶出的 repr 跟 dbt 不同)。防線在沙箱取屬性那一層(`_guard_time_access`),所以從
     `run_started_at.min`、`.date()` 這類拿到的值也擋得到。呼叫端指定的值要是帶 UTC 時區的 ISO 字串。
     **執行驗證不用它**:model(含它呼叫的 macro)寫到 `run_started_at` 時不送沙盒,記成無法驗證
     (`RenderResult.run_started_at_used`,見「執行驗證」與下方已知限制);規則層的展開照舊用審查開始的時間
   - `env_var` **刻意不定義**:會把審查機的環境變數寫進 SQL;未定義則由 `StrictUndefined` 大聲失敗。
     `target.database` 在未提供 database 時同理
   - **所有 macro 檔共用同一個命名空間**:dbt 解析 macro 與檔案順序無關,逐檔各自展開
     會讓「呼叫排在後面檔案的 macro」找不到名稱(跨檔互相呼叫在真實專案很常見)
   - **`adapter.dispatch('x')`**:比照 dbt,先找 `<轉接器>__x`,再退回 `default__x`;
     兩者都沒有就報錯,不猜。轉接器名稱由 `adapter` 參數決定(預設 `sqlserver`,
     與正式環境一致),名稱同樣過識別字白名單。`adapter` 只提供 dispatch,
     其餘(`get_relation`、`execute`…)要連資料庫,展開期不該有,未定義即失敗
   - **macro 目錄可設定**(對應 dbt 的 macro-paths,預設 `macros/`);目錄設定同樣
     不接受絕對路徑、磁碟代號、`..`(跨平台判斷:Windows 上 `專案 / "/etc"` 會跳到
     磁碟根目錄,不能只靠 `is_absolute()`)
2. **展開**:比照 dbt 先去掉原始檔頭尾空白再渲染。
3. **行號對應(哨兵標記)**:在每行插入帶隨機權杖的 SQL 註解標記,再展開一次,從輸出
   讀回標記。**自我驗證**:去掉標記後必須與正常展開逐字相同;不相同就退回 difflib
   近似對應,再不行就標在檔案層(`line: 0`)。原則是**寧可不指行,也不要指錯行**。
   權杖每次隨機產生,MR 內容無法偽造。
   以 `{{-` / `{%-` / `{#-` 開頭的行會吃掉前面的換行,標記不能插在它前面(會擋住
   空白控制),改把左修剪拆成一個只輸出標記的 `{{- '標記' }}`,後面接去掉 `-` 的原
   標記:輸出只多了標記,這行(例如 `{{- 巨集() }}` 展開出的多行)仍有自己的行號。
   空白控制把幾行接成一個輸出行時,這行歸給內容開頭所在的原始行。
4. **`ref()` / `source()` 的精確度(`dbt_relations`)**:呼叫端從專案檔案整理出
   `DbtProjectInfo`(`project_info_from_files()`),交給 `render_model(project=...)`。

   | 情況 | 沒給專案資訊 | 有給專案資訊 |
   |---|---|---|
   | 找得到的 `ref()` | 以 model 名稱為表名,帶提醒 | 照 dbt 規則展開,不帶提醒 |
   | 找得到的 `source()` | 綱要固定 `dbo`,帶提醒 | 用 `sources.yml` 的 schema / identifier(schema 預設 = 來源名),不帶提醒 |
   | 確定不存在 | 照常展開,帶提醒 | 展開失敗(dbt compile 一樣會失敗) |
   | 無法確定 | — | 以慣例展開,帶「表名無法確定」提醒 |

   - **「確定不存在」的條件**(缺一就只提醒、不判失敗,寧可保留提醒也不冤枉開發者):
     沒用 dbt 套件(套件的 model / source 不在 repo 裡)、呼叫端提供了 seed / snapshot /
     Python model 的名單(打包只收 `.sql` / `.yml` 的內容,看不到 `.csv` 與 `.py`;名單要從
     檔名清單取得,snapshot 的名稱寫在 `{% snapshot %}` 區塊上)、所有屬性檔都解析得了、呼叫端
     以 `root_files_checked=True` 明確確認已檢查專案根目錄的 `packages.yml` /
     `dependencies.yml`(沒傳進來不等於沒有)
   - **表名照 dbt 的規則算**(model 的 alias / schema;`model_identity`):
     - 字串常值的設定照 dbt 的合併順序取值:`dbt_project.yml`(`models:` 底下照資料夾由淺到深,
       指名 model 的最優先;`+alias` 與不加前綴的 `alias` 都算)→ 屬性檔的 `config:` →
       model 檔的 `config()`(同一個檔有好幾個,後面的蓋過前面的)。每個設定各自覆蓋
     - alias:有值(非空字串)用它去掉頭尾空白,否則用 model 名稱(dbt 的 `generate_alias_name`)
     - schema:沒有自訂值是 target 的 schema(`dbo`);有自訂值時看要不要串接(下一點)
     - database:一律用約定的假名(見下面「資料庫名」那點),model 設的不採用
     - 算出來表名相同的 model(例如資料夾層級設了同一個 alias)dbt 會編譯失敗,記成無法確定;
       算出來的名稱不是英數與底線時也記成無法確定(照 model 名稱展開,不讓展開失敗)
     - 對照:`tests/dbt_reference/relation_names.py` 的合成小專案與預期表名照 dbt 的原始碼推出;
       有 dbt-sqlserver 的環境可以用它的 `write` / `check` 拿 `dbt parse` 的 manifest 驗證
   - **自訂 schema 要不要串接**(dbt-sqlserver 的 `sqlserver__generate_schema_name`):
     `dbt_project.yml` 的 `flags.dbt_sqlserver_use_default_schema_concat` 或同名 `vars` 任一個是
     true 就串接(`<target schema>_<自訂>`),否則自訂值原樣用。**兩個都沒寫時看轉接器的預設值,
     而這個預設在不同版本相反**(1.9.2 是 false,1.12 起預設 true),所以由部署端在設定檔填
     `dbt.sqlserver_schema_concat`(見 10 篇);沒填就記成無法確定。值不是布林、或 var 寫在專案
     層級的子區塊裡時也是無法確定,部署端的預設不蓋過
   - **只偵測、不模擬**:snapshot 的 `target_schema` / `target_database`
     (dbt 用它們覆蓋 schema / database;只看屬性檔與 `config()` 的參數。`dbt_project.yml` 的
     `+target_schema` 不讓整個專案無法確定:snapshot 本來就一律無法確定,見下一點)、
     `generate_*_name`、樣板值或不是字串的 alias / schema / database、屬性檔裡寫在 `config:`
     外面或加了 `+` 的 alias / schema / database、ephemeral
     (被引用時展開成 CTE,不是表名)、停用(`enabled` 不是 true,被引用時 dbt 編譯失敗)、
     model 版本、同名的 model(dbt 編譯失敗;model 與 seed / snapshot 同名也算)、同一個 model
     在屬性檔出現兩次、明寫 null / None 想蓋掉上層設的值(dbt 是清掉還是保留沒有逐一查證)、
     Python model(內容不讀)、macro 裡呼叫的 `config()`(作用在呼叫它的
     model 上,看不出是哪些,整個專案都無法確定)、看不懂的屬性檔(裡面可能就有某個 model 的
     alias,整個專案都無法確定);屬性檔與 `dbt_project.yml` 的 `seeds:` 區段、屬性檔的 `snapshots:`
     有表名設定時同樣無法確定(`dbt_project.yml` 的 `snapshots:` 區段的 alias / schema / database
     不算:snapshot 本來就一律無法確定,這幾個設定只改得到 snapshot 自己;停用與 ephemeral
     照樣算)。有這類設定就保留提醒
   - **呼叫端提供的名稱(seed / snapshot / Python model)只代表存在,表名一律無法確定**
     (#19 review):只有名稱、看不到內容,而 snapshot 的 `target_schema`、Python model 的
     `dbt.config()` 都寫在內容裡。`ref()` 得到名單上沒有的名稱時照樣判成不存在
   - **model 檔內 `config()` 的偵測用白名單**:每個參數都必須是「名稱 = 常值」(字串、數字、
     布林、字串清單),alias / schema / database 要是字串或 `None`(名稱分大小寫),不能有
     `target_schema` / `target_database`,`materialized` 也不是 ephemeral,才算確定。字典寫法、`**` 展開、變數、`var()`、樣板運算、沒有右括號,一律算可能改名——
     看不懂的寫法會自動往「無法確定」靠,不會漏判。屬性檔與 `dbt_project.yml` 的
     `materialized` 為 ephemeral 或樣板值時同樣無法確定
   - **`config.set()` 一律算可能改名**(#19 review):dbt 的 `config.set(name, value)` 等同
     `config({name: value})`,寫在 model 或 macro 裡都一樣。連同 `config['set']`、
     `config|attr(...)` 一起認,不看參數。**只認這幾種寫法,不是看到 config 這個字就算**:
     註解、欄位名、名為 config 的區域變數(範例專案的註冊表 macro 就這樣寫)都很常見,
     全部算進去會讓整個專案都帶提醒。已知偵測不到:先把 `config` 指給別的變數再呼叫
     它的 `set`(`{% set c = config %}` 之後 `c.set(...)`),會被當成確定
   - **資料庫名一律用呼叫端給的約定假名**,不採用 `sources.yml` 宣告的 database:
     展開結果會出現在審查報告裡,不放正式資料庫名;規則也不看資料庫名
   - **macro 檔最外層的 `ref()` 不判定**:dbt 不會執行那段程式碼,在那裡失敗會冤枉開發者
   - 專案檔案來自待審的 commit:YAML 一律用安全的載入器(有 libyaml 時用 C 版,行為相同、
     約快 4 倍);輸入形狀不對就回傳「全部無法確定」;`sources.yml` 宣告的名稱拼進 SQL 前過
     識別字白名單;YAML 別名可以把「來源 × 表」放大成平方級,所有屬性檔合計最多處理
     `MAX_PROPERTY_ENTRIES`(50,000)筆,超過即無法確定;`config()` 的掃描是線性時間
   - 接線時:屬性檔的解析放進子行程並設逾時(純 Python 解析 50 MB 最壞約一分鐘),
     屬性檔設單檔大小上限

   以 `tests/dbt_reference` 驗證:有專案資訊時,與 `dbt compile` 逐字一致且不帶提醒。

### 二、反查與規格對應(dbt_impact)

**只解析,不執行**:用 Jinja 解析器取得語法樹,記錄「誰引用了哪些名字」,再反向走訪。

```
model  mrt_ALPHA      引用 → flag_large …
macro  flag_large     引用 → get_rules
macro  get_rules      引用 → (無)

MR 改了 get_rules 所在的檔案 → 反向走訪 → mrt_ALPHA 受影響
回報呼叫鏈:get_rules(macros/registry/rules.sql) → flag_large → models/mrt_ALPHA.sql
```

納入的引用寫法:直接呼叫、命名空間呼叫、**當成值傳遞**、`adapter.dispatch` 的各轉接器
實作、`config(post_hook="{{ … }}")` 字串中的樣板、`dbt_project.yml` 與 model 目錄 yml
中的 hook。被刪除或改名的 macro 透過**變更前內容**找回原本的呼叫者。

受影響的 model 怎麼對規格,見下一節「規格依 project 資料夾對應」。

### 規格依 project 資料夾對應(`orchestrator/spec_index.py`)

`dbt.enabled` 開啟時,審查找規格**只**用這個方法;MR 裡寫的 `R-` 編號、model 的檔名都不決定用哪份
規格——那等於讓送審者自己挑規格(寫一個寬鬆規格的編號,執行驗證就拿錯的規格驗)。

**放置方式**

```
specs/                         ← repo 根目錄,只看直接一層的 .md,檔名不限
  RULE_X1_spec.md               ← 「基本資料」表格:| 序號 / 程式名稱 | DEMO02 / RULE_X1 |
<dbt 專案>/models/             ← dbt_project.yml 的 model-paths(預設 models)
  DEMO02/                   ← 第一層資料夾 = project 編號
    mrt_RULE_X1.sql
    staging/stg_x.sql          ← 子資料夾也屬於 DEMO02
    earlyjob/mrt_RULE_X1_ej.sql
```

- 編號取自規格「基本資料」表格 `序號 / 程式名稱` 那一列,`/` 前面那一段。全形字先轉半形;只接受
  英數字、底線與 `-`(最多 64 字);程式碼區塊裡的不算;同一份規格寫了兩個不同的值時不採用。
- 會決定 project 的檔案:model 目錄底下的 `.sql` 與 `.py`。macro(macro-paths 底下)、yml 等設定檔
  不決定 project;只改 macro 時,受影響的 model 逐一依所在資料夾找規格(見上一節)。
- 受影響的 model 的規格只在 **MR 自己沒有任何程式檔**時(例如只改 macro)拿來當這個 MR 的規格。
  MR 有程式檔但對不到(下表任一種)時不改用,照樣記「無規格可驗」並寫原因:不然改了 macro 又改了
  P09 的程式,會拿受影響 model(在 P02)的規格去驗 P09 的程式、報告寫通過。
- 規格清單每份審查讀一次:真實 GitLab 模式用唯讀 token 打包下載審查釘住的那個 commit 的 `specs/`
  (跟 dbt 專案同一種取法,一次請求,本來就是這個 MR 的版本);mock 模式讀工具內建的 `specs/`,
  再疊上這個 MR 改過的版本(刪掉的不算)。

**對不到時一律交人工**(記成「無規格可驗」major,finding 寫明原因;處理方式是放對資料夾或補規格):

| 情況 | finding 的說法 |
|---|---|
| 檔案不在 dbt 專案的目錄裡、不在 model 目錄裡、直接放在 model 目錄底下 | 這個檔案不屬於任何 project |
| 資料夾名稱不是編號的格式(含空白、非 ASCII…)或路徑不合法 | 同上,原因寫在括號裡 |
| 編號沒有對應的規格(只有大小寫不同的編號有規格時另外提示,不採用) | project X 沒有對應的規格 |
| 同一個編號有兩份以上規格 | project X 有 n 份規格(列出檔名),不自行擇一 |
| MR 改到的程式分屬不同 project,而且其中有對不到的 | 改到的程式分屬不同 project,無法決定用哪一份規格 |
| 檔案從一個 project 資料夾搬到另一個(`old_path` 與 `path` 的編號不同) | 檔案搬到了另一個 project 資料夾,需要人工確認 |
| 規格清單取不到(唯讀 token 沒設、沒有釘住 commit、下載或解開失敗) | 「取不到規格」(環境的問題,不叫開發者補規格;代碼見 10 篇) |

MR 改到的程式分屬不同 project、每一個都對到剛好一份規格時,執行驗證每份規格各自驗
(`spec_index.choose_each`、`pipeline._run_exec_units`,見 05 篇「對到好幾份規格」)。

規格的編號被這個 MR 改掉、或規格檔被改名搬出 `specs/` 時,由「MR 改到規格」的既有防線處理(列在報告最上面、交人工確認;見 04 篇)。

`examples/sample/RETAIL_M1_spec.md` 是**格式骨架範例**,不在 `specs/` 底下,不會被對應。評測用的
規格放在 `specs/`,編號用評測專用的值(例如 `SAMPLE01`、`EVAL862`);同一個編號再放一份正式規格時,
會變成兩份、不自行擇一,不會默默用到評測規格。

dbt 關閉時(一般 SQL repo、評測的非 dbt 題目)維持 MR 裡的 `R-` 編號對應 `specs/<代號>.md`。這條路
仍然由送審者決定編號,只適合規格與程式由同一個人整理、而且另有人工審核的情境;部署端請開啟 dbt。

**已知限制**:GitLab 打包下載時 `specs/` 目錄不存在的回應未實測;解不開時記成「取不到規格」(交人工)。
`specs/` 底下的子目錄只讀 `specs/tables/`(見下一節),其他不讀。

### 表定義放在 `specs/tables/`(`orchestrator/table_defs.py`)

執行驗證要先在沙盒建出規則讀的表。規格沒寫「資料表定義」的表,可以由部署端把表結構放在
`specs/tables/`;dbt 開啟時,審查會把規則用到的那幾張補進**執行驗證用的**規格(測資生成與
dbt 展開都讀這一段;主審查的 prompt 不加)。

**放置方式**:一張表一個 UTF-8 檔。既有的 SSMS「Script Table as → CREATE To」輸出可以直接存為
`specs/tables/<表名>.sql` 或 `specs/tables/<schema>.<表名>.sql`。省略檔名的 schema 時,以 `CREATE TABLE`
裡的 schema 為準。也可以繼續用 `specs/tables/<schema>.<表名>.md`,SQL 圍欄可省略。
新增或修改表(ALTER)時,把檔案更新成完整的最新 CREATE。兩種副檔名都視為表定義,MR 改到時列在
「修改了規格」那條、交人工。

**怎麼用**

- 規格清單那一包下載(真實模式)裡一起收,不多發請求;mock 模式讀內建 `specs/tables/`,再疊上這個 MR
  改過、刪掉的版本。
- 原文不進沙盒、也不進 prompt:只解析出每個欄位的名稱與型別,重新組成 `CREATE TABLE [表] ([欄] 型別, …)`。
  `USE`、`SET`、`GO`、註解、`ALTER TABLE … ADD CONSTRAINT`、檔案群組選項都丟掉;NOT NULL、DEFAULT、主鍵、
  外鍵、CHECK、UNIQUE、**IDENTITY**(會擋住測資明確給值)不帶。型別保留 SQL Server 原本的寫法。
- 只補規則 SQL 裡以完整單字出現過的表;規格自己定義了的表以規格為準。
- 欄位超過 30 個的表,只留名稱在規則 SQL 裡以完整單字出現過的欄位(測資每一列要依序給每一欄的值,
  欄位太多會讓測資生成的輸出過長);SQL 裡有 `SELECT *` 或 `別名.*` 時不裁。沙盒說某個欄位不存在、而那個
  欄位是被裁掉的,記成「執行驗證無法完成(測資表少了欄位)」,不說成 SQL 的錯。
- 用了哪些表、有沒有裁欄位,記在報告的 `_repo_tables`。

**不採用、記一條 info「執行驗證的表定義(specs/tables/)」的情況**(規則用到那張表時才提醒):

| 情況 | 說法 |
|---|---|
| 檔名不合表定義格式、沒有或不只一句 CREATE TABLE、表名跟檔名不同、帶資料庫名 | 「…,沒有採用」並寫原因 |
| 表名或欄位名不是英數字與底線 | 同上 |
| 規則用到計算欄、或用到不支援的型別(timestamp / rowversion、xml、geography、自訂型別、`INT(5)` 這種不合法的參數…) | 定義不完整,沒有採用 |
| 同一個表名有不只一個定義檔(含不同 schema、同時放 `.md` 和 `.sql`) | 沒有採用 |

沒採用的表照舊沒有定義,執行驗證跟以前一樣回報(例如測資建不起來),不會猜。dbt 關閉時不讀
`specs/tables/`。

**限制**:沒有更新的表定義(表改了、檔案沒改)程式看不出來。`ref()` 的上游 model 與 snapshot 不用寫在這裡,
見下一節。

### 上游 model 與 snapshot 的表結構沿 `ref()` 推出(`orchestrator/upstream_tables.py`)

`ref()` 的上游由同名的測資表代替(見「執行驗證」那一節的表),但上游的輸出欄位不在資料字典裡,
部署端也不會手寫 CREATE。規格(含 `specs/tables/`)沒有那張表時,改由 dbt 展開推出它的結構,補進
**執行驗證用的**規格「資料表定義」(測資生成與沙盒執行都照它;主審查的 prompt 不加):

1. 以 collect 模式展開要驗的 model(`dbt_exec.upstream_refs`):`ref()` 指向規格沒有、但表名確定的
   model / snapshot 不讓展開失敗,記下名稱,先指向 `[dbo].[表名]`。
2. 沿 `ref()` 往上:每個上游同樣以 collect 模式展開,依相依順序排好。上游只能是 SQL model 或用
   `{% snapshot %}` 區塊寫的 snapshot;seed、Python model、其他套件、表名無法確定的不建。
3. 在沙盒建一個暫用的資料庫(`segcra_sbx_<隨機碼>`,用完刪掉):先建規格的表,以及 `specs/tables/`
   裡上游展開後讀得到名稱的表(**完整欄位**:上游讀的原始表多半只有上游讀,不在要驗的 model 裡,
   `table_defs.augment` 不會補進規格;上游讀的欄位也不一定是要驗的 model 讀的,所以不裁),再依序用
   `sys.dm_exec_describe_first_result_set` 描述每個上游展開後的 SQL 會輸出哪些欄位與型別(不執行查詢、
   不需要資料;`WITH` 開頭的也描述得了),照著 `CREATE TABLE [dbo].[表名]`,下一層就讀得到。型別由
   SQL Server 推出(例如 `SUM(DECIMAL(14,2))` 是 `numeric(38,2)`),只收 `specs/tables/` 也收的型別。
4. snapshot 照 dbt-sqlserver 建 snapshot 表的寫法(`select *` 後面接四個管理欄位)補上
   `dbt_scd_id varchar(32)`(`CONVERT(VARCHAR(32), HashBytes('MD5', …), 2)`)與 `dbt_updated_at`、
   `dbt_valid_from`、`dbt_valid_to`,三個的型別跟 strategy 的 updated_at 相同:timestamp 是 `updated_at`
   那一欄的型別;check 有設 `updated_at` 時同上,沒設時是 `snapshot_get_time()` 的
   `CAST(SYSDATETIME() AS DATETIME2(6))`,也就是 `datetime2(6)`。
5. **只把要驗的 model 直接 `ref()` 的上游補進規格**(測資只放在這幾張);更上層的只在推結構時用。
   直接讀的上游欄位超過 30 個時,跟 `specs/tables/` 一樣只留要驗的 model 裡看得到名稱的欄位(有
   `SELECT *` 或 `別名.*` 時不裁);沙盒說缺的欄位正是被裁掉的,改寫成「執行驗證無法完成(測資表少了
   欄位)」,不說成 SQL 的錯。規格的「資料表定義」只寫「待補」時照樣推,補上的表包在新的圍欄裡。
6. 推出的表記在報告的 `_upstream_tables`(`direct` 標出是不是直接讀的、`dropped` 是裁掉的欄位),補一條 info「執行驗證的上游表結構(沿 ref() 推出)」寫明
   哪些、只推了結構、上游的邏輯沒有執行。snapshot 推出來後,展開時表名也算確定(`sandbox_upstream`
   的 `snapshots`),由那張測資表代替。
7. **給測資生成的上游說明**(`upstream_tables._context_section`):補過的規格最後加一段「執行驗證的上游表說明
   (程式補上,不是需求)」,寫要驗的 model 直接讀哪幾張表、每張直接讀的上游展開後的 SQL(每張最多
   `MAX_DEFINITION_CHARS` 字元、整段最多 `MAX_CONTEXT_CHARS`),並要求同一筆業務資料在各表一致、定義不要拆成
   條件。放在規格最後、`資料表定義` 之外,不影響表的解析;測資生成的 system prompt 不變。給的是上游的 SQL,不是要驗的
   model 的 SQL,測資生成仍然看不到被審的程式。
8. **測資沒放齊時不算不符**(`spec_exec.run_spec_exec`,只在上游由測資代替時):測資生成只看得到規格與表結構,
   不知道規則讀哪幾張、各表怎麼來;真模型實測時資料只放進看起來像明細的表,規則直接讀的加總表是空的,
   正確的 SQL 也「應命中卻沒命中」。所以:
   - `schema_ddl` 照規格補齊(`_with_spec_ddl`):規格有、模型沒列的表補上,不然 SQL 讀到沙盒沒有的表。
   - 應命中卻沒命中、而規則**一定要有資料**的表(`_required_tables`:最外層的 FROM 與 INNER / CROSS JOIN,
     讀的是 CTE 或子查詢時往裡找;LEFT JOIN 右邊、RIGHT JOIN 左邊、FULL JOIN、WHERE 裡的子查詢、UNION 都
     不算,解析不了時一張都不算)有一張在案例裡沒有資料(`_empty_read_misses`):剔除(`dropped_cases` 的
     `by` 是 `empty-read`)、列覆蓋缺口,不交給仲裁、不報不符。`NOT EXISTS` 讀的排除名單本來就該是空的,
     不算;真模型實測時,資料放齊、排除名單空著的案例,埋錯(`>=` 改 `>`)的 SQL 沒命中,照樣交給仲裁。
   - 資料列的表名寫成 `dbo.x`、`[dbo].[x]` 時去掉 `dbo.`(`_bare_row_tables`,所有執行驗證都適用):規格的表
     結構是 `[dbo].[x]`,模型常照抄;以前整個案例當成表名非法丟掉、重新生成,真模型實測一輪多花 20 多分鐘。

9. **拉鏈表(snapshot)的測資由程式檢查**(`spec_exec._snapshot_checks`,要驗的 model 直接讀 snapshot 時):
   審查時日期變數一律給測資日期(`spec_exec.WIN_START`,`upstream_tables.TEST_DATE` 同一天)。拉鏈表的版本沒涵蓋
   測資日期時,正確的 SQL 也撈不到;沒有舊版本時,取版本的條件(`dbt_valid_to IS NULL`,或
   `日期 >= dbt_valid_from AND 日期 < ISNULL(dbt_valid_to, …)`)寫錯也驗不出來。snapshot 的紀錄多帶 `strategy` 與
   `unique_key`(只認單一欄位名稱;清單、運算式、沒設定記原因),管線把直接讀的交給執行驗證(`_executed_snapshots`)。
   測資生成之後、送進沙盒之前檢查:
   1. 讓規則命中的案例,拉鏈表要有一列在測資日期有效的版本(`dbt_valid_from` ≤ 測資日期 00:00,`dbt_valid_to`
      是 NULL 或晚於測資日期);沒有就剔除,列缺口「拉鏈表沒有在測資日期有效的版本」。
   2. 整組案例裡至少一個 key 同時有有效版本與已結束的舊版本(`dbt_valid_to` ≤ 測資日期);沒有就列缺口
      「拉鏈表沒有舊版本,沒驗到取版本的條件」。
   3. 同一個 key 最多一列 `dbt_valid_to` 是 NULL;4. 版本時間不重疊(`dbt_valid_from` < `dbt_valid_to`,前一版的
      `dbt_valid_to` ≤ 下一版的 `dbt_valid_from`);6. `dbt_updated_at` 等於 `dbt_valid_from`,timestamp 的
      `dbt_valid_from` 等於 `updated_at` 那一欄;7. `dbt_scd_id` 有值、不超過 32 字、不重複;時間看不懂也算。
      不符合的剔除,寫明是哪個 key、哪一條(這種資料不是 snapshot 真的會產生的)。
   5. `unique_key` 認不出來時不猜,列缺口寫明原因;要 key 的 2–4 不做,其他照做。

   剔除的案例跟 `_empty_read_misses` 一樣不執行、不交給仲裁,列進覆蓋缺口,執行驗證不算通過。給測資生成的上游說明
   在有 snapshot 時寫明測資日期、要放已結束的舊版本與「舊版本符合、有效版本不符合」的案例;要驗的 model 自己讀
   `dbt_valid_from` 時,再要一個測資日期之後才開始的版本。

   **用 `run_started_at` 分流取版本的寫法不會執行驗證**:審查時 `run_started_at` 是審查開始的時間,跟測資日期
   對不上,記成待驗證(`RUN_STARTED_AT_UNVERIFIED`),由 H008 交人工。推上游時就知道這件事
   (`UpstreamResult.blocked`),管線記的原因用它;以前會先撞到「上游的表不在規格裡」,說成缺表。

**snapshot 的設定照 dbt 的優先順序合併**:`dbt_project.yml` 的 `snapshots:` 區段(專案名底下一層層
資料夾,越深的蓋掉越淺的;`+鍵` 或值不是物件的鍵是設定)< 屬性檔(yml)的 `config:` < 區塊裡的
`config()`。合併後的 `alias` 是固定的表名時,建出來的表就叫那個名稱(展開時 `ref()` 也指到它)。其他設定要能確定,否則不建、寫出原因:`config()` 只能有一個、參數都要是常值;只認不影響表名
與欄位的設定(`strategy`、`unique_key`、`updated_at`、`check_cols`、`target_schema`、hook 等),不是固定表名的 `alias`、
`snapshot_table_column_names`、`dbt_valid_to_current`、`hard_deletes`、`enabled` 與認不得的一律無法確定;
strategy 要是 timestamp 或 check,timestamp 要有 `updated_at` 而且是查詢輸出的欄位。任何一層看不懂、
用 yml 定義的 snapshot(有 `relation:`,沒有 SQL 區塊)、同名的不只一個,也不建。查詢自己就有管理欄位
名稱的也不建。

**推不出來時**(上述情況、展開不了、增量或用到 `run_started_at` 的上游、`ref()` 繞回自己、超過
20 張或 8 層、沙盒沒設密碼或連不上、描述出錯、沒有名稱或重名的欄位、不支援的型別):規格不補,
補一條同標題的 info 寫出原因;要驗的 model 照舊因為缺表展開失敗,記待驗證交人工。

**只解決「表長什麼樣」**:測資直接放進上游表,上游的邏輯照舊沒有執行;上游要連同邏輯一起驗,要
依相依順序在沙盒真的跑上游的 SQL,是下一步。

### 三、fail closed:無法確定時一律交人工

**絕不因為判斷不出來就當成沒有影響。** 下列情況標為 `needs_human`,並保守列出可能受
影響的 model:

| 情況 | 例子 |
|---|---|
| 動態呼叫 | `context[變數]()`、`adapter.dispatch(變數)` |
| hook 在執行期才組出來 | `config(post_hook="{" ~ "{ x() }}")`、`var(...)`、`**kwargs`。**已用 dbt 實測:這類寫法會被還原成 macro 呼叫並執行** |
| 物件被取別名或傳出去 | `{% set c = config %}`、`{% set c = context %}`、`helper(self)` |
| 經由物件內省取用 macro | 私有屬性(`__globals__`)、macro 物件的 `.context`、`attr()` / `map(attribute=)` 等 filter(含位置參數寫法) |
| yml 中的樣板 | 解析失敗、含動態呼叫,或含可能藏住名稱的 YAML 跳脫(`\x`、`\u`、行尾接行) |
| 覆寫 dbt 內建 | `generate_schema_name`、materialization:影響全部 model |
| **找不到任何 model** | 目錄設定錯、呼叫端沒傳 model:不是「沒有影響」,是無法判斷 |
| **變更前內容不齊** | 有給 `base_files` 卻缺了被改的檔案,且未宣告為新增檔 |
| 其他 | 專案 hook、檔案解析失敗、路徑不合法、超過資源上限 |

檔案解析失敗時寫出是哪一種(`dbt_impact.SCAN_SYNTAX` / `SCAN_TOO_DEEP`):**Jinja 語法錯誤**(dbt 一樣解析不了,整個專案失敗;改到的 macro 檔另有 blocker,見下方「改到的 macro 檔本身」)與**巢狀太深**(分析用的遞迴上限,dbt 不一定失敗)。macro 檔、model、snapshot、變更前後的比對都一樣。超過資源上限不在這裡:整個反查直接保守判定,另有說明。

同時確認**常見的正常寫法不會誤報**(否則每個 macro MR 都得交人工):與範例相同的
`{% set config = {...} %}` 註冊表、寫死的 hook、`config.get`、`set_sql_header(config)`、
`join('_')`、`sort(attribute='name')` 等 22 種,且都確認過 dbt 接受。

## 資安

**這兩個模組處理的是待審的 MR 內容,不是我們自己的程式碼。** 每一項都經過實際攻擊驗證,
並有測試防止被改回去。

### 展開器

| 風險 | 實測(修正前) | 防護 |
|---|---|---|
| 樣板注入取得任意程式執行 | 惡意樣板成功執行 `os.getcwd()` | `SandboxedEnvironment`;要求 **jinja2 ≥ 3.1.6**(更早版本有沙箱逃逸 CVE-2024-56326、CVE-2025-27516),版本不符拒絕展開 |
| 讀取審查機檔案 | `{% include %}` 讀得到 `config/` 下的檔案(可能含 token) | 不掛任何檔案載入器;macro 由程式自行讀入;略過符號連結 |
| 讀取環境變數 | — | 不提供 `env_var()` |
| 覆寫內建繞過防護 | 自訂 `ref` macro 產出 `x"; DELETE FROM t; --`;自訂 `var` 蓋掉呼叫端的值 | macro 不得與 dbt / Jinja 內建同名;macro 檔的模組層 `{% set %}` 不進共用命名空間 |
| 識別字注入 | 原始碼看似無害的 `ref('...')`,展開後藏了另一段 SQL | 表名只接受英數與底線 |
| 指向錯誤的關聯 | `ref('t', version=2)` 在 dbt 是另一張表,我們忽略參數 | 拒絕展開(沒有 manifest 可解析版本) |
| 偽造行號標記 | MR 放入仿冒標記,行號對應降級 | 標記使用每次隨機產生的權杖 |
| 資訊洩漏 | 錯誤訊息帶出審查機完整路徑;`{{ ref }}` 輸出記憶體位址 | 錯誤訊息不含路徑、不含控制字元、有長度上限;不輸出函式物件;給不出值的 `this` 連 `repr`(`pprint`)都失敗 |
| 樣板辨認自己在展開器裡,把語句藏起來 | `{% if invocation_id != '固定值' %}`、`{% if run_started_at.year > 2000 %}`、`{% if run_started_at.tzinfo.zone is defined %}`、`{% if this is not string %}`、`{% if this.keys is defined %}` 裡的 DELETE 審查時不出現、執行時照跑 | `invocation_id` 每份審查不同(格式同 dbt 的 uuid4),`run_started_at` 是真實時間(不是固定值),時間值只放行結果跟 dbt 相同的屬性與方法(時區物件、`dst()` 這類跟 dbt 不同的一律展開失敗,見上面 `run_started_at` 那段);同一份審查裡的展開(預掃的一般與增量、受影響 model 的前後)共用一個值,跟 dbt 一次執行一個一樣,兩種模式的同一句才不會被算成兩句。`this` / `ref()` / `source()` 回傳表名物件(`_Relation`):對它們做 `defined` / `undefined` 以外的 `is` 判斷(含放在判斷的參數、清單、dict 裡),或取 `database`、`schema`、`identifier`、`name`、`table` 以外的屬性與索引(含 `attr`、`map(attribute=…)`),一律展開失敗、交人工——dbt 的 Relation 物件跟字串的型別判斷結果、有哪些屬性都不同,逐個模擬模擬不完。`string` 濾器把表名物件轉成一般字串,跟 dbt 一樣 |
| 樣板改到呼叫端資料 | `{% do var('x').append(...) %}` 改到呼叫端的 list | 變數每次取用都給複本;`target` 唯讀 |
| ReDoS | 內部正規表達式是平方時間,40 萬字元約 40 分鐘 | 改為線性時間掃描 |
| 資源耗盡 | `((9**256)**256)**256`、超大字串、無窮迴圈 | 原始碼 / macro / 輸出 / 整數運算上限;子行程隔離 |

### 反查

| 風險 | 防護 |
|---|---|
| 分析時執行到惡意樣板 | 只解析不渲染;解析器同樣用沙箱、不掛載入器;測試以 AST 檢查模組內沒有讀檔、渲染或執行的呼叫 |
| 惡意路徑 | 路徑白名單:拒絕絕對路徑、`..`、反斜線、冒號、控制字元與雙向文字控制字元 |
| 刻意隱藏 macro 呼叫 | 見上方 fail closed;以 48 種規避寫法與 8 種 yml 規避寫法測試 |
| 故意不寫結束標籤讓解析卡住 | 自訂標籤解析器在檔案結尾必定停止 |
| 資源耗盡 | 檔案數、單檔與總字元數(含變更前內容)、語法樹節點數、字串內樣板巢狀深度上限,超過即 fail closed;走訪不用遞迴,名稱掃描線性時間 |
| 輸出被灌爆 / 帶出控制字元 | 說明文字數量與長度有上限,只含已過白名單的路徑與識別字 |

### 共用與供應鏈

- **子行程隔離**(`isolation.py`):逾時強制終止;Linux 上限制記憶體;子行程異常結束、
  被系統終止、拋例外、**啟動失敗**一律收斂成失敗結果,訊息不帶輸入內容。它也是安全邊界的一層
  (Jinja 沙箱萬一有逃逸漏洞時):
  - 以 subprocess 啟動,只給 `CHILD_ENV_NAMES` 列的環境變數(系統執行需要的、子行程裡的模組匯入時讀的
    `SQL_DIALECT`、`LINT_TIMEOUT_SECONDS`);`GITLAB_*`、`SANDBOX_*`、模型端點的通行碼一開始就不給。
    在子行程裡才刪掉不夠(Linux 的 `/proc/self/environ` 仍留著啟動時的那一份)。子行程用到的模組
    新增讀環境變數的地方時,`tests/test_isolation.py` 會要求決定給不給
  - 參數與結果都用 JSON 傳遞,不用 pickle:主行程只建出基本型別、容器與呼叫端列出的 dataclass
    (欄位名稱要完全一致);不是 JSON、形狀不對、超過 256 MB、巢狀超過 64 層都算失敗,錯誤訊息去掉
    控制字元並截短
  - 拆成兩支:`isolation.py` 是主行程那一側(啟動子行程、只給列出的環境變數、限時、讀回結果),
    `isolation_child.py` 是子行程裡實際跑的那一側(進入點、JSON 編解碼)。`tests/test_dbt_render.py`
    的 import 白名單管後者:子行程處理不可信的內容,不能有網路、指令執行、寫檔的能力。前者要啟動
    子行程,需要 `subprocess` 與 `os`,不在白名單裡——它不讀、不展開不可信的內容(只當成參數編碼後
    交給子行程),指令固定(`sys.executable -I` 加固定的進入點,不經 shell);它用到的 `subprocess`、
    `os`、`asyncio` 由 `tests/test_isolation.py` 與 `tests/test_dbt_render.py` 的語法樹檢查鎖住
  - 限制:子行程讀得到磁碟上的檔案(跟主行程同一個帳號)
- dbt 內建 macro 名稱清單由 `dbt parse` 產生,**只收錄名稱,不含任何程式碼**;來源套件
  版本與授權取自套件中繼資料(dbt-core、dbt-adapters 為 Apache-2.0,dbt-sqlserver 為 MIT)
- 產生標準答案的腳本只傳白名單內的環境變數給 dbt,並關閉 dbt 的匿名使用統計
- 對照專案的連線設定預設**驗證伺服器憑證**,不信任自簽憑證

### 已知限制

- **展開器與反查做不到的,記成待驗證**(帶 `stage`,`review_incomplete` 認得到、決策不放行;分數不扣由
  計分那邊收):展開失敗但不是 Jinja 語法錯誤(`[dbt 展開] 無法驗證`)、樣板原文有寫入語句或有分支沒展開到
  (同一個環節)、改到的 macro 檔載入不了(`[dbt macro 檢查] 無法驗證`:不認得的濾器、巢狀太深、載入失敗、
  檢查沒做完)、屬性檔的檢查沒做完(`[dbt 屬性檔檢查] 無法驗證`)、看不出名稱是否符合 Dagster 的規則
  (`[dbt 名稱檢查] 無法驗證`)、反查的影響範圍無法確定或受影響 model 沒檢查到、沒查規格、取不到規格、
  變更後展開失敗、無法跟變更前比較(`[macro 反查] 無法驗證`,跟「多出的規則命中」分成兩條)。**確定的**
  照規則本身的嚴重度:Jinja 語法錯誤(dbt 一樣解析不了)、多出的規則命中。這些是還做不到的地方,之後一處一處補。
- 反查確定不了呼叫對象時,原因分開寫、寫出是哪個檔:樣板字串有 Jinja 語法錯誤、巢狀太深、有可能藏住名稱的
  YAML 跳脫字元、真的動態呼叫(`dbt_impact.scope_reason`);外層接到遞迴上限時寫出是反查這一步、當時在處理
  哪個檔(不知道時寫「不確定是哪個檔」)。
- **`run_started_at` 只照實模擬了常用的屬性與方法**:時區物件(`tzinfo`)、`dst()`、`timetuple()`、
  `min` / `max` 等沒有照實模擬,用到就展開失敗、交人工(不會展開成功卻跟 dbt 不同)。之後要補的話一處
  一處對 dbt(pytz 的 UTC)實測後再放行。
- **用到 `run_started_at` 的 model 不做執行驗證**:展開時的值是審查開始的時間,測資固定在 `WIN_START`,
  排程拿 `run_started_at` 當資料日還是資料日的隔天,各個 model 不同,審查猜不到;換成固定值也一樣猜。
  所以記成無法驗證(「model 用到 run_started_at,審查不知道排程時間跟資料日期的關係」)。要補的方向:
  部署端在設定寫出排程時間跟資料日期的關係(像 `run_date_vars`),有設就照它換算,沒設才記無法驗證。
- **日期變數跟 `run_started_at` 比較的寫法一定交人工**:`{% if var('target_date') == run_started_at.strftime('%Y-%m-%d') %}`
  這種分「當天執行 / 補跑」的寫法,審查時日期變數是測資的日期、`run_started_at` 是真實時間,永遠不相等,
  規則層走「不是當天」那一邊,另一邊是沒展開到的分支;執行驗證這邊,用到 `run_started_at` 的 model 不送沙盒
  (見上一點)。
- **前一天的資料要寫進規格**:測資預設都在 `WIN_START` 當天(測資生成的第 6 點);model 讀前一天(例如
  `DATEADD(DAY, -1, '{{ var("target_date") }}')`)時,那一天的資料要由規格的資料表定義與案例寫出來,
  `spec_exec` 不自動產生。
- **`modules` 只提供 `datetime`**:`pytz`、`re`、`itertools` 等用到就展開失敗。

**本模組是審查輔助,不是資安邊界。** dbt 執行樣板時不在沙箱內,刻意以 Python 物件內省
在多層資料流中隱藏呼叫(例如把 macro 當參數傳給另一個 macro,再以執行期組出的名稱取
屬性),靜態分析無法完全判定。常見與低成本的手法都已擋下;真正的防線是執行沙盒與資安
審查。

## 對決策的影響

`dbt.enabled` 關閉時(預設):含樣板的檔案維持現行行為——預掃解析失敗 →
`enforce_parse` 補 major → 不得自動放行。

### 接線狀態(`dbt.enabled` 開啟時)

| 項目 | 狀態 | 行為 |
|---|---|---|
| 預掃前展開 | 已接上 | 含樣板的檔案先以 `render_model_isolated()` 展開再交給規則層;展開失敗則原樣退回,由 `enforce_dbt_render_failure()` 一律補 major(見下方)。lint 跑原始文字:lint 管的是開發者寫的程式,展開後的 SQL 不是他們寫、也不會看到的 |
| 依 project 資料夾對應規格 | 已接上 | 每份審查讀一次 `specs/` 建對照表;MR 的 R 編號不參與(見「規格依 project 資料夾對應」) |
| `ref()`/`source()` 精確度提醒 | 已接上 | 預掃結果帶 `dbt_render_notice`,後處理由 `enforce_dbt_notice()` 確定性補成 info finding(正式路徑與 dry-run 皆同) |
| 執行驗證(沙盒) | **支援引用 `source()` 與 `ref()` 的 model**(`ref()` 的上游 model 由規格裡同名的測資表代替) | 展開成沙盒用的 SQL 再執行(見「執行驗證」)。其他樣板不送進沙盒,回報「尚未支援」major、交人工——原樣執行只會得到語法錯誤,會錯誤地指控程式有誤。改到 dbt 而執行驗證卻通過時,`enforce_dbt_unexecuted()` 補 major(通過的就是展開執行的那個 model、而且 MR 只改了它時不補) |
| 專案的 macro 與專案資訊 | 已接上(真實 GitLab 模式) | 依 MR 的 head commit 取回專案;取不回來一律交人工。mock 模式要在 fixture 目錄放專案才有(見「接進審查管線」),沒放時呼叫專案 macro 的 model 展開失敗 |
| macro 反查 | 已接上(真實 GitLab 模式) | MR 改到 macro、屬性檔或專案設定檔時反查受影響的 model,比較變更前後的規則命中,由 `enforce_dbt_impact()` 補成一條 finding |

**展開失敗一律補 major**(#16 review):展開失敗時規則層掃的是未展開的原文。以前只靠
「原文會讓 sqlglot 解析失敗 → `enforce_parse`」間接揭露,但 model 主體就是一句 macro
呼叫(`{{ purge_staging() }}`)時,原文解析得過、0 條規則命中,展開後卻是一條 DELETE
無 WHERE 的 blocker。拿不到 macro 目錄時這是常態。同一個檔案若也解析失敗,只留展開
失敗這一條。

**不做「標記只在註解/字串裡就不報」的豁免**:SQL 註解擋不住 Jinja 執行(dbt 本身的
已知陷阱),而 macro 的輸出可以帶換行結束行註解、帶 `*/` 結束區塊註解、帶引號結束字串
或引號識別字,之後就是任意 SQL。四種位置都實測過能變成 R001 blocker
(`test_macro_output_escapes_comments_and_strings`)。展開失敗 = 不知道輸出是什麼,
無法證明它跳不出去,所以不看標記的位置。

**樣板自己的 Jinja 語法錯誤補 blocker**:model、analysis、singular test 目錄的檔,展開失敗的
原因是這份樣板自己的 Jinja 語法錯誤時(區塊沒閉合、運算式寫錯、不認得的標籤或濾器、重複
定義的 block、model 檔裡的 `{% snapshot %}`),改補 blocker「dbt 樣板有 Jinja 語法錯誤,dbt
整個專案會編譯失敗」,寫出行號、不帶錯誤訊息:dbt 解析專案時一樣失敗,部署端整個載入失敗
(dbt-core 1.12 的行為)。下面這些不算,照舊是展開失敗的 major:

- 執行時的錯誤、呼叫不存在的 macro(dbt 到 compile 才失敗)、macro 檔的問題、展開器的限制
- model 檔裡的 `{% test %}`、`{% materialization %}`:dbt 解析得過、編譯出的 SQL 也不含區塊
  內容,但區塊裡的 SQL 會在別的地方執行,展開器照樣中止展開(丟掉的話那段 SQL 就逃過預掃)
- snapshot 目錄的檔:展開器把它當 model 展開,`{% snapshot %}` 區塊本身就會失敗,分不出是不是
  真的語法錯誤
- 沒有取回專案(不知道目錄設定)、或檔案不在專案裡

model 檔裡的 `{% docs %}` 區塊跟 dbt 一樣丟掉(只是說明文字,不會被執行),不算展開失敗。

資料庫名稱以環境變數提供,**固定使用假名** `SEGCRA_DBT_DATABASE=DBT_PLACEHOLDER`
(#14 review 同意):它只用來把 `ref()`/`source()` 展開成完整表名給規則層掃描,
不會連線;`toolbox/sqltools.py` 目前沒有任何規則看資料庫名,用假名不影響判斷。
展開後的 SQL 片段會出現在審查結果裡,所以不放正式資料庫名。假名必須固定不變,
golden set 的標準答案才不會跟著變;約定值寫在 `orchestrator/config.py` 的
`DBT_DATABASE_PLACEHOLDER`,改名時要同步更新 `config/models.yaml` 的註解與本文件
(有測試確保三處一致)。

**名稱正確性檢查**(#14 review):漏設或拼錯時,展開不會報錯,只會產出錯的表名,
報告看起來卻完全正常。所以 `dbt.enabled` 開啟時,資料庫名必須**完全等於**約定值:

- 載入設定時檢查,不符(含未設定、大小寫不同)就報錯,審查不會帶著錯的設定啟動
- 預掃展開前再檢查一次(呼叫端可能不經 `load_config()` 直接傳入設定),不符就不展開,
  以展開失敗處理(補 major、交人工)
- 兩處的錯誤訊息都不回顯實際的值(填進來的可能正是不該外流的正式資料庫名)

日後若改用正式資料庫名(例如要在持久化的測試資料庫上實際執行展開結果),只改環境
變數、仍不寫進進版控的檔案;約定值的檢查要改成另一種正確性驗證(例如確認資料庫
確實存在),不能直接拿掉。

`ref()`/`source()` 精確度提醒由 `enforce_dbt_notice()` 在後處理鏈上**確定性**補成
一條 info finding(#14 review):不靠模型轉述;info 不影響決策,但一定會出現在報告裡。
沒有取回專案時(mock 模式而 fixture 沒有放專案、專案外的檔案)沒有 macro 可用,呼叫到專案自訂 macro 的 model 會展開失敗(fail closed)。

呼叫端約定(接線時必須遵守):

1. 待審的 MR 內容一律使用 `render_model_isolated()` 與 `analyze_macro_impact_isolated()`
2. `ok=False` 或 `needs_human=True` 一律交人工;反查失敗時 `affected_models` 為空,但
   `all_models_possibly_affected=True`
3. 必須傳入 `base_files`(所有被修改檔案的變更前內容)與 `added_paths`(本次新增的檔案)
4. 檔案內容以字典傳入,不要傳由 MR 資料拼出來的路徑
5. 子行程只拿到 `isolation.CHILD_ENV_NAMES` 列的環境變數(token、密碼不給),參數與結果以 JSON
   傳遞;dataclass 要由呼叫端列在 `run_isolated(types=...)`

## 怎麼驗證它在動

確定性測試,不呼叫 LLM、不連資料庫;Windows、Linux 與全新 clone 皆通過,CI 在 Linux 上跑。

| 方法 | 內容 |
|---|---|
| 與 dbt 逐字對照 | 展開結果比 `dbt compile`;反查結果比 `dbt parse` 的依賴 |
| 隨機專案差異測試 | 固定種子產生的 dbt 專案,每個都讓 dbt 實際解析過(`tests/fixtures/dbt_manifest/random_projects.json`);`test_random_project_matches_dbt` 逐一改動每個 macro 檔,dbt 判定受影響的 model 必須全部判為確定受影響(不需安裝 dbt,CI 直接跑) |
| 攻擊與規避測試 | 沙箱逃逸(含兩個 CVE 手法)、讀檔、注入、覆寫內建、偽造標記、資訊洩漏、資源耗盡、各種隱藏 macro 呼叫的寫法 |
| 不誤報測試 | 常見正常寫法不可被判為不確定 |
| 隨機輸入測試 | 固定種子產生大量怪異樣板,驗證不丟例外、行號不越界、輸出有上限、結果可重現 |
| **突變測試** | `tests/tools/mutate.py`:把每道防線逐一改壞,確認測試會失敗。測試全過不代表測試有效,這一步驗證的是測試本身 |
| 第三方掃描 | bandit(產品程式碼)、pip-audit(依賴) |

標準答案平常不需要重新產生,只有對照專案變動或升級 dbt 時才執行(`--dbt` 要給絕對路徑):

```bash
python tests/dbt_reference/generate.py --dbt <dbt 執行檔> --target sqlserver
python tests/dbt_impact_reference/generate.py --dbt <dbt 執行檔>
python tests/dbt_impact_reference/random_projects.py --dbt <dbt 執行檔>
```

## 取回 dbt 專案(#15)

審查機要能展開呼叫自訂 macro 的 model、做 macro 反查,必須拿到整個專案的 models / macros。
以 GitLab `/repository/archive` 依 MR 的 commit 一次取回,分四個模組:

| 模組 | 做什麼 | 主要防線 |
|---|---|---|
| `toolbox/gitlab.py` 的 `download_archive()` | 下載 tar.gz | 只用唯讀的 `GITLAB_READ_TOKEN`(不退回、不可與 `GITLAB_TOKEN` 相同);只接受完整 commit 編號;本機以外必須 https;不讀代理設定;不跟隨轉址;不做傳輸層解壓;大小與時間上限;**不在模型可呼叫的工具清單內** |
| `orchestrator/archive.py` 的 `extract_archive()` | 解開成 {路徑: 內容};另可只列指定目錄的檔名(不解出) | 邊解壓邊計數(壓縮炸彈);**所有成員**檢查單一頂層目錄、絕對路徑、`..`、`.` 或空段落、重複(要收內容的目錄內另含大小寫與 Unicode 正規化),指定目錄的上層不能是連結或檔案(否則目錄看起來是空的);**要收內容的目錄內**不能有連結或特殊檔;**會解出的檔案**另外檢查控制字元、反斜線、冒號、Windows 保留名稱——不解出的成員(目錄外,或 `.md`、`.csv`、`.py` 等)不讓整包失敗;只收 `.sql` / `.yml` / `.yaml`;`filter="data"`;權限 700 的暫存目錄、讀完即刪 |
| `orchestrator/dbt_project.py` 的 `load_dbt_project()` | 讀 `dbt_project.yml` 的目錄設定(model / macro / analysis / test / seed / snapshot),取回這些目錄的內容、model / seed / snapshot 目錄的檔名清單,以及專案根目錄的 `packages.yml` / `dependencies.yml`(`root_files`,判斷有沒有用 dbt 套件);`extra_ref_names()` 從同一包算出 seed / Python model / snapshot 的名稱(看不懂就回 `None`) | 同一包讀設定與檔案;目錄設定當不可信內容檢查(`read_layout()` 與取回專案共用同一套檢查);記憶體快取(以 commit 為鍵、有筆數與總量上限、只收成功結果、進出都複製) |
| `orchestrator/dbt_mr_impact.py` 的 `analyze_mr_macro_impact()` | 把 MR(變更清單 + head / base commit)轉成 macro 反查的輸入並執行 | 路徑換成相對專案根目錄;新增檔以 head / base 兩個專案比對判斷(不依賴 GitLab 的旗標),改名與刪除的舊路徑一併列入;反查看得到 `dbt_project.yml` 的 hook;變更清單被截斷、路徑看不懂、取回失敗 → 全部 model 可能受影響;改到專案設定檔或兩邊目錄設定不同 → 全部 model 可能受影響;不在 dbt 目錄裡的檔案(CI 設定、一般的 SQL)不列入;seed / snapshot / analysis / test 目錄依專案的設定判斷(改名的目錄跟預設的 `seeds/` 等一樣處理,改到裡面的檔案交人工);snapshot 也交給反查(含 snapshot 目錄裡的屬性檔),呼叫到被改的 macro(直接或間接)、或看不懂時交人工;反查一律在子行程 |
| `toolbox/gitlab.py` 的 `read_file_at()` | 讀某個 commit 的單一檔案(取回整個專案之前,先讀 `dbt_project.yml` 判斷哪些檔案屬於 dbt) | 與 `download_archive()` 同一套請求程式:只用唯讀 token、不跟隨轉址、不讀代理設定、大小與時間上限;指定 commit,不讀分支;**不在模型可呼叫的工具清單內** |

任何一步失敗都是整包失敗(`ok=False`),**不會當成「專案沒有 macro」**。

**真實 GitLab 實測**(2026-10-01,測試用 GitLab、只含假資料的專案;project access token,
角色 Reporter、只勾 `read_api`):

| 項目 | 結果 |
|---|---|
| 依 commit 打包下載整個 repo | 成功;單一頂層目錄 `<專案>-<sha>-<sha>/` |
| 指定 `path=dbt_sub` | 成功;頂層目錄變成 `<專案>-<sha>-<sha>-dbt_sub/`,**底下保留 `dbt_sub/` 這一層** |
| `load_dbt_project()`,專案在 repo 根目錄 | 成功;只取回 models / macros 的 `.sql` / `.yml`(`README.md`、`seeds/*.csv` 排除) |
| `load_dbt_project()`,專案在 `dbt_sub/` | 成功;路徑換算成相對專案根目錄 |
| 不存在的 commit | HTTP 404,乾淨失敗並附處理提示 |
| 同一個 token 只勾 `read_repository`(先前實測) | 讀單檔 200,打包與列目錄 403 |

#20 review 修正後重測(2026-10-04,同一個測試專案新增一個 commit;token 條件同上,
另建新的一把):

| 項目 | 結果 |
|---|---|
| repo 裡有 `docs/aux.md`、`notes/con.txt`(review 實測會讓整包失敗的檔名) | 取回根目錄的專案**成功**;兩個檔案在 dbt 目錄外,不解出 |
| `models/props.yaml` | 有收進來 |
| seed、Python model、snapshot(`.sql` 區塊與 yml) | snapshot 的 `.sql` 與 yml 收內容;`.csv`、`.py` 只列檔名(清單含 `seeds/sample.csv`、`models/py_score.py`);`extra_ref_names()` 得到 `py_score`、`sample`、`snap_dim`、`snap_sample` |
| `load_dbt_project()`,專案在 `dbt_sub/` | 成功 |
| 不存在的 commit | HTTP 404,乾淨失敗 |

正式環境的條件(#15 review 回覆):正式的 dbt 專案**沒有用 dbt 套件**(共用邏輯都是自己寫的
macro);正式環境的主機**不連外網**,審查流程裡不能有任何執行時才從網路下載的步驟(包括
`dbt deps`);正式環境用 dbt-sqlserver,預設 schema 是 `dbo`。含 dbt 樣板的 MR 這一階段**不需要
自動放行**:接線完成就是終點,最後由人決定(dbt 的執行驗證另排,前提是測資生成在真實規模下
穩定、測試資料的持久化方式定案)。

已知限制:

- **dbt 套件的 macro 拿不到**:`packages.yml` 宣告的套件(例如 `dbt_utils`)由 `dbt deps`
  下載到 `dbt_packages/`,不在 repo 裡。呼叫套件 macro 的 model 仍會展開失敗(以展開失敗
  揭露,不會靜默放行)。正式專案沒有用套件(見上)
- 反查不展開 snapshot、不比較前後:snapshot 呼叫到被改的 macro(直接或間接)、或看不懂時交人工;沒有呼叫的不受影響
- `ref()` / `source()` 的專案資訊(#19)只讀 model 目錄的屬性檔;seed / snapshot 目錄的屬性檔
  (可能設 alias)與 snapshot 區塊的 config 沒有讀,所以接線時 seed / snapshot / Python model
  一律標成無法確定。`extra_ref_names()` 與屬性檔的解析都在有逾時的子行程裡做(見「接進審查管線」)
- 權限:唯讀 token 需要 `read_api`(仍然只能讀;見 README),`read_repository` 不夠(見上表)
- 解壓與讀 `dbt_project.yml` 在審查行程內執行(不在子行程),由各項大小上限約束記憶體

## 接進審查管線(#15)

`dbt.enabled` 開啟、MR 改到 dbt 的檔案、而且拿得到專案時才會動作。dbt 的檔案是 `dbt_project.yml` 設定的
model / macro / analysis / test / seed / snapshot 目錄裡的檔案,與專案根目錄的設定檔(`dbt_project.yml`、
`packages.yml`、`dependencies.yml`、`selectors.yml`);專案目錄(`dbt.project_dir`,預設 repo 根目錄)
裡的其他檔案(CI 設定、一般的 SQL)不算。取回整個專案之前,先讀 head commit 的 `dbt_project.yml`
判斷:只改到其他檔案的 MR 不下載專案。讀不到時退回「專案目錄裡的 `.sql` / `.yml` / `.yaml`」
(接下來取回專案也會失敗、交人工);head 沒有 `dbt_project.yml` 而 MR 改到這些檔案時算取回失敗。專案的來源:真實 GitLab 模式是打包下載;mock 模式是 fixture 目錄裡
放的專案(見下方「開啟前的條件」後的說明),沒有放就不適用。沒開 dbt 時行為與接線前相同;開了 dbt 而
不適用(mock 模式沒有放專案、MR 沒改到專案裡的這些檔案)時,只有最後一步 `enforce_dbt_unexecuted` 仍會檢查。

```
review_mr
 ├─ get_mr_diff            sha、base_sha / head_sha、變更清單、truncated
 ├─ prepare_dbt_context    先讀 head 的 dbt_project.yml 判斷哪些是 dbt 的檔案;依 head commit 取回專案;
 │                         整理專案資訊(子行程);
 │                         MR 改到 model 以外的專案檔 → macro 反查 + 取回 base commit 的專案
 ├─ prescan                專案裡的樣板:用 head 的完整內容 + 專案的 macro + 專案資訊展開
 │                         專案的 macro 檔:不當成 model 展開,規則跑在改到的內容上
 ├─ 注入掃描               另外掃取回的完整內容與展開後的 SQL
 ├─ find_spec              MR 自己對不到規格、而受影響的 model 都對到同一份 → 用那一份;
 │                         對到多份或只有部分對到 → 找到的都附上、標明對應哪個 model
 ├─ check_affected_models  受影響、但不在變更清單裡的 model:變更前後各展開一次,比較規則命中
 ├─ …模型審查…
 ├─ enforce_dbt_impact     影響範圍與檢查結果 → 一條 finding
 ├─ enforce_dbt_config_change 只改設定(config()、dbt_project.yml、屬性檔)→ 每個檔案一條(見 04 篇)
 ├─ run_spec_exec          樣板檔展開後交給它;展開不了記成待驗證
 └─ enforce_dbt_unexecuted 改到 dbt(含其他 model)而執行驗證卻通過 → 待驗證
```

| 模組 | 做什麼 |
|---|---|
| `orchestrator/dbt_context.py` | 取回專案、判斷變更檔在不在專案裡、專案資訊、macro 反查結果、base commit 的專案 |
| `orchestrator/dbt_affected.py` | 檢查受影響的 model、對應規格、整理成 finding |
| `orchestrator/dbt_render.py` 的 `macro_files` | 展開器直接吃取回的檔案(不落地),載入邏輯與順序和從磁碟讀相同 |

**取不回來就是取不回來。** token 未設、權限不足、GitLab 連不上、專案設定看不懂、屬性檔解析逾時:
專案裡被改到的 `.sql`(與其他確定是樣板的檔案)一律記成展開失敗 → major;macro 反查當成
「全部 model 可能受影響」→ major。不退回「沒有 macro」繼續展開。

**增量 model**:樣板(含它呼叫的 macro)有呼叫 `is_incremental()` 時,預掃再以增量模式(`is_incremental()` 為 True)
展開一次,兩次的規則命中合併:同一條規則在同一句只算一次,只在增量那次出現的命中標
`branch: "incremental"`,補報的說明會寫明它在增量分支裡。增量那次展開失敗照展開失敗處理(major);解析不了記成
「無法解析」(major)。兩份展開結果都進注入掃描。

**寫入語句沒有展開到。** 展開器跟 dbt 真正執行時總有可以分辨的差異,樣板可以拿來當條件,把寫入語句藏在
審查時不會進的分支。預掃對展開成功的樣板另外看原文:固定文字裡的寫入關鍵字插記號、用同一份專案資訊再展開
(需要時增量模式也一次),記號後面沒有緊接著那段固定文字就是沒展開到;寫在 Jinja 標記字串裡的,會被執行的位置(hook、`sql_header`、`run_query`)一律算,其他位置像一句寫入語句才算。
分支(`if` / `for`)裡的每一個輸出也插記號,哪一次展開都沒有產生過就記成無法確認(關鍵字用樣板組出來時靠這一點)。結果記在
`dbt_hidden_writes`,由 `enforce_dbt_hidden_writes` 補 major(判定細節與已知限制見 04 篇)。MR 改到的 macro 檔用
同樣的方法,從呼叫它的 model 展開來看(macro 反查的結果,最多 3 個)。

**展開用的內容。** 真實 GitLab 模式的 diff 只有新增的行。專案裡的檔案只要 head 的完整內容是樣板,
就用完整內容展開(改到的那幾行沒有樣板標記,不代表整個檔案沒有)。不是樣板的 SQL 檔維持原本的
來源(完整內容屬於 #22 的範圍)。專案裡有同名的 macro 時算展開失敗:dbt 會編譯失敗,擇一展開的
結果不可信。

**專案資訊。** `ref()` / `source()` 依取回的專案驗證(見「一、展開」第 4 點)。seed、snapshot、
Python model 只知道存在:snapshot 的 `target_schema` / `alias` 寫在區塊的 config 裡、seed 的
alias 寫在 seed 目錄的屬性檔裡,都沒有讀,所以一律標成無法確定(帶提醒),不用預設慣例當成確定的
表名。屬性檔是待審 repo 的內容,解析放在有逾時與記憶體上限的子行程裡。

**改到的 macro 檔本身。** MR 改到 macro 檔時,照展開時的方式(同樣的資料庫名、macro 目錄、專案資訊)把整包
macro 載入一次(隔離子行程),看改到的檔載入得了嗎:

- **Jinja 語法錯誤**(區塊沒閉合、運算式寫錯、多出來的 `else`、**不認得的標籤**):dbt 一樣解析不了,整個專案
  編譯失敗、部署端整個載入失敗 → **blocker**,寫出行號。dbt 的 Jinja 環境(dbt_common 的 `get_environment`)
  只多了 `do`、`loopcontrols` 與 `materialization`、`docs`、`test` 三個標籤,展開器全都有(另外認得 `snapshot`),
  所以展開器不認得的標籤 dbt 也不認得(例如打錯字的 `{% iff %}`、`{% data_test %}`)
- 不認得的濾器、重複定義的 block(dbt 解析得過,呼叫到那個 macro 時才失敗)、巢狀太深、解析得過但載入時失敗、
  檢查沒做完 → **major**「無法確認」
- dbt 加的五個濾器(`as_text`、`as_bool`、`as_native`、`as_number`、`is_list`,dbt_common 的 `TEXT_FILTERS`)
  展開器照 dbt 的行為提供:前四個原樣回傳,`is_list` 判斷是不是 list。用到它們的 macro 與 model 照常展開
- 只看改到的檔:專案裡本來就壞的檔不是這個 MR 造成的,用到它的 model 展開失敗時已經會報
- 只寫種類與行號,不帶 Jinja 的錯誤訊息(裡面有樣板內容)。載入失敗只記這一份分類(`segcra_macro_issues`);展開結果的 `macro_problems`(`路徑:原因(第 N 行)`)由分類產生(`macro_problem_text`),不另外記一份

**改到的 dbt 設定檔本身。** dbt 解析專案時一定失敗的寫法補 **blocker**「dbt 設定檔有 dbt 解析不了的寫法,
dbt 整個專案會解析失敗」(`enforce_dbt_project_broken`;dbt-core 1.12 的行為):

- `dbt_project.yml` 不是合法的 YAML:取回專案時就會失敗(`DbtProjectSyntaxError`,`DbtContext.broken`);MR 有
  改到它才補 blocker
- MR 刪掉或移走了 `dbt_project.yml`:head commit 讀不到它時,看 MR 的變更清單分得出是 MR 刪的(刪除,或改名成
  別的路徑),原因寫「MR 刪掉或移走了 dbt_project.yml」;其餘照舊寫「專案目錄設定錯誤,或唯讀 token 看不到這個
  專案」(GitLab 對沒有權限的專案也回「找不到」,這兩個分不出來)
- MR 改到的屬性檔(dbt 目錄裡的 .yml / .yaml):YAML 語法錯誤(寫出行號)、`models:` 有值但不是清單。屬性檔是
  待審 repo 的內容,在子行程裡解析(`dbt_project.yaml_file_problems`);沒檢查完補 major「無法確認」
- 其他結構上的問題不報:dbt 不一定失敗(例如描述不存在的 model 只有警告)
- 只看改到的檔:專案本來就壞的設定檔不是這個 MR 造成的;那時取不回專案,專案裡改到的檔已經記成展開失敗交人工

**受影響的 model(MR 改到 macro、屬性檔、專案設定檔時)。**

- 不放進預掃、也不放進模型的 prompt:它們不在 diff 裡,放進預掃會讓每個檢核點各補一條
  「模型未回應」,放進 prompt 會佔掉預算並多一個注入的入口
- 以變更前、變更後的專案各展開一次,**只回報變更後多出來的規則命中**。比較的是**每一句的規則命中數**
  有沒有增加(依語句在檔案裡的順序對應),不比語句的文字:macro 只把一個值從 1 改成 2,同一句原本就有
  的命中不能因為文字變了就當成新的。切句與逐句解析用 `sqltools.parsed_chunks`(跟預掃同一份):
  **某一句解析不了時只有那一句比不了**,留一個位置、後面的句子照樣對得齊——整份退回「只比個數」的話,
  改壞的那一句被搬到別的位置也看不出來。兩邊切出來的語句數量不同時,退回比較整個 model 同一條規則的
  命中數;文字層的規則與對不到語句的命中只比個數。原本就有的命中不重報(否則每個改到 macro 的 MR 都會被既有的寫法擋下)。
  命中寫出在展開後的第幾句
- **增量分支**:變更後的樣板有呼叫 `is_incremental()` 時,兩邊再以增量模式各展開一次、照同樣的
  方式比較。增量那次的 SQL 本來就包含非增量的部分,只補「增量那次多出來的」命中(以規則為單位、不寫第幾句)。
  變更後的增量展開失敗算這個 model 的錯誤(major);變更前的失敗算無法比較
- 整理成一條 finding(`enforce_dbt_impact`),嚴重度:

  | 嚴重度 | 條件 |
  |---|---|
  | major | 範圍不確定(反查標為不確定、全部 model 可能受影響);有 model 沒檢查到、沒查規格或取不到規格;變更後展開失敗或無法解析;多出 blocker 或 major 級的命中;無法與變更前比較而有命中 |
  | minor | 只多出 minor 級的命中 |
  | info | 有受影響的 model 或沒人呼叫的 macro,檢查不出問題(清單給人看) |

  由前後比較推論出來的結果最多給 major,不給 blocker:比較本身可能出錯(語句對不上、展開方式不同),
  不拿它直接擋下 MR,交人工確認。多出的命中、展開失敗、沒有檢查、沒查規格的清單不截斷

- 上限:每個 MR 最多檢查 50 個受影響的 model、整段最多 120 秒、規格最多查 20 個。超過的列為
  「沒有檢查」或「沒有查規格」→ major。剩下的時間傳進每一次展開(逾時取 30 秒與剩下時間的較小者),
  展開被剩下的時間截斷時記成沒有檢查(不是展開失敗);查規格(真實 GitLab 模式會發請求)放在背景
  執行緒裡、只等剩下的時間。反查判定全部 model 可能受影響時不逐一展開。時間上限與機器負載有關,同一個
  MR 在忙碌時可能多出「沒有檢查」的項目;方向是保守的(major)
- 規格:每個受影響的 model 依所在的 project 資料夾對應規格並列在 finding 裡。**取不到**規格(唯讀 token 沒設、沒釘住 commit、
  規格檔太大、取檔失敗,或查的過程出錯)不是「沒有對應到規格」:另外列成「取不到規格」,寫出是哪一種設定、
  註明這是驗證環境的問題、不需要補規格,升到 major;給審查模型的規格段也分開寫。原因代碼與
  `spec_exec.find_spec` 的 `unavailable` 相同,說法引用 `gitlab.UNAVAILABLE_TEXT`(代碼與說法只有那一份,代碼一覽見 10 篇)。MR 自己對不到規格(只改了 macro)、
  而受影響的 model **全部檢查過、全部對到同一份**時,用那一份給模型審查
- 對到多份規格、或只有部分對到時(`dbt_affected.specs_by_priority`、
  `pipeline._affected_spec_section`):找到的規格**都附上**,每份標明對應哪些 model,並寫明
  「逐一核對變更讓哪個 model 與它自己的規格不符,不要拿 A 的規格要求 B」;沒對到、沒查、沒檢查到的
  model 也列出來。共用的註冊表 macro 常被好幾個 model 用到,這是最常見的情況
  - 預算(`budget.spec`)不夠時的順序:規格代號或 model 名稱出現在這次的 diff 裡(含上下文;註冊表
    常以規格代號當鍵)→ 直接呼叫被改 macro 的 → 照路徑。放不下的不截斷,列為「超出預算、沒有附上」;
    第一份就放不下時截斷著放,至少給一份。排序只決定先放哪份,不影響判斷
  - 引用白名單(`validate_citations`)接受附上的每一個代號;指名了沒附上的代號照舊剔除
  - 執行驗證:對到兩份以上時每份各自驗(05 篇「對到好幾份規格」)。只有部分對到、剩一份時,沒有一份
    能代表整個 MR:交給它的檔案**全部是 dbt 樣板**時傳那一份——樣板不會被執行,它會照實回報「dbt model
    沒有展開」(待驗證),而不是說成「無規格可驗」;其他情況不傳,避免拿某個 model 的規格去驗不相干的 SQL

**dbt 的變更不會被當成「執行驗證通過」。** dbt 樣板不送沙盒,所以這種 MR 的執行驗證應該是
「尚未支援」。但 `run_spec_exec` 是看檔案內容有沒有樣板標記來決定的,真實 GitLab 模式下只改了
macro 或 model 裡幾行純 SQL 時,片段沒有標記,會被當成一般 SQL 拿去執行。兩層處理:

1. 交給 `run_spec_exec` 的 MR 副本裡,專案的樣板檔帶上 head 的完整內容 → 既有邏輯如實回報
   「尚未支援」,也不會白花一次測資生成
2. `enforce_dbt_unexecuted`:MR 改到 dbt 的東西(樣板、macro、屬性檔、專案設定檔、或專案取不回來),
   而執行驗證的結果是通過 → 補一條待驗證(帶 stage「執行驗證」;被執行的是同一個 MR 裡別的內容)。
   這一層在 mock 模式也生效:沒有取回專案時,改看手上的內容有沒有樣板標記(樣板檔與純 SQL 檔混在
   同一個 MR、通過的是純 SQL 檔)。沒開 dbt 時不介入。
   執行驗證跑的是展開後送進沙盒的那個 model(見下方「執行驗證」)時:MR 改到的**其他 model**(model
   目錄裡的 `.sql`,不管有沒有樣板標記)一律算沒有執行,補待驗證「[執行驗證] 改到的其他 model 沒有
   執行」,內文分開寫「由測資代替的上游」與「其他 model」——執行驗證只跑一個 model,上游由測資代替、
   其他 model 根本沒跑。MR 改到 dbt 的只有它(沒改其他 model、macro、屬性檔、設定檔)時,通過的就是
   這個 model 本身,不補

### 執行驗證

執行驗證要跑的檔案(MR 裡最後一個有內容的檔案)是取回的 dbt 專案裡的 model 時,先另外展開一次
(`dbt_exec.render_for_exec`,一樣走 `render_model_isolated()`),再把展開後的 SQL 交給執行驗證。
沙盒每次建一個新的資料庫,依規格「資料表定義」建表,所以展開時:

| 寫法 | 展開成 |
|---|---|
| `source()` | sources.yml 有宣告、表名確定(identifier 沒宣告就是 table 名,不是樣板值),而且規格「資料表定義」有同名的表(不分大小寫)→ 規格裡的表,一律兩段式(`[dbo].[txn]`、`[stage].[txn]`;規格沒寫 schema 的是 dbo):單段的 `[txn]` 會被同名的 CTE 蓋掉。不看來源的 schema:沙盒只有規格建的表 |
| `ref()` | **由測資代替上游 model**:被引用的 model 表名確定(alias 算過之後;不看自訂 schema,沙盒只有規格建的表),而且規格「資料表定義」有同名的表(不分大小寫)→ 規格裡的寫法;規格沒有時,上游是 SQL model 或 snapshot 的由 `upstream_tables` 推出結構補進規格(見「上游 model 與 snapshot 的表結構沿 `ref()` 推出」)。上游 model 自己的邏輯不在這次執行,執行通過時補一條 info「執行驗證時上游 model 由測資代替」列出是哪些 model(紀錄在 `_dbt_exec.stand_ins`)。seed、其他套件的 model、表名是樣板值或專案層級無法確定、設定無法確定的 snapshot 時不對 |
| `{{ this }}` | 不支援(有定義,用到就失敗) |
| 表名物件的 `database` / `schema` | 取用就失敗(沙盒的值跟正式環境不同) |

下列情況不展開,執行驗證照舊回「尚未支援」major,另外補一條 info「dbt model 沒有送進沙盒執行」
寫出原因:上面任一項不成立、規格裡同名的表不只一張、兩個不同的 `source()` / `ref()` 對到同一張表、呼叫了
`is_incremental()`(增量那段要先放一份上一次執行後的目標表,還沒做)、寫到 `run_started_at`(含它呼叫的
macro;審查不知道排程時間跟資料日期的關係,見上方已知限制)、專案有同名的 macro、展開後
仍有樣板標記、MR 沒有自己的規格而借來的受影響 model 規格不是這個 model 的、資料庫名稱不是約定的假名。
不猜表名:猜錯的話執行失敗或結果不符,會被說成程式的問題。

要跑的檔案不是 model(純 SQL、macro 檔、seed 等)、不是樣板、沒有取回專案或沒有規格時,照舊交給
執行驗證,行為不變。紀錄寫在報告的 `_dbt_exec`(`{file, ok, reason, stand_ins}`;不適用時是 null)。

檢查受影響的 model 時若發生非預期的錯誤,審查不中斷:結果收斂成「全部 model 可能受影響」→ major,
只留錯誤的類型、不回顯內容。

**開啟 `dbt.enabled` 之前的條件**(#14 review 列的四項)與目前的狀態:

| 條件 | 狀態 |
|---|---|
| `relation_notice` 改成確定性揭露 | 完成(#14):`enforce_dbt_notice` |
| macro 目錄的取檔方式決定並實作 | 完成:依 commit 打包下載(#20),接進管線(本節) |
| 進入點有 `if __name__ == "__main__":` 保護 | `demo.py`、`scripts/webhook_server.py`、`tools/prescan.py`、`eval/run_eval.py` 都有;`tests/test_entrypoint_guard.py` 另外自動找出 `scripts/`、`tools/`、`eval/` 底下用到管線的腳本,檢查最外層不直接執行。進入點在模組最外層開始審查的話,import 它(測試、其他腳本)就會跑一次審查。子行程以 subprocess 啟動,不會重新匯入進入點 |
| 資料庫假名確定並寫進文件,設錯要擋下 | 完成(#16):固定為 `DBT_PLACEHOLDER`,載入設定與展開前各檢查一次 |

開啟與回復的步驟、以及不接 GitLab 就能跑的範例,見 README「開啟 dbt 接線」與 `examples/dbt_wiring/`。
mock 模式下,fixture 目錄若放了 MR 那個 commit 的專案(`<FIXTURES_DIR>/dbt_archives/<commit 編號>/`),
接線會從那裡取得專案——打包成 GitLab 的形狀後交給同一個 `load_dbt_project`,解壓與檢查走同一條路;
沒有放就不適用。預設的 `fixtures/` 沒有放,行為不變;golden set 只有 `mr_413`、`mr_862` 放了(哪些 case 會取回專案由 `tests/test_dbt_wiring_example.py` 鎖住)。

**真實 GitLab 實測**(2026-10-12,測試用 GitLab、只含假資料的專案)。只讀取:不呼叫模型、不寫回
GitLab;執行的是 `review_mr` 在呼叫模型之前的部分(取 MR → 取回專案 → 預掃 → 反查 → 檢查受影響的
model)與確定性補報。讀 MR 與打包下載各用一把 project access token,都是角色 Reporter、只勾
`read_api`。測試專案的 dbt 專案在 repo 根目錄,有 1 個 macro、3 個 model(含 1 個 Python model)、
1 個 seed、2 個 snapshot;三個 MR 各改一個檔案,目標分支相同。

| 情況 | 結果 |
|---|---|
| MR 改 model(diff 只有一行純 SQL、沒有樣板標記) | 下載 1 次(head)。送去跑規則的是**用完整內容與專案的 macro 展開後**的整句 SQL,不是 diff 的那一行;`ref()` 依專案資訊展開;不反查、沒有補報;交給執行驗證的內容帶上完整檔案 |
| MR 改 macro(讓呼叫它的 model 多出 `NOT IN` 子查詢) | 下載 2 次(head、base)。macro 檔不當成 model 展開;反查到 1 個確定受影響的 model;變更前後各展開一次,多出 `R003 major`;補一條 major,列出該 model、沒有對應到規格、以及專案有 snapshot 未分析 |
| MR 改 `dbt_project.yml` | 下載 2 次。反查判定全部 model 可能受影響;不逐一展開;補 major |
| 沒有設定 `GITLAB_READ_TOKEN` | 取回失敗;被改到的 macro 檔記成展開失敗;反查當成全部 model 可能受影響;兩條 major |
| `GITLAB_READ_TOKEN` 與 `GITLAB_TOKEN` 是同一把 | 拒絕下載(不退回用另一把);三個 MR 都交人工 |

以上是依 review 修正**之前**的版本(2026-10-12)。

**修正後重跑**(2026-10-17,同一個測試專案,另加兩個 MR;同樣只讀取)。每次都先讀 head 的
`dbt_project.yml` 一次,再決定要不要下載。

| 情況 | 讀設定檔 / 下載 | 結果 |
|---|---|---|
| MR 改 model | 1 / 1(head) | 與修正前相同:展開後的整句 SQL 送去跑規則,沒有補報 |
| MR 改 macro | 1 / 2(head、base) | 多出 `R003 major`,補報寫出「展開後第 1 句」;**不再**因為專案有 snapshot 就標不確定 |
| MR 改 `dbt_project.yml` | 1 / 2 | 與修正前相同:全部 model 可能受影響,補 major |
| MR 只改 `README.md` | 1 / 0 | 不下載、不算改到 dbt;沒有 dbt 相關的補報 |
| dbt 專案在子目錄(`dbt.project_dir: dbt_sub`),MR 改其中的 model | 1(`dbt_sub/dbt_project.yml`)/ 1(只下載 `dbt_sub`) | 取回成功,展開後的 SQL 送去跑規則 |
| `GITLAB_READ_TOKEN` 與 `GITLAB_TOKEN` 是同一把 | 1 / 1(拒絕) | 取回失敗,兩條 major;變更檔也不取回完整內容 |
| 沒有設定 `GITLAB_READ_TOKEN` | 1 / 1(拒絕) | 同上 |

重跑用的是接線那一版:只改 `README.md`、只改 `dbt_project.yml` 時,預掃把它當成 SQL 解析失敗而補一條
major。加上非 SQL 檔的處理之後,改由非 SQL 檔的分類與設定比對處理,不再補解析失敗的 major。

另外確認:三個 MR 的 `base_sha` 都是目標分支的最新 commit;seed、snapshot、Python model 都列在
`ref()` 找得到的名稱裡,並標成表名無法確定;專案資訊在子行程裡整理,正常完成;錯誤訊息不含 token
或網址。實測沒有涵蓋:呼叫模型之後的步驟(模型審查、執行驗證、寫回 GitLab)、超過上限的大量受影響 model。

**已知限制**

- mock 模式而 fixture 沒有放專案時(預設的 `fixtures/`、golden set 裡沒有放專案的 case):macro 檔仍會被當成 model 展開
  (接線前的行為)。要在 mock 模式看到接線的效果,得照 `examples/dbt_wiring/` 的方式放專案
- 注入掃描涵蓋 MR、取回的完整內容與預掃展開後的 SQL(會以規則命中的語句、解析錯誤的片段進 prompt);
  受影響 model 的展開結果不進 prompt(只有路徑、規則代號、語句序號),不另外掃。取回的完整內容與展開後的
  SQL 合計最多掃 500 萬字元(`MAX_EXTRA_SCAN_CHARS`,放得下一份展開結果的上限):展開可以把短樣板放大成
  幾百萬字元,掃描是線性時間,這個上限讓掃描時間有界。超過的部分不掃,補 major「部分內容超過注入掃描的上限,沒有掃描」交人工
  跟 MR 檔案本身的完整內容逐字相同(同一個路徑)的不重複掃,也不算進這個上限
- 審查途中 MR 被推了新 commit 偵測不到:取回的是 `sha` 那一版,審查結果也寫在那一版上;新的
  commit 沒有 commit status,要等它自己的審查
- 被刪除的 model 檔沿用接線前的行為(拿到的是被刪掉的內容,展開失敗 → major)
- 前後比較看的是每一句的規則命中數;命中數沒變、但邏輯變了的情況(例如同一句改刪另一張表),
  靠人工與之後的執行驗證
- 每個要展開的檔案開一次子行程;受影響的 model 每個開兩次
- 改到 seed / snapshot / analysis / test 目錄裡的檔案(含 seed 的 `.csv` 資料檔)時,反查不分析它們的影響,一律標不確定(major,交人工)。seed 的資料會被 model 以 `ref()` 讀到,不能說沒有影響;analysis / test 不影響 model,但沿用反查原本對這些目錄的保守處理,沒有放寬

### 命中的行號

規則層掃的是展開後的 SQL,程式補的 finding(`enforce_rules`、`enforce_hints`)要寫原始檔的行號,行內留言才落得到正確的位置。做法(`pipeline._attach_rendered_lines`):

1. 預掃展開時,把展開後的 SQL 與對應表記在 `line_maps`(`{(路徑, 分支): (展開後的 SQL, 對應表, 原始內容)}`)。**不放進預掃結果**:預掃結果整份會進 prompt。增量分支(`branch: "incremental"`)的命中用增量那次的展開結果。
2. 組好 prompt 之後,用預掃同一個 sqlglot 方言把展開後的 SQL 切成語句,找到命中那句的起始行。
3. 用對應表換回原始檔的行。以下全部成立才寫,否則維持 0、不猜:

| 條件 | 擋掉的情況 |
|---|---|
| 對應表是哨兵法(逐行精確) | 近似對齊(difflib)的非對齊區段是猜的位置 |
| 拿去展開的是檔案的完整內容(fixture 的 `full_content`,或取回的專案內容) | 只有 diff 片段時,行號是片段裡的行號 |
| 語句的第一個 token 前面在同一行只有空白 | 空白控制(`{%- -%}`)把兩個原始行接成一個展開後的行,第二句會指到第一句那一行;語句前面同一行有註解也不寫 |
| 原始那一行在第一個 Jinja 標記之前有固定文字,而且展開後那一行(去掉縮排)以它開頭 | macro 或表達式產生的語句(例如 `{{ purge() }}` 展開成 DELETE):原始檔沒有那句 |
| 展開後的 SQL 不超過 `MAX_LINE_SOURCE_CHARS`(20 萬字元) | 太大不切 |

對不回行號時,補的 finding 在說明裡寫「dbt 樣板展開後的第 n 句」:同一條規則在一個檔案命中好幾次時分得出是哪一句。只寫數字,不回顯語句。模型的 finding 只靠數量對應、不知道剩下的是哪幾句時,行號與第幾句都不寫。

這一步出錯時記一條「審查未完整」(交人工),行號維持 0,審查照常產出。lint 跑的是原始文字(lint 管的是開發者寫的程式,本來就不對展開後的 SQL 做),行號本來就是原始檔的,不需要對回。

## 後續

- 執行驗證:引用 `source()` 與 `ref()` 的 model 已經會展開後送進沙盒(見「執行驗證」;`ref()` 的上游
  model 由測資代替)。下面這些情況記成待驗證(帶 stage「執行驗證」,交人工):展開不了(規格沒有
  同名的表、表名無法確定、兩個引用對到同一張表…)、MR 也改了上游或其他 model、有上游由測資代替時
  案例不符(規格的條件可能在上游做,仲裁看不到上游,判 `sql` 也不採用)。上游的表結構已經會沿 `ref()`
  推出(見「上游 model 與 snapshot 的表結構沿 `ref()` 推出」)。要補的方向:上游 model 連同它的邏輯
  依相依順序在沙盒真的跑,以及增量 model(一般模式與增量模式各驗一次)。
- 真實 GitLab 模式下,dbt 專案以外的 SQL 檔(與專案裡不是樣板的 SQL 檔)仍只有 diff 新增的行,
  完整內容由 #22 以 Files API 依 head sha 取得
- 不分析第三方套件內的 macro;目錄由呼叫端指定
- 待確認:規格檔名慣例(目前只去除 `mrt_` 前綴);earlyjob model 應歸屬主規則的規格,
  確認前會交人工
