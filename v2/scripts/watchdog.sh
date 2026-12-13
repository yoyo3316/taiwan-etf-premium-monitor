#!/usr/bin/env bash
# 台灣 ETF 折溢價監控 v2.2 — 本機 watchdog
#
# 由 systemd timer 每分鐘執行一次（etf-monitor-watchdog.timer，
# 由 install-oracle.sh 一併安裝）。以 root 執行，因為需要 systemctl restart。
#
# 判定邏輯（區分「程序卡死」與「行情來源故障」，避免無意義重啟）：
#   - /health/live 200、/health/ready 200
#       → 完全正常，清零失敗計數。
#   - /health/live 200、/health/ready 503
#       → 程序活著，但行情來源（如 TWSE）故障或資料過舊。
#         重啟程序解決不了上游問題，只記錄 log，不重啟。
#   - /health/live 非 200（或連不上）
#       → 程序可能卡死。連續失敗計數 +1；連續 3 次（約 3 分鐘）才
#         systemctl restart，並清零計數，給新程序啟動時間，避免重啟迴圈。
#
# 失敗計數保存在狀態檔，跨 timer 執行累計。
# 所有事件寫入 log 檔（同時輸出到 stdout，進 systemd journal）。
#
# 可用環境變數覆寫（測試時用）：
#   HEALTH_LIVE_URL      預設 http://127.0.0.1:8765/health/live
#   HEALTH_READY_URL     預設 http://127.0.0.1:8765/health/ready
#   WATCHDOG_STATE_FILE  預設 /var/lib/etf-monitor/watchdog-live-failures
#   WATCHDOG_LOG_FILE    預設 /var/log/etf-monitor-watchdog.log
#   WATCHDOG_THRESHOLD   連續失敗幾次才重啟（預設 3）
#   SERVICE_NAME         預設 etf-monitor
#   WATCHDOG_RESTART_COOLDOWN_SEC 兩次自動重啟最小間隔（預設 600 秒）
#   WATCHDOG_MAINTENANCE_FILE     存在時不自動重啟（更新/還原維護期間；
#                                 預設 /var/lib/etf-monitor/watchdog-maintenance）
#   SKIP_SYSTEMCTL=1     不呼叫 systemctl（僅供測試）
#
# 其他保護：健康檢查 URL 只允許 loopback（避免被改指向外部位址）；
# 服務被 systemctl disable 時不擅自重啟；log 超過約 1MB 輪替一份；
# 狀態檔以暫存檔 + mv 原子寫入。
#
# 注意：刻意不使用 set -e，curl 失敗是預期內的檢查結果，要自行處理。

set -uo pipefail

LIVE_URL="${HEALTH_LIVE_URL:-http://127.0.0.1:8765/health/live}"
READY_URL="${HEALTH_READY_URL:-http://127.0.0.1:8765/health/ready}"
STATE_FILE="${WATCHDOG_STATE_FILE:-/var/lib/etf-monitor/watchdog-live-failures}"
LOG_FILE="${WATCHDOG_LOG_FILE:-/var/log/etf-monitor-watchdog.log}"
THRESHOLD="${WATCHDOG_THRESHOLD:-3}"
SERVICE_NAME="${SERVICE_NAME:-etf-monitor}"
COOLDOWN="${WATCHDOG_RESTART_COOLDOWN_SEC:-600}"
MAINTENANCE_FILE="${WATCHDOG_MAINTENANCE_FILE:-/var/lib/etf-monitor/watchdog-maintenance}"
LAST_RESTART_FILE="${WATCHDOG_LAST_RESTART_FILE:-$(dirname "${STATE_FILE}")/watchdog-last-restart}"
umask 077

log() {
  local line
  line="[$(date '+%Y-%m-%d %H:%M:%S %z')] [watchdog] $*"
  echo "${line}"
  # log 檔寫不進去（權限 / 目錄不存在）時不讓 watchdog 本身失敗，
  # stdout 仍會進 systemd journal。
  echo "${line}" >> "${LOG_FILE}" 2>/dev/null || true
}

# 參數驗證：門檻/冷卻必須是正整數；URL 只允許 loopback。
if [[ ! "${THRESHOLD}" =~ ^[0-9]+$ || "${THRESHOLD}" -lt 1 ]]; then
  log "錯誤：WATCHDOG_THRESHOLD 必須是正整數，目前為「${THRESHOLD}」，本次不執行。"
  exit 1
fi
if [[ ! "${COOLDOWN}" =~ ^[0-9]+$ ]]; then
  log "錯誤：WATCHDOG_RESTART_COOLDOWN_SEC 必須是非負整數，目前為「${COOLDOWN}」，本次不執行。"
  exit 1
