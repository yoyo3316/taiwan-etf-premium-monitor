#!/usr/bin/env bash
# 台灣 ETF 折溢價監控 v2.2 — 從備份還原 SQLite 資料庫
#
# 用法：
#   sudo /opt/etf-monitor/v2/scripts/restore.sh <備份檔路徑>
#   sudo /opt/etf-monitor/v2/scripts/restore.sh --yes <備份檔路徑>  # 跳過確認
#   sudo /opt/etf-monitor/v2/scripts/restore.sh                     # 列出可用備份
#
# 流程：
#   1. 先對備份檔做 integrity_check，損壞的備份直接拒絕（不動現有 DB）。
#   2. 停止服務。
#   3. 把現有 DB（含 -wal / -shm）另存為 monitor.db.pre-restore-<時間>，不刪除。
#   4. 以 SQLite Backup API 把備份還原為 monitor.db。
#   5. integrity_check 驗證；失敗則自動把 pre-restore 檔案移回。
#   6. 重啟服務並做 /health/live 健康檢查。
#
# 可用環境變數覆寫（測試時用，正式環境勿改）：
#   ETF_DATA_DIR     資料目錄（預設 /var/lib/etf-monitor）
#   ETF_DB_PATH      直接指定 DB 檔路徑（優先於 ETF_DATA_DIR）
#   BACKUP_DIR       備份目錄（預設 /var/backups/etf-monitor）
#   SERVICE_NAME     systemd 服務名（預設 etf-monitor）
#   SKIP_SYSTEMCTL=1 跳過停 / 啟服務（僅供測試，正式還原勿用）
#   ETF_APP_DIR      部署目錄（預設 /opt/etf-monitor，用於讀程式 SCHEMA_VERSION）
#   HEALTH_LIVE_URL  健康檢查位址（預設 http://127.0.0.1:8765/health/live）
#
# 相容性閘門：備份的 schema 版本若高於目前程式支援的 SCHEMA_VERSION，
# 預設拒絕還原（不得把新版 DB 交給不相容的舊版程式）；確定要做時
# 加 --allow-newer-schema。備份旁有 .sha256 sidecar 時先驗證 checksum。
# 非互動執行必須帶 --yes，否則拒絕（避免排程誤觸還原）。

set -euo pipefail

DATA_DIR="${ETF_DATA_DIR:-/var/lib/etf-monitor}"
DB_PATH="${ETF_DB_PATH:-${DATA_DIR}/monitor.db}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/etf-monitor}"
SERVICE_NAME="${SERVICE_NAME:-etf-monitor}"
ASSUME_YES=0
ALLOW_NEWER_SCHEMA=0
APP_DIR="${ETF_APP_DIR:-/opt/etf-monitor}"
HEALTH_LIVE_URL="${HEALTH_LIVE_URL:-http://127.0.0.1:8765/health/live}"
BACKUP_FILE=""
umask 077

log()  { echo "[restore] $*"; }
warn() { echo "[restore][警告] $*" >&2; }
die()  { echo "[restore][錯誤] $*" >&2; exit 1; }

for arg in "$@"; do
  case "$arg" in
    --yes|-y) ASSUME_YES=1 ;;
    --allow-newer-schema) ALLOW_NEWER_SCHEMA=1 ;;
    -h|--help)
      echo "用法：sudo restore.sh [--yes] [--allow-newer-schema] <備份檔路徑>"
      echo "不帶參數時列出 ${BACKUP_DIR} 中的可用備份。"
      exit 0
      ;;
    -*)
      die "未知參數「${arg}」（可用 --yes 或 --help）"
      ;;
    *)
      [[ -z "${BACKUP_FILE}" ]] || die "只能指定一個備份檔路徑。"
      BACKUP_FILE="$arg"
      ;;
  esac
done

