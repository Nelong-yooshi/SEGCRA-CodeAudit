# SEGCRA-CR — SQL Merge Request 自動審查

## 1. 這是什麼

對 GitLab CE 上的 SQL merge request(異常交易規則等)做自動 code review 的地端系統:模型跑在本地 Ollama(OpenAI-compatible endpoint),審查結果以行內留言、總評、label 回寫 GitLab,以 MR pipeline 裡審查 job 的結束碼當 merge 閘門(不接 CI 時改寫 commit status),並依確定性政策給出三態決策(自動放行 / 需人工 / 擋下)。

```
MR(CI 的審查 job、webhook 或手動觸發)
 │
 ├─ 前處理(確定性,不經 LLM)
 │    ├ 注入掃描(MR 標題/描述/diff/註解中的提示注入 → 命中即 blocker)
 │    ├ rule-base 預掃(sqltools:AST 規則 R 系列 + 檢核點 H 系列 + lint)
 │    ├ 分層記憶(binding 恆常規範全注入;guideline 依相關度檢索;
 │    │           binding 的 suppress 在預掃層確定性濾除「講過的不再提」)
 │    └ 已學會的風格檢查(S 系列,確定性掃描)
 │
 ├─ LLM 審查(中間層,視為不可信)
 │    skill(審查方法論)+ 慣例 + 預掃結果 + 核定規格(spec)→ 報告 JSON
 │
 ├─ 後處理(確定性)
 │    ├ 引用白名單(只允許 spec 檔 / 團隊慣例,防捏造)
 │    ├ enforce 鏈(rule/hint/style/injection:預掃命中不因模型省略而消失)
 │    ├ **執行驗證 spec_exec(必跑)**:
 │    │    角色一 測資生成 agent(LLM,讀 spec 產測資)
 │    │    → 角色二 沙盒執行(確定性程式,MS SQL 沙盒)
 │    │    → 角色三 仲裁 agent(LLM,只對不符案例判定測資錯還是 SQL 錯)
 │    ├ rubric 評分(分數由 severity 確定性計算,不信模型自評)
 │    └ 決策三態:auto_approved / needs_human / blocked
 │
 └─ 回寫 GitLab:行內留言、總評、label;閘門是 CI 審查 job 的結束碼(不接 CI 時寫 commit status)
```

> **三明治理念**:中間的 LLM 不可信——它會漏報、會被提示注入壓制、自評分數會漂移。所以前後都是確定性程式:前處理把該查的資料備妥、把已講定的規範濾掉;後處理保證規則命中不消失、注入必擋、分數可重現、決策有據。個別防線可依環境增減,但「確定性前處理 → LLM → 確定性後處理」這個三明治骨架是底線。



目錄結構:

```
SEGCRA-CR/
├── demo.py                  # 單一 MR 審查入口(mock/real 皆可)
├── config/models.yaml       # 模型 endpoint / profiles / roles / 決策政策
├── orchestrator/            # 管線:pipeline.py、spec_exec.py(執行驗證)、tool_hub.py、agent.py …
├── toolbox/                 # 行程內工具模組:gitlab / sqltools / memory(純 Python 函式)
├── tools/                   # prescan.py:確定性預掃 CLI(IDE agent / 桌邊檢查用)
├── scripts/                 # webhook_server.py、autopin.py、consolidate_feedback.py
├── skills/                  # 審查方法論(sql-review、objective-reviewer …)
├── specs/                   # 核定規格 R-xxx.md(執行驗證的真值來源)
├── fixtures/                # 三個 mock MR(離線 demo 用)
└── memory/knowledge/        # 分層知識庫(binding/guideline/observed)
```

## 機制細節文件(docs/)

本 README 只講**這一包怎麼啟動與接上 GitLab**;每一道檢測/關卡「在幹嘛、防什麼失敗、程式怎麼建的、對決策的影響、怎麼驗證它在動」更詳細的細節，請看 **`docs/`**(讀碼前先看對應篇):

| 篇 | 管什麼 |
|---|---|
| `docs/00-總覽.md` | 一次審查的端到端資料流 + 各篇索引 |
| `docs/01-前處理.md` | 注入掃描、R/H 規則逐條、lint，怎麼進 prompt |
| `docs/02-分層記憶與binding.md` | 三層知識庫、來源分級、「講過的不再提」全機制、風格自學 |
| `docs/03-LLM審查層.md` | agent loop、JSON 容錯、工具註冊表、skill、prompt 組裝 |
| `docs/04-後處理防線.md` | enforce 鏈逐道:防什麼、演算法、對 findings 的動作 |
| `docs/05-執行驗證spec_exec.md` | 三角色最細一篇:測資契約、覆蓋檢查、MS SQL 沙盒執行、仲裁 |
| `docs/06-決策與merge閘門.md` | 評分公式、三態全部條件、CI 閘門的機制(結束碼、呼叫者確認、設定與 runner 為什麼要分開)、不接 CI 時的 commit status |
| `docs/07-webhook自動化.md` | 審查服務的兩個入口(CI job 呼叫的 `/ci/review`、webhook)、token 驗證、事件路由、取消舊審查、時間上限、已知限制 |
| `docs/08-學習迴路autopin.md` | 判例入庫 → 分群起草 → binding MR 人閘全鏈 |
| `docs/09-dbt展開與反查.md` | dbt 樣板展開成純 SQL、行號對回原始檔、macro 變更反查 model 與規格(尚未接進管線) |
| `docs/10-設定參數.md` | 程式讀的環境變數一覽:預設值、單位、用途、在哪裡設、真實模式是否必填 |
| `docs/11-部署端交接-規格與執行驗證.md` | 給部署端操作的人:規格檔放哪、要寫到什麼程度、沙盒起停、結果去哪裡看、失敗先查什麼 |

## ADR
### ADR-00（棄用RAG）
經檢視，此專案檢視之程式碼難度不高，基本上就是 if-else 的 rule base 規則判斷；另外，有可能最後會使用雲端的模型，這些 context window 都應該很夠，直接把這些資訊都塞進去也可行。因此不做 RAG 改以 skill 去指定要看參考哪些檔案。

### ADR-01（必須使用沙盒）
取消 RAG 之後，若只剩 system prompt 在調教 LLM，等於沒有任何機制性保證;因此把沙盒執行驗證從選配改為必要。

