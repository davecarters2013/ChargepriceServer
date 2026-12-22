from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Optional

from app.models import CardRule, CardsConfig, ExtractedTariff, MyTariffEntry

MY_TARIFFS_SECTIONS = {
    "MEINE TARIFE",
    "MY TARIFFS",
    "WALLET",
    "MES TARIFS",
    "MIJN TARIEVEN",
}

# Auch Varianten wie "Ad-hoc (Credit card)" / "Ad-hoc (Kreditkarte)"
ADHOC_NAME_RE = re.compile(r"^(ad[\s-]?hoc|direct payment|direktzahlung)\b", re.IGNORECASE)

# Wörter, die in Betreibernamen nichts zur Unterscheidung beitragen
_GENERIC_OPERATOR_WORDS = set(
    "gmbh ag co kg kgaa se mbh ev ug und and the der die das deutschland germany europa europe energy energie "
    "mobility charging charge recharge pulse go network station stations ladestation ladesaeule ladepark "
    "unknown unbekannt operator betreiber stiftung cokg entwicklungsgesellschaft dienstleistung "
    "dienstleistungen holding services service solutions stadtwerke public".split()
)
# Firmenname im Ladesäulenregister -> Markenname bei Chargeprice
_OPERATOR_ALIASES = {"bp": "aral", "mblty": "rast", "tank": "rast", "smatrics": "enbw"}


# Tarife, deren Name bei Chargeprice anders lautet als die Kartenbezeichnung in E-Nav
_KNOWN_CARD_IDS = {
    ("aral/bp pulse", "klassik-tarif"): "aral_pulse_klassik",
    ("elli (volkswagen)", "skoda powerpass basic"): "powerpass_free",
    ("mblty (tank & rast)", "mblty"): "mblty",
}
# Direktzahlung bei diesen Anbietern ist in E-Nav eine eigene Karte
_ADHOC_CARD_IDS = {"aldi nord": "aldi_nord", "aldi sud": "aldi_sued", "jet strom": "jet_strom_app"}
# Farbig hervorgehobene Zeilen zeigen den Anbieter in 'Meine Tarife' nur als Logo
_LOGO_ONLY_PROVIDERS = {"pay as you go": "Cariqa", "incharge": "Vattenfall"}


def operator_tokens(text: str) -> set[str]:
    """Kennzeichnende Wörter eines Betreibernamens, z. B. 'EWE Go GmbH' -> {'ewe'}."""
    norm = _norm_token((text or "").replace("ß", "ss"))
    words = [w for w in re.findall(r"[a-z0-9]+", norm) if len(w) >= 2 and not w.isdigit()]
    return {_OPERATOR_ALIASES.get(w, w) for w in words if w not in _GENERIC_OPERATOR_WORDS}


def _norm_token(value: str) -> str:
    nfkd = unicodedata.normalize("NFKD", value or "")
    ascii_only = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", ascii_only).strip().lower()


def _slugify_card_id(value: str) -> str:
    norm = _norm_token(value)
    slug = re.sub(r"[^a-z0-9]+", "_", norm).strip("_")
    return f"cp_{slug[:48]}" if slug else "cp_tariff"


def is_my_tariffs_section(section: str) -> bool:
    return (section or "").strip().upper() in MY_TARIFFS_SECTIONS


def is_adhoc_tariff_name(tariff_name: str) -> bool:
    return bool(ADHOC_NAME_RE.match((tariff_name or "").strip()))


def format_card_label(provider_name: str, tariff_name: str) -> str:
    p = (provider_name or "").strip()
    t = (tariff_name or "").strip()
    if is_adhoc_tariff_name(t):
        return f"Ad-hoc ({p})" if p else "Ad-hoc / Direktzahlung"
    if not p:
        return t or "Unbekannter Tarif"
    if not t:
        return p
    p_norm = _norm_token(p)
    t_norm = _norm_token(t)
    if p_norm == t_norm or p_norm in t_norm:
        return t
    if t_norm in p_norm:
        return p
    return f"{p} – {t}"


