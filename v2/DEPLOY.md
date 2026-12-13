# 部署總覽（v2.1）

主要方案：Oracle Cloud Always Free，完整步驟見
[DEPLOY_ORACLE.md](DEPLOY_ORACLE.md)。本文件說明其他選項與切換規則。

## 部署選項
| 方案 | 成本 | 備註 |
|---|---|---|
| Oracle Always Free A1.Flex 1 OCPU/2GB | US$0（額度內） | 首選；可能無容量、可能閒置回收 |
| 自有 VPS | 約 NT$150–300/月 | 穩定；需使用者同意付費 |
| Fly.io（fly.toml） | 約 US$2–5/月 | min_machines_running=1；需同意付費 |
| Render（render.yaml） | 免費版會睡覺 | 不適合當監控主機 |
| Docker（Dockerfile / docker-compose.yml） | 依主機 | 容器只綁 127.0.0.1:8765 |

未經使用者明確同意，不得開通任何付費服務。

## 正式切換檢查（單一 active monitor）
上線前逐項確認，避免重複通知：
- [ ] v1（GitHub Actions）是否仍在發 Telegram 通知 → 停用其通知或排程
- [ ] 過渡期每 10 分鐘巡查是否仍執行 → 正式上線後停用
- [ ] 每日摘要是否重複（過渡期 13:40 總結 vs v2.1 內建摘要）→ 只留一個
- [ ] 不同主機是否共用同一 Telegram Bot → 同一時間只允許一台發市場告警
- [ ] 舊 Token 已撤銷，新 Token 只存在主機環境變數與 GitHub Secrets
- [ ] `live_fetch_enabled` 啟用依據已記錄在 DATA_SOURCE_POLICY.md

保留 v1 程式與 v2 分支作回滾；回滾時先停 v2.1 服務，再啟用舊監控，
不可兩邊同時對同一群組發市場告警。

## systemd watchdog timer 範例
```ini
# /etc/systemd/system/etf-monitor-watchdog.service
[Unit]
Description=ETF monitor local watchdog
[Service]
Type=oneshot
ExecStart=/bin/bash /opt/etf-monitor/v2/scripts/watchdog.sh
```
```ini
# /etc/systemd/system/etf-monitor-watchdog.timer
[Unit]
Description=Run ETF monitor watchdog every minute
[Timer]
OnBootSec=2min
OnUnitActiveSec=1min
[Install]
WantedBy=timers.target
```
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now etf-monitor-watchdog.timer
```
