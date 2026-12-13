# v2.2 REVIEW_REPORT — 逐項審查結果

基準：v2.1-stability-hardening `62f9e8c`。分支：v2.2-production-readiness。
查證日期：2026-12-13。判定分三類：CONFIRMED_BUG（已修）、
VERIFIED_EXISTING（原已正確，附證據）、PARTIAL（部分修正/刻意保守）。

## P0

### P0-1 未授權行情擷取封鎖 — CONFIRMED_BUG，已修
- 原缺陷：`fetch_all_etf`/`fetch_quotes`/`HttpClient.get_json` 本身無封鎖，
  直接呼叫可繞過；sender 不分模式照發遺留 outbox；disabled 時每日摘要仍入列；
  無獨立 notify 開關；健康端點無模式標示。
- 影響：未授權狀態下仍可能發出真實行情請求或補發舊通知，合規風險。
- 修法：`_require_live()`（server.py:647）+ `HttpClient.get_json` 守衛（:595）；
  假日 API 未授權只用 fallback；新增 `notify_enabled`（config 明確 false）與
  `effective_notify()`（:212）；停用/影子不發遺留事件；fixture 未授權強制
  shadow 隔離；摘要/test-notify 雙開關；健康/快照標 mode。
- 測試：`test_live_fetch_false_no_network_any_entry`（mock urlopen 零呼叫）、
  `test_notify_disabled_blocks_legacy_outbox_and_shadow`、
  `test_fixture_without_live_is_shadow_isolated`。結果：通過。
- 舊路徑盤點（未改動，待使用者同意）：main 的
  `.github/workflows/monitor.yml` 排程抓 MIS + Telegram + commit 快照，
  `update-pairs.yml`、`streamlit_app.py` 亦有擷取路徑；停用方法見
  DATA_SOURCE_POLICY.md。Actions 啟用狀態唯讀工具無法確認。
- 剩餘風險：main 排程若仍啟用，與封鎖原則衝突且形成多個 active monitor。

### P0-2 Telegram 與憑證安全 — PARTIAL，已修程式面
- VERIFIED_EXISTING：Token 只讀環境變數、dashboard log 抑制、
  query string token 拒絕。
- 原缺陷：例外字串可能含 bot URL token 寫入 outbox `last_error`。
- 修法：`redact()`（server.py:195）遮蔽 bot token/Bearer/Authorization，
  套用於 Telegram 錯誤、網路例外、sender 入庫錯誤。
- 測試：`test_token_redaction`。通過。
- Git 歷史掃描（2026-12-13，mirror clone 全分支 447 commits）：Telegram
  Token、私鑰、GitHub/AWS/Slack 金鑰格式均無命中；僅 `.env.example`
  佔位符。未改寫歷史。
- 剩餘：舊 Token 撤銷重發須使用者本人經 BotFather 執行，未代為處理。

### P0-3 部署版本退回 — CONFIRMED_BUG，已修
- 原缺陷：update.sh 預設 `v2-persistent-monitor`、失敗只印手動回滾、
  健康檢查不驗版本、checkout 在停機前。
- 修法：預設 `v2.2-production-readiness`，支援 tag/完整 SHA；備份→測試→
  停機→遷移→啟動→版本三重驗證；DB schema 比目標新拒絕降版；停機後失敗
  自動相容回復（先還原 DB 再啟舊版）。install-oracle.sh 加版本閘門與
  安全預設檢查。
- 測試：暫存環境實測 SHA 更新成功、idempotent 重跑、非法 ref 拒絕、
  健康版本錯誤自動回復。bash -n 全過。
- 剩餘：正式主機 systemctl 路徑未實測（無真機）。

### P0-4 多個正式告警來源 — PARTIAL（程序面）
- 盤點與跨主機切換/停用/回復程序已寫入 DEPLOY_ORACLE.md；flock 僅防
  同主機已明示。未經同意未停用任何現行監控。
