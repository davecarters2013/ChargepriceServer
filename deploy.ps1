# ChargepriceServer 1-Klick Deployment & Erstinstallations-Skript (Windows PowerShell -> Debian LXC)
param(
    [string]$ServerIP = "192.168.2.XXX",
    [string]$User = "root"
)

Set-Location $PSScriptRoot

if ($ServerIP -eq "192.168.2.XXX") {
    $ServerIP = Read-Host "Bitte die IP-Adresse deines neuen Debian-Servers eingeben (z. B. 192.168.2.80)"
}

Write-Host "[+] Bereite /opt/chargeprice auf $ServerIP vor..." -ForegroundColor Cyan
ssh "${User}@${ServerIP}" "mkdir -p /opt/chargeprice"

Write-Host "[+] Lade Projektdateien auf Server ($ServerIP) hoch..." -ForegroundColor Cyan
scp -r app config examples proxmox requirements.txt .env.example chargeprice.service README.md "${User}@${ServerIP}:/opt/chargeprice/"

if ($LASTEXITCODE -ne 0) {
    Write-Host "[-] Fehler beim Upload per SCP." -ForegroundColor Red
    exit 1
}

Write-Host "[+] Prüfe, ob Erstinstallation oder Update nötig ist..." -ForegroundColor Cyan
ssh "${User}@${ServerIP}" "if [ ! -x /opt/chargeprice/venv/bin/uvicorn ]; then bash /opt/chargeprice/proxmox/install-in-container.sh; else /opt/chargeprice/venv/bin/pip install -q -r /opt/chargeprice/requirements.txt && cp /opt/chargeprice/chargeprice.service /etc/systemd/system/chargeprice.service && systemctl daemon-reload && systemctl restart chargeprice.service; fi"

Start-Sleep -Seconds 2
ssh "${User}@${ServerIP}" "systemctl is-active --quiet chargeprice.service"
if ($LASTEXITCODE -eq 0) {
    Write-Host "[OK] Fertig! chargeprice.service läuft unter http://${ServerIP}:8000" -ForegroundColor Green
} else {
    Write-Host "[-] Warnung: Service konnte nicht starten. Letzte Logs:" -ForegroundColor Yellow
    ssh "${User}@${ServerIP}" "journalctl -u chargeprice.service -n 30 --no-pager"
}
