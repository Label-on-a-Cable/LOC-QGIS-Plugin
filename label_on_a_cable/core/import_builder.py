"""Import builder: API LOC response → QGIS memory layers + mappings.

Parses the response from ``LOCs/all-locs-for-location`` and creates
in-memory vector layers grouped by category, with auto-generated
LayerMapping objects for a seamless round-trip back to push.

Hidden tracking attributes (``_loc_id``, ``_origin_id``, ``_dest_id``,
``_multi_id``, ``_stop_ids``) store server IDs so the export builder
can distinguish updates from new creates.
"""

import json as _json
import os
from typing import Dict, List, Optional, Set, Tuple

from qgis.core import (
    Qgis,
    QgsCoordinateReferenceSystem,
    QgsMessageLog,
    QgsFeature,
    QgsField,
    QgsFields,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
    QgsVectorLayer,
    QgsWkbTypes,
)
try:
    from qgis.PyQt.QtCore import QVariant
    _STRING_TYPE = QVariant.String
except (ImportError, AttributeError):
    from qgis.PyQt.QtCore import QMetaType
    _STRING_TYPE = QMetaType.Type.QString

from ..qt_compat import GEOM_POINT, GEOM_LINE
from ..models.category import Category, CategoryField
from ..models.mapping import STOP_IDENTITY_FIELDS, FieldMapping, LayerMapping
from ..models.route import Route, Stop, StopType
from .route_generator import generate_routes as _snap_generate_routes


WGS84 = QgsCoordinateReferenceSystem("EPSG:4326")
_TAG = "LOC Import"


def _log(msg: str, level=Qgis.MessageLevel.Info) -> None:
    QgsMessageLog.logMessage(msg, _TAG, level)

# Essential fields that always appear on imported layers
_POINT_ESSENTIAL = ["_loc_id", "_origin_id", "_origin_lon", "_origin_lat",
                    "_sloc_json",
                    "Unique Asset Identifier", "Actual Asset Name"]
_LINE_ESSENTIAL = ["_loc_id", "_origin_id", "_dest_id", "_multi_id",
                   "_stop_ids", "_stop_loc_ids", "_free_stops",
                   "_origin_lon", "_origin_lat", "_dest_lon", "_dest_lat",
                   "_dloc_json", "_mloc_json",
                   "Route ID", "Actual Asset Name", "Destination"]

# Known field names excluded from numbered field_N mapping
_SINGLE_KNOWN = {"unique asset identifier", "actual asset name"}
_DUAL_ORIGIN_KNOWN = {"route id", "origin", "unique asset identifier",
                      "actual asset name"}
_DUAL_DEST_KNOWN = {"destination"}


# ------------------------------------------------------------------
# Public API
# ------------------------------------------------------------------

def extract_multi_stop_counts(locs_data: dict) -> Dict[str, int]:
    """Count the multiLoc stops ``reconstruct_routes()`` will produce.

    Every stop with a position becomes a vertex of the pulled line and
    a stop of the reconstructed route — on its structure point, or as a
    server-only stop where LOC holds none there (``_free_stops``).  Stops
    without a position are not on the line and are not counted.

    Returns ``{multiLoc_id: stop_count}``.
    """
    if not isinstance(locs_data, dict):
        return {}

    result: Dict[str, int] = {}
    for mloc in locs_data.get("multiLoc", []):
        multi_id = mloc.get("id", mloc.get("_id", ""))
        if not multi_id:
            continue

        stops = mloc.get("Stops", mloc.get("stops", []))
        count = 0
        for stop_entry in stops:
            sloc = (stop_entry.get("singleLoc")
                    or stop_entry.get("singleLOC")
                    or stop_entry.get("single_loc")
                    or {})
            lon = _float(sloc.get("origin_longitude", 0))
            lat = _float(sloc.get("origin_latitude", 0))
            if lon == 0 and lat == 0:
                continue
            count += 1
        result[multi_id] = count

    return result


