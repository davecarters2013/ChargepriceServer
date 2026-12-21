from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Optional

from app.models import ChargingStopInput, GpsPoint

CHARGE_KEYWORDS = (
    "charge",
    "charger",
    "charging",
    "lade",
    "lader",
    "ladestopp",
    "ladesäule",
    "ladepark",
    "hpc",
    "ionity",
    "enbw",
    "aral",
    "tesla",
    "supercharger",
    "fastned",
    "ewe",
    "allego",
    "shell",
    "mer",
    "pfalzwerke",
)


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _child_text(elem: ET.Element, local_name: str) -> Optional[str]:
    for child in elem:
        if _strip_ns(child.tag) == local_name and child.text:
            return child.text.strip()
    return None


def _parse_soc_hint(text: str) -> tuple[Optional[int], Optional[int]]:
    """Extrahiert optionale SoC-Angaben wie '15% -> 80%' oder '15-80%' aus GPX-Kommentaren."""
    m = re.search(r"(\d{1,2})\s*%?\s*(?:->|→|-|bis|to)\s*(\d{2,3})\s*%", text, re.IGNORECASE)
    if not m:
        return None, None
    start_soc = max(5, min(95, int(m.group(1))))
    target_soc = max(10, min(100, int(m.group(2))))
    if start_soc >= target_soc:
        return None, None
    return start_soc, target_soc


def parse_gpx_route_and_stops(gpx_bytes: bytes) -> tuple[str, list[GpsPoint], list[ChargingStopInput]]:
    """
    Liest eine GPX-Datei ein und extrahiert:
    - Routenname (<metadata><name> oder <trk><name> / <rte><name>)
    - Routenpunkte (<trkpt> oder <rtept>)
    - Ladestopps (<wpt>-Wegpunkte; falls sowohl normale als auch Lade-Wegpunkte existieren,
      werden bevorzugt Lade-Wegpunkte genutzt, sonst alle <wpt>; falls keine <wpt> existieren,
      werden benannte <rtept>-Zwischenstopps genutzt).
    """
    root = ET.fromstring(gpx_bytes)
    route_name = "GPX-Route"

    for elem in root.iter():
        tag = _strip_ns(elem.tag)
        if tag in {"metadata", "trk", "rte"}:
            name_val = _child_text(elem, "name")
            if name_val:
                route_name = name_val
                break

    route_points: list[GpsPoint] = []
    rte_waypoints: list[GpsPoint] = []
    all_wpts: list[tuple[ChargingStopInput, str]] = []

    for elem in root.iter():
        tag = _strip_ns(elem.tag)
        if tag in {"trkpt", "rtept", "wpt"}:
            lat_str = elem.attrib.get("lat")
            lon_str = elem.attrib.get("lon")
            if lat_str is None or lon_str is None:
                continue
            lat = float(lat_str)
            lon = float(lon_str)
            ele_text = _child_text(elem, "ele")
            ele = float(ele_text) if ele_text else None
            pt_name = _child_text(elem, "name")
            desc = " ".join(
                filter(
                    None,
                    [
                        pt_name,
                        _child_text(elem, "desc"),
                        _child_text(elem, "cmt"),
                        _child_text(elem, "type"),
                        _child_text(elem, "sym"),
                    ],
                )
            )

            if tag in {"trkpt", "rtept"}:
                gp = GpsPoint(lat=lat, lon=lon, ele=ele, name=pt_name)
                route_points.append(gp)
                if tag == "rtept":
                    rte_waypoints.append(gp)
            elif tag == "wpt":
                start_soc, target_soc = _parse_soc_hint(desc)
                stop = ChargingStopInput(
                    name=pt_name or f"Ladestopp ({lat:.5f}, {lon:.5f})",
                    lat=lat,
                    lon=lon,
                    start_soc=start_soc,
                    target_soc=target_soc,
                )
                all_wpts.append((stop, desc.lower()))

    if all_wpts:
        flagged = [s for s, meta in all_wpts if any(k in meta for k in CHARGE_KEYWORDS)]
        stops = flagged if flagged else [s for s, _ in all_wpts]
    elif len(rte_waypoints) > 2:
        # Zwischenziele einer <rte> (ohne Start & Ziel) als Ladestopps verwenden
        stops = [
            ChargingStopInput(name=p.name or f"Stopp {idx}", lat=p.lat, lon=p.lon)
            for idx, p in enumerate(rte_waypoints[1:-1], start=1)
        ]
    elif rte_waypoints:
        stops = [
            ChargingStopInput(name=p.name or f"Stopp {idx}", lat=p.lat, lon=p.lon)
            for idx, p in enumerate(rte_waypoints, start=1)
        ]
    else:
        raise ValueError(
            "Die GPX-Datei enthält keine Ladestopp-Wegpunkte (<wpt>) und keine Routenwegpunkte (<rtept>)."
        )

    return route_name, route_points, stops
