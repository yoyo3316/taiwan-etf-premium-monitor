#!/usr/bin/env bash
# 台灣 ETF 折溢價監控 v2.1 — 程式更新
#
# 用法：
#   sudo /opt/etf-monitor/v2/scripts/update.sh [分支名稱]
#   sudo ETF_UPDATE_BRANCH=<分支> /opt/etf-monitor/v2/scripts/update.sh
#   未指定分支時，預設使用 v2-persistent-monitor。
#
# 流程：
#   1. 先備份 DB（呼叫同目錄的 backup.sh，SQLite Backup API 一致性備份）。
#   2. 從 Git 拉取指定分支（fetch + checkout + pull --ff-only，不做 merge）。
#   3. 跑離線自我測試：python3 v2/server.py --selftest（用暫存資料目錄，不碰正式 DB）。
#   4. 同步程式檔到 /opt/etf-monitor（來源 repo 與部署目錄不同時）。
#   5. 重啟服務，檢查 /health/live。
#   任一步驟失敗都會印出回滾步驟；本腳本不會自動回滾，以免掩蓋問題。
#
# 保證不覆蓋：
#   - 環境變數檔 /etc/etf-monitor/etf-monitor.env（不在 repo 內，本腳本不觸碰）
#   - 資料庫 /var/lib/etf-monitor/monitor.db（只備份，不寫入）
#   - 備份目錄 /var/backups/etf-monitor（只新增備份，依保留政策清理舊份）
#
# 若主機上沒有 Git repo（例如用檔案複製方式部署），本腳本會在備份後
# 印出手動更新步驟並停止，不會亂改程式。
#
# 可用環境變數覆寫：
#   ETF_REPO_DIR     Git repo 路徑（預設：自動偵測，見下方說明）
#   ETF_UPDATE_BRANCH 預設分支（命令列參數優先）
#   APP_DIR          部署目錄（預設 /opt/etf-monitor）
#   SERVICE_NAME     systemd 服務名（預設 etf-monitor）

set -euo pipefail

APP_DIR="${APP_DIR:-/opt/etf-monitor}"
SERVICE_NAME="${SERVICE_NAME:-etf-monitor}"
BRANCH="${1:-${ETF_UPDATE_BRANCH:-v2-persistent-monitor}}"
ENV_FILE="/etc/etf-monitor/etf-monitor.env"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

log()  { echo "[update] $*"; }
warn() { echo "[update][警告] $*" >&2; }
die()  { echo "[update][錯誤] $*" >&2; exit 1; }

if [[ "${BRANCH}" == "-h" || "${BRANCH}" == "--help" ]]; then
  echo "用法：sudo update.sh [分支名稱]（預設 v2-persistent-monitor）"
  exit 0