def build_layers(
    locs_data: dict,
    categories: List[Category],
) -> Tuple[List[QgsVectorLayer], List[LayerMapping], Set[str]]:
    """Parse API LOC data and build QGIS memory layers.

    Returns:
        (layers, mappings, pulled_ids)
        - layers: list of QgsVectorLayer (memory) ready to add to project
        - mappings: auto-generated LayerMapping for each layer
        - pulled_ids: set of all loc_id values from the server
    """

    cat_lookup: Dict[str, Category] = {c.category_id: c for c in categories}
    field_name_maps = _build_field_name_maps(categories)

    # Accumulators: {(cat_id, geom_type): [features]}
    # geom_type is "point" or "line"
    point_buckets: Dict[str, List[QgsFeature]] = {}
    line_buckets: Dict[str, List[QgsFeature]] = {}

    # Per-bucket field names (beyond essentials) — preserves order
    point_fields: Dict[str, List[str]] = {}
    line_fields: Dict[str, List[str]] = {}

    pulled_ids: Set[str] = set()

    if not isinstance(locs_data, dict):
        locs_data = {}

    _log(f"LOC data keys: {list(locs_data.keys())}")
    _log(f"singleLOCs: {len(locs_data.get('singleLOCs', []))}, "
         f"dualLOCs: {len(locs_data.get('dualLOCs', []))}, "
         f"multiLoc: {len(locs_data.get('multiLoc', []))}")

    # Log first multiLoc entry structure for debugging
    multi_entries = locs_data.get("multiLoc", [])
    if multi_entries:
        first = multi_entries[0]
        _log(f"First multiLoc keys: {list(first.keys())}")
        dl = first.get("dualLoc") or first.get("dualLOC") or {}
        _log(f"First multiLoc dualLoc keys: {list(dl.keys()) if isinstance(dl, dict) else type(dl)}")

    # Where LOC holds a structure.  A route stop anywhere else has no
    # point feature to stand on after the pull (see ``_free_stops``).
    structure_keys: Set[Tuple[float, float]] = set()

    # --- Parse singleLOCs ---
    for sloc in locs_data.get("singleLOCs", []):
        cat_id = sloc.get("category", sloc.get("category_id", ""))
        loc_id = sloc.get("loc_id", "")
        if loc_id:
            pulled_ids.add(loc_id)
        structure_keys.add((round(_float(sloc.get("origin_longitude", 0)), 8),
                            round(_float(sloc.get("origin_latitude", 0)), 8)))

        cat = cat_lookup.get(cat_id)
        cat_name = cat.name if cat else cat_id
        fmap = field_name_maps.get(cat_id, {})

        # Ensure bucket exists
        if cat_id not in point_buckets:
            point_buckets[cat_id] = []
            point_fields[cat_id] = _category_field_names(cat, "point", fmap)

        feat = _build_point_feature(sloc, fmap, point_fields[cat_id])
        point_buckets[cat_id].append(feat)

    # --- Parse dualLOCs (standalone) ---
    for dloc in locs_data.get("dualLOCs", []):
        cat_id = dloc.get("category", dloc.get("category_id", ""))
        loc_id = dloc.get("loc_id", "")
        if loc_id:
            pulled_ids.add(loc_id)

        cat = cat_lookup.get(cat_id)
        fmap = field_name_maps.get(cat_id, {})

        if cat_id not in line_buckets:
            line_buckets[cat_id] = []
            line_fields[cat_id] = _category_field_names(cat, "line", fmap)

        feat = _build_line_feature(dloc, fmap, line_fields[cat_id])
        line_buckets[cat_id].append(feat)

    # --- Parse multiLoc entries ---
    for mloc in locs_data.get("multiLoc", []):
        multi_id = mloc.get("id", mloc.get("_id", ""))

        # The embedded dual LOC may appear under different keys
        dual_loc = (mloc.get("dualLoc")
                    or mloc.get("dualLOC")
                    or mloc.get("dual_loc")
                    or {})

        stops = mloc.get("Stops", mloc.get("stops", []))

        _log(f"multiLoc {multi_id}: keys={list(mloc.keys())}, "
             f"dualLoc keys={list(dual_loc.keys())}, stops={len(stops)}")

        cat_id = dual_loc.get("category", dual_loc.get("category_id", ""))
        loc_id = dual_loc.get("loc_id", "")
        if loc_id:
            pulled_ids.add(loc_id)

        if not cat_id:
            _log(f"multiLoc {multi_id}: no category_id on dualLoc, skipping",
                 Qgis.MessageLevel.Warning)
            continue

        cat = cat_lookup.get(cat_id)
        fmap = field_name_maps.get(cat_id, {})

        if cat_id not in line_buckets:
            line_buckets[cat_id] = []
            line_fields[cat_id] = _category_field_names(cat, "line", fmap)

        # Build polyline through origin → stops → destination
        stop_coords = _sorted_stop_coords(stops)
        stop_ids_str = ",".join(
            s.get("stop_id", "") for s in sorted(
                stops, key=lambda s: s.get("stopNumber", 0)
            )
        )

        _log(f"multiLoc {multi_id}: "
             f"origin=({dual_loc.get('origin_longitude')},{dual_loc.get('origin_latitude')}), "
             f"dest LOCDest={bool(dual_loc.get('LOCDestination'))}, "
             f"stop_coords={len(stop_coords)}")

        feat = _build_line_feature(
            dual_loc, fmap, line_fields[cat_id],
            extra_coords=stop_coords,
            multi_id=multi_id,
            stop_ids=stop_ids_str,
        )
        # Store raw multiLoc JSON (full wrapper incl. Stops + dualLoc)
        feat.setAttribute("_mloc_json", _json.dumps(mloc, default=str))
        line_buckets[cat_id].append(feat)

        # Track stop singleLoc IDs for delete detection on push,
        # but do NOT import them as point features — they are derived
        # data (one per stop per route) that interfere with route
        # generation.  Stops are rediscovered from structures on
        # regeneration and recreated fresh on push.
        #
        # Also build a coord→ID map stored on the line feature so the
        # export builder can reuse original server IDs on round-trip.
        stop_loc_parts: list = []
        free_stop_ids: list = []
        for stop_entry in sorted(
            stops, key=lambda s: s.get("stopNumber", 0)
        ):
            sloc = (stop_entry.get("singleLoc")
                    or stop_entry.get("singleLOC")
                    or stop_entry.get("single_loc")
                    or {})
            sloc_id = sloc.get("loc_id", "")
            sloc_origin = sloc.get("origin_id", "")
            if sloc_id:
                pulled_ids.add(sloc_id)
            s_lon = _float(sloc.get("origin_longitude", 0))
            s_lat = _float(sloc.get("origin_latitude", 0))
            if sloc_id and (s_lon != 0 or s_lat != 0):
                # Store ALL stop IDs including IN/OUT pairs at the
                # same coordinate — the export builder pops them in
                # order so each stop gets its own unique ID.
                # Include exact server coordinates to avoid precision
                # drift through QGIS geometry storage.
                exact_lon = sloc.get("origin_longitude", "")
                exact_lat = sloc.get("origin_latitude", "")
                stop_loc_parts.append(
                    f"{round(s_lon, 8)},{round(s_lat, 8)}"
                    f"={sloc_id},{sloc_origin}"
                    f",{exact_lon},{exact_lat}"
                )
                if (round(s_lon, 8), round(s_lat, 8)) not in structure_keys:
                    free_stop_ids.append(sloc_id)
        if stop_loc_parts:
            feat.setAttribute("_stop_loc_ids", "|".join(stop_loc_parts))
        # Stops LOC holds where it has no structure — added in the LOC app
        # straight onto the cable.  Reconstruction finds stops through
        # their structure points, so without this note they would look
        # like stops whose structure was deleted and drop out of the push.
        if free_stop_ids:
            feat.setAttribute("_free_stops", ",".join(free_stop_ids))

    # --- Create memory layers ---
    layers: List[QgsVectorLayer] = []
    mappings: List[LayerMapping] = []

    for cat_id, features in point_buckets.items():
        cat = cat_lookup.get(cat_id)
        cat_name = cat.name if cat else cat_id
        extra_fields = point_fields.get(cat_id, [])
        all_field_names = list(_POINT_ESSENTIAL) + extra_fields

        layer = _create_memory_layer(
            f"{cat_name} (LOC)", "Point", all_field_names, features
        )
        layers.append(layer)

        mapping = _auto_mapping_point(layer, cat_id, cat_name, all_field_names)
        mappings.append(mapping)

    for cat_id, features in line_buckets.items():
        cat = cat_lookup.get(cat_id)
        cat_name = cat.name if cat else cat_id
        extra_fields = line_fields.get(cat_id, [])
        all_field_names = list(_LINE_ESSENTIAL) + extra_fields

        _log(f"Creating line layer '{cat_name} (LOC)': "
             f"{len(features)} features, {len(all_field_names)} fields")

        layer = _create_memory_layer(
            f"{cat_name} (LOC)", "LineString", all_field_names, features
        )
        _log(f"Line layer '{layer.name()}': provider has "
             f"{layer.dataProvider().featureCount()} features")
        layers.append(layer)

        # Determine stop category if any multiLocs used this cat
        stop_cat_id = ""
        stop_cat_name = ""
        stop_cat: Optional[Category] = None
        for mloc in locs_data.get("multiLoc", []):
            dl = (mloc.get("dualLoc") or mloc.get("dualLOC")
                  or mloc.get("dual_loc") or {})
            if dl.get("category", dl.get("category_id", "")) == cat_id:
                for stop_entry in mloc.get("Stops", mloc.get("stops", [])):
                    sl = (stop_entry.get("singleLoc")
                          or stop_entry.get("singleLOC")
                          or stop_entry.get("single_loc") or {})
                    scid = sl.get("category", sl.get("category_id", ""))
                    if scid:
                        stop_cat_id = scid
                        stop_cat = cat_lookup.get(scid)
                        stop_cat_name = stop_cat.name if stop_cat else scid
                        break
                if stop_cat_id:
                    break

        mapping = _auto_mapping_line(
            layer, cat_id, cat_name, all_field_names,
            stop_cat_id, stop_cat_name, stop_cat,
        )
        mappings.append(mapping)

    return layers, mappings, pulled_ids


