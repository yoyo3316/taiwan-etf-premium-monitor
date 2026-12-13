#!/usr/bin/env bash
# 台灣 ETF 折溢價監控 v2.2 — 程式更新（版本固定、備份先行、相容回復）
#
# 用法：
#   sudo /opt/etf-monitor/v2/scripts/update.sh [ref]
#   ref 可以是分支名、release tag，或完整 40 字元 commit SHA。
#   未指定時預設 v2.2-production-readiness（可用 ETF_UPDATE_REF 覆寫；
#   舊名 ETF_UPDATE_BRANCH 仍接受，但新部署請用 ETF_UPDATE_REF）。
#   正式部署建議固定 tag 或完整 SHA，避免分支移動造成不可重現的更新。
#
# 流程（順序即安全保證）：
#   1. 確認版本：fetch 後把 ref 解析成完整 commit，印出新舊 commit、
#      程式 VERSION 與 SCHEMA_VERSION；ref 不存在/不合法直接中止。
#      目標 config 若 live_fetch_enabled=true 或 host 非 127.0.0.1，
#      預設中止（正式擷取未授權、儀表板不得公開）；確定已授權才
#      ETF_ALLOW_LIVE_FETCH=1 / ETF_ALLOW_NON_LOOPBACK=1 明確放行。
#      現有 DB schema 比目標程式新 → 中止（不把新 DB 交給舊程式）。
#   2. 備份 DB 與設定：帶標籤 pre-update 的一致性備份（永不被保留
#      政策自動刪）+ 現行 config.json 副本 + env 檔 checksum 清單
#      （env 本身不複製、不修改，避免多一份機密副本）。
#      DB 存在但備份失敗 → 中止，程式未變更。
#   3. 跑測試：在暫存目錄展開目標版本，py_compile + --selftest +
#      config JSON 驗證（暫存資料目錄，不碰正式 DB）。失敗不切換。
#   4. 安全停舊服務：systemctl stop 並確認 inactive（維護旗標讓
#      watchdog 在更新期間不擅自重啟）。
#   5. 更新 + schema 遷移：checkout 目標 commit、同步程式檔；以新版
#      程式對正式 DB 執行 migrate 並驗證 schema_version 與
#      integrity_check，通過後才啟動。
#   6. 啟動並驗證：/health/live 回應、其 version 與目標 VERSION 一致、
#      部署標記 .deployed-commit 與目標 commit 一致。
#   7. 失敗相容回復：停機後任一步失敗，自動回復舊程式；若 DB 已被
#      新版遷移（schema 變新）或遷移中途失敗，先以 pre-update 備份
#      還原 DB 再啟舊版——絕不讓舊版直接開新版 DB。無備份可用時
#      寧可不啟動並印出人工步驟，也不冒險。
#
# 保證不覆蓋/不刪除：
#   - 環境變數檔（預設 /etc/etf-monitor/etf-monitor.env）：只讀 checksum。
#   - 資料庫：只備份與（必要時）遷移；回復時以更新前備份還原。
#   - 備份目錄：只新增；pre-update 標籤備份不被自動清理。
#   已是目標版本且健康時直接結束（可重複執行、idempotent）；
#   ETF_UPDATE_FORCE_RESTART=1 可強制走完整流程。
#
# 可用環境變數覆寫：
#   ETF_UPDATE_REF / ETF_UPDATE_BRANCH  目標 ref（命令列參數優先）
#   ETF_REPO_DIR     Git repo 路徑（預設自動偵測）
#   APP_DIR          部署目錄（預設 /opt/etf-monitor）
#   ETF_DATA_DIR / ETF_DB_PATH  資料目錄 / DB 路徑
#   BACKUP_DIR       備份目錄（預設 /var/backups/etf-monitor）
#   ENV_FILE         環境變數檔（預設 /etc/etf-monitor/etf-monitor.env）
#   SERVICE_NAME     systemd 服務名（預設 etf-monitor）
#   HEALTH_LIVE_URL  健康檢查位址（預設 http://127.0.0.1:8765/health/live）
#   SKIP_SYSTEMCTL=1 跳過停/啟服務（僅供測試）

