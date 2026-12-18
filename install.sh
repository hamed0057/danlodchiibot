#!/usr/bin/env bash
# ==============================================================================
#  Danlodchii Instagram Downloader Bot - One-Command Ubuntu/Debian Installer
#  Repo: https://github.com/hamed0057/danlodchiibot
# ==============================================================================

set -euo pipefail

REPO_URL="https://github.com/hamed0057/danlodchiibot.git"
SERVICE_NAME="danlodchiibot"
DEFAULT_INSTALL_DIR="/opt/danlodchiibot"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m'

print_header() {
    echo -e "${CYAN}"
    echo "============================================================"
    echo "   Danlodchii Instagram Bot - Ubuntu / Debian Installer"
    echo "============================================================"
    echo -e "${NC}"
}

info()    { echo -e "${BLUE}[INFO]${NC} $1"; }
success() { echo -e "${GREEN}[OK]${NC} $1"; }
warn()    { echo -e "${YELLOW}[WARN]${NC} $1"; }
error()   { echo -e "${RED}[ERROR]${NC} $1"; }

# Ensure root privileges
if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
    error "Please run this installer as root (with sudo):"
    echo "  sudo bash $0"
    exit 1
fi

print_header

# 1. Install system dependencies
info "Updating apt packages and installing prerequisites (python3, venv, ffmpeg, git)..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -y -qq
apt-get install -y -qq python3 python3-venv python3-pip ffmpeg git curl ca-certificates

PY_VER=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
info "Detected Python ${PY_VER}"
if python3 -c 'import sys; exit(0 if sys.version_info >= (3, 10) else 1)'; then
    success "Python version is compatible (>= 3.10)."
else
    error "Python 3.10+ is required (found ${PY_VER}). Please upgrade Python or use Docker."
    exit 1
fi

# 2. Determine install directory
SCRIPT_DIR=""
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi

if [[ -n "$SCRIPT_DIR" && -f "$SCRIPT_DIR/bot/main.py" ]]; then
    INSTALL_DIR="$SCRIPT_DIR"
    info "Running from local project directory: ${INSTALL_DIR}"
elif [[ -f "$(pwd)/bot/main.py" ]]; then
    INSTALL_DIR="$(pwd)"
    info "Using current directory: ${INSTALL_DIR}"
else
    INSTALL_DIR="$DEFAULT_INSTALL_DIR"
    if [[ -d "$INSTALL_DIR/.git" ]]; then
        info "Updating existing installation at ${INSTALL_DIR}..."
        git -C "$INSTALL_DIR" pull --ff-only || warn "Git pull skipped; continuing with existing files."
    else
        info "Cloning repository into ${INSTALL_DIR}..."
        git clone --depth 1 "$REPO_URL" "$INSTALL_DIR"
    fi
fi

cd "$INSTALL_DIR"
mkdir -p data/cookies data/downloads data/backups

# 3. Create / Update Python Virtual Environment
info "Setting up Python virtual environment..."
if [[ ! -d "$INSTALL_DIR/venv" ]]; then
    python3 -m venv "$INSTALL_DIR/venv"
fi

"$INSTALL_DIR/venv/bin/python" -m pip install --upgrade pip -q
info "Installing Python dependencies (this may take 1-2 minutes)..."
"$INSTALL_DIR/venv/bin/pip" install -r "$INSTALL_DIR/requirements.txt" -q
success "All Python dependencies installed."

