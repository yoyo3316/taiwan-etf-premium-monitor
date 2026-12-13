#!/usr/bin/env bash
# 台灣 ETF 折溢價監控 v2.1 — Oracle Cloud Always Free 安裝腳本
#
# 目標環境：Oracle Cloud VM.Standard.A1.Flex（1 OCPU / 2 GB）、
#           Ubuntu 24.04、ARM64（aarch64）。
# 部署方式：systemd 常駐、專用非 root 使用者 etfmon、
#           儀表板只綁 127.0.0.1:8765，不對公網開放。
#
# 用法（在 repo 根目錄或任意目錄皆可，腳本會自行定位來源）：
#   sudo bash v2/scripts/install-oracle.sh
#   sudo bash v2/scripts/install-oracle.sh --force   # 非 Ubuntu 24.04 時仍繼續
#
# 特性：
#   - 可重複執行（idempotent）：重跑只會更新程式檔與 unit，不會重建使用者。
#   - 不覆蓋既有資料庫、不刪除任何備份、不覆蓋既有環境變數檔。
#   - 絕不在此腳本內寫入任何 Token / 密碼 / Chat ID；
#     機密值請在安裝後手動填入 /etc/etf-monitor/etf-monitor.env（權限 600）。
#   - UFW 只開放 SSH（預設 22/tcp，可用 SSH_PORT 環境變數指定），不開放 8765。
#     若你的 SSH 不是 22 埠，務必先確認：SSH_PORT=<埠號> sudo -E bash ...

set -euo pipefail

# ---------------------------------------------------------------------------
# 路徑與常數（與任務規格一致，勿隨意更改）
# ---------------------------------------------------------------------------
APP_DIR="/opt/etf-monitor"                 # 程式目錄
DATA_DIR="/var/lib/etf-monitor"            # 資料目錄（ETF_DATA_DIR，內含 monitor.db）
BACKUP_DIR="/var/backups/etf-monitor"      # 備份目錄
ENV_DIR="/etc/etf-monitor"
ENV_FILE="${ENV_DIR}/etf-monitor.env"      # 環境變數檔，權限 600
SERVICE_NAME="etf-monitor"
SERVICE_USER="etfmon"
SSH_PORT="${SSH_PORT:-22}"
FORCE=0

for arg in "$@"; do
  case "$arg" in
    --force) FORCE=1 ;;
    -h|--help)
      echo "用法：sudo bash install-oracle.sh [--force]"
      echo "  --force  即使不是 Ubuntu 24.04 / ARM64 也繼續安裝"
      exit 0
      ;;
    *)
      echo "錯誤：未知參數「${arg}」（可用 --force 或 --help）" >&2
      exit 2
      ;;
  esac
done

log()  { echo "[install] $*"; }
warn() { echo "[install][警告] $*" >&2; }
die()  { echo "[install][錯誤] $*" >&2; exit 1; }

# ---------------------------------------------------------------------------
# 0. 前置檢查：root、架構、Ubuntu 版本
# ---------------------------------------------------------------------------
if [[ "${EUID}" -ne 0 ]]; then
  die "請以 root 執行：sudo bash $0"
fi

ARCH="$(uname -m)"
log "偵測到架構：${ARCH}（目標為 ARM64 / aarch64）"
if [[ "${ARCH}" != "aarch64" && "${ARCH}" != "arm64" ]]; then
  warn "此主機不是 ARM64。Oracle A1.Flex 應為 aarch64；x86_64 主機也能跑本服務（純 Python 標準函式庫），但請確認你連對了主機。"
  if [[ "${FORCE}" -ne 1 && -t 0 ]]; then
    read -r -p "仍要繼續安裝嗎？[y/N] " ans
    [[ "${ans}" =~ ^[Yy]$ ]] || die "已取消。"
  fi
fi

OS_ID=""; OS_VERSION=""
if [[ -r /etc/os-release ]]; then
  # shellcheck disable=SC1091
  OS_ID="$(. /etc/os-release && echo "${ID:-}")"
  OS_VERSION="$(. /etc/os-release && echo "${VERSION_ID:-}")"
