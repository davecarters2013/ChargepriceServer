from __future__ import annotations

import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse

from app.cards import load_cards_config, save_cards_config
from app.config import settings
from app.gpx_parser import parse_gpx_route_and_stops
from app.models import (
    AnalyzeRouteRequest,
    CardsConfig,
    RouteAnalysisResponse,
    RouteSummary,
    StopAnalysisResult,
    VehicleSpec,
)
from app.scraper import browser_worker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("chargeprice.api")

STATIC_DIR = Path(__file__).resolve().parent / "static"


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", value.strip()).strip("-").lower()
    return slug[:50] or "route"


def verify_api_token(x_api_token: Optional[str] = Header(default=None)) -> None:
    if not settings.api_token:
        return
    if x_api_token != settings.api_token:
        raise HTTPException(status_code=401, detail="Ungültiger oder fehlender X-API-Token")


def _build_summary(stops: list[StopAnalysisResult]) -> RouteSummary:
    resolved = sum(1 for s in stops if s.status == "ok")
    with_card = [s for s in stops if s.cheapest_card is not None]

    total_cost = 0.0
    cost_count = 0
    per_stop_overview: list[dict] = []

    # Aggregiere Kosten pro Karten-ID über alle Stopps
    card_coverage: dict[str, dict] = {}

    for s in stops:
        if s.cheapest_card is not None:
            c = s.cheapest_card
            if c.total_price_eur is not None:
                total_cost += c.total_price_eur
                cost_count += 1
            per_stop_overview.append(
                {
                    "stop_index": s.stop_index,
                    "station_name": s.station_name or s.input_name,
                    "operator": s.operator,
                    "card_id": c.matched_card_id,
                    "card_label": c.matched_card_label,
                    "tariff_name": c.tariff_name,
                    "provider_name": c.provider_name,
                    "price_eur_per_kwh": c.price_eur_per_kwh,
                    "total_price_eur": c.total_price_eur,
                }
            )

        seen_ids_at_stop: set[str] = set()
        for m in s.matching_my_cards:
            cid = m.matched_card_id or m.tariff_name
            if cid in seen_ids_at_stop:
                continue
            seen_ids_at_stop.add(cid)
            entry = card_coverage.setdefault(
                cid,
                {
                    "card_id": cid,
                    "card_label": m.matched_card_label or m.tariff_name,
                    "covered_stops": 0,
                    "total_cost_eur": 0.0,
                    "avg_price_eur_per_kwh_sum": 0.0,
                    "kwh_count": 0,
                },
            )
            entry["covered_stops"] += 1
            if m.total_price_eur is not None:
                entry["total_cost_eur"] += m.total_price_eur
            if m.price_eur_per_kwh is not None:
                entry["avg_price_eur_per_kwh_sum"] += m.price_eur_per_kwh
                entry["kwh_count"] += 1

    best_single: Optional[dict] = None
    if card_coverage:
        ranked = sorted(
            card_coverage.values(),
            key=lambda e: (
                -e["covered_stops"],
                e["total_cost_eur"] if e["total_cost_eur"] > 0 else 999999.0,
                (e["avg_price_eur_per_kwh_sum"] / e["kwh_count"]) if e["kwh_count"] else 999999.0,
            ),
        )
        top = ranked[0]
        best_single = {
            "card_id": top["card_id"],
            "card_label": top["card_label"],
            "covered_stops": top["covered_stops"],
            "total_stops": len(stops),
            "combined_total_cost_eur": round(top["total_cost_eur"], 2) if top["total_cost_eur"] > 0 else None,
            "avg_price_eur_per_kwh": (
                round(top["avg_price_eur_per_kwh_sum"] / top["kwh_count"], 3) if top["kwh_count"] else None
            ),
        }

    return RouteSummary(
        total_stops=len(stops),
        resolved_stops=resolved,
        stops_with_matching_card=len(with_card),
        estimated_total_cost_eur=round(total_cost, 2) if cost_count > 0 else None,
        recommended_cards_per_stop=per_stop_overview,
        best_single_card_across_all_stops=best_single,
    )


def _persist_result_json(response: RouteAnalysisResponse) -> Path:
    routes_dir = settings.data_dir / "routes"
    routes_dir.mkdir(parents=True, exist_ok=True)

    out_path = routes_dir / f"{response.route_id}.json"
    json_text = json.dumps(response.model_dump(), indent=2, ensure_ascii=False) + "\n"
    out_path.write_text(json_text, encoding="utf-8")

    latest_path = settings.data_dir / "latest.json"
    latest_path.write_text(json_text, encoding="utf-8")
    return out_path


@asynccontextmanager
async def lifespan(_: FastAPI):
    (settings.data_dir / "routes").mkdir(parents=True, exist_ok=True)
    yield
    await browser_worker.stop()


