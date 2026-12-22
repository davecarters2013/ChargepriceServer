from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse

from app.cards import load_cards_config, save_cards_config
from app.config import settings
from app.gpx_parser import parse_gpx_route_and_stops
from app.models import (
    AnalyzeRouteRequest,
    CardsConfig,
    JobStatusResponse,
    MyTariffsStatusResponse,
    RouteAnalysisResponse,
    RouteSummary,
    StopAnalysisResult,
    VehicleSpec,
)
from app.scraper import ChargepriceLoginError, browser_worker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("chargeprice.api")

STATIC_DIR = Path(__file__).resolve().parent / "static"

# In-Memory Job-Status für asynchrone App-Aufrufe (Ergebnisse werden zusätzlich als JSON-Datei persistiert)
_jobs: dict[str, JobStatusResponse] = {}
# Eingegangene Anfragen, solange sie noch wartend oder in Arbeit sind (für die Dashboard-Anzeige)
_active_requests: dict[str, AnalyzeRouteRequest] = {}


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", value.strip()).strip("-").lower()
    return slug[:50] or "route"


def verify_api_token(
    x_api_token: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
) -> None:
    if not settings.api_token:
        return
    bearer_token: Optional[str] = None
    if authorization and authorization.lower().startswith("bearer "):
        bearer_token = authorization[7:].strip()

    provided = x_api_token or bearer_token
    if provided != settings.api_token:
        raise HTTPException(
            status_code=401,
            detail="Ungültiger oder fehlender API-Token (Header 'X-API-Token' oder 'Authorization: Bearer <TOKEN>')",
        )


def _build_summary(stops: list[StopAnalysisResult]) -> RouteSummary:
    resolved = sum(1 for s in stops if s.status == "ok")
    with_card = [s for s in stops if s.cheapest_card is not None]

    total_cost = 0.0
    cost_count = 0
    per_stop_overview: list[dict] = []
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


async def _execute_route_analysis(
    req: AnalyzeRouteRequest,
    progress_callback=None,
) -> RouteAnalysisResponse:
    cards_cfg = load_cards_config(settings.cards_config_path)
    vehicle = req.vehicle or VehicleSpec(
        brand=settings.default_vehicle_brand,
        model=settings.default_vehicle_model,
        variant=settings.default_vehicle_variant,
    )

    stop_results, authenticated, my_tariffs = await browser_worker.analyze_stops(
        stops=req.charging_stops,
        vehicle=vehicle,
        cards_config=cards_cfg,
        only_card_ids=req.only_card_ids,
        progress_callback=progress_callback,
    )

    using_my_tariffs = bool(
        cards_cfg.use_only_chargeprice_my_tariffs and (authenticated or len(my_tariffs) > 0)
    )
    if req.only_card_ids is not None:
        active_ids = req.only_card_ids
    elif using_my_tariffs:
        active_ids = [t.id for t in my_tariffs]
        if cards_cfg.always_include_adhoc and "ad_hoc" not in active_ids:
            active_ids.append("ad_hoc")
    else:
        active_ids = [c.id for c in cards_cfg.cards if c.enabled]

    now = datetime.now(timezone.utc)
    ts_str = now.strftime("%Y%m%d_%H%M%S")
    route_id = f"{ts_str}_{_slugify(req.route_name)}"
    rel_file = f"routes/{route_id}.json"

    resp = RouteAnalysisResponse(
        route_id=route_id,
        route_name=req.route_name,
        created_at=now.isoformat(),
        saved_json_file=str(settings.data_dir / rel_file) if req.persist_json else "",
        vehicle=vehicle,
        chargeprice_authenticated=authenticated,
        card_source="chargeprice_my_tariffs" if using_my_tariffs else "my_cards_json",
        my_tariffs=my_tariffs,
        active_card_ids=active_ids,
        route_points_count=len(req.route_points),
        route_points=req.route_points,
        summary=_build_summary(stop_results),
        stops=stop_results,
    )
    if req.persist_json:
        _persist_result_json(resp)
    return resp


