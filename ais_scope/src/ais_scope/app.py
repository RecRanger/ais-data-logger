"""
NiceGUI app for ais_scope.

Serves the processed AIS data as a live, local web app instead of generating
a standalone HTML file. This avoids any dependency on CDN-hosted JS (Leaflet
and its plugins ship with NiceGUI itself) and on the browser being able to
load a sibling data file over `file://`.

Kept intentionally simple:
  - one map, colored dots for vessels (no rotated ship icons, no trails)
  - playback: a time slider + play/pause + a speed dropdown
  - filters: name/MMSI search, category checkboxes, minimum speed
  - region of interest: pan/zoom the map, then flip "limit to map view" --
    no separate draw toolbar to keep track of
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from nicegui import ui

CATEGORY_COLORS = {
    "Cargo": "#5aa9ff", "Tanker": "#ff6b6b", "Passenger": "#ffd166", "Fishing": "#8fd694",
    "Pleasure Craft": "#c792ea", "Sailing": "#c792ea", "Pilot Vessel": "#35e0a1", "Tug": "#f4a261",
    "SAR Vessel": "#35e0a1", "High-Speed Craft": "#00d4ff", "Military": "#e07a5f",
    "Law Enforcement": "#e07a5f", "Port Tender": "#f4a261", "Towing": "#f4a261",
    "Dredging": "#9d8189", "Diving Ops": "#9d8189", "Wing in Ground": "#00d4ff",
    "Other": "#8a9ba8", "Unknown": "#6f8a9c",
}
DEFAULT_COLOR = "#6f8a9c"
STALE_SECONDS = 6 * 3600
DARK_TILES = "https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png"
DARK_ATTRIBUTION = (
    '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors '
    '&copy; <a href="https://carto.com/attributions">CARTO</a>'
)
SPEED_OPTIONS = {
    60: "1 min / sec", 300: "5 min / sec", 1800: "30 min / sec",
    3600: "1 hour / sec", 21600: "6 hours / sec", 86400: "1 day / sec",
}


def fmt_time(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def color_for(category: str) -> str:
    return CATEGORY_COLORS.get(category, DEFAULT_COLOR)


def bisect_last_le(points: list, t: float) -> int:
    """Index of the last point with ts <= t, or -1. `points` sorted by ts ascending."""
    lo, hi, ans = 0, len(points) - 1, -1
    while lo <= hi:
        mid = (lo + hi) // 2
        if points[mid][0] <= t:
            ans = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return ans


def build_index(data: dict):
    """Build the (parameterless, async) page-content function for the given data.

    Kept separate from `register_page` so it can *also* be passed directly as
    NiceGUI's `root` page function in tests (`nicegui.testing.user_simulation`
    expects a bare content function, not something that itself calls
    `@ui.page`).
    """
    ships = list(data["ships"].values())
    aids = data.get("aids", [])
    bases = data.get("bases", [])
    meta = data["meta"]
    bbox = meta["bbox"]
    t_min = meta["time_range"]["min_ts"]
    t_max = meta["time_range"]["max_ts"]
    categories = sorted({s["category"] for s in ships}) or ["Unknown"]

    async def index():
        state = {
            "t": t_min,
            "playing": False,
            "speed": 1800.0,
            "search": "",
            "min_speed": 0.0,
            "cats": {c: True for c in categories},
            "show_infra": False,
            "limit_to_view": False,
            "roi": None,  # (south, west, north, east) or None
        }
        markers: dict[str, object] = {}
        infra_markers: list = []

        ui.add_head_html("<style>.q-page{padding:0!important} .nicegui-content{padding:0!important}</style>")

        with ui.header().classes("items-center bg-slate-900 text-white"):
            ui.icon("radar").classes("text-emerald-400 text-2xl")
            ui.label("AIS Traffic Scope").classes("text-lg font-bold")
            ui.space()
            stats = ui.label("").classes("font-mono text-sm text-slate-300")

        with ui.row().classes("w-full h-[calc(100vh-8rem)] no-wrap gap-0"):
            with ui.column().classes("flex-grow h-full p-0"):
                leaflet_map = ui.leaflet(
                    center=((bbox["min_lat"] + bbox["max_lat"]) / 2, (bbox["min_lon"] + bbox["max_lon"]) / 2),
                    zoom=6,
                ).classes("w-full h-full")
                leaflet_map.clear_layers()
                leaflet_map.tile_layer(
                    url_template=DARK_TILES,
                    options={"attribution": DARK_ATTRIBUTION, "subdomains": "abcd", "maxZoom": 19},
                )

            with ui.column().classes("w-80 h-full overflow-y-auto bg-slate-900 text-white p-4 gap-3"):
                ui.label("SEARCH").classes("text-xs text-slate-400 tracking-wide")
                search_box = ui.input(placeholder="Ship name or MMSI\u2026").classes("w-full")

                ui.label("VESSEL CATEGORY").classes("text-xs text-slate-400 tracking-wide mt-2")
                cat_checks = {}
                for cat in categories:
                    with ui.row().classes("items-center gap-2"):
                        cb = ui.checkbox(cat, value=True)
                        ui.element("div").classes("w-3 h-3 rounded-sm").style(f"background:{color_for(cat)}")
                    cat_checks[cat] = cb

                ui.label("MINIMUM SPEED (kn)").classes("text-xs text-slate-400 tracking-wide mt-2")
                min_speed_slider = ui.slider(min=0, max=30, step=0.5, value=0).props("label-always")

                ui.label("LAYERS & REGION").classes("text-xs text-slate-400 tracking-wide mt-2")
                infra_switch = ui.switch("Aids to navigation & base stations")
                view_switch = ui.switch("Limit to current map view")
                ui.label(
                    "Pan/zoom the map to your area of interest, then enable this."
                ).classes("text-xs text-slate-500 -mt-2")

                ui.space()
                count_label = ui.label("").classes("font-mono text-xs text-slate-400")

        with ui.footer().classes("bg-slate-950 items-center gap-4 py-3"):
            play_btn = ui.button(icon="play_arrow", on_click=lambda: toggle_play())
            clock_label = ui.label(fmt_time(t_min)).classes(
                "font-mono text-emerald-400 bg-black px-3 py-1 rounded border border-slate-700"
            )
            with ui.column().classes("flex-grow gap-0"):
                time_slider = ui.slider(min=t_min, max=max(t_max, t_min + 1), step=60, value=t_min)
                with ui.row().classes("w-full justify-between text-xs text-slate-400 font-mono -mt-2"):
                    ui.label(fmt_time(t_min))
                    ui.label(fmt_time(t_max))
            speed_select = ui.select(SPEED_OPTIONS, value=1800).classes("w-40")

        # ------------------------------------------------------------ helpers --
        def toggle_play():
            state["playing"] = not state["playing"]
            play_btn.props(f"icon={'pause' if state['playing'] else 'play_arrow'}")

        def on_time_change(e):
            state["t"] = float(e.value)
            clock_label.text = fmt_time(state["t"])
            refresh()

        def on_speed_change(e):
            state["speed"] = float(e.value)

        def on_search_change(e):
            state["search"] = (e.value or "").strip().lower()
            refresh()

        def on_min_speed_change(e):
            state["min_speed"] = float(e.value)
            refresh()

        def make_cat_handler(cat):
            def handler(e):
                state["cats"][cat] = bool(e.value)
                refresh()
            return handler

        def on_infra_change(e):
            state["show_infra"] = bool(e.value)
            render_infra()

        async def on_view_change(e):
            state["limit_to_view"] = bool(e.value)
            if state["limit_to_view"]:
                await refresh_roi()
            else:
                state["roi"] = None
            refresh()

        async def refresh_roi():
            if not state["limit_to_view"]:
                return
            try:
                bounds = await leaflet_map.run_map_method("getBounds", timeout=2)
                sw = bounds["_southWest"]
                ne = bounds["_northEast"]
                state["roi"] = (sw["lat"], sw["lng"], ne["lat"], ne["lng"])
            except Exception:
                state["roi"] = None

        async def on_map_moveend(_):
            if state["limit_to_view"]:
                await refresh_roi()
                refresh()

        def render_infra():
            for m in infra_markers:
                leaflet_map.remove_layer(m)
            infra_markers.clear()
            if not state["show_infra"]:
                return
            for a in aids:
                mk = leaflet_map.generic_layer(
                    name="circleMarker",
                    args=[[a["lat"], a["lon"]], {"radius": 4, "color": "#ffd166", "weight": 1,
                                                   "fillColor": "#ffd166", "fillOpacity": 0.8}],
                )
                mk.run_method("bindPopup", a.get("name") or "Aid to Navigation")
                infra_markers.append(mk)
            for b in bases:
                mk = leaflet_map.generic_layer(
                    name="circleMarker",
                    args=[[b["lat"], b["lon"]], {"radius": 5, "color": "#c792ea", "weight": 1,
                                                   "fillColor": "#c792ea", "fillOpacity": 0.5}],
                )
                mk.run_method("bindPopup", b.get("name") or "Base Station")
                infra_markers.append(mk)

        def passes_filters(ship, point) -> bool:
            ts, lat, lon, sog, cog, heading, nav_status = point
            if state["cats"].get(ship["category"], True) is False:
                return False
            if state["search"]:
                hay = f"{ship['name']} {ship['mmsi']}".lower()
                if state["search"] not in hay:
                    return False
            if state["min_speed"] > 0 and (sog is None or sog < state["min_speed"]):
                return False
            if (state["t"] - ts) > STALE_SECONDS:
                return False
            roi = state["roi"]
            if roi is not None:
                south, west, north, east = roi
                if not (south <= lat <= north and west <= lon <= east):
                    return False
            return True

        def refresh():
            visible = 0
            seen_mmsi = set()
            for ship in ships:
                pts = ship["points"]
                if not pts:
                    continue
                idx = bisect_last_le(pts, state["t"])
                if idx < 0:
                    continue
                point = pts[idx]
                mmsi = str(ship["mmsi"])
                if not passes_filters(ship, point):
                    if mmsi in markers:
                        leaflet_map.remove_layer(markers.pop(mmsi))
                    continue
                seen_mmsi.add(mmsi)
                visible += 1
                lat, lon = point[1], point[2]
                if mmsi in markers:
                    markers[mmsi].run_method("setLatLng", [lat, lon])
                else:
                    color = color_for(ship["category"])
                    mk = leaflet_map.generic_layer(
                        name="circleMarker",
                        args=[[lat, lon], {"radius": 5, "color": "#04140f", "weight": 1,
                                             "fillColor": color, "fillOpacity": 0.9}],
                    )
                    mk.run_method("bindPopup", popup_html(ship, point))
                    markers[mmsi] = mk

            for mmsi in list(markers.keys()):
                if mmsi not in seen_mmsi:
                    leaflet_map.remove_layer(markers.pop(mmsi))

            stats.text = f"{len(ships)} vessels total"
            count_label.text = f"{visible} / {len(ships)} vessels shown"

        def popup_html(ship, point) -> str:
            ts, lat, lon, sog, cog, heading, nav_status = point
            lines = [f"<b>{ship['name']}</b><br/>MMSI {ship['mmsi']} &middot; {ship['category']}"]
            if ship.get("destination"):
                lines.append(f"To: {ship['destination']}")
            speed_txt = f"{sog:.1f} kn" if sog is not None else "\u2013"
            course_txt = f"{cog:.0f}\u00b0" if cog is not None else "\u2013"
            lines.append(f"{speed_txt} @ {course_txt}")
            lines.append(f"{lat:.5f}, {lon:.5f}")
            lines.append(fmt_time(ts))
            return "<br/>".join(lines)

        # ------------------------------------------------------------- wiring --
        search_box.on_value_change(on_search_change)
        min_speed_slider.on_value_change(on_min_speed_change)
        for cat, cb in cat_checks.items():
            cb.on_value_change(make_cat_handler(cat))
        infra_switch.on_value_change(on_infra_change)
        view_switch.on_value_change(on_view_change)
        time_slider.on_value_change(on_time_change)
        speed_select.on_value_change(on_speed_change)
        leaflet_map.on("map-moveend", on_map_moveend)
        leaflet_map.on("map-zoomend", on_map_moveend)

        def tick():
            if not state["playing"]:
                return
            state["t"] = min(state["t"] + 0.2 * state["speed"], t_max)
            time_slider.value = state["t"]
            clock_label.text = fmt_time(state["t"])
            refresh()
            if state["t"] >= t_max:
                state["playing"] = False
                play_btn.props("icon=play_arrow")

        ui.timer(0.2, tick)

        await leaflet_map.initialized()
        refresh()

    return index


def register_page(data: dict) -> None:
    """Register `build_index(data)` as the `/` page of the current NiceGUI app."""
    ui.page("/")(build_index(data))


def run_app(data: dict, host: str = "127.0.0.1", port: int = 8080) -> None:
    """Register the page and start the NiceGUI server. Blocks until the server stops."""
    register_page(data)
    ui.run(host=host, port=port, title="AIS Traffic Scope", reload=False, show=True, dark=True)