fi
[[ $# -le 1 ]] || die "參數過多。用法：sudo update.sh [分支名稱]"

# ---------------------------------------------------------------------------
# 偵測 Git repo 位置：
#   1. ETF_REPO_DIR 明確指定
#   2. 本腳本所在的 repo（<repo>/v2/scripts/update.sh → <repo>）
#   3. 部署目錄 /opt/etf-monitor 本身就是 repo
# ---------------------------------------------------------------------------
REPO_DIR=""
if [[ -n "${ETF_REPO_DIR:-}" ]]; then
  REPO_DIR="${ETF_REPO_DIR}"
elif [[ -d "${SCRIPT_DIR}/../../.git" ]]; then
  REPO_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
elif [[ -d "${APP_DIR}/.git" ]]; then
  REPO_DIR="${APP_DIR}"
fi

OLD_COMMIT=""
BACKUP_PATH=""

print_rollback_steps() {
  cat >&2 <<EOF

[update] ===== 回滾步驟（手動執行）=====
  1. 回到更新前的程式版本：
EOF
  if [[ -n "${REPO_DIR}" && -n "${OLD_COMMIT}" ]]; then
    cat >&2 <<EOF
       cd ${REPO_DIR} && git checkout ${OLD_COMMIT}
EOF
    if [[ "${REPO_DIR}" != "${APP_DIR}" ]]; then
      cat >&2 <<EOF
       sudo install -m 0644 ${REPO_DIR}/v2/server.py   ${APP_DIR}/v2/server.py
       sudo install -m 0644 ${REPO_DIR}/v2/config.json ${APP_DIR}/v2/config.json
EOF
    fi
  else
    cat >&2 <<EOF
       （無 Git repo：請把更新前的 server.py / config.json 複製回 ${APP_DIR}/v2/）
EOF
  fi
  cat >&2 <<EOF
  2. 重啟服務並確認健康：
       sudo systemctl restart ${SERVICE_NAME}
       curl http://127.0.0.1:8765/health/live
       sudo journalctl -u ${SERVICE_NAME} -n 100 --no-pager
  3. 若資料也有問題，從更新前備份還原：
       sudo ${APP_DIR}/v2/scripts/restore.sh ${BACKUP_PATH:-<備份檔路徑>}
     （環境變數檔 ${ENV_FILE} 未被更新流程修改，不需還原。）
[update] ================================
EOF
}

# ---------------------------------------------------------------------------
# 1. 先備份 DB
# ---------------------------------------------------------------------------
BACKUP_SCRIPT="${SCRIPT_DIR}/backup.sh"
[[ -x "${BACKUP_SCRIPT}" || -f "${BACKUP_SCRIPT}" ]] || BACKUP_SCRIPT="${APP_DIR}/v2/scripts/backup.sh"

if [[ -f "${BACKUP_SCRIPT}" ]]; then
  log "更新前先備份資料庫…"
  # backup.sh 最後一行輸出備份檔路徑
  BACKUP_OUTPUT="$(bash "${BACKUP_SCRIPT}")" || die "備份失敗，已中止更新（程式未變更）。"
  echo "${BACKUP_OUTPUT}"
  BACKUP_PATH="$(echo "${BACKUP_OUTPUT}" | tail -n 1)"
  log "更新前備份：${BACKUP_PATH}"
else
  warn "找不到 backup.sh，略過更新前備份（強烈建議先手動備份 DB）。"
fi

# ---------------------------------------------------------------------------
# 2. 拉取指定分支
# ---------------------------------------------------------------------------
if [[ -z "${REPO_DIR}" || ! -d "${REPO_DIR}/.git" ]]; then
  cat >&2 <<EOF
[update][錯誤] 找不到 Git repo，無法自動拉取分支「${BRANCH}」。
[update] 手動更新步驟：
[update]   1. 在有 repo 的機器上：git fetch origin && git checkout ${BRANCH} && git pull --ff-only
[update]   2. 跑自我測試：python3 v2/server.py --selftest
[update]   3. 把 v2/server.py、v2/config.json、v2/scripts/*.sh 複製到主機 ${APP_DIR}/ 對應位置
[update]      （不要覆蓋 ${ENV_FILE} 與 /var/lib/etf-monitor/monitor.db）
[update]   4. sudo systemctl restart ${SERVICE_NAME} && curl http://127.0.0.1:8765/health/live
[update] 或設定 ETF_REPO_DIR=<repo 路徑> 後重跑本腳本。
EOF
  exit 1
fi

command -v git >/dev/null 2>&1 || die "主機未安裝 git，請先 sudo apt-get install -y git，或改用手動更新。"

log "Git repo：${REPO_DIR}，目標分支：${BRANCH}"
cd "${REPO_DIR}"

# 工作區有未提交變更時停止，避免 pull 覆蓋或衝突（忽略檔如 DB / .env 不算）
if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
  git status --short >&2
  die "repo 有未提交的變更，已中止更新。請先提交或 stash 後再更新。"
fi

OLD_COMMIT="$(git rev-parse HEAD)"
log "更新前版本：${OLD_COMMIT}（$(git rev-parse --abbrev-ref HEAD)）"

log "拉取 origin/${BRANCH}…"
if ! git fetch origin "${BRANCH}"; then
  warn "git fetch 失敗（網路或分支不存在？）。程式未變更，服務未重啟。"
  print_rollback_steps
  exit 1
fi

# 切換到指定分支（本機已有就切換，沒有就從 origin 建立追蹤分支）
if git show-ref --verify --quiet "refs/heads/${BRANCH}"; then
  git checkout "${BRANCH}"
else
  git checkout -b "${BRANCH}" "origin/${BRANCH}"
fi

if ! git pull --ff-only origin "${BRANCH}"; then
  warn "git pull --ff-only 失敗（本機與遠端分歧，需人工處理）。服務未重啟。"
  print_rollback_steps
  exit 1
fi

NEW_COMMIT="$(git rev-parse HEAD)"
log "更新後版本：${NEW_COMMIT}"
if [[ "${OLD_COMMIT}" == "${NEW_COMMIT}" ]]; then
  log "已是最新版本，仍會跑自我測試並重啟確認。"
fi

# ---------------------------------------------------------------------------
# 3. 自我測試（暫存資料目錄，不碰正式 DB、不需機密值）
# ---------------------------------------------------------------------------
[[ -f "${REPO_DIR}/v2/server.py" ]] || die "找不到 ${REPO_DIR}/v2/server.py，分支內容可能不完整。"

log "執行自我測試：python3 v2/server.py --selftest"
SELFTEST_DATA_DIR="$(mktemp -d)"
trap 'rm -rf "${SELFTEST_DATA_DIR}"' EXIT
if ! ETF_DATA_DIR="${SELFTEST_DATA_DIR}" \
     ETF_CONFIG="${REPO_DIR}/v2/config.json" \
     python3 "${REPO_DIR}/v2/server.py" --selftest; then
  warn "自我測試失敗，未同步程式、未重啟服務（舊版仍在運行）。"
  print_rollback_steps
  exit 1
fi
log "自我測試通過。"

# ---------------------------------------------------------------------------
# 4. 同步程式檔到部署目錄（只同步列出的檔案，不碰 env / DB / 備份）
# ---------------------------------------------------------------------------
if [[ "$(readlink -f "${REPO_DIR}")" == "$(readlink -f "${APP_DIR}")" ]]; then
  log "repo 即部署目錄（${APP_DIR}），不需同步。"
else
  if [[ "${EUID}" -ne 0 ]]; then
    warn "同步到 ${APP_DIR} 與重啟服務需要 root，請以 sudo 重跑本腳本。"
    print_rollback_steps
    exit 1
  fi
  log "同步程式檔到 ${APP_DIR}（不覆蓋 ${ENV_FILE} 與資料庫）…"
  install -d -m 0750 "${APP_DIR}/v2" "${APP_DIR}/v2/scripts"
  install -m 0644 "${REPO_DIR}/v2/server.py"   "${APP_DIR}/v2/server.py"
  install -m 0644 "${REPO_DIR}/v2/config.json" "${APP_DIR}/v2/config.json"
  shopt -s nullglob
  for script in "${REPO_DIR}/v2/scripts"/*.sh; do
    install -m 0750 "${script}" "${APP_DIR}/v2/scripts/$(basename "${script}")"
  done
  shopt -u nullglob
  if id etfmon >/dev/null 2>&1; then
    chown -R root:etfmon "${APP_DIR}/v2" || true
  fi
fi

# ---------------------------------------------------------------------------
# 5. 重啟服務並健康檢查
# ---------------------------------------------------------------------------
if [[ "${EUID}" -ne 0 ]]; then
  warn "重啟服務需要 root，請執行：sudo systemctl restart ${SERVICE_NAME}"
  exit 1
fi

log "重啟服務 ${SERVICE_NAME}…"
systemctl restart "${SERVICE_NAME}"

log "等待服務就緒，檢查 http://127.0.0.1:8765/health/live …"
healthy=0
for _ in $(seq 1 20); do
  if curl -fsS -m 3 "http://127.0.0.1:8765/health/live" >/dev/null 2>&1; then
    healthy=1
    break
  fi
  sleep 1
done

if [[ "${healthy}" -ne 1 ]]; then
  warn "更新後 /health/live 未在 20 秒內回應。"
  warn "先看日誌：sudo journalctl -u ${SERVICE_NAME} -n 100 --no-pager"
  print_rollback_steps
  exit 1
fi

log "健康檢查通過：/health/live 回應正常。"
log "更新完成：${OLD_COMMIT} → ${NEW_COMMIT}（分支 ${BRANCH}）"
[[ -n "${BACKUP_PATH}" ]] && log "更新前備份保留於：${BACKUP_PATH}"
