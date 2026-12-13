# 安全要求

## 秘密管理
- Token、密碼、私鑰只放部署主機的環境變數檔
  `/etc/etf-monitor/etf-monitor.env`（權限 600，owner root:etfmon）。
- 絕不寫入 GitHub、日誌、公開文件或 AI 對話。舊 Telegram Token 曾曝光，
  正式部署前必須由本人透過 BotFather 撤銷重發，並同步更新 GitHub Secrets
  與主機環境變數。
- `config.json` 不含任何秘密；`.env.example` 只有變數名稱。

## 網路暴露
- 儀表板預設只綁 `127.0.0.1:8765`；OCI NSG、安全清單與主機防火牆
  不得對所有 IP 開放 8765。
- 手機存取走私人 VPN（如 WireGuard/Tailscale 免費方案）或具認證的
  HTTPS 反向代理；不得為了外部 watchdog 就把整個儀表板公開。
- 外部健康檢查只公開 `/health/live`、`/health/ready` 的最小資訊
  （ok、時段、資料年齡、版本），不公開行情、錯誤內容或敏感資料。

## 應用層
- 行情 API、錯誤 API、CSV 匯出需要 `Authorization: Bearer <DASHBOARD_TOKEN>`；
  未設定 Token 時僅允許本機存取。秘密不放 URL 查詢參數。
- 測試通知 API 預設關閉（`test_notify_enabled=false`）。
- 儀表板輸出做 HTML 跳脫防 XSS；CSV 匯出防公式注入（=、+、-、@ 開頭加前綴）。
- 敏感 API 回 `Cache-Control: no-store`；錯誤回應不暴露例外、Token、內部路徑。
- HTTP 請求速率限制（每 IP 每分鐘上限）。

## 主機
- 服務以專用非 root 使用者 `etfmon` 執行；systemd 啟用 NoNewPrivileges、
  ProtectSystem=strict、PrivateTmp 等限制（見 etf-monitor.service）。
- SSH 使用金鑰登入，停用 root 密碼登入；UFW 只開 SSH。
- 資料庫與快照不提交 GitHub（.gitignore 已涵蓋）；備份檔權限 600。

## 資料來源
- 擷取授權狀態見 DATA_SOURCE_POLICY.md；未授權前 `live_fetch_enabled=false`。
- 不輪替 IP、不使用代理規避來源限制。