async def _run_background_job(job_id: str, req: AnalyzeRouteRequest) -> None:
    job = _jobs[job_id]
    job.status = "running"
    job.updated_at = datetime.now(timezone.utc).isoformat()

    def _on_progress(done: int, total: int) -> None:
        job.completed_stops = done
        job.total_stops = total
        job.updated_at = datetime.now(timezone.utc).isoformat()

    try:
        res = await _execute_route_analysis(req, progress_callback=_on_progress)
        job.status = "completed"
        job.completed_stops = len(req.charging_stops)
        job.saved_json_file = res.saved_json_file
        job.result = res
        job.updated_at = datetime.now(timezone.utc).isoformat()
    except Exception as exc:
        logger.exception("Hintergrund-Job %s fehlgeschlagen:", job_id)
        job.status = "failed"
        job.error = str(exc)
        job.updated_at = datetime.now(timezone.utc).isoformat()
    finally:
        _active_requests.pop(job_id, None)


@asynccontextmanager
async def lifespan(_: FastAPI):
    (settings.data_dir / "routes").mkdir(parents=True, exist_ok=True)
    yield
    await browser_worker.stop()


app = FastAPI(
    title="Chargeprice Route & Ladestopp Server",
    description=(
        "REST-API für externe Apps (z. B. Android / E-Nav): Nimmt eine GPS-Route inkl. Ladestopps "
        "synchron oder asynchron entgegen, liest deine unter 'Meine Tarife' auf www.chargeprice.app "
        "hinterlegten Ladekarten aus und speichert die günstigste Karte je Stopp in einer JSON-Datei."
    ),
    version="1.2.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/", response_class=HTMLResponse)
async def index_page() -> HTMLResponse:
    index_file = STATIC_DIR / "index.html"
    return HTMLResponse(index_file.read_text(encoding="utf-8"))


@app.get("/api/health")
async def health() -> dict:
    cards_cfg = load_cards_config(settings.cards_config_path)
    cached_mt = browser_worker.get_cached_my_tariffs()
    login_configured = bool(settings.chargeprice_email and settings.chargeprice_password)
    using_my_tariffs = bool(
        cards_cfg.use_only_chargeprice_my_tariffs and (cached_mt.count > 0 or login_configured)
    )
    if cards_cfg.use_only_chargeprice_my_tariffs and cached_mt.count > 0:
        enabled_cards = [t.id for t in cached_mt.tariffs]
    else:
        enabled_cards = [c.id for c in cards_cfg.cards if c.enabled]
    return {
        "status": "ok",
        "api_token_required": bool(settings.api_token),
        "chargeprice_login_configured": login_configured,
        "chargeprice_authenticated": browser_worker.is_authenticated or cached_mt.authenticated,
        "card_source": "chargeprice_my_tariffs" if using_my_tariffs else "my_cards_json",
        "my_tariffs_count": cached_mt.count,
        "my_tariffs_synced_at": cached_mt.synced_at,
        "my_tariffs": [t.label for t in cached_mt.tariffs],
        "default_vehicle": {
            "brand": settings.default_vehicle_brand,
            "model": settings.default_vehicle_model,
            "variant": settings.default_vehicle_variant,
        },
        "enabled_cards_count": len(enabled_cards),
        "enabled_card_ids": enabled_cards,
        "data_dir": str(settings.data_dir),
    }


@app.get("/api/my-tariffs", response_model=MyTariffsStatusResponse, dependencies=[Depends(verify_api_token)])
async def get_my_tariffs() -> MyTariffsStatusResponse:
    """Gibt die zuletzt aus Chargeprice ('Meine Tarife') ausgelesenen Karten zurück."""
    return browser_worker.get_cached_my_tariffs()


@app.post("/api/my-tariffs/sync", response_model=MyTariffsStatusResponse, dependencies=[Depends(verify_api_token)])
async def sync_my_tariffs() -> MyTariffsStatusResponse:
    """Loggt sich auf Chargeprice ein und liest live die aktuellen Karten unter 'Meine Tarife' aus."""
    cards_cfg = load_cards_config(settings.cards_config_path)
    try:
        return await browser_worker.sync_my_tariffs(cards_cfg)
    except ChargepriceLoginError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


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
    """Synchroner Endpunkt: wartet bis alle Ladestopps geprüft sind und gibt direkt das JSON zurück."""
    return await _execute_route_analysis(req)