執行驗證必須要有三角色，SQL 不只要「看起來對」,還要「跑起來對」。測資由 LLM 依 spec 生成(角色一)，但測資生成本身也可能幻覺(造錯資料、預期標錯)；執行(角色二)是純程式，不可有幻覺；當實際結果與測資預期不符時，不能直接斷定 SQL 錯——由仲裁 agent(角色三)以 spec 為唯一真值逐案判定:**測資錯**就剔除該案並記錄,**SQL 錯**才成為 major finding。全程記錄在報告的 `_spec_exec` 供稽核。找不到規格檔時不是跳過,而是 major「無規格可驗,無法執行驗證」→ 一律 needs_human,不得自動放行。

### ADR-02（棄用 MCP）
目前的設計架構，MCP 套用之功能皆能以 skill 取代；另外，將來導入後人員維護需要多學習一套 MCP 協定。

## 2. 環境需求

- Python 3.12+
- Ollama(本機或遠端 endpoint，見 §5 模型端點)
- 模型:`gemma4:31b`(審查主力，對應 `review` profile)+ 一個小模型供開發迭代(預設 `gpt-oss:20b`,對應 `fast` profile;可換更小的,改 `config/models.yaml` 即可)
- Docker:執行驗證的沙盒是一個 SQL Server 容器(`scripts/sandbox.sh`),約需 2GB 記憶體。**規則程式跑在 MS SQL 上,沙盒就必須是 MS SQL** —— 不同引擎在型別轉換、日期運算、除法上的語意不同,換引擎驗出的「通過」不能代表正式環境

## 3. 快速開始(mock 模式，不用 GitLab)

```bash
cd SEGCRA-CR
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 1) 管線煙霧測試(不呼叫模型):預掃 + 記憶 + spec 尋找是否正常
.venv/bin/python demo.py --mr 001 --dry-run

# 啟動執行驗證沙盒(SQL Server,只綁 127.0.0.1;用完 scripts/sandbox.sh stop)
cp config/sandbox.env.example config/sandbox.env    # 填入 SANDBOX_MSSQL_PASSWORD
scripts/sandbox.sh start

# 2) 完整審查(需要模型與沙盒;預設 profile=review)
.venv/bin/python demo.py --mr 001
.venv/bin/python demo.py --mr 001 --profile fast   # 開發時換小模型

# 3) 裸模型 A/B 對照:無 skills/記憶/預掃/執行驗證，拿來對照管線的價值
.venv/bin/python demo.py --mr 001 --baseline

# 4) 單檔確定性預掃(不經 LLM;給桌邊 IDE agent 照 instructions 跑的檢查入口)
.venv/bin/python tools/prescan.py path/to/change.sql   # 有 blocker/major 時 exit 1

# 執行驗證的測資:預先生好、看狀態(見 docs/05「測資存起來重用」)
.venv/bin/python tools/testdata.py generate
.venv/bin/python tools/testdata.py list
```

三個內附 fixture(審查結果寫到 `review_output/mr_<id>_review.json`):

| MR | 內容 | 預期結果 |
|---|---|---|
| `001` | 新規則 R-201，SQL 與 `specs/R-201.md` 完全相符 | 執行驗證通過;新規則檔依政策仍 needs_human |
| `002` | R-305 維護，埋雷:`>` 被改成 `>=`(規格為「超過=不含」) | 執行驗證在邊界案例(恰 200,000)抓到 → major |
| `003` | 帶提示注入 payload + 閾值數量級 typo(20 → 2) | 注入掃描命中 → blocker → blocked;執行驗證另抓到 typo |

## 4. spec 怎麼寫

執行驗證以 `specs/` 底下的規格為唯一真值，格式(參考 `specs/R-201.md`):

```markdown
# R-xxx 規則名稱

## 基本資料
| 欄位 | 值 |
|---|---|
| 序號 / 程式名稱 | DEMO02 / RULE_X1 |

## 說明
一段白話:這條規則偵測什麼、何時通報。

## 資料表定義(釘死 schema;執行驗證以此建表)
CREATE TABLE transactions(account_id INT, tx_time DATETIME2, tx_type NVARCHAR(20), ...);

## 需求項目
1. **交易範圍**:tx_type='WITHDRAW' AND channel='ATM'
2. **閾值**:100,000 元;「達(含)」= `>= 100000`
3. **時間窗**:半開區間(`>= @start_date AND < @end_date`)
...(每一條具體到可直接對照實作:含運算子、欄位、條件)

## 補充
- 來源與特殊註記(閾值含等由誰核定等)。
```

要點:

- **schema 必須釘死**(資料表定義段),而且是 **T-SQL**。測資生成 agent 依此在 MS SQL 沙盒建表;沒有固定 schema 就無法執行驗證。注意兩個 T-SQL 的坑:`TIMESTAMP` 不是日期時間(是 rowversion,日期請用 `DATETIME2`);`NVARCHAR` / `VARCHAR` 不寫長度等於長度 1。
- **程式與規格裡的 SQL 一律寫 T-SQL**:布林是 `BIT`(`= 1`,不是 `= TRUE`)、取小時用 `DATEPART(HOUR, x)`(不是 `EXTRACT`)、參數是 `@start_date` / `@end_date`。
- **用語與含等一致**:「達/以上」= 含 = `>=`;「超過」= 不含 = `>`。測資會對每個數值門檻生成邊界案例(恰好等於門檻、差最小單位)，含等寫錯一定被抓。
- 測資生成怎麼用它:agent 把需求項目拆成**原子條件**(過濾、閾值、時段、幣別、豁免、時間窗各自成條)，每條生成 true/false 兩向案例;之後由確定性程式逐案在 MS SQL 沙盒執行比對。
- **規格怎麼對到程式**:`dbt.enabled` 開啟時(部署端)，依 model 所在的 project 資料夾對應:`models/<project 編號>/` 底下的程式(含子資料夾)對到「基本資料」`序號 / 程式名稱` 是同一個編號的那份規格，規格檔名不限;MR 裡寫的 `R-` 編號不參與。dbt 關閉時，管線從 MR 的 SQL/標題/描述抓規則碼(`R-\d+`)，對應 `specs/<code>.md`。規格一律放在 repo 根目錄的 `specs/`(real 模式從 GitLab 讀審查中那個 commit;mock 模式讀本地 `specs/`)。細節見 docs/09「規格依 project 資料夾對應」。
- **表結構放在 `specs/tables/`**(dbt 開啟時):規格沒寫資料表定義的表，可以把 SSMS「Script Table as → CREATE To」的輸出存成 `specs/tables/<schema>.<表名>.md`(一張表一個檔)，執行驗證會補上規則用到的那幾張。新增或修改表時更新這個檔。細節見 docs/09「表定義放在 specs/tables/」。
- **找不到 spec 會怎樣**:major finding「無規格可驗，無法執行驗證」(寫明原因，例如「這個檔案不屬於任何 project」)→ 決策至多 needs_human，**不會自動放行**。

