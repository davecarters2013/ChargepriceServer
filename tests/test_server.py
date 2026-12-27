from pathlib import Path
from fastapi.testclient import TestClient

from app.cards import load_cards_config, match_tariff_to_user_cards
from app.main import app
from app.models import ExtractedTariff

BASE_DIR = Path(__file__).resolve().parent.parent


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


def test_ewe_go_station_lists_ewe_card_only_once():
    """An EWE-Go-Säulen stehen mehrere Zeilen unter dem Anbieter EWE Go – nur eine ist die EWE-Go-Karte."""
    from app.models import MyTariffEntry

    cfg = load_cards_config(BASE_DIR / "config" / "my_cards.json")
    mine = [MyTariffEntry(id="ewe_go", label="EWE Go", tariff_name="EWE Go", provider_name="EWE Go")]

    def match(name, provider="EWE Go"):
        tariff = ExtractedTariff(tariff_name=name, provider_name=provider, price_eur_per_kwh=0.5)
        return match_tariff_to_user_cards(tariff, cfg, my_tariffs=mine, strict_my_tariffs=True)

    assert match("EWE Go")[0] == "ewe_go"
    assert match("Cariqa Platform Price") is None
    assert match("Ad-hoc (Credit card)")[0] == "ad_hoc"
    assert match("Ad-hoc (Kreditkarte)")[0] == "ad_hoc"


def test_parse_occupancy():
    from app.scraper import parse_occupancy

    pills = ["300 kW CCS 1/2 verfügbar", "150 kW CCS 0/4 available", "22 kW Typ 2 3/4 verfügbar"]
    assert parse_occupancy(pills, "CCS", 50) == (1, 6)
    assert parse_occupancy(pills, "CCS", 200) == (1, 2)
    assert parse_occupancy(["60 kW CCS 0/2 available"], "CCS", 60) == (0, 2)
    assert parse_occupancy(["300 kW CCS 2x"], "CCS", 50) == (None, None)


def test_operator_tokens_match_register_and_brand_names():
    from app.cards import operator_tokens

    pairs = [
        ("EWE Go GmbH", "EWE Go"),
        ("EnBW mobility+ AG und Co.KG", "EnBW mobility+"),
        ("BP Europa SE", "Aral Pulse"),
        ("Shell Deutschland GmbH", "Shell Recharge"),
        ("Tank & Rast Entwicklungsgesellschaft mbH", "MBLTY"),
    ]
    for register, brand in pairs:
        assert operator_tokens(register) & operator_tokens(brand), (register, brand)
    assert not operator_tokens("EWE Go GmbH") & operator_tokens("Shell Recharge")
    assert not operator_tokens("EWE Go GmbH") & operator_tokens("EnBW mobility+")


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


def test_wallet_keeps_every_card():
    from app.cards import build_wallet_entries

    cfg = load_cards_config(BASE_DIR / "config" / "my_cards.json")
    wallet = [
        ("ALDI Nord", "Ad-hoc"), ("ALDI Süd", "Ad-hoc"), ("Aral/bp pulse", "Klassik-Tarif"), ("", "Pay As You Go"),
        ("Elli (Volkswagen)", "Elli Base"), ("Elli (Volkswagen)", "Skoda Powerpass Basic"),
        ("EnBW", "EnBW Ladetarif S"), ("EWE Go", "EWE Go"), ("IONITY", "IONITY Direct"), ("JET Strom", "Ad-hoc"),
        ("Ladenetz", "Ad-hoc"), ("Lidl", "Ad-hoc"), ("", "MAINGAU Autostrom (Privat)"),
        ("MBLTY (Tank & Rast)", "mblty"), ("Octopus Electroverse", "Octopus Electroverse"),
        ("Shell Recharge", "Shell Recharge Basic"), ("Tesla", "Non-Tesla Pay As You Go / Ad-hoc"), ("", "InCharge"),
    ]
    entries = build_wallet_entries([{"providerName": p, "tariffName": t} for p, t in wallet], cfg.cards)
    assert len(entries) == 18
    assert len({e.label for e in entries}) == 18
    assert [e.id for e in entries] == [
        "aldi_nord", "aldi_sued", "aral_pulse_klassik", "cariqa", "elli_base", "powerpass_free", "enbw_s", "ewe_go",
        "ionity_go", "jet_strom_app", "ad_hoc", "ad_hoc", "maingau", "mblty", "electroverse", "shell_card",
        "tesla_free", "vattenfall_incharge",
    ]

    def match(provider, tariff):
        price = ExtractedTariff(tariff_name=tariff, provider_name=provider, price_eur_per_kwh=0.5)
        found = match_tariff_to_user_cards(price, cfg, my_tariffs=entries, strict_my_tariffs=True)
        return found[0] if found else None

    # Jede Karte wird in der Preisliste einer Säule wiedergefunden, gleichnamige Tarife anderer Anbieter nicht
    for e in entries:
        assert match(e.provider_name, e.tariff_name) in (e.id, "ad_hoc")
    assert match("Anderer Anbieter", "Pay As You Go") is None
    assert match("Anderer Anbieter", "Klassik-Tarif") is None