def import_summary(locs_data: dict) -> dict:
    """Quick summary of LOC data for the pull dialog."""
    if not isinstance(locs_data, dict):
        return {"single": 0, "dual": 0, "multi": 0, "total": 0}

    singles = locs_data.get("singleLOCs", [])
    duals = locs_data.get("dualLOCs", [])
    multis = locs_data.get("multiLoc", [])

    # Count by category for singles
    single_by_cat: Dict[str, int] = {}
    for s in singles:
        cname = s.get("category_name", "Unknown")
        single_by_cat[cname] = single_by_cat.get(cname, 0) + 1

    dual_by_cat: Dict[str, int] = {}
    for d in duals:
        cname = d.get("category_name", "Unknown")
        dual_by_cat[cname] = dual_by_cat.get(cname, 0) + 1

    total_stop_singles = sum(
        len(m.get("Stops", [])) for m in multis
    )

    total = len(singles) + len(duals) + len(multis) + total_stop_singles

    return {
        "single": len(singles),
        "single_by_cat": single_by_cat,
        "dual": len(duals),
        "dual_by_cat": dual_by_cat,
        "multi": len(multis),
        "stop_singles": total_stop_singles,
        "total": total,
    }


# ------------------------------------------------------------------
# Route reconstruction from pulled layers
# ------------------------------------------------------------------

