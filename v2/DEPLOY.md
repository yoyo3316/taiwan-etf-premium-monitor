# 部署指南（v2）

目標：一個 24/7 不休眠的常駐主機，跑 `v2/server.py`，盤中每 20 秒抓 TWSE。

## 方案比較（2026-12-10 查核）

| 方案 | 月費 | 會休眠嗎 | 適合嗎 |
|---|---|---|---|
| **Oracle Cloud Always Free VM（Ampere, 1 OCPU/6GB）** | US$0 | 否 | ✅ 首選。免費額度永久，但需信用卡驗證、申請 Ampere 常缺貨，需排隊／換區域 |
| 自有 VPS（例如 Hetzner / Linode 最小方案） | 約 US$4–6 | 否 | ✅ 最省事可靠 |
| Fly.io（1 台常駐，`min_machines_running=1`） | 約 US$2–5 | 否（已設不縮到 0） | ✅ 次選，見 `v2/fly.toml` |
| Render 免費 Web Service | US$0 | **是，閒置 15 分鐘休眠** | ❌ 不適合監控；付費 Starter 約 US$7/月才不休眠 |
| Railway / 免費試用 | 試用額度用完即停 | — | ❌ 不適合長期 |
| GitHub Actions（v1 現況） | US$0 | 等同每天只跑 3–4 次 | ❌ 已證實不可靠 |
| Streamlit Community Cloud（儀表板） | US$0 | 是，閒置休眠 | ❌ 只當備用儀表板 |

## 部署步驟（Oracle / VPS，Docker 方式，約 20 分鐘）

```bash
# 1. 在主機上
sudo apt update && sudo apt install -y docker.io docker-compose-plugin git
git clone https://github.com/yoyo3316/taiwan-etf-premium-monitor.git
cd taiwan-etf-premium-monitor && git checkout v2-persistent-monitor
# 2. 設定 secrets（不要 commit）
cat > .env <<'EOF'
TELEGRAM_BOT_TOKEN=<你的 bot token>
TELEGRAM_CHAT_ID=<你的 chat id>
DASHBOARD_URL=https://你的網域或IP:8765
DASHBOARD_TOKEN=<自訂一個隨機字串，測試通知用>
EOF
chmod 600 .env
# 3. 啟動（--env-file 讀 .env）
docker compose -f v2/docker-compose.yml --env-file .env up -d
docker logs -f etf-monitor-v2
# 4. 檢查
curl http://127.0.0.1:8765/health
# 5. 對外：用 Nginx/Caddy 反向代理 + HTTPS，或 Fly.io 內建 HTTPS。
#    儀表板是公開行情（無個人資料），但 /api/test-notify 需 DASHBOARD_TOKEN。
```

systemd（不用 Docker）方式：複製 `v2/etf-monitor.service` 到
`/etc/systemd/system/`，secrets 放 `/etc/etf-monitor.env`（chmod 600），
`systemctl enable --now etf-monitor`。

## 部署後檢查清單

- [ ] 交易日 09:00–13:30，`/health` 的 `heartbeat_age_seconds` < 60
- [ ] `/api/latest` 的 `valid` > 300（盤中有效檔數）
- [ ] `curl -X POST "http://host:8765/api/test-notify?token=..."` 收到 Telegram 測試訊息
- [ ] GitHub repo Variables 設定 `DASHBOARD_URL`，Watchdog 開始監控
- [ ] 故意停掉服務 15 分鐘，確認 Watchdog 發出警告，再恢復
- [ ] 觀察一個完整交易日，確認 20 秒更新、無重複通知

## 回滾

`main` 分支完全不動。v2 有問題時，停掉 v2 服務即可，v1 的 GitHub Actions
排程與 Streamlit 儀表板仍在（雖然慢，但至少有資料）。