fi
for url in "${LIVE_URL}" "${READY_URL}"; do
  if [[ ! "${url}" =~ ^http://(127\.0\.0\.1|localhost|\[::1\])(:[0-9]+)?/ ]]; then
    log "錯誤：健康檢查 URL 只允許 loopback http 位址，拒絕「${url}」，本次不執行。"
    exit 1
  fi
done

# log 輪替（約 1MB 保留一份 .1），避免長期 append 無上限成長。
if [[ -f "${LOG_FILE}" ]]; then
  log_size="$(stat -c %s "${LOG_FILE}" 2>/dev/null || echo 0)"
  if [[ "${log_size}" =~ ^[0-9]+$ && "${log_size}" -gt 1048576 ]]; then
    mv -f "${LOG_FILE}" "${LOG_FILE}.1" 2>/dev/null || true
  fi
fi

# 防止 timer 重疊執行（上一次還沒跑完時直接跳過）。
# lock 檔放在狀態目錄而非 /tmp，避免可預測路徑的 symlink 干擾。
mkdir -p "$(dirname "${STATE_FILE}")" 2>/dev/null || true
if command -v flock >/dev/null 2>&1; then
  exec 9>"$(dirname "${STATE_FILE}")/.watchdog.lock"
  if ! flock -n 9; then
    log "上一次 watchdog 尚未結束，本次跳過。"
    exit 0
  fi
fi

# 取得 HTTP 狀態碼；連不上 / 逾時回傳 000
http_code() {
  local url="$1" code
  code="$(curl -sS --connect-timeout 2 -m 5 -o /dev/null -w '%{http_code}' "${url}" 2>/dev/null)" || code="000"
  [[ "${code}" =~ ^[0-9]{3}$ ]] || code="000"
  echo "${code}"
}

read_failures() {
  local value=0
  if [[ -r "${STATE_FILE}" ]]; then
    value="$(cat "${STATE_FILE}" 2>/dev/null || echo 0)"
  fi
  [[ "${value}" =~ ^[0-9]+$ ]] || value=0
  echo "${value}"
}

write_failures() {
  local value="$1" tmp
  mkdir -p "$(dirname "${STATE_FILE}")" 2>/dev/null || true
  tmp="${STATE_FILE}.tmp.$$"
  if echo "${value}" > "${tmp}" 2>/dev/null && mv -f "${tmp}" "${STATE_FILE}" 2>/dev/null; then
    return 0
  fi
  rm -f "${tmp}" 2>/dev/null || true
  log "警告：無法寫入狀態檔 ${STATE_FILE}，失敗計數可能無法累計。"
}

LIVE_CODE="$(http_code "${LIVE_URL}")"

if [[ "${LIVE_CODE}" == "200" ]]; then
  # 程序活著：清零計數，再看行情就緒狀態
  PREV_FAILURES="$(read_failures)"
  if [[ "${PREV_FAILURES}" -gt 0 ]]; then
    log "/health/live 已恢復（200），先前連續失敗 ${PREV_FAILURES} 次，計數清零。"
  fi
  write_failures 0

  READY_CODE="$(http_code "${READY_URL}")"
  if [[ "${READY_CODE}" == "200" ]]; then
    log "正常：live=200 ready=200。"
  elif [[ "${READY_CODE}" == "503" ]]; then
    # 行情來源故障：只記錄，不重啟（重啟解決不了上游問題）
    log "行情來源故障或資料過舊：live=200 ready=503。程序正常，不重啟，等待來源恢復。"
  else
    log "就緒狀態異常：live=200 ready=${READY_CODE}。程序正常，不重啟，請人工確認。"
  fi
  exit 0
fi

# /health/live 非 200：程序可能卡死，累計連續失敗次數
FAILURES=$(( $(read_failures) + 1 ))
write_failures "${FAILURES}"
log "/health/live 異常（HTTP ${LIVE_CODE}），連續失敗 ${FAILURES}/${THRESHOLD} 次。"

if [[ "${FAILURES}" -ge "${THRESHOLD}" ]]; then
  if [[ -e "${MAINTENANCE_FILE}" ]]; then
    log "維護旗標存在（${MAINTENANCE_FILE}），不自動重啟；維護結束請移除該檔。"
    exit 0
  fi
  if [[ "${SKIP_SYSTEMCTL:-0}" != "1" ]] && command -v systemctl >/dev/null 2>&1; then
    if [[ "$(systemctl is-enabled "${SERVICE_NAME}" 2>/dev/null || echo unknown)" == "disabled" ]]; then
      log "服務 ${SERVICE_NAME} 已被 disable（人工停用），不擅自重啟。"
      exit 0
    fi
  fi
  now_epoch="$(date +%s)"
  last_restart=0
  if [[ -r "${LAST_RESTART_FILE}" ]]; then
    last_restart="$(cat "${LAST_RESTART_FILE}" 2>/dev/null || echo 0)"
    [[ "${last_restart}" =~ ^[0-9]+$ ]] || last_restart=0
  fi
  if [[ "${COOLDOWN}" -gt 0 && $((now_epoch - last_restart)) -lt "${COOLDOWN}" ]]; then
    log "距上次自動重啟未滿冷卻期 ${COOLDOWN} 秒，本次不重啟（避免重啟迴圈），請人工確認。"
    exit 0
  fi
  log "連續失敗達 ${THRESHOLD} 次，判定程序卡死，執行 systemctl restart ${SERVICE_NAME}…"
  # 先清零再重啟：給新程序至少 THRESHOLD 分鐘的啟動 / 恢復時間，避免重啟迴圈
  write_failures 0
  echo "${now_epoch}" > "${LAST_RESTART_FILE}.tmp.$$" 2>/dev/null \
    && mv -f "${LAST_RESTART_FILE}.tmp.$$" "${LAST_RESTART_FILE}" 2>/dev/null || true
  if [[ "${SKIP_SYSTEMCTL:-0}" == "1" ]]; then
    log "SKIP_SYSTEMCTL=1，略過實際重啟（僅供測試）。"
    exit 0
  fi
  if systemctl restart "${SERVICE_NAME}"; then
    log "已重啟 ${SERVICE_NAME}，下次檢查將確認是否恢復。"
    exit 0
  else
    log "錯誤：systemctl restart ${SERVICE_NAME} 失敗，請人工介入：systemctl status ${SERVICE_NAME}"
    exit 1
  fi
fi

# 尚未達門檻：先觀察，下一分鐘再檢查（回傳 0，避免 timer unit 被標記失敗）
exit 0
