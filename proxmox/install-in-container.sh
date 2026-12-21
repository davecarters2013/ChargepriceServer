#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# Installations-Skript INNERHALB des Proxmox-LXC-Containers (Debian 12 / Ubuntu 24.04)
# Installiert ChargepriceServer nach /opt/chargeprice inkl. Headless Chromium
# ==============================================================================

APP_DIR="/opt/chargeprice"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "==> [1/6] Systempakete aktualisieren & Basis-Tools installieren..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y \
  python3 python3-venv python3-pip git curl ca-certificates fonts-liberation

echo "==> [2/6] Projektdateien nach ${APP_DIR} synchronisieren..."
mkdir -p "${APP_DIR}"
if [ "${SCRIPT_DIR}" != "${APP_DIR}" ]; then
  cp -a "${SCRIPT_DIR}/app" "${APP_DIR}/"
  cp -a "${SCRIPT_DIR}/config" "${APP_DIR}/"
  cp -a "${SCRIPT_DIR}/examples" "${APP_DIR}/" 2>/dev/null || true
  cp -a "${SCRIPT_DIR}/requirements.txt" "${APP_DIR}/"
  cp -a "${SCRIPT_DIR}/.env.example" "${APP_DIR}/"
  cp -a "${SCRIPT_DIR}/chargeprice.service" "${APP_DIR}/"
fi

mkdir -p "${APP_DIR}/data/routes"

if [ ! -f "${APP_DIR}/.env" ]; then
  cp "${APP_DIR}/.env.example" "${APP_DIR}/.env"
  echo "    Neue ${APP_DIR}/.env aus Vorlage angelegt."
fi

echo "==> [3/6] Python Virtual Environment einrichten..."
python3 -m venv "${APP_DIR}/venv"
"${APP_DIR}/venv/bin/pip" install --upgrade pip
"${APP_DIR}/venv/bin/pip" install -r "${APP_DIR}/requirements.txt"

echo "==> [4/6] Playwright Headless Chromium + System-Libraries installieren..."
export PLAYWRIGHT_BROWSERS_PATH="${APP_DIR}/ms-playwright"
ARCH="$(uname -m)"
if [ "${ARCH}" = "aarch64" ] || [ "${ARCH}" = "arm64" ]; then
  echo "    ARM64 erkannt (${ARCH}) – installiere zusätzlich Debian System-Chromium..."
  apt-get install -y chromium
  "${APP_DIR}/venv/bin/playwright" install --with-deps chromium || true
else
  "${APP_DIR}/venv/bin/playwright" install --with-deps chromium || apt-get install -y chromium
fi

echo "==> [5/6] systemd-Service chargeprice.service aktivieren..."
cp "${APP_DIR}/chargeprice.service" /etc/systemd/system/chargeprice.service
systemctl daemon-reload
systemctl enable --now chargeprice.service

echo "==> [6/6] Prüfe Server-Status..."
sleep 2
IP_ADDR="$(hostname -I | awk '{print $1}')"
echo ""
echo "=================================================================="
echo " ChargepriceServer läuft!"
echo " Web-Oberfläche : http://${IP_ADDR}:8000"
echo " Health-Check   : http://${IP_ADDR}:8000/api/health"
echo " JSON-Ablage    : ${APP_DIR}/data/routes/ & ${APP_DIR}/data/latest.json"
echo " Karten-Liste   : ${APP_DIR}/config/my_cards.json"
echo " Zugangsdaten   : ${APP_DIR}/.env (CHARGEPRICE_EMAIL / CHARGEPRICE_PASSWORD)"
echo "=================================================================="