def test_logbook_backup_never_loses_entries(tmp_path):
    from app.backup import LogbookBackup

    def entry(entry_id, ts, **more):
        return {"id": entry_id, "timestampEpochMs": ts, **more}

    def save(trips=(), charges=(), gone_trips=(), gone_charges=()):
        return LogbookBackup(tmp_path).save(
            {"trips": list(trips), "charges": list(charges)},
            {"trips": list(gone_trips), "charges": list(gone_charges)},
        )

    assert LogbookBackup(tmp_path).load() == {"saved_at": None, "trips": [], "charges": []}
    result = save([entry("t1", 1), entry("t2", 2)], [entry("c1", 1, totalCostEur=10.0)])
    assert (result["trips"], result["charges"]) == (2, 1)

    # Neu installierte, leere App löscht nichts; geänderte Einträge werden ersetzt, neueste zuerst
    assert save()["trips"] == 2
    save([entry("t3", 3)], [entry("c1", 1, totalCostEur=12.5)])
    data = LogbookBackup(tmp_path).load()
    assert [t["id"] for t in data["trips"]] == ["t3", "t2", "t1"]
    assert data["charges"][0]["totalCostEur"] == 12.5

    # Nur ausdrücklich Gelöschtes verschwindet
    save(gone_trips=["t2"], gone_charges=["unbekannt"])
    assert [t["id"] for t in LogbookBackup(tmp_path).load()["trips"]] == ["t3", "t1"]

    # Beschädigte Datei: Tageskopie wird genutzt, die defekte Datei bleibt zur Ansicht liegen
    (tmp_path / "backup" / "logbook.json").write_text('{"trips": [', encoding="utf-8")
    assert save([entry("t4", 4)])["trips"] == 3
    assert list((tmp_path / "backup").glob("defekt-*.json"))

    # Höchstens 30 Tageskopien
    for day in range(1, 32):
        (tmp_path / "backup" / f"logbook-2020-01-{day:02d}.json").write_text("{}", encoding="utf-8")
    for copy in (tmp_path / "backup").glob("logbook-202[1-9]*.json"):
        copy.unlink()
    save([entry("t5", 5)])
    assert len(list((tmp_path / "backup").glob("logbook-20*.json"))) == 30


def test_backup_api(tmp_path):
    from app.config import settings

    old_token, old_dir = settings.api_token, settings.data_dir
    try:
        settings.api_token, settings.data_dir = "geheim", tmp_path
        client = TestClient(app)
        auth = {"X-API-Token": "geheim"}
        assert client.get("/api/backup").status_code == 401
        body = {"trips": [{"id": "t1", "timestampEpochMs": 1, "originName": "Köln"}], "charges": []}
        assert client.post("/api/backup", json=body, headers=auth).json()["trips"] == 1
        assert client.get("/api/backup", headers=auth).json()["trips"] == body["trips"]
        assert client.get("/api/backup/info", headers=auth).json()["charges"] == 0
        assert client.post("/api/backup", json={"trips": [{"ohne": "id"}]}, headers=auth).status_code == 422
        # Fremde Webseiten kommen nicht an das Fahrtenbuch, das eigene Dashboard schon
        assert client.get("/api/backup", headers={**auth, "Origin": "https://fremd.example"}).status_code == 403
        assert client.get("/api/backup", headers={**auth, "Origin": "http://testserver"}).status_code == 200
    finally:
        settings.api_token, settings.data_dir = old_token, old_dir


if __name__ == "__main__":
    test_card_matching_rules()
    test_strict_my_tariffs_matching()
    test_ewe_go_station_lists_ewe_card_only_once()
    test_operator_tokens_match_register_and_brand_names()
    test_parse_occupancy()
    test_health_and_cards_api()
    test_bearer_auth_and_cors()
    test_wallet_keeps_every_card()
    print("ALL_UNIT_TESTS_PASSED")
