# Oracle Cloud Always Free 部署指南（v2.1）

查證日期：2026-12-13。Oracle 額度可能變動，部署前請重查官方文件：
https://docs.oracle.com/en-us/iaas/Content/FreeTier/resourceref.htm

> ⚠️ 兩個前提：
> 1. **資料來源授權未確認**（見 DATA_SOURCE_POLICY.md）。`live_fetch_enabled`
>    預設 false；未取得授權前不要啟用正式擷取。
> 2. **免費主機可能被回收**，本文件不承諾絕對永久在線。必須搭配外部監控、
>    每日備份與本文件的重建程序。

## 免費額度（官方現行數字）

| 項目 | Always Free 額度 |
|---|---|
| VM.Standard.A1.Flex | 每月前 1,500 OCPU 小時 + 9,000 GB 小時，等同**總計 2 OCPU / 12 GB**（舊教學的 4 OCPU / 24 GB 已不適用） |
| VM.Standard.E2.1.Micro | 最多 2 台，每台 1/8 OCPU、1 GB RAM |
| Boot + Block Volume | 合併總量 200 GB；單台 boot volume 最小 47 GB |
| Object Storage | 標準/低頻/封存合計 20 GB |
| 出站流量 | 每月前 10 TB 免費，超額收費 |
| VCN | 2 個 |
| Monitoring | 5 億 ingestion、10 億 retrieval datapoints |
| Notifications | 每月 100 萬 HTTPS、1,000 封 email |

- 本專案建議規格：**A1.Flex 1 OCPU / 2 GB RAM、50 GB Boot Volume**，
  在免費額度內，目標每月 US$0。A1 shape 最低記憶體 1 GB，2 GB 可行。
- Always Free 資源**只能建在 Home Region**，Home Region 註冊時選定、
  事後不能更改，申請帳號時要選對（建議選離台灣近、A1 有容量的區域）。
- A1 可能出現 "out of host capacity"（Home Region 暫時無免費容量）：
  換 availability domain 或稍後重試；官方不保證開得出來。
  若長期開不出來，可評估 E2.1.Micro（1 GB RAM，需實測效能；本服務
  記憶體上限設 512 MB，理論上可行但餘裕小），**不可自動切換付費方案**。
- 公網 IP 與 NSG：未查到官方明文價格，部署後以 Cost Analysis 驗證 $0，
  不要假設官方保證免費。
- 區分試用與免費：Free Trial 是 US$300 / 30 天點數，到期回收；
  Always Free 無期限（帳號存續期間）。**試用期就按 2 OCPU / 12 GB 以內開**，
  超過且未升級，試用結束後全部 A1 會被停用、30 天後刪除。
- 閒置回收：7 天內 CPU 第 95 百分位 <20%、網路 <20%、記憶體 <20%
  （A1）同時成立，實例可能被回收。1 OCPU/2 GB 的記憶體 20% 僅 0.4 GB，
  較容易跨過門檻，但不保證不回收。**禁止用無意義負載規避回收政策。**
- 帳號閒置 30 天以上可能被視為 abandoned 而停權，定期登入 Console。

## 步驟一：申請帳號
1. 到 oracle.com/cloud/free 註冊，選 Home Region（不可更改，慎選）。
2. 信用卡僅供身分驗證；未升級 Pay As You Go 前官方稱不扣款。
3. 註冊後到 Billing → Budgets 建一個 US$1 預算警示，任何費用立刻通知。

## 步驟二：建立主機
1. Compute → Instances → Create Instance。
2. Image：Ubuntu 24.04 LTS（ARM64，Always Free eligible）。
3. Shape：VM.Standard.A1.Flex，1 OCPU、2 GB RAM。
4. Boot Volume：50 GB。
5. SSH 金鑰：上傳你自己的公鑰（私鑰只留在你的電腦，
   **不要貼進任何 AI 對話或文件**）。
6. 網路：建 VCN 與 public subnet；NSG/安全清單只開 SSH 22
   （建議限你的 IP），**不要開 8765**。
7. 建立後記下公網 IP，以 Cost Analysis 確認費用 $0。

## 步驟三：SSH 與基本安全
```bash
ssh ubuntu@<公網IP>
sudo apt update && sudo apt upgrade -y
sudo apt install -y python3 git ufw
sudo ufw allow OpenSSH && sudo ufw enable
# 停用 root 密碼登入（確認金鑰登入可用後再做）
sudo sed -i 's/^#\?PasswordAuthentication.*/PasswordAuthentication no/' /etc/ssh/sshd_config
sudo sed -i 's/^#\?PermitRootLogin.*/PermitRootLogin no/' /etc/ssh/sshd_config
sudo systemctl restart ssh
```

