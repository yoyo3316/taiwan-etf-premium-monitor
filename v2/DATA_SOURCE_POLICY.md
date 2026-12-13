# 資料來源政策（查證日期：2026-12-13）

## 結論先行

**TWSE／MIS／TPEx 資料的自動化擷取尚未取得官方授權。** 因此
`live_fetch_enabled` 預設為 `false`：未取得授權前，服務不抓取正式行情，
開發與測試使用 fixtures／mocks。啟用正式擷取前，必須先取得書面同意或
改用有明確授權的資料管道，並把決策記錄在此文件。

以下情況**都不構成授權**，不得作為啟用依據：資料公開可存取、免登入、
私人使用、非商業、低頻（例如每分鐘一次）、只通知自己、只存本機。
條款禁止的是「未經同意的自動化下載」這個行為本身，與頻率和用途無關。

## 查證結果（2026-12-13 重新查證官方頁面）

### 1. TWSE 使用條款：自動化下載明文禁止（未經同意）

- 第 6 條「下載軟體或資料」：非依證交所同意之方式或未經同意，禁止透過
  自動化裝置、指令碼、自動程式、蜘蛛／爬蟲／擷取程式等方式下載網站
  軟體或資料。
- 第 8 條智慧財產權：網站內容權利屬證交所或其他權利人；未經事前書面
  同意，不得使用、重製、公開播送、改作、散布等；唯一明文例外是已授權
  「政府資料開放平臺」提供公眾使用的資料（見第 5 點，範圍有限）。
- 官方頁面：https://www.twse.com.tw/zh/terms/use.html

### 2. MIS 基本市況報導：不得商業使用、遵循使用條款

- 頁尾明示：「本網站資料不得作為商業使用，使用時請遵循『使用條款』。」
  「不得商業使用」不等於「非商業自動化擷取已獲授權」；自動化下載仍受
  使用條款第 6 條約束。
- ETF 預估淨值／折溢價由投信或總代理人提供、經 MIS 傳遞，揭露頁註明
  證交所不保證更新性／準確性／完整性。
- `all_etf.txt`、`getStockInfo.jsp`、`getCategory.jsp` 是 MIS 網頁背後的
  資料檔／介面，未查到官方將其公布為正式公開 API 或授權自動擷取的文件。
  檔案可公開存取，不代表允許程式化抓取。
- 官方頁面：https://mis.twse.com.tw/stock/
  （ETF 揭露頁：https://mis.twse.com.tw/stock/various-areas/etf-price/otc-etf ）

### 3. TPEx 櫃買中心：條款與 TWSE 同構

- 網站使用條款第五條：非依櫃買中心同意之方式或未經同意，禁止以自動化
  裝置、指令碼、爬蟲／擷取程式下載網站軟體或資料；智慧財產權條款同樣
  要求事前書面同意，例外僅限已授權政府資料開放平臺的資料。
- 上櫃 ETF 的盤中預估淨值同樣經 MIS 揭露，受 MIS 與 TWSE 條款約束；
  若改抓 TPEx 網站本身，則受 TPEx 條款約束。兩條路都未獲授權。
- 官方頁面：https://www.tpex.org.tw/zh-tw/gtsm_disclaimer.html

### 4. TWSE 資訊服務制度：授權管道存在，但對象不是個人

- 資訊服務問答集：基本市況報導「免費提供各界瀏覽」；交易資訊加值後
  提供傳輸、傳播或供他人使用者，應取得同意並簽訂書面契約。即時資訊的
  正式取得管道是與證交所簽約的資訊公司。
  https://www.twse.com.tw/zh/products/information/qa.html
- 《交易資訊使用管理辦法》：「申請使用者」列舉證券商、期貨商、電信
  事業、資訊公司、新聞媒體、網際網路業者等，私人個人不在列舉類別內；
  收費標準為資訊廠商等級費率，非個人監控方案（費率版本與最新版狀態
  未在本輪重新確認，引用前須再查）。
- 中文問答集未寫「僅供自己使用可免同意」；不得自行推定個人使用豁免。

### 5. 政府資料開放平臺（data.gov.tw）／TWSE OpenAPI：授權範圍有限

- 《政府資料開放授權條款－第 1 版》授權使用者不限目的（含商業）、
  非專屬、不可撤回、免授權金利用**依該條款釋出的開放資料**，須顯名
  標示來源；條款全文：https://data.gov.tw/license