set -euo pipefail
umask 077

APP_DIR="${APP_DIR:-/opt/etf-monitor}"
SERVICE_NAME="${SERVICE_NAME:-etf-monitor}"
DATA_DIR="${ETF_DATA_DIR:-/var/lib/etf-monitor}"
DB_PATH="${ETF_DB_PATH:-${DATA_DIR}/monitor.db}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/etf-monitor}"
ENV_FILE="${ENV_FILE:-/etc/etf-monitor/etf-monitor.env}"
HEALTH_LIVE_URL="${HEALTH_LIVE_URL:-http://127.0.0.1:8765/health/live}"
DEFAULT_REF="v2.2-production-readiness"
REF="${1:-${ETF_UPDATE_REF:-${ETF_UPDATE_BRANCH:-${DEFAULT_REF}}}}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MAINTENANCE_FILE="${WATCHDOG_MAINTENANCE_FILE:-${DATA_DIR}/watchdog-maintenance}"

log()  { echo "[update] $*"; }
warn() { echo "[update][警告] $*" >&2; }
die()  { echo "[update][錯誤] $*" >&2; exit 1; }

if [[ "${REF}" == "-h" || "${REF}" == "--help" ]]; then
  echo "用法：sudo update.sh [分支|tag|完整commit SHA]（預設 ${DEFAULT_REF}）"
  exit 0