# --- 缺參數：列出可用備份並結束 ---
if [[ -z "${BACKUP_FILE}" ]]; then
  echo "用法：sudo $0 [--yes] <備份檔路徑>"
  echo
  echo "可用備份（${BACKUP_DIR}，由新到舊）："
  shopt -s nullglob
  available=( "${BACKUP_DIR}"/monitor-*.db )
  shopt -u nullglob
  if [[ "${#available[@]}" -eq 0 ]]; then
    echo "  （無備份。請先執行 backup.sh 產生備份。）"
  else
    printf '%s\n' "${available[@]}" | LC_ALL=C sort -r | while read -r f; do
      printf '  %s  (%s)\n' "${f}" "$(du -h "${f}" | cut -f1)"
    done
  fi
  exit 2
fi

[[ -f "${BACKUP_FILE}" ]] || die "找不到備份檔：${BACKUP_FILE}"

# 還原來源不可就是現行 DB 本身
if [[ "$(readlink -f "${BACKUP_FILE}")" == "$(readlink -f "${DB_PATH}" 2>/dev/null || echo "${DB_PATH}")" ]]; then
  die "備份檔路徑與現行 DB 相同（${DB_PATH}），已停止。"
fi

if [[ "${ASSUME_YES}" -ne 1 && ! -t 0 ]]; then
  die "非互動模式必須帶 --yes 才會還原（避免排程/腳本誤觸）。用法：sudo restore.sh --yes <備份檔路徑>"
fi

if [[ "${SKIP_SYSTEMCTL:-0}" != "1" && "${EUID}" -ne 0 ]]; then
  die "還原需要停 / 啟 systemd 服務，請以 root 執行：sudo bash $0 ${BACKUP_FILE}"
fi

# --- 1. 先驗證備份完整性（此時尚未動到現有 DB） ---
log "驗證備份檔完整性：${BACKUP_FILE}"
BACKUP_FILE="${BACKUP_FILE}" python3 - <<'PYEOF' || die "備份檔 integrity_check 失敗，已中止還原，現有 DB 未受影響。"
import os, sqlite3, sys
from urllib.parse import quote
path = os.environ["BACKUP_FILE"]
conn = sqlite3.connect("file:" + quote(path) + "?mode=ro", uri=True, timeout=30)
try:
    result = conn.execute("PRAGMA integrity_check").fetchone()[0]
finally:
    conn.close()
if result != "ok":
    print(f"[restore][錯誤] integrity_check 結果：{result}", file=sys.stderr)
    sys.exit(1)
print("[restore] 備份檔 integrity_check 通過（ok）")
PYEOF

# --- 1b. checksum sidecar（有才驗）與 schema 相容性閘門 ---
if [[ -f "${BACKUP_FILE}.sha256" ]]; then
  log "驗證備份 checksum：${BACKUP_FILE}.sha256"
  BACKUP_FILE="${BACKUP_FILE}" python3 - <<'PYEOF' || die "備份 checksum 不符，檔案可能損壞或被竄改，已中止還原。"
import hashlib, os, sys
from pathlib import Path
path = Path(os.environ["BACKUP_FILE"])
expected = Path(str(path) + ".sha256").read_text(encoding="utf-8").split()[0].strip().lower()
actual = hashlib.sha256(path.read_bytes()).hexdigest()
if actual != expected:
    print("[restore][錯誤] sha256 不符", file=sys.stderr)
    sys.exit(1)
print("[restore] sha256 驗證通過")
PYEOF
else
  warn "備份旁無 .sha256 sidecar（舊備份），僅以 integrity_check 驗證。"
fi

BACKUP_SCHEMA="$(BACKUP_FILE="${BACKUP_FILE}" python3 - <<'PYEOF'
import os, sqlite3
from urllib.parse import quote
try:
    conn = sqlite3.connect("file:" + quote(os.environ["BACKUP_FILE"]) + "?mode=ro",
                           uri=True, timeout=30)
    try:
        row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
        print(row[0] if row and row[0] is not None else "")
    except sqlite3.Error:
        print("")
    finally:
        conn.close()
