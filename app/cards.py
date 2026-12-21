from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from app.models import CardRule, CardsConfig, ExtractedTariff


def load_cards_config(path: Path) -> CardsConfig:
    if not path.exists():
        return CardsConfig(
            cards=[
                CardRule(
                    id="ad_hoc",
                    label="Ad-hoc / Direktzahlung",
                    enabled=True,
                    match_tariff=["ad-hoc", "adhoc", "direct payment"],
                )
            ]
        )
    raw = json.loads(path.read_text(encoding="utf-8"))
    return CardsConfig.model_validate(raw)


def save_cards_config(path: Path, config: CardsConfig) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "_beschreibung": (
            "Feste Liste deiner vorhandenen Ladekarten. Nur Karten mit 'enabled: true' "
            "werden bei der Suche nach der günstigsten Karte berücksichtigt."
        ),
        **config.model_dump(),
    }
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def match_tariff_to_user_cards(
    tariff: ExtractedTariff,
    config: CardsConfig,
    only_card_ids: Optional[list[str]] = None,
) -> Optional[tuple[str, str]]:
    """
    Prüft, ob ein auf Chargeprice gefundener Tarif zu einer der eigenen Ladekarten passt.
    Gibt (card_id, card_label) zurück oder None.
    """
    t_name = (tariff.tariff_name or "").strip().lower()
    p_name = (tariff.provider_name or "").strip().lower()
    combined = f"{p_name} {t_name}".strip()
    tags_text = " ".join(tariff.tags).lower()

    if config.exclude_business_tariffs and ("(business)" in combined or "business" in t_name):
        return None

    allowed_ids = set(only_card_ids) if only_card_ids else None

    for rule in config.cards:
        if allowed_ids is not None:
            if rule.id not in allowed_ids:
                continue
        elif not rule.enabled:
            continue

        if rule.exclude_keywords and any(kw.lower() in combined or kw.lower() in tags_text for kw in rule.exclude_keywords):
            continue

        if (
            rule.max_monthly_fee_eur is not None
            and tariff.monthly_fee_eur is not None
            and tariff.monthly_fee_eur > rule.max_monthly_fee_eur + 1e-6
        ):
            continue

        provider_ok = True
        if rule.match_provider:
            provider_ok = any(pat.lower() in combined for pat in rule.match_provider)

        tariff_ok = True
        if rule.match_tariff:
            tariff_ok = any(pat.lower() in combined for pat in rule.match_tariff)

        if provider_ok and tariff_ok and (rule.match_provider or rule.match_tariff):
            return (rule.id, rule.label)

    # Optional: Ad-hoc immer erlauben
    if config.always_include_adhoc and allowed_ids is None:
        if t_name in {"ad-hoc", "adhoc", "direct payment", "direktzahlung"}:
            return ("ad_hoc", "Ad-hoc / Direktzahlung")

    # Optional: Im eingeloggten Chargeprice-Account bereits in "WALLET" / "Meine Tarife" hinterlegte Karten übernehmen
    if config.include_chargeprice_wallet_section and allowed_ids is None:
        if tariff.section.strip().upper() in {"WALLET", "MEINE TARIFE"}:
            label = f"{tariff.provider_name} – {tariff.tariff_name}".strip(" –")
            return ("chargeprice_wallet", label or "Chargeprice Wallet")

    return None


def tariff_sort_key(t: ExtractedTariff) -> tuple[int, float, float]:
    """Sortiert Tarife primär nach Gesamtpreis (falls vorhanden), sonst nach €/kWh."""
    has_price = 0 if (t.total_price_eur is not None or t.price_eur_per_kwh is not None) else 1
    primary = (
        t.total_price_eur
        if t.total_price_eur is not None
        else (t.price_eur_per_kwh * 50.0 if t.price_eur_per_kwh is not None else 999999.0)
    )
    secondary = t.price_eur_per_kwh if t.price_eur_per_kwh is not None else 999999.0
    return (has_price, primary, secondary)
