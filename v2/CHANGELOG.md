# Changelog

## v2.2.0 — production readiness（分支 v2.2-production-readiness）

> 狀態：程式與離線測試完成。授權未取得（`live_fetch_enabled=false`）、
> Oracle 主機未開成，尚未部署、尚未上線。判定 CONDITIONAL PASS。

### 模式與開關
- 執行模式明確化：`disabled`／`fixture`／`shadow`／`active`。
- 正式擷取與正式通知改為獨立開關（`live_fetch_enabled`／
  `notify_enabled`），另有 `shadow_mode`、`delayed_alert_enabled`；
  出廠預設全部關閉，未授權前不抓真實行情、不發正式通知。
- 未授權前禁止真實影子監控（shadow 抓真實行情同屬自動化擷取）。

### 文件與查證（2026-12-13）
- DATA_SOURCE_POLICY.md：重新查證 TWSE 使用條款、MIS 使用規範、
  TPEx 網站使用條款、TWSE OpenAPI、政府資料開放平臺授權、
  TWSE Data E-Shop；結論維持未授權，新增啟用條件、各入口封鎖清單，
  以及 P0-1 舊路徑盤點（main／v2-persistent-monitor 的排程
  workflow、Streamlit、scripts 仍可能自動擷取，停用待使用者同意）。
- DEPLOY_ORACLE.md：重新查證 Oracle Always Free 官方額度
  （A1 總額度 2 OCPU／12 GB），區分五個層次（額度允許／主機建立／
  服務部署／真機測試／Cost Analysis US$0）；新增 P0-4 單一 active
  monitor 跨主機切換、停用與回復程序。
- SECURITY.md：憑證管理、Token 撤銷重發操作說明（使用者本人執行）、
  儀表板私人存取、外部 watchdog 最小資訊、systemd hardening 說明。
- 新增 KNOWN_LIMITATIONS.md 與 ACCEPTANCE_CHECKLIST.md
  （五交易日影子監控驗收標準）。
- README.md 更新至 v2.2（模式、獨立開關、現況與限制連結）。

### 程式與部署修正（詳見 REVIEW_REPORT.md）
- P0-1 擷取封鎖守衛、notify 獨立開關、影子隔離、健康模式標示。
- P0-2 憑證遮蔽 redact()；Git 歷史秘密掃描無命中（447 commits）。
- P0-3 update.sh 預設改本分支、安全更新與自動相容回復。
- P1 公式顯示精度、時間同步、時效邊界、覆蓋率防飢餓、狀態機
  恢復去重、outbox 過期後 delivery_recovery、排程 deadline、
  SQLite 保留/dry-run、systemd hardening、watchdog 重寫、
  OCI 重試程式 idempotency/退避/白名單。
- 測試：selftest OK；unittest 70 項全過（原 38 + 新增 32）；
  OCI 重試 mock 16 項全過。效能模擬見 TEST_REPORT.md。

## v2.1.0 — stability hardening（分支 v2.1-stability-hardening）

### P0 修正
- 取消 09:15 後無條件使用檔案價的 fail-open：任何時段，未驗證當日成交價
  的 ETF 一律不發市場告警（`unverified` / `no_trade`）。
- 即時報價部分失敗逐檔標記 `unverified`，不再因其他 ETF 成功而被視為已驗證。
- 驗證範圍擴大：檔案價突破 → 已鎖定 → 接近門檻（≥2%）→ 輪替，
  修正「檔案價未突破、即時價已突破」的漏報。
- 官方折溢價 g 缺失標記驗證資訊不足，不再默默通過。
- 60 秒固定節拍排程（monotonic clock），取消 20 秒輪詢與完成後 sleep 漂移。

### 資料品質
- Decimal 折溢價計算；NaN/Infinity/零/負值/未來時間戳/錯誤日期攔截。
- 狀態機：ok / delayed（>120s）/ stale（>600s）/ missing / anomaly /
  no_trade / unverified / source_error / market_closed；>180s 不發新告警。
- 覆蓋率監控：<98% degraded、<90% 系統異常通知；ETF 名單快取，
  不寫死檔數；空陣列/零檔/格式錯誤視為來源故障。
- 主來源故障保留最後快照並標示過期，禁止用舊快照告警；恢復後重新驗證。

### 告警與通知
- 告警狀態機：first_breach / urgent_upgrade（不受冷卻限制）/ expansion
  （+1pp 且 30 分鐘）/ recovery（連續 2 筆 <2.8%）/ direction_reversal；
  每交易日獨立狀態；無效資料不解除鎖定；影子模式不動正式狀態。
- SQLite transactional outbox + 獨立 sender：429 retry_after、指數退避、
  事件過期、大量突破合併通知、Telegram 限流間隔。
- 系統異常/恢復通知與市場通知分離；13:40 摘要僅交易日、去重、
  統計事件數而非資料筆數。

### 基礎設施
- 請求預算（每分鐘上限）、429 Retry-After、斷路器、回應大小上限、
  TLS 驗證、請求次數統計；不輪替 IP 或用代理規避限制。
- SQLite WAL + busy_timeout + 索引 + schema version/遷移 + Backup API 備份
  + integrity check；latest/heartbeat 原子寫入；相同快照不重複寫入。
- /health/live、/health/ready（最小公開資訊）、/health（需認證）；
  異常回 503，休市不誤判。
- 儀表板 API Bearer 認證、XSS 跳脫、CSV 公式注入防護、no-store、
  分頁看全部 ETF、盲區與覆蓋率顯示；測試通知 API 預設關閉。
- 所有改狀態入口（--serve / --once / --backup）共用單實例鎖。
- 2026-12-25 休市入備援行事曆；手動休市/交易日覆寫（颱風等）。
- `live_fetch_enabled` 預設 false（資料來源授權未確認，見 DATA_SOURCE_POLICY.md）。

## v2.0（分支 v2-persistent-monitor，commit e3039d1）
- 常駐服務、20 秒輪詢、即時價格對照（僅突破候選）、Telegram 鎖定/冷卻/恢復、
  SQLite、儀表板、Docker/systemd/Fly/Render 部署檔。
