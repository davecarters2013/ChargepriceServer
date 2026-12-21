#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# Direkt auf dem PROXMOX VE HOST (als root) ausführen!
# Erstellt einen neuen Debian-12-LXC-Container und richtet ChargepriceServer ein.
#
# Optionale Umgebungsvariablen vor Aufruf überschreibbar:
#   CTID=250 HOSTNAME=chargeprice STORAGE=local-lvm BRIDGE=vmbr0 NET_IP=dhcp ./proxmox/create-proxmox-lxc.sh
#   Für feste IP z. B.: NET_IP="192.168.178.250/24,gw=192.168.178.1"
# ==============================================================================

if ! command -v pct >/dev/null 2>&1; then
  echo "Fehler: 'pct' nicht gefunden. Dieses Skript muss direkt auf dem Proxmox-Host ausgeführt werden."
  echo "(Falls du bereits IN einem LXC-Container bist, führe stattdessen ./proxmox/install-in-container.sh aus.)"
  exit 1
fi

CTID="${CTID:-$(pvesh get /cluster/nextid)}"
HOSTNAME="${HOSTNAME:-chargeprice}"
STORAGE="${STORAGE:-local-lvm}"
TEMPLATE_STORAGE="${TEMPLATE_STORAGE:-local}"
BRIDGE="${BRIDGE:-vmbr0}"
NET_IP="${NET_IP:-dhcp}"
CORES="${CORES:-2}"
MEMORY="${MEMORY:-2048}"
SWAP="${SWAP:-512}"
DISK_GB="${DISK_GB:-8}"

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "==> Suche aktuelles Debian-12-LXC-Template..."
pveam update
TEMPLATE_NAME="$(pveam available -section system | awk '/debian-12-standard/ {print $2}' | sort -V | tail -n1)"
if [ -z "${TEMPLATE_NAME}" ]; then
  echo "Fehler: Kein debian-12-standard Template gefunden."
  exit 1
fi

if ! pveam list "${TEMPLATE_STORAGE}" | grep -q "${TEMPLATE_NAME}"; then
  echo "==> Lade Template ${TEMPLATE_NAME} herunter..."
  pveam download "${TEMPLATE_STORAGE}" "${TEMPLATE_NAME}"
fi

if [ "${NET_IP}" = "dhcp" ]; then
  NET_CONF="name=eth0,bridge=${BRIDGE},ip=dhcp"
else
  NET_CONF="name=eth0,bridge=${BRIDGE},ip=${NET_IP}"
fi

echo "==> Erstelle LXC-Container ${CTID} (${HOSTNAME})..."
pct create "${CTID}" "${TEMPLATE_STORAGE}:vztmpl/${TEMPLATE_NAME}" \
  --hostname "${HOSTNAME}" \
  --cores "${CORES}" \
  --memory "${MEMORY}" \
  --swap "${SWAP}" \
  --rootfs "${STORAGE}:${DISK_GB}" \
  --net0 "${NET_CONF}" \
  --unprivileged 1 \
  --features nesting=1 \
  --onboot 1 \
  --start 1

echo "==> Warte auf Netzwerk im Container ${CTID}..."
sleep 5

echo "==> Kopiere ChargepriceServer nach /opt/chargeprice im Container ${CTID}..."
pct exec "${CTID}" -- mkdir -p /opt/chargeprice
tar -C "${PROJECT_ROOT}" \
  --exclude='.git' \
  --exclude='venv' \
  --exclude='data/browser_profile' \
  --exclude='data/routes/*.json' \
  -cf - . | pct exec "${CTID}" -- tar -C /opt/chargeprice -xf -

echo "==> Starte Installation im Container ${CTID}..."
pct exec "${CTID}" -- bash /opt/chargeprice/proxmox/install-in-container.sh

echo ""
echo "Fertig! Proxmox-Container ${CTID} (${HOSTNAME}) ist eingerichtet."