- 剩餘：main monitor.yml 排程狀態待使用者確認；正式切換須人工執行清單。

## P1

### P1-1 公式 — PARTIAL，已修
- VERIFIED_EXISTING：Decimal 自字串直轉、±3/±5 含等號、原始精度、
  NaN/Inf/零/負攔截（premium_pct server.py:460）。
- 原缺陷：顯示 2 位小數（2.9999%→3.00%）、極端值未攔、
  `dec("1_000")`/`1e30` 可通過。
- 修法：4 位小數顯示、`max_abs_premium_pct=500`、`max_price_nav_value`、
  dec 長度/指數/底線守衛。測試 `test_display_distinguishes_29999`、
  `test_extreme_and_o_price_rejected`。通過。

### P1-2 官方 g 與即時價分離 — VERIFIED_EXISTING + 診斷補強
- 原已正確：e/f 比 g（0.05pp）通過後才 z/f 重算，不拿 z 比舊 g。
- 補強：低價精度診斷 `precision_limited`，不放寬容差。
- 測試：`test_g_snapshot_then_z_breakout`（e=102,f=100,g=2,z=104→+4.0000%）、
  `test_low_price_precision_diagnostic_no_widening`。通過。

### P1-3 時間同步 — CONFIRMED_BUG，PARTIAL 已修
- 原缺陷：o 代替 z、成交-iNAV 時間差未查、時間倒退未處理、
  HTTP 接收時間未分開保存。
- 修法：z 為唯一成交證據、o/y 只記錄；分別保存 inav/quote/
  http_received/quote_received/last_verified；報價時間標
  `trade_time_semantics=unverified`；`trade_inav_max_diff_seconds=60`
  僅適用語意已驗證成交時間；未來報價 anomaly、iNAV 倒退 anomaly。
- 測試：`test_verified_trade_inav_diff_and_future`、
  `test_time_regression_anomaly`。通過。
- 剩餘：TWSE `t` 語意未確認前時間差檢查不適用真實來源（刻意保守）。

### P1-4 時效與告警資格 — CONFIRMED_BUG，已修
- 原缺陷：邊界用 `>`，120 秒仍 ok、600 秒仍 delayed。
- 修法：`<120 ok / 120–<180 delayed / ≥180 禁正式告警 / ≥600 stale`
  （server.py:789、:1505）；`delayed_alert_enabled=false` 獨立開關；
  無效資料不告警/不解鎖/不計恢復；記錄 `freshness_loss`。
- 測試：`test_freshness_boundaries`、`test_delayed_alert_switch_default_off`。

### 六、覆蓋率 — CONFIRMED_BUG，PARTIAL 已修
- 原缺陷：驗證計畫可超預算、低優先餓死、明細不足、未分 tse/otc、
  下市不退場、fixture 多回 quotes 灌水。
- 修法：計畫封頂（:920）、輪替保留 20 + 600 秒飢餓晉升、只認本輪
  請求代號（:1482）、`coverage_detail` 進快照與摘要、分母用 universe、
  缺席標 inactive、<98% degraded、<90% 系統通知含去重與恢復。
- 測試：`test_coverage_detail_and_denominator`、
  `test_plan_cap_and_anti_starvation`。通過。
- 誠實數字：預設預算 240 檔/分鐘，375 檔驗證覆蓋 64%、500 檔 48%，
  輪替約 2–3 分鐘掃完，非每分鐘全驗證。原始目標尚未達成，已明示。

### 七、告警狀態機 — PARTIAL，已修
- VERIFIED_EXISTING：首次直達 urgent 一則、升級不受冷卻、expansion
  以最後通知幅度為基準、反向立即、跨日獨立。
- 原缺陷：同快照重複計恢復、無效不歸零恢復計數、影子污染正式表。
- 修法：`observation_id` 去重（:1515）、無效/缺席歸零不解鎖、影子
  隔離、delivery_state 五態。測試三項新增皆通過。