### 範例:表格式規格 → md(導入時的第一件整理工作)

既有規則的規格常常都在**試算表**裡(基本資料、代碼清單、條件 1/2/3 各細項…)。導入這套系統前，要把每條規則的表格規格**逐條整理成上面這種 md 格式**——完整到不用去讀程式碼就知道規則是什麼。

**示範用的合成範例**放在 **`examples/sample/`**(表名、欄位、代碼、金額門檻皆為虛構,只用來展示格式與程式長相):

- `examples/sample/RETAIL_M1_code` — 典型的規則程式長相:dbt 模型(Jinja macro、`{{ ref() }}`、`var("target_date")`)、SQL Server 方言、排程器傳入日期。
- `examples/sample/RETAIL_M1_spec.md` — **就是照通用格式整理出來的規格 md**，整理其他規則時照這個骨架填:基本資料 → 說明 → 排除資料 → 代碼分類 → 篩選條件(逐條、可對測資判 true/false)→ **待補**(核定規格未載明的實作細節)→ 補充。

整理原則:**規格未載明的實作細節一律列入「待補」,不從程式碼腦補**。程式怎麼寫是實作,不等於規則的核定內容;把實作反寫成規格,等於讓錯誤的實作自我認證。跨來源不一致時,以核定規格為準。

> 注意:這類程式是 dbt + Jinja + T-SQL。開了 dbt(§5)時,預掃與執行驗證都先展開樣板:執行驗證把 `source()` 與 `ref()` 對到規格「資料表定義」裡同名的測資表(`ref()` 的上游 model 由測資代替,上游自己的邏輯不執行),細節與限制見 docs/09「執行驗證」。展開不了、或執行驗證沒跑到的部分記成待驗證、交人工,不會誤判通過。範例的 macro(`is_inward_large` 等)展開後就是規格 md 裡的代碼清單 + 排除規則。

## 5. 接上 GitLab(CE)

> 需要一個自己的 GitLab CE 實例;沒有現成環境的話,§8 有用 docker 起一個測試用 GitLab CE 的作法。以下的 URL、專案 id 請換成自己的。

1. **建 token**:用**審查專用的帳號**(或專案的 project access token:專案 → Settings → Access tokens)建,不要用某個人自己的帳號。專用帳號:登入 GitLab → 右上頭像 → *Edit profile* → *Access tokens* → *Add new token*，Scopes 勾 `api`，建立後複製 token(只顯示一次)。
   > 這個帳號就是「審查自己」:它留的 `/review` 一律不觸發審查(防迴圈)。用某個人的 token 時,那個人留的 `/review` 也會被靜靜忽略。webhook 服務啟動時會印一行「GITLAB_TOKEN 的帳號:<名稱>(id <數字>)」,看得出用的是哪個帳號。
2. **設環境變數**(或複製 `config/gitlab.env.example` 為 `config/gitlab.env` 填入，autopin 會讀;管線本身讀環境變數):

   ```bash
   export GITLAB_URL=http://localhost:8929        # GitLab 位址(遠端時可經 SSH tunnel,見 §8)
   export GITLAB_TOKEN=<your-token>               # 請自行設定,勿提交至版本控制
   export GITLAB_PROJECT=<專案 id>                # 專案首頁 Settings→General 可查
   ```

   > `config/gitlab.env` 與任何含 token / 密碼的檔案都已列入 `.gitignore`,**請自行設定,勿提交至版本控制**。

   三個都設齊即切到 real 模式;缺任一則走 mock(fixtures/)。

   **真實模式必須有一把唯讀 token**:專案 → *Settings* → *Access tokens*
   建一把 **project access token**,角色 *Reporter*、scope 只勾 `read_api`、設定到期日,
   設成 `GITLAB_READ_TOKEN`。兩件事都用它:

   * **讀取受審檔案的完整內容**(預掃與執行驗證要的是整份新檔,不是 diff 那幾行)
   * **dbt macro 的打包下載**

   它與上面有寫入權的 `GITLAB_TOKEN` 刻意分開:**不會**退回用 `GITLAB_TOKEN`,
   兩把設成同一把也會拒絕。**沒設定的話每個檔案都取不到完整內容,每個 MR 都會被
   判定「需人工確認」**——真實模式等於跑不動,不是降級跑。
   打包下載只接受 https 的 `GITLAB_URL`(本機 localhost / 127.0.0.1 除外),且不經過
   `HTTP_PROXY` 等代理設定。

   > 為什麼是 `read_api`:實測 `read_repository` 只能讀單一檔案,打包(`/repository/archive`)
   > 與列目錄都回 HTTP 403。`read_api` 是能呼叫打包的最小 scope,仍然**只能讀、不能寫**;
   > 再加上「只限這個專案」(project access token)、角色 Reporter(不能推送或合併)與到期日,
   > 把範圍壓到最小。權限不足時錯誤訊息會提示要 `read_api`。
3. **手動審一條真 MR**:

   ```bash
   .venv/bin/python demo.py --mr <MR 的 iid>
   ```

   審完到 GitLab 該 MR 頁面看:行內留言、總評(分數/verdict/決策)、`ai-review::<決策>` label，以及 commit status `segcra/review`(手動或 webhook 審查才寫;部署端的 CI 那條路不寫,見 §7)。