def reconstruct_routes(
    layer_mappings: List[LayerMapping],
    *,
    skip_snapping: bool = False,
    snap_tolerance: Optional[float] = None,
) -> List[Route]:
    """Reconstruct Route objects from pulled QGIS layers.

    Pulled line features encode the full route geometry:
      vertex 0 = origin, vertex -1 = destination,
      intermediate vertices = stops (for multiLoc lines with ``_multi_id``).

    Point features are matched by coordinate proximity (tight epsilon
    since both sides originate from the same API data).

    Non-pulled line features (no ``_loc_id``) are handled by the
    snapping-based generator so that newly added routes get stops.

    This avoids the snapping-based ``generate_routes()`` which incorrectly
    matches ALL point features to every line in dense areas.
    """
    project = QgsProject.instance()

    line_mappings: List[LayerMapping] = []
    point_mappings: List[LayerMapping] = []

    for lm in layer_mappings:
        if not lm.include_in_routes or not lm.enabled_for_export:
            continue
        layer = project.mapLayer(lm.layer_id)
        if not isinstance(layer, QgsVectorLayer):
            continue
        if layer.geometryType() == GEOM_LINE:
            line_mappings.append(lm)
        elif layer.geometryType() == GEOM_POINT:
            point_mappings.append(lm)

    if not line_mappings:
        return []

    # Build spatial index of all point features.
    # Key: (rounded_lon, rounded_lat) →
    #      list of (layer_id, feat_id, name, cat_id, asset_id)
    # 8 decimal places ≈ 1 mm — avoids collisions between distinct
    # structures that are only millimetres apart in server data.
    pt_index: Dict[
        Tuple[float, float], List[Tuple[str, int, str, str, str]]
    ] = {}
    # Pulled structures that have been moved in QGIS, by the position
    # LOC still has them at (``_origin_lon`` / ``_origin_lat``).  The
    # line's vertex is still there, so this is how a moved stop keeps
    # its place on the route instead of vanishing from it.
    moved_index: Dict[
        Tuple[float, float], List[Tuple[str, int, str, str, str]]
    ] = {}

    for pm in point_mappings:
        layer = project.mapLayer(pm.layer_id)
        if not isinstance(layer, QgsVectorLayer):
            continue
        name_field = (
            pm.qgis_field_for("Actual Asset Name")
            or pm.qgis_field_for("Unique Asset Identifier")
            or pm.first_mapped_qgis_field()
        )
        uid_field = pm.qgis_field_for("Unique Asset Identifier")
        pulled_layer = {"_loc_id", "_origin_lon", "_origin_lat"} <= set(layer.fields().names())
        for feat in layer.getFeatures():
            geom = feat.geometry()
            if geom.isEmpty() or geom.isNull():
                continue
            pt = geom.asPoint()
            key = (round(pt.x(), 8), round(pt.y(), 8))
            name = _safe_feat_attr(feat, name_field)
            asset_id = _safe_feat_attr(feat, uid_field)
            entry = (layer.id(), feat.id(), name, pm.category_id, asset_id)
            pt_index.setdefault(key, []).append(entry)
            if pulled_layer and _safe_feat_attr(feat, "_loc_id"):
                try:
                    stored = (round(float(_safe_feat_attr(feat, "_origin_lon")), 8),
                              round(float(_safe_feat_attr(feat, "_origin_lat")), 8))
                except (TypeError, ValueError):
                    continue
                if stored != key:
                    moved_index.setdefault(stored, []).append(entry)

    def find_point(key, **kw):
        return (_find_point(pt_index, key, **kw)
                or _find_point(moved_index, key, **kw))

    _log(f"reconstruct_routes: {len(line_mappings)} line layer(s), "
         f"{len(point_mappings)} point layer(s), "
         f"{len(pt_index)} unique point locations, "
         f"{sum(len(v) for v in moved_index.values())} moved")

    routes: List[Route] = []
    # (line layer id, feature id) → (line CRS, rounded vertex coordinates)
    occupied: Dict[Tuple[str, int], tuple] = {}

    for lm in line_mappings:
        layer = project.mapLayer(lm.layer_id)
        if not isinstance(layer, QgsVectorLayer):
            continue

        stop_cat_id = lm.stop_category_id
        name_field = (
            lm.qgis_field_for("Route ID")
            or lm.first_mapped_qgis_field()
        )

        for feat in layer.getFeatures():
            geom = feat.geometry()
            if geom.isEmpty() or geom.isNull():
                continue

            if geom.isMultipart():
                parts = geom.asMultiPolyline()
                if not parts:
                    continue
                vertices: list = []
                for part in parts:
                    vertices.extend(part)
            else:
                vertices = geom.asPolyline()

            if len(vertices) < 2:
                continue

            line_name = _safe_feat_attr(feat, name_field)
            multi_id = _safe_feat_attr(feat, "_multi_id")
            loc_id = _safe_feat_attr(feat, "_loc_id")

            # Non-pulled feature — skip reconstruction, the snapping
            # pass below will handle it.
            if not loc_id:
                _log(f"Skipping non-pulled feature '{line_name}' "
                     f"for snapping pass")
                continue

            # Read origin/dest names from line feature attributes
            origin_name = _safe_feat_attr(feat, "Actual Asset Name")
            dest_name = _safe_feat_attr(feat, "Destination")

            stops: List[Stop] = []

            # Server stop identities, aligned with the intermediate
            # vertices.  Where two structures share a coordinate (an
            # enclosure inside a handhole, say) they tell us which of the
            # co-located point features each stop really is.
            raw_stops = _raw_stop_info(feat, len(vertices) - 2) if multi_id else []
            # A reshaped line (a structure drawn back onto it, say) no longer
            # lines up with the server stops by position.  The stops standing
            # at each coordinate still tell co-located structures apart; without
            # them every vertex of the run took the first structure there (an
            # enclosure's IN, "_2", OUT), and a handhole on the user's own layer
            # then joined the route a second time.
            raw_at: Dict[Tuple[float, float], List[dict]] = {}
            if multi_id and not raw_stops:
                for info in _raw_stop_info(feat, None):
                    raw_at.setdefault(info["key"], []).append(info)
            free_ids = {i for i in _safe_feat_attr(feat, "_free_stops").split(",") if i}
            free_at: Dict[Tuple[float, float], List[dict]] = {}
            free_used: Set[str] = set()
            if free_ids:
                for info in _raw_stop_info(feat, None):
                    if info["loc_id"] in free_ids:
                        free_at.setdefault(info["key"], []).append(info)

            # --- Origin = first vertex ---
            o_key = (round(vertices[0].x(), 8), round(vertices[0].y(), 8))
            o_match = find_point(o_key, exclude_cat=stop_cat_id,
                                 want_name=origin_name)
            if o_match:
                stops.append(Stop(
                    original_name=o_match[2] or origin_name,
                    structure_name=o_match[2] or origin_name,
                    stop_type=StopType.ORIGIN,
                    stop_number=0,
                    point_layer_id=o_match[0],
                    point_feature_id=o_match[1],
                ))
            else:
                stops.append(Stop(
                    original_name=origin_name,
                    structure_name=origin_name,
                    stop_type=StopType.ORIGIN,
                    stop_number=0,
                ))

            # --- Intermediate vertices → stops (multiLoc lines only) ---
            # Consecutive duplicate vertices at the same coordinate
            # indicate an ingress/egress pair on the server.  We
            # detect this pattern and recreate the IN/OUT stops so the
            # user's data isn't silently changed to passthrough.
            if multi_id and len(vertices) > 2:
                stop_num = 0
                v_idx = 1
                end_idx = len(vertices) - 1
                while v_idx < end_idx:
                    v = vertices[v_idx]
                    key = (round(v.x(), 8), round(v.y(), 8))

                    # Count consecutive vertices at the same coord
                    run = 1
                    while (v_idx + run < end_idx
                           and (round(vertices[v_idx + run].x(), 8),
                                round(vertices[v_idx + run].y(), 8)) == key):
                        run += 1

                    # One match per vertex in the run: co-located
                    # structures are told apart by the server stop names.
                    if raw_stops:
                        infos = [raw_stops[v_idx - 1 + j]
                                 if v_idx - 1 + j < len(raw_stops) else None
                                 for j in range(run)]
                    else:
                        here_now = raw_at.get(key, [])
                        infos = [here_now.pop(0) if here_now else None
                                 for _ in range(run)]
                    matches = [
                        find_point(key, prefer_cat=stop_cat_id,
                                   want_in=(info or {}).get("uid", ""),
                                   want_label=(info or {}).get("name", ""))
                        for info in infos
                    ]
                    if not matches[0]:
                        # No structure here.  A stop LOC never had a
                        # structure for stays on the route as it is; any
                        # other is a stop whose structure was deleted.
                        # A reshaped line no longer lines up with the
                        # server stops by position in the list, so fall
                        # back to the stop's own coordinate.
                        here = [i for i in infos
                                if i and i.get("loc_id") in free_ids]
                        if not here and free_ids:
                            here = free_at.get(key, [])[:run]
                        for info in here:
                            if info["loc_id"] in free_used:
                                continue
                            free_used.add(info["loc_id"])
                            stop_num += 1
                            label = info.get("name") or info.get("uid") or ""
                            stops.append(Stop(
                                original_name=label,
                                structure_name=label,
                                stop_type=_stop_type_from_name(
                                    label, StopType.PASSTHROUGH),
                                stop_number=stop_num,
                                server_loc_id=info["loc_id"],
                            ))
                        v_idx += run
                        continue

                    # Consecutive vertices on the same structure form one
                    # group (one stop number): 1 → passthrough;
                    # 2+ → IN, (_2 …), OUT.  Server can store N stops at
                    # one location (e.g. an IN/OUT pair for an enclosure
                    # PLUS a handhole), so the export builder can match
                    # them 1-to-1 with the raw JSON entries.
                    groups: list = []
                    for m, info in zip(matches, infos):
                        m = m or matches[0]
                        if groups and groups[-1][0][:2] == m[:2]:
                            groups[-1][1].append(info)
                        else:
                            groups.append([m, [info]])

                    for s_match, group_infos in groups:
                        s_name = s_match[2]
                        common = dict(
                            structure_name=s_name,
                            point_layer_id=s_match[0],
                            point_feature_id=s_match[1],
                        )
                        stop_num += 1
                        prefix = f"{line_name}_{s_name}" if line_name else s_name
                        count = len(group_infos)
                        for vi, info in enumerate(group_infos):
                            if count == 1:
                                stype, suffix = StopType.PASSTHROUGH, ""
                            elif vi == 0:
                                stype, suffix = StopType.INGRESS, "_IN"
                            elif vi == count - 1:
                                stype, suffix = StopType.EGRESS, "_OUT"
                            else:
                                stype, suffix = StopType.PASSTHROUGH, f"_{vi + 1}"
                            label = f"{prefix}{suffix}"
                            # The server's own stop name and IN/OUT role win:
                            # an unedited pull → push must not rename stops.
                            server_name = (info or {}).get("name", "")
                            if server_name:
                                label = server_name
                                stype = _stop_type_from_name(server_name, stype)
                            stops.append(Stop(
                                original_name=label,
                                stop_type=stype,
                                stop_number=stop_num,
                                **common,
                            ))

                    v_idx += run

            # --- Destination = last vertex ---
            d_key = (round(vertices[-1].x(), 8),
                     round(vertices[-1].y(), 8))
            d_match = find_point(d_key, exclude_cat=stop_cat_id,
                                 want_name=dest_name)
            if d_match:
                stops.append(Stop(
                    original_name=d_match[2] or dest_name,
                    structure_name=d_match[2] or dest_name,
                    stop_type=StopType.DESTINATION,
                    stop_number=0,
                    point_layer_id=d_match[0],
                    point_feature_id=d_match[1],
                ))
            else:
                stops.append(Stop(
                    original_name=dest_name,
                    structure_name=dest_name,
                    stop_type=StopType.DESTINATION,
                    stop_number=0,
                ))

            route = Route(
                line_name=line_name,
                origin=stops[0].structure_name,
                destination=stops[-1].structure_name,
                stops=stops,
                line_layer_id=layer.id(),
                line_feature_id=feat.id(),
                category_name=lm.category_name,
            )
            routes.append(route)
            # Every position LOC already has a stop or end for on this
            # route — the snapping pass must not add structures there.
            occupied[(layer.id(), feat.id())] = (
                layer.crs(),
                {(round(v.x(), 8), round(v.y(), 8)) for v in vertices},
            )

            _log(f"Reconstructed route '{line_name}': "
                 f"{len(stops)} total stops "
                 f"({route.active_stop_count} intermediate)")

    _log(f"reconstruct_routes: {len(routes)} route(s) reconstructed")

    # --- Snapping pass: discover new/moved stops and new routes ---
    # Skipped on initial pull (all features are fresh from server).
    if skip_snapping:
        return routes

    # Run the snapping generator on ALL mappings, then:
    #  - Non-pulled features (no reconstruction result): use snap route as-is
    #  - Pulled features: merge snap-discovered stops into the
    #    reconstructed route (adds newly placed points, respects deleted
    #    points — reconstruction already omits them from pt_index).
    if snap_tolerance is not None:
        snap_routes = _snap_generate_routes(
            layer_mappings, snap_tolerance=snap_tolerance,
        )
    else:
        snap_routes = _snap_generate_routes(layer_mappings)
    snap_by_key: Dict[Tuple[str, int], Route] = {}
    for r in snap_routes:
        snap_by_key[(r.line_layer_id, r.line_feature_id)] = r

    merged_routes: List[Route] = []
    reconstructed_keys: set = set()
    from .field_merge import field_capture_ids
    captures = field_capture_ids(project)

    for route in routes:
        key = (route.line_layer_id, route.line_feature_id)
        reconstructed_keys.add(key)
        snap_route = snap_by_key.get(key)
        if snap_route:
            line_crs, taken = occupied.get(key, (None, set()))
            on_route = {(s.point_layer_id, s.point_feature_id)
                        for s in route.stops if s.point_feature_id >= 0}
            # A pulled structure that is not on the route is not a new
            # stop while it still sits where LOC has it — LOC already
            # decided it is not a stop here, even within the snap
            # tolerance (a drop's home enclosure next to the feeder
            # line) — nor when it shares a coordinate with one of the
            # route's stops or ends (a handhole under an enclosure).  A
            # structure drawn in QGIS is the user's edit wherever it is,
            # even dropped exactly onto an existing stop.  Stops already
            # on the route stay: they anchor where new stops go.
            # A field capture placed by Pull now is the exception: LOC
            # had not put it on any route yet, so it joins like a
            # structure drawn in QGIS (unless it sits on a stop or end).
            snap_route.stops = [
                s for s in snap_route.stops
                if s.is_endpoint
                or (s.point_layer_id, s.point_feature_id) in on_route
                or not (_is_pulled_point(project, s)
                        and (_point_key(project, s, line_crs) in taken
                             or (_is_unmoved_pulled_point(project, s)
                                 and not _is_field_capture(project, s, captures))))
            ]
            merged = _merge_stops(route, snap_route)
            if merged:
                _log(f"Merged {merged} snap stop(s) into '{route.line_name}'")
        merged_routes.append(route)

    # Add purely new routes (non-pulled features)
    snap_added = 0
    for key, r in snap_by_key.items():
        if key not in reconstructed_keys:
            merged_routes.append(r)
            snap_added += 1
            _log(f"Snap-generated route '{r.line_name}': "
                 f"{len(r.stops)} total stops "
                 f"({r.active_stop_count} intermediate)")

    if snap_added:
        _log(f"reconstruct_routes: added {snap_added} new route(s) "
             f"via snapping")

    return merged_routes


