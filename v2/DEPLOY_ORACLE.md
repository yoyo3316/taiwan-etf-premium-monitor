# Oracle Cloud Always Free 部署指南（v2.2）

查證日期：2026-12-13。Oracle 額度可能變動（A1 額度已由 4 OCPU／24 GB
降為 2 OCPU／12 GB），部署前請重查官方文件：
https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm
https://www.oracle.com/cloud/free/

> ⚠️ 兩個前提：
> 1. **資料來源授權未取得**（見 DATA_SOURCE_POLICY.md）。`live_fetch_enabled`
>    預設 false；未取得授權前不要啟用正式擷取，也不得真實影子監控。
> 2. **免費主機可能被回收**，本文件不承諾絕對永久在線。必須搭配外部監控、
>    每日備份與本文件的重建程序。

## 目前狀態（2026-12-13）

- Oracle 帳號已註冊，Home Region 大阪（ap-osaka-1），`etf-vcn` 已建。
- A1.Flex 1 OCPU／2 GB／50 GB 目標主機因大阪 **out of host capacity
  尚未開成**，每 10 分鐘自動重試中；開成後通知並部署。
- 服務尚未部署、未真機測試、未確認費用；過渡期本機巡查仍在跑。
- watchdog.yml 因 GitHub App Workflows 權限未進 repo，需手動加入 main。

## 五個層次（不得混淆）

| 層次 | 意義 | 目前狀態 |
|---|---|---|
| 1. 官方額度允許 | 目標規格在 Always Free 額度內 | ✅ 已查證（見下表） |
| 2. 主機實際建立 | A1 實例建立成功並可 SSH | ❌ 容量不足，重試中 |
| 3. 服務實際部署 | 程式安裝、systemd 啟用、健康端點正常 | ❌ 未部署 |
| 4. 真機測試通過 | 在該主機完成 ACCEPTANCE_CHECKLIST.md 驗收 | ❌ 未測試（且需先取得授權） |
| 5. Cost Analysis 確認 US$0 | Oracle Console 實際帳單為 0 | ❌ 未確認（主機未開成） |

「額度允許」不代表開得出來、部署得了或免費到底；對外回報時逐層說明，
不得以第 1 層代替其餘層次。

## 免費額度（2026-12-13 查證官方文件）

| 項目 | Always Free 額度 | 官方來源 |
|---|---|---|
| VM.Standard.A1.Flex | 每月前 1,500 OCPU 小時＋9,000 GB 小時，等同**總計 2 OCPU／12 GB**（可一台 2 OCPU 或兩台各 1 OCPU；舊教學 4 OCPU／24 GB 已不適用） | docs.oracle.com Always Free Resources |
| VM.Standard.E2.1.Micro | 最多 2 台，每台 1/8 OCPU、1 GB RAM、1 個公網 IP、最高 50 Mbps；多 AD 區域只能建在單一 AD | 同上（規格細節見 Free Tier 頁） |
| Boot＋Block Volume | 合併總量 200 GB；單台 boot volume 最小 47 GB | docs.oracle.com Always Free Resources |
| Volume Backup | 5 份 | Oracle Free Tier 頁 |
| Object Storage | Always Free 帳號標準／低頻／封存合計 20 GB、每月 50,000 次 API 請求（試用／付費帳號為各層 10 GB，口徑不同，部署時以 Console 顯示為準） | Oracle Free Tier 頁 |
| 出站流量（Egress） | 每月前 10 TB 免費，超額收費（起價 US$0.0085／GB） | oracle.com/cloud/free、cloud/networking |
| Public IPv4 | 官方文件說明可不指派公網 IP；未查到明文價格，**部署後以 Cost Analysis 驗證 $0**，不要假設官方保證免費 | docs.oracle.com Always Free Resources |
| VCN | 2 個（含 IPv4／IPv6）；NSG、安全清單、Internet Gateway 為 VCN 內建功能 | oracle.com/cloud/free |
| Ubuntu 映像 | Ubuntu 為 Always Free eligible 映像（A1 用 ARM64 版，如 Ubuntu 24.04 LTS）；確切版本以建立當下 Console 清單為準 | Oracle Free Tier 頁 |
| Monitoring／Notifications | Monitoring 5 億 ingestion、10 億 retrieval datapoints；Notifications 每月 100 萬 HTTPS、1,000 封 email | Oracle Free Tier 頁 |