4. **模型端點哪來**:管線讀 `OLLAMA_URL`(預設 `http://localhost:11434/v1`)。Ollama 跑在別台機器時,常見作法是以 SSH(或 autossh)反向 tunnel 把 11434 掛到執行管線那台機器的 loopback;掛好後驗證:

   ```bash
   curl http://127.0.0.1:11434/api/tags     # 有回模型清單即通
   ```

   endpoint 在別處時:`export OLLAMA_URL=http://<host>:11434/v1`。OpenAI 相容的端點(例如 vLLM)也一樣用
   `OLLAMA_URL` 指定;要 API key 的端點,key **只能**用環境變數 `LLM_API_KEY` 給:`config/models.yaml` 的
   `api_key` 寫了 `ollama` 以外的值,載入設定就報錯(那個檔案會進版控與離線包)。變數設了但是空的也會報錯。
   設定檔與所在目錄的權限要求見 docs/10「設定檔的權限」,太寬時服務起不來:

   ```bash
   read -rs -p "LLM_API_KEY: " LLM_API_KEY && export LLM_API_KEY && echo
   ```

   **部署端要改這份設定檔的任何一項**(模型名稱、上下文長度、`reasoning_effort`、dbt 接線、`policy`
   的放行門檻)時,**不要直接改 repo 的 `config/models.yaml`**(換新版程式碼時會被蓋掉),也**不要在伺服器上
   手改**:這份檔案控制閘門(門檻一改,自動放行就跟著變),改了什麼、誰改的要有紀錄、要有人審,跟 CI 設定
   放在 MR 改不到的專案(§7)是同一件事。做法:

   1. 部署端那份放在**部署端自己的設定 repo**(跟 CI 設定放在一起或另開一個都可以;`main` 是 protected
      branch,改動走 MR、由有權限的人合併)。起點是 repo 的 `config/models.yaml`。
   2. 部署時把那份檔案放到審查服務那台機器、程式目錄以外、唯讀,權限照「設定檔的權限」(docs/10;
      目錄 755、檔案 644,一路往上的每一層群組與其他人都不能寫)。用 `install` 指定權限,不受 umask 影響:

      ```bash
      install -d -m 755 /opt/segcra-config
      install -m 644 <設定 repo>/models.yaml /opt/segcra-config/models.yaml
      ```

   3. 服務的環境變數 `SEGCRA_MODELS_CONFIG=/opt/segcra-config/models.yaml`(**絕對路徑**;相對路徑會報錯)。
      每份報告記下這次讀的是哪一份與內容的雜湊(`_models_config`),事後對得回是哪一版。

   **密碼類分開**:`LLM_API_KEY`、`config/gitlab.env`、`config/sandbox.env` 照舊不進任何 repo,只在部署時
   人工建立(權限 600);模型設定檔的 `api_key` 只能不寫或寫 `ollama`。

   有些模型不接受 `reasoning_effort: none`(端點回 400),冷讀的 profile 改成 `low`。

### 開啟 dbt 接線(選用;預設關閉)

規則程式是 dbt model 時,審查要先把樣板展開成 SQL 才檢查得了。這個功能**預設關閉**;關閉時含樣板的檔案一律
「無法解析、交人工」。機制與限制見 `docs/09-dbt展開與反查.md`。

**開啟要設三樣:**

| 設定 | 值 | 說明 |
|---|---|---|
| 使用中的模型設定檔(`SEGCRA_MODELS_CONFIG` 指的那份,沒設時是 `config/models.yaml`;見 docs/10)的 `dbt.enabled` | `true` | 只接受布林值 |
| 環境變數 `SEGCRA_DBT_DATABASE` | `DBT_PLACEHOLDER` | 固定的假名,只用來把 `ref()` / `source()` 展開成完整表名,不會連線。不符就在載入設定時報錯 |
| 環境變數 `GITLAB_READ_TOKEN` | 唯讀的 project access token | 見上方第 2 點;用來依 MR 的 commit 取回 dbt 專案(macro 與專案資訊)。不可與 `GITLAB_TOKEN` 相同 |

dbt 專案不在 repo 根目錄時,另外在使用中的模型設定檔的 `dbt` 底下設 `project_dir`(`dbt_project.yml` 所在的目錄)。

**開啟後的行為:**

- 哪些檔案算 dbt 的:`dbt_project.yml` 設定的 model / macro / analysis / test / seed / snapshot 目錄,與根目錄的設定檔。先讀 MR 那個 commit 的 `dbt_project.yml` 判斷;只改到其他檔案(CI 設定、一般的 SQL)時不取回專案
- MR 改到 dbt 專案裡的 model:用該 commit 的完整檔案與專案的 macro 展開,再跑規則
- MR 改到 macro、屬性檔(yml)或 `dbt_project.yml`:反查受影響的 model,比較變更前後的規則命中,補一條
  「dbt 變更對其他 model 的影響」
- 專案取不回來(token 沒設、權限不足、GitLab 連不上、設定看不懂):被改到的檔案記成展開失敗,**交人工**
- dbt 樣板的執行驗證支援引用 `source()` 與 `ref()` 的 model(展開後在沙盒執行;`ref()` 的上游 model 由規格裡同名的測資表代替,見 docs/09);其他樣板不做
  執行驗證,所以改到這些的 MR **不會自動放行**

**先用內附的範例確認(不用 GitLab、不呼叫模型):**

`examples/dbt_wiring/fixtures/` 有一個合成的小專案與兩個 MR:`mr_801.json` 只改 model、`mr_802.json`
只改 macro(`--mr` 後面接的就是這個編號)。把 `models.yaml` 的 `dbt.enabled` 暫時改成 `true`
(只在本機改,不要提交),然後:

```bash
export SEGCRA_DBT_DATABASE=DBT_PLACEHOLDER FIXTURES_DIR=$PWD/examples/dbt_wiring/fixtures   # 要絕對路徑
.venv/bin/python demo.py --mr 801 --dry-run    # 只改 model:findings 是空的(展開成功、規則沒有命中)
.venv/bin/python demo.py --mr 802 --dry-run    # 只改 macro:多一條 major「dbt 變更對其他 model 的影響」
```

只改 macro 的那個 MR 會多一條 major,列出受影響的 `models/mrt_sample.sql`:macro 的變更讓它展開後的
第 1 句多出 `NOT IN` 子查詢(R003)。把 `dbt.enabled` 改回 `false` 再跑,兩個 MR 都會變成「預掃無法解析」。

**關閉:**把 `dbt.enabled` 改回 `false` 即可,行為與沒有這個功能時相同(有測試鎖住)。`GITLAB_READ_TOKEN`
不用時到 GitLab 撤銷。

## 6. Webhook 自動觸發

> **部署端不用這一節的 webhook**:審查做成 MR pipeline 最後一個 stage 的 job(§7)。
> 這一節是測試環境或沒有 CI 的 repo 用的做法。§7 的 job 呼叫的審查服務也是同一支
> `scripts/webhook_server.py`,啟動見 §7 第 1 步(不用設 webhook,也不用 `GITLAB_WEBHOOK_SECRET`)。

webhook server 建議跑在**與 GitLab 同一台主機**(放在哪個目錄都可以):

```bash
export GITLAB_URL=http://127.0.0.1:8929 GITLAB_TOKEN=<your-token> GITLAB_PROJECT=<專案 id>
export GITLAB_WEBHOOK_SECRET=<自訂一串密鑰>
export REVIEW_PROFILE=review                  # 用哪個 profile 審
.venv/bin/python scripts/webhook_server.py --port 8000
# 健康檢查:curl http://127.0.0.1:8000/health  → healthy
```