def _point_key(project, stop: Stop, crs) -> Optional[Tuple[float, float]]:
    """Rounded coordinate of a stop's point feature, in *crs*."""
    layer = project.mapLayer(stop.point_layer_id)
    if not isinstance(layer, QgsVectorLayer):
        return None
    feat = layer.getFeature(stop.point_feature_id)
    if not feat.isValid() or feat.geometry().isEmpty():
        return None
    geom = QgsGeometry(feat.geometry())
    if crs is not None and layer.crs() != crs:
        from qgis.core import QgsCoordinateTransform
        geom.transform(QgsCoordinateTransform(layer.crs(), crs, project))
    pt = geom.asPoint()
    return (round(pt.x(), 8), round(pt.y(), 8))


_UNMOVED_TOLERANCE_DEG = 1e-7       # ≈ 1 cm; same scale as export's stored coords


def _pulled_point_feature(project, stop: Stop):
    """The stop's point feature when it came from a pull (has a
    ``_loc_id`` and the server position), else None."""
    layer = project.mapLayer(stop.point_layer_id)
    if not isinstance(layer, QgsVectorLayer):
        return None
    names = layer.fields().names()
    if not {"_loc_id", "_origin_lon", "_origin_lat"} <= set(names):
        return None
    feat = layer.getFeature(stop.point_feature_id)
    if not feat.isValid() or feat.geometry().isEmpty():
        return None
    if not _safe_feat_attr(feat, "_loc_id"):
        return None
    return feat


def _is_field_capture(project, stop: Stop, captures) -> bool:
    """The stop's structure was added by Pull now (see field_merge)."""
    if not captures:
        return False
    feat = _pulled_point_feature(project, stop)
    return feat is not None and str(_safe_feat_attr(feat, "_loc_id")) in captures


def _is_pulled_point(project, stop: Stop) -> bool:
    return _pulled_point_feature(project, stop) is not None


def _is_unmoved_pulled_point(project, stop: Stop) -> bool:
    """True when the stop's structure came from a pull and has not moved.

    Pulled point features carry ``_loc_id`` and the server position in
    ``_origin_lon`` / ``_origin_lat`` (WGS 84).  New structures have no
    ``_loc_id``; moved ones no longer match their stored position.
    """
    feat = _pulled_point_feature(project, stop)
    if feat is None:
        return False
    layer = project.mapLayer(stop.point_layer_id)
    try:
        lon = float(_safe_feat_attr(feat, "_origin_lon"))
        lat = float(_safe_feat_attr(feat, "_origin_lat"))
    except (TypeError, ValueError):
        return False
    geom = QgsGeometry(feat.geometry())
    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    if layer.crs() != wgs84:
        from qgis.core import QgsCoordinateTransform
        geom.transform(QgsCoordinateTransform(layer.crs(), wgs84, project))
    pt = geom.asPoint()
    return (abs(pt.x() - lon) <= _UNMOVED_TOLERANCE_DEG
            and abs(pt.y() - lat) <= _UNMOVED_TOLERANCE_DEG)


