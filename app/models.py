from __future__ import annotations

from typing import Optional
from pydantic import BaseModel, ConfigDict, Field


class GpsPoint(BaseModel):
    lat: float = Field(..., ge=-90.0, le=90.0)
    lon: float = Field(..., ge=-180.0, le=180.0)
    ele: Optional[float] = None
    name: Optional[str] = None


class VehicleSpec(BaseModel):
    brand: str = "Skoda"
    model: str = "Enyaq iV"
    variant: str = "80x 2023"


class ChargingStopInput(BaseModel):
    name: Optional[str] = Field(default=None, description="Optionaler Name des Ladestopps")
    operator: Optional[str] = Field(
        default=None, description="Betreiber der Säule (z. B. EWE Go), um Nachbarsäulen zu unterscheiden"
    )
    lat: float = Field(..., ge=-90.0, le=90.0, description="Breitengrad (WGS84)")
    lon: float = Field(..., ge=-180.0, le=180.0, description="Längengrad (WGS84)")
    poi_id: Optional[str] = Field(
        default=None,
        description="Optionale Chargeprice POI-UUID für direkten Deeplink",
    )
    start_soc: Optional[int] = Field(default=None, ge=5, le=95, description="Start-SoC in %")
    target_soc: Optional[int] = Field(default=None, ge=10, le=100, description="Ziel-SoC in %")
    min_power_kw: Optional[float] = Field(
        default=None, ge=0.0, description="Mindest-Ladeleistung in kW bei der Stationsauswahl"
    )
    preferred_plug: Optional[str] = Field(default=None, description="Bevorzugter Stecker, z. B. CCS oder Type 2")


class AnalyzeRouteRequest(BaseModel):
    route_name: str = Field(default="GPS-Route", description="Bezeichnung der Route")
    vehicle: Optional[VehicleSpec] = Field(default=None, description="Fahrzeugprofil für Chargeprice")
    route_points: list[GpsPoint] = Field(
        default_factory=list,
        description="Optionale GPS-Punkte der Route (z. B. Polylinie / Track)",
    )
    charging_stops: list[ChargingStopInput] = Field(
        ..., min_length=1, description="Liste der Ladestopps entlang der Route"
    )
    only_card_ids: Optional[list[str]] = Field(
        default=None,
        description="Optionaler Filter auf bestimmte Karten-IDs aus my_cards.json (Standard: alle aktivierten Karten)",
    )
    persist_json: bool = Field(
        default=True,
        description="Wenn False (z. B. Einzelstations-Abfrage ohne Route), wird keine JSON-Datei unter routes/ abgelegt",
    )


class LogbookEntry(BaseModel):
    """Fahrt oder Ladung der App. Der Server prüft nur die ID und speichert alle Felder unverändert."""

    model_config = ConfigDict(extra="allow")
    id: str = Field(..., min_length=1)


class LogbookBackupRequest(BaseModel):
    trips: list[LogbookEntry] = Field(default_factory=list)
    charges: list[LogbookEntry] = Field(default_factory=list)
    deleted_trip_ids: list[str] = Field(default_factory=list)
    deleted_charge_ids: list[str] = Field(default_factory=list)


class CardRule(BaseModel):
    id: str
    label: str
    enabled: bool = True
    match_tariff: list[str] = Field(default_factory=list)
    match_provider: list[str] = Field(default_factory=list)
    exclude_keywords: list[str] = Field(default_factory=list)
    max_monthly_fee_eur: Optional[float] = None


class MyTariffEntry(BaseModel):
    id: str
    label: str
    tariff_name: str
    provider_name: str = ""
    customer_only: bool = False


class MyTariffsStatusResponse(BaseModel):
    authenticated: bool = False
    synced_at: Optional[str] = None
    count: int = 0
    tariffs: list[MyTariffEntry] = Field(default_factory=list)


class CardsConfig(BaseModel):
    use_only_chargeprice_my_tariffs: bool = True
    always_include_adhoc: bool = True
    include_chargeprice_wallet_section: bool = True
    exclude_business_tariffs: bool = True
    cards: list[CardRule] = Field(default_factory=list)


class ExtractedTariff(BaseModel):
    tariff_name: str
    provider_name: str
    section: str = ""
    price_eur_per_kwh: Optional[float] = None
    total_price_eur: Optional[float] = None
    raw_price_kwh_text: str = ""
    raw_total_price_text: str = ""
    monthly_fee_eur: Optional[float] = None
    blocking_fee_note: Optional[str] = None
    tags: list[str] = Field(default_factory=list)
    matched_card_id: Optional[str] = None
    matched_card_label: Optional[str] = None


class StopAnalysisResult(BaseModel):
    stop_index: int
    input_name: Optional[str] = None
    input_lat: float
    input_lon: float
    start_soc: int
    target_soc: int
    status: str = "ok"
    error_message: Optional[str] = None

    station_name: Optional[str] = None
    operator: Optional[str] = None
    address: Optional[str] = None
    chargeprice_poi_id: Optional[str] = None
    chargeprice_url: Optional[str] = None
    selected_connector: Optional[str] = None
    available_connectors: list[str] = Field(default_factory=list)
    points_free: Optional[int] = Field(default=None, description="Freie Ladepunkte laut Chargeprice (null = unbekannt)")
    points_total: Optional[int] = None
    points_checked_at: Optional[str] = None
    charge_summary: Optional[str] = None

    cheapest_card: Optional[ExtractedTariff] = None
    matching_my_cards: list[ExtractedTariff] = Field(default_factory=list)
    cheapest_visible_overall: Optional[ExtractedTariff] = None

    visible_tariffs_count: int = 0
    locked_tariffs_count: int = 0
    lowest_locked_price_eur_per_kwh: Optional[float] = None
    notes: list[str] = Field(default_factory=list)


class RouteSummary(BaseModel):
    total_stops: int
    resolved_stops: int
    stops_with_matching_card: int
    estimated_total_cost_eur: Optional[float] = None
    recommended_cards_per_stop: list[dict] = Field(default_factory=list)
    best_single_card_across_all_stops: Optional[dict] = None


class RouteAnalysisResponse(BaseModel):
    route_id: str
    route_name: str
    created_at: str
    saved_json_file: str
    vehicle: VehicleSpec
    chargeprice_authenticated: bool
    card_source: str = "chargeprice_my_tariffs"
    my_tariffs: list[MyTariffEntry] = Field(default_factory=list)
    active_card_ids: list[str]
    route_points_count: int
    route_points: list[GpsPoint] = Field(default_factory=list)
    summary: RouteSummary
    stops: list[StopAnalysisResult]


class JobStatusResponse(BaseModel):
    job_id: str
    status: str = Field(description="queued | running | completed | failed")
    route_name: str
    created_at: str
    updated_at: str
    completed_stops: int = 0
    total_stops: int = 0
    saved_json_file: Optional[str] = None
    error: Optional[str] = None
    result: Optional[RouteAnalysisResponse] = None

