# ChargepriceServer (Proxmox LXC – FastAPI + Playwright)

Server für einen **Proxmox-LXC-Container**, der eine **GPS-Route inklusive Ladestopps** (als **JSON**) entgegennimmt, jeden Ladestopp vollautomatisch per Headless-Browser (Playwright Chromium) auf **`www.chargeprice.app`** (`www.chargeprice.de`) abfragt, die Preise gegen **deine feste Liste vorhandener Ladekarten** abgleicht und das Ergebnis inkl. der **günstigsten Ladekarte** in einer **JSON-Datei** speichert.

---

## Funktionsumfang

- **Direkte Abfrage auf `www.chargeprice.app/map`**:
  - Öffnet die Station per GPS-Koordinaten (`lat, lon`) oder direkter `poi_id`, bevorzugt DC-Schnelllader (`>= 50 kW` bzw. konfigurierbar), setzt dein Fahrzeug (Standard: **Škoda Enyaq iV 80x 2023, technisch gleich dem Coupé RS 2023**) sowie Start-/Ziel-SoC (z. B. `20 % -> 80 %`).
  - Liest sowohl den **Durchschnittspreis pro kWh (`€/kWh`)** als auch den **Gesamtpreis des Ladevorgangs (`€`)** aus.
- **Feste Ladekarten-Liste (`config/my_cards.json`)**:
  - Vergleicht ausschließlich deine aktivierten eigenen Ladekarten (IDs kompatibel zu `e-nav-android`, z. B. `ewe_go`, `enbw_s`, `aral_pulse_klassik`, `electroverse`, `cariqa`, `maingau`, `shell_card`, `tesla_free`, `powerpass_free`, `ionity_go`, `vattenfall_incharge`, `ad_hoc`).
  - Jederzeit per Datei oder im eingebauten Web-Dashboard (`http://<CONTAINER-IP>:8000`) per Checkbox anpassbar.
- **Optionaler Chargeprice-Login (`.env`)**:
  - **Wichtig zur Chargeprice-Web-App:** Ohne Login (bzw. ohne Chargeprice-Premium-Account) zeigt die Web-Version von `chargeprice.app` nur **Ad-hoc-Preise** und **gesponserte Tarife** im Klartext an und sperrt die Namen weiterer Ladekarten unter `Other Tariffs` mit einem Schloss (`🔒`).
  - Sobald du `CHARGEPRICE_EMAIL` und `CHARGEPRICE_PASSWORD` (mit aktivem Chargeprice-Premium) in `/opt/chargeprice/.env` einträgst, loggt sich der Server automatisch ein und sieht **alle Ladekarten + deine Chargeprice-Wallet** unverschleiert.
- **Automatische JSON-Speicherung**:
  - Jede Anfrage wird unter `/opt/chargeprice/data/routes/<YYYYMMDD_HHMMSS>_<routenname>.json` sowie immer aktuell unter `/opt/chargeprice/data/latest.json` gespeichert.

---

## 1. Installation in Proxmox

### Variante A: Vollautomatisch direkt auf dem Proxmox-Host (PVE)
Auf der Shell deines Proxmox-Hosts als `root`:

```bash
git clone https://github.com/davecarters2013/ChargepriceServer.git
cd ChargepriceServer
chmod +x proxmox/*.sh

# Optional feste IP oder Wunsch-CTID setzen, sonst automatisch nächste freie CTID + DHCP:
# CTID=250 NET_IP="192.168.178.250/24,gw=192.168.178.1" ./proxmox/create-proxmox-lxc.sh
./proxmox/create-proxmox-lxc.sh
```

Das Skript erstellt einen unprivilegierten **Debian-12-LXC-Container** (2 vCPUs, 2 GB RAM, 8 GB Disk, `nesting=1`), kopiert den Server nach `/opt/chargeprice`, installiert Python + Playwright Chromium und startet den `systemd`-Dienst `chargeprice.service`.

### Variante B: In einem bereits erstellten LXC-Container (Debian 12 / Ubuntu 24.04)
Im Container (Empfehlung: 2 vCPUs, 2048 MB RAM, 8 GB Disk) als `root`:

```bash
git clone https://github.com/davecarters2013/ChargepriceServer.git /opt/chargeprice
bash /opt/chargeprice/proxmox/install-in-container.sh
```

---

## 2. Konfiguration (`.env` & `config/my_cards.json`)

Im Container unter `/opt/chargeprice/.env`:

```ini
CHARGEPRICE_EMAIL=deine-mail@beispiel.de
CHARGEPRICE_PASSWORD=dein-passwort

DEFAULT_VEHICLE_BRAND=Skoda
DEFAULT_VEHICLE_MODEL=Enyaq iV
DEFAULT_VEHICLE_VARIANT=80x 2023
DEFAULT_START_SOC=20
DEFAULT_TARGET_SOC=80
```

Danach Dienst kurz neu starten:

```bash
systemctl restart chargeprice
```

Deine feste Ladekarten-Liste liegt in `/opt/chargeprice/config/my_cards.json` (oder bequem im Browser unter `http://<CONTAINER-IP>:8000` per Checkboxen pflegen).

---

## 3. Nutzung (API & Web-Oberfläche)

### Web-Dashboard
Öffne im Browser:
```text
http://<CONTAINER-IP>:8000
```

### Per JSON-Request (`POST /api/analyze-route`)
Ideal z. B. direkt aus **E-Nav** oder einem Skript:

```bash
curl -X POST "http://<CONTAINER-IP>:8000/api/analyze-route" \
  -H "Content-Type: application/json" \
  -d @examples/sample_route.json
```

### Gespeicherte JSON-Ergebnisse abrufen
- Lokal im Container:
  - `/opt/chargeprice/data/latest.json`
  - `/opt/chargeprice/data/routes/<timestamp>_<name>.json`
- Über HTTP:
  - `GET http://<CONTAINER-IP>:8000/api/results/latest`
  - `GET http://<CONTAINER-IP>:8000/api/results`

### Sicherung von Fahrtenbuch und Lade-Protokoll (E-Nav)
- Die App schickt neue und geänderte Einträge an `POST /api/backup` und holt sie bei Bedarf (z. B. nach einer Neuinstallation) über `GET /api/backup` zurück.
- Gespeichert wird unter `/opt/chargeprice/data/backup/logbook.json`. Entfernt werden nur Einträge, die in der App gelöscht wurden. Eine leere App überschreibt nichts.
- Zusätzlich liegen dort Kopien der letzten 30 Tage mit Änderungen (`logbook-<Datum>.json`). Um eine davon zu nutzen, `logbook.json` durch die Kopie ersetzen.
- Der Ordner enthält Adressen und wird deshalb von Git ignoriert. Mit gesetztem `API_TOKEN` in der `.env` ist der Abruf zusätzlich geschützt.