def _merge_stops(recon_route: Route, snap_route: Route) -> int:
    """Merge snap-discovered intermediate stops into a reconstructed route.

    Adds any intermediate stops from *snap_route* that aren't already
    present in *recon_route* (matched by point layer + feature id).

    *snap_route* lists its stops in order along the line, so each new
    stop is inserted right after the last reconstructed stop that
    precedes it there (after the origin if none does).  Intermediate
    stops are then renumbered so the sequence follows the line; stops
    sharing a structure (IN/OUT pairs) keep one shared number.

    Returns the number of stops added.
    """
    def key(s):
        return (s.point_layer_id, s.point_feature_id)

    # Only the stops the route had before this merge anchor insertions.
    # A new structure can appear twice in the snap route (its IN and OUT
    # stops); both are new, so neither must be mistaken for an anchor.
    existing = {key(s) for s in recon_route.stops if s.point_feature_id >= 0}

    def last_index_of(k):
        idx = -1
        for i, s in enumerate(recon_route.stops):
            if key(s) == k:
                idx = i
        return idx

    def first_insert_index():
        stops = recon_route.stops
        if stops and stops[0].stop_type == StopType.ORIGIN:
            return 1
        return 0

    anchor = None   # index in recon_route.stops to insert after
    added = 0
    for s in snap_route.stops:
        if s.point_feature_id < 0:
            continue
        if key(s) in existing:
            idx = last_index_of(key(s))
            # Never move backwards: co-located structures can appear in
            # either order in the snap route (e.g. one is our origin).
            if (recon_route.stops[idx].stop_type != StopType.DESTINATION
                    and (anchor is None or idx > anchor)):
                anchor = idx
            continue
        if s.is_endpoint:
            continue
        pos = (anchor + 1) if anchor is not None else first_insert_index()
        # Never insert past the destination
        for i, r in enumerate(recon_route.stops):
            if r.stop_type == StopType.DESTINATION and pos > i:
                pos = i
        recon_route.stops.insert(pos, s)
        anchor = pos
        added += 1

    if added:
        _renumber_intermediates(recon_route)
    return added


def _renumber_intermediates(route: Route) -> None:
    """Number intermediate stops 1..N along the route; consecutive stops
    on the same structure (IN/OUT pairs) share a number."""
    num = 0
    prev = None
    for s in route.stops:
        if s.is_endpoint:
            prev = None
            continue
        same_structure = (
            prev is not None and s.point_feature_id >= 0
            and (s.point_layer_id, s.point_feature_id)
            == (prev.point_layer_id, prev.point_feature_id)
        )
        if not same_structure:
            num += 1
        s.stop_number = num
        prev = s


def _find_point(
    pt_index: Dict[Tuple[float, float], List[Tuple[str, int, str, str]]],
    key: Tuple[float, float],
    prefer_cat: str = "",
    exclude_cat: str = "",
    want_name: str = "",
    want_in: str = "",
    want_label: str = "",
) -> Optional[Tuple[str, int, str]]:
    """Find a point feature at the given coordinate key.

    Returns ``(layer_id, feature_id, name)`` or *None*.

    *prefer_cat*: if set, prefer matches from this category.
    *exclude_cat*: if set, exclude matches from this category (with
    fallback to any match if all were excluded).
    *want_name* / *want_in* / *want_label*: when several structures share
    the coordinate, pick the one named exactly *want_name*; else the one
    whose asset id (or, failing that, name) appears in *want_in* — a
    server stop identity such as ``"OM_DUCT_11_OM_VAULT_38"``; else the
    one whose name appears in *want_label* (the server stop's name).
    The longest such id or name wins.
    """
    candidates = pt_index.get(key)
    if not candidates:
        return None

    if exclude_cat:
        filtered = [c for c in candidates if c[3] != exclude_cat]
    else:
        filtered = list(candidates)

    if not filtered:
        filtered = list(candidates)  # fallback

    def pick(c):
        return (c[0], c[1], c[2])

    def asset_id(c):
        return c[4] if len(c) > 4 else ""

    def longest(cands, attr):
        cands = sorted(cands, key=lambda c: len(attr(c)), reverse=True)
        return pick(cands[0]) if cands else None

    if want_name:
        named = [c for c in filtered if c[2] == want_name]
        if named:
            return pick(named[0])
    if want_in:
        # Server stop ids embed the structure's own asset id
        # ("OM_DUCT_11_OM_VAULT_38") or, in older data, its name.
        found = (longest([c for c in filtered if asset_id(c) and asset_id(c) in want_in],
                         asset_id)
                 or longest([c for c in filtered if c[2] and c[2] in want_in],
                            lambda c: c[2]))
        if found:
            return found
    if want_label:
        found = longest([c for c in filtered if c[2] and c[2] in want_label],
                        lambda c: c[2])
        if found:
            return found

    if prefer_cat:
        preferred = [c for c in filtered if c[3] == prefer_cat]
        if preferred:
            return pick(preferred[0])

    return pick(filtered[0])


def _stop_type_from_name(name: str, default: StopType) -> StopType:
    if name.endswith("_IN"):
        return StopType.INGRESS
    if name.endswith("_OUT"):
        return StopType.EGRESS
    if default in (StopType.INGRESS, StopType.EGRESS):
        return StopType.PASSTHROUGH
    return default


def _raw_stop_info(feat: QgsFeature, n_vertices: Optional[int]) -> List[dict]:
    """Server stop identities (``uid``, ``name``) in polyline-vertex order.

    Mirrors ``_sorted_stop_coords`` (sorted by stopNumber, stops without
    coordinates skipped) so entry *i* belongs to intermediate vertex *i*.
    ``uid`` (unique_asset_id) says which structure a stop is; ``name``
    (actual_asset_name) is the label LOC shows.  Returns ``[]`` when the
    raw JSON is missing or does not line up.
    """
    raw = _safe_feat_attr(feat, "_mloc_json")
    if not raw:
        return []
    try:
        mloc = _json.loads(raw)
    except ValueError:
        return []
    if not isinstance(mloc, dict):
        return []
    uids = []
    for stop in sorted(mloc.get("Stops", mloc.get("stops", [])),
                       key=lambda s: s.get("stopNumber", 0)):
        sloc = (stop.get("singleLoc") or stop.get("singleLOC")
                or stop.get("single_loc") or {})
        lon = _float(sloc.get("origin_longitude", 0))
        lat = _float(sloc.get("origin_latitude", 0))
        if lon or lat:
            uids.append({"uid": str(sloc.get("unique_asset_id") or ""),
                         "name": str(sloc.get("actual_asset_name") or ""),
                         "loc_id": str(sloc.get("loc_id") or ""),
                         "key": (round(lon, 8), round(lat, 8))})
    # n_vertices None: the caller matches by coordinate, not position
    return uids if n_vertices is None or len(uids) == n_vertices else []


def _safe_feat_attr(feat: QgsFeature, field_name: str) -> str:
    """Read a feature attribute safely, returning '' for missing/NULL."""
    if not field_name:
        return ""
    try:
        val = feat[field_name]
    except Exception:
        return ""
    if val is None:
        return ""
    s = str(val)
    if s in ("NULL", "None"):
        return ""
    return s


