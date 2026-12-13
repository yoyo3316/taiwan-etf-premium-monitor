# 安全要求（v2.2，2026-12-13）

## 憑證管理

- Token、密碼、私鑰只放部署主機的環境變數檔
  `/etc/etf-monitor/etf-monitor.env`（權限 600、owner root；
  systemd 以 root 讀取後再降權至 `etfmon` 執行服務，
  不要為了服務帳號放寬權限）。或使用受保護檔案並同樣限制權限 600。
- 秘密只經環境變數注入：`TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`、
  `DASHBOARD_TOKEN` 等。`config.json` 不含任何秘密；
  `.env.example` 只有變數名稱與說明。
- 絕不寫入 GitHub、日誌、公開文件或 AI 對話；不要要求使用者在對話中
  提供 Token。日誌與錯誤訊息須遮蔽 Token／Authorization 值
  （程式以 redact 處理，新增日誌路徑時須沿用）。
- repo 根目錄 `.gitignore` 已涵蓋 `.env*`（範本除外）、金鑰檔、
  credentials、SQLite DB 與備份產物。注意 `.gitignore` 只擋未追蹤
  檔案；機密若曾被 commit，必須輪替該機密並清理歷史，光加忽略規則
  不夠。提交前檢查 staged 檔案清單。
- **備份不含憑證**：DB 備份、Object Storage 同步與本機下載都不得包含
  環境變數檔、Token 或私鑰；還原後重新填入環境變數檔。
  備份檔權限 600。
- SSH 私鑰只留在使用者自己的電腦；OCI API 私鑰只放在本機受保護目錄，
  不進 repo、不貼進對話。

## Telegram Token 撤銷重發（使用者本人操作）

舊 Token 曾曝光，視同已洩漏，正式部署前必須撤銷重發。
**本專案與 AI 助理不會、也不能代為撤銷**，以下由使用者本人執行：

1. 在 Telegram 開啟 @BotFather，送出 `/revoke`，選擇
   @Tsmcnotify_bot，確認撤銷舊 Token（舊 Token 立即失效，
   過渡期巡查的通知會中斷，安排在可接受的時間執行）。
2. 依 BotFather 指示產生新 Token；新 Token 只寫入主機環境變數檔與
   GitHub Secrets，不要貼進任何對話、文件或 repo。
3. 同步更新所有使用處：主機 `/etc/etf-monitor/etf-monitor.env`、
   GitHub Secrets（watchdog 用）、過渡期本機巡查的設定；
   更新後重啟服務並以測試通知驗證（`test_notify_enabled`
   暫時開啟、驗證後關閉）。
4. 確認 Telegram 群組「功能測試群」成員僅限本人；加入他人可能構成
   供他人使用交易資訊（見 DATA_SOURCE_POLICY.md）。
5. 之後若再曝光（截圖、日誌、誤 commit），重複上述流程立即輪替。

## 網路暴露

- 儀表板只綁 `127.0.0.1:8765`；OCI NSG、安全清單與主機防火牆
  不得對所有 IP 開放 8765，UFW 只開 SSH。
- 手機存取走私人 VPN（WireGuard／Tailscale 等）或 SSH 通道到
  `127.0.0.1:8765`；不得為了方便或外部 watchdog 把整個儀表板公開。
  若用 HTTPS 反向代理，必須強制認證且只轉發必要路徑。
- 外部 watchdog 只取得最小健康資訊：`/health/live`、`/health/ready`
  的 ok、時段、資料年齡、版本等，不公開行情、錯誤內容、路徑或
  任何秘密。對外暴露健康端點時須經 TLS，並以認證或來源限制保護
  （例如反向代理只轉發該路徑＋Token 驗證）；watchdog 用的
  Telegram 憑證放 GitHub Secrets，不寫進 workflow 檔案。
- watchdog.yml 因 GitHub App Workflows 權限尚未進 repo，需手動加入
  預設分支 main 才會排程執行；加入前檢查其內容不含秘密、
  不抓取行情（只查健康端點）。

## 應用層

- 行情 API、錯誤 API、CSV 匯出需要 `Authorization: Bearer <DASHBOARD_TOKEN>`；
  未設定 Token 時僅允許本機存取。秘密不放 URL 查詢參數。
- 測試通知 API 預設關閉（`test_notify_enabled=false`）。
- 儀表板輸出做 HTML 跳脫防 XSS；CSV 匯出防公式注入（=、+、-、@ 開頭加前綴）。
- 敏感 API 回 `Cache-Control: no-store`；錯誤回應不暴露例外、Token、內部路徑。
- HTTP 請求速率限制（每 IP 每分鐘上限）；對外請求驗證 TLS，
  不得關閉憑證驗證（舊分支 holdings_client 的 `verify=False`
  不得沿用）。

## 主機與 systemd hardening

服務以專用非 root 使用者 `etfmon`（nologin）執行，unit 見
`etf-monitor.service`，主要項目與理由：

- `NoNewPrivileges`、`CapabilityBoundingSet=`（清空）、
  `AmbientCapabilities=`：程序不得提權或取得 capabilities。
- `ProtectSystem=strict`＋`ReadWritePaths=` 僅資料與備份目錄：
  程式與系統目錄唯讀，被入侵也難以竄改程式。
- `ProtectHome`、`PrivateTmp`、`PrivateDevices`：隔離家目錄、
  暫存與裝置。
- `ProtectKernelTunables/Modules/Logs/ControlGroups`、
  `ProtectClock`、`ProtectHostname`、`ProtectProc=invisible`、
  `ProcSubset=pid`：封鎖核心與系統資訊面。
- `LockPersonality`、`RestrictRealtime`、`RestrictSUIDSGID`、
  `RemoveIPC`、`KeyringMode=private`、`SystemCallArchitectures=native`、
  `RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX`：
  限制執行環境與網路家族（僅需對外 HTTPS 與本機儀表板）。
- 資源上限 `MemoryMax=512M`、`CPUQuota=50%`、`TasksMax=64`、
  `LimitNOFILE=4096`、`UMask=0027`；重啟迴圈煞車
  `StartLimitBurst=10`／`StartLimitIntervalSec=600`。
- 刻意不設 `PrivateUsers`（UID 重映射可能破壞資料目錄擁有權）與
  `WatchdogSec`（程式未支援 sd_notify，設了會誤殺健康服務；
  存活檢查由 watchdog timer 執行）。
- SSH 使用金鑰登入，停用 root 與密碼登入；定期 `apt upgrade`。

## 資料來源

- 擷取授權狀態見 DATA_SOURCE_POLICY.md；未授權前 `live_fetch_enabled=false`，
  且不得以 shadow 模式抓真實行情。
- 不輪替 IP、不使用代理規避來源限制、不做壓力測試。
- 單一 active monitor 的切換與停用程序見 DEPLOY_ORACLE.md；
  跨主機重複告警屬安全與合規問題，不只是體驗問題。
