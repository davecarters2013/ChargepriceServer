from pathlib import Path
from fastapi.testclient import TestClient

from app.cards import load_cards_config, match_tariff_to_user_cards
from app.gpx_parser import parse_gpx_route_and_stops
from app.main import app
from app.models import ExtractedTariff

BASE_DIR = Path(__file__).resolve().parent.parent


def test_gpx_parser():
    gpx_bytes = (BASE_DIR / "examples" / "sample_route.gpx").read_bytes()
    name, route_pts, stops = parse_gpx_route_and_stops(gpx_bytes)
    assert "Frankfurt" in name
    assert len(route_pts) == 3
    assert len(stops) == 1
    assert abs(stops[0].lat - 50.0526) < 1e-4
    assert stops[0].start_soc == 20
    assert stops[0].target_soc == 80


def test_card_matching_rules():
    cfg = load_cards_config(BASE_DIR / "config" / "my_cards.json")

    # 1. EWE Go Treffer
    t_ewe = ExtractedTariff(
        tariff_name="EWE Go Ladetarif",
        provider_name="EWE Go",
        price_eur_per_kwh=0.52,
        total_price_eur=26.52,
        monthly_fee_eur=0.0,
    )
    m_ewe = match_tariff_to_user_cards(t_ewe, cfg)
    assert m_ewe is not None
    assert m_ewe[0] == "ewe_go"

    # 2. Business-Tarife werden automatisch ausgeschlossen
    t_maingau_biz = ExtractedTariff(
        tariff_name="MAINGAU Autostrom (Business)",
        provider_name="MAINGAU Energie",
        price_eur_per_kwh=0.67,
    )
    assert match_tariff_to_user_cards(t_maingau_biz, cfg) is None

    # 3. Normaler MAINGAU Autostrom ohne Grundgebühr passt
    t_maingau = ExtractedTariff(
        tariff_name="MAINGAU Autostrom",
        provider_name="MAINGAU Energie",
        price_eur_per_kwh=0.59,
        monthly_fee_eur=0.0,
    )
    m_mg = match_tariff_to_user_cards(t_maingau, cfg)
    assert m_mg is not None
    assert m_mg[0] == "maingau"

    # 4. Abo-Tarif mit Monatsgebühr darf NICHT auf 0-€-Karte (enbw_s) matchen, wenn enbw_l deaktiviert ist
    t_enbw_abo = ExtractedTariff(
        tariff_name="EnBW mobility+ Ladetarif S / Spezial",
        provider_name="EnBW",
        price_eur_per_kwh=0.39,
        monthly_fee_eur=11.99,
    )
    assert match_tariff_to_user_cards(t_enbw_abo, cfg) is None

    # 5. Ad-hoc passt immer
    t_adhoc = ExtractedTariff(
        tariff_name="Ad-hoc",
        provider_name="Fraport AG",
        section="WALLET",
        price_eur_per_kwh=0.63,
        total_price_eur=32.13,
    )
    m_adhoc = match_tariff_to_user_cards(t_adhoc, cfg)
    assert m_adhoc is not None
    assert m_adhoc[0] == "ad_hoc"


def test_health_and_cards_api():
    client = TestClient(app)
    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    assert r_health.json()["status"] == "ok"

    r_cards = client.get("/api/cards")
    assert r_cards.status_code == 200
    assert len(r_cards.json()["cards"]) >= 10

    r_mt = client.get("/api/my-tariffs")
    assert r_mt.status_code == 200
    assert "tariffs" in r_mt.json()

    r_ui = client.get("/")
    assert r_ui.status_code == 200
    assert "Meine Tarife" in r_ui.text


def test_strict_my_tariffs_matching():
    from app.cards import format_card_label, resolve_card_identity
    from app.models import MyTariffEntry

    cfg = load_cards_config(BASE_DIR / "config" / "my_cards.json")

    # Keine doppelten Namen wie "EWE Go – EWE Go"
    assert format_card_label("EWE Go", "EWE Go") == "EWE Go"
    assert format_card_label("EnBW", "mobility+ Ladetarif M") == "EnBW – mobility+ Ladetarif M"

    # Ausgelesene 'Meine Tarife' (z. B. nur EWE Go + Stadtwerke Spezial)
    cid_ewe, lbl_ewe = resolve_card_identity("EWE Go", "EWE Go", cfg.cards)
    assert cid_ewe == "ewe_go"
    my_tariffs = [
        MyTariffEntry(id=cid_ewe, label=lbl_ewe, tariff_name="EWE Go", provider_name="EWE Go"),
        MyTariffEntry(
            id="cp_stadtwerke_spezial",
            label="Stadtwerke – Spezial",
            tariff_name="Spezial",
            provider_name="Stadtwerke",
        ),
    ]

    # 1. Karte in Sektion 'Meine Tarife' -> Treffer (auch wenn nicht in my_cards.json aktiviert!)
    t_sw = ExtractedTariff(
        tariff_name="Spezial",
        provider_name="Stadtwerke",
        section="Meine Tarife",
        price_eur_per_kwh=0.45,
        total_price_eur=22.50,
    )
    m_sw = match_tariff_to_user_cards(t_sw, cfg, my_tariffs=my_tariffs, strict_my_tariffs=True)
    assert m_sw == ("cp_stadtwerke_spezial", "Stadtwerke – Spezial")

    # 2. Karte aus 'Weitere Tarife' (z. B. MAINGAU, obwohl in my_cards.json enabled=True) -> WIRD IGNORIERT!
    t_other = ExtractedTariff(
        tariff_name="MAINGAU Autostrom",
        provider_name="MAINGAU Energie",
        section="Weitere Tarife",
        price_eur_per_kwh=0.49,
        total_price_eur=24.50,
    )
    assert match_tariff_to_user_cards(t_other, cfg, my_tariffs=my_tariffs, strict_my_tariffs=True) is None

    # 3. Ad-hoc wird weiterhin mitgeprüft, solange always_include_adhoc=True
    t_adhoc = ExtractedTariff(
        tariff_name="Ad-hoc",
        provider_name="IONITY",
        section="Meine Tarife",
        price_eur_per_kwh=0.69,
    )
    m_adhoc = match_tariff_to_user_cards(t_adhoc, cfg, my_tariffs=my_tariffs, strict_my_tariffs=True)
    assert m_adhoc is not None
    assert m_adhoc[0] == "ad_hoc"


def test_bearer_auth_and_cors():
    from app.config import settings

    old_token = settings.api_token
    try:
        settings.api_token = "geheimer-app-token"
        client = TestClient(app)

        # Ohne Token -> 401
        assert client.get("/api/cards").status_code == 401
        assert client.get("/api/my-tariffs").status_code == 401
        # Mit Authorization: Bearer -> 200
        r_bearer = client.get(
            "/api/cards",
            headers={"Authorization": "Bearer geheimer-app-token", "Origin": "https://app.local"},
        )
        assert r_bearer.status_code == 200
        assert "access-control-allow-origin" in r_bearer.headers
        # Mit X-API-Token -> 200
        assert client.get("/api/cards", headers={"X-API-Token": "geheimer-app-token"}).status_code == 200
    finally:
        settings.api_token = old_token


if __name__ == "__main__":
    test_gpx_parser()
    test_card_matching_rules()
    test_strict_my_tariffs_matching()
    test_health_and_cards_api()
    test_bearer_auth_and_cors()
    print("ALL_UNIT_TESTS_PASSED")