# ------------------------------------------------------------------
# Field name maps: field_N → real name
# ------------------------------------------------------------------

def _build_field_name_maps(
    categories: List[Category],
) -> Dict[str, Dict[str, str]]:
    """Build {cat_id: {field_1: "RealName", field_2: ...}} for each category.

    The server stores values under field_1, field_2, etc. — we reverse-map
    these to human-readable names using the category's field list.
    """
    result: Dict[str, Dict[str, str]] = {}
    for cat in categories:
        fmap: Dict[str, str] = {}

        # Origin/main fields
        n = 0
        for cf in cat.fields:
            if cf.name.lower() in _SINGLE_KNOWN | _DUAL_ORIGIN_KNOWN:
                continue
            n += 1
            fmap[f"field_{n}"] = cf.name

        # Destination fields (dual categories)
        dn = 0
        for cf in cat.destination_fields:
            if cf.name.lower() in _DUAL_DEST_KNOWN:
                continue
            dn += 1
            fmap[f"destination_field_{dn}"] = cf.name

        result[cat.category_id] = fmap
    return result


def _category_field_names(
    cat: Optional[Category],
    geom_type: str,
    fmap: Dict[str, str],
) -> List[str]:
    """Return the extra field names (beyond essentials) for a category."""
    # Exclude names already in the essential list to avoid duplicates
    essential = set(
        _LINE_ESSENTIAL if geom_type == "line" else _POINT_ESSENTIAL
    )

    names: List[str] = []
    seen: set = set()

    # Add fields from the reverse map
    for key in sorted(fmap.keys()):
        name = fmap[key]
        if name not in seen and name not in essential:
            names.append(name)
            seen.add(name)

    return names


# ------------------------------------------------------------------
# Feature builders
# ------------------------------------------------------------------

def _build_point_feature(
    sloc: dict,
    fmap: Dict[str, str],
    extra_field_names: List[str],
) -> QgsFeature:
    """Build a QgsFeature (Point) from a singleLOC API object."""
    all_fields = list(_POINT_ESSENTIAL) + extra_field_names
    fields = _make_qgs_fields(all_fields)
    feat = QgsFeature(fields)

    # Geometry
    lon = _float(sloc.get("origin_longitude", 0))
    lat = _float(sloc.get("origin_latitude", 0))
    feat.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(lon, lat)))

    # Essential tracking attributes
    feat.setAttribute("_loc_id", sloc.get("loc_id", ""))
    feat.setAttribute("_origin_id", sloc.get("origin_id", ""))
    # Store original coordinate strings for bit-exact round-trip
    feat.setAttribute("_origin_lon", str(sloc.get("origin_longitude", "")))
    feat.setAttribute("_origin_lat", str(sloc.get("origin_latitude", "")))
    feat.setAttribute("Unique Asset Identifier",
                       sloc.get("unique_asset_id", ""))
    feat.setAttribute("Actual Asset Name",
                       sloc.get("actual_asset_name", ""))
    # Store raw server JSON for round-trip fidelity on push
    feat.setAttribute("_sloc_json", _json.dumps(sloc, default=str))

    # Category-specific fields via reverse map
    _populate_numbered_fields(feat, sloc, fmap, extra_field_names)

    return feat


def _build_line_feature(
    dloc: dict,
    fmap: Dict[str, str],
    extra_field_names: List[str],
    extra_coords: Optional[List[Tuple[float, float]]] = None,
    multi_id: str = "",
    stop_ids: str = "",
) -> QgsFeature:
    """Build a QgsFeature (LineString) from a dualLOC API object."""
    all_fields = list(_LINE_ESSENTIAL) + extra_field_names
    fields = _make_qgs_fields(all_fields)
    feat = QgsFeature(fields)

    # Origin coords
    o_lon = _float(dloc.get("origin_longitude", 0))
    o_lat = _float(dloc.get("origin_latitude", 0))

    # Destination coords — try multiple possible key structures
    dest = (dloc.get("LOCDestination")
            or dloc.get("locDestination")
            or dloc.get("destination")
            or {})
    # If dest is a string (the destination name), not a dict
    if not isinstance(dest, dict):
        dest = {}
    d_lon = _float(dest.get("longitude", 0))
    d_lat = _float(dest.get("latitude", 0))

    # Build polyline: origin → stops → destination
    points = [QgsPointXY(o_lon, o_lat)]
    if extra_coords:
        for lon, lat in extra_coords:
            points.append(QgsPointXY(lon, lat))
    points.append(QgsPointXY(d_lon, d_lat))

    _log(f"Line feature: {len(points)} points, "
         f"origin=({o_lon:.6f},{o_lat:.6f}), "
         f"dest=({d_lon:.6f},{d_lat:.6f}), "
         f"extra_coords={len(extra_coords or [])}")
    feat.setGeometry(QgsGeometry.fromPolylineXY(points))

    # Essential tracking attributes
    feat.setAttribute("_loc_id", dloc.get("loc_id", ""))
    feat.setAttribute("_origin_id", dloc.get("origin_id", ""))
    feat.setAttribute("_dest_id", dest.get("destination_id", ""))
    feat.setAttribute("_multi_id", multi_id)
    feat.setAttribute("_stop_ids", stop_ids)
    # Store original coordinate strings for bit-exact round-trip
    feat.setAttribute("_origin_lon", str(dloc.get("origin_longitude", "")))
    feat.setAttribute("_origin_lat", str(dloc.get("origin_latitude", "")))
    feat.setAttribute("_dest_lon", str(dest.get("longitude", "")))
    feat.setAttribute("_dest_lat", str(dest.get("latitude", "")))
    feat.setAttribute("Route ID", dloc.get("unique_asset_id", ""))
    feat.setAttribute("Actual Asset Name",
                       dloc.get("actual_asset_name", ""))
    feat.setAttribute("Destination", dest.get("destination", ""))
    # Store raw server JSON for round-trip fidelity on push
    feat.setAttribute("_dloc_json", _json.dumps(dloc, default=str))

    # Category-specific fields via reverse map (origin side)
    _populate_numbered_fields(feat, dloc, fmap, extra_field_names)

    # Destination-side fields
    # The destination_fields sub-dict may use "field_N" keys (legacy) or
    # human-readable name keys (current).  Our fmap stores destination
    # field names under "destination_field_N".
    dest_fields = dest.get("destination_fields", {})
    if isinstance(dest_fields, dict):
        for key, val in dest_fields.items():
            if key.startswith("field_"):
                # field_N → destination_field_N for fmap lookup
                dest_key = f"destination_{key}"
                real_name = fmap.get(dest_key, "")
            else:
                # Key is already a human-readable name (e.g. "Length")
                real_name = key if key in extra_field_names else ""
            if real_name and real_name in extra_field_names:
                if val:
                    feat.setAttribute(real_name, _clean_val(val))

    return feat


