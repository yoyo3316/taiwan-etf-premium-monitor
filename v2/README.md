# ETF 折溢價監控 v2 — 常駐服務版

> v1（`main`）保持不動。本分支 `v2-persistent-monitor` 是重構後的常駐服務，
> 目標是解決 v1「GitHub Actions 排程幾乎不跑、跑了也常在盤後才跑」的根本問題。
> **切換正式環境前，請先在測試環境跑一個完整交易日，並完成 Telegram 測試。**

## 根本原因（2026-12-10 實測，有證據）

| # | 問題 | 證據 |
|---|------|------|
| 1 | **GitHub Actions cron 不是即時排程**：每 5 分鐘的排程，實際每天只跑 3–4 次，約 93% 的預期執行從未發生；跑的時間也常落在盤後甚至半夜（例如 2026-12-09 18:42 UTC = 台北 12-10 02:42） | GitHub Actions API：最近 100 次執行中，每個交易日只有 3–4 次；總計 412 次（2025-07 至 2026-12，約 100 個交易日，預期約 5,700 次） |
| 2 | **失敗就靜悄悄**：2026-12-09 12:03 UTC 的執行在 `Run monitor` 步驟失敗（10 秒），快照步驟直接 skipped，沒有重試、沒有任何警告 | 該次執行 jobs API：`Run monitor: failure`，`Commit snapshot: skipped` |
| 3 | **用 git commit 當資料庫**：每次執行都要 pull --rebase + push 快照，併發／衝突就整輪作廢；儀表板讀的是 repo 檔案，更新頻率被 commit 綁住 | `monitor.yml` commit 步驟；git log 每天只有 2–4 個 `chore(data)` commit |
| 4 | **休市日清單過期**：v1 備援清單只到 2026-10-12，2027 年完全沒有；TWSE 休市 API（`holidayList`）實測 2026-12-10 回空字串，v1 只能靠備援清單 | 實測 `curl` 回空；v1 `market_hours.py` `_FALLBACK_HOLIDAYS` |
| 5 | **Streamlit 儀表板會休眠**：Streamlit Community Cloud 免費版閒置會休眠／冷啟動，網址實測回 303，需手動喚醒 | 2026-12-10 實測 `https://yoyo3316-...streamlit.app` 回 303 |

**公式本身是正確的**：折溢價 =（市價/預估淨值 − 1）×100%，與 TWSE 官方 `g` 欄交叉驗證（誤差 >0.05pp 標 anomaly、不通知），2026-12-10 實測 375 檔、延遲 1.4 秒，樣本 00400A 官方 0.09% vs 自算 0.0893% 一致。**不需要修公式，要修的是執行環境。**

## v2 架構

```
TWSE all_etf.txt (官方, 每 20 秒)
        │  retry x4 指數退避, timeout 15s
        ▼
v2/server.py  (stdlib only, 無需 pip)
  ├─  poll loop: 08:50–13:30 每 20 秒, 其餘每 5 分鐘巡一次, 休市日睡覺
  ├─  單一實例鎖 / heartbeat.json / SQLite (ticks 保留 30 天, 日統計永久)
  ├─  Telegram: 重試 x3, 單向鎖定, 擴大 +1pp 且冷卻 30 分鐘才再通知,
  │   回到正常區間發恢復通知, ≥5% 列為 urgent
  └─  儀表板 :8765 (深色, 手機可用, 自動更新, 走勢圖, CSV 匯出)
        │  /health
        ▼
watchdog.yml (GitHub Actions, 每 15 分鐘, 獨立於主程式)
  └─ 心跳 >10 分鐘未更新或連不上 → Telegram 警告
```

## 與 v1 的差異

| 項目 | v1 | v2 |
|---|---|---|
| 執行方式 | GitHub Actions 每 5 分鐘（實際每天 3–4 次） | 常駐程序，盤中每 20 秒 |
| 資料儲存 | git commit `data/latest.json` | SQLite + `latest.json` 快照 |
| 儀表板 | Streamlit Cloud（會休眠） | 內建 `:8765`，隨服務一起跑 |
| 失敗處理 | 失敗即整輪作廢、無警告 | 重試＋退避＋錯誤表＋獨立 Watchdog |
| 休市日 | 備援清單到 2026-10-12 | 內含完整 2027 年清單（TWSE 116 年公告） |
| 通知 | 觸發一次、無冷卻／擴大再通知 | 冷卻 30 分鐘、擴大 +1pp 再通知、恢復通知、urgent 分級 |
| 部署 | 無 | Docker / docker-compose / systemd / Fly.io / Render（見 DEPLOY.md） |

## 快速開始（本機測試）

```bash
python3 v2/server.py --selftest        # 離線邏輯測試
python3 v2/server.py --once --no-notify # 抓一次 TWSE 實況（現在盤後會顯示 stale，正常）
# 有 Telegram token 時：
export TELEGRAM_BOT_TOKEN=... TELEGRAM_CHAT_ID=...
python3 v2/server.py --test-notify
python3 v2/server.py --serve           # 儀表板 http://127.0.0.1:8765/
```

## 設定

`v2/config.json`：門檻（預設 ±3%）、輪詢 20 秒、冷卻 1800 秒、擴大 1pp、urgent 5%。
環境變數：`TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`、`DASHBOARD_URL`、
`DASHBOARD_TOKEN`（測試通知需帶 `?token=`）、`ETF_DATA_DIR`、`ETF_CONFIG`。
**Token 絕對不要寫進 repo**，只放環境變數或 GitHub Secrets。

## 部署

見 [v2/DEPLOY.md](v2/DEPLOY.md)。首選：Oracle Cloud Always Free VM（免費、24/7 不休眠）
或自有 VPS + `docker-compose`；Fly.io 約 US$2–5/月；Render 免費版會休眠，**不建議**。
部署後把儀表板網址填進 GitHub repo Variables `DASHBOARD_URL`，Watchdog 才會監控它。

## 尚未解決／需要你配合的事

1. **Telegram Token**：在 GitHub Secrets 裡，Muse 讀不到。部署 v2 後請提供
   `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID`（安全方式），才能測試通知是否真的送達。
2. **正式部署需要你登入雲端平台**（Oracle / Fly.io / Render 帳號），Muse 不能代你開帳號。
   程式、Dockerfile、systemd、部署文件都已備好，照 DEPLOY.md 約 20–30 分鐘可完成。
3. **沒有第二個官方 iNAV 來源**：TWSE `all_etf.txt` 是唯一覆蓋全部 ETF 的官方盤中
   預估淨值來源。v2 的備援是重試＋標示過期的上一筆快照，**絕不用昨日淨值或
   價格來源冒充 iNAV**，過期資料不發告警。這是資料正確性的硬限制，不是程式 bug。
4. **盤中實測尚未完成**：2026-12-10 測試時是盤後（22:09），375 檔皆為 stale，
   屬預期行為。第一個完整交易日的盤中驗證（09:00–13:30）仍待執行。
5. **成本**：Oracle/VPS 方案約 NT$0（Always Free）或 VPS 約 NT$150–300/月；
   Fly.io 約 US$2–5/月。皆不含 Muse 本身費用。未經你同意，不會開通任何付費服務。