### 八、Telegram Outbox — CONFIRMED_BUG，已修
- 關鍵缺陷：事件過期後行情仍突破→整天不通知。
- 修法：`_delivery_recovery_events()`（:1695）以當前有效行情補發；
  sending 卡死回收標 uncertain；401/403/404 永久失敗；200 ok=false
  解析 retry_after；群組遷移；跨日過期；截斷上限；條件式 claim；
  速率 ≤15 則/分鐘。測試含規格 09:10–09:20 情境，皆通過。
- 剩餘：exactly-once 不保證，崩潰情境可能重複一則。

### 九、排程/交易日/健康 — PARTIAL，已修
- VERIFIED_EXISTING：60 秒 monotonic 跳拍、Asia/Taipei、時段與摘要去重。
- 原缺陷：HTTP timeout 下限可超 deadline、SQLite connect 30 秒超預算、
  摘要未標收盤不完整、健康缺模式/sender/磁碟。
- 修法：timeout 貼齊 deadline、busy_timeout 夾限、摘要標示（:1945）、
  健康含 mode/coverage/db_writable/disk_low/sender/loop_age/outbox/版本。
- 測試四項新增皆通過。

### 十、SQLite/容量/復原 — PARTIAL，已修
- VERIFIED_EXISTING：參數化 SQL、WAL、Backup API、integrity_check、實例鎖。
- 原缺陷：migrate 每次寫入、保留 30 天無 dry-run、歷史查詢無上限、
  分頁可崩潰、磁碟滿仍 ready。
- 修法：schema 最新唯讀跳過、遷移交易化、原始保留 90 交易日、
  `prune(dry_run=True)`、WAL checkpoint、備份輪替 14、history LIMIT
  1000、分頁夾限、disk_low ready=false。測試通過。
- 未做：舊資料彙整、部署層日誌上限、sender 執行緒 watchdog。

### 十一、Oracle 部署與重試程式 — PARTIAL
- 額度重新查證（官方文件，2026-12-13）：A1 每月 1,500 OCPU 小時 +
  9,000 GB 小時（總計 2 OCPU/12GB）、E2.1.Micro 最多 2 台、磁碟合併
  200GB、egress 10TB/月、閒置回收條件。Public IPv4 明文價格未查到，
  部署後以 Cost Analysis 驗證。五層次僅「額度允許」達成。
- 重試程式強化：opc-retry-token 持久化、429/5xx 退避、免費 Shape
  白名單斷言、孤兒 Boot Volume 警告不自動刪、同名檢查防重複、
  state 原子寫入。mock 測試 16 項全過；同步至運行版後實跑一次，
  真實 API 回容量不足 exit 2，契約不變。
- 剩餘：主機未開成（容量），真機部署/費用驗證未執行。

### 十二、Watchdog 與安全部署 — PARTIAL
- watchdog.yml 重寫：workflow_dispatch、最小健康端點、不回顯 Secret、
  休市不誤報、disabled/shadow 不誤判、去重與恢復通知、429 處理；
  PyYAML 解析與邏輯模擬 7 情境通過。仍因 Workflows 權限未進 repo，
  手動加入 main 步驟已寫於檔首。
- systemd：StartLimit 移至 [Unit]（原誤放 [Service] 無效）、
  Restart=on-failure（刻意：維護停機不自動重啟；原 test_35 斷言同步
  更新）、hardening 全套、ReadWritePaths 涵蓋資料與備份目錄；
  systemd-analyze verify rc=0。Docker 非 root、唯讀根、host 端綁
  127.0.0.1、機密走 env_file。未實建/未真機驗證。

## 測試總覽
selftest OK；unittest 70 項全過（原 38 + 新增 32）；OCI 重試 mock
16 項全過；效能模擬見 TEST_REPORT.md。真實 TWSE/Telegram/Oracle
真機測試未執行（授權與容量未備），不冒充。