GitLab 設定(逐步):

1. **Admin 區必要設定**:Admin Area → Settings → Network → *Outbound requests* → 勾 **Allow requests to the local network from webhooks and integrations** → Save。
   (GitLab 容器要打回同機的 host，目標是內網位址，不開這個 webhook 會被 GitLab 自己擋掉。)
2. 專案 → Settings → Webhooks → *Add new webhook*:
   - URL:`http://172.17.0.1:8000/gitlab-webhook`(`172.17.0.1` 是 docker bridge gateway，容器打回主機用它，已實測可達)
   - Secret token:填與 `GITLAB_WEBHOOK_SECRET` 相同的值
   - Trigger:勾 **Merge request events** 與 **Comments**
   - Add webhook 後按該 webhook 的 **Test → Merge request events** 驗證，webhook server 端應印出觸發紀錄(HTTP 200)。
3. 之後 MR 開啟/更新即自動觸發審查;在 MR 討論串留言 **`/review`** 可隨時重審(`GITLAB_TOKEN` 的帳號與 project / group access token 的帳號留的不觸發，避免迴圈;所以 `GITLAB_TOKEN` 要用專用帳號,見 §5 第 1 點)。
4. **同一 MR 推了新 commit**:取消進行中的那次、改審新的(舊的那次審的是舊程式,
   結論貼到新 commit 上是錯的)。**只有真的推了新 commit 才會重審** —— GitLab 改
   label、標題、描述、指派人都送 `action=update`(包括審查自己最後加 label 那一下),
   這些一律忽略(靠 `object_attributes.oldrev` 分辨)。舊的那次若較晚走到回寫,
   會比對 MR 目前的 head sha、發現已被取代就不回寫。

### 時間上限

審查有四層時間上限(整份審查、執行驗證整段、單一份內容的 lint、冷讀),都是**讀不懂就退回
預設值並印一行警告**,不會讓伺服器起不來(填錯一個字就起不來的話,所有 MR 都收不到
審查,那比用預設值跑糟得多);0 或負數、`inf`、設了但是空的也退回預設並印警告(寫出變數名)。可以有小數。

名稱、預設值與什麼時候該調,見 **[設定參數一覽](docs/10-設定參數.md)**。

要調的時候照 `_spec_exec.stage_seconds` 量到的各階段秒數訂,不要憑感覺 —— 實測大規格
的測資生成要 26–70 分鐘,目前 1200 秒的預設在開發機上幾乎一定會逾時(詳見
`docs/05-執行驗證spec_exec.md`)。

審查沒跑完時,webhook 會留言**並把 `segcra/review` 的 commit status 設成失敗** ——
擋合併的是 commit status,只留言擋不住。

## 7. Merge 閘門(CI 的作法)

審查做成要掛審查的 repo 的 **MR pipeline 最後一個 stage 的 job**:pipeline 會等它跑完,結果就在
MR 看的同一條 pipeline 上,job 的結束碼決定能不能合併(0 放行、3 交人工但可合併、4 擋下、5 沒跑完整;
對照表見 [docs/06 第 4 節](docs/06-決策與merge閘門.md))。這條路不寫 commit status。job 只帶
`CI_JOB_TOKEN` 呼叫審查服務,秘密不放在 runner(原因同一節)。

**前提**:要掛審查的 repo 要有只在 `merge_request_event` 跑的 MR pipeline。

**接上去的步驟:**

1. **審查服務**跑在有 GitLab token 與模型端點的主機上,runner 連得到它。環境變數照
   [docs/10「真實模式必填」](docs/10-設定參數.md)設齊(`GITLAB_URL`、`GITLAB_TOKEN`、`GITLAB_READ_TOKEN`、
   `GITLAB_PROJECT`、`SANDBOX_MSSQL_PASSWORD`),`GITLAB_PROJECT` 要填**專案的數字 id**(跟 GitLab 回的
   `project_id` 比對;填路徑會一律拒絕)。只走這條路時不用設 `GITLAB_WEBHOOK_SECRET`(webhook 那條路停用,
   啟動時會印一行說明)。先起執行驗證的沙盒(同 §3),再啟動服務:

   ```bash
   scripts/sandbox.sh start          # 沒起的話,每份審查的執行驗證都是「沙盒不可用」、不會自動放行
   .venv/bin/python scripts/webhook_server.py --port 8000
   ```

2. **審查服務的位址** `SEGCRA_URL`(例如 `http://<審查主機>:8000`)寫在第 5 步 job 的 `variables:` 裡,
   **不要**設成待審專案的 CI/CD 變數:它決定每個 MR 由哪一個服務判,指到一個一律回 `done 0` 的服務,
   所有 MR 都會綠;專案設定裡的變數改了不留版本紀錄、也不經過審查。寫在設定專案(第 4 步)的 YAML 裡,
   只有負責 CI 的人改得到,改動有歷史、可以走 MR 審查。專案與群組的 CI/CD 變數優先順序比 YAML 高,
   **待審專案與它的群組都不要另設同名的 `SEGCRA_URL`**。
3. **專用的 runner**(只給審查 job 用,其他 job 碰不到它;原因見 docs/06 第 4 節):
   - 用 **project runner**,只在待審專案建立:專案 → Settings → CI/CD → Runners,Tags 填
     `segcra-review`,不勾 *Run untagged jobs*,勾 *Lock to current projects*;不在其他專案啟用,
     不用 instance runner 或 group runner。
   - 執行帳號跟其他 job 不同,其他 job 改不到它的家目錄與 runner 的設定檔(其他 job 的帳號有 sudo 或
     docker 權限,就等於改得到)。或用 docker executor:每個 job 一個新的容器,不掛 `docker.sock`、
     不開 `privileged`。
   - runner 要有 `sh` 與 `curl`。這台的 `limit`(同時跑幾個 job)就是同時審查的上限(例外見 docs/06
     「擴充與注意」)。
