from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import unicodedata
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import parse_qs, urlparse

from playwright.async_api import BrowserContext, Page, Playwright, async_playwright
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from app.cards import (
    is_adhoc_tariff_name,
    is_my_tariffs_section,
    match_tariff_to_user_cards,
    operator_tokens,
    resolve_card_identity,
    tariff_sort_key,
)
from app.config import settings
from app.models import (
    CardsConfig,
    ChargingStopInput,
    ExtractedTariff,
    MyTariffEntry,
    MyTariffsStatusResponse,
    StopAnalysisResult,
    VehicleSpec,
)

logger = logging.getLogger("chargeprice.scraper")

CHARGEPRICE_MAP_URL = "https://www.chargeprice.app/map"


def _norm_ascii(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower().strip()


def _norm_words(text: str) -> str:
    """Nur Wörter und Zahlen, damit '80x (2023)' und '80x\\n2023' gleich verglichen werden."""
    return " ".join(re.findall(r"[a-z0-9]+", _norm_ascii(text)))


def _parse_first_float(text: str) -> Optional[float]:
    if not text:
        return None
    m = re.search(r"(\d+(?:[.,]\d+)?)", text)
    if not m:
        return None
    return float(m.group(1).replace(",", "."))


def parse_occupancy(
    pills: list[str], preferred_plug: str, min_power_kw: float
) -> tuple[Optional[int], Optional[int]]:
    """Summiert 'frei/gesamt' der Stecker-Pills mit passendem Stecker und genug Leistung."""
    plug = (preferred_plug or "").strip().lower()
    free = total = 0
    for pill in pills:
        text = pill.lower()
        m = re.search(r"(\d+)\s*/\s*(\d+)", text)
        if not m or (plug and plug not in text) or (_parse_first_float(text) or 0.0) < min_power_kw:
            continue
        free += int(m.group(1))
        total += int(m.group(2))
    return (free, total) if total else (None, None)


def _parse_monthly_fee(texts: list[str]) -> Optional[float]:
    joined = " | ".join(texts)
    m = re.search(
        r"(?:base\s*fee|grundgeb[üu]hr|monthly|monat)[^\d]{0,15}(\d+(?:[.,]\d+)?)",
        joined,
        re.IGNORECASE,
    )
    if m:
        return float(m.group(1).replace(",", "."))
    m2 = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:€|eur)?\s*/\s*(?:month|monat)", joined, re.IGNORECASE)
    if m2:
        return float(m2.group(1).replace(",", "."))
    return None


class ChargepriceLoginError(RuntimeError):
    """Login auf chargeprice.app trotz hinterlegter Zugangsdaten nicht möglich."""