def resolve_card_identity(
    provider_name: str,
    tariff_name: str,
    fallback_rules: Optional[list[CardRule]] = None,
) -> tuple[str, str]:
    """
    Erzeugt eine eindeutige (card_id, card_label) für einen Tarif aus Chargeprice 'Meine Tarife'.
    Nutzt nach Möglichkeit bekannte kanonische IDs (kompatibel mit E-Nav ChargingTariff.id),
    behält aber die exakte Tarifbezeichnung aus Chargeprice bei.
    """
    t_name = (tariff_name or "").strip()
    p_name = (provider_name or "").strip()
    if is_adhoc_tariff_name(t_name):
        return ("ad_hoc", "Ad-hoc / Direktzahlung")

    label = format_card_label(p_name, t_name)
    known_id = _KNOWN_CARD_IDS.get((_norm_token(p_name), _norm_token(t_name)))
    if known_id:
        return (known_id, label)
    combined = f"{p_name} {t_name}".strip().lower()

    if fallback_rules:
        for rule in fallback_rules:
            if rule.id == "ad_hoc":
                continue
            if rule.exclude_keywords and any(kw.lower() in combined for kw in rule.exclude_keywords):
                continue
            provider_ok = (not rule.match_provider) or any(pat.lower() in combined for pat in rule.match_provider)
            tariff_ok = (not rule.match_tariff) or any(pat.lower() in combined for pat in rule.match_tariff)
            if provider_ok and tariff_ok and (rule.match_provider or rule.match_tariff):
                return (rule.id, label)

    return (_slugify_card_id(label), label)


def build_wallet_entries(rows: list[dict], fallback_rules: Optional[list[CardRule]] = None) -> list[MyTariffEntry]:
    """
    Macht aus den Zeilen von 'Meine Tarife' die eigenen Karten. Jede Zeile bleibt eine eigene Karte:
    'Ad-hoc' bei ALDI und 'Ad-hoc' bei Lidl sind verschiedene Einträge.
    """
    entries: list[MyTariffEntry] = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        tariff = (row.get("tariffName") or "").strip()
        provider = (row.get("providerName") or "").strip() or _LOGO_ONLY_PROVIDERS.get(_norm_token(tariff), "")
        key = (_norm_token(provider), _norm_token(tariff))
        if key in seen:
            continue
        seen.add(key)
        if is_adhoc_tariff_name(tariff):
            cid, label = _ADHOC_CARD_IDS.get(key[0], "ad_hoc"), format_card_label(provider, tariff)
        else:
            cid, label = resolve_card_identity(provider, tariff, fallback_rules)
        entries.append(
            MyTariffEntry(
                id=cid,
                label=label,
                tariff_name=tariff,
                provider_name=provider,
                customer_only=bool(row.get("customerOnly")),
            )
        )
    return entries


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
            "Standardmäßig liest der Server deine aktuellen Karten direkt aus deinem eingeloggten "
            "Chargeprice-Account unter 'Meine Tarife' (use_only_chargeprice_my_tariffs: true). "
            "Die Liste 'cards' dient als Fallback ohne Login sowie zur Zuordnung bekannter Karten-IDs."
        ),
        **config.model_dump(),
    }
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _match_against_my_tariffs_list(
    tariff: ExtractedTariff,
    my_tariffs: list[MyTariffEntry],
    fallback_rules: Optional[list[CardRule]] = None,
) -> Optional[tuple[str, str]]:
    t_norm = _norm_token(tariff.tariff_name)
    p_norm = _norm_token(tariff.provider_name)
    resolved_id, _ = resolve_card_identity(tariff.provider_name, tariff.tariff_name, fallback_rules)
    for entry in my_tariffs:
        et_norm = _norm_token(entry.tariff_name)
        ep_norm = _norm_token(entry.provider_name)
        if not et_norm:
            continue
        # Exakter Tarifname (+ Provider kompatibel, falls in beiden angegeben)
        if t_norm == et_norm:
            if not ep_norm or not p_norm or ep_norm in p_norm or p_norm in ep_norm:
                return (entry.id, format_card_label(tariff.provider_name or entry.provider_name, entry.tariff_name))
        # Falls in #charge-card-list nur der kombinierte Name stand (z. B. Highlighted Row ohne separates Provider-Label)
        if not ep_norm and p_norm and et_norm == _norm_token(f"{tariff.provider_name} {tariff.tariff_name}"):
            return (entry.id, entry.label)
    # Leicht abweichende Schreibweise derselben Karte. Der Anbieter allein genügt nicht: An EWE-Go-Säulen
    # laufen z. B. auch "Cariqa Platform Price" und Kreditkarte unter dem Anbieternamen EWE Go.
    for entry in my_tariffs:
        et_norm = _norm_token(entry.tariff_name)
        if (
            entry.id
            and resolved_id == entry.id
            and not resolved_id.startswith("cp_")
            and t_norm
            and et_norm
            and (t_norm in et_norm or et_norm in t_norm)
        ):
            return (entry.id, format_card_label(tariff.provider_name or entry.provider_name, entry.tariff_name))
    return None