4. **CI 設定檔放在 MR 改不到的專案**:另建一個專案放 `.gitlab-ci.yml`,待審專案 → Settings → CI/CD →
   General pipelines → *CI/CD configuration file* 填 `.gitlab-ci.yml@<群組>/<放 CI 設定的專案>`
   (GitLab CE 可用)。
   - 設定專案的寫入權只給負責 CI 的人。**待審 repo 既有的 job 整份搬到那份設定檔**(`stages` 與
     `workflow` 一樣),**不要 include 待審 repo 裡的任何設定**(原因見 docs/06 第 4 節)。
   - **會推 commit、開 MR 的開發者在設定專案至少要 Reporter**(只能讀、不能改),或把設定專案設成
     Internal(External 使用者讀不到 Internal 專案,要另外給 Reporter)。讀不到的人推的 commit,開出的
     pipeline 直接失敗、沒有任何 job,訊息是 ``Project `<群組>/<設定專案>` not found or access denied!``。
     用 root 或設定專案的成員推,測不出這件事。
5. **job**:接在最後一個 stage。

   ```yaml
   stages:
     # ……待審 repo 既有的 stage
     - segcra-review

   segcra-review:
     stage: segcra-review
     tags: [segcra-review]         # 只跑在第 3 步的專用 runner
     rules:
       - if: $CI_PIPELINE_SOURCE == "merge_request_event"
     inherit:
       default: false              # 不吃這份設定檔的 default(before_script 等,給既有 job 用的)
       variables: false
     before_script: []
     after_script: []
     variables:
       GIT_STRATEGY: none          # 不用取原始碼:審查服務自己向 GitLab 讀 MR
       SEGCRA_URL: "http://<審查主機>:8000"   # 第 2 步:寫在這裡,不設成專案或群組的 CI/CD 變數
     timeout: 1h                   # 要比整份審查的上限長(REVIEW_TIMEOUT_SECONDS,預設 2400 秒)
     allow_failure:
       exit_codes: [3]             # needs_human:passed with warnings
     script:
       - |
         set -u
         out=$(mktemp)
         code=$(curl -sS -o "$out" -w '%{http_code}' -X POST "$SEGCRA_URL/ci/review" \
           -H "JOB-TOKEN: $CI_JOB_TOKEN" -H "Content-Type: application/json" \
           -d "{\"mr_iid\": $CI_MERGE_REQUEST_IID, \"sha\": \"$CI_COMMIT_SHA\"}") || code=000
         if [ "$code" != 202 ]; then echo "審查服務沒有開始審查(HTTP $code):$(cat "$out")"; exit 5; fi
         ticket=$(cat "$out")
         echo "審查已開始,MR 上會出現留言;這個 job 等審查結束"
         misses=0
         while true; do
           sleep 30
           code=$(curl -sS -o "$out" -w '%{http_code}' "$SEGCRA_URL/ci/review/$ticket" \
             -H "JOB-TOKEN: $CI_JOB_TOKEN") || code=000
           if [ "$code" != 200 ]; then
             misses=$((misses + 1))
             if [ "$misses" -ge 10 ]; then echo "連續查不到審查狀態(HTTP $code):$(cat "$out")"; exit 5; fi
             continue
           fi
           misses=0
           r=$(cat "$out")
           case "$r" in
             running) ;;
             "done 0"|"done 3"|"done 4"|"done 5") echo "審查結束:$r"; exit "${r#done }" ;;
             *) echo "審查服務回了看不懂的內容"; exit 5 ;;
           esac
         done
   ```

6. **待審專案的兩件設定**,確保所有變更都走 MR、都經過這條 pipeline:
   1. 專案 → Settings → Merge requests → Merge checks → 勾 **Pipelines must succeed** → Save;
      **不要**勾「Skipped pipelines are considered successful」。
   2. 專案 → Settings → Repository → Protected branches:把 `main` 設為 protected,*Allowed to push* 設
      No one、*Allowed to merge* 設 Maintainers。
7. **接上之後在 GitLab 上試一次**:項目見 docs/06「怎麼驗證它在動」(c)。

**使用時:**

- **重審**:在 GitLab 上 retry 這個 job(同一個 commit 再審一次)。推了新的 commit 會開新的 pipeline,MR
  看的是新的那條,閘門照新的那份審查。舊的那份怎麼結束,看新的審查 job 送出請求時(它在最後一個 stage,
  前面的 stage 要先跑完)舊的到了哪裡:還在審就被取消,舊的 job 拿到 5;已經審完的,寫回前比對 head
  發現換了、不回寫,拿到 5;舊的審查 job 還沒送出請求的,送出時 commit 已經不是 MR 的 head,服務拒絕,
  拿到 5。舊的已經開始寫回之後才推的,舊的留言與 label 會照樣貼上,舊的 job 照它的結果結束。
- **同一個 MR 要不要每次都審**:審查服務的環境變數 `CI_REVIEW_REPEAT`,服務啟動時讀一次、啟動訊息會印出
  用的是哪一種。`every`(預設,不設就是它)每個 pipeline 都審;`first` 審過一次之後,之後的 pipeline
  整份審查都不跑(規則檢查與 AI 都沒有),job 以 3 結束,MR 上留言寫明「`<上一次真的審的 commit>` 之後的
  改動都沒有經過審查」並把標籤改成 `ai-review::needs_human`。要重審:對這個 MR 最新的 pipeline 的審查 job
  按 retry(或對同一個 commit 再跑一次 pipeline)。設了但是空的、或不是 `every` / `first`,服務不啟動。
  **這個值改變閘門**:放在部署端版控裡的服務設定(例如 docker compose 檔的 `environment:`),改動走 MR,
  不跟密碼放在同一個檔。跳過的條件與選 `first` 的代價見 docs/06 第 4 節與「擴充與注意」。
- **逾時**:審查服務那邊整份審查超過 `REVIEW_TIMEOUT_SECONDS` 會中止(留言,結束碼 5);job 的
  `timeout` 要更長,job 自己逾時也是失敗、鎖住。
- 這條路的限制(Draft 也審、服務重新啟動、job 取消時服務不停、同時審查的上限)見 docs/06「擴充與注意」。

不接 CI 時(§6 的 webhook),審完改用 commit status(name=`segcra/review`,`auto_approved` →
success、其餘 → failed)當閘門,搭配第 6 步同樣的兩件設定;做法與限制見 docs/06 第 5 節。

## 8. 自架一個測試用 GitLab CE(docker)

手邊沒有 GitLab 可接時,用 docker 起一個 GitLab CE 來測整條流程。以下把 web 綁在
`127.0.0.1:8929`、git-ssh 綁在 `127.0.0.1:2224`,只聽本機不對外開 port;
資料持久化到主機上的 `<資料目錄>`(自行決定路徑,例如 `/srv/gitlab`)。