- TWSE／TPEx OpenAPI（openapi.twse.com.tw、tpex.org.tw/openapi）釋出的是
  盤後與基本資料類資料集（日成交、估值、基本資料等），屬政府資料開放
  授權範圍，可自動化取得、保存、顯示與通知，惟須逐資料集確認其授權
  標示並做顯名。
- **未查到** MIS 盤中即時行情、ETF 盤中預估淨值／折溢價、`all_etf.txt`
  已登錄政府資料開放平臺或列入 OpenAPI 的官方證據。OpenAPI 的授權
  不能援引到 MIS 即時資料；本專案需要的盤中預估淨值不在已確認的
  開放授權範圍內。

### 6. TWSE Data E-Shop（網路資訊商店）：付費訂閱盤後／歷史資料

- 提供盤後及指數資訊、歷史交易資料（委託檔、成交檔、揭示檔）訂閱，
  供資訊業者與一般投資大眾付費訂購，檔案以網頁下載或 email 派送，
  部分商品可經 API／URL 下載。https://eshop.twse.com.tw/zh/
  介紹頁：https://www.twse.com.tw/zh/products/dataeshop.html
- 這是**盤後／歷史**資料的合規管道，不提供盤中即時預估淨值監控；
  訂閱後的保存、顯示、轉發範圍以其訂閱條款為準，訂購前須逐項確認，
  本輪未查證其條款細節，不得假設可轉發或公開顯示。

### 速率限制：官方未公布數字

條款、管理辦法、問答集均無每秒／每分鐘請求上限。**「每分鐘一次」只是
自我節流，不構成授權依據**，文件與程式都不得宣稱因此合規。

## 四種用途逐項判定（盤中即時資料，現況）

| 用途 | 判定 |
|---|---|
| 自動化擷取（MIS／TWSE／TPEx 網站） | **條款明文禁止（未經同意）** |
| 歷史資料保存 | 未明文允許；自動擷取部分為條款禁止。盤後資料改走 OpenAPI／Data E-Shop 則依其授權 |
| 私人儀表板顯示 | 未明文允許／未確認（「免費瀏覽」指看網站本身，不是抓下來重製顯示） |
| Telegram 通知 | 未明文允許；群組若有其他成員，依問答集屬供他人使用，需同意簽約。僅本人群組也未獲明文授權 |

## 未確認事項（不得推定）

- ETF 預估淨值／折溢價是否落入《交易資訊使用管理辦法》收費附表項目。
- 個人非商業監控向證交所書面詢問是否可獲同意、條件與費用。
- Data E-Shop 各商品的保存／顯示／轉發條款細節。
- OpenAPI 是否有任何盤中（非盤後）ETF 預估淨值資料集（本輪未查到）。
- TPEx 交易資訊使用辦法的申請資格與費率（本輪僅查網站使用條款）。

## 啟用條件（全部滿足才可把 live_fetch_enabled 改為 true）

1. 取得 TWSE（及必要時 TPEx）**書面同意**，明載允許自動化擷取的資料
   範圍、頻率、保存、顯示與通知方式；或改用有明確授權的管道
   （簽約資訊廠商、OpenAPI 開放資料、Data E-Shop 訂閱），且該管道
   實際涵蓋盤中預估淨值。
2. 把授權依據、日期、範圍記錄在本文件，並同步更新 README 與
   ACCEPTANCE_CHECKLIST.md 的前置條件。
3. Telegram 群組僅限本人（「功能測試群」不得加入他人），除非授權明載
   可供他人使用。
4. 即使啟用，也維持低頻（每 60 秒一輪）、全域請求預算、429 退避、
   斷路器；不輪替 IP、不使用代理規避限制、不做壓力測試。
5. 未授權前不得進行真實影子監控（shadow 模式抓真實行情同樣是自動化
   擷取）；shadow／fixture 驗證只能用合成或已授權資料。

## 各入口封鎖清單（未授權前一律封鎖）

| 入口 | 狀態 |
|---|---|
| MIS `all_etf.txt`、`getStockInfo.jsp`、`getCategory.jsp` 等網頁背後介面 | 封鎖（`live_fetch_enabled=false` 時程式拒絕真實 HTTP） |
| TWSE／TPEx 網站頁面與查詢介面自動化抓取 | 封鎖 |
| 舊分支 workflow／Streamlit／scripts 自動擷取（見下節盤點） | 應停用，待使用者同意後處理 |
| TWSE／TPEx OpenAPI 已標示政府資料開放授權的資料集 | 可用，須顯名；目前程式未串接 |
| Data E-Shop 訂閱商品 | 可評估，訂購前確認條款；目前未訂閱 |