fi
log "偵測到作業系統：${OS_ID:-未知} ${OS_VERSION:-未知}（目標為 Ubuntu 24.04）"
if [[ "${OS_ID}" != "ubuntu" || "${OS_VERSION}" != "24.04" ]]; then
  warn "此主機不是 Ubuntu 24.04，套件名稱與 Python 版本可能不同。"
  if [[ "${FORCE}" -ne 1 ]]; then
    if [[ -t 0 ]]; then
      read -r -p "仍要繼續安裝嗎？[y/N] " ans
      [[ "${ans}" =~ ^[Yy]$ ]] || die "已取消。如確定要裝，請加 --force。"
    else
      die "非互動模式且系統不符，已停止。如確定要裝，請加 --force。"
    fi
  fi
fi

# 定位來源 repo：本腳本位於 <repo>/v2/scripts/install-oracle.sh
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
V2_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
REPO_DIR="$(cd "${V2_DIR}/.." && pwd)"
log "來源目錄：${REPO_DIR}"

for required in "${V2_DIR}/server.py" "${V2_DIR}/config.json" "${V2_DIR}/etf-monitor.service"; do
  if [[ ! -f "${required}" ]]; then
    die "找不到必要檔案：${required}（請確認 repo 已完整拉取，v2/server.py 存在）"
  fi
done

# ---------------------------------------------------------------------------
# 1. 安裝系統套件（Python 3.12 標準函式庫服務，無第三方相依）
# ---------------------------------------------------------------------------
log "安裝系統套件（python3 / curl / sqlite3 / ufw / git）…"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 curl sqlite3 ufw git ca-certificates >/dev/null

PY_VER="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
log "Python 版本：${PY_VER}（目標 3.12）"
python3 - <<'PYEOF' || warn "Python 版本低於 3.11，部分語法可能不相容，請升級。"
import sys
sys.exit(0 if sys.version_info >= (3, 11) else 1)
PYEOF

# ---------------------------------------------------------------------------
# 2. 建立專用非 root 使用者 etfmon（已存在則跳過）
# ---------------------------------------------------------------------------
if id "${SERVICE_USER}" >/dev/null 2>&1; then
  log "使用者 ${SERVICE_USER} 已存在，跳過建立。"
else
  log "建立系統使用者 ${SERVICE_USER}（無登入 shell）…"
  useradd --system \
          --home-dir "${DATA_DIR}" \
          --shell /usr/sbin/nologin \
          "${SERVICE_USER}"
fi

# ---------------------------------------------------------------------------
# 3. 建立目錄（不觸碰既有 DB 與備份內容）
# ---------------------------------------------------------------------------
log "建立目錄：${APP_DIR}、${DATA_DIR}、${BACKUP_DIR}、${ENV_DIR}"
install -d -o root           -g "${SERVICE_USER}" -m 0750 "${APP_DIR}" "${APP_DIR}/v2" "${APP_DIR}/v2/scripts"
install -d -o "${SERVICE_USER}" -g "${SERVICE_USER}" -m 0750 "${DATA_DIR}"
install -d -o "${SERVICE_USER}" -g "${SERVICE_USER}" -m 0750 "${BACKUP_DIR}"
install -d -o root           -g root            -m 0750 "${ENV_DIR}"

# ---------------------------------------------------------------------------
# 4. 複製程式檔（只複製列出的檔案；不複製、不覆蓋 DB 與備份）
# ---------------------------------------------------------------------------
copy_file() {
  # copy_file <來源> <目的> <權限>
  local src="$1" dst="$2" mode="$3"
  if [[ "$(readlink -f "${src}")" == "$(readlink -f "${dst}" 2>/dev/null || echo "${dst}")" ]]; then
    log "來源與目的相同，跳過：${dst}"
    return 0
  fi
  install -o root -g "${SERVICE_USER}" -m "${mode}" "${src}" "${dst}"
  log "已複製：${dst}"
}

copy_file "${V2_DIR}/server.py"   "${APP_DIR}/v2/server.py"   0644
copy_file "${V2_DIR}/config.json" "${APP_DIR}/v2/config.json" 0644
if [[ -f "${V2_DIR}/.env.example" ]]; then
  copy_file "${V2_DIR}/.env.example" "${APP_DIR}/v2/.env.example" 0644