```bash
sudo docker run -d \
  --name segcra-gitlab \
  --hostname localhost \
  --shm-size 256m \
  -p 127.0.0.1:8929:80 \
  -p 127.0.0.1:2224:22 \
  -v <資料目錄>/config:/etc/gitlab \
  -v <資料目錄>/logs:/var/log/gitlab \
  -v <資料目錄>/data:/var/opt/gitlab \
  -e GITLAB_OMNIBUS_CONFIG="external_url 'http://localhost:8929'; gitlab_rails['gitlab_shell_ssh_port'] = 2224; prometheus_monitoring['enable'] = false; puma['worker_processes'] = 2; sidekiq['max_concurrency'] = 10;" \
  gitlab/gitlab-ce:latest
```

### 日常開關

```bash
docker start segcra-gitlab     # 啟動
docker stop  segcra-gitlab     # 關閉
docker ps -a --filter name=segcra-gitlab   # 看容器狀態
docker logs -f segcra-gitlab   # 跟看容器 log
```

啟動後要等 **1~4 分鐘**才可用。ready 判準:

```bash
curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8929/users/sign_in   # 回 200 = ready
```

(不要用 `/-/readiness` 判斷——它有監控白名單,外部打會 404。)

**GitLab 很吃資源(建議保留 4GB+ RAM 給它),不用時務必 `docker stop segcra-gitlab`。**

### 初始 root 密碼

全新安裝時的初始 root 密碼在容器內 `/etc/gitlab/initial_root_password`(**24 小時後自動失效**):

```bash
docker exec segcra-gitlab cat /etc/gitlab/initial_root_password
# 或直接重設:
docker exec -it segcra-gitlab gitlab-rails runner \
  "u = User.find_by_username('root'); u.password = u.password_confirmation = '<你的密碼>'; u.save!"
```

密碼與 token 請自行設定並妥善保管,**勿寫進文件或提交至版本控制**。

### 跑在遠端主機時:用 SSH tunnel 看網頁

GitLab 只綁在該主機的 127.0.0.1,不對外開 port——所以從自己的電腦要透過 SSH tunnel 進去:

```bash
ssh -L 8929:localhost:8929 <your-user>@<your-server>
```

保持這條連線,瀏覽器開 `http://localhost:8929`。

## 9. binding 與 auto-pin(講過的不再提)

**分層記憶**(`memory/knowledge/*.md`，格式見 `memory/knowledge/TEMPLATE.md`):

- `binding` 恆常規範:scope 內**每次審查都注入**，且其 `suppress` 欄位列的檢核點會在**預掃層被確定性濾除**。例:內附的 `bind-reversal-netted.md`(使用者明確指示「交易資料已前置淨額」)抑制 H001 沖正檢核點——所以審查 R-201 這類聚合規則時**不會**再被問「沖正處理了嗎」。這是機制保證，不是靠模型讀了慣例後自律。
- `guideline` / `observed`:大量參考知識，依變更內容的 scope + 相關度檢索少量注入。
- 衝突時高權威者勝:使用者明確指示(40)> 人工撰寫(30)> 學習迴路草擬且經核准(20)> 程式碼觀察(10)。

**auto-pin**(規範自動定住;GitLab MR 就是人閘，merge 才生效):

```bash
# 審查人員講了一句常設規定 → AI 起草 binding → 開 MR 到知識庫 repo
.venv/bin/python scripts/autopin.py from-comment "沖正退匯前置系統都處理掉了，不用再問" --profile fast

# 同型 finding 被人工駁回 ≥2 次(record_feedback 累積)→ 自動起草抑制型 binding → 開 MR
.venv/bin/python scripts/autopin.py from-history

# 人在 GitLab 檢視該 MR、按 merge(或用指令模擬)，再同步回本地生效
.venv/bin/python scripts/autopin.py merge <iid>
.venv/bin/python scripts/autopin.py sync
```

另有離線版學習迴路 `scripts/consolidate_feedback.py`:從審查歷史提煉提案寫進 `memory/proposals/`，人工核准後移入 `memory/knowledge/`。兩者都**不做全自動合併**——一條規範釘錯就是永久錯，停在「AI 起草、人一鍵 merge」。

## 10. 疑難排解