except sqlite3.Error:
    print("")
PYEOF
)"
CODE_SCHEMA=""
if [[ -f "${APP_DIR}/v2/server.py" ]]; then
  CODE_SCHEMA="$(grep -E '^SCHEMA_VERSION[[:space:]]*=' "${APP_DIR}/v2/server.py" | head -n 1 | grep -oE '[0-9]+' | head -n 1 || true)"
fi
if [[ -n "${BACKUP_SCHEMA}" && -n "${CODE_SCHEMA}" ]]; then
  log "備份 schema_version=${BACKUP_SCHEMA}，目前程式 SCHEMA_VERSION=${CODE_SCHEMA}"
  if [[ "${BACKUP_SCHEMA}" -gt "${CODE_SCHEMA}" && "${ALLOW_NEWER_SCHEMA}" -ne 1 ]]; then
    die "備份 schema（${BACKUP_SCHEMA}）比程式支援版本（${CODE_SCHEMA}）新，拒絕把新版 DB 交給舊版程式。請先更新程式，或確定相容時加 --allow-newer-schema。"
  fi
  if [[ "${BACKUP_SCHEMA}" -lt "${CODE_SCHEMA}" ]]; then
    log "備份 schema 較舊，服務啟動時會自動遷移（migrate）到 ${CODE_SCHEMA}。"
  fi
else
  warn "無法判定備份/程式 schema 版本（備份='${BACKUP_SCHEMA}' 程式='${CODE_SCHEMA}'），請人工確認相容性。"
fi

# --- 確認（互動模式） ---
if [[ "${ASSUME_YES}" -ne 1 && -t 0 ]]; then
  echo
  warn "即將以 ${BACKUP_FILE} 還原 ${DB_PATH}，服務 ${SERVICE_NAME} 會短暫停止。"
  warn "現有 DB 會另存為 .pre-restore-<時間>，不會被刪除。"
  read -r -p "確定要還原嗎？[y/N] " ans
  [[ "${ans}" =~ ^[Yy]$ ]] || die "已取消。"
fi

TIMESTAMP="$(date +%Y%m%d-%H%M%S)"
PRE_RESTORE="${DB_PATH}.pre-restore-${TIMESTAMP}"
[[ -e "${PRE_RESTORE}" ]] && PRE_RESTORE="${PRE_RESTORE}-$$"

start_service() {
  if [[ "${SKIP_SYSTEMCTL:-0}" == "1" ]]; then
    log "SKIP_SYSTEMCTL=1，略過啟動服務。"
    return 0
  fi
  log "啟動服務 ${SERVICE_NAME}…"
  systemctl start "${SERVICE_NAME}"
}

# --- 2. 停止服務 ---
if [[ "${SKIP_SYSTEMCTL:-0}" == "1" ]]; then
  warn "SKIP_SYSTEMCTL=1，略過停止服務（僅供測試）。"
else
  log "停止服務 ${SERVICE_NAME}…"
  systemctl stop "${SERVICE_NAME}"
fi

# --- 3. 現有 DB 另存為 .pre-restore-<時間>（含 WAL / SHM，不刪除） ---
if [[ -f "${DB_PATH}" ]]; then
  log "現有 DB 另存為：${PRE_RESTORE}"
  mv "${DB_PATH}" "${PRE_RESTORE}"
  [[ -f "${DB_PATH}-wal" ]] && mv "${DB_PATH}-wal" "${PRE_RESTORE}-wal"
  [[ -f "${DB_PATH}-shm" ]] && mv "${DB_PATH}-shm" "${PRE_RESTORE}-shm"
else
  log "目前沒有既有 DB（${DB_PATH}），直接還原。"
  PRE_RESTORE=""
fi