fi
[[ $# -le 1 ]] || die "參數過多。用法：sudo update.sh [ref]"
# ref 白名單：擋掉選項注入（-x）、路徑穿越（..）與 shell 特殊字元。
if [[ ! "${REF}" =~ ^[A-Za-z0-9][A-Za-z0-9._/-]*$ || "${REF}" == *".."* || "${REF}" == *"//"* || "${REF}" == */ ]]; then
  die "ref 格式不合法：「${REF}」（只允許分支/tag 名或完整 commit SHA）"
fi

# --- 偵測 Git repo ---
REPO_DIR=""
if [[ -n "${ETF_REPO_DIR:-}" ]]; then
  REPO_DIR="${ETF_REPO_DIR}"
elif [[ -d "${SCRIPT_DIR}/../../.git" ]]; then
  REPO_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
elif [[ -d "${APP_DIR}/.git" ]]; then
  REPO_DIR="${APP_DIR}"
fi
if [[ -z "${REPO_DIR}" || ! -d "${REPO_DIR}/.git" ]]; then
  cat >&2 <<EOF
[update][錯誤] 找不到 Git repo，無法自動更新到「${REF}」。
[update] 手動更新步驟：
[update]   1. git fetch origin && git checkout ${REF}（tag/SHA 亦可）
[update]   2. python3 v2/server.py --selftest
[update]   3. 先備份 DB（backup.sh），再把 v2/server.py、v2/config.json、
[update]      v2/scripts/*.sh、v2/etf-monitor.service 複製到 ${APP_DIR}/
[update]      （不要覆蓋 ${ENV_FILE} 與 ${DB_PATH}）
[update]   4. sudo systemctl restart ${SERVICE_NAME} && curl ${HEALTH_LIVE_URL}
[update] 或設定 ETF_REPO_DIR=<repo 路徑> 後重跑本腳本。
EOF
  exit 1
fi
command -v git >/dev/null 2>&1 || die "主機未安裝 git，請先 sudo apt-get install -y git。"
command -v python3 >/dev/null 2>&1 || die "主機未安裝 python3。"

# 防止兩個更新同時執行
mkdir -p "${BACKUP_DIR}" 2>/dev/null || true
if command -v flock >/dev/null 2>&1; then
  exec 9>"${BACKUP_DIR}/.update.lock"
  flock -n 9 || die "已有另一個更新正在執行，已停止。"
fi

cd "${REPO_DIR}"
if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
  git status --short >&2
  die "repo 有未提交的變更，已中止更新。請先提交或 stash。"
fi
OLD_COMMIT="$(git rev-parse HEAD)"
OLD_REF="$(git rev-parse --abbrev-ref HEAD)"
log "目前版本：${OLD_COMMIT}（${OLD_REF}），目標 ref：${REF}"

# --- 1. 確認版本：fetch 並解析成完整 commit ---
if [[ "${ETF_UPDATE_NO_FETCH:-0}" == "1" ]]; then
  warn "ETF_UPDATE_NO_FETCH=1，略過 fetch，只用本機已有的 ref（離線/測試用）。"
elif git remote get-url origin >/dev/null 2>&1; then
  log "拉取 origin（tags 一併）…"
  git fetch --tags origin >/dev/null 2>&1 || die "git fetch 失敗（網路問題？）。程式未變更，服務未重啟。"
else
  warn "repo 無 origin remote，略過 fetch，只用本機已有的 ref。"
fi
TARGET_COMMIT=""
if [[ "${REF}" =~ ^[0-9a-fA-F]{40}$ ]]; then
  # 完整 SHA：必須是本機已知的 commit 物件（fetch 後仍不存在 = 不在遠端歷史內）
  if git cat-file -e "${REF}^{commit}" 2>/dev/null; then
    TARGET_COMMIT="$(git rev-parse "${REF}^{commit}")"
  else
    die "找不到 commit ${REF}（請確認 SHA 完整且已 push 到 origin）。"
  fi
elif git show-ref --verify --quiet "refs/tags/${REF}"; then
  TARGET_COMMIT="$(git rev-parse "refs/tags/${REF}^{commit}")"
  log "ref「${REF}」解析為 tag。"
elif git show-ref --verify --quiet "refs/remotes/origin/${REF}"; then
  TARGET_COMMIT="$(git rev-parse "refs/remotes/origin/${REF}^{commit}")"
  log "ref「${REF}」解析為分支 origin/${REF}。"
elif git show-ref --verify --quiet "refs/heads/${REF}"; then
  TARGET_COMMIT="$(git rev-parse "refs/heads/${REF}^{commit}")"
  warn "ref「${REF}」只存在於本機分支（無 origin 對應），以本機版本為準。"
else
  die "找不到 ref「${REF}」（分支/tag 都不存在於 origin）。"
fi
log "目標版本：${TARGET_COMMIT}"

# 在暫存目錄展開目標版本做檢查/測試，完全不動工作區與運行中服務
STAGE_DIR="$(mktemp -d)"
cleanup_stage() { rm -rf "${STAGE_DIR}"; }
trap cleanup_stage EXIT
git archive "${TARGET_COMMIT}" | tar -x -C "${STAGE_DIR}"
[[ -f "${STAGE_DIR}/v2/server.py" && -f "${STAGE_DIR}/v2/config.json" ]] \
  || die "目標版本缺少 v2/server.py 或 v2/config.json，內容不完整，已中止。"

parse_const() {  # parse_const <file> <NAME> → 值（字串去引號/數字原樣）
  grep -E "^$2[[:space:]]*=" "$1" | head -n 1 \
    | sed -E 's/^[^=]+=[[:space:]]*//; s/^"//; s/"[[:space:]]*$//; s/[[:space:]]+$//' || true
}
NEW_VERSION="$(parse_const "${STAGE_DIR}/v2/server.py" VERSION)"
NEW_SCHEMA="$(parse_const "${STAGE_DIR}/v2/server.py" SCHEMA_VERSION)"
OLD_VERSION=""; OLD_SCHEMA=""
if [[ -f "${APP_DIR}/v2/server.py" ]]; then
  OLD_VERSION="$(parse_const "${APP_DIR}/v2/server.py" VERSION)"
  OLD_SCHEMA="$(parse_const "${APP_DIR}/v2/server.py" SCHEMA_VERSION)"
fi
log "程式版本：${OLD_VERSION:-未知}（schema ${OLD_SCHEMA:-未知}）→ ${NEW_VERSION:-未知}（schema ${NEW_SCHEMA:-未知}）"
[[ "${NEW_SCHEMA}" =~ ^[0-9]+$ ]] || die "無法解析目標程式 SCHEMA_VERSION，已中止。"

# 目標 config 安全預設閘門
STAGE_DIR="${STAGE_DIR}" python3 - <<'PYEOF' || exit 1
import json, os, sys
from pathlib import Path
cfg = json.loads((Path(os.environ["STAGE_DIR"]) / "v2/config.json").read_text(encoding="utf-8"))
problems = []
if cfg.get("live_fetch_enabled") is not False and os.environ.get("ETF_ALLOW_LIVE_FETCH") != "1":
    problems.append("live_fetch_enabled 不是 false（正式擷取未授權；確定已授權才設 ETF_ALLOW_LIVE_FETCH=1）")
if cfg.get("notify_enabled") is not False and os.environ.get("ETF_ALLOW_NOTIFY") != "1":
    problems.append("notify_enabled 不是 false（正式通知未授權；確定已授權才設 ETF_ALLOW_NOTIFY=1）")
if cfg.get("host") != "127.0.0.1" and os.environ.get("ETF_ALLOW_NON_LOOPBACK") != "1":
    problems.append(f"host={cfg.get('host')!r} 不是 127.0.0.1（儀表板不得公開；確定要改才設 ETF_ALLOW_NON_LOOPBACK=1）")
for p in problems:
    print(f"[update][錯誤] 目標 config 不安全：{p}", file=sys.stderr)
sys.exit(1 if problems else 0)
PYEOF
log "目標 config 安全預設檢查通過（live_fetch/notify/host）。"

# 現有 DB schema 不得比目標程式新
db_schema() {  # 印出 DB 的 schema_version（無 DB/無表時印空字串）
  DB_PATH="$1" python3 - <<'PYEOF'
import os, sqlite3
from pathlib import Path
from urllib.parse import quote
path = os.environ["DB_PATH"]
if not Path(path).exists():
    print("")
else:
    try:
        conn = sqlite3.connect("file:" + quote(path) + "?mode=ro", uri=True, timeout=30)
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
}
CURRENT_DB_SCHEMA="$(db_schema "${DB_PATH}")"
if [[ -n "${CURRENT_DB_SCHEMA}" ]]; then
  log "現有 DB schema_version=${CURRENT_DB_SCHEMA}"
  if [[ "${CURRENT_DB_SCHEMA}" -gt "${NEW_SCHEMA}" ]]; then
    die "現有 DB schema（${CURRENT_DB_SCHEMA}）比目標程式（${NEW_SCHEMA}）新，拒絕降版把新 DB 交給舊程式。請改用較新的 ref，或先以對應版本備份還原 DB。"
  fi
fi

# 已是目標版本：驗證健康後直接結束（idempotent）
health_version() {
  curl -fsS --connect-timeout 2 -m 5 "${HEALTH_LIVE_URL}" 2>/dev/null \
    | python3 -c 'import json,sys; print(json.load(sys.stdin).get("version",""))' 2>/dev/null || true
}
if [[ "${OLD_COMMIT}" == "${TARGET_COMMIT}" && "${ETF_UPDATE_FORCE_RESTART:-0}" != "1" ]]; then
  if [[ "${SKIP_SYSTEMCTL:-0}" == "1" || "$(health_version)" == "${NEW_VERSION}" ]]; then
    log "已是目標版本 ${TARGET_COMMIT}（VERSION=${NEW_VERSION}），無需更新。"
    exit 0
  fi
  warn "已是目標 commit 但健康檢查未通過，將走完整流程重新部署。"
fi

# --- 2. 備份 DB 與設定（停機前完成；DB 存在時備份失敗即中止） ---
BACKUP_PATH=""
CONFIG_BACKUP=""
UNIT_BACKUP=""
UNIT_CHANGED=0
BACKUP_SCRIPT="${SCRIPT_DIR}/backup.sh"
[[ -f "${BACKUP_SCRIPT}" ]] || BACKUP_SCRIPT="${STAGE_DIR}/v2/scripts/backup.sh"
if [[ -f "${DB_PATH}" ]]; then
  [[ -f "${BACKUP_SCRIPT}" ]] || die "找不到 backup.sh 且 DB 存在，拒絕在無備份下更新。"
  log "更新前備份資料庫（標籤 pre-update，不被保留政策自動刪）…"
  BACKUP_OUTPUT="$(ETF_DATA_DIR="${DATA_DIR}" ETF_DB_PATH="${DB_PATH}" \
    BACKUP_DIR="${BACKUP_DIR}" BACKUP_LABEL="pre-update" \
    bash "${BACKUP_SCRIPT}")" || die "備份失敗，已中止更新（程式未變更、服務未停）。"
  echo "${BACKUP_OUTPUT}"
  BACKUP_PATH="$(echo "${BACKUP_OUTPUT}" | tail -n 1)"
  [[ -f "${BACKUP_PATH}" ]] || die "備份檔不存在：${BACKUP_PATH}，已中止。"
  log "更新前備份：${BACKUP_PATH}"
else
  warn "尚無 DB（${DB_PATH}），略過 DB 備份（首次部署）。"
fi

STAMP="$(date +%Y%m%d-%H%M%S)"
mkdir -p "${BACKUP_DIR}"
if [[ -f "${APP_DIR}/v2/config.json" ]]; then
  CONFIG_BACKUP="${BACKUP_DIR}/config-pre-update-${STAMP}.json"
  install -m 0600 "${APP_DIR}/v2/config.json" "${CONFIG_BACKUP}"
  log "現行 config 備份：${CONFIG_BACKUP}"
fi
if [[ -f "${ENV_FILE}" ]]; then
  # 只記錄 checksum/權限，不複製機密內容；env 檔全程不修改。
  ENV_MANIFEST="${BACKUP_DIR}/env-manifest-pre-update-${STAMP}.txt"
  { echo "file=${ENV_FILE}"
    echo "sha256=$(sha256sum "${ENV_FILE}" | cut -d' ' -f1)"
    echo "mode=$(stat -c %a "${ENV_FILE}") owner=$(stat -c %U:%G "${ENV_FILE}")"
  } > "${ENV_MANIFEST}"
  chmod 600 "${ENV_MANIFEST}"
  log "env 檔未修改，checksum 清單：${ENV_MANIFEST}"
fi

# --- 3. 測試（停機前先測；暫存資料目錄，不碰正式 DB） ---
log "執行目標版本測試：py_compile + --selftest…"
python3 -m py_compile "${STAGE_DIR}/v2/server.py" || die "py_compile 失敗，未變更任何程式。"
SELFTEST_DATA_DIR="$(mktemp -d)"
if ! ETF_DATA_DIR="${SELFTEST_DATA_DIR}" ETF_CONFIG="${STAGE_DIR}/v2/config.json" \
     python3 "${STAGE_DIR}/v2/server.py" --selftest; then
  rm -rf "${SELFTEST_DATA_DIR}"
  die "自我測試失敗，未同步程式、未重啟服務（舊版仍在運行）。"
fi
rm -rf "${SELFTEST_DATA_DIR}"
log "自我測試通過。"

# --- 停機後失敗的相容回復 ---
SERVICE_STOPPED=0
MIGRATION_STARTED=0
sync_program_files() {  # sync_program_files <來源根目錄>
  local src_root="$1"
  if [[ "$(readlink -f "${src_root}")" == "$(readlink -f "${APP_DIR}")" ]]; then
    return 0
  fi
  install -d -m 0750 "${APP_DIR}/v2" "${APP_DIR}/v2/scripts"
  install -m 0644 "${src_root}/v2/server.py"   "${APP_DIR}/v2/server.py"
  install -m 0644 "${src_root}/v2/config.json" "${APP_DIR}/v2/config.json"
  local script
  shopt -s nullglob
  for script in "${src_root}/v2/scripts"/*.sh; do
    install -m 0750 "${script}" "${APP_DIR}/v2/scripts/$(basename "${script}")"
  done
  shopt -u nullglob
  if [[ "${EUID}" -eq 0 ]] && id etfmon >/dev/null 2>&1; then
    chown -R root:etfmon "${APP_DIR}/v2" || true
  fi
}
restore_db_from_backup() {
  # 以 pre-update 備份還原 DB（服務必須已停止）。成功回 0。
  [[ -n "${BACKUP_PATH}" && -f "${BACKUP_PATH}" ]] || return 1
  BACKUP_PATH="${BACKUP_PATH}" DB_PATH="${DB_PATH}" python3 - <<'PYEOF'
import os, sqlite3, sys
from pathlib import Path
from urllib.parse import quote
src_path, dst_path = os.environ["BACKUP_PATH"], os.environ["DB_PATH"]
for suffix in ("-wal", "-shm"):
    Path(dst_path + suffix).unlink(missing_ok=True)
Path(dst_path).unlink(missing_ok=True)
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
sys.exit(0 if result == "ok" else 1)
PYEOF
}
compatible_rollback() {
  local reason="$1"
  warn "更新失敗（${reason}），執行相容回復…"
  if [[ "${SKIP_SYSTEMCTL:-0}" != "1" ]]; then
    systemctl stop "${SERVICE_NAME}" >/dev/null 2>&1 || true
  fi
  # DB 若已被新版遷移或遷移中途失敗，必須先還原備份，舊版才能開。
  local now_schema
  now_schema="$(db_schema "${DB_PATH}")"
  if [[ "${MIGRATION_STARTED}" -eq 1 || ( -n "${now_schema}" && -n "${OLD_SCHEMA}" && "${now_schema}" -gt "${OLD_SCHEMA}" ) ]]; then
    if restore_db_from_backup; then
      log "已以 pre-update 備份還原 DB（舊版可安全開啟）。"
      if [[ "${EUID}" -eq 0 ]] && id etfmon >/dev/null 2>&1; then
        chown etfmon:etfmon "${DB_PATH}" || true
      fi
      chmod 600 "${DB_PATH}" || true
    else
      warn "無法還原 DB 備份（${BACKUP_PATH:-無}）。為避免舊版開啟不相容 DB，不啟動服務。"
      warn "人工處理：以 restore.sh 還原 ${BACKUP_PATH:-<pre-update 備份>} 後再啟動舊版。"
      rm -f "${MAINTENANCE_FILE}" || true
      exit 1
    fi
  fi
  # 回復舊程式
  git -C "${REPO_DIR}" checkout --quiet "${OLD_COMMIT}" || warn "git checkout 舊 commit 失敗，請人工處理：cd ${REPO_DIR} && git checkout ${OLD_COMMIT}"
  local old_stage
  old_stage="$(mktemp -d)"
  if git -C "${REPO_DIR}" archive "${OLD_COMMIT}" | tar -x -C "${old_stage}"; then
    sync_program_files "${old_stage}" || warn "同步舊程式檔失敗，請人工複製 ${old_stage}/v2/ 到 ${APP_DIR}/v2/"
  fi
  rm -rf "${old_stage}"
  # 現場 config 可能與舊 commit 不同：以更新前備份精確回復，不用舊版預設值
  if [[ -n "${CONFIG_BACKUP}" && -f "${CONFIG_BACKUP}" ]]; then
    install -m 0644 "${CONFIG_BACKUP}" "${APP_DIR}/v2/config.json" \
      || warn "回復現場 config 失敗，請人工複製 ${CONFIG_BACKUP} 到 ${APP_DIR}/v2/config.json"
  fi
  # systemd unit 若已換新版，一併回復舊版並 daemon-reload
  if [[ "${UNIT_CHANGED}" -eq 1 && -n "${UNIT_BACKUP}" && -f "${UNIT_BACKUP}" ]]; then
    install -m 0644 "${UNIT_BACKUP}" "/etc/systemd/system/${SERVICE_NAME}.service" \
      || warn "回復 systemd unit 失敗，請人工複製 ${UNIT_BACKUP}"
    systemctl daemon-reload || warn "systemctl daemon-reload 失敗，請人工執行"
  fi
  echo "${OLD_COMMIT}" > "${APP_DIR}/v2/.deployed-commit" 2>/dev/null || true
  rm -f "${MAINTENANCE_FILE}" || true
  if [[ "${SKIP_SYSTEMCTL:-0}" != "1" ]]; then
    systemctl start "${SERVICE_NAME}" || warn "舊版服務啟動失敗：systemctl status ${SERVICE_NAME}"
  fi
  warn "已回復舊版 ${OLD_COMMIT}。更新前備份保留於：${BACKUP_PATH:-（無 DB）}"
  exit 1
}

# --- 4. 安全停舊服務 ---
if [[ "${SKIP_SYSTEMCTL:-0}" == "1" ]]; then
  warn "SKIP_SYSTEMCTL=1，略過停/啟服務（僅供測試）。"
else
  [[ "${EUID}" -eq 0 ]] || die "停/啟服務需要 root，請以 sudo 重跑（程式尚未變更）。"
  mkdir -p "$(dirname "${MAINTENANCE_FILE}")" 2>/dev/null || true
  : > "${MAINTENANCE_FILE}" || true
  log "停止服務 ${SERVICE_NAME}…"
  systemctl stop "${SERVICE_NAME}" || die "systemctl stop 失敗，已中止（程式未變更）。維護旗標：${MAINTENANCE_FILE}（確認後移除）"
  SERVICE_STOPPED=1
  for _ in $(seq 1 30); do
    [[ "$(systemctl is-active "${SERVICE_NAME}" 2>/dev/null || true)" != "active" ]] && break
    sleep 1
  done
  if [[ "$(systemctl is-active "${SERVICE_NAME}" 2>/dev/null || true)" == "active" ]]; then
    rm -f "${MAINTENANCE_FILE}" || true
    die "服務未在 30 秒內停止，已中止更新（程式未變更）。"
  fi
fi

# --- 5. 更新 + schema 遷移 ---
log "切換 repo 到目標 commit ${TARGET_COMMIT}…"
git checkout --quiet "${TARGET_COMMIT}" || compatible_rollback "git checkout 目標 commit 失敗"
sync_program_files "${REPO_DIR}" || compatible_rollback "同步程式檔失敗"

# systemd unit 若有變更一併安裝（只在正式部署路徑）
if [[ "${SKIP_SYSTEMCTL:-0}" != "1" && -f "${REPO_DIR}/v2/etf-monitor.service" ]]; then
  if ! cmp -s "${REPO_DIR}/v2/etf-monitor.service" "/etc/systemd/system/${SERVICE_NAME}.service" 2>/dev/null; then
    log "systemd unit 有變更，安裝新版並 daemon-reload…"
    if [[ -f "/etc/systemd/system/${SERVICE_NAME}.service" ]]; then
      UNIT_BACKUP="${BACKUP_DIR}/unit-pre-update-${STAMP}.service"
      install -m 0600 "/etc/systemd/system/${SERVICE_NAME}.service" "${UNIT_BACKUP}"
    fi
    UNIT_CHANGED=1
    install -m 0644 "${REPO_DIR}/v2/etf-monitor.service" "/etc/systemd/system/${SERVICE_NAME}.service" \
      || compatible_rollback "安裝 systemd unit 失敗"
    systemctl daemon-reload || compatible_rollback "systemctl daemon-reload 失敗"
  fi
fi

if [[ -f "${DB_PATH}" ]]; then
  log "執行 schema 遷移（新版程式 open_db → migrate）並驗證…"
  MIGRATION_STARTED=1
  if ! APP_DIR="${APP_DIR}" DB_PATH="${DB_PATH}" NEW_SCHEMA="${NEW_SCHEMA}" python3 - <<'PYEOF'
import importlib.util, os, sqlite3, sys
from pathlib import Path
from urllib.parse import quote
spec = importlib.util.spec_from_file_location(
    "etf_server", Path(os.environ["APP_DIR"]) / "v2/server.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
conn = module.open_db(Path(os.environ["DB_PATH"]))  # runs migrate()
try:
    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    schema = row[0] if row else None
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
finally:
    conn.close()
expected = int(os.environ["NEW_SCHEMA"])
print(f"[update] 遷移後 schema_version={schema}（預期 {expected}）integrity={integrity}")
sys.exit(0 if schema == expected and integrity == "ok" else 1)
PYEOF
  then
    compatible_rollback "schema 遷移或驗證失敗"
  fi
  if [[ "${EUID}" -eq 0 ]] && id etfmon >/dev/null 2>&1; then
    chown etfmon:etfmon "${DB_PATH}" || true
  fi
  chmod 600 "${DB_PATH}" || true
else
  log "尚無 DB，服務首次啟動時會建立並遷移到 schema ${NEW_SCHEMA}。"
fi

echo "${TARGET_COMMIT}" > "${APP_DIR}/v2/.deployed-commit"
chmod 644 "${APP_DIR}/v2/.deployed-commit" || true

# --- 6. 啟動並驗證健康與實際版本 ---
if [[ "${SKIP_SYSTEMCTL:-0}" != "1" ]]; then
  log "啟動服務 ${SERVICE_NAME}…"
  systemctl start "${SERVICE_NAME}" || compatible_rollback "systemctl start 失敗"
fi
# 維護旗標保留到健康與版本驗證通過後才移除，避免 watchdog 在驗證/
# 回復期間擅自重啟服務。

log "等待服務就緒，檢查 ${HEALTH_LIVE_URL} …"
healthy=0
for _ in $(seq 1 30); do
  if [[ "$(health_version)" == "${NEW_VERSION}" ]]; then
    healthy=1
    break
  fi
  sleep 1
done
if [[ "${healthy}" -ne 1 ]]; then
  warn "/health/live 未在 30 秒內回應預期 VERSION=${NEW_VERSION}（實際：$(health_version)）。"
  [[ "${SKIP_SYSTEMCTL:-0}" == "1" ]] || warn "日誌：sudo journalctl -u ${SERVICE_NAME} -n 100 --no-pager"
  compatible_rollback "健康檢查或版本驗證失敗"
fi

DEPLOYED_COMMIT="$(cat "${APP_DIR}/v2/.deployed-commit" 2>/dev/null || true)"
[[ "${DEPLOYED_COMMIT}" == "${TARGET_COMMIT}" ]] \
  || compatible_rollback "部署標記 commit 不符（${DEPLOYED_COMMIT} != ${TARGET_COMMIT}）"
ACTUAL_VERSION="$(python3 "${APP_DIR}/v2/server.py" --version 2>/dev/null || true)"
[[ "${ACTUAL_VERSION}" == "${NEW_VERSION}" ]] \
  || compatible_rollback "部署程式 --version 不符（${ACTUAL_VERSION} != ${NEW_VERSION}）"

rm -f "${MAINTENANCE_FILE}" || true
log "健康檢查通過：/health/live VERSION=${NEW_VERSION}，commit=${TARGET_COMMIT}"
log "更新完成：${OLD_COMMIT} → ${TARGET_COMMIT}（ref ${REF}）"
[[ -n "${BACKUP_PATH}" ]] && log "更新前備份保留於：${BACKUP_PATH}（標籤 pre-update，不自動刪除）"