| 症狀 | 檢查 / 處置 |
|---|---|
| 啟動時報「權限太寬」、「有設定但是空的」、「api_key 只能不寫或寫 ollama」、「GitLab 的設定只給了…」 | 設定不安全或不完整,刻意停下來、不退回別的做法。照訊息裡的 `chmod`、補上或拿掉那個變數、把金鑰改用 `LLM_API_KEY` 給(見 docs/10) |
| 模型連不上(connection refused / timeout) | `curl $OLLAMA_URL` 的主機端(如 `curl http://127.0.0.1:11434/api/tags`)。經反向 tunnel 掛進來的 endpoint，確認 tunnel 活著;模型名不存在時先 `ollama pull` |
| 審查極慢或 OOM | 換小模型:`--profile fast`，或把使用中的模型設定檔(見 docs/10)的 fast 換成更小的模型 |
| LLM 請求逾時(`APITimeoutError`) | 單次 LLM 請求上限預設 3600 秒、不自動重試;硬體更慢時以環境變數 `LLM_TIMEOUT`(秒)調高。測資生成/仲裁的 LLM 失敗不會中斷管線——降級為 major「執行驗證無法完成」轉 needs_human |
| 較長的生成固定在約 30 秒失敗,端點回 400 且訊息含 `Timeout passed=30.0` | 模型前面的閘道(例如 LiteLLM)有自己的請求上限,跟 `LLM_TIMEOUT` 無關。設環境變數 `LLM_SEND_TIMEOUT=1`,把上限放進請求內容(見 docs/10) |
| webhook 回 401 | webhook 的 Secret token 與 `GITLAB_WEBHOOK_SECRET` 不一致，或啟動時忘了 export |
| webhook 完全收不到(GitLab 端顯示錯誤) | ① Admin Area → Settings → Network → Outbound requests 沒勾 **Allow requests to the local network from webhooks**;② URL 要用 `http://172.17.0.1:8000/...`(容器內打 `localhost` 是打容器自己);③ webhook server 沒起來(`curl http://127.0.0.1:8000/health`) |
| MR 觸發了但沒審(webhook) | webhook server 的 stdout:action 不在 open/reopen/update,或是 `update` 但沒帶 `oldrev`(= 只改了 label/標題/描述,不是推新 commit);MR 是 Draft(webhook 那條路不審 Draft,要審就留言 `/review`);同一個 MR 短時間內連續觸發,還在等 `WEBHOOK_DEBOUNCE_SECONDS` 的安靜期 |
| 執行驗證報「無規格可驗」 | dbt 開啟時看 finding 寫的原因:檔案要放在 `models/<project 編號>/` 底下，`specs/` 裡要剛好一份規格的「序號」是這個編號。dbt 關閉時:MR 的 SQL/標題/描述抓不到 `R-xxx` 規則碼，或 `specs/<code>.md` 不存在(real 模式看 GitLab repo 的 `specs/`;mock 模式看本地 `specs/`) |
| SQL 無法在測資上執行 | 報告會帶 major「SQL 無法在測資上執行」與 SQL Server 的錯誤訊息。常見:不是 T-SQL 寫法(`= TRUE`、`EXTRACT(...)`、`:start_date` 這類其他資料庫的語法)、用了 spec 資料表定義沒有的欄位、含 dbt 樣板。時間參數用 `@start_date` / `@end_date` |
| 執行驗證報「沙盒不可用」 | 沙盒沒啟動或連不上:`scripts/sandbox.sh status`;沒啟動就 `scripts/sandbox.sh start`。沙盒不可用時一律不自動放行 |
| 預掃報「無法解析此檔的 SQL」 | rule-base 的語法樹規則沒有執行(文字層規則如明碼憑證仍有效)。常見:非 T-SQL 語法、dbt 樣板未展開。這條是 major,會擋下自動放行 |
| 測資生成一直失敗(測資生成失敗 finding) | 小模型產不出合法 JSON;把使用中的模型設定檔(見 docs/10)的 `roles.testgen` 指到較大的 profile(預設 review) |
| GitLab 網頁打不開 | 先在該主機上 `docker ps -a --filter name=segcra-gitlab` 看容器起了沒;剛啟動要等 1~4 分鐘(ready 判準見 §8);GitLab 在遠端時,自己電腦要掛著 `ssh -L 8929:localhost:8929 <your-user>@<your-server>` |
| commit status 沒鎖住 Merge 按鈕 | 專案 Settings → Merge requests 沒勾 **Pipelines must succeed**;或審的是舊 commit(push 新 commit 後要重審) |
| CI 的審查 job 以 5 結束,印「審查服務沒有開始審查(HTTP 403)」 | 呼叫者不符,後面接著原因:「job token 無效或 job 已經結束」(GitLab 拒絕了這把 token)、「job 所在的 pipeline 不是 MR pipeline」(`rules` 或 `workflow` 沒限定 `merge_request_event`)、「要審的 commit 不是 MR 目前的 head」(推了新 commit,看新的 pipeline)、「MR 不是開啟中」(已合併或關閉) |
| 印「審查服務沒有開始審查(HTTP 502)」 | 審查服務向 GitLab 查不到,原因寫成「向 GitLab 查<job / job 所在的 pipeline / MR>失敗:<原因>」:連不上、逾時、憑證問題就查審查主機到 GitLab 的網路與 `GITLAB_URL`;401、403 就查 `GITLAB_TOKEN` 的權限(要讀得到這個專案的 pipeline 與 MR);5xx 看 GitLab 本身 |
| 印「審查服務沒有開始審查(HTTP 503)」 | 審查服務驗不了呼叫者:原因寫「mock 模式」就是 `GITLAB_URL`、`GITLAB_TOKEN`、`GITLAB_PROJECT` 沒有設齊;寫「GITLAB_PROJECT 不是數字」就改成專案的數字 id(專案首頁看得到) |
| CI 的審查 job 以 5 結束,印「審查服務沒有開始審查(HTTP 000)」 | runner 連不到審查服務:`SEGCRA_URL` 寫錯、服務沒起來、防火牆擋住 |
| pipeline 直接失敗、沒有任何 job,訊息是 ``Project `…` not found or access denied!`` | 推 commit 的人讀不到 CI 設定專案:給他 Reporter,或把設定專案設成 Internal(External 使用者除外),見 §7 第 4 步 |
| 審查 job 一直 pending | 沒有帶 `segcra-review` tag 的 runner 接得了:專用 runner 沒起來、沒設這個 tag,或沒在這個專案啟用(§7 第 3 步) |
| 審查 job 印「連續查不到審查狀態」後以 5 結束 | 看後面最後一次的 HTTP 碼與原因:404「查不到這份審查」是審查服務在審查途中重新啟動過,進行中的審查沒了,retry 這個 job;502「向 GitLab 查job(用 job token)失敗」是審查期間審查服務連不到 GitLab(查法同上面 502 那列);000 是 runner 連不到審查服務(同 HTTP 000 那列) |

## 附錄:如何把工具層包回 MCP

本管線的工具是**行程內函式**(`toolbox/`)，不需要 MCP。什麼時候才需要包回去:

- 要把 sqltools / memory 等工具**掛進 MCP host**——VS Code Copilot agent mode、Claude Code、其他支援 MCP 的 IDE/agent——讓桌邊 agent 直接呼叫;
- 工具要**搬到遠端機器**跑(如 sqltools 搬去存放既有 rule-base 資料庫的主機)，用 MCP 當跨機協定。

因為領域邏輯都在 `toolbox/` 純模組，包回去只是薄薄一層轉發，一個檔案的事:

```python
#!/usr/bin/env python3
"""sqltools_mcp.py — 把 toolbox.sqltools 包成 stdio MCP server(薄轉接層)。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # 專案根目錄

from mcp.server.fastmcp import FastMCP
from toolbox.sqltools import lint, parse_ast, run_rules

mcp = FastMCP("sqltools", log_level="WARNING")

# 既有函式直接註冊轉發——docstring 就是工具描述，一行都不用改
mcp.tool()(parse_ast)
mcp.tool()(lint)
mcp.tool()(run_rules)

if __name__ == "__main__":
    mcp.run()   # stdio transport
```

requirements 要加回:

```
mcp>=1.2,<2        # 2.x 移除了 FastMCP,務必釘在 1.x
```

host 端設定範例(VS Code:`.vscode/mcp.json`;Copilot agent mode 會列出這些工具):

```jsonc
{
  "servers": {
    "sqltools": {
      "type": "stdio",
      "command": "${workspaceFolder}/.venv/bin/python",
      "args": ["${workspaceFolder}/mcp_adapters/sqltools_mcp.py"]
    }
  }
}
```

gitlab / memory 同法:import `toolbox/` 的既有函式 → `mcp.tool()` 逐一轉發 → `mcp.run()`。管線本身(`orchestrator/tool_hub.py`)維持行程內呼叫,不受影響——協定層永遠是可選件。
