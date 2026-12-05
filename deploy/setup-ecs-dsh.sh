#!/usr/bin/env bash
# Helper script to install DeepSeek Harness (dsh), ads-video plugin, and skills on Aliyun ECS (Linux).
# Usage:
#   chmod +x deploy/setup-ecs-dsh.sh
#   sudo ./deploy/setup-ecs-dsh.sh
set -euo pipefail

PROJECT_DIR="${PROJECT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
DSH_HOME="${DSH_HOME:-/root/.dsh-headless}"
export DSH_HOME

echo "==> [1/5] Checking Node.js and Python3..."
command -v node >/dev/null || { echo "Error: Node.js 20+ is required. Install Node 20/22 first."; exit 1; }
command -v npm >/dev/null || { echo "Error: npm is required."; exit 1; }
command -v python3 >/dev/null || { echo "Error: python3 is required."; exit 1; }

echo "==> [2/5] Installing @deepseek-ai/dsh globally via npmmirror..."
npm config set registry "${NPM_CONFIG_REGISTRY:-https://registry.npmmirror.com}"
npm install -g @deepseek-ai/dsh

echo "==> [3/5] Installing Pillow for host Python (used by optional step0 face processing)..."
python3 -m pip install -q --break-system-packages -i "${PIP_INDEX_URL:-https://mirrors.aliyun.com/pypi/simple/}" Pillow || \
python3 -m pip install -q -i "${PIP_INDEX_URL:-https://mirrors.aliyun.com/pypi/simple/}" Pillow || true

echo "==> [4/5] Syncing skills and installing dsh-ads-video plugin into ${DSH_HOME}..."
mkdir -p "${DSH_HOME}"
python3 -B "${PROJECT_DIR}/scripts/install_skills.py" --update --dsh-home "${DSH_HOME}"
dsh plugin --profile web remove dsh-ads-video || true
dsh plugin --profile web add "file:${PROJECT_DIR}/dsh-plugin"

echo "==> [5/5] Preparing ${DSH_HOME}/.env placeholder (chmod 600)..."
if [ ! -f "${DSH_HOME}/.env" ]; then
  cat > "${DSH_HOME}/.env" <<'EOF'
# Fill in your real credentials before starting dsh-web.service
ARK_API_KEY=
TOS_ACCESS_KEY_ID=
TOS_SECRET_ACCESS_KEY=
YINGYUE_API_KEY=
EOF
  chmod 600 "${DSH_HOME}/.env"
fi

echo ""
echo "Done! Next steps:"
echo "  1. Edit ${DSH_HOME}/.env and configure volcengine-ark provider in DSH."
echo "  2. Install systemd unit:"
echo "       sudo cp ${PROJECT_DIR}/deploy/dsh-web.service /etc/systemd/system/dsh-web.service"
echo "       sudo systemctl daemon-reload && sudo systemctl enable --now dsh-web"
echo "  3. Copy the DSH Remote Connection login token into ${PROJECT_DIR}/.env as DSH_LOGIN_TOKEN."
echo "  4. Verify with: python3 -B ${PROJECT_DIR}/scripts/run_pipeline.py doctor"