app = FastAPI(
    title="Chargeprice Route & Ladestopp Server",
    description=(
        "Nimmt eine GPS-Route inkl. Ladestopps entgegen, prüft jeden Stopp auf www.chargeprice.app "
        "gegen deine feste Ladekarten-Liste und speichert die günstigste Karte in einer JSON-Datei."
    ),
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/", response_class=HTMLResponse)
async def index_page() -> HTMLResponse:
    index_file = STATIC_DIR / "index.html"
    return HTMLResponse(index_file.read_text(encoding="utf-8"))


@app.get("/api/health")
async def health() -> dict:
    cards_cfg = load_cards_config(settings.cards_config_path)
    enabled_cards = [c.id for c in cards_cfg.cards if c.enabled]
    return {
        "status": "ok",
        "chargeprice_login_configured": bool(settings.chargeprice_email and settings.chargeprice_password),
        "chargeprice_authenticated": browser_worker.is_authenticated,
        "default_vehicle": {
            "brand": settings.default_vehicle_brand,
            "model": settings.default_vehicle_model,
            "variant": settings.default_vehicle_variant,
        },
        "enabled_cards_count": len(enabled_cards),
        "enabled_card_ids": enabled_cards,
        "data_dir": str(settings.data_dir),
    }


@app.get("/api/cards", response_model=CardsConfig, dependencies=[Depends(verify_api_token)])
async def get_cards() -> CardsConfig:
    return load_cards_config(settings.cards_config_path)


@app.put("/api/cards", response_model=CardsConfig, dependencies=[Depends(verify_api_token)])
async def update_cards(new_config: CardsConfig) -> CardsConfig:
    save_cards_config(settings.cards_config_path, new_config)
    return new_config


@app.post(
    "/api/analyze-route",
    response_model=RouteAnalysisResponse,
    dependencies=[Depends(verify_api_token)],
)
async def analyze_route(req: AnalyzeRouteRequest) -> RouteAnalysisResponse:
    cards_cfg = load_cards_config(settings.cards_config_path)
    vehicle = req.vehicle or VehicleSpec(
        brand=settings.default_vehicle_brand,
        model=settings.default_vehicle_model,
        variant=settings.default_vehicle_variant,
    )

    active_ids = (
        req.only_card_ids
        if req.only_card_ids is not None
        else [c.id for c in cards_cfg.cards if c.enabled]
    )

    stop_results, authenticated = await browser_worker.analyze_stops(
        stops=req.charging_stops,
        vehicle=vehicle,
        cards_config=cards_cfg,
        only_card_ids=req.only_card_ids,
    )

    now = datetime.now(timezone.utc)
    ts_str = now.strftime("%Y%m%d_%H%M%S")
    route_id = f"{ts_str}_{_slugify(req.route_name)}"
    rel_file = f"routes/{route_id}.json"

    resp = RouteAnalysisResponse(
        route_id=route_id,
        route_name=req.route_name,
        created_at=now.isoformat(),
        saved_json_file=str(settings.data_dir / rel_file),
        vehicle=vehicle,
        chargeprice_authenticated=authenticated,
        active_card_ids=active_ids,
        route_points_count=len(req.route_points),
        route_points=req.route_points,
        summary=_build_summary(stop_results),
        stops=stop_results,
    )
    _persist_result_json(resp)
    return resp


@app.post(
    "/api/analyze-gpx",
    response_model=RouteAnalysisResponse,
    dependencies=[Depends(verify_api_token)],
)
async def analyze_gpx(
    file: UploadFile = File(..., description="GPX-Datei mit Route und Ladestopp-Wegpunkten (<wpt>)"),
    start_soc: Optional[int] = Form(default=None),
    target_soc: Optional[int] = Form(default=None),
    min_power_kw: Optional[float] = Form(default=None),
) -> RouteAnalysisResponse:
    raw_bytes = await file.read()
    try:
        route_name, route_points, stops = parse_gpx_route_and_stops(raw_bytes)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Ungültige GPX-Datei: {exc}") from exc

    for s in stops:
        if start_soc is not None and s.start_soc is None:
            s.start_soc = start_soc
        if target_soc is not None and s.target_soc is None:
            s.target_soc = target_soc
        if min_power_kw is not None and s.min_power_kw is None:
            s.min_power_kw = min_power_kw

    req = AnalyzeRouteRequest(
        route_name=route_name,
        route_points=route_points,
        charging_stops=stops,
    )
    return await analyze_route(req)


@app.get("/api/results", dependencies=[Depends(verify_api_token)])
async def list_saved_results() -> dict:
    routes_dir = settings.data_dir / "routes"
    if not routes_dir.exists():
        return {"files": []}
    files = sorted(routes_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    items = []
    for p in files[:50]:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            items.append(
                {
                    "filename": p.name,
                    "route_id": data.get("route_id", p.stem),
                    "route_name": data.get("route_name", ""),
                    "created_at": data.get("created_at", ""),
                    "total_stops": data.get("summary", {}).get("total_stops", 0),
                    "estimated_total_cost_eur": data.get("summary", {}).get("estimated_total_cost_eur"),
                }
            )
        except Exception:
            items.append({"filename": p.name, "route_id": p.stem})
    return {"files": items}


@app.get("/api/results/latest", dependencies=[Depends(verify_api_token)])
async def get_latest_result() -> FileResponse:
    latest_path = settings.data_dir / "latest.json"
    if not latest_path.exists():
        raise HTTPException(status_code=404, detail="Noch keine JSON-Auswertung vorhanden.")
    return FileResponse(latest_path, media_type="application/json", filename="latest.json")


@app.get("/api/results/{filename}", dependencies=[Depends(verify_api_token)])
async def get_result_by_filename(filename: str) -> FileResponse:
    safe_name = Path(filename).name
    target = settings.data_dir / "routes" / safe_name
    if not target.exists() or target.suffix != ".json":
        raise HTTPException(status_code=404, detail="JSON-Datei nicht gefunden.")
    return FileResponse(target, media_type="application/json", filename=safe_name)