- 本專案目標規格：**A1.Flex 1 OCPU／2 GB RAM、50 GB Boot Volume**，
  在免費額度內，目標每月 US$0（第 5 層仍須實際確認）。
- Always Free 資源**只能建在 Home Region**，Home Region 註冊時選定、
  事後不能更改。本專案 Home Region 為大阪（ap-osaka-1），
  A1 容量不足時只能在同區換 AD 或等待重試，不能換區開免費主機。
- A1 可能出現 "out of host capacity"：官方建議換 availability domain
  或稍後重試；官方不保證開得出來。若長期開不出來，可評估
  E2.1.Micro（1 GB RAM，需實測效能；本服務記憶體上限 512 MB，
  理論可行但餘裕小），**不可自動切換付費方案**，切換前須使用者同意。
- 可能收費的資源（避免建立或超額）：超過額度的 A1／Block Volume／
  Object Storage／Egress、付費 Load Balancer（免費僅 1 台 10 Mbps
  flexible LB 與 1 台 network LB）、NAT Gateway、超出免費份數的
  Volume Backup、付費映像授權、升級 Pay As You Go 後的超額用量。
  建立任何新資源前先確認其 Always Free 標示。
- 區分試用與免費：Free Trial 是 US$300／30 天點數，到期回收；
  Always Free 無期限（帳號存續期間）。**試用期就按 2 OCPU／12 GB
  以內開**，超過且未升級，試用結束後全部 A1 會被停用、30 天後刪除。
- 閒置回收：7 天內 CPU 第 95 百分位 <20%、網路 <20%、記憶體 <20%
  （A1）同時成立，實例可能被回收。**禁止用無意義負載規避回收政策。**
- 帳號閒置 30 天以上可能被視為 abandoned 而停權，定期登入 Console。

## 步驟一：申請帳號（已完成，保留供重建參考）
1. 到 oracle.com/cloud/free 註冊，選 Home Region（不可更改，慎選）。
2. 信用卡僅供身分驗證；未升級 Pay As You Go 前官方稱不扣款。
3. 註冊後到 Billing → Budgets 建一個 US$1 預算警示，任何費用立刻通知。

## 步驟二：建立主機（目前卡在 A1 容量，自動重試中）
1. Compute → Instances → Create Instance。
2. Image：Ubuntu 24.04 LTS（ARM64，Always Free eligible）。
3. Shape：VM.Standard.A1.Flex，1 OCPU、2 GB RAM。
4. Boot Volume：50 GB。
5. SSH 金鑰：上傳你自己的公鑰（私鑰只留在你的電腦，
   **不要貼進任何 AI 對話或文件**）。
6. 網路：使用已建的 `etf-vcn` 與 public subnet；NSG／安全清單只開
   SSH 22（建議限你的 IP），**不要開 8765**。
7. 建立後記下公網 IP，以 Cost Analysis 確認費用 $0（第 5 層）。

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
sudo git clone -b v2.2-production-readiness \
  https://github.com/yoyo3316/taiwan-etf-premium-monitor.git /opt/etf-monitor