## 步驟四：安裝程式
```bash
sudo git clone -b v2.1-stability-hardening \
  https://github.com/yoyo3316/taiwan-etf-premium-monitor.git /opt/etf-monitor
cd /opt/etf-monitor
sudo bash v2/scripts/install-oracle.sh
```
安裝腳本會：建 `etfmon` 使用者與目錄、複製程式、建環境變數範本
（已存在不覆蓋）、裝 systemd unit、設定 UFW 只開 SSH、啟用服務。
可重複執行，不覆蓋資料庫、不刪備份。

## 步驟五：設定 Telegram（部署前先撤銷舊 Token）
1. 先在 Telegram 找 @BotFather 撤銷曾曝光的舊 Token，產生新 Token。
2. 編輯環境變數檔（值只寫在這裡，不要貼進對話）：
```bash
sudo nano /etc/etf-monitor/etf-monitor.env
sudo chmod 600 /etc/etf-monitor/etf-monitor.env
```
填入 `TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`、`DASHBOARD_TOKEN`
（自訂一組長隨機字串）、`DASHBOARD_URL`（私人存取位址，可留空）。
3. 確認 `v2/config.json` 的 `live_fetch_enabled`：取得資料授權前維持
   `false`；取得後改 `true` 並在 DATA_SOURCE_POLICY.md 記錄依據。

## 步驟六：啟用與驗證
```bash
sudo systemctl enable --now etf-monitor
sudo systemctl status etf-monitor
curl -s http://127.0.0.1:8765/health/live
curl -s http://127.0.0.1:8765/health/ready
sudo journalctl -u etf-monitor -f
```
- `/health/live` 回 `{"ok": true}` 表示程序存活。
- `/health/ready` 在休市/待機應為 200；盤中抓取正常也應為 200，
  來源故障或資料過舊回 503。
- 本機 watchdog timer（程序卡死才重啟，來源故障只記錄）：
```bash
sudo cp v2/scripts/watchdog.sh /opt/etf-monitor/v2/scripts/
# 依 DEPLOY.md 的 timer 範例建立 etf-monitor-watchdog.timer（每分鐘）
```

## 步驟七：手機私人存取儀表板
不要公開 8765。免費方案擇一：
- **SSH 通道**（最簡單）：手機 SSH app 建 tunnel 到主機 127.0.0.1:8765。
- **Tailscale/WireGuard VPN**：主機與手機加入同一私人網路，
  用 VPN IP 開儀表板（仍需 DASHBOARD_TOKEN）。
- **HTTPS 反向代理 + 認證**：只轉發儀表板路徑並強制認證；
  若要給 GitHub watchdog 用，只轉發 `/health/ready` 最小資訊。

## 備份與還原
```bash
sudo bash v2/scripts/backup.sh     # SQLite Backup API，保留 14 份
sudo bash v2/scripts/restore.sh /var/backups/etf-monitor/monitor-YYYYMMDD-HHMMSS.db
```
建議 cron 每日 14:00 備份，並把備份同步到 Oracle Object Storage
（20 GB 免費額度內）或下載到本機；只放在同一台主機不算備份。

## 升級與回滾
```bash
sudo bash v2/scripts/update.sh v2.1-stability-hardening
```
更新腳本會先備份 DB、跑 selftest、重啟並健康檢查；失敗時依輸出提示
回滾（切回舊分支 + restore 備份）。v1（main）與 v2 分支保留不刪。

## 主機被回收後的重建
1. 依步驟二重建主機（同 Home Region；A1 無容量就重試或換 AD）。
2. 依步驟三、四安裝；從 Object Storage/本機取回最新備份。
3. `restore.sh` 還原 DB；重新填環境變數檔（Token 不在備份裡）。
4. 驗證 /health/ready 與 Telegram 測試（test_notify 預設關閉，
   需暫時開啟並用認證呼叫，或等下一次真實事件）。
5. 確認只有一台 active monitor 在發通知，舊主機若復活要先停服務。

## 外部監控
- GitHub Actions watchdog（`.github/workflows/watchdog.yml`）：
  schedule 必須在預設分支 main 才執行；需 Secrets：
  `DASHBOARD_URL`（只暴露 /health/ready 的公開位址）、
  `TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`。排程可能延遲，只作輔助。
- 或用 Oracle Monitoring + Notifications（免費額度內）監控主機指標；
  但主機整台被回收時，同帳號監控也可能失效，建議至少保留一個
  Oracle 外部的獨立監控。

## 費用檢查清單
- [ ] A1 總量 ≤ 2 OCPU / 12 GB（本專案 1 OCPU / 2 GB）
- [ ] Boot+Block Volume 總量 ≤ 200 GB（本專案 50 GB）
- [ ] 未建立付費 Load Balancer、NAT Gateway 等非免費資源
- [ ] Budget 警示已設；Cost Analysis 每月確認 $0
- [ ] 試用點數到期前，確認所有資源都在 Always Free 額度內
