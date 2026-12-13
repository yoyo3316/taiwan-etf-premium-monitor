#!/usr/bin/env bash
# 台灣 ETF 折溢價監控 v2.1 — SQLite 一致性備份
#
# 用法：
#   sudo /opt/etf-monitor/v2/scripts/backup.sh
#   （可排入 cron / systemd timer，例如每日收盤後執行）
#
# 作法：
#   - 使用 SQLite Backup API（Python sqlite3 的 Connection.backup）做一致性備份，
#     服務運行中、WAL 模式下也能安全備份。
#   - 絕不直接 cp 正在使用的 DB 檔：WAL 模式下直接複製會遺漏 -wal 內的資料，
#     可能得到不一致甚至損壞的備份。
#   - 備份檔名含日期時間，寫入 /var/backups/etf-monitor/，保留最近 14 份。
#   - 備份完成後立即做 PRAGMA integrity_check 驗證，失敗就刪除該份並報錯。
#
# 可用環境變數覆寫（測試時用，正式環境勿改）：
#   ETF_DATA_DIR   資料目錄（預設 /var/lib/etf-monitor，DB 為其下 monitor.db）
#   ETF_DB_PATH    直接指定 DB 檔路徑（優先於 ETF_DATA_DIR）
#   BACKUP_DIR     備份目錄（預設 /var/backups/etf-monitor）
#   BACKUP_KEEP    保留份數（預設 14）

set -euo pipefail

DATA_DIR="${ETF_DATA_DIR:-/var/lib/etf-monitor}"
DB_PATH="${ETF_DB_PATH:-${DATA_DIR}/monitor.db}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/etf-monitor}"
KEEP="${BACKUP_KEEP:-14}"

log() { echo "[backup] $*"; }
die() { echo "[backup][錯誤] $*" >&2; exit 1; }

[[ "${KEEP}" =~ ^[0-9]+$ ]] && [[ "${KEEP}" -ge 1 ]] || die "BACKUP_KEEP 必須是正整數，目前為「${KEEP}」。"
[[ -f "${DB_PATH}" ]] || die "找不到資料庫：${DB_PATH}（服務是否已啟動並建立 DB？）"

mkdir -p "${BACKUP_DIR}"

# 防止兩個備份同時執行（flock 不存在時略過，不阻擋備份）
if command -v flock >/dev/null 2>&1; then
  exec 9>"${BACKUP_DIR}/.backup.lock"
  flock -n 9 || die "已有另一個備份正在執行，已停止。"
fi

TIMESTAMP="$(date +%Y%m%d-%H%M%S)"
DEST="${BACKUP_DIR}/monitor-${TIMESTAMP}.db"
TMP_DEST="${DEST}.tmp.$$"

# 同一秒內重跑時避免覆蓋既有備份
if [[ -e "${DEST}" ]]; then
  DEST="${BACKUP_DIR}/monitor-${TIMESTAMP}-$$.db"
  TMP_DEST="${DEST}.tmp.$$"
fi

cleanup_tmp() { rm -f "${TMP_DEST}" "${TMP_DEST}-wal" "${TMP_DEST}-shm"; }
trap cleanup_tmp ERR

log "開始備份：${DB_PATH} → ${DEST}"

# --- SQLite Backup API 一致性備份 + integrity_check 驗證 ---
# 路徑一律經環境變數傳入 Python，避免字串拼接造成的引號問題。
DB_PATH="${DB_PATH}" TMP_DEST="${TMP_DEST}" python3 - <<'PYEOF'
import os
import sqlite3
import sys
from pathlib import Path
from urllib.parse import quote

db_path = os.environ["DB_PATH"]
tmp_dest = os.environ["TMP_DEST"]

# 來源以唯讀方式開啟，不會干擾運行中的服務
src_uri = "file:" + quote(db_path) + "?mode=ro"
src = sqlite3.connect(src_uri, uri=True, timeout=30)
try:
    dst = sqlite3.connect(tmp_dest, timeout=30)
    try:
        # Backup API：取得一致性快照（WAL 內容一併納入）
        src.backup(dst)
    finally:
        dst.close()
finally:
    src.close()

# 驗證備份完整性
check = sqlite3.connect("file:" + quote(tmp_dest) + "?mode=ro", uri=True, timeout=30)
try:
    result = check.execute("PRAGMA integrity_check").fetchone()[0]
finally:
    check.close()

if result != "ok":
    print(f"[backup][錯誤] integrity_check 失敗：{result}", file=sys.stderr)
    Path(tmp_dest).unlink(missing_ok=True)
    sys.exit(1)
print("[backup] integrity_check 通過（ok）")
PYEOF

chmod 600 "${TMP_DEST}"
mv "${TMP_DEST}" "${DEST}"
trap - ERR

# 以 root 執行時，把備份交給 etfmon（若該使用者存在），方便還原時讀取
if [[ "${EUID}" -eq 0 ]] && id etfmon >/dev/null 2>&1; then
  chown etfmon:etfmon "${DEST}" || true
fi

SIZE="$(du -h "${DEST}" | cut -f1)"
log "備份完成：${DEST}（${SIZE}）"

# --- 保留最近 KEEP 份，刪除更舊的 ---
# 檔名含時間戳，字典序即時間序；只處理本腳本產生的 monitor-*.db
shopt -s nullglob
backups=( "${BACKUP_DIR}"/monitor-*.db )
shopt -u nullglob

if [[ "${#backups[@]}" -gt "${KEEP}" ]]; then
  # 由舊到新排序（LC_ALL=C 確保字典序穩定）
  mapfile -t sorted < <(printf '%s\n' "${backups[@]}" | LC_ALL=C sort)
  remove_count=$(( ${#sorted[@]} - KEEP ))
  for ((i = 0; i < remove_count; i++)); do
    log "刪除過期備份（保留最近 ${KEEP} 份）：${sorted[i]}"
    rm -f "${sorted[i]}"
  done
fi

log "目前備份份數：$(find "${BACKUP_DIR}" -maxdepth 1 -name 'monitor-*.db' | wc -l)（上限 ${KEEP}）"

# 最後一行輸出備份檔路徑，方便 update.sh 等腳本擷取
echo "${DEST}"