fi
# 輔助腳本（backup / restore / update / watchdog 等，若存在就一併複製）
shopt -s nullglob
for script in "${SCRIPT_DIR}"/*.sh; do
  copy_file "${script}" "${APP_DIR}/v2/scripts/$(basename "${script}")" 0750
done
shopt -u nullglob

# 明確聲明：資料目錄與備份目錄只建目錄，不動內容。
if [[ -f "${DATA_DIR}/monitor.db" ]]; then
  log "偵測到既有資料庫 ${DATA_DIR}/monitor.db，保留不動。"
fi

# ---------------------------------------------------------------------------
# 5. 環境變數檔範本（已存在絕不覆蓋；權限固定 600）
# ---------------------------------------------------------------------------
if [[ -f "${ENV_FILE}" ]]; then
  log "環境變數檔已存在，保留不覆蓋：${ENV_FILE}"
else
  log "建立環境變數檔範本：${ENV_FILE}（請手動填入機密值）"
  cat > "${ENV_FILE}" <<EOF
# 台灣 ETF 折溢價監控 v2.1 環境變數（正式檔，權限 600，勿提交到 Git）
# 填寫後執行：sudo systemctl restart ${SERVICE_NAME}
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
DASHBOARD_URL=
DASHBOARD_TOKEN=
ETF_DATA_DIR=${DATA_DIR}
ETF_CONFIG=${APP_DIR}/v2/config.json
EOF
fi
chown root:root "${ENV_FILE}"
chmod 600 "${ENV_FILE}"

# ---------------------------------------------------------------------------
# 6. 安裝 systemd unit
#    以 repo 的 v2/etf-monitor.service 為底，安裝到系統後再校正關鍵欄位，
#    確保與本部署規格一致（etfmon 使用者、資料目錄、env 路徑、只綁本機）。
#    注意：只修改 /etc/systemd/system/ 下的安裝副本，不修改 repo 來源檔。
# ---------------------------------------------------------------------------
UNIT_DST="/etc/systemd/system/${SERVICE_NAME}.service"
log "安裝 systemd unit：${UNIT_DST}"
install -o root -g root -m 0644 "${V2_DIR}/etf-monitor.service" "${UNIT_DST}"

APP_DIR="${APP_DIR}" DATA_DIR="${DATA_DIR}" ENV_FILE="${ENV_FILE}" \
SERVICE_USER="${SERVICE_USER}" UNIT_DST="${UNIT_DST}" python3 - <<'PYEOF'
# 校正 unit 的 [Service] 欄位（idempotent：重跑結果相同）
import os, re
from pathlib import Path

unit = Path(os.environ["UNIT_DST"])
text = unit.read_text(encoding="utf-8")

desired = {
    "User": os.environ["SERVICE_USER"],
    "Group": os.environ["SERVICE_USER"],
    "WorkingDirectory": os.environ["APP_DIR"],
    "ExecStart": f"/usr/bin/python3 {os.environ['APP_DIR']}/v2/server.py --serve --host 127.0.0.1 --port 8765",
    "EnvironmentFile": os.environ["ENV_FILE"],
}
# Environment 可有多行，逐一確保這兩個鍵存在且值正確
desired_env = {
    "ETF_DATA_DIR": os.environ["DATA_DIR"],
    "ETF_CONFIG": f"{os.environ['APP_DIR']}/v2/config.json",
}

lines = text.splitlines()
out, in_service, seen, seen_env = [], False, set(), set()
for line in lines:
    stripped = line.strip()
    if stripped.startswith("[") and stripped.endswith("]"):
        if in_service:  # 離開 [Service] 前補齊缺少的欄位
            for k, v in desired.items():
                if k not in seen:
                    out.append(f"{k}={v}")
            for k, v in desired_env.items():
                if k not in seen_env:
                    out.append(f"Environment={k}={v}")
        in_service = (stripped == "[Service]")
        out.append(line)
        continue
    if in_service and "=" in line and not stripped.startswith("#"):
        key = line.split("=", 1)[0].strip()
        if key in desired:
            if key in seen:
                continue  # 去除重複欄位
            seen.add(key)
            out.append(f"{key}={desired[key]}")
            continue
        if key == "Environment":
            body = line.split("=", 1)[1].strip()
            env_key = body.split("=", 1)[0] if "=" in body else ""
            if env_key in desired_env:
                if env_key in seen_env:
                    continue
                seen_env.add(env_key)
                out.append(f"Environment={env_key}={desired_env[env_key]}")
                continue
    out.append(line)

if in_service:  # 檔案以 [Service] 結尾時補齊
    for k, v in desired.items():
        if k not in seen:
            out.append(f"{k}={v}")
    for k, v in desired_env.items():
        if k not in seen_env:
            out.append(f"Environment={k}={v}")
if "[Service]" not in text:
    raise SystemExit("錯誤：unit 檔缺少 [Service] 區段，請檢查 v2/etf-monitor.service")

unit.write_text("\n".join(out) + "\n", encoding="utf-8")
print("[install] unit 欄位校正完成（User/Group/WorkingDirectory/ExecStart/EnvironmentFile/ETF_DATA_DIR/ETF_CONFIG）")
PYEOF

# 本機 watchdog：systemd timer 每分鐘執行 watchdog.sh
# （watchdog 以 root 執行，因為它需要 systemctl restart 權限）
log "安裝 watchdog service / timer（每分鐘檢查一次）…"
cat > "/etc/systemd/system/${SERVICE_NAME}-watchdog.service" <<EOF
[Unit]
Description=Taiwan ETF premium monitor local watchdog
After=network-online.target

[Service]
Type=oneshot
ExecStart=${APP_DIR}/v2/scripts/watchdog.sh
EOF
cat > "/etc/systemd/system/${SERVICE_NAME}-watchdog.timer" <<EOF
[Unit]
Description=Run ETF monitor watchdog every minute

[Timer]
OnBootSec=2min
OnUnitActiveSec=1min
AccuracySec=10s
Unit=${SERVICE_NAME}-watchdog.service

[Install]
WantedBy=timers.target
EOF
chmod 0644 "/etc/systemd/system/${SERVICE_NAME}-watchdog.service" \
           "/etc/systemd/system/${SERVICE_NAME}-watchdog.timer"

# ---------------------------------------------------------------------------
# 7. 防火牆 UFW：只開 SSH，不開 8765（儀表板只綁 127.0.0.1）
# ---------------------------------------------------------------------------
log "設定 UFW：預設拒絕入站、只開放 SSH ${SSH_PORT}/tcp、明確拒絕 8765/tcp…"
warn "若 SSH 埠不是 ${SSH_PORT}，請先用 SSH_PORT 環境變數指定，否則啟用 UFW 後可能無法登入。"
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
ufw allow "${SSH_PORT}/tcp" comment "SSH" >/dev/null
# 移除可能先前誤開的 8765 規則（沒有也不算錯誤），再明確拒絕
ufw delete allow 8765/tcp >/dev/null 2>&1 || true
ufw deny 8765/tcp comment "ETF dashboard local only" >/dev/null
ufw --force enable >/dev/null
log "UFW 已啟用，目前規則："
ufw status | sed 's/^/[install]   /'
warn "提醒：Oracle Cloud 還有一層 VCN 安全清單（Security List / NSG），請確認那邊同樣只開放 SSH，不要開放 8765。"

# ---------------------------------------------------------------------------
# 8. 啟用並啟動服務，健康檢查
# ---------------------------------------------------------------------------
log "重新載入 systemd 並啟用服務…"
systemctl daemon-reload
systemctl enable "${SERVICE_NAME}.service" >/dev/null
systemctl enable --now "${SERVICE_NAME}-watchdog.timer" >/dev/null
systemctl restart "${SERVICE_NAME}.service"

log "等待服務就緒，檢查 http://127.0.0.1:8765/health/live …"
healthy=0
for _ in $(seq 1 15); do
  if curl -fsS -m 3 "http://127.0.0.1:8765/health/live" >/dev/null 2>&1; then
    healthy=1
    break
  fi
  sleep 1
done

if [[ "${healthy}" -eq 1 ]]; then
  log "健康檢查通過：/health/live 回應正常。"
else
  warn "健康檢查未通過。請查看：sudo journalctl -u ${SERVICE_NAME} -n 100 --no-pager"
  warn "常見原因：${ENV_FILE} 尚未填寫、程式檔缺漏、埠 8765 被占用。"
  exit 1
fi

cat <<EOF

[install] 安裝完成。後續步驟：
  1. 編輯環境變數（填入 Telegram 等機密值，切勿提交到 Git）：
       sudoedit ${ENV_FILE}
     填完後：sudo systemctl restart ${SERVICE_NAME}
  2. 查看狀態與日誌：
       systemctl status ${SERVICE_NAME}
       journalctl -u ${SERVICE_NAME} -f
  3. 本機健康檢查（儀表板不對公網開放，需經 SSH 隧道查看）：
       curl http://127.0.0.1:8765/health/live
       curl http://127.0.0.1:8765/health/ready
       ssh -L 8765:127.0.0.1:8765 <使用者>@<主機>   # 之後開 http://127.0.0.1:8765
  4. 備份與還原：
       sudo ${APP_DIR}/v2/scripts/backup.sh
       sudo ${APP_DIR}/v2/scripts/restore.sh <備份檔路徑>
EOF
