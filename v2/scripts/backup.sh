#!/usr/bin/env bash
# 台灣 ETF 折溢價監控 v2.2 — SQLite 一致性備份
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
#   BACKUP_KEEP    保留份數（預設 14；0 = 全部保留、永不自動刪除）
#   BACKUP_LABEL   備份標籤（選填，如 pre-update；帶標籤的備份不會被
#                  一般保留政策自動刪除，檔名 monitor-<時間>-<標籤>.db）
#
# 每份備份另產生 .sha256 與 .meta.json（schema 版本、大小、時間；不含機密），
# restore.sh 會在還原前驗證 checksum 與 schema 相容性。

set -euo pipefail

DATA_DIR="${ETF_DATA_DIR:-/var/lib/etf-monitor}"
DB_PATH="${ETF_DB_PATH:-${DATA_DIR}/monitor.db}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/etf-monitor}"
KEEP="${BACKUP_KEEP:-14}"
LABEL="${BACKUP_LABEL:-}"
umask 077

log() { echo "[backup] $*"; }
die() { echo "[backup][錯誤] $*" >&2; exit 1; }

[[ "${KEEP}" =~ ^[0-9]+$ ]] || die "BACKUP_KEEP 必須是非負整數（0=全部保留），目前為「${KEEP}」。"
if [[ -n "${LABEL}" && ! "${LABEL}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$ ]]; then
  die "BACKUP_LABEL 只能含英數字與 ._-（最長 32 字），目前為「${LABEL}」。"
fi
[[ -f "${DB_PATH}" ]] || die "找不到資料庫：${DB_PATH}（服務是否已啟動並建立 DB？）"

mkdir -p "${BACKUP_DIR}"
# 備份含完整交易/通知歷史，比照 DB 保護：目錄 750、檔案 600（見下方）。
chmod 750 "${BACKUP_DIR}" 2>/dev/null || true

# 防止兩個備份同時執行（flock 不存在時略過，不阻擋備份）
if command -v flock >/dev/null 2>&1; then
  exec 9>"${BACKUP_DIR}/.backup.lock"
  flock -n 9 || die "已有另一個備份正在執行，已停止。"
fi

TIMESTAMP="$(date +%Y%m%d-%H%M%S)"
if [[ -n "${LABEL}" ]]; then
  DEST="${BACKUP_DIR}/monitor-${TIMESTAMP}-${LABEL}.db"
else
  DEST="${BACKUP_DIR}/monitor-${TIMESTAMP}.db"
fi
TMP_DEST="${DEST}.tmp.$$"

# 同一秒內重跑時避免覆蓋既有備份
if [[ -e "${DEST}" ]]; then
  DEST="${DEST%.db}-$$.db"
  TMP_DEST="${DEST}.tmp.$$"
fi

cleanup_tmp() { rm -f "${TMP_DEST}" "${TMP_DEST}-wal" "${TMP_DEST}-shm"; }
# EXIT 也清暫存：Python 步驟失敗時不留半成品（成功 mv 後暫存已不存在）。
trap cleanup_tmp EXIT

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

# 備份檔改回 DELETE journal 並 checkpoint，讓備份是單一自足檔案，
# 不在備份目錄留下 -wal/-shm 殘檔（還原/搬移時也不依賴 sidecar）。
rw = sqlite3.connect(tmp_dest, timeout=30)
try:
    rw.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    rw.execute("PRAGMA journal_mode=DELETE")
    rw.commit()
finally:
    rw.close()
for suffix in ("-wal", "-shm"):
    Path(tmp_dest + suffix).unlink(missing_ok=True)
PYEOF

chmod 600 "${TMP_DEST}"
mv "${TMP_DEST}" "${DEST}"

# checksum + metadata sidecar（schema 版本供 restore 相容性檢查；不含機密）
DEST="${DEST}" python3 - <<'PYEOF'
import hashlib, json, os, sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
dest = Path(os.environ["DEST"])
digest = hashlib.sha256(dest.read_bytes()).hexdigest()
Path(str(dest) + ".sha256").write_text(f"{digest}  {dest.name}\n", encoding="utf-8")
schema = None
try:
    conn = sqlite3.connect("file:" + quote(str(dest)) + "?mode=ro", uri=True, timeout=30)
    try:
        row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
        schema = row[0] if row else None
    except sqlite3.Error:
        schema = None
    finally:
        conn.close()
except sqlite3.Error:
    schema = None
meta = {"file": dest.name, "sha256": digest, "schema_version": schema,
        "size_bytes": dest.stat().st_size,
        "created_at": datetime.now(timezone.utc).isoformat()}
Path(str(dest) + ".meta.json").write_text(
    json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(f"[backup] sha256={digest[:16]}… schema_version={schema}")
PYEOF
chmod 600 "${DEST}.sha256" "${DEST}.meta.json"

# 以 root 執行時，把備份交給 etfmon（若該使用者存在），方便還原時讀取
if [[ "${EUID}" -eq 0 ]] && id etfmon >/dev/null 2>&1; then
  chown etfmon:etfmon "${DEST}" "${DEST}.sha256" "${DEST}.meta.json" || true
fi

SIZE="$(du -h "${DEST}" | cut -f1)"
log "備份完成：${DEST}（${SIZE}）"

# --- 保留最近 KEEP 份「未帶標籤」的例行備份，刪除更舊的 ---
# 帶標籤備份（如 pre-update）永不被此政策刪除，須人工清理；
# BACKUP_KEEP=0 表示全部保留。只處理 monitor-<YYYYMMDD>-<HHMMSS>.db
# 及其 sidecar，不碰目錄內其他檔案。
if [[ "${KEEP}" -eq 0 ]]; then
  log "BACKUP_KEEP=0，保留全部備份，不自動刪除。"
else
  shopt -s nullglob
  backups=()
  for candidate in "${BACKUP_DIR}"/monitor-*.db; do
    if [[ "$(basename "${candidate}")" =~ ^monitor-[0-9]{8}-[0-9]{6}\.db$ ]]; then
      backups+=( "${candidate}" )
    fi
  done
  shopt -u nullglob
  if [[ "${#backups[@]}" -gt "${KEEP}" ]]; then
    mapfile -t sorted < <(printf '%s\n' "${backups[@]}" | LC_ALL=C sort)
    remove_count=$(( ${#sorted[@]} - KEEP ))
    for ((i = 0; i < remove_count; i++)); do
      log "刪除過期例行備份（保留最近 ${KEEP} 份）：${sorted[i]}"
      rm -f "${sorted[i]}" "${sorted[i]}.sha256" "${sorted[i]}.meta.json"
    done
  fi
fi

log "目前備份份數：$(find "${BACKUP_DIR}" -maxdepth 1 -name 'monitor-*.db' | wc -l)（上限 ${KEEP}）"

# 最後一行輸出備份檔路徑，方便 update.sh 等腳本擷取
echo "${DEST}"