def _populate_numbered_fields(
    feat: QgsFeature,
    loc_obj: dict,
    fmap: Dict[str, str],
    extra_field_names: List[str],
) -> None:
    """Set feature attributes from field_1, field_2, etc. in the API object."""
    # Top-level field_N values
    for key, real_name in fmap.items():
        if real_name not in extra_field_names:
            continue
        val = loc_obj.get(key, "")
        if val:
            feat.setAttribute(real_name, _clean_val(val))

    # Also check nested "fields" dict — server may store values under
    # field_N keys (legacy) or human-readable name keys (current).
    fields_dict = loc_obj.get("fields", {})
    if isinstance(fields_dict, dict):
        for key, val in fields_dict.items():
            # Try field_N -> real name mapping first
            real_name = fmap.get(key, "")
            if real_name and real_name in extra_field_names:
                # Older records keep stale field_N entries next to the
                # named ones ({"Zone": "Zone 5", "field_3": "N/A"}).  The
                # named key is the live value; a leftover must not replace it.
                if real_name in fields_dict:
                    continue
                if val:
                    feat.setAttribute(real_name, _clean_val(val))
                continue
            # Key might already be the human-readable field name
            if key in extra_field_names:
                if val:
                    feat.setAttribute(key, _clean_val(val))


def _sorted_stop_coords(
    stops: List[dict],
) -> List[Tuple[float, float]]:
    """Extract stop coordinates, sorted by stopNumber.

    Keeps all vertices including duplicates from ingress/egress pairs
    so the polyline faithfully represents the server's stop structure.
    Reconstruction detects consecutive duplicates as IN/OUT pairs.
    """
    ordered = sorted(stops, key=lambda s: s.get("stopNumber", 0))
    coords: List[Tuple[float, float]] = []
    for stop in ordered:
        sloc = (stop.get("singleLoc")
                or stop.get("singleLOC")
                or stop.get("single_loc")
                or {})
        lon = _float(sloc.get("origin_longitude", 0))
        lat = _float(sloc.get("origin_latitude", 0))
        if lon != 0 or lat != 0:
            coords.append((lon, lat))
    return coords


# ------------------------------------------------------------------
# Memory layer creation
# ------------------------------------------------------------------

def _make_qgs_fields(field_names: List[str]) -> QgsFields:
    """Create QgsFields from a list of string field names."""
    qfields = QgsFields()
    for name in field_names:
        qfields.append(QgsField(name, _STRING_TYPE))
    return qfields


def _create_memory_layer(
    name: str,
    geom_type: str,
    field_names: List[str],
    features: List[QgsFeature],
) -> QgsVectorLayer:
    """Create an in-memory QgsVectorLayer and populate it.

    Fields are added via ``addAttributes`` (not the URI) to avoid
    encoding issues with field names containing spaces.  Features
    are rebuilt using the layer's own QgsFields to guarantee schema
    compatibility with the provider.
    """
    uri = f"{geom_type}?crs=EPSG:4326"
    layer = QgsVectorLayer(uri, name, "memory")

    dp = layer.dataProvider()
    dp.addAttributes([QgsField(fn, _STRING_TYPE) for fn in field_names])
    layer.updateFields()

    # Rebuild each feature with the provider's own field schema
    # so addFeatures doesn't reject them for schema mismatch.
    provider_fields = dp.fields()
    remapped: List[QgsFeature] = []
    for feat in features:
        nf = QgsFeature(provider_fields)
        nf.setGeometry(feat.geometry())
        src_fields = feat.fields()
        for i in range(src_fields.count()):
            fname = src_fields.at(i).name()
            dst_idx = provider_fields.indexOf(fname)
            if dst_idx >= 0:
                nf.setAttribute(dst_idx, feat.attribute(i))
        remapped.append(nf)

    ok, added = dp.addFeatures(remapped)
    _log(f"addFeatures('{name}'): ok={ok}, "
         f"requested={len(remapped)}, added={len(added)}, "
         f"provider={dp.featureCount()}")
    layer.updateExtents()

    # Hide internal tracking fields (prefixed with '_') from the
    # attribute table and form so pulled layers look clean to the user.
    from qgis.core import QgsEditorWidgetSetup, QgsAttributeTableConfig
    hidden = QgsEditorWidgetSetup("Hidden", {})
    for i in range(layer.fields().count()):
        if layer.fields().at(i).name().startswith("_"):
            layer.setEditorWidgetSetup(i, hidden)

    # Also hide from the attribute table view
    atc = layer.attributeTableConfig()
    columns = atc.columns()
    for col in columns:
        if col.name.startswith("_"):
            col.hidden = True
    atc.setColumns(columns)
    layer.setAttributeTableConfig(atc)

    return layer


# ------------------------------------------------------------------
# Auto-mapping generation
# ------------------------------------------------------------------

def _auto_mapping_point(
    layer: QgsVectorLayer,
    cat_id: str,
    cat_name: str,
    field_names: List[str],
) -> LayerMapping:
    """Build a LayerMapping for an imported point layer."""
    fms = []
    for fn in field_names:
        if fn.startswith("_"):
            continue  # skip hidden tracking fields
        fms.append(FieldMapping(loc_field=fn, qgis_field=fn))

    return LayerMapping(
        layer_id=layer.id(),
        layer_name=layer.name(),
        category_id=cat_id,
        category_name=cat_name,
        field_mappings=fms,
    )


def _auto_mapping_line(
    layer: QgsVectorLayer,
    cat_id: str,
    cat_name: str,
    field_names: List[str],
    stop_cat_id: str = "",
    stop_cat_name: str = "",
    stop_cat: Optional[Category] = None,
) -> LayerMapping:
    """Build a LayerMapping for an imported line layer.

    Stop fields are mapped by name onto the line layer's own fields
    (a stop's Colour from the cable's Colour), the same way the layer's
    own fields are — otherwise the mapping dialog shows every stop
    field "(unmapped)" after a pull.  Only stops added later read these
    values; pulled stops keep what the server holds.
    """
    fms = []
    for fn in field_names:
        if fn.startswith("_"):
            continue
        fms.append(FieldMapping(loc_field=fn, qgis_field=fn))

    stop_fms = []
    if stop_cat is not None:
        by_lower = {fn.lower(): fn for fn in field_names if not fn.startswith("_")}
        for cf in stop_cat.fields:
            if cf.name.lower() in STOP_IDENTITY_FIELDS:
                continue
            stop_fms.append(FieldMapping(
                loc_field=cf.name, qgis_field=by_lower.get(cf.name.lower(), "")))

    return LayerMapping(
        layer_id=layer.id(),
        layer_name=layer.name(),
        category_id=cat_id,
        category_name=cat_name,
        field_mappings=fms,
        stop_category_id=stop_cat_id,
        stop_category_name=stop_cat_name,
        stop_field_mappings=stop_fms,
    )


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------

def _float(val) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return 0.0


def _clean_val(val) -> str:
    """Convert a value to string, treating None/NULL as empty."""
    if val is None:
        return ""
    s = str(val)
    if s in ("NULL", "N/A", "None"):
        return ""
    return s
