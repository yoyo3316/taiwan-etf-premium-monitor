# 台灣 ETF 盤中折溢價監控 v2.1

盤中每 60 秒監控全部台灣上市及上櫃 ETF 的折溢價，有效突破門檻時透過
Telegram 立即通知。**只監控與通知，不下單、不串接券商交易權限。**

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

`live_fetch_enabled` 預設 **false**。TWSE/MIS 使用條款禁止未經同意的自動化
下載，本專案尚未取得書面授權，詳見 [DATA_SOURCE_POLICY.md](DATA_SOURCE_POLICY.md)。
取得授權後才可將其改為 true（或設環境變數 `LIVE_FETCH_ENABLED=1`）啟用正式擷取；
在此之前服務只維持心跳與儀表板，開發測試使用 fixtures/mocks。

## 快速開始（本機）

```bash
python3 v2/server.py --selftest
python3 -m unittest discover -s v2/tests -v
python3 v2/server.py --serve --host 127.0.0.1 --port 8765
```

正式部署（Oracle Always Free）見 [DEPLOY_ORACLE.md](DEPLOY_ORACLE.md)；
其他部署方式見 [DEPLOY.md](DEPLOY.md)；安全要求見 [SECURITY.md](SECURITY.md)。

## 設定

主要參數在 `config.json`（門檻、時效、覆蓋率、驗證預算、outbox 等，
預設值見檔案本身）。秘密只放環境變數：`TELEGRAM_BOT_TOKEN`、
`TELEGRAM_CHAT_ID`、`DASHBOARD_URL`、`DASHBOARD_TOKEN`、`ETF_DATA_DIR`、
`ETF_CONFIG`，範本見 `.env.example`。

## 已知限制

- 一分鐘內出現又消失的短暫突破可能被輪詢漏掉，無法保證零漏報。
- 輪替驗證範圍內的 ETF，價格驗證週期長於一分鐘（儀表板有顯示）。
- Telegram 無法保證 exactly-once delivery；outbox 以唯一事件 ID 與
  持久化狀態盡量避免遺失與重複。
- Oracle Always Free 主機可能因閒置被回收，不能承諾絕對永久在線；
  需外部監控、備份與重建程序（見 DEPLOY_ORACLE.md）。
