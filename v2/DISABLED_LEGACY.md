# 已停用的舊版自動擷取清單（2026-12-13）

使用者於 2026-12-13 同意停用所有未授權的舊版自動擷取，進入 v2.2
正式上線前準備。本文件記錄每項原始設定、停用方式、驗證證據與
恢復方法。原則：不刪資料、不改寫 Git 歷史、不合併 v2.2 進 main；
取得資料來源書面授權並完成單一 active monitor 切換程序前，
不得恢復任何一項。

## 1. GitHub main（v1）

main 修改前 HEAD：`2ac461f65d622d82a7e266168b04b8b645460172`
（2026-12-11 快照 commit）。修改後 HEAD：
`918c2833ee94161503fcc7ae4fba570f563241f2`。共 5 個停用 commit，
已逐一讀回驗證。

| 項目 | 原始設定 | 停用方式 | 驗證 |
|---|---|---|---|
| `streamlit_app.py` | 開頁/重新整理即時抓 MIS（`@st.cache_data(ttl=60)`），import `src.twse_client.fetch_etf_records` 等 | 改寫為唯讀歷史快照版：只讀 repo 內 `data/latest.json`，頁首顯著標示「即時監控暫停，等待資料授權」與最後資料時間（快照 `fetched_at` 2026-12-12T05:43:07+08:00），無任何行情請求 | commit `7ba0838`；本機語法檢查通過；檔案內無 fetch/requests/urlopen 呼叫 |
| `scripts/run_monitor.py` | monitor.yml 排程入口：抓 MIS `all_etf.txt`、發 Telegram、commit 快照 | 改為停用 stub：印停用訊息、exit 0，不連線不通知 | commit `1dea62e`；讀回內容確認為 stub |
| `scripts/update_pairs.py` | update-pairs.yml 每週入口：抓 CMoney/Pocket 持股 + MIS 即時折溢價 | 同上 stub | commit `df885ba` |
| `scripts/verify_endpoint.py` | 手動抓一次 `all_etf.txt` | 同上 stub | commit `d54dfee` |
| `scripts/fetch_wantgoo_history.py` | 手動抓 WantGoo 歷史折溢價 | 同上 stub | commit `918c283` |
| `.github/workflows/monitor.yml` | schedule 週一至五每 5 分鐘（UTC 00:50–05:30）+ workflow_dispatch | **YAML 本身未能修改**：GitHub App 無 Workflows 權限，API 回 403（2026-12-13 實測）。但其唯一擷取入口 `scripts/run_monitor.py` 已 stub 化，排程/手動觸發只會 checkout、裝依賴、執行 stub（exit 0）、快照 commit 步驟無變更，不擷取、不通知 | 403 錯誤原文記錄於工作紀錄；stub 讀回驗證 |
| `.github/workflows/update-pairs.yml` | schedule 每週一 UTC 00:30 + workflow_dispatch | 同上：YAML 未改（403），入口 `scripts/update_pairs.py` 已 stub 化 | 同上 |
| `.github/workflows/tests.yml` | push/PR 跑 pytest，無行情擷取 | 無需停用，未修改 | 讀取確認僅跑測試 |

注意：

- workflow 排程仍會觸發（消耗 Actions 分鐘、產生綠燈 run），
  只是不再擷取。建議使用者在 GitHub 網頁手動停用兩個 workflow：
  repo → Actions → 左側選「ETF Premium/Discount Monitor」→
  右上「⋯」→ Disable workflow；「Weekly ETF Pair Overlap Update」
  同樣操作。停用後連排程觸發都停止。
- 正在執行的 run：connector 無 Actions run 查詢/取消工具，
  無法由程式確認或取消；2026-12-13 為週日，monitor 排程僅
  週一至五，預期無執行中 run。使用者可在 Actions 頁籤確認，
  若有執行中 run 可在該頁 Cancel。
- `src/` 模組（monitor.py、twse_client.py、telegram_notify.py、
  holdings_client.py、wantgoo_client.py 等）未修改：所有自動與
  手動入口（scripts/*、streamlit_app.py）已 stub/唯讀化，
  無排程會呼叫它們。手動 import 執行仍屬未授權擷取，禁止。
- 既有資料（`data/latest.json` 等快照、Git 歷史）全數保留，
  未刪除、未改寫。**既有快照的公開展示授權亦未確認**：
  repo 與 Streamlit 頁面目前仍可公開看到歷史快照內容，
  是否需改為私人 repo / 下架 Streamlit 部署，待使用者決定
  （見 AUTHORIZATION_REQUEST.md 詢問範圍）。

恢復方法（取得授權後）：`git revert` 上述 5 個停用 commit
（或從歷史還原原檔），並先完成 DEPLOY_ORACLE.md 的單一
active monitor 切換程序；不得與 Oracle v2.2 同時告警。

## 2. 本機過渡監控（Muse 本機）

| 項目 | 原始設定 | 停用方式 | 驗證 |
|---|---|---|---|
| 排程 `etf-v2-interim-watch` | 每 10 分鐘巡查（週一至五 08:50–13:30 跑 v2 `--once` 抓 MIS 並通知） | cron.remove 移除 | 移除後 cron.list 確認不存在 |
| 排程 `etf-v2-daily-close-summary` | 每日 13:40 收盤總結（抓取+回報） | cron.remove 移除 | 同上 |
| 本機 v2 常駐服務 | `~/workspace/etf-v2/v2/server.py --serve` 127.0.0.1:8765，20 秒輪詢 | 檢查時已無程序（機器重啟後未再啟動）；確認不重啟 | ps 無 server.py 程序、8765 無回應；心跳檔最後時間 2026-12-13 12:24（台北） |
| 手機儀表板 artifact `etf-zhe-yi-jia-jian-kong` | 讀 GitHub v1 快照、四來源切換、60 秒更新 | 編輯為唯讀歷史快照：頂部醒目標示「即時監控暫停，等待資料授權」+ 最後資料時間 2026-12-10 22:52:26（Asia/Taipei，內建快照 fetched_at），移除 60 秒自動抓取/四來源重試/立即更新按鈕 | artifact 編輯完成並驗證：全文搜尋無 fetch/資料來源 URL/自動更新殘留，375 檔歷史快照雜湊未改動 |

本機歷史資料（`~/workspace/etf-v2/data-v2/` SQLite、快照、
日誌）保留未刪。恢復方法：授權後依 v2.2 正式切換程序決定
是否還需要本機巡查；原則上正式環境為 Oracle 單一主機，
本機巡查不恢復為告警來源。

## 3. 未停用（刻意保留）

| 項目 | 理由 |
|---|---|
| Oracle A1 自動重試排程 `oracle-a1-retry`（每 10 分鐘） | 僅建立免費主機，不擷取行情；使用者同意保留 |
| ETF-gemini 每日資料備援與其確認排程 | 獨立 repo，使用者指示不影響其既有作業 |
| v2.2 分支程式 | `live_fetch_enabled=false`、`notify_enabled=false`，本來就不擷取 |

## 4. 尚未確認停用 / 待使用者操作

1. GitHub 網頁手動 Disable 兩個 workflow（monitor、update-pairs）
   ——YAML 層停用因 Workflows 權限 403 無法由程式完成；
   擷取行為已由入口 stub 實際阻斷。
2. Actions 頁籤確認無執行中 run（connector 無此工具）。
3. Streamlit Cloud 部署是否下架、repo 是否改私人
   （既有快照公開展示授權未確認）。
4. watchdog.yml 加入 main（同樣 403，步驟見該檔檔首；
   主機部署並設定 Secrets 前先不要加入，否則會 config_error 提醒）。