def match_tariff_to_user_cards(
    tariff: ExtractedTariff,
    config: CardsConfig,
    only_card_ids: Optional[list[str]] = None,
    my_tariffs: Optional[list[MyTariffEntry]] = None,
    strict_my_tariffs: bool = False,
) -> Optional[tuple[str, str]]:
    """
    Prüft, ob ein auf Chargeprice gefundener Tarif zu den eigenen Ladekarten gehört.
    - Wenn `strict_my_tariffs=True` (Standard bei eingeloggtem Chargeprice-Account):
      werden AUSSCHLIESSLICH die gespeicherten Karten aus 'Meine Tarife' (`my_tariffs`)
      + optional Ad-hoc berücksichtigt (bis der Nutzer per Button neu einliest).
    - Andernfalls Fallback über `config.cards` (my_cards.json).
    """
    t_name = (tariff.tariff_name or "").strip().lower()
    p_name = (tariff.provider_name or "").strip().lower()
    combined = f"{p_name} {t_name}".strip()
    tags_text = " ".join(tariff.tags).lower()
    allowed_ids = set(only_card_ids) if only_card_ids else None

    if strict_my_tariffs:
        # 1. Ad-hoc / Direktzahlung an der Säule
        if is_adhoc_tariff_name(t_name):
            adhoc_in_list = any(is_adhoc_tariff_name(e.tariff_name) for e in (my_tariffs or []))
            if (config.always_include_adhoc or adhoc_in_list) and (allowed_ids is None or "ad_hoc" in allowed_ids):
                return ("ad_hoc", format_card_label(tariff.provider_name, tariff.tariff_name))
            return None

        # 2. Wenn 'Meine Tarife' bereits eingelesen wurden, gilt exakt dieser gespeicherte Stand
        if my_tariffs:
            matched_list = _match_against_my_tariffs_list(tariff, my_tariffs, config.cards)
            if matched_list is not None:
                cid, clabel = matched_list
                if allowed_ids is not None and cid not in allowed_ids:
                    return None
                return (cid, clabel)
            return None

        # 3. Falls my_tariffs leer ist, direkt aus der Chargeprice-Sektion 'Meine Tarife' lesen
        if is_my_tariffs_section(tariff.section):
            cid, clabel = resolve_card_identity(tariff.provider_name, tariff.tariff_name, config.cards)
            if allowed_ids is not None and cid not in allowed_ids:
                return None
            return (cid, clabel)

        return None

    # --- Fallback: statische Regeln aus my_cards.json ---
    if config.exclude_business_tariffs and ("(business)" in combined or "business" in t_name):
        return None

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

    if config.always_include_adhoc and allowed_ids is None:
        if is_adhoc_tariff_name(t_name):
            return ("ad_hoc", "Ad-hoc / Direktzahlung")

    if config.include_chargeprice_wallet_section and allowed_ids is None:
        if is_my_tariffs_section(tariff.section):
            return resolve_card_identity(tariff.provider_name, tariff.tariff_name, config.cards)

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