# 4. Interactive .env configuration
configure_env() {
    echo ""
    echo -e "${CYAN}--- Bot Configuration (.env) ---${NC}"
    local bot_token=""
    while true; do
        read -r -p "Enter Telegram BOT_TOKEN (from @BotFather): " bot_token < /dev/tty
        bot_token="$(echo "$bot_token" | xargs)"
        if [[ "$bot_token" == *":"* && ${#bot_token} -ge 20 ]]; then
            break
        fi
        warn "Invalid token format! Example: 123456789:ABCdefGHIjklMNOpqrSTUvwxYZ"
    done

    local admin_ids=""
    read -r -p "Enter Admin Telegram numeric ID (from @userinfobot, comma-separated for multiple): " admin_ids < /dev/tty
    admin_ids="$(echo "$admin_ids" | xargs)"

    local bot_username=""
    read -r -p "Enter Bot Username without @ (press Enter to auto-detect): " bot_username < /dev/tty
    bot_username="$(echo "$bot_username" | sed 's/^@//' | xargs)"

    local daily_quota=""
    read -r -p "Default daily free quota per user [5]: " daily_quota < /dev/tty
    daily_quota="${daily_quota:-5}"

    local ig_proxy=""
    read -r -p "Optional Instagram proxy URL (press Enter to skip): " ig_proxy < /dev/tty
    ig_proxy="$(echo "$ig_proxy" | xargs)"

    cat > "$INSTALL_DIR/.env" <<EOF
BOT_TOKEN=${bot_token}
ADMIN_IDS=${admin_ids}
BOT_USERNAME=${bot_username}
MAX_CONCURRENT_DOWNLOADS=5
DOWNLOAD_TIMEOUT_SECONDS=180
MAX_JOB_RETRIES=2
DEFAULT_DAILY_QUOTA=${daily_quota}
DEFAULT_REFERRAL_REWARD=10
DAILY_RESET_HOUR=0
CACHE_TTL_SECONDS=259200
INSTAGRAM_PROXY=${ig_proxy}
INSTAGRAM_COOKIES_PATH=
ALLOW_GROUP_DOWNLOADS=true
LOCAL_BOT_API_URL=
EOF
    chmod 600 "$INSTALL_DIR/.env"
    success ".env file saved securely (chmod 600)."
}

if [[ -f "$INSTALL_DIR/.env" ]]; then
    warn "An existing .env file was found at ${INSTALL_DIR}/.env"
    read -r -p "Do you want to reconfigure .env? (y/N): " reconf < /dev/tty || reconf="n"
    if [[ "${reconf,,}" == "y" || "${reconf,,}" == "yes" ]]; then
        configure_env
    else
        chmod 600 "$INSTALL_DIR/.env"
        info "Keeping existing .env file."
    fi
else
    configure_env
fi

# 5. Install systemd service
info "Installing systemd service (${SERVICE_NAME}.service)..."
cat > "/etc/systemd/system/${SERVICE_NAME}.service" <<EOF
[Unit]
Description=Danlodchii Instagram Downloader Telegram Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=${INSTALL_DIR}
ExecStart=${INSTALL_DIR}/venv/bin/python -m bot.main
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=${INSTALL_DIR}/.env

[Install]
WantedBy=multi-user.target
EOF

# 6. Install handy management CLI shortcut: `danlodchii`
cat > /usr/local/bin/danlodchii <<EOF
#!/usr/bin/env bash
set -e
SERVICE="${SERVICE_NAME}"
DIR="${INSTALL_DIR}"
case "\${1:-help}" in
  status)    systemctl status "\$SERVICE" --no-pager ;;
  logs)      journalctl -u "\$SERVICE" -f -n 50 ;;
  start)     systemctl start "\$SERVICE" && echo "Started." ;;
  stop)      systemctl stop "\$SERVICE" && echo "Stopped." ;;
  restart)   systemctl restart "\$SERVICE" && echo "Restarted." ;;
  env)       \${EDITOR:-nano} "\$DIR/.env" && systemctl restart "\$SERVICE" ;;
  update)
    cd "\$DIR"
    git pull --ff-only
    "\$DIR/venv/bin/pip" install -r requirements.txt -q
    systemctl restart "\$SERVICE"
    echo "Updated and restarted successfully!"
    ;;
  uninstall)
    systemctl stop "\$SERVICE" 2>/dev/null || true
    systemctl disable "\$SERVICE" 2>/dev/null || true
    rm -f "/etc/systemd/system/\${SERVICE}.service"
    systemctl daemon-reload
    rm -f /usr/local/bin/danlodchii
    echo "Service removed. Project files kept at \$DIR."
    ;;
  *)
    echo "Danlodchii Bot Manager"
    echo "Usage: danlodchii {status|logs|start|stop|restart|env|update|uninstall}"
    ;;
esac
EOF
chmod +x /usr/local/bin/danlodchii
chmod +x "$INSTALL_DIR/run.sh" "$INSTALL_DIR/install.sh" 2>/dev/null || true

# 7. Enable & Start service
systemctl daemon-reload
systemctl enable "${SERVICE_NAME}" >/dev/null 2>&1
systemctl restart "${SERVICE_NAME}"

sleep 3
echo ""
if systemctl is-active --quiet "${SERVICE_NAME}"; then
    success "Danlodchii Bot is UP and RUNNING on Ubuntu!"
    echo ""
    echo -e "${GREEN}Useful management commands:${NC}"
    echo "  danlodchii status   - Check service status"
    echo "  danlodchii logs     - View live logs"
    echo "  danlodchii restart  - Restart the bot"
    echo "  danlodchii env      - Edit .env settings & restart"
    echo "  danlodchii update   - Pull latest update from GitHub & restart"
    echo ""
else
    error "Service failed to stay active. Showing recent logs:"
    journalctl -u "${SERVICE_NAME}" -n 25 --no-pager || true
    exit 1
fi
