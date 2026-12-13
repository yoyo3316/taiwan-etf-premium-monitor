# 台灣 ETF 盤中折溢價監控 v2.2

盤中每 60 秒監控全部台灣上市及上櫃 ETF 的折溢價，有效突破門檻時透過
Telegram 立即通知。**只監控與通知，不下單、不串接券商交易權限。**

> **現況（2026-12-13）**：資料來源授權未取得，`live_fetch_enabled=false`，
> 正式擷取封鎖中；Oracle A1 主機因大阪（ap-osaka-1）容量不足尚未開成，
> 每 10 分鐘自動重試中，服務尚未部署。過渡期本機巡查仍在跑。
> 細節見 [DATA_SOURCE_POLICY.md](DATA_SOURCE_POLICY.md)、
> [DEPLOY_ORACLE.md](DEPLOY_ORACLE.md)、[KNOWN_LIMITATIONS.md](KNOWN_LIMITATIONS.md)。

## 執行模式與獨立開關

| 模式 | 意義 | 抓真實行情 | 發正式通知 |
|---|---|---|---|
| `disabled` | `live_fetch_enabled=false`（預設）：只維持心跳與儀表板，拒絕真實 HTTP | 否 | 否 |
| `fixture` | 測試注入合成資料（fixtures／mocks） | 否 | 否 |
| `shadow` | 影子監控：計算並記錄 `shadow_events`，不動正式告警狀態、不發正式通知 | 視授權 | 否 |
| `active` | 正式監控與通知 | 是 | 是 |

開關彼此獨立，不要用一個開關推定另一個：

- `live_fetch_enabled`：是否允許抓取正式行情。預設 `false`；改 `true`
  前必須滿足 DATA_SOURCE_POLICY.md 的啟用條件（書面授權或合規管道）。
  環境變數 `LIVE_FETCH_ENABLED=1` 也會啟用，部署時須確認未誤設。
- `notify_enabled`：是否發正式 Telegram 通知，與擷取開關獨立
  （可抓取不通知、或停通知不停監控）。出廠設定為關閉。
- `shadow_mode`：影子模式。**未授權前不得以 shadow 抓真實行情**，
  那同樣是條款禁止的自動化擷取；shadow 驗證只能用合成或已授權資料。
- `delayed_alert_enabled`：延遲資料是否告警，預設 `false`（延遲只記錄）。
- `test_notify_enabled`：測試通知 API，預設 `false`。

## 核心規則

- 折溢價 (%) =（成交價 ÷ 盤中預估淨值 − 1）× 100%，以 Decimal 計算，
  門檻以未四捨五入值判定：溢價 ≥ +3%、折價 ≤ −3%、|折溢價| ≥ 5% 為 urgent。
- 市場告警必須同時滿足：`status=ok` 且已驗證當日成交價。
  開盤前與尚未成交 ETF 的檔案市價仍是昨日收盤價，**永遠不拿來告警**，
  也沒有 09:15 後的 fail-open。
- 即時價格驗證優先序：檔案價已突破 → 已鎖定告警中 → 接近門檻（|折溢價| ≥ 2%）
  → 其餘輪替。儀表板顯示驗證覆蓋率與輪替掃描週期，未驗證範圍就是監控盲區，
  不宣稱全市場每分鐘都已驗證。
- 資料延遲（>120 秒）、過期（>600 秒）、官方折溢價缺失或交叉驗證誤差
  >0.05pp、未來時間戳、日期錯誤，一律不發市場告警。
- 告警經 SQLite transactional outbox 由獨立執行緒送出 Telegram，
  發送失敗不阻塞行情；事件有時效，過期不補發舊警報。
- 監控能力下降（抓取連續失敗、覆蓋率 <90%、超過 180 秒無有效行情）時
  主動發系統異常通知，而不是靜默漏報。

## 排程（Asia/Taipei）

| 時段 | 行為 |
|---|---|
| 休市日 | 停止行情抓取，只維持心跳 |
| 00:00–08:50 | 待機 |
| 08:50–09:00 | 預熱與交易日檢查，禁止市場告警 |
| 09:00–13:30 | 每 60 秒固定節拍監控（monotonic clock，不漂移、不重疊） |
| 13:30 後 | 最後收盤快照 |
| 13:40 | 交易日摘要（僅交易日，事件 ID 去重） |

## 資料來源授權（重要）

`live_fetch_enabled` 預設 **false**。TWSE／MIS／TPEx 使用條款禁止未經同意的
自動化下載，本專案尚未取得書面授權；公開可存取、免登入、私人、非商業、
低頻都不構成授權。授權證據、封鎖清單、舊路徑盤點與啟用條件見
[DATA_SOURCE_POLICY.md](DATA_SOURCE_POLICY.md)。取得授權並記錄依據後，
才可啟用正式擷取與真實影子監控；在此之前開發測試使用 fixtures／mocks。

## 快速開始（本機）

```bash
python3 v2/server.py --selftest
python3 -m unittest discover -s v2/tests -v
python3 v2/server.py --serve --host 127.0.0.1 --port 8765
```

正式部署（Oracle Always Free）見 [DEPLOY_ORACLE.md](DEPLOY_ORACLE.md)；
其他部署方式見 [DEPLOY.md](DEPLOY.md)；安全要求見 [SECURITY.md](SECURITY.md)；
上線驗收標準見 [ACCEPTANCE_CHECKLIST.md](ACCEPTANCE_CHECKLIST.md)。

## 設定

主要參數在 `config.json`（門檻、時效、覆蓋率、驗證預算、outbox 等，
預設值見檔案本身）。秘密只放環境變數：`TELEGRAM_BOT_TOKEN`、
`TELEGRAM_CHAT_ID`、`DASHBOARD_URL`、`DASHBOARD_TOKEN`、`ETF_DATA_DIR`、
`ETF_CONFIG`，範本見 `.env.example`。舊 Telegram Token 曾曝光，正式部署前
須由使用者本人經 BotFather 撤銷重發（見 SECURITY.md）。

## 已知限制

摘要見 [KNOWN_LIMITATIONS.md](KNOWN_LIMITATIONS.md)：60 秒輪詢漏報窗口、
輪替驗證盲區、Telegram 非 exactly-once、授權未取得、A1 容量與閒置回收、
GitHub Actions 排程不準時。