class ChargepriceBrowserWorker:
    """Persistenter Playwright-Chromium-Worker für www.chargeprice.app."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._playwright: Optional[Playwright] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None
        self._authenticated: bool = False
        self._my_tariffs_status: Optional[MyTariffsStatusResponse] = None

    @property
    def is_authenticated(self) -> bool:
        return self._authenticated

    def _my_tariffs_cache_path(self):
        return settings.data_dir / "my_tariffs.json"

    def get_cached_my_tariffs(self) -> MyTariffsStatusResponse:
        if self._my_tariffs_status is not None:
            return self._my_tariffs_status
        cache_path = self._my_tariffs_cache_path()
        if cache_path.exists():
            try:
                raw = json.loads(cache_path.read_text(encoding="utf-8"))
                self._my_tariffs_status = MyTariffsStatusResponse.model_validate(raw)
                return self._my_tariffs_status
            except Exception as exc:
                logger.warning("Konnte my_tariffs.json nicht lesen: %s", exc)
        return MyTariffsStatusResponse(authenticated=self._authenticated)

    def _save_my_tariffs_cache(self, tariffs: list[MyTariffEntry], authenticated: bool) -> MyTariffsStatusResponse:
        status_obj = MyTariffsStatusResponse(
            authenticated=authenticated,
            synced_at=datetime.now(timezone.utc).isoformat(),
            count=len(tariffs),
            tariffs=tariffs,
        )
        self._my_tariffs_status = status_obj
        try:
            cache_path = self._my_tariffs_cache_path()
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(
                json.dumps(status_obj.model_dump(), indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning("Konnte my_tariffs.json nicht speichern: %s", exc)
        return status_obj

    async def start(self) -> None:
        if self._context is not None:
            return
        profile_dir = settings.data_dir / "browser_profile"
        profile_dir.mkdir(parents=True, exist_ok=True)

        self._playwright = await async_playwright().start()
        launch_kwargs = dict(
            user_data_dir=str(profile_dir),
            headless=settings.headless,
            viewport={"width": 1366, "height": 840},
            locale="de-DE",
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
            ],
        )
        if settings.browser_executable_path:
            launch_kwargs["executable_path"] = settings.browser_executable_path

        try:
            self._context = await self._playwright.chromium.launch_persistent_context(**launch_kwargs)
        except Exception:
            import shutil
            sys_browser = (
                shutil.which("chromium")
                or shutil.which("chromium-browser")
                or shutil.which("google-chrome")
            )
            if not sys_browser or "executable_path" in launch_kwargs:
                raise
            launch_kwargs["executable_path"] = sys_browser
            self._context = await self._playwright.chromium.launch_persistent_context(**launch_kwargs)
        self._context.set_default_timeout(settings.navigation_timeout_ms)
        pages = self._context.pages
        self._page = pages[0] if pages else await self._context.new_page()

    async def stop(self) -> None:
        async with self._lock:
            if self._context is not None:
                await self._context.close()
                self._context = None
                self._page = None
            if self._playwright is not None:
                await self._playwright.stop()
                self._playwright = None

    async def _get_page(self) -> Page:
        if self._context is None or self._page is None or self._page.is_closed():
            await self.start()
        assert self._page is not None
        return self._page

    async def _dismiss_modals(self, page: Page) -> None:
        """Schließt Tracking-/Willkommens- oder Premium-Popups auf chargeprice.app."""
        try:
            dialog = page.locator("#messageDialog")
            if not await dialog.is_visible():
                return

            tracking_cb = page.locator("#messageDialog input#allowTracking")
            if await tracking_cb.is_visible():
                if await tracking_cb.is_checked():
                    await tracking_cb.uncheck()

            for btn_sel in (
                "#messageDialog button.welcome-later",
                "#messageDialog .premium-hero-close",
                "#messageDialog button.popup-header-close",
            ):
                btn = page.locator(btn_sel).first
                if await btn.is_visible():
                    await btn.click()
                    await page.wait_for_timeout(350)
                    return
        except Exception as exc:
            logger.debug("Modal-Dismiss Hinweis: %s", exc)

    async def _check_auth_state(self, page: Page) -> bool:
        """Prüft, ob der Nutzer auf chargeprice.app eingeloggt ist."""
        has_login_prompt = await page.evaluate(
            """() => {
                const els = Array.from(document.querySelectorAll('a, button, span, label, div'));
                return els.some(el => {
                    if (el.children.length > 3) return false;
                    const txt = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                    if (!txt || txt.length > 60) return false;
                    const r = el.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0 || r.top > 100) return false;
                    return /(login|log in|sign in|anmelden|einloggen|registrieren|register)/i.test(txt);
                });
            }"""
        )
        self._authenticated = not has_login_prompt
        return self._authenticated

    async def _ensure_login(self, page: Page) -> bool:
        """Loggt sich optional mit CHARGEPRICE_EMAIL / CHARGEPRICE_PASSWORD ein."""
        if not settings.chargeprice_email or not settings.chargeprice_password:
            await self._check_auth_state(page)
            return self._authenticated

        if await self._check_auth_state(page):
            return True

        logger.info("Führe Chargeprice-Login über Web-Formular durch...")
        try:
            await self._submit_login_form(page)
            await self._dismiss_modals(page)
            logged_in = await self._check_auth_state(page)
            if not logged_in:
                logger.warning("Chargeprice-Login nicht bestätigt (Zugangsdaten in .env prüfen).")
        except Exception as exc:
            logger.warning("Chargeprice-Login fehlgeschlagen: %s", exc)
            self._authenticated = False
            logged_in = False

        # Neu laden: nach Erfolg für 'Meine Tarife', nach Fehlschlag um den offenen Login-Dialog zu entfernen
        await page.goto(CHARGEPRICE_MAP_URL, wait_until="domcontentloaded")
        await page.wait_for_timeout(1800)
        await self._dismiss_modals(page)
        return logged_in

    async def _submit_login_form(self, page: Page) -> None:
        """Öffnet den Login-Dialog, füllt ihn aus und sendet ihn ab."""
        pw_input = page.locator(
            'form#sign_in input[name="sign_in_password"]:visible, input[type="password"]:visible'
        ).first

        for attempt in range(3):
            await self._dismiss_modals(page)
            # Innerstes Element suchen: Ein Klick auf den umgebenden Container löst den Handler nicht aus.
            pos = await page.evaluate(
                """() => {
                    const matches = Array.from(document.querySelectorAll('a, button, span, label, div')).filter(el => {
                        const txt = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0 && r.top <= 100 && txt.length <= 60 &&
                            /(login|log in|sign in|anmelden|einloggen)/i.test(txt);
                    });
                    const target = matches.find(el => !matches.some(o => o !== el && el.contains(o)));
                    if (!target) return null;
                    const r = target.getBoundingClientRect();
                    return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
                }"""
            )
            if pos:
                await page.mouse.click(pos["x"], pos["y"])
            try:
                await pw_input.wait_for(state="visible", timeout=5000)
                break
            except PlaywrightTimeoutError:
                logger.info("Login-Formular nicht sichtbar (Versuch %d/3).", attempt + 1)
        else:
            raise RuntimeError("Login-Formular auf chargeprice.app ließ sich nicht öffnen.")

        email_input = page.locator(
            'form#sign_in input[name="sign_in_email"]:visible, '
            'form:has(input[type="password"]) input:not([type="password"]):not([type="checkbox"]):visible'
        ).first
        await email_input.fill(settings.chargeprice_email, timeout=8000)
        await pw_input.fill(settings.chargeprice_password, timeout=8000)
        await pw_input.press("Enter")
        await page.wait_for_timeout(2500)

    async def _read_my_tariffs_from_page(
        self,
        page: Page,
        cards_config: CardsConfig,
    ) -> list[MyTariffEntry]:
        """
        Öffnet auf www.chargeprice.app/map den Punkt 'Meine Tarife' (#settingsContent .vehicle-card:has(i.fa-wallet))
        und liest alle aktuell hinterlegten Ladekarten (Zeilen mit rotem 'Entfernen'-Button in #charge-card-list) aus.
        """
        try:
            await self._ensure_explore_panel(page)
            wallet_card = page.locator("#settingsContent .vehicle-card:has(i.fa-wallet)").first
            if await wallet_card.count() > 0 and await wallet_card.is_visible():
                await wallet_card.click()
            else:
                clicked_wallet = await page.evaluate(
                    """() => {
                        const cards = Array.from(document.querySelectorAll('#settingsContent .vehicle-card'));
                        const target = cards.find(el => /(meine tarife|my tariffs|mes tarifs|mijn tarieven)/i.test(el.innerText || ''));
                        if (target) { target.click(); return true; }
                        return false;
                    }"""
                )
                if not clicked_wallet:
                    logger.warning("Konnte 'Meine Tarife'-Karte in #settingsContent nicht finden.")
                    return self.get_cached_my_tariffs().tariffs

            try:
                await page.locator("#manageMyTariffsContent #charge-card-list .price-row").first.wait_for(
                    state="visible", timeout=10000
                )
            except Exception:
                logger.debug("Warten auf #charge-card-list abgelaufen – lese vorhandenen Zustand.")
            await page.wait_for_timeout(600)

            filter_input = page.locator("#manageMyTariffsContent input").first
            if await filter_input.count() > 0 and await filter_input.is_visible():
                cur_filter = await filter_input.input_value()
                if cur_filter:
                    await filter_input.fill("")
                    await page.wait_for_timeout(300)

            raw_selected = await page.evaluate(
                """() => {
                    const rows = Array.from(document.querySelectorAll('#manageMyTariffsContent #charge-card-list .price-row'));
                    const selected = [];
                    for (const row of rows) {
                        const removeBtn = row.querySelector('.tariff-flex-left button.w3-red');
                        if (!removeBtn) continue;
                        const nameEl = row.querySelector('.tariff-flex-right > span');
                        const providerEl = row.querySelector('.tariff-flex-right > label.w3-margin-top');
                        const custEl = row.querySelector('.tariff-flex-right > label.w3-block');
                        const tariffName = nameEl ? (nameEl.textContent || '').replace(/\\s+/g, ' ').trim() : '';
                        const providerName = providerEl ? (providerEl.textContent || '').replace(/\\s+/g, ' ').trim() : '';
                        if (!tariffName && !providerName) continue;
                        selected.push({
                            tariffName: tariffName || providerName,
                            providerName,
                            customerOnly: Boolean(custEl)
                        });
                    }
                    return selected;
                }"""
            )

            close_btn = page.locator('#sidebar button[title="close Sidebar"]').first
            if await close_btn.count() > 0 and await close_btn.is_visible():
                await close_btn.click()
                await page.wait_for_timeout(300)

            entries: list[MyTariffEntry] = []
            seen_keys: set[tuple[str, str]] = set()
            for item in raw_selected:
                t_name = item.get("tariffName") or ""
                p_name = item.get("providerName") or ""
                cid, clabel = resolve_card_identity(p_name, t_name, cards_config.cards)
                dedup_key = (cid, clabel.lower())
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)
                entries.append(
                    MyTariffEntry(
                        id=cid,
                        label=clabel,
                        tariff_name=t_name,
                        provider_name=p_name,
                        customer_only=bool(item.get("customerOnly")),
                    )
                )

            self._save_my_tariffs_cache(entries, authenticated=self._authenticated)
            logger.info(
                "Chargeprice 'Meine Tarife' ausgelesen (%d Karten): %s",
                len(entries),
                ", ".join(e.label for e in entries) or "(keine)",
            )
            return entries
        except Exception as exc:
            logger.warning("Fehler beim Auslesen von 'Meine Tarife': %s", exc)
            return self.get_cached_my_tariffs().tariffs

    async def sync_my_tariffs(self, cards_config: CardsConfig) -> MyTariffsStatusResponse:
        """Loggt sich auf Chargeprice ein und liest live die Liste unter 'Meine Tarife' aus."""
        async with self._lock:
            page = await self._get_page()
            await page.goto(CHARGEPRICE_MAP_URL, wait_until="domcontentloaded")
            await page.wait_for_timeout(1800)
            await self._dismiss_modals(page)
            authenticated = await self._ensure_login(page)
            if not authenticated and settings.chargeprice_email and settings.chargeprice_password:
                # Gespeicherte 'Meine Tarife' nicht mit der Ansicht ohne Login überschreiben
                raise ChargepriceLoginError(
                    "Chargeprice-Login fehlgeschlagen – gespeicherte 'Meine Tarife' bleiben unverändert."
                )
            tariffs = await self._read_my_tariffs_from_page(page, cards_config)
            return self._save_my_tariffs_cache(tariffs, authenticated=authenticated)

    async def _ensure_vehicle(self, page: Page, vehicle: VehicleSpec) -> None:
        """Wählt das gewünschte Fahrzeug (z. B. Skoda Enyaq iV 80x 2023) aus, falls noch nicht aktiv."""
        await self._ensure_explore_panel(page)
        card = page.locator("#preferences #vehicleInfo .vehicle-card").first
        try:  # Die Karte erscheint erst einige Sekunden nach dem Laden der Seite
            await card.wait_for(state="visible", timeout=8000)
        except PlaywrightTimeoutError:
            logger.warning("Fahrzeugauswahl nicht sichtbar – Fahrzeug bleibt unverändert.")
            return

        current_text = _norm_words(await card.inner_text())
        brand_norm = _norm_words(vehicle.brand)
        model_norm = _norm_words(vehicle.model)
        variant_norm = _norm_words(vehicle.variant)
        model_root = model_norm.split()[0] if model_norm else ""

        if brand_norm in current_text and model_norm in current_text and variant_norm in current_text:
            return

        logger.info("Setze Fahrzeug in Chargeprice auf %s %s (%s)...", vehicle.brand, vehicle.model, vehicle.variant)
        await card.click()
        await page.wait_for_timeout(600)

        # 1. Marke wählen
        search_inputs = page.locator("#vehicleSelectionContent input.vehicle-selection-search")
        if await search_inputs.count() > 0 and await search_inputs.first.is_visible():
            await search_inputs.first.fill(vehicle.brand)
            await page.wait_for_timeout(400)

        clicked_brand = await self._click_vehicle_row(page, [brand_norm])
        if not clicked_brand:
            logger.warning("Fahrzeugmarke '%s' nicht gefunden – behalte aktuelle Auswahl.", vehicle.brand)
            return
        await page.wait_for_timeout(500)

        # 2. Modell wählen
        if await search_inputs.count() > 0 and await search_inputs.first.is_visible():
            await search_inputs.first.fill(vehicle.model)
            await page.wait_for_timeout(400)
            rows_count = await page.locator("#vehicleSelectionContent .vehicle-selection-row:visible").count()
            if rows_count == 0 and model_root:
                await search_inputs.first.fill(model_root)
                await page.wait_for_timeout(400)

        clicked_model = await self._click_vehicle_row(page, [model_norm, model_root])
        if not clicked_model:
            logger.warning("Fahrzeugmodell '%s' nicht gefunden.", vehicle.model)
            return
        await page.wait_for_timeout(500)

        # 3. Variante wählen (falls Liste angezeigt wird)
        variant_rows = page.locator("#vehicleSelectionContent .vehicle-selection-row:visible")
        if await variant_rows.count() > 0:
            await self._click_vehicle_row(page, [variant_norm], fallback_first=True)
            await page.wait_for_timeout(600)

    async def _click_vehicle_row(
        self,
        page: Page,
        needles: list[str],
        fallback_first: bool = False,
    ) -> bool:
        rows = page.locator("#vehicleSelectionContent .vehicle-selection-row")
        count = await rows.count()
        first_visible_idx: Optional[int] = None
        visible_rows: list[tuple[int, str]] = []
        for idx in range(count):
            row = rows.nth(idx)
            if not await row.is_visible():
                continue
            if first_visible_idx is None:
                first_visible_idx = idx
            visible_rows.append((idx, _norm_words(await row.inner_text())))
        # Genauesten Suchbegriff zuerst über alle Zeilen prüfen, erst dann den allgemeineren
        for needle in needles:
            for idx, txt in visible_rows:
                if needle and needle in txt:
                    await rows.nth(idx).click()
                    return True
        if fallback_first and first_visible_idx is not None:
            await rows.nth(first_visible_idx).click()
            return True
        return False

    async def _ensure_explore_panel(self, page: Page) -> None:
        search_box = page.locator("#preferences #searchContent input#search-box").first
        if await search_box.is_visible():
            return
        # Klick auf "Explore" / ersten Tab im linken Panel
        await page.evaluate(
            """() => {
                const tabs = Array.from(document.querySelectorAll('#preferences button, #preferences a, #preferences span, #preferences div'));
                const explore = tabs.find(el => /^(explore|erkunden|karte|map)$/i.test((el.textContent || '').trim()));
                if (explore) explore.click();
            }"""
        )
        await page.wait_for_timeout(300)

    async def _open_station_for_stop(
        self,
        page: Page,
        stop: ChargingStopInput,
        min_power_kw: float,
    ) -> None:
        if stop.poi_id:
            url = f"{CHARGEPRICE_MAP_URL}?poi_id={stop.poi_id}&poi_source=chargeprice"
            await page.goto(url, wait_until="domcontentloaded")
            await page.wait_for_timeout(1500)
            await self._dismiss_modals(page)
            await page.locator("#sidebar #pricesContent").wait_for(state="visible", timeout=12000)
            return

        # Sidebar des vorigen Stopps schließen, damit dessen Preise nicht für diesen Stopp gelesen werden
        close_btn = page.locator('#sidebar button[title="close Sidebar"]').first
        if await close_btn.count() > 0 and await close_btn.is_visible():
            await close_btn.click()
            await page.wait_for_timeout(300)

        await self._ensure_explore_panel(page)
        search_box = page.locator("#preferences #searchContent input#search-box").first
        await search_box.wait_for(state="visible", timeout=10000)
        coord_query = f"{stop.lat:.6f}, {stop.lon:.6f}"
        await search_box.click()
        await search_box.fill(coord_query)
        await search_box.press("Enter")

        # Warte auf roten Such-Pin & Laden der umliegenden Stations-Marker
        try:
            await page.locator('img.leaflet-marker-icon[src*="search.svg"]').wait_for(
                state="visible", timeout=7000
            )
        except Exception:
            logger.debug("Such-Pin nicht explizit erschienen für %s", coord_query)

        await page.wait_for_timeout(1500)

        # Nah heranzoomen: In der Ausgangsansicht liegen benachbarte Ladeparks nur wenige Pixel auseinander
        zoom_in = page.locator(".leaflet-control-zoom-in").first
        for _ in range(4):
            if not await zoom_in.is_visible():
                break
            await zoom_in.click()
            await page.wait_for_timeout(400)
        await page.wait_for_timeout(1200)

        await self._open_matching_station(page, stop, min_power_kw)

    async def _list_station_markers(self, page: Page, min_power_kw: float) -> list[dict]:
        """
        Alle Stations-Marker, nächste passende zuerst. Chargeprice zeichnet je nach Stationsdichte Punkte
        (.cp-map-dot-marker) oder Schilder mit kW-Angabe. Jeder Marker erhält einen festen Schlüssel aus Lage
        und Leistung (data-cp-key), der auch gilt, wenn die Karte ihre Marker neu zeichnet.
        """
        return await page.evaluate(
            """(minPowerKw) => {
                const pane = document.querySelector('.leaflet-marker-pane');
                if (!pane) return [];
                const pin = pane.querySelector('img.leaflet-marker-icon[src*="search.svg"]');
                const anchor = (el, bottom) => {
                    if (el._leaflet_pos) return { x: el._leaflet_pos.x, y: el._leaflet_pos.y };
                    const r = el.getBoundingClientRect();
                    return { x: r.left + r.width / 2, y: bottom ? r.bottom : r.top + r.height / 2 };
                };
                const ref = pin ? anchor(pin, true) : null;
                const found = [];
                Array.from(pane.children).forEach(el => {
                    if (el === pin) return;
                    const dot = el.querySelector('.cp-map-dot-marker-dot');
                    const kw = (el.textContent || '').match(/(\\d+(?:[.,]\\d+)?)\\s*kW/i);
                    if (!dot && !kw) return; // z. B. Auswahlring oder Werbung
                    let power;
                    if (kw) {
                        power = parseFloat(kw[1].replace(',', '.'));
                    } else {
                        const style = (dot.getAttribute('style') || '').toLowerCase();
                        if (style.includes('#c2e3fd') || style.includes('194, 227, 253')) power = 11;
                        else if (style.includes('#0497ff') || style.includes('4, 151, 255')) power = 75;
                        else if (style.includes('#006cb8') || style.includes('0, 108, 184')) power = 150;
                        else if (style.includes('#c79b28') || style.includes('199, 155, 40')) power = 150; // Promoted
                        else power = 22;
                    }
                    const pos = anchor(el, !dot);
                    const key = [Math.round(pos.x), Math.round(pos.y), power].join('_');
                    el.setAttribute('data-cp-key', key);
                    found.push({ key, power, dist: ref ? Math.hypot(pos.x - ref.x, pos.y - ref.y) : 0 });
                });
                // Punkte kennen nur Leistungsklassen: 60 kW und 149 kW haben dieselbe Farbe (75)
                const fits = m => m.power >= Math.min(minPowerKw, 150) || (minPowerKw < 150 && m.power === 75);
                return found
                    .map(m => ({ ...m, fits: fits(m) }))
                    .sort((a, b) => (b.fits - a.fits) || (a.dist - b.dist));
            }""",
            min_power_kw,
        )

    async def _click_station_marker(self, page: Page, key: str) -> bool:
        """Klickt genau diesen Marker an und wartet auf die Preisansicht."""
        close_btn = page.locator('#sidebar button[title="close Sidebar"]').first
        if await close_btn.count() > 0 and await close_btn.is_visible():
            await close_btn.click()
            await page.wait_for_timeout(300)

        prices = page.locator("#sidebar #pricesContent")
        marker = page.locator(f'.leaflet-marker-pane > [data-cp-key="{key}"]').first
        for attempt in range(2):
            await self._list_station_markers(page, 0)  # Schlüssel erneuern, falls die Karte neu gezeichnet wurde
            # Such-Pin und Nachbarmarker liegen oft darüber und würden den Klick abfangen
            await page.evaluate(
                """(key) => document.querySelectorAll('.leaflet-marker-pane > *').forEach(el => {
                    el.style.pointerEvents = el.getAttribute('data-cp-key') === key ? 'auto' : 'none';
                })""",
                key,
            )
            prev_url = page.url
            was_open = await prices.is_visible()
            try:
                if attempt == 0:
                    await marker.click(force=True, timeout=3000)
                else:
                    await marker.dispatch_event("click", timeout=3000)
            except PlaywrightError as exc:
                logger.info("Stations-Klick fehlgeschlagen (Versuch %d/2): %s", attempt + 1, exc)
            for _ in range(16):
                await page.wait_for_timeout(250)
                await self._dismiss_modals(page)
                if await prices.is_visible() and (page.url != prev_url or not was_open):
                    await page.wait_for_timeout(400)
                    return True
        return False

    async def _read_open_station(self, page: Page, stop: ChargingStopInput) -> tuple[str, Optional[float]]:
        """Betreiber der geöffneten Station und ihre Entfernung zum gesuchten Punkt in Metern."""
        raw = await page.evaluate(
            """() => {
                const icon = document.querySelector('#station-info i.fa-sitemap');
                const link = document.querySelector('#sidebar a[href*="daddr="]');
                return {
                    operator: icon ? (icon.parentElement.textContent || '').trim() : '',
                    href: link ? link.getAttribute('href') : ''
                };
            }"""
        )
        m = re.search(r"daddr=(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)", raw["href"] or "")
        distance: Optional[float] = None
        if m:
            north = (float(m.group(1)) - stop.lat) * 111_200
            east = (float(m.group(2)) - stop.lon) * 111_200 * math.cos(math.radians(stop.lat))
            distance = math.hypot(north, east)
        return raw["operator"], distance

    async def _open_matching_station(self, page: Page, stop: ChargingStopInput, min_power_kw: float) -> None:
        """
        Öffnet die Station am gesuchten Punkt. An Ladeparks stehen mehrere Betreiber nebeneinander, daher wird
        nach dem Öffnen geprüft, ob Betreiber und Standort stimmen, und sonst die nächste probiert.
        """
        markers: list[dict] = []
        for _ in range(4):
            markers = await self._list_station_markers(page, min_power_kw)
            if any(m["fits"] for m in markers):
                break
            await page.wait_for_timeout(1200)

        want = operator_tokens(stop.operator or "")
        operator_given = bool(want)
        if not want:
            want = operator_tokens(stop.name or "")

        seen: list[tuple[float, str, str]] = []
        for marker in markers[:8]:
            if not await self._click_station_marker(page, marker["key"]):
                continue
            operator, distance = await self._read_open_station(page, stop)
            meters = distance if distance is not None else float(marker["dist"])
            logger.info("Station geprüft: %s, %.0f m vom gesuchten Punkt", operator or "?", meters)
            if meters <= 500 and want and want & operator_tokens(operator):
                return
            if marker["fits"] and meters <= 500:
                seen.append((meters, marker["key"], operator or "unbekannt"))

        if not seen:
            raise RuntimeError(
                f"Keine passende Ladestation auf Chargeprice nahe ({stop.lat:.5f}, {stop.lon:.5f}) gefunden."
            )
        seen.sort()
        # Kein Betreiber stimmt überein. Mit bekanntem Betreiber nur übernehmen, wenn der Standort eindeutig ist –
        # sonst würden Preise einer fremden Säule angezeigt.
        nearby = [s for s in seen if s[0] <= 150]
        if operator_given and len(nearby) != 1:
            others = ", ".join(dict.fromkeys(s[2] for s in seen))
            raise RuntimeError(f"{stop.operator} hat Chargeprice an diesem Standort nicht (gefunden: {others}).")
        best = nearby[0] if nearby else seen[0]
        if not await self._click_station_marker(page, best[1]):
            raise RuntimeError("Die Station wurde auf Chargeprice gefunden, ihre Preise ließen sich aber nicht öffnen.")

    async def _wait_for_prices(self, page: Page) -> None:
        """Wartet, bis die Preisliste geladen ist und sich nicht mehr ändert (wird nach jeder Eingabe neu berechnet)."""
        last, stable = "", 0
        for _ in range(25):
            text = await page.evaluate(
                """() => Array.from(document.querySelectorAll('#prices .price-row'))
                    .map(r => (r.textContent || '').replace(/\\s+/g, ' ')).join('|')"""
            )
            stable = stable + 1 if text and text == last else 0
            if stable >= 3:
                return
            last = text
            await page.wait_for_timeout(400)
        logger.warning("Preisliste ist nicht zur Ruhe gekommen – lese vorhandenen Stand.")

    async def _set_soc_range(self, page: Page, start_soc: int, target_soc: int) -> bool:
        """
        Stellt den SoC-Bereich (z. B. 13-80%) über die noUiSlider-Handles prozentgenau ein.
        Gibt False zurück, wenn sich der gewünschte Bereich nicht einstellen ließ.
        """
        req_start = max(5, min(90, start_soc))
        req_target = max(req_start + 5, min(100, target_soc))

        range_loc = page.locator("#chargeSummaryBatteryRange").first
        if await range_loc.is_visible():
            txt = await range_loc.inner_text()
            m = re.search(r"(\d+)\s*-\s*(\d+)", txt)
            if m and int(m.group(1)) == req_start and int(m.group(2)) == req_target:
                return True

        lower = page.locator("#batteryRange .noUi-handle-lower").first
        upper = page.locator("#batteryRange .noUi-handle-upper").first
        # Nur aufklappen, wenn der Regler zu ist – ein weiterer Klick würde ihn wieder schließen
        if not await lower.is_visible():
            edit_btn = page.locator("#batteryRangeEditButton .charge-summary-edit").first
            if not await edit_btn.is_visible():
                return False
            await edit_btn.click()
            await page.wait_for_timeout(350)

        reached = {}
        # Untere Grenze zweimal: Sie kann erst über die alte obere Grenze hinaus, wenn diese verschoben ist
        for name, handle, desired in (
            ("start", lower, req_start),
            ("target", upper, req_target),
            ("start", lower, req_start),
        ):
            if not await handle.is_visible():
                return False
            await handle.focus()
            for _ in range(100):  # ein Tastendruck = 1 %
                val_str = await handle.get_attribute("aria-valuenow")
                if val_str is None:
                    break
                cur = round(float(val_str))
                reached[name] = cur
                if cur == desired:
                    break
                key = "ArrowRight" if cur < desired else "ArrowLeft"
                await page.keyboard.press(key)
                await page.wait_for_timeout(40)

        await page.wait_for_timeout(900)
        if reached != {"start": req_start, "target": req_target}:
            logger.warning("Ladebereich %d-%d %% nicht einstellbar, erreicht: %s", req_start, req_target, reached)
            return False
        return True

    async def _list_and_pick_connectors(
        self,
        page: Page,
        preferred_plug: str,
        min_power_kw: float,
    ) -> tuple[list[str], list[int]]:
        """Liest alle Stecker-Pills (#select-charge-point span.cp-button) und liefert passende Indizes."""
        pills_data = await page.evaluate(
            """() => {
                const pills = Array.from(document.querySelectorAll('#select-charge-point span.cp-button'));
                return pills.map((el, idx) => {
                    const text = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                    const active = el.classList.contains('pc-main');
                    return { idx, text, active };
                });
            }"""
        )
        available = [p["text"] for p in pills_data]
        want_plug = preferred_plug.strip().lower()

        scored: list[tuple[int, float, int]] = []
        for p in pills_data:
            txt_low = p["text"].lower()
            kw = _parse_first_float(txt_low) or 0.0
            plug_match = 1 if (want_plug and want_plug in txt_low) else 0
            min_ok = 1 if kw >= min_power_kw else 0
            scored.append((plug_match * 2 + min_ok, kw, int(p["idx"])))

        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        candidate_indices = [item[2] for item in scored] if scored else []
        return available, candidate_indices

    async def _read_occupancy(
        self, page: Page, preferred_plug: str, min_power_kw: float
    ) -> tuple[Optional[int], Optional[int]]:
        """
        Freie und gesamte Ladepunkte ('300 kW CCS 1/2 verfügbar') über alle passenden Stecker der Station.
        Die Belegung lädt Chargeprice nach; manche Betreiber liefern keine.
        """
        for _ in range(5):
            pills, _ = await self._list_and_pick_connectors(page, preferred_plug, min_power_kw)
            points = parse_occupancy(pills, preferred_plug, min_power_kw)
            if points[1] is not None:
                return points
            await page.wait_for_timeout(500)
        return None, None

    async def _extract_tariffs_from_dom(
        self,
        page: Page,
    ) -> tuple[list[ExtractedTariff], int, Optional[float]]:
        """
        Extrahiert alle sichtbaren Tarife sowohl im Modus 'kwh' (€/kWh) als auch 'total' (Gesamtpreis €),
        sowie Anzahl und günstigsten Preis eventuell gesperrter Tarife (.price-row-locked).
        """
        mode_select = page.locator("select.price-mode-select").first
        has_mode_select = await mode_select.is_visible()

        if has_mode_select:
            await mode_select.select_option("kwh")
            await page.wait_for_timeout(350)

        raw_kwh = await self._read_price_rows_js(page)

        raw_total: list[dict] = []
        if has_mode_select:
            await mode_select.select_option("total")
            await page.wait_for_timeout(350)
            raw_total = await self._read_price_rows_js(page)
            await mode_select.select_option("kwh")

        visible_tariffs: list[ExtractedTariff] = []
        locked_count = 0
        lowest_locked_kwh: Optional[float] = None

        # Gesamtpreise über den Tarif zuordnen: Die Reihenfolge kann sich zwischen den Ansichten ändern
        def row_key(r: dict) -> tuple:
            return (r.get("section"), r.get("providerName"), r.get("tariffName"), tuple(r.get("notes") or []))

        totals: dict[tuple, list[dict]] = {}
        for r in raw_total:
            totals.setdefault(row_key(r), []).append(r)

        for row in raw_kwh:
            same = totals.get(row_key(row))
            total_row = same.pop(0) if same else {}
            kwh_val = _parse_first_float(row.get("priceText", ""))
            tot_val = _parse_first_float(total_row.get("priceText", ""))

            if row.get("locked"):
                locked_count += 1
                if kwh_val is not None:
                    if lowest_locked_kwh is None or kwh_val < lowest_locked_kwh:
                        lowest_locked_kwh = kwh_val
                continue

            notes_list: list[str] = list(row.get("notes") or [])
            monthly_fee = _parse_monthly_fee(notes_list)

            visible_tariffs.append(
                ExtractedTariff(
                    tariff_name=row.get("tariffName") or "Unbekannter Tarif",
                    provider_name=row.get("providerName") or "",
                    section=row.get("section") or "",
                    price_eur_per_kwh=kwh_val,
                    total_price_eur=tot_val,
                    raw_price_kwh_text=row.get("priceText") or "",
                    raw_total_price_text=total_row.get("priceText") or "",
                    monthly_fee_eur=monthly_fee,
                    blocking_fee_note=row.get("feeNote") or None,
                    tags=notes_list,
                )
            )

        return visible_tariffs, locked_count, lowest_locked_kwh

    async def _read_price_rows_js(self, page: Page) -> list[dict]:
        return await page.evaluate(
            """() => {
                const container = document.querySelector('#prices');
                if (!container) return [];
                let currentSection = '';
                const out = [];

                const walk = (root) => {
                    for (const child of Array.from(root.children)) {
                        if (child.classList.contains('price-header')) {
                            const titleEl = child.querySelector('.price-section-title') || child;
                            currentSection = (titleEl.textContent || '').trim();
                            continue;
                        }
                        if (child.classList.contains('price-row')) {
                            const locked = child.classList.contains('price-row-locked') ||
                                Boolean(child.querySelector('.price-locked-blur, .fa-lock'));
                            const tariffEl = child.querySelector('.price-flex-left .tariff-name');
                            const empAttr = child.getAttribute('data-emp-name') || '';
                            const leftLabels = Array.from(child.querySelectorAll('.price-flex-left > label'))
                                .map(l => (l.textContent || '').trim())
                                .filter(Boolean);
                            const providerName = empAttr || leftLabels[0] || '';
                            const tagTexts = Array.from(child.querySelectorAll('.price-flex-left .w3-tag, .price-flex-left label.w3-block'))
                                .map(el => (el.textContent || '').replace(/\\s+/g, ' ').trim())
                                .filter(Boolean);

                            const rightLabels = Array.from(child.querySelectorAll('.price-flex-right > label'))
                                .map(l => (l.textContent || '').replace(/\\s+/g, ' ').trim())
                                .filter(Boolean);

                            out.push({
                                section: currentSection,
                                locked,
                                tariffName: tariffEl ? (tariffEl.textContent || '').trim() : '',
                                providerName,
                                notes: tagTexts,
                                priceText: rightLabels[0] || '',
                                feeNote: rightLabels.slice(1).join(' | ')
                            });
                            continue;
                        }
                        if (child.children && child.children.length > 0) {
                            walk(child);
                        }
                    }
                };
                walk(container);
                return out;
            }"""
        )

    async def analyze_stops(
        self,
        stops: list[ChargingStopInput],
        vehicle: VehicleSpec,
        cards_config: CardsConfig,
        only_card_ids: Optional[list[str]] = None,
        progress_callback=None,
    ) -> tuple[list[StopAnalysisResult], bool, list[MyTariffEntry]]:
        async with self._lock:
            page = await self._get_page()
            await page.goto(CHARGEPRICE_MAP_URL, wait_until="domcontentloaded")
            await page.wait_for_timeout(1800)
            await self._dismiss_modals(page)

            authenticated = await self._ensure_login(page)
            cached_mt = self.get_cached_my_tariffs()
            if cached_mt.synced_at is None or (authenticated and not cached_mt.authenticated and cached_mt.count == 0):
                # Einmalig beim ersten Lauf auslesen; danach nur noch auf expliziten Anstoß (/api/my-tariffs/sync)
                my_tariffs = list(await self._read_my_tariffs_from_page(page, cards_config))
            else:
                my_tariffs = list(cached_mt.tariffs)
            strict_my_tariffs = bool(
                cards_config.use_only_chargeprice_my_tariffs and (authenticated or len(my_tariffs) > 0)
            )
            await self._ensure_vehicle(page, vehicle)

            results: list[StopAnalysisResult] = []
            for idx, stop in enumerate(stops, start=1):
                start_soc = stop.start_soc if stop.start_soc is not None else settings.default_start_soc
                target_soc = stop.target_soc if stop.target_soc is not None else settings.default_target_soc
                min_power = stop.min_power_kw if stop.min_power_kw is not None else settings.default_min_power_kw
                pref_plug = stop.preferred_plug or settings.default_plug

                try:
                    await self._open_station_for_stop(page, stop, min_power)
                    soc_ok = await self._set_soc_range(page, start_soc, target_soc)

                    station_name = (
                        await page.locator("#sidebarHeader").first.inner_text()
                        if await page.locator("#sidebarHeader").count() > 0
                        else None
                    )
                    address = (
                        await page.locator("#station-info > label").first.inner_text()
                        if await page.locator("#station-info > label").count() > 0
                        else None
                    )
                    operator_loc = page.locator("#station-info span.w3-tag:has(i.fa-sitemap) label").first
                    operator = await operator_loc.inner_text() if await operator_loc.count() > 0 else None

                    summary_loc = page.locator("#parameterNote .charge-summary").first
                    charge_summary = await summary_loc.inner_text() if await summary_loc.count() > 0 else None

                    cur_url = page.url
                    parsed_qs = parse_qs(urlparse(cur_url).query)
                    poi_id = (parsed_qs.get("poi_id") or [stop.poi_id])[0]

                    available_connectors, candidate_indices = await self._list_and_pick_connectors(
                        page, pref_plug, min_power
                    )

                    selected_connector_text: Optional[str] = None
                    visible_tariffs: list[ExtractedTariff] = []
                    matching_cards: list[ExtractedTariff] = []
                    locked_count = 0
                    lowest_locked_kwh: Optional[float] = None

                    # Prüfe den besten passenden Stecker; falls dort keine eigene Karte greift
                    # (z. B. 400 kW vs. 250 kW CCS am selben Standort), prüfe bis zu 2 passende Stecker.
                    indices_to_try = candidate_indices[:2] if candidate_indices else [None]
                    for pill_idx in indices_to_try:
                        if pill_idx is not None:
                            pill = page.locator("#select-charge-point span.cp-button").nth(pill_idx)
                            if await pill.is_visible():
                                cls = (await pill.get_attribute("class")) or ""
                                if "pc-main" not in cls:
                                    await pill.click()
                                    await page.wait_for_timeout(900)
                                selected_connector_text = (await pill.inner_text()).replace("\n", " ").strip()

                        await self._wait_for_prices(page)
                        vis, l_cnt, l_min = await self._extract_tariffs_from_dom(page)
                        matched_here: list[ExtractedTariff] = []
                        for t in vis:
                            m = match_tariff_to_user_cards(
                                t,
                                cards_config,
                                only_card_ids=only_card_ids,
                                my_tariffs=my_tariffs,
                                strict_my_tariffs=strict_my_tariffs,
                            )
                            if m is not None:
                                t.matched_card_id, t.matched_card_label = m
                                matched_here.append(t)

                        matched_here.sort(key=tariff_sort_key)
                        vis.sort(key=tariff_sort_key)

                        if not visible_tariffs or matched_here:
                            visible_tariffs = vis
                            matching_cards = matched_here
                            locked_count = l_cnt
                            lowest_locked_kwh = l_min

                        if matching_cards:
                            break

                    points_free, points_total = await self._read_occupancy(page, pref_plug, min_power)

                    notes: list[str] = []
                    if not soc_ok:
                        notes.append(
                            f"Ladebereich {start_soc}–{target_soc} % ließ sich nicht einstellen – "
                            "Preise gelten für den bei Chargeprice angezeigten Bereich."
                        )
                    if not authenticated and settings.chargeprice_email and settings.chargeprice_password:
                        notes.append(
                            "Chargeprice-Login fehlgeschlagen – Preise ohne Login abgefragt, "
                            "ggf. fehlen eigene Karten."
                        )
                    if strict_my_tariffs and not my_tariffs:
                        notes.append(
                            "In deinem Chargeprice-Account sind unter 'Meine Tarife' aktuell noch keine Karten hinterlegt (es wurde nur Ad-hoc geprüft)."
                        )
                    if locked_count > 0:
                        notes.append(
                            f"{locked_count} weitere Tarife sind in der kostenlosen Chargeprice-Webansicht "
                            f"gesperrt (günstigster gesperrter Tarif ab "
                            f"{lowest_locked_kwh:.2f} €/kWh). Hinterlege CHARGEPRICE_EMAIL und "
                            f"CHARGEPRICE_PASSWORD (Chargeprice Premium) in .env, um alle Ladekarten freizuschalten."
                            if lowest_locked_kwh is not None
                            else f"{locked_count} weitere Tarife sind ohne Chargeprice-Premium-Login gesperrt."
                        )
                    if not matching_cards and visible_tariffs:
                        notes.append(
                            "Keine deiner unter 'Meine Tarife' hinterlegten Karten ist an dieser Station verfügbar."
                            if strict_my_tariffs
                            else "Keine deiner aktivierten Karten aus my_cards.json unter den ungesperrten Tarifen gefunden."
                        )

                    results.append(
                        StopAnalysisResult(
                            stop_index=idx,
                            input_name=stop.name,
                            input_lat=stop.lat,
                            input_lon=stop.lon,
                            start_soc=start_soc,
                            target_soc=target_soc,
                            status="ok",
                            station_name=station_name.strip() if station_name else None,
                            operator=operator.strip() if operator else None,
                            address=address.strip() if address else None,
                            chargeprice_poi_id=poi_id,
                            chargeprice_url=cur_url,
                            selected_connector=selected_connector_text,
                            available_connectors=available_connectors,
                            points_free=points_free,
                            points_total=points_total,
                            points_checked_at=(
                                datetime.now(timezone.utc).isoformat() if points_total is not None else None
                            ),
                            charge_summary=charge_summary.strip() if charge_summary else None,
                            cheapest_card=matching_cards[0] if matching_cards else None,
                            matching_my_cards=matching_cards,
                            cheapest_visible_overall=visible_tariffs[0] if visible_tariffs else None,
                            visible_tariffs_count=len(visible_tariffs),
                            locked_tariffs_count=locked_count,
                            lowest_locked_price_eur_per_kwh=lowest_locked_kwh,
                            notes=notes,
                        )
                    )
                except Exception as exc:
                    logger.exception("Fehler bei Ladestopp %d (%s, %s):", idx, stop.lat, stop.lon)
                    results.append(
                        StopAnalysisResult(
                            stop_index=idx,
                            input_name=stop.name,
                            input_lat=stop.lat,
                            input_lon=stop.lon,
                            start_soc=start_soc,
                            target_soc=target_soc,
                            status="error",
                            error_message=str(exc),
                        )
                    )
                if progress_callback is not None:
                    try:
                        progress_callback(idx, len(stops))
                    except Exception:
                        pass

            # Die Kartenseite samt Werbung würde sonst bis zur nächsten Abfrage weiter Rechenzeit und Speicher belegen
            try:
                await page.goto("about:blank")
            except PlaywrightError as exc:
                logger.debug("Leere Seite nicht geöffnet: %s", exc)
            return results, authenticated, my_tariffs


browser_worker = ChargepriceBrowserWorker()
