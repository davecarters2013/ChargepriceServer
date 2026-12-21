#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# Richtet Tailscale im Debian-12-Proxmox-Container (LXC oder VM) ein.
# Erkennt automatisch unprivilegierte LXC-Container ohne /dev/net/tun und
# aktiviert dort automatisch Userspace-Networking, sodass Port 8000 sofort
# über die Tailscale-IP (100.x.y.z:8000) vom Smartphone aus erreichbar ist.
# ==============================================================================

echo "==> [1/4] Installiere Tailscale..."
curl -fsSL https://tailscale.com/install.sh | sh

echo "==> [2/4] Prüfe TUN-Device für Proxmox-LXC..."
if [ ! -c /dev/net/tun ]; then
  echo "    Hinweis: Kein /dev/net/tun im LXC-Container gefunden."
  echo "    Aktiviere Tailscale Userspace-Networking in /etc/default/tailscaled (kein Eingriff am Proxmox-Host nötig)..."
  if [ -f /etc/default/tailscaled ]; then
    if grep -q '^FLAGS=' /etc/default/tailscaled; then
      sed -i 's|^FLAGS=.*|FLAGS="--tun=userspace-networking"|' /etc/default/tailscaled
    else
      echo 'FLAGS="--tun=userspace-networking"' >> /etc/default/tailscaled
    fi
  else
    echo 'FLAGS="--tun=userspace-networking"' > /etc/default/tailscaled
  fi
fi

systemctl enable --now tailscaled
systemctl restart tailscaled
sleep 2

echo "==> [3/4] Verbinde mit deinem Tailscale-Account..."
echo "    (Öffne den gleich angezeigten Login-Link einmal im Browser und melde dich an)"
tailscale up

echo "==> [4/4] Lese Tailscale-Adresse für E-Nav aus..."
TS_IP="$(tailscale ip -4 | head -n1)"
TS_DNS="$(tailscale status --json 2>/dev/null | python3 -c 'import sys,json; d=json.load(sys.stdin); print((d.get("Self",{}).get("DNSName") or "").rstrip("."))' 2>/dev/null || true)"

echo ""
echo "=================================================================="
echo " Tailscale läuft auf dem ChargepriceServer!"
echo " Tailscale-URL für E-Nav : http://${TS_IP}:8000"
if [ -n "${TS_DNS}" ]; then
  echo " MagicDNS-URL (optional) : http://${TS_DNS}:8000"
fi
echo ""
echo " Trage diese URL in E-Nav unter Tab 'Enyaq' ->"
echo " 'Chargeprice-Server (Proxmox / Tailscale)' ein."
echo "=================================================================="