## P0-1 舊路徑盤點（2026-12-13，GitHub 唯讀查證）

repo `yoyo3316/taiwan-etf-premium-monitor`。`main`（v1）與
`v2-persistent-monitor`（v2）兩分支的根目錄、`.github/workflows/`、
`scripts/`、`src/` 檔案清單與大小相同，下列舊路徑在兩分支都存在；
v2 分支另有 `v2/` 目錄（其 `v2/config.json` 為 v2.0 設定，無
`live_fetch_enabled` 開關，部署即抓取）。**本輪只盤點，未修改這兩個
分支；停用需使用者同意。**

| 檔案 | 擷取／告警方式 | 停用方法（待同意） |
|---|---|---|
| `.github/workflows/monitor.yml` | **排程自動執行**：週一至五 UTC 00:50–05:30 每 5 分鐘跑 `scripts/run_monitor.py`，抓 MIS `all_etf.txt`、發 Telegram、把快照 commit 回 main。schedule 只在預設分支 main 生效，故 main 這份是實際在跑的路徑 | GitHub 網頁 Actions 停用該 workflow，或移除 schedule 觸發（需 Workflows 權限） |
| `.github/workflows/update-pairs.yml` | **排程自動執行**：每週一 UTC 00:30 跑 `scripts/update_pairs.py`，抓 CMoney／Pocket 持股並附帶抓一次 MIS 即時折溢價（`--no-live` 未啟用） | 同上停用 workflow；或改傳 `--no-live`（仍抓第三方持股，授權另議） |
| `streamlit_app.py` | Streamlit 儀表板，頁面開啟／按重新整理時即時抓 MIS（`@st.cache_data(ttl=60)`），非排程但屬自動化擷取；若已部署 Streamlit Cloud，任何訪客開啟都會觸發抓取 | 下架 Streamlit 部署，或改為只讀已授權／快照資料 |
| `scripts/run_monitor.py`＋`src/monitor.py`、`src/twse_client.py`、`src/telegram_notify.py` | 手動或被 workflow 呼叫時抓 MIS 並發 Telegram | 停用 workflow 後僅剩手動入口；文件標示未授權勿執行 |
| `scripts/verify_endpoint.py` | 手動執行抓一次 `all_etf.txt` 驗證欄位 | 同上，標示勿執行 |
| `scripts/fetch_wantgoo_history.py`＋`src/wantgoo_client.py` | 手動抓 WantGoo 歷史折溢價（第三方網站，授權未查證） | 標示勿執行；要用須先查 WantGoo 條款 |
| `src/holdings_client.py` | 抓 CMoney／Pocket 持股（第三方，授權未查證；且 `verify=False` 關閉 TLS 驗證） | 隨 update-pairs 一併停用 |
| `.github/workflows/tests.yml` | 僅跑測試，未見行情擷取 | 無需停用 |

注意：`monitor.yml` 若仍在 main 排程執行，即與「未授權禁止正式擷取」
衝突，且會與過渡期本機巡查、未來 Oracle 服務形成多個 active monitor
（見 DEPLOY_ORACLE.md 單一 active monitor 切換程序）。是否已停用，
本輪唯讀工具無法確認 Actions 啟用狀態，須由使用者在 GitHub 網頁確認。

**2026-12-13 更新（使用者已同意停用並已執行）**：main 入口腳本
（run_monitor/update_pairs/verify_endpoint/fetch_wantgoo_history）
已 stub 化、streamlit_app.py 改唯讀歷史快照、本機巡查與每日總結
排程已移除、本機 v2 服務已停止。workflow YAML 因 GitHub App
Workflows 權限 403 無法由程式修改，排程仍會觸發但入口 stub
不擷取不通知；建議使用者在 GitHub 網頁 Disable 兩個 workflow。
完整清單、commit 與恢復方法見 DISABLED_LEGACY.md。既有快照的
公開展示授權仍未確認，待使用者決定 repo 可見性與 Streamlit 部署。

## 本專案的因應

1. `live_fetch_enabled=false` 為預設；啟用即代表操作者已取得授權，
   必須在此文件記錄依據與日期。不得以「自行承擔風險」代替授權記錄。
2. 合規替代路徑待評估：向證交所書面詢問個人非商業監控、簽約資訊
   廠商、OpenAPI 盤後資料做收盤後分析、Data E-Shop 歷史資料。
   取得書面回覆前，本文件維持「未授權」。