@app.post(
    "/api/jobs",
    response_model=JobStatusResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(verify_api_token)],
)
async def create_route_job(req: AnalyzeRouteRequest) -> JobStatusResponse:
    """
    Asynchroner Endpunkt für externe Apps (verhindert Timeouts bei langen Routen / Mobilfunk):
    Nimmt Route + Ladestopps sofort an, startet die Chargeprice-Abfrage im Hintergrund
    und speichert das Ergebnis automatisch als JSON-Datei.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    job_id = uuid.uuid4().hex[:12]
    job = JobStatusResponse(
        job_id=job_id,
        status="queued",
        route_name=req.route_name,
        created_at=now_iso,
        updated_at=now_iso,
        completed_stops=0,
        total_stops=len(req.charging_stops),
    )
    _jobs[job_id] = job
    _active_requests[job_id] = req
    asyncio.create_task(_run_background_job(job_id, req))
    return job


@app.get("/api/jobs", dependencies=[Depends(verify_api_token)])
async def list_route_jobs() -> dict:
    """Letzte Anfragen (z. B. aus der E-Nav-App) seit Serverstart, neueste zuerst, ohne Ergebnisdaten."""
    recent = list(_jobs.values())[-20:][::-1]
    return {"jobs": [job.model_dump(exclude={"result"}) for job in recent]}


@app.get("/api/jobs/current", dependencies=[Depends(verify_api_token)])
async def get_current_route_request() -> dict:
    """Aktuell abgefragte Route im Original-JSON; job_id und request sind null, wenn nichts läuft."""
    # Der Browser arbeitet Anfragen der Reihe nach ab, die älteste offene ist also die aktuelle.
    # Einzelstations-Abfragen (persist_json=False) sind keine Routen und werden übersprungen.
    for job_id, req in _active_requests.items():
        if req.persist_json:
            return {"job_id": job_id, "request": req.model_dump(exclude_none=True)}
    return {"job_id": None, "request": None}


@app.get(
    "/api/jobs/{job_id}",
    response_model=JobStatusResponse,
    dependencies=[Depends(verify_api_token)],
)
async def get_route_job(job_id: str) -> JobStatusResponse:
    job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job-ID nicht gefunden.")
    return job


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
    return await _execute_route_analysis(req)


@app.post(
    "/api/jobs/gpx",
    response_model=JobStatusResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(verify_api_token)],
)
async def create_gpx_job(
    file: UploadFile = File(..., description="GPX-Datei mit Route und Ladestopp-Wegpunkten (<wpt>)"),
    start_soc: Optional[int] = Form(default=None),
    target_soc: Optional[int] = Form(default=None),
    min_power_kw: Optional[float] = Form(default=None),
) -> JobStatusResponse:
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
    return await create_route_job(req)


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


def _forget_deleted_routes(route_ids: set[str]) -> None:
    """Entfernt gelöschte Routen aus der Anfragenliste und aus latest.json."""
    for job_id, job in list(_jobs.items()):
        if job.saved_json_file and Path(job.saved_json_file).stem in route_ids:
            del _jobs[job_id]

    latest_path = settings.data_dir / "latest.json"
    if not latest_path.exists():
        return
    try:
        latest_id = json.loads(latest_path.read_text(encoding="utf-8")).get("route_id")
    except Exception:
        return
    if latest_id not in route_ids:
        return
    remaining = sorted((settings.data_dir / "routes").glob("*.json"), key=lambda p: p.stat().st_mtime)
    if remaining:
        latest_path.write_bytes(remaining[-1].read_bytes())
    else:
        latest_path.unlink()


@app.delete("/api/results/{filename}", dependencies=[Depends(verify_api_token)])
async def delete_result(filename: str) -> dict:
    """Löscht eine gespeicherte Route endgültig."""
    target = settings.data_dir / "routes" / Path(filename).name
    if target.suffix != ".json" or not target.is_file():
        raise HTTPException(status_code=404, detail="Route nicht gefunden.")
    target.unlink()
    _forget_deleted_routes({target.stem})
    return {"deleted": 1}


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