rollback_pre_restore() {
  # 還原失敗時：把失敗的還原結果留存，再把 pre-restore 移回原位
  warn "還原失敗，嘗試回復還原前的 DB…"
  if [[ -f "${DB_PATH}" ]]; then
    mv "${DB_PATH}" "${DB_PATH}.failed-restore-${TIMESTAMP}"
    [[ -f "${DB_PATH}-wal" ]] && mv "${DB_PATH}-wal" "${DB_PATH}.failed-restore-${TIMESTAMP}-wal"
    [[ -f "${DB_PATH}-shm" ]] && mv "${DB_PATH}-shm" "${DB_PATH}.failed-restore-${TIMESTAMP}-shm"
  fi
  if [[ -n "${PRE_RESTORE}" && -f "${PRE_RESTORE}" ]]; then
    mv "${PRE_RESTORE}" "${DB_PATH}"
    [[ -f "${PRE_RESTORE}-wal" ]] && mv "${PRE_RESTORE}-wal" "${DB_PATH}-wal"
    [[ -f "${PRE_RESTORE}-shm" ]] && mv "${PRE_RESTORE}-shm" "${DB_PATH}-shm"
    log "已回復還原前的 DB。"
  fi
}

# --- 4. 還原（Backup API：來源備份檔 → 新 monitor.db） ---
mkdir -p "$(dirname "${DB_PATH}")"
log "還原中：${BACKUP_FILE} → ${DB_PATH}"
if ! BACKUP_FILE="${BACKUP_FILE}" DB_PATH="${DB_PATH}" python3 - <<'PYEOF'
import os, sqlite3, sys
from urllib.parse import quote
src_path = os.environ["BACKUP_FILE"]
dst_path = os.environ["DB_PATH"]
src = sqlite3.connect("file:" + quote(src_path) + "?mode=ro", uri=True, timeout=30)
try:
    dst = sqlite3.connect(dst_path, timeout=30)
    try:
        src.backup(dst)
    finally:
        dst.close()
finally:
    src.close()

check = sqlite3.connect("file:" + quote(dst_path) + "?mode=ro", uri=True, timeout=30)
try:
    result = check.execute("PRAGMA integrity_check").fetchone()[0]
finally:
    check.close()
if result != "ok":
    print(f"[restore][錯誤] 還原後 integrity_check 失敗：{result}", file=sys.stderr)
    sys.exit(1)
print("[restore] 還原後 integrity_check 通過（ok）")
PYEOF
then
  rollback_pre_restore
  start_service || warn "服務啟動失敗，請手動檢查：systemctl status ${SERVICE_NAME}"
  die "還原失敗，已回復還原前的 DB。"
fi

chmod 600 "${DB_PATH}"
if [[ "${EUID}" -eq 0 ]] && id etfmon >/dev/null 2>&1; then
  chown etfmon:etfmon "${DB_PATH}" || true
fi

# --- 5. 重啟服務並健康檢查 ---
start_service

if [[ "${SKIP_SYSTEMCTL:-0}" != "1" ]]; then
  log "等待服務就緒，檢查 ${HEALTH_LIVE_URL} …"
  healthy=0
  for _ in $(seq 1 15); do
    if curl -fsS -m 3 "${HEALTH_LIVE_URL}" >/dev/null 2>&1; then
      healthy=1
      break
    fi
    sleep 1
  done
  if [[ "${healthy}" -ne 1 ]]; then
    warn "服務已啟動但 /health/live 未在 15 秒內回應。"
    warn "請查看：sudo journalctl -u ${SERVICE_NAME} -n 100 --no-pager"
    warn "如需回復還原前狀態：先停服務，再把 ${PRE_RESTORE:-（無 pre-restore 檔）} 移回 ${DB_PATH}。"
    exit 1
  fi
  log "健康檢查通過：/health/live 回應正常。"
fi

log "還原完成。"
if [[ -n "${PRE_RESTORE}" ]]; then
  log "還原前的 DB 保留於：${PRE_RESTORE}（確認無誤後可自行刪除）"
fi