cd /opt/etf-monitor
sudo bash v2/scripts/install-oracle.sh
```
安裝腳本會：建 `etfmon` 使用者與目錄、複製程式、建環境變數範本
（已存在不覆蓋）、裝 systemd unit 與本機 watchdog timer、
設定 UFW 只開 SSH、啟用服務。可重複執行，不覆蓋資料庫、不刪備份。

## 步驟五：設定 Telegram（部署前先撤銷舊 Token）
1. 先由使用者本人依 SECURITY.md 在 @BotFather 撤銷曾曝光的舊 Token，
   產生新 Token（AI 不能代為撤銷，也不要把新 Token 貼進對話）。
2. 編輯環境變數檔（值只寫在這裡）：
```bash
sudo nano /etc/etf-monitor/etf-monitor.env
sudo chmod 600 /etc/etf-monitor/etf-monitor.env
```
填入 `TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`、`DASHBOARD_TOKEN`
（自訂一組長隨機字串）、`DASHBOARD_URL`（私人存取位址，可留空）。
3. 確認開關：`live_fetch_enabled` 與 `notify_enabled` 在取得授權並
   完成切換程序前維持關閉；環境變數未誤設 `LIVE_FETCH_ENABLED=1`。

## 步驟六：啟用與驗證
```bash
sudo systemctl enable --now etf-monitor
sudo systemctl status etf-monitor
curl -s http://127.0.0.1:8765/health/live
curl -s http://127.0.0.1:8765/health/ready
sudo journalctl -u etf-monitor -f
```
- `/health/live` 回 `{"ok": true}` 表示程序存活。
- `/health/ready` 在休市／待機應為 200；盤中抓取正常也應為 200，
  來源故障或資料過舊回 503。
- 本機 watchdog timer 由 install-oracle.sh 安裝（程序卡死才重啟，
  來源故障只記錄）；驗證 timer 已啟用：
  `systemctl list-timers | grep etf`。

## 步驟七：手機私人存取儀表板
不要公開 8765。免費方案擇一：
- **SSH 通道**（最簡單）：手機 SSH app 建 tunnel 到主機 127.0.0.1:8765。
- **Tailscale／WireGuard VPN**：主機與手機加入同一私人網路，
  用 VPN IP 開儀表板（仍需 DASHBOARD_TOKEN）。
- **HTTPS 反向代理＋認證**：只轉發儀表板路徑並強制認證；
  若要給 GitHub watchdog 用，只轉發 `/health/ready` 最小資訊
  （見 SECURITY.md）。

## P0-4 單一 active monitor 切換程序

原則：**任一時刻只能有一個路徑發正式告警**。flock 單實例鎖只能防
同一主機重複啟動，跨主機（本機、GitHub Actions、Oracle）互不感知，
必須靠本程序人工確保。

### 告警路徑盤點

| 路徑 | 告警方式 | 現況 |
|---|---|---|
| v1（main）`.github/workflows/monitor.yml` | 排程每 5 分鐘抓 MIS＋Telegram | 可能仍在排程；Actions 狀態待使用者確認，停用待同意 |
| v1 Streamlit 儀表板 | 開頁即抓 MIS（不發 Telegram） | 部署狀態待確認 |
| v2（v2-persistent-monitor）`v2/` 服務 | 部署即抓取＋Telegram（無 live 開關） | 未部署（本機服務不穩定，未當正式環境） |
| v2.1（v2.1-stability-hardening） | 同 v2.2 架構，`live_fetch_enabled=false` | 未部署至常駐主機 |
| v2.2（本分支） | 獨立開關控制擷取／通知 | 未部署，主機未開成 |
| 過渡期本機巡查（每 10 分鐘）＋每日 13:40 摘要 | 本機檢查＋Telegram 摘要 | **目前實際在跑** |
| Oracle 服務（未來） | 正式監控＋Telegram | 主機未開成 |
| GitHub watchdog（未來） | 只查健康端點＋異常通知，不抓行情 | watchdog.yml 未進 repo，需手動加入 main |

### 切換步驟（本機巡查 → Oracle v2.2 為例）

1. **前置**：授權已取得、Token 已輪替、Oracle 服務以
   `notify_enabled=false` 部署並通過影子驗收（ACCEPTANCE_CHECKLIST.md）。
2. **盤點確認**：逐項確認上表每條路徑的狀態；舊 workflow 已停用、
   Streamlit 已下架或改唯讀、無其他實例在發通知。
3. **選切換時點**：盤後（如 14:00 後）執行，避免盤中雙發或漏發；
   記錄切換日期時間。
4. **先停舊、再開新**：先停用本機巡查與每日摘要的通知，再開啟
   Oracle 的 `notify_enabled` 並重啟服務；兩者之間寧可短暫無通知，
   不可重疊雙發。
5. **驗證**：測試通知一則、確認健康端點、確認下一個交易日摘要
   恰好一則、無舊事件補發。
6. **觀察期**：切換後至少一個交易日人工核對告警與摘要；
   本機巡查保持停用但不刪除，作為回復路徑。

### 停用與回復

- 緊急停用 Oracle 通知：設 `notify_enabled=false` 重啟服務
  （監控可繼續、通知停止）；或 `systemctl stop etf-monitor` 全停。
- 回復本機巡查：先確認 Oracle 通知已停，再重新啟用本機巡查與摘要；
  同樣遵守先停後開、盤後切換。
- 主機被回收後重建：新主機部署完成前，回復路徑為本機巡查；
  新舊主機同時存在時，舊主機服務必須先停用並確認不再發通知，
  才可啟用新主機通知。
- 任何切換都要記錄：時點、執行人、停用／啟用了哪些路徑、驗證結果。

### 切換檢查清單

- [ ] 上表每條告警路徑狀態已逐項確認（不是假設）
- [ ] 舊路徑通知已停用並驗證不再送出
- [ ] 新路徑 `notify_enabled` 已開啟、測試通知成功
- [ ] 每日摘要只有一個來源、恰好一則
- [ ] Telegram 群組僅限本人、Token 為輪替後新值
- [ ] 回復步驟與負責人明確，舊路徑保留可回復狀態

## 備份與還原
```bash
sudo bash v2/scripts/backup.sh     # SQLite Backup API，保留 14 份
sudo bash v2/scripts/restore.sh /var/backups/etf-monitor/monitor-YYYYMMDD-HHMMSS.db
```
建議 cron 每日 14:00 備份，並把備份同步到 Oracle Object Storage
（20 GB 免費額度內）或下載到本機；只放在同一台主機不算備份。
備份不含憑證（見 SECURITY.md），還原後重新填環境變數檔。

## 升級與回滾
```bash
sudo bash v2/scripts/update.sh v2.2-production-readiness
```
更新腳本會先備份 DB、跑 selftest、重啟並健康檢查；失敗時依輸出提示
回滾（切回舊分支＋restore 備份）。v1（main）與 v2 分支保留不刪，
但其自動擷取路徑應停用（見 DATA_SOURCE_POLICY.md P0-1）。

## 主機被回收後的重建
1. 依步驟二重建主機（同 Home Region 大阪；A1 無容量就重試或換 AD）。
2. 依步驟三、四安裝；從 Object Storage／本機取回最新備份。
3. `restore.sh` 還原 DB；重新填環境變數檔（Token 不在備份裡）。
4. 驗證 /health/ready 與 Telegram 測試（test_notify 預設關閉，
   需暫時開啟並用認證呼叫，或等下一次真實事件）。
5. 依單一 active monitor 程序確認只有一台在發通知；
   舊主機若復活，先停其服務再處理。

## 外部監控
- GitHub Actions watchdog（`.github/workflows/watchdog.yml`）：
  schedule 必須在預設分支 main 才執行；因 GitHub App Workflows
  權限未進 repo，**需使用者手動加入 main**。需 Secrets：
  `DASHBOARD_URL`（只暴露 /health/ready 的公開位址）、
  `TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`。
  排程可能延遲或跳過，只作輔助（見 KNOWN_LIMITATIONS.md）。
- 或用 Oracle Monitoring＋Notifications（免費額度內）監控主機指標；
  但主機整台被回收時，同帳號監控也可能失效，建議至少保留一個
  Oracle 外部的獨立監控。

## 費用檢查清單
- [ ] A1 總量 ≤ 2 OCPU／12 GB（本專案 1 OCPU／2 GB）
- [ ] Boot＋Block Volume 總量 ≤ 200 GB（本專案 50 GB）、備份 ≤ 5 份
- [ ] Object Storage ≤ 20 GB、Egress ≤ 10 TB／月
- [ ] 未建立付費 Load Balancer、NAT Gateway 等非免費資源
- [ ] Budget 警示已設；Cost Analysis 每月確認 US$0（第 5 層）
- [ ] 試用點數到期前，確認所有資源都在 Always Free 額度內
