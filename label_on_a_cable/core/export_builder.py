"""Export payload builder for LOCs/plugin-v3.

Builds the full push payload matching the server's expected structure.

Top-level envelope::

    {
        "location_id":      str,
        "organization_id":  str,
        "multiLocs":        [...],   # routes WITH stops
        "dual_locs":        [...],   # routes WITHOUT stops
        "single_locs":      [...],   # standalone point assets
        "Location": { "center": {"x": lon, "y": lat}, "radius": float,
                      "name": str, "is_update": bool }
    }

multiLocs entry:
    { "id": UUID, "multiName": str,
      "Stops": [{"stop_id": UUID, "stopNumber": int, "singleLoc": {...}}],
      "dualLoc": { ...dual LOC object... } }

dual_locs entry (same shape as a dualLoc object):
    { "loc_id": UUID, "unique_asset_id": str, "origin_id": UUID,
      "actual_asset_name": str, ..., "LOCDestination": {...},
      "category": UUID, "category_name": str, "category_type": "dual" }

All coordinates are WGS 84 (EPSG:4326).
All IDs are v4 UUIDs.
"""

import hashlib as _hashlib
import json as _json
import os
import pathlib as _pathlib
from dataclasses import dataclass, field as _dc_field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
from uuid import uuid4

from qgis.core import (
    Qgis,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsFeature,
    QgsGeometry,
    QgsMessageLog,
    QgsPointXY,
    QgsProject,
    QgsVectorLayer,
    QgsWkbTypes,
)

from ..qt_compat import GEOM_POINT, GEOM_LINE
from ..models.category import Category, CategoryField
from ..models.location import Location
from ..models.mapping import FieldMapping, LayerMapping
from ..models.route import Route, Stop, StopType

WGS84 = QgsCoordinateReferenceSystem("EPSG:4326")

# Field names that map to dedicated top-level keys (case-insensitive).
# These are excluded from the numbered field_N / destination_field_N keys.
_SINGLE_KNOWN = {"unique asset identifier", "actual asset name"}
_DUAL_ORIGIN_KNOWN = {"route id", "origin", "unique asset identifier",
                      "actual asset name"}
_DUAL_DEST_KNOWN = {"destination"}

# OMITTED PLUGIN-WRITABLE KEYS — keys the from-scratch builders must NOT send.
#
# The push endpoint's diff (`originDiff` / `destinationDiff` in loc-next's
# plugin.service.ts) treats *present* as "write this" and *absent* as "leave
# alone" — a hardcoded default is indistinguishable from a deliberate edit.
# Sending `origin_status="unassigned"`, `notes=None`, `transaction_id=None`,
# `origin_radius=None` and their destination twins therefore reverted status
# set by field crews, wiped server-side notes and GNSS-captured radii, and
# made every push report an update forever, even on an otherwise
# byte-identical payload.
#
# Omitting them is a no-op on create — the server already defaults status to
# "unassigned" and the rest to null — and non-destructive on update.
#
# This applies only to records built from scratch, where the plugin does not
# know the server's value.  The patch paths (`_patch_dual_loc`,
# `_patch_standalone_sloc`, `_rebuild_stops_from_raw`) start from pulled JSON
# and carry the real values, so they keep sending them.


def _fields_fingerprint(*values) -> str:
    """Compute a short hash of field values for change detection."""
    raw = _json.dumps(values, sort_keys=True, default=str)
    return _hashlib.md5(raw.encode(), usedforsecurity=False).hexdigest()


# ------------------------------------------------------------------
# Public API
# ------------------------------------------------------------------

def build_payload(
    routes: List[Route],
    layer_mappings: List[LayerMapping],
    categories: Dict[str, Category],
    location: Location,
    user_id: str,
    organization_id: str,
) -> dict:
    """Build the complete LOCs/plugin-v3 push payload.

    The push endpoint is a full replacement: the server bins every LOC
    in the location that the payload no longer references.  There is no
    delete list in the API — leaving an entry out of the payload IS the
    delete.

    Which LOCs that would remove is *not* decided here: it depends on
    the location's live server contents, so it is predicted by
    ``predict_deletions()`` against a fetch taken immediately before the
    push preview.
    """
    project = QgsProject.instance()
    now = _now_iso()

    global _active_location_id, _current_stamp_layer
    _active_location_id = location.location_id
    _current_stamp_layer = None

    # Saved IDs are keyed by asset id; refresh which field identifies each
    # layer's assets, then upgrade any old layer_source:fid entries.
    set_layer_mappings(layer_mappings)
    _migrate_stamps(routes, layer_mappings, location.location_id)

    mapping_by_layer: Dict[str, LayerMapping] = {
        lm.layer_id: lm for lm in layer_mappings
        if lm.enabled_for_export
    }
    transforms = _build_wgs84_transforms(project, layer_mappings)

    multi_locs: List[dict] = []
    dual_locs_list: List[dict] = []
    # Maps payload entries back to layer features for post-push ID sync.
    # Each entry: {"layer_id": str, "feature_id": int, "type": "multi"|"dual"}
    _feature_map: List[dict] = []
    # multiLoc id → stops omitted because their point feature was deleted
    # after generation.  validate_payload subtracts these from the pulled
    # stop counts so an intentional delete doesn't trip the invariant.
    _stale_stop_drops: Dict[str, int] = {}

    for route in routes:
        line_mapping = mapping_by_layer.get(route.line_layer_id)
        if not line_mapping:
            continue

        line_feature = _get_feature(
            project, route.line_layer_id, route.line_feature_id,
        )
        if line_feature is None:
            # The source feature no longer exists (deleted after
            # generation or pull).  Leave the route out: the push is a
            # full replacement, so absence is what deletes it server-side.
            # Emitting the stale route would resurrect the deleted asset
            # under a fresh UUID.
            continue
        line_cat = categories.get(line_mapping.category_id)

        # Use the actual origin/destination POINT feature coordinates,
        # not the line endpoints (which may extend beyond the structures).
        origin_xy, dest_xy = _route_endpoint_coords(
            route, project, transforms,
        )

        # Same rule as the missing line feature above: a stop whose point
        # feature was deleted after generation must be left out — omission
        # IS the delete.  Emitting it would push the stop at (0, 0), the
        # missing-feature coordinate fallback.
        intermediates: List[Stop] = []
        stale_drops = 0
        for stop in route.intermediate_stops:
            if stop.is_server_only:
                # LOC holds this stop without a structure; there is no
                # point feature to lose.  It goes back as pulled.
                intermediates.append(stop)
            elif _get_feature(project, stop.point_layer_id,
                              stop.point_feature_id) is None:
                stale_drops += 1
                QgsMessageLog.logMessage(
                    f"Stop '{stop.display_name}' of route "
                    f"'{route.line_name}': point feature no longer exists "
                    f"— omitting from push (server deletes it)",
                    "LOC", Qgis.MessageLevel.Warning,
                )
            else:
                intermediates.append(stop)

        # _route_endpoint_coords / the stale-stop check call _get_feature
        # on point layers, which overwrites _current_stamp_layer.  Restore
        # the line layer so _build_dual_loc_obj looks up the right cache
        # entry.
        _line_layer = project.mapLayer(route.line_layer_id)
        if isinstance(_line_layer, QgsVectorLayer):
            _set_current_layer(_line_layer)

        dual_loc = _build_dual_loc_obj(
            route, line_feature, line_mapping, line_cat,
            origin_xy, dest_xy,
            location.location_id, user_id, now,
        )

        fmap_entry = {"layer_id": route.line_layer_id,
                      "feature_id": route.line_feature_id,
                      "route_name": route.line_name}
        if not intermediates:
            # 0 stops → standalone dual_loc
            # Always include — server deletes LOCs not in the push.
            dual_locs_list.append(dual_loc)
            _feature_map.append({**fmap_entry, "type": "dual",
                                 "index": len(dual_locs_list) - 1})
        else:
            # ≥1 stop → multiLoc
            multi_id = ""
            if line_feature is not None:
                multi_id = _safe_value(line_feature, "_multi_id")

            # Fast path: use raw multiLoc JSON as base
            raw_mloc = _get_raw_json(line_feature, "_mloc_json")
            if raw_mloc is not None:
                mloc_entry = dict(raw_mloc)
                # Remove case-variant keys before setting canonical ones.
                # API may return "stops"/"dualLOC"/"dual_loc" etc.
                for k in list(mloc_entry.keys()):
                    kl = k.lower()
                    if kl == "stops" or kl == "dualloc" or kl == "dual_loc":
                        del mloc_entry[k]
                mloc_entry["dualLoc"] = dual_loc  # already patched
                # LOC keeps a route's name (multiName) apart from its
                # cable's asset id, and the two can differ.  The pulled
                # Route ID column shows the asset id, so only an edited
                # Route ID renames the route; otherwise an unedited
                # pull → push would rename it after the asset id.
                raw_dual = (raw_mloc.get("dualLoc") or raw_mloc.get("dualLOC")
                            or raw_mloc.get("dual_loc") or {})
                if (not mloc_entry.get("multiName")
                        or dual_loc.get("unique_asset_id")
                        != raw_dual.get("unique_asset_id")):
                    mloc_entry["multiName"] = route.line_name
                mloc_entry["id"] = multi_id or mloc_entry.get("id", str(uuid4()))
                rebuilt_stops = _rebuild_stops_from_raw(
                    raw_mloc, intermediates, route, mapping_by_layer,
                    categories, line_mapping, line_feature, transforms,
                    location, user_id, now,
                )
                mloc_entry["Stops"] = rebuilt_stops
                if stale_drops:
                    _stale_stop_drops[mloc_entry["id"]] = stale_drops

                # Always include — server deletes LOCs not in the push.
                multi_locs.append(mloc_entry)
                _feature_map.append({**fmap_entry, "type": "multi",
                                     "index": len(multi_locs) - 1})
            else:
                # From-scratch path (locally created features)
                stop_cat = categories.get(line_mapping.stop_category_id)
                route_uid = dual_loc.get("unique_asset_id", route.line_name)

                # Parse coord→ID map so we can reuse original server IDs
                # for stops at unchanged coordinates.
                stop_id_map: dict = {}
                cached_stop_count = 0
                if line_feature is not None:
                    raw_ids = _safe_value(line_feature, "_stop_loc_ids")
                    if raw_ids:
                        stop_id_map = _parse_stop_loc_ids(raw_ids)
                        # Count cached stops to detect adds/removes
                        cached_stop_count = len(raw_ids.split("|"))

                # If stop count changed and cache lacks per-stop numbers
                # (old format), bump ALL stop timestamps in this route so
                # the server reprocesses renumbered entries.
                force_bump_ts = (
                    cached_stop_count > 0
                    and cached_stop_count != len(intermediates)
                )

                stops_arr: List[dict] = []
                _matched = 0
                for idx, stop in enumerate(intermediates, start=1):
                    pt_mapping = mapping_by_layer.get(stop.point_layer_id)
                    pt_feature = _get_feature(
                        project, stop.point_layer_id, stop.point_feature_id,
                    )
                    pt_xy = _point_wgs84(
                        pt_feature, stop.point_layer_id, transforms,
                    )

                    single_loc = _build_single_loc_obj(
                        stop, route, pt_feature, pt_mapping,
                        stop_cat, line_mapping, line_feature,
                        route_uid, pt_xy, idx,
                        location.location_id, user_id, now,
                        stop_id_map=stop_id_map,
                    )
                    # Force-bump updatedAt if stop count changed and the
                    # per-stop orig_stop_num check didn't already fire
                    # (backward compat with old cache format).
                    if force_bump_ts:
                        single_loc["updatedAt"] = now

                    # Reuse stop_id by coordinate match (from stamp cache
                    # or pulled data). Fresh UUID only for genuinely new stops.
                    sid = single_loc.pop("_matched_stop_id", "")
                    if sid:
                        _matched += 1
                    else:
                        sid = str(uuid4())
                    stops_arr.append({
                        "stop_id": sid,
                        "stopNumber": idx,
                        "singleLoc": single_loc,
                    })

                mloc_id = multi_id or str(uuid4())
                if stale_drops:
                    _stale_stop_drops[mloc_id] = stale_drops
                multi_locs.append({
                    "id": mloc_id,
                    "multiName": route.line_name,
                    "Stops": stops_arr,
                    "dualLoc": dual_loc,
                })
                _feature_map.append({**fmap_entry, "type": "multi",
                                     "index": len(multi_locs) - 1})

    # Standalone single LOCs — point features from single-type categories
    single_locs_list, single_fmap = _build_standalone_single_locs(
        project, layer_mappings, categories, transforms,
        location.location_id, user_id, now,
    )
    _feature_map.extend(single_fmap)

    payload = {
        "location_id": location.location_id,
        "organization_id": organization_id,
        "multiLocs": multi_locs,
        "dual_locs": dual_locs_list,
        "single_locs": single_locs_list,
        "Location": {
            "center": {"x": location.longitude, "y": location.latitude},
            "radius": location.radius,
            "name": location.name,
            "is_update": True,
        },
        # Internal: maps payload entries → layer features for post-push sync.
        # Stripped before sending to server.
        "_feature_map": _feature_map,
        # Internal: stops omitted because their point feature was deleted
        # (see the stale-stop check above).  Stripped before sending.
        "_stale_stop_drops": _stale_stop_drops,
    }

    return payload


def payload_summary(payload: dict) -> dict:
    """Return a quick summary of a payload for preview display."""
    multi = payload.get("multiLocs", [])
    dual = payload.get("dual_locs", [])
    single = payload.get("single_locs", [])
    total_stops = sum(len(m.get("Stops", [])) for m in multi)
    # Total LOCs: each multiLoc has 1 dualLoc + N singleLoc stops,
    # each standalone dual_loc = 1, each single_loc = 1.
    total_locs = (
        sum(1 + len(m.get("Stops", [])) for m in multi)
        + len(dual)
        + len(single)
    )
    return {
        "location": payload.get("Location", {}).get("name", ""),
        "routes_with_stops": len(multi),
        "routes_without_stops": len(dual),
        "total_routes": len(multi) + len(dual),
        "total_stops": total_stops,
        "standalone_assets": len(single),
        "total_locs": total_locs,
        # `will_be_deleted` is added by the caller from predict_deletions();
        # it cannot be derived from the payload alone.
    }


def refresh_pulled_routes(payload: dict) -> int:
    """After a successful push: each pulled route line takes the route as
    pushed — its stop list (``_mloc_json``), cable record (``_dloc_json``),
    stop ids and vertices — as a fresh pull would give it.

    Left at the pull, a route changed in Route Review (Toggle Type, Remove)
    disagreed with LOC for the rest of the session: the next push read the
    plugin's own new stop as "added in LOC" and sent a second copy of it,
    and Generate rebuilt the route from the old vertices (scenario run,
    24 Nov 2026).  Routes drawn in QGIS have no pulled copy; the stamp
    cache covers them.  Returns the number of routes refreshed.
    """
    import copy
    from .import_builder import _sorted_stop_coords

    project = QgsProject.instance()
    multis = payload.get("multiLocs", [])
    changes: Dict[str, Tuple[QgsVectorLayer, dict, dict]] = {}
    # Where structures stand (WGS 84, as pulled): a stop at none of them is
    # one LOC holds without a structure, noted in _free_stops like a pull.
    structure_keys = set()
    for lyr in project.mapLayers().values():
        if (isinstance(lyr, QgsVectorLayer) and lyr.geometryType() == GEOM_POINT
                and lyr.crs().authid() == "EPSG:4326"):
            for f in lyr.getFeatures():
                g = f.geometry()
                if g is not None and not g.isNull() and not g.isEmpty():
                    pt = g.asPoint()
                    structure_keys.add((round(pt.x(), 8), round(pt.y(), 8)))
    for fm in payload.get("_feature_map", []):
        if fm.get("type") != "multi" or fm.get("index", len(multis)) >= len(multis):
            continue
        layer = project.mapLayer(fm.get("layer_id", ""))
        if not isinstance(layer, QgsVectorLayer) or layer.fields().indexOf("_mloc_json") < 0:
            continue
        feat = layer.getFeature(fm["feature_id"])
        raw = _get_raw_json(feat, "_mloc_json") if feat.isValid() else None
        if raw is None:
            continue
        pushed = multis[fm["index"]]
        stops = copy.deepcopy(pushed.get("Stops") or [])
        dual = copy.deepcopy(pushed.get("dualLoc") or {})
        dest = dual.get("LOCDestination") or {}
        new = copy.deepcopy(raw)
        for k in ("stops", "Stops"):
            new.pop(k, None)
        new["Stops"] = stops
        if dual:
            for k in ("dualLOC", "dual_loc"):
                new.pop(k, None)
            new["dualLoc"] = dual
        if pushed.get("multiName"):
            new["multiName"] = pushed["multiName"]

        ordered = sorted(stops, key=lambda x: x.get("stopNumber", 0))
        parts, free = [], []
        for st in ordered:
            sl = st.get("singleLoc") or {}
            lid = sl.get("loc_id", "")
            lon, lat = sl.get("origin_longitude", ""), sl.get("origin_latitude", "")
            try:
                xy = (round(float(lon), 8), round(float(lat), 8))
            except (TypeError, ValueError):
                continue
            if lid and xy != (0.0, 0.0):
                parts.append(f"{xy[0]},{xy[1]}={lid},{sl.get('origin_id', '')},{lon},{lat}")
                if xy not in structure_keys:
                    free.append(lid)
        idx = layer.fields().indexOf
        attrs = {idx("_mloc_json"): _json.dumps(new, default=str),
                 idx("_stop_ids"): ",".join(x.get("stop_id", "") for x in ordered),
                 idx("_stop_loc_ids"): "|".join(parts)}
        if dual and idx("_dloc_json") >= 0:
            attrs[idx("_dloc_json")] = _json.dumps(dual, default=str)
        if idx("_free_stops") >= 0:
            attrs[idx("_free_stops")] = ",".join(free)
        attrs = {k: v for k, v in attrs.items() if k >= 0}

        geom = {}
        try:
            o = (float(dual["origin_longitude"]), float(dual["origin_latitude"]))
            d = (float(dest["longitude"]), float(dest["latitude"]))
        except (KeyError, TypeError, ValueError):
            o = d = None
        # Pulled lines are in WGS 84, vertex for vertex the route's points.
        if o and d and layer.crs().authid() == "EPSG:4326":
            pts = [QgsPointXY(*o)] + [QgsPointXY(x, y) for x, y in _sorted_stop_coords(stops)]
            pts.append(QgsPointXY(*d))
            geom = {feat.id(): QgsGeometry.fromPolylineXY(pts)}
            for name, v in (("_origin_lon", dual["origin_longitude"]),
                            ("_origin_lat", dual["origin_latitude"]),
                            ("_dest_lon", dest["longitude"]), ("_dest_lat", dest["latitude"])):
                if idx(name) >= 0:
                    attrs[idx(name)] = str(v)
        entry = changes.setdefault(layer.id(), (layer, {}, {}))
        entry[1][feat.id()] = attrs
        entry[2].update(geom)

    n = 0
    for layer, attr_changes, geom_changes in changes.values():
        if attr_changes:
            layer.dataProvider().changeAttributeValues(attr_changes)
            n += len(attr_changes)
        if geom_changes:
            layer.dataProvider().changeGeometryValues(geom_changes)
        layer.triggerRepaint()
    return n


def stamp_ids_after_push(payload: dict) -> int:
    """Write payload IDs to a sidecar JSON cache after a successful push.

    Uses the ``_feature_map`` built during ``build_payload()`` to match
    payload entries to their source layer features, then saves the
    generated UUIDs and raw JSON to ``~/.loc_stamp_cache.json`` so
    subsequent pushes treat them as updates rather than creates.

    This avoids modifying source layers (Shapefiles have field-name and
    field-length limits that truncate UUIDs/JSON).

    Returns the number of features stamped.
    """
    feature_map = payload.get("_feature_map", [])
    if not feature_map:
        return 0

    location_id = payload.get("location_id", "")
    if not location_id:
        return 0

    global _active_location_id
    _active_location_id = location_id

    project = QgsProject.instance()
    multi_locs = payload.get("multiLocs", [])
    dual_locs = payload.get("dual_locs", [])
    single_locs = payload.get("single_locs", [])

    cache = _load_stamp_cache()
    loc_stamps = cache.setdefault(location_id, {})
    stamped = 0

    for fm in feature_map:
        layer = project.mapLayer(fm["layer_id"])
        if not isinstance(layer, QgsVectorLayer):
            continue

        fid = fm["feature_id"]
        feat = layer.getFeature(fid)
        if not feat.isValid():
            continue

        entry_type = fm["type"]
        idx = fm["index"]
        cache_key = _stamp_cache_key(layer, fid)
        # Which feature this was stamped on, so the entry can follow it
        # when its asset id is edited later (see _follow_feature).
        entry: Dict[str, str] = {"_feature_key": _feature_key(layer, fid)}

        if entry_type == "multi" and idx < len(multi_locs):
            mloc = multi_locs[idx]
            dloc = mloc.get("dualLoc", {})
            dest = dloc.get("LOCDestination", {})

            entry["_loc_id"] = dloc.get("loc_id", "")
            entry["_origin_id"] = dloc.get("origin_id", "")
            entry["_dest_id"] = dest.get("destination_id", "")
            entry["_multi_id"] = mloc.get("id", "")
            entry["_route_name"] = mloc.get("multiName", "")
            # Preserve timestamps so server skips reprocessing unchanged entries
            entry["_createdAt"] = dloc.get("createdAt", "")
            entry["_updatedAt"] = dloc.get("updatedAt", "")
            entry["_dest_createdAt"] = dest.get("createdAt", "")
            entry["_dest_updatedAt"] = dest.get("updatedAt", "")

            entry["_fields_hash"] = _fields_fingerprint(
                dloc.get("fields", {}),
                dest.get("destination_fields", {}),
                dloc.get("unique_asset_id", ""),
                dloc.get("actual_asset_name", ""),
                dest.get("destination", ""),
            )

            # Cache stop IDs so they can be reused on re-push
            stops = mloc.get("Stops", [])
            entry["_stop_ids"] = ",".join(
                s.get("stop_id", "") for s in stops
            )

            stop_loc_parts = []
            for s in stops:
                sl = s.get("singleLoc", {})
                slid = sl.get("loc_id", "")
                sloid = sl.get("origin_id", "")
                slon = sl.get("origin_longitude", "")
                slat = sl.get("origin_latitude", "")
                sid = s.get("stop_id", "")
                sl_ca = sl.get("createdAt", "")
                sl_ua = sl.get("updatedAt", "")
                snum = s.get("stopNumber", "")
                if slid and slon and slat:
                    key = f"{round(float(slon), 8)},{round(float(slat), 8)}"
                    stop_loc_parts.append(
                        f"{key}={slid},{sloid},{slon},{slat},{sid},{sl_ca},{sl_ua},{snum}"
                    )
            if stop_loc_parts:
                entry["_stop_loc_ids"] = "|".join(stop_loc_parts)

        elif entry_type == "dual" and idx < len(dual_locs):
            dloc = dual_locs[idx]
            dest = dloc.get("LOCDestination", {})
            entry["_loc_id"] = dloc.get("loc_id", "")
            entry["_origin_id"] = dloc.get("origin_id", "")
            entry["_dest_id"] = dest.get("destination_id", "")
            entry["_unique_asset_id"] = dloc.get("unique_asset_id", "")
            # Lets _migrate_route_stamps re-key this route when its layer
            # source changes (pull, re-created layer), like multi routes.
            entry["_route_name"] = (fm.get("route_name")
                                    or dloc.get("unique_asset_id", ""))
            entry["_createdAt"] = dloc.get("createdAt", "")
            entry["_updatedAt"] = dloc.get("updatedAt", "")
            entry["_dest_createdAt"] = dest.get("createdAt", "")
            entry["_dest_updatedAt"] = dest.get("updatedAt", "")
            entry["_fields_hash"] = _fields_fingerprint(
                dloc.get("fields", {}),
                dest.get("destination_fields", {}),
                dloc.get("unique_asset_id", ""),
                dloc.get("actual_asset_name", ""),
                dest.get("destination", ""),
            )

        elif entry_type == "single" and idx < len(single_locs):
            sloc = single_locs[idx]
            attrs = sloc.get("attributes", {})
            entry["_loc_id"] = attrs.get("loc_id", "")
            entry["_origin_id"] = attrs.get("origin_id", "")
            entry["_unique_asset_id"] = sloc.get("unique_asset_id", "")
            entry["_createdAt"] = attrs.get("createdAt", "")
            entry["_updatedAt"] = attrs.get("updatedAt", "")
            entry["_wrapper_id"] = sloc.get("id", "")
            # Identity lives on the outer record, not in `attributes` —
            # `_build_standalone_single_locs()` never puts it there.  Reading
            # it from `attrs` stamped the hash over ("", ""), so the rebuild
            # (which uses the real values) could never match and every
            # standalone asset had updatedAt bumped on every push.
            entry["_fields_hash"] = _fields_fingerprint(
                attrs.get("fields", {}),
                sloc.get("unique_asset_id", ""),
                sloc.get("actual_asset_name", ""),
            )

        if len(entry) > 1:
            loc_stamps[cache_key] = entry
            stamped += 1

    _save_stamp_cache(cache)

    QgsMessageLog.logMessage(
        f"stamp_ids_after_push: cached {stamped} feature(s)",
        "LOC Export", Qgis.MessageLevel.Info,
    )
    return stamped


@dataclass
class SyncReport:
    """Outcome of a ``sync_stamps_from_server()`` run.

    A sync that matches nothing is not a success, and the count of
    *matched* features alone cannot tell the two apart: the push is a
    full replacement, so every server LOC left unmatched is a LOC the
    next push will move to the recycle bin.  The report therefore
    carries the residual — what did *not* match, and why — so the
    caller can say so plainly instead of reporting "matched 0" as if it
    were an accomplishment.
    """

    matched: int = 0
    total_server: int = 0
    #: ``(unique_asset_id, loc_type)`` server records no feature claimed.
    unmatched_server: List[Tuple[str, str]] = _dc_field(default_factory=list)
    #: ``(layer_name, reason)`` layers that could not take part at all.
    layer_notes: List[Tuple[str, str]] = _dc_field(default_factory=list)
    #: Features whose identity field was empty, so could never match.
    blank_uid: int = 0
    #: Features carrying an identity the server has never seen.
    unknown_uid: int = 0

    @property
    def ok(self) -> bool:
        """True when every server record found a feature."""
        return self.total_server > 0 and not self.unmatched_server


def sync_stamps_from_server(
    locs_data: dict,
    location_id: str,
    layer_mappings: List[LayerMapping],
) -> SyncReport:
    """Match server LOC data to existing QGIS features and write stamp cache.

    Fetches ``unique_asset_id`` from each QGIS feature (via its layer mapping)
    and matches it against server LOC records.  Matched features get stamp
    cache entries populated with the server's IDs and timestamps, so
    subsequent pushes treat them as updates rather than creates.

    Returns a :class:`SyncReport`.  Callers must surface
    ``unmatched_server`` and ``layer_notes`` — see the class docstring for
    why a bare match count is not enough.
    """
    project = QgsProject.instance()

    global _active_location_id
    _active_location_id = location_id
    set_layer_mappings(layer_mappings)

    cache = _load_stamp_cache()
    loc_stamps = cache.setdefault(location_id, {})

    # ------------------------------------------------------------------
    # 1. Index ALL server LOCs by unique_asset_id
    # ------------------------------------------------------------------
    # server_index: { unique_asset_id: { ...entry data... } }
    server_index: Dict[str, dict] = {}
    total_server = 0

    # singleLOCs
    for sloc in locs_data.get("singleLOCs", []):
        uid = sloc.get("unique_asset_id", "")
        if uid:
            server_index[uid] = {
                "_loc_id": sloc.get("loc_id", ""),
                "_origin_id": sloc.get("origin_id", ""),
                "_unique_asset_id": uid,
                "_createdAt": sloc.get("createdAt", ""),
                "_updatedAt": sloc.get("updatedAt", ""),
                "_wrapper_id": sloc.get("id", str(uuid4())),
                "_type": "single",
            }
            total_server += 1

    # dualLOCs (standalone)
    for dloc in locs_data.get("dualLOCs", []):
        uid = dloc.get("unique_asset_id", "")
        dest = dloc.get("LOCDestination") or {}
        if uid:
            server_index[uid] = {
                "_loc_id": dloc.get("loc_id", ""),
                "_origin_id": dloc.get("origin_id", ""),
                "_dest_id": dest.get("destination_id", ""),
                "_unique_asset_id": uid,
                "_createdAt": dloc.get("createdAt", ""),
                "_updatedAt": dloc.get("updatedAt", ""),
                "_dest_createdAt": dest.get("createdAt", ""),
                "_dest_updatedAt": dest.get("updatedAt", ""),
                "_type": "dual",
            }
            total_server += 1

    # multiLoc entries
    for mloc in locs_data.get("multiLoc", []):
        multi_id = mloc.get("id", mloc.get("_id", ""))
        dual_loc = (mloc.get("dualLoc") or mloc.get("dualLOC")
                    or mloc.get("dual_loc") or {})
        stops = mloc.get("Stops", mloc.get("stops", []))
        uid = dual_loc.get("unique_asset_id", "")
        dest = dual_loc.get("LOCDestination") or {}
        if uid:
            entry: Dict[str, str] = {
                "_loc_id": dual_loc.get("loc_id", ""),
                "_origin_id": dual_loc.get("origin_id", ""),
                "_dest_id": dest.get("destination_id", ""),
                "_multi_id": multi_id,
                "_route_name": mloc.get("multiName", uid),
                "_createdAt": dual_loc.get("createdAt", ""),
                "_updatedAt": dual_loc.get("updatedAt", ""),
                "_dest_createdAt": dest.get("createdAt", ""),
                "_dest_updatedAt": dest.get("updatedAt", ""),
                "_type": "multi",
            }
            # Cache stop IDs
            sorted_stops = sorted(stops, key=lambda s: s.get("stopNumber", 0))
            entry["_stop_ids"] = ",".join(
                s.get("stop_id", "") for s in sorted_stops
            )
            stop_loc_parts = []
            for s in sorted_stops:
                sl = (s.get("singleLoc") or s.get("singleLOC")
                      or s.get("single_loc") or {})
                slid = sl.get("loc_id", "")
                sloid = sl.get("origin_id", "")
                slon = sl.get("origin_longitude", "")
                slat = sl.get("origin_latitude", "")
                sid = s.get("stop_id", "")
                sl_ca = sl.get("createdAt", "")
                sl_ua = sl.get("updatedAt", "")
                snum = s.get("stopNumber", "")
                if slid and slon and slat:
                    try:
                        key = f"{round(float(slon), 8)},{round(float(slat), 8)}"
                    except (ValueError, TypeError):
                        continue
                    stop_loc_parts.append(
                        f"{key}={slid},{sloid},{slon},{slat},{sid},{sl_ca},{sl_ua},{snum}"
                    )
            if stop_loc_parts:
                entry["_stop_loc_ids"] = "|".join(stop_loc_parts)

            server_index[uid] = entry
            total_server += 1

    report = SyncReport(total_server=total_server)

    if not server_index:
        QgsMessageLog.logMessage(
            "Sync: no server LOCs found to match", "LOC Export", Qgis.MessageLevel.Warning,
        )
        return report

    # ------------------------------------------------------------------
    # 2. Walk QGIS features and match by unique_asset_id
    # ------------------------------------------------------------------
    matched_uids: set = set()

    for lm in layer_mappings:
        layer = project.mapLayer(lm.layer_id)
        if not isinstance(layer, QgsVectorLayer):
            continue
        name = lm.layer_name or layer.name()

        if not lm.category_id:
            report.layer_notes.append(
                (name, "not mapped to a LOC category")
            )
            continue

        geom_type = layer.geometryType()
        is_line = geom_type == GEOM_LINE

        # Determine the QGIS field that holds the matching key
        if is_line:
            uid_qfield = lm.qgis_field_for("Route ID")
        else:
            uid_qfield = lm.qgis_field_for("Unique Asset Identifier")

        if not uid_qfield:
            # Try the other key as fallback
            uid_qfield = (lm.qgis_field_for("Unique Asset Identifier")
                          or lm.qgis_field_for("Route ID"))
        if not uid_qfield:
            # Without an identity field there is nothing to match on, and
            # nothing the operator can do until they map one — so say which
            # field is missing rather than skipping in silence.
            wanted = "Route ID" if is_line else "Unique Asset Identifier"
            report.layer_notes.append(
                (name, f"no QGIS field is mapped to '{wanted}'")
            )
            continue

        n_feats = 0
        for feat in layer.getFeatures():
            if not feat.isValid():
                continue
            n_feats += 1
            try:
                feat_uid = feat.attribute(uid_qfield)
            except (KeyError, RuntimeError):
                feat_uid = None
            if feat_uid is None or str(feat_uid).strip() in ("", "NULL"):
                report.blank_uid += 1
                continue
            feat_uid = str(feat_uid).strip()

            server_entry = server_index.get(feat_uid)
            if server_entry is None:
                report.unknown_uid += 1
                continue

            cache_key = _stamp_cache_key(layer, feat.id())
            # Build stamp entry (exclude internal _type marker)
            stamp = {k: v for k, v in server_entry.items() if k != "_type"}
            stamp["_feature_key"] = _feature_key(layer, feat.id())
            loc_stamps[cache_key] = stamp
            matched_uids.add(feat_uid)
            report.matched += 1

        if n_feats == 0:
            report.layer_notes.append((name, "layer contains no features"))

    # Every server record that no feature claimed is a record the next
    # push will delete (the server bins whatever the payload omits).
    for uid, entry in server_index.items():
        if uid not in matched_uids:
            report.unmatched_server.append((uid, entry.get("_type", "single")))
    report.unmatched_server.sort()

    _save_stamp_cache(cache)

    QgsMessageLog.logMessage(
        f"Sync: matched {report.matched} feature(s) to {total_server} "
        f"server LOC(s); {len(report.unmatched_server)} server LOC(s) "
        f"unmatched, {report.blank_uid} feature(s) with a blank identity, "
        f"{report.unknown_uid} feature(s) unknown to the server",
        "LOC Export", Qgis.MessageLevel.Info,
    )
    return report


# ---------------------------------------------------------------------------
# Push reconciliation — what would the server delete?
#
# The push is a full replacement: `sweepDeletes` on the server bins every
# LOC in the location the payload does not reference.  The plugin used to
# predict that from `pulled_loc_ids` — the set remembered from a Pull
# earlier in the same session — which is wrong in three ways: it is empty
# when the operator never pulled (so the preview claimed zero deletions
# while binning the location), it is a stale snapshot that cannot see
# records added from the web or mobile app since the pull, and it is
# cleared by a location change or sign-out.
#
# These functions instead predict from the location's *live* contents,
# fetched immediately before the preview.  They mirror the server's
# matching rules (loc-next `plugin.service.ts`) exactly, because those
# rules differ per bucket and a loc_id-only comparison would over-report:
#
#   single_locs  → matched by unique_asset_id  (applyStandaloneSingle)
#   dual_locs    → matched by unique_asset_id  (applyStandaloneDual)
#   multiLocs    → dual origin and each stop matched by loc_id
#                  (applyRoutedDual / applyRoutedSingle)
#
# So a hand-built layer with no loc_id at all still updates the right
# standalone record, and must not be reported as a delete.
# ---------------------------------------------------------------------------

def server_loc_index(locs_data: dict) -> Dict[str, Tuple[str, str]]:
    """Return ``{loc_id: (unique_asset_id, loc_type)}`` for a location.

    Covers every LOC the server holds: standalone singles and duals, plus
    each route's dual origin and its stop singles.
    """
    index: Dict[str, Tuple[str, str]] = {}
    if not isinstance(locs_data, dict):
        return index

    for sloc in locs_data.get("singleLOCs", []):
        lid = sloc.get("loc_id", "")
        if lid:
            index[lid] = (sloc.get("unique_asset_id", ""), "single")

    for dloc in locs_data.get("dualLOCs", []):
        lid = dloc.get("loc_id", "")
        if lid:
            index[lid] = (dloc.get("unique_asset_id", ""), "dual")

    for mloc in locs_data.get("multiLoc", []):
        dual_loc = (mloc.get("dualLoc") or mloc.get("dualLOC")
                    or mloc.get("dual_loc") or {})
        lid = dual_loc.get("loc_id", "")
        if lid:
            index[lid] = (dual_loc.get("unique_asset_id", ""), "dual")
        for stop in mloc.get("Stops", mloc.get("stops", [])):
            sloc = (stop.get("singleLoc") or stop.get("singleLOC")
                    or stop.get("single_loc") or {})
            slid = sloc.get("loc_id", "")
            if slid:
                index[slid] = (sloc.get("unique_asset_id", ""), "single")

    return index


def _strip_braces(value) -> str:
    return str(value or "").strip().strip("{}")


def _route_matches(payload: dict, locs_data: dict) -> Dict[Tuple[int, int], str]:
    """The LOC each routed record of *payload* stands for when its
    ``loc_id`` is one the location does not hold, as loc-next (v1.32.1)
    matches it: the record already in the same route (by route id) with
    the same asset id, among those the payload's route does not name by
    id.  ``{(route index, -1 for the cable / stop index): LOC loc_id}``.

    The plugin mints new ids for a structure deleted and then added back,
    and LOC revives the binned records under their old ids (Brandon,
    7 Dec 2026); matched by id alone, the revived stops read as field
    captures (capture mode) or as records to delete.
    """
    index = server_loc_index(locs_data)
    routes = {}
    for m in (locs_data or {}).get("multiLoc", []) or []:
        mid = _strip_braces(m.get("id", ""))
        if mid:
            routes[mid] = m

    def member(rec: dict) -> Tuple[str, str]:
        return (_strip_braces((rec or {}).get("loc_id", "")),
                ((rec or {}).get("unique_asset_id") or "").strip())

    out: Dict[Tuple[int, int], str] = {}
    taken: set = set()
    for ri, ml in enumerate(payload.get("multiLocs", []) or []):
        live = routes.get(_strip_braces(ml.get("id", "")))
        if not live:
            continue
        dual = ml.get("dualLoc") if isinstance(ml.get("dualLoc"), dict) else {}
        stops = [(s.get("singleLoc") if isinstance(s.get("singleLoc"), dict) else {})
                 for s in ml.get("Stops", []) or []]
        named = {_strip_braces(r.get("loc_id", "")) for r in [dual, *stops]} - {""}
        ldual = (live.get("dualLoc") or live.get("dualLOC")
                 or live.get("dual_loc") or {})
        lstops = [(s.get("singleLoc") or s.get("singleLOC") or s.get("single_loc") or {})
                  for s in sorted(live.get("Stops", live.get("stops", [])) or [],
                                  key=lambda s: s.get("stopNumber", 0))]

        def held(rec: dict, ltype: str) -> bool:
            return index.get(_strip_braces(rec.get("loc_id", "")), ("", ""))[1] == ltype

        lid, uid = member(ldual)
        if dual and not held(dual, "dual") and lid and lid not in named \
                and lid not in taken and uid and uid == member(dual)[1]:
            out[(ri, -1)] = lid
            taken.add(lid)
        free = [member(s) for s in lstops]
        for si, st in enumerate(stops):
            if not st or held(st, "single"):
                continue
            uid = member(st)[1]
            hit = next((l for l, u in free
                        if l and u and u == uid and l not in named and l not in taken), None)
            if hit:
                out[(ri, si)] = hit
                taken.add(hit)
    return out


def align_route_ids(payload: dict, locs_data: dict) -> List[Tuple[str, str, str]]:
    """Give each routed record that LOC holds under another id (see
    :func:`_route_matches`) LOC's ids, so the merge, the deletion plan,
    the stamps and the pulled copies all follow the record LOC keeps.
    Returns ``(old loc_id, LOC's loc_id, asset id)`` per record changed."""
    index = server_loc_index(locs_data)
    live = {}
    for m in (locs_data or {}).get("multiLoc", []) or []:
        d = m.get("dualLoc") or m.get("dualLOC") or m.get("dual_loc") or {}
        if d.get("loc_id"):
            live[d["loc_id"]] = d
        for s in m.get("Stops", m.get("stops", [])) or []:
            sl = s.get("singleLoc") or s.get("singleLOC") or s.get("single_loc") or {}
            if sl.get("loc_id"):
                live[sl["loc_id"]] = sl
    changed = []
    multis = payload.get("multiLocs", []) or []
    for (ri, si), lid in _route_matches(payload, locs_data).items():
        ml = multis[ri]
        rec = ml["dualLoc"] if si < 0 else ml["Stops"][si]["singleLoc"]
        old = rec.get("loc_id", "")
        rec["loc_id"] = lid
        origin = (live.get(lid) or {}).get("origin_id")
        if origin:
            rec["origin_id"] = origin
        changed.append((old, lid, index.get(lid, (rec.get("unique_asset_id", ""), ""))[0]))
    return changed


def _keep_held_fields(pushed, held):
    """*pushed* fields with each blank value ("N/A", empty) replaced by the
    value *held* has for that key, at any depth (loc-next's revive rule)."""
    if not isinstance(pushed, dict) or not isinstance(held, dict):
        return pushed
    out = dict(pushed)
    for key, val in pushed.items():
        kept = held.get(key)
        if isinstance(val, dict) and isinstance(kept, dict):
            out[key] = _keep_held_fields(val, kept)
        elif ((val is None or str(val).strip() in _BLANK_FIELD_VALUES)
              and kept is not None and str(kept).strip() not in _BLANK_FIELD_VALUES):
            out[key] = kept
    return out


def fill_blank_fields(payload: dict, locs_data: dict) -> int:
    """Give each pushed record the values LOC kept where the push sent a
    blank: LOC revives a binned record with the value it held for a field
    QGIS sent "N/A" (a route stop's Duct ID), and the pulled copies taken
    from the payload must hold that value, or the next push reads it as
    changed in LOC.  Returns how many records changed."""
    live: Dict[str, dict] = {}

    def _add(rec):
        if isinstance(rec, dict) and rec.get("loc_id"):
            live[rec["loc_id"]] = rec

    for s in (locs_data or {}).get("singleLOCs", []) or []:
        _add(s)
    for d in (locs_data or {}).get("dualLOCs", []) or []:
        _add(d)
    for m in (locs_data or {}).get("multiLoc", []) or []:
        _add(m.get("dualLoc") or m.get("dualLOC") or m.get("dual_loc"))
        for s in m.get("Stops", m.get("stops", [])) or []:
            _add(s.get("singleLoc") or s.get("singleLOC") or s.get("single_loc"))

    changed = 0

    def _fill(rec):
        nonlocal changed
        held = live.get((rec or {}).get("loc_id", ""))
        if not held:
            return
        before = (rec.get("fields"), (rec.get("LOCDestination") or {}).get("destination_fields"))
        if "fields" in rec:
            rec["fields"] = _keep_held_fields(rec["fields"], held.get("fields"))
        dest = rec.get("LOCDestination")
        if isinstance(dest, dict) and "destination_fields" in dest:
            dest["destination_fields"] = _keep_held_fields(
                dest["destination_fields"],
                (held.get("LOCDestination") or {}).get("destination_fields"))
        if before != (rec.get("fields"), (rec.get("LOCDestination") or {}).get("destination_fields")):
            changed += 1

    for s in payload.get("single_locs", []) or []:
        _fill(s)
    for d in payload.get("dual_locs", []) or []:
        _fill(d)
    for m in payload.get("multiLocs", []) or []:
        _fill(m.get("dualLoc"))
        for s in m.get("Stops", []) or []:
            _fill(s.get("singleLoc"))
    return changed


def _unused_server_locs(
    payload: dict,
    locs_data: dict,
) -> List[Tuple[str, str, str]]:
    """``(loc_id, unique_asset_id, loc_type)`` of every server LOC the
    payload does not account for, following the server's matching rules
    (loc-next v1.32.1): routed cables and stops by ``loc_id``, else the
    record in the same route with the same asset id; standalone
    structures and cables by ``loc_id`` when the payload carries one the
    location holds, else by ``unique_asset_id``.
    """
    index = server_loc_index(locs_data)
    if not index:
        return []

    # The server searches by (uniqueAssetId, locType) within the location,
    # so a stop single is a legitimate match for a standalone single push.
    by_uid: Dict[Tuple[str, str], str] = {}
    for lid, (uid, ltype) in index.items():
        if uid:
            by_uid.setdefault((uid, ltype), lid)

    used: set = set()

    def standalone(lid: str, uid: str, ltype: str) -> None:
        lid = _strip_braces(lid)
        if lid and index.get(lid, ("", ""))[1] == ltype:
            used.add(lid)
            return
        hit = by_uid.get((uid or "", ltype))
        if hit:
            used.add(hit)

    for sl in payload.get("single_locs", []):
        attrs = sl.get("attributes") or {}
        standalone(attrs.get("loc_id", ""), sl.get("unique_asset_id", ""), "single")

    for dl in payload.get("dual_locs", []):
        standalone(dl.get("loc_id", ""), dl.get("unique_asset_id", ""), "dual")

    for ml in payload.get("multiLocs", []):
        dual_loc = ml.get("dualLoc", {})
        lid = _strip_braces(dual_loc.get("loc_id", "") if isinstance(dual_loc, dict) else "")
        if lid and index.get(lid, ("", ""))[1] == "dual":
            used.add(lid)
        for stop in ml.get("Stops", []):
            sloc = stop.get("singleLoc", {})
            slid = _strip_braces(sloc.get("loc_id", "") if isinstance(sloc, dict) else "")
            if slid and index.get(slid, ("", ""))[1] == "single":
                used.add(slid)
    used |= set(_route_matches(payload, locs_data).values())

    out = [(lid, uid, ltype) for lid, (uid, ltype) in index.items()
           if lid not in used]
    out.sort(key=lambda t: (t[1], t[2], t[0]))
    return out


def predict_deletions(
    payload: dict,
    locs_data: dict,
) -> List[Tuple[str, str]]:
    """Return ``(unique_asset_id, loc_type)`` for LOCs this push would bin
    in a location whose push replaces everything (no capture mode)."""
    return [(uid or "(no asset ID)", ltype)
            for _lid, uid, ltype in _unused_server_locs(payload, locs_data)]


class DeletionPlan:
    """What a push removes from LOC, and how.

    ``delete``  ``(loc_id, asset id, type)`` the user removed in QGIS — the
                prompt names them and the push task makes sure they leave
                LOC: the server bins them itself in a normal project, the
                plugin bins them in a capture-mode project, and the task
                checks afterwards either way.
    ``kept``    capture mode only: server LOCs this project has never held
                (captured in the field since the last pull).  LOC keeps them.
    ``held_back`` capture mode only: server LOCs no push can carry (see
                :func:`uncarried_loc_ids`).  LOC keeps them, and they are
                neither offered for deletion nor called field captures.
    """

    def __init__(self, delete, kept, capture_mode, known, held_back=()):
        self.delete = delete
        self.kept = kept
        self.capture_mode = capture_mode
        self.known = known
        self.held_back = list(held_back)

    @property
    def doomed(self) -> List[Tuple[str, str]]:
        return [(uid or "(no asset ID)", ltype) for _l, uid, ltype in self.delete]

    @property
    def delete_ids(self) -> List[str]:
        return [lid for lid, _u, _t in self.delete]


def plan_deletions(
    payload: dict,
    locs_data: dict,
    capture_mode: Optional[bool],
    known_ids: Optional[set],
    categories=None,
) -> DeletionPlan:
    """Split the LOCs a push leaves out into those to delete and those LOC
    keeps.

    A normal project: the push replaces the location, so everything left
    out is deleted.  A capture-mode project (loc-next M0.5, merge push):
    the server deletes nothing, so only records this project knows —
    pulled or pushed from it, *known_ids* — and that the user removed are
    deleted, by the plugin; field captures newer than the last pull stay.
    With no record of what the project knows (pulled with plugin 1.7.1 or
    older) every left-out record is listed, as before, and deleted only if
    the user confirms the list.
    """
    unused = _unused_server_locs(payload, locs_data)
    if not capture_mode:
        return DeletionPlan(unused, [], False, known_ids is not None)
    # A record the pull could not put on a mapped layer is missing from
    # every payload, whatever the user did: leaving it out is not a delete.
    # (A normal project's push replaces the location, so there the prompt
    # must still name them: the server bins whatever the push leaves out.)
    uncarried = uncarried_loc_ids(locs_data, categories)
    held_back = [u for u in unused if u[0] in uncarried]
    unused = [u for u in unused if u[0] not in uncarried]
    if known_ids is None:
        return DeletionPlan(unused, [], True, False, held_back)
    delete = [u for u in unused if u[0] in known_ids]
    kept = [u for u in unused if u[0] not in known_ids]
    return DeletionPlan(delete, kept, True, True, held_back)


def uncarried_loc_ids(locs_data: dict, categories=None) -> set:
    """loc_ids of the records LOC holds that no push from the plugin can
    carry: a record with no category (or one *categories* no longer has),
    and every record of a route whose cable has none.  The pull leaves
    such a route off the map and puts such a point on a layer no category
    is mapped to, so none of them is ever in a payload.

    *categories*: the location's category ids (any container), or None to
    check only for a missing category.
    """
    known_cats = None if categories is None else set(categories)

    def carried(rec: dict) -> bool:
        if "category" not in rec and "category_id" not in rec:
            return True     # a shape that says nothing about it: as before
        cat = rec.get("category") or rec.get("category_id") or ""
        return bool(cat) and (known_cats is None or cat in known_cats)

    out: set = set()
    if not isinstance(locs_data, dict):
        return out
    for key in ("singleLOCs", "dualLOCs"):
        for rec in locs_data.get(key, []) or []:
            if rec.get("loc_id") and not carried(rec):
                out.add(rec["loc_id"])
    for mloc in locs_data.get("multiLoc", []) or []:
        dual = (mloc.get("dualLoc") or mloc.get("dualLOC")
                or mloc.get("dual_loc") or {})
        if carried(dual):
            continue
        if dual.get("loc_id"):
            out.add(dual["loc_id"])
        for stop in mloc.get("Stops", mloc.get("stops", [])) or []:
            sloc = (stop.get("singleLoc") or stop.get("singleLOC")
                    or stop.get("single_loc") or {})
            if sloc.get("loc_id"):
                out.add(sloc["loc_id"])
    return out


def matched_loc_ids(payload: dict, locs_data: dict) -> set:
    """Every LOC the payload accounts for, by the server's matching rules:
    the records LOC keeps under these ids after the push, whatever ids
    the payload itself carries (a standalone structure matched by asset
    id, for one)."""
    index = server_loc_index(locs_data)
    return set(index) - {lid for lid, _u, _t in _unused_server_locs(payload, locs_data)}


def has_new_records(payload: dict, locs_data: dict) -> bool:
    """True when the push would create a record LOC does not hold: one
    LOC may instead revive from its bin under another id, which the
    project only learns by reading the location after the push."""
    index = server_loc_index(locs_data)
    uids = {(uid, ltype) for uid, ltype in index.values() if uid}
    matched = _route_matches(payload, locs_data)
    for sl in payload.get("single_locs", []):
        lid = _strip_braces((sl.get("attributes") or {}).get("loc_id", ""))
        if index.get(lid, ("", ""))[1] != "single" \
                and (sl.get("unique_asset_id") or "", "single") not in uids:
            return True
    for dl in payload.get("dual_locs", []):
        lid = _strip_braces(dl.get("loc_id", ""))
        if index.get(lid, ("", ""))[1] != "dual" \
                and (dl.get("unique_asset_id") or "", "dual") not in uids:
            return True
    for ri, ml in enumerate(payload.get("multiLocs", []) or []):
        dual = ml.get("dualLoc") or {}
        if index.get(_strip_braces(dual.get("loc_id", "")), ("", ""))[1] != "dual" \
                and (ri, -1) not in matched:
            return True
        for si, st in enumerate(ml.get("Stops", []) or []):
            sl = st.get("singleLoc") or {}
            if index.get(_strip_braces(sl.get("loc_id", "")), ("", ""))[1] != "single" \
                    and (ri, si) not in matched:
                return True
    return False


def payload_loc_ids(payload: dict) -> set:
    """Every loc_id a payload carries (standalone, route cables, stops)."""
    ids = set()
    for sl in payload.get("single_locs", []):
        lid = _strip_braces((sl.get("attributes") or {}).get("loc_id", ""))
        if lid:
            ids.add(lid)
    for dl in payload.get("dual_locs", []):
        lid = _strip_braces(dl.get("loc_id", ""))
        if lid:
            ids.add(lid)
    for ml in payload.get("multiLocs", []):
        dual_loc = ml.get("dualLoc") or {}
        lid = _strip_braces(dual_loc.get("loc_id", ""))
        if lid:
            ids.add(lid)
        for stop in ml.get("Stops", []):
            slid = _strip_braces((stop.get("singleLoc") or {}).get("loc_id", ""))
            if slid:
                ids.add(slid)
    return ids


# Records a project has held, per location, kept in the stamp cache file
# under its own top-level key.  A capture-mode push deletes only these.
_KNOWN_KEY = "_known_loc_ids"


def known_loc_ids(location_id: str) -> Optional[set]:
    """loc_ids this project has pulled or pushed for *location_id*, or
    None when it has never recorded any (pulled with 1.7.1 or older)."""
    if not location_id:
        return None
    ledger = _load_stamp_cache().get(_KNOWN_KEY)
    if not isinstance(ledger, dict) or location_id not in ledger:
        return None
    return set(ledger.get(location_id) or [])


def remember_loc_ids(location_id: str, ids, forget=()) -> None:
    """Add *ids* to (and drop *forget* from) the project's known records."""
    if not location_id:
        return
    cache = _load_stamp_cache()
    ledger = cache.get(_KNOWN_KEY)
    if not isinstance(ledger, dict):
        ledger = {}
    known = set(ledger.get(location_id) or [])
    known |= {i for i in ids if i}
    known -= set(forget)
    ledger[location_id] = sorted(known)
    cache[_KNOWN_KEY] = ledger
    _save_stamp_cache(cache)


def has_position(feat: QgsFeature) -> bool:
    """True when *feat* has somewhere to be pushed: a drawn geometry, or
    the position LOC holds for a pulled feature.  A row added in the
    attribute table has neither."""
    geom = feat.geometry()
    if geom is not None and not geom.isNull() and not geom.isEmpty():
        return True
    return _stored_xy(feat, "_origin_lon", "_origin_lat") is not None


def _feature_label(feat: QgsFeature, lm: LayerMapping) -> str:
    """The name a user knows *feat* by, for warnings."""
    for loc_field in ("Route ID", "Unique Asset Identifier", "Actual Asset Name"):
        qfield = lm.qgis_field_for(loc_field)
        value = _safe_value(feat, qfield) if qfield else ""
        if value:
            return value
    return f"feature {feat.id()}"


def _name_list(names: List[str], limit: int = 5) -> str:
    shown = ", ".join(names[:limit])
    if len(names) > limit:
        shown += f" and {len(names) - limit} more"
    return shown


def features_without_position(
    layer_mappings: List[LayerMapping],
) -> List[Tuple[str, List[str]]]:
    """``(layer_name, feature names)`` for mapped features with no
    geometry — rows added in the attribute table but never drawn on the
    map.  A line without geometry cannot become a route and a point has
    no coordinates, so neither is pushed."""
    project = QgsProject.instance()
    out: List[Tuple[str, List[str]]] = []
    for lm in layer_mappings:
        if not lm.enabled_for_export:
            continue
        layer = project.mapLayer(lm.layer_id)
        if not isinstance(layer, QgsVectorLayer):
            continue
        if layer.geometryType() == GEOM_LINE:
            missing = [f for f in layer.getFeatures()
                       if f.geometry() is None or f.geometry().isNull()
                       or f.geometry().isEmpty()]
        else:
            missing = [f for f in layer.getFeatures() if not has_position(f)]
        if missing:
            out.append((lm.layer_name or layer.name(),
                        [_feature_label(f, lm) for f in missing]))
    return out


def audit_export_coverage(
    layer_mappings: List[LayerMapping],
    categories: Dict[str, Category],
    routes: Optional[List[Route]] = None,
) -> List[Tuple[str, int, str]]:
    """Report mapped layers whose features cannot reach the push payload.

    ``build_payload`` walks layers forward and silently skips any it
    cannot turn into payload entries — most notably a layer whose
    category is missing from the category cache, which is what a LOC in
    the "Uncategorised" group pulls down as (the server sends
    ``category: null``, so the layer is created with an empty
    ``category_id``).  Those features are dropped from the payload, and
    because absence *is* the delete, the server then bins them.

    Within a layer that does reach the payload, two kinds of feature
    still do not: features with no geometry (rows added in the attribute
    table), and — given the generated *routes* — cable lines drawn after
    routes were last generated, since a push sends the generated routes,
    not the line layer.

    Returns ``(layer_name, feature_count, reason)`` for each affected
    layer that actually holds features.
    """
    project = QgsProject.instance()
    problems: List[Tuple[str, int, str]] = []
    unplaced = dict(features_without_position(layer_mappings))
    in_routes = ({(r.line_layer_id, r.line_feature_id) for r in routes}
                 if routes else None)

    for lm in layer_mappings:
        layer = project.mapLayer(lm.layer_id)
        if not isinstance(layer, QgsVectorLayer):
            continue

        n = layer.featureCount()
        if n <= 0:
            continue
        name = lm.layer_name or layer.name()

        if not lm.enabled_for_export:
            problems.append(
                (name, n, "'Create in LOC' is switched off for this layer")
            )
            continue
        if not lm.category_id:
            problems.append(
                (name, n, "no LOC category is mapped to this layer")
            )
            continue

        cat = categories.get(lm.category_id)
        if cat is None:
            problems.append((
                name, n,
                "its LOC category no longer exists (assets pulled from the "
                "Uncategorised group land here). Give them a category in "
                "LOC, then pull again.",
            ))
            continue

        is_point = layer.geometryType() == GEOM_POINT
        if is_point and not cat.is_single:
            problems.append((
                name, n,
                f"it is a point layer but '{cat.name}' is a dual category, "
                "so its features are only pushed as route stops",
            ))
            continue

        names = unplaced.get(name, [])
        if names:
            problems.append((
                name, len(names),
                f"no geometry: {_name_list(names)}. Rows added in the "
                "attribute table are not drawn on the map; draw them, "
                "then generate routes again",
            ))

        if (in_routes is not None and layer.geometryType() == GEOM_LINE
                and lm.include_in_routes and cat.is_dual):
            new_lines = [
                _feature_label(f, lm) for f in layer.getFeatures()
                if (lm.layer_id, f.id()) not in in_routes
                and f.geometry() is not None and not f.geometry().isNull()
                and not f.geometry().isEmpty()
            ]
            if new_lines:
                problems.append((
                    name, len(new_lines),
                    f"not in the generated routes: {_name_list(new_lines)}. "
                    "They were drawn after routes were last generated; "
                    "click Generate Route Labels, then push again",
                ))

    return problems


# ---------------------------------------------------------------------------
# Stamp cache — sidecar JSON stored next to the QGIS project file
# (e.g. MyProject.qgz → MyProject_loc_stamps.json)
#
# Structure:  { location_id: { key: { field: value } } }
# Scoped by location_id so stamps from Location A don't leak into Location B.
#
# Keys identify the *asset*, not the QGIS feature:
#     "asset|<category_id>|<asset id>"
# where the asset id is the feature's mapped Route ID (lines) or Unique
# Asset Identifier / Actual Asset Name (points).  This survives re-created
# and pulled layers and Shapefile FID renumbering, which the old
# "layer_source:fid" keys did not.  Features with no asset id, or one that
# several features share, keep a "layer_source:fid" key so two features
# can never share one LOC record.  Old-format entries are upgraded by
# _migrate_stamps on the next push.
# ---------------------------------------------------------------------------

_ASSET_KEY_PREFIX = "asset|"

# layer_id → (category_id, candidate identity fields), set from mappings
_layer_identity: Dict[str, Tuple[str, List[str]]] = {}
_live_asset_keys: set = set()        # asset keys some current feature has
_ambiguous_asset_keys: set = set()   # ...and that several features share
_key_memo: Dict[Tuple[str, int], str] = {}


def set_layer_mappings(layer_mappings: List[LayerMapping]) -> None:
    """Tell the stamp cache which field identifies each mapped layer's assets.

    Called whenever mappings change (mapping dialog, pull) and at the start
    of every push/sync.  Asset ids used by more than one feature of a
    category are recorded as ambiguous and fall back to per-feature keys.
    """
    _layer_identity.clear()
    _live_asset_keys.clear()
    _ambiguous_asset_keys.clear()
    _key_memo.clear()
    project = QgsProject.instance()
    seen: Dict[str, int] = {}
    for lm in layer_mappings:
        if not lm.category_id:
            continue
        layer = project.mapLayer(lm.layer_id)
        if not isinstance(layer, QgsVectorLayer):
            continue
        if layer.geometryType() == GEOM_LINE:
            fields = [lm.qgis_field_for("Route ID")]
        else:
            fields = [lm.qgis_field_for("Unique Asset Identifier"),
                      lm.qgis_field_for("Actual Asset Name")]
        fields.append(lm.first_mapped_qgis_field())
        fields = [f for f in dict.fromkeys(fields) if f]
        if not fields:
            continue
        _layer_identity[lm.layer_id] = (lm.category_id, fields)
        for feat in layer.getFeatures():
            key = _asset_key_for(layer, feat)
            if key:
                seen[key] = seen.get(key, 0) + 1
    _live_asset_keys.update(seen)
    _ambiguous_asset_keys.update(k for k, n in seen.items() if n > 1)

_stamp_cache: Optional[Dict[str, dict]] = None  # full file contents
_stamp_cache_path: Optional[_pathlib.Path] = None  # resolved per-project
_active_location_id: str = ""  # set by build_payload / stamp_ids_after_push


def _get_stamp_cache_path() -> Optional[_pathlib.Path]:
    """Return the stamp cache path derived from the current QGIS project file.

    Returns None if the project hasn't been saved yet.
    """
    global _stamp_cache_path, _stamp_cache
    project_path = QgsProject.instance().absoluteFilePath()
    if not project_path:
        if _stamp_cache_path is not None:
            # Switched to an unsaved project — drop the previous
            # project's stamps rather than serving them here.
            _stamp_cache = None
            _stamp_cache_path = None
        return None
    p = _pathlib.Path(project_path)
    new_path = p.parent / f"{p.stem}_loc_stamps.json"
    if _stamp_cache_path != new_path:
        # Project changed — invalidate in-memory cache
        _stamp_cache = None
        _stamp_cache_path = new_path
    return new_path


def _asset_key_for(layer: QgsVectorLayer, feat: QgsFeature) -> str:
    """``asset|<category>|<asset id>`` for a feature, or '' if it has none."""
    ident = _layer_identity.get(layer.id())
    if not ident:
        return ""
    category_id, fields = ident
    for field_name in fields:
        try:
            val = feat.attribute(field_name)
        except (KeyError, RuntimeError):
            continue
        if val is None:
            continue
        text = str(val).strip()
        if text and text != "NULL":
            return f"{_ASSET_KEY_PREFIX}{category_id}|{text}"
    return ""


def _stamp_cache_key(layer: QgsVectorLayer, fid: int) -> str:
    """Cache key for a feature: its asset key where it has a unique asset
    id, otherwise the per-feature ``layer_source:fid`` key."""
    memo = (layer.id(), fid)
    if memo in _key_memo:
        return _key_memo[memo]
    key = ""
    if layer.id() in _layer_identity:
        feat = layer.getFeature(fid)
        if feat.isValid():
            key = _asset_key_for(layer, feat)
            if key in _ambiguous_asset_keys:
                key = ""
    if not key:
        key = _feature_key(layer, fid)
    _follow_feature(layer, fid, key)
    _key_memo[memo] = key
    return key


def _feature_key(layer: QgsVectorLayer, fid: int) -> str:
    return f"{layer.source()}:{fid}"


def _follow_feature(layer: QgsVectorLayer, fid: int, key: str) -> None:
    """Re-file a saved entry under *key* when it was stamped on this very
    feature under another key.

    The asset key follows the feature's Route ID / Unique Asset
    Identifier, so correcting that value after a push would otherwise
    orphan the saved IDs and the next push would delete the record (and
    every stop under it) and create it afresh.  Entries record the
    feature they were stamped on (``_feature_key``); when the current
    key is unknown but that feature's entry exists, the entry moves.  It
    stays put when another feature now holds its asset id — unless that
    id is shared (a copy-pasted structure), where the original keeps its
    record under a per-feature key and the copy starts fresh.
    """
    if not _active_location_id:
        return
    loc_stamps = _load_stamp_cache().get(_active_location_id)
    if not loc_stamps or key in loc_stamps:
        return
    feature_key = _feature_key(layer, fid)
    old_key = next((k for k, e in loc_stamps.items()
                    if isinstance(e, dict) and e.get("_feature_key") == feature_key
                    and k != feature_key), "")
    if not old_key:
        return
    if old_key in _live_asset_keys and old_key not in _ambiguous_asset_keys:
        return
    loc_stamps[key] = loc_stamps.pop(old_key)
    _save_stamp_cache(_load_stamp_cache())
    QgsMessageLog.logMessage(
        f"Saved LOC IDs follow the edited asset id: {old_key} -> {key}",
        "LOC Export", Qgis.MessageLevel.Info,
    )


def _migrate_stamps(
    routes: List["Route"],
    layer_mappings: List[LayerMapping],
    location_id: str,
) -> int:
    """Upgrade old ``layer_source:fid`` entries to asset keys.

    Each old entry is matched to a current feature — by its layer and
    feature id when that layer is still in the project, otherwise by the
    asset id the entry recorded (``_unique_asset_id`` / ``_route_name``),
    within one category only — and moved to that feature's asset key.
    Entries that match nothing, or more than one feature, stay as they
    are.  Returns the number of entries upgraded.
    """
    cache = _load_stamp_cache()
    loc_stamps = cache.get(location_id)
    if not loc_stamps:
        return 0

    legacy = [k for k in loc_stamps if not k.startswith(_ASSET_KEY_PREFIX)]
    if not legacy:
        return 0

    project = QgsProject.instance()
    layers_by_source: Dict[str, QgsVectorLayer] = {}
    by_asset_id: Dict[str, List[str]] = {}   # raw asset id → asset keys
    for layer_id in _layer_identity:
        layer = project.mapLayer(layer_id)
        if not isinstance(layer, QgsVectorLayer):
            continue
        layers_by_source[layer.source()] = layer
        for feat in layer.getFeatures():
            key = _asset_key_for(layer, feat)
            if key and key not in _ambiguous_asset_keys:
                by_asset_id.setdefault(key.split("|", 2)[2], []).append(key)

    upgraded = 0
    for old_key in legacy:
        entry = loc_stamps.get(old_key)
        if entry is None:
            upgraded += 1      # re-filed by _follow_feature meanwhile
            continue
        new_key = ""
        source, _, fid_text = old_key.rpartition(":")
        asset_id = entry.get("_unique_asset_id") or entry.get("_route_name") or ""
        layer = layers_by_source.get(source)
        if layer is not None and fid_text.lstrip("-").isdigit():
            candidate = _stamp_cache_key(layer, int(fid_text))
            # The fid only identifies the feature while the entry's own
            # asset name agrees: a Shapefile renumbered since the 1.6.x
            # push puts another asset under that fid.
            if candidate.startswith(_ASSET_KEY_PREFIX) and (
                    not asset_id
                    or candidate.split("|", 2)[2].lower() == asset_id.strip().lower()):
                new_key = candidate
        if not new_key:
            matches = by_asset_id.get(asset_id, [])
            if len(matches) == 1:
                new_key = matches[0]
        if new_key and new_key not in loc_stamps:
            loc_stamps[new_key] = entry
            del loc_stamps[old_key]
            upgraded += 1

    if upgraded:
        _save_stamp_cache(cache)
        QgsMessageLog.logMessage(
            f"Upgraded {upgraded} saved LOC ID entries to asset keys",
            "LOC Export", Qgis.MessageLevel.Info,
        )
    return upgraded


def _load_stamp_cache() -> Dict[str, dict]:
    """Load the full stamp cache from disk (or return the in-memory copy)."""
    global _stamp_cache
    # Resolve the path first: it drops the in-memory copy when another
    # project has been opened since it was loaded.
    path = _get_stamp_cache_path()
    if _stamp_cache is not None:
        return _stamp_cache
    if path is not None and path.exists():
        try:
            _stamp_cache = _json.loads(path.read_text("utf-8"))
            if not isinstance(_stamp_cache, dict):
                _stamp_cache = {}
        except Exception:
            _stamp_cache = {}
    else:
        _stamp_cache = {}
    return _stamp_cache


def _save_stamp_cache(cache: Dict[str, dict]) -> None:
    """Persist the stamp cache to disk next to the project file."""
    global _stamp_cache
    # Resolve the path before keeping *cache*: resolving can reset the
    # in-memory copy, which used to discard the cache just assigned.
    path = _get_stamp_cache_path()
    _stamp_cache = cache
    if path is None:
        QgsMessageLog.logMessage(
            "Cannot save stamp cache: QGIS project not saved yet. "
            "Save the project first so LOC IDs persist across sessions.",
            "LOC Export", Qgis.MessageLevel.Warning,
        )
        return
    try:
        path.write_text(
            _json.dumps(cache, default=str), "utf-8",
        )
    except Exception as exc:
        QgsMessageLog.logMessage(
            f"Failed to save stamp cache: {exc}",
            "LOC Export", Qgis.MessageLevel.Warning,
        )


def _get_stamp_value(layer: QgsVectorLayer, fid: int,
                     field_name: str) -> str:
    """Look up a stamped value from the sidecar cache for the active location."""
    if not _active_location_id:
        return ""
    cache = _load_stamp_cache()
    loc_stamps = cache.get(_active_location_id, {})
    key = _stamp_cache_key(layer, fid)
    entry = loc_stamps.get(key, {})
    return entry.get(field_name, "")


def validate_payload(
    payload: dict,
    expected_stop_counts: Optional[Dict[str, int]] = None,
    counts_authoritative: bool = False,
) -> list:
    """Preflight invariant validation before push.

    Checks structural correctness only — no size-based limits.

    Returns a list of ``(level, message)`` tuples:
    - ``"error"``   → blocks push
    - ``"warning"`` → logged, user may proceed

    Parameters
    ----------
    payload : dict
        The push payload from ``build_payload()``.
    expected_stop_counts : dict, optional
        ``{multiLoc_id: expected_stop_count}`` from pulled data.
        When provided, verifies that per-route stop counts were
        preserved on a pull→push round-trip (no regeneration).
    counts_authoritative : bool
        If *True*, stop-count mismatches are hard errors (source is
        raw multiLoc data with ghost-stop filtering).
        If *False*, they are warnings only (source is derived layer
        attributes which may not match export counting rules).
    """
    issues: list = []
    multi = payload.get("multiLocs", [])

    # Invariant 1: A stop singleLoc.loc_id may belong to exactly ONE
    # multiLoc route (no duplicates across routes).
    seen_loc_ids: dict = {}
    for ml in multi:
        name = ml.get("multiName", "?")
        for stop in ml.get("Stops", []):
            sl = stop.get("singleLoc", {})
            lid = sl.get("loc_id", "")
            if not lid:
                continue
            if lid in seen_loc_ids:
                issues.append((
                    "error",
                    f"Duplicate stop loc_id {lid[:12]}... "
                    f"in routes '{seen_loc_ids[lid]}' and '{name}'",
                ))
            else:
                seen_loc_ids[lid] = name

    # Invariant 2: Stop ordering must be deterministic and sequential
    # (stopNumber = 1, 2, ..., N with no gaps).
    for ml in multi:
        name = ml.get("multiName", "?")
        stops = ml.get("Stops", [])
        numbers = [s.get("stopNumber", 0) for s in stops]
        expected_seq = list(range(1, len(stops) + 1))
        if numbers != expected_seq:
            issues.append((
                "error",
                f"Route '{name}' has non-sequential stop ordering: "
                f"{numbers} (expected {expected_seq})",
            ))

    # Invariant 3: On pull→push with no regeneration, per-route stop
    # counts must remain unchanged — except for stops build_payload
    # dropped because their point feature was deleted (an intentional
    # delete, not accidental loss).
    if expected_stop_counts:
        stale_drops = payload.get("_stale_stop_drops", {})
        level = "error" if counts_authoritative else "warning"
        for ml in multi:
            mid = ml.get("id", "")
            name = ml.get("multiName", "?")
            if mid and mid in expected_stop_counts:
                expected_n = (expected_stop_counts[mid]
                              - stale_drops.get(mid, 0))
                actual_n = len(ml.get("Stops", []))
                if actual_n != expected_n:
                    issues.append((
                        level,
                        f"Route '{name}' stop count changed: "
                        f"expected {expected_n} (from pull), got {actual_n}.",
                    ))

    # Invariant 4: multiLoc.id and dualLoc.loc_id must be non-empty
    # (required for server to identify updates vs creates).
    for ml in multi:
        name = ml.get("multiName", "?")
        if not ml.get("id"):
            issues.append((
                "warning",
                f"Route '{name}' has no multiLoc ID — "
                f"server will treat this as a new route.",
            ))
        dl = ml.get("dualLoc", {})
        if not dl.get("loc_id"):
            issues.append((
                "error",
                f"Route '{name}' dualLoc is missing loc_id.",
            ))

    for dl in payload.get("dual_locs", []):
        uid = dl.get("unique_asset_id", "?")
        if not dl.get("loc_id"):
            issues.append((
                "error",
                f"Standalone dual LOC '{uid}' is missing loc_id.",
            ))

    # Invariant 5: Standalone singleLOC unique_asset_id values must be
    # unique.  The server silently deduplicates by this key — duplicates
    # cause entries to be dropped without error.
    sloc_uid_counts: dict = {}
    for sl in payload.get("single_locs", []):
        uid = sl.get("unique_asset_id", "")
        if uid:
            sloc_uid_counts[uid] = sloc_uid_counts.get(uid, 0) + 1
    for uid, count in sloc_uid_counts.items():
        if count > 1:
            issues.append((
                "warning",
                f"Standalone single LOC unique_asset_id '{uid}' is used "
                f"by {count} features — the server will keep only one and "
                f"silently drop the other {count - 1}. Check your Unique "
                f"Asset Identifier mapping / attribute values.",
            ))

    return issues


def extract_expected_stop_counts(
    routes: List[Route],
) -> Dict[str, int]:
    """Build a map of ``{multiLoc_id: expected_stop_count}`` from routes.

    Reads the ``_multi_id`` and ``_stop_ids`` hidden attributes on
    pulled line features to determine the original stop counts.
    Only routes with pulled IDs are included.
    """
    project = QgsProject.instance()
    result: Dict[str, int] = {}
    for route in routes:
        feat = _get_feature(project, route.line_layer_id,
                            route.line_feature_id)
        if feat is None:
            continue
        multi_id = _safe_value(feat, "_multi_id")
        raw_stop_ids = _safe_value(feat, "_stop_ids")
        if multi_id and raw_stop_ids:
            result[multi_id] = len(
                [s for s in raw_stop_ids.split(",") if s]
            )
    return result


def log_payload_metrics(payload: dict) -> str:
    """Return a human-readable summary of payload metrics for logging.

    Includes counts, per-route stop breakdown, payload byte-size,
    and duplicate stop loc_id detection.
    """
    multi = payload.get("multiLocs", [])
    dual = payload.get("dual_locs", [])
    single = payload.get("single_locs", [])

    lines = [
        "Push payload metrics:",
        f"  multiLocs: {len(multi)}",
        f"  dual_locs: {len(dual)}",
        f"  single_locs: {len(single)}",
    ]

    total_stops = 0
    for ml in multi:
        name = ml.get("multiName", "?")
        n_stops = len(ml.get("Stops", []))
        total_stops += n_stops
        lines.append(f"  Route '{name}': {n_stops} stop(s)")
    lines.append(f"  Total stops: {total_stops}")

    # Payload size
    payload_bytes = len(_json.dumps(payload, default=str).encode())
    lines.append(f"  Payload size: {payload_bytes / 1024:.1f} KB")

    # Duplicate stop loc_ids
    all_stop_lids: list = []
    for ml in multi:
        for stop in ml.get("Stops", []):
            sl = stop.get("singleLoc", {})
            lid = sl.get("loc_id", "")
            if lid:
                all_stop_lids.append(lid)
    n_dups = len(all_stop_lids) - len(set(all_stop_lids))
    if n_dups:
        lines.append(f"  DUPLICATE stop loc_ids: {n_dups}")

    return "\n".join(lines)


# ------------------------------------------------------------------
# Dual LOC object builder
# ------------------------------------------------------------------

def _build_dual_loc_obj(
    route: Route,
    line_feature: Optional[QgsFeature],
    mapping: LayerMapping,
    category: Optional[Category],
    origin_xy: Tuple[float, float],
    dest_xy: Tuple[float, float],
    location_id: str,
    user_id: str,
    now: str,
) -> dict:
    """Build one dualLoc object (used in both multiLocs and dual_locs)."""
    # Fast path: use raw server JSON as base for round-trip fidelity
    raw = _get_raw_json(line_feature, "_dloc_json")
    if raw is not None:
        return _patch_dual_loc(raw, route, line_feature, mapping, category,
                               origin_xy, dest_xy, now, location_id)

    loc_id = _get_tracking_id(line_feature, "_loc_id")
    origin_id = _get_tracking_id(line_feature, "_origin_id")
    dest_id = _get_tracking_id(line_feature, "_dest_id")

    # Preserve timestamps from stamp cache so server skips reprocessing
    # unchanged entries.  Fresh `now` only for genuinely new entries.
    cached_ca = _safe_value(line_feature, "_createdAt") if line_feature else ""
    cached_ua = _safe_value(line_feature, "_updatedAt") if line_feature else ""
    cached_dca = _safe_value(line_feature, "_dest_createdAt") if line_feature else ""
    cached_dua = _safe_value(line_feature, "_dest_updatedAt") if line_feature else ""

    # Numbered fields for origin side
    # Top-level keys are field_N; sub-dict uses human-readable names.
    cat_fields = category.fields if category else []
    origin_top, origin_sub = _numbered_fields(
        cat_fields, mapping.field_mappings, line_feature,
        _DUAL_ORIGIN_KNOWN, top_prefix="field",
    )

    # Numbered fields for destination side
    # Top-level keys are destination_field_N; sub-dict uses human-readable names.
    cat_dest_fields = category.destination_fields if category else []
    dest_top, dest_sub = _numbered_fields(
        cat_dest_fields, mapping.field_mappings, line_feature,
        _DUAL_DEST_KNOWN, top_prefix="destination_field",
    )

    # Resolve unique_asset_id from mapped "Route ID" field, fallback to route name
    route_id_qfield = mapping.qgis_field_for("Route ID")
    unique_asset_id = ""
    if route_id_qfield and line_feature is not None:
        unique_asset_id = _safe_value(line_feature, route_id_qfield)
    if not unique_asset_id:
        unique_asset_id = route.line_name

    # Resolve actual_asset_name from mapped "Actual Asset Name" field
    aan_qfield = mapping.qgis_field_for("Actual Asset Name")
    actual_asset_name = ""
    if aan_qfield and line_feature is not None:
        actual_asset_name = _safe_value(line_feature, aan_qfield)
    if not actual_asset_name:
        # Unmatched routes have no origin structure — fall back to the
        # line name so the asset is identifiable in LOC.
        actual_asset_name = route.origin or route.line_name

    # Resolve destination from mapped "Destination" field
    dest_qfield = mapping.qgis_field_for("Destination")
    destination = ""
    if dest_qfield and line_feature is not None:
        destination = _safe_value(line_feature, dest_qfield)
    if not destination:
        destination = route.destination

    # Bump timestamps if field values changed since last push
    cached_hash = _safe_value(line_feature, "_fields_hash") if line_feature else ""
    if cached_hash:
        current_hash = _fields_fingerprint(
            origin_sub, dest_sub,
            unique_asset_id, actual_asset_name, destination,
        )
        if current_hash != cached_hash:
            cached_ua = now
            cached_dua = now

    # `origin_status`, `notes` and `transaction_id` are deliberately absent —
    # see the module-level "OMITTED PLUGIN-WRITABLE KEYS" note.
    entry = {
        "loc_id": loc_id,
        "unique_asset_id": unique_asset_id,
        "origin_id": origin_id,
        "actual_asset_name": actual_asset_name,
        "is_flagged": False,
        "notes_history": [],
        "imageNotes": [],
        "audioNotes": [],
        "videoNotes": [],
        "LOC_type": "dual",
        "category": mapping.category_id,
        "fields": origin_sub,
        "hard_lock": 0,
        "origin_longitude": origin_xy[0],
        "origin_latitude": origin_xy[1],
        "createdAt": cached_ca or now,
        "updatedAt": cached_ua or now,
        "location_id": location_id,
        "user_id": user_id,
        "LOCDestination": {
            "destination_id": dest_id,
            "loc_id": loc_id,
            "destination": destination,
            "longitude": dest_xy[0],
            "latitude": dest_xy[1],
            "hard_lock": 0,
            "destination_fields": dest_sub,
            "createdAt": cached_dca or now,
            "updatedAt": cached_dua or now,
        },
        "category_name": mapping.category_name,
        "category_type": "dual",
    }

    # Merge numbered top-level field keys
    entry.update(origin_top)
    entry["LOCDestination"].update(dest_top)

    return entry


# ------------------------------------------------------------------
# Stop identity
# ------------------------------------------------------------------

def _stop_identity(
    stop: Stop,
    pt_feature: Optional[QgsFeature],
    pt_mapping: Optional[LayerMapping],
    route_uid: str,
) -> Tuple[str, str]:
    """Return ``(unique_asset_id, actual_asset_name)`` for a route stop.

    The reviewed label wins: it carries the naming convention
    (``<LineName>_<Structure>`` with ``_IN``/``_OUT`` for ingress/egress
    pairs) plus any rename the user made in the review dialog.  Without
    it, an IN/OUT pair pushes as two LOCs with the same identity and the
    server disambiguates the second with a bare ``_<stopNumber>`` suffix,
    so neither the pairing nor the rename is visible in LOC.

    The route prefix is only added when the label does not already start
    with it — labels generated from the line name usually do, but a
    mapped "Route ID" that differs from the line name still needs it to
    stay unique across routes.

    Falls back to the POINT feature's mapped identity (never the line
    feature — all stops on a route share one line feature, so that would
    give every stop the same identity).
    """
    label = stop.display_name or stop.original_name
    if label:
        if route_uid and not label.startswith(f"{route_uid}_"):
            return f"{route_uid}_{label}", label
        return label, label

    pt_uid_qfield = pt_mapping.qgis_field_for("Unique Asset Identifier") if pt_mapping else ""
    asset_uid = _safe_value(pt_feature, pt_uid_qfield) if pt_uid_qfield and pt_feature else ""
    pt_aan_qfield = pt_mapping.qgis_field_for("Actual Asset Name") if pt_mapping else ""
    actual_asset_name = _safe_value(pt_feature, pt_aan_qfield) if pt_aan_qfield and pt_feature else ""
    if not asset_uid:
        asset_uid = actual_asset_name
    if not actual_asset_name:
        actual_asset_name = asset_uid

    unique_asset_id = f"{route_uid}_{asset_uid}" if route_uid else asset_uid
    return unique_asset_id, actual_asset_name


# ------------------------------------------------------------------
# Single LOC object builder  (stop within a multiLoc)
# ------------------------------------------------------------------

def _build_single_loc_obj(
    stop: Stop,
    route: Route,
    pt_feature: Optional[QgsFeature],
    pt_mapping: Optional[LayerMapping],
    stop_category: Optional[Category],
    line_mapping: LayerMapping,
    line_feature: Optional[QgsFeature],
    route_uid: str,
    pt_xy: Tuple[float, float],
    stop_number: int,
    location_id: str,
    user_id: str,
    now: str,
    stop_id_map: Optional[Dict[Tuple[float, float], list]] = None,
) -> dict:
    """Build one singleLoc object for a stop inside a multiLoc.

    Uses the *stop category* (chosen on the line layer mapping) rather
    than the point layer's own category, so stops are distinct from
    standalone single LOCs for the same physical asset.

    Field values are read from the LINE feature via stop_field_mappings.
    Identity (uid/name) comes from the reviewed label or the point
    layer's mapping, never from stop_field_mappings — see _stop_identity.

    If *stop_id_map* is provided (from a pulled line feature's
    ``_stop_loc_ids`` attribute), original server IDs and exact
    coordinates are reused for stops — preserving audit history and
    avoiding precision drift on round-trip.
    """
    # Try to reuse server IDs + exact coords from pulled stop data
    loc_id = ""
    origin_id = ""
    exact_lon = 0.0
    exact_lat = 0.0
    matched_stop_id = ""
    matched_created_at = ""
    matched_updated_at = ""
    orig_stop_num = 0
    if stop_id_map:
        coord_key = (round(pt_xy[0], 8), round(pt_xy[1], 8))
        id_list = stop_id_map.get(coord_key)
        if id_list:
            entry = id_list.pop(0)
            loc_id = entry[0]
            origin_id = entry[1] if len(entry) > 1 else ""
            exact_lon = entry[2] if len(entry) > 2 else 0.0
            exact_lat = entry[3] if len(entry) > 3 else 0.0
            matched_stop_id = entry[4] if len(entry) > 4 else ""
            matched_created_at = entry[5] if len(entry) > 5 else ""
            matched_updated_at = entry[6] if len(entry) > 6 else ""
            orig_stop_num = entry[7] if len(entry) > 7 else 0
    if not loc_id:
        loc_id = str(uuid4())
    if not origin_id:
        origin_id = str(uuid4())
    # Use exact server coordinates if available, else point feature
    if exact_lon and exact_lat:
        pt_xy = (exact_lon, exact_lat)

    # Stop category comes from the line layer's mapping
    cat_id = stop_category.category_id if stop_category else ""
    cat_name = stop_category.name if stop_category else ""
    cat_fields = stop_category.fields if stop_category else []

    # Numbered fields — use stop category fields + stop_field_mappings,
    # reading values from the LINE feature.
    # Stop singleLocs are singleLOC objects — use named keys like
    # standalone singleLOCs (server processes them the same way).
    stop_fm = line_mapping.stop_field_mappings
    top_fields, sub_fields = _numbered_fields(
        cat_fields, stop_fm, line_feature,
        _SINGLE_KNOWN | _DUAL_ORIGIN_KNOWN, top_prefix="field",
    )

    unique_asset_id, actual_asset_name = _stop_identity(
        stop, pt_feature, pt_mapping, route_uid,
    )

    # `origin_status`, `notes` and `transaction_id` are deliberately absent —
    # see the module-level "OMITTED PLUGIN-WRITABLE KEYS" note.
    entry = {
        "loc_id": loc_id,
        "unique_asset_id": unique_asset_id,
        "origin_id": origin_id,
        "actual_asset_name": actual_asset_name,
        "is_flagged": False,
        "notes_history": [],
        "imageNotes": [],
        "audioNotes": [],
        "videoNotes": [],
        "LOC_type": "single",
        "category": cat_id,
        "fields": sub_fields,
        "hard_lock": 0,
        "origin_longitude": pt_xy[0],
        "origin_latitude": pt_xy[1],
        "createdAt": matched_created_at or now,
        # Bump updatedAt when stopNumber changed (signals server to reprocess)
        "updatedAt": (now if (orig_stop_num and orig_stop_num != stop_number)
                      else (matched_updated_at or now)),
        "location_id": location_id,
        "user_id": user_id,
        "category_name": cat_name,
        "category_type": "single",
        "name": f"Stop_{stop_number}_{route.line_name}",
    }

    # Merge numbered top-level field keys
    entry.update(top_fields)

    # Stash matched stop_id for caller (stripped before sending to server)
    if matched_stop_id:
        entry["_matched_stop_id"] = matched_stop_id

    return entry


# ------------------------------------------------------------------
# Standalone single LOCs  (point features not part of a route)
# ------------------------------------------------------------------

def _build_standalone_single_locs(
    project: QgsProject,
    layer_mappings: List[LayerMapping],
    categories: Dict[str, Category],
    transforms: Dict[str, Optional[QgsCoordinateTransform]],
    location_id: str,
    user_id: str,
    now: str,
) -> Tuple[List[dict], List[dict]]:
    """Build single_locs entries for every feature in point layers
    mapped to single-type categories.

    Returns (entries, feature_map).
    """
    entries: List[dict] = []
    fmap: List[dict] = []

    for lm in layer_mappings:
        if not lm.enabled_for_export:
            continue

        cat = categories.get(lm.category_id)
        if not cat or not cat.is_single:
            continue

        layer = project.mapLayer(lm.layer_id)
        if not isinstance(layer, QgsVectorLayer):
            continue

        # Only point layers
        if layer.geometryType() != GEOM_POINT:
            continue

        cat_fields = cat.fields
        uid_qfield = lm.qgis_field_for("Unique Asset Identifier")
        name_qfield = lm.qgis_field_for("Actual Asset Name")
        fallback_qfield = lm.first_mapped_qgis_field()

        _set_current_layer(layer)
        for feat in layer.getFeatures():
            if not feat.isValid():
                continue
            if not has_position(feat):
                # A row added in the attribute table: no geometry and no
                # position from LOC.  It pushed at 0,0; the pre-push
                # audit names it instead (features_without_position).
                continue

            pt_xy = _point_wgs84(feat, lm.layer_id, transforms)

            # Fast path: use raw server JSON as base for round-trip fidelity
            raw_sloc = _get_raw_json(feat, "_sloc_json")
            if raw_sloc is not None:
                result = _patch_standalone_sloc(
                    raw_sloc, feat, lm, cat_fields, pt_xy, now,
                    location_id,
                )
                # Always include in payload — server deletes LOCs not
                # present in the push.  updatedAt is preserved from raw
                # JSON so the server won't reprocess unchanged entries.
                entries.append(result)
                fmap.append({"layer_id": lm.layer_id, "feature_id": feat.id(),
                             "type": "single", "index": len(entries) - 1})
                continue

            unique_asset_id = _safe_value(feat, uid_qfield) if uid_qfield else ""
            actual_asset_name = _safe_value(feat, name_qfield) if name_qfield else ""
            # Fallback: use first mapped field value, then feature ID
            if not unique_asset_id:
                fb = _safe_value(feat, fallback_qfield) if fallback_qfield else ""
                unique_asset_id = actual_asset_name or fb or f"Feature_{feat.id()}"
            if not actual_asset_name:
                actual_asset_name = unique_asset_id

            top_fields, sub_fields = _numbered_fields(
                cat_fields, lm.field_mappings, feat,
                _SINGLE_KNOWN | _DUAL_ORIGIN_KNOWN, top_prefix="field",
            )

            loc_id = _get_tracking_id(feat, "_loc_id")
            origin_id = _get_tracking_id(feat, "_origin_id")
            sl_ca = _safe_value(feat, "_createdAt") or now
            sl_ua = _safe_value(feat, "_updatedAt") or now
            wrapper_id = _safe_value(feat, "_wrapper_id") or str(uuid4())

            # Bump timestamp if field values changed since last push
            cached_hash = _safe_value(feat, "_fields_hash")
            if cached_hash:
                current_hash = _fields_fingerprint(
                    sub_fields, unique_asset_id, actual_asset_name,
                )
                if current_hash != cached_hash:
                    sl_ua = now

            # Minimal attributes matching the old plugin's format.
            # Server processes single_locs through a separate code path
            # that expects "category_id" (not "category") and a lean
            # attribute set.
            # `origin_status` and `notes` are deliberately absent — see the
            # module-level "OMITTED PLUGIN-WRITABLE KEYS" note.
            attrs = {
                "loc_id": loc_id,
                "origin_id": origin_id,
                "is_flagged": False,
                "LOC_type": "single",
                "fields": sub_fields,
                "origin_longitude": pt_xy[0],
                "origin_latitude": pt_xy[1],
                "category_id": lm.category_id,
                "category_name": lm.category_name,
                "category_type": "single",
                "createdAt": sl_ca,
                "updatedAt": sl_ua,
            }
            attrs.update(top_fields)

            entries.append({
                "id": wrapper_id,
                "category": lm.category_id,
                "coordinates": [pt_xy[0], pt_xy[1]],
                "unique_asset_id": unique_asset_id,
                "actual_asset_name": actual_asset_name,
                "name": actual_asset_name,
                "fields": sub_fields,
                "attributes": attrs,
            })
            fmap.append({"layer_id": lm.layer_id, "feature_id": feat.id(),
                         "type": "single", "index": len(entries) - 1})

    return entries, fmap


# ------------------------------------------------------------------
# Raw JSON patching helpers (round-trip fidelity)
# ------------------------------------------------------------------

def _patch_standalone_sloc(
    raw_sloc: dict,
    feat: QgsFeature,
    lm: LayerMapping,
    cat_fields: List[CategoryField],
    pt_xy: Tuple[float, float],
    now: str,
    location_id: str = "",
) -> dict:
    """Patch a raw standalone singleLOC dict with current QGIS values.

    Starts from the original server JSON so all server-only fields
    (QA_reject_reason, imageDescription, sla_fields, notes_history,
    imageNotes, audioNotes, videoNotes, etc.) are automatically preserved.
    Only coordinates and field values are overwritten (updatedAt preserved).
    """
    patched = dict(raw_sloc)

    # Patch coordinates — only overwrite if the point actually moved
    # (>1mm).  Preserving originals avoids false "changed" detection
    # from precision drift through QGIS geometry storage.
    raw_lon = _float_val(raw_sloc.get("origin_longitude", 0))
    raw_lat = _float_val(raw_sloc.get("origin_latitude", 0))
    if (round(raw_lon, 8) != round(pt_xy[0], 8)
            or round(raw_lat, 8) != round(pt_xy[1], 8)):
        patched["origin_longitude"] = pt_xy[0]
        patched["origin_latitude"] = pt_xy[1]

    # Patch fields sub-dict only from current QGIS attributes.
    # Do NOT touch top-level field_N keys — the raw JSON already has them
    # and the category API field order may not match the server's numbering.
    _top_fields, sub_fields = _numbered_fields(
        cat_fields, lm.field_mappings, feat,
        _SINGLE_KNOWN | _DUAL_ORIGIN_KNOWN, top_prefix="field",
        mapped_only=True,
    )
    if sub_fields:
        patched["fields"] = _merge_sub_fields(patched.get("fields"), sub_fields)

    # Patch essential identity fields
    uid_qfield = lm.qgis_field_for("Unique Asset Identifier")
    name_qfield = lm.qgis_field_for("Actual Asset Name")
    fallback_qfield = lm.first_mapped_qgis_field()

    unique_asset_id = _safe_value(feat, uid_qfield) if uid_qfield else ""
    actual_asset_name = _safe_value(feat, name_qfield) if name_qfield else ""
    if not unique_asset_id:
        fb = _safe_value(feat, fallback_qfield) if fallback_qfield else ""
        unique_asset_id = actual_asset_name or fb or f"Feature_{feat.id()}"
    if not actual_asset_name:
        actual_asset_name = unique_asset_id

    patched["unique_asset_id"] = unique_asset_id
    patched["actual_asset_name"] = actual_asset_name

    # Bump updatedAt if any user-editable value actually changed.
    # Coordinates are already handled above (only overwritten on real move).
    # Check fields sub-dict and identity fields against the raw original.
    _changed = False
    if (patched.get("origin_longitude") != raw_sloc.get("origin_longitude")
            or patched.get("origin_latitude") != raw_sloc.get("origin_latitude")):
        _changed = True
    if patched.get("unique_asset_id") != raw_sloc.get("unique_asset_id"):
        _changed = True
    if patched.get("actual_asset_name") != raw_sloc.get("actual_asset_name"):
        _changed = True
    if patched.get("fields") != raw_sloc.get("fields"):
        _changed = True
    if _changed:
        patched["updatedAt"] = now

    # Push endpoint expects "category_id" (not "category") for single_locs.
    # The fetch response uses "category"; ensure the push-required key exists.
    patched["category_id"] = lm.category_id
    patched["category_name"] = lm.category_name
    patched["category_type"] = "single"
    patched["LOC_type"] = "single"
    if location_id:
        patched["location_id"] = location_id

    wrapper_id = _safe_value(feat, "_wrapper_id") or str(uuid4())

    return {
        "id": wrapper_id,
        "category": lm.category_id,
        "coordinates": [pt_xy[0], pt_xy[1]],
        "unique_asset_id": unique_asset_id,
        "actual_asset_name": actual_asset_name,
        "name": actual_asset_name,
        "fields": patched.get("fields", {}),
        "attributes": patched,
    }


def _patch_dual_loc(
    raw: dict,
    route: Route,
    line_feature: Optional[QgsFeature],
    mapping: LayerMapping,
    category: Optional[Category],
    origin_xy: Tuple[float, float],
    dest_xy: Tuple[float, float],
    now: str,
    location_id: str = "",
) -> dict:
    """Patch a raw dualLOC dict with current QGIS values.

    Starts from the original server JSON so all server-only fields
    are automatically preserved.  Only coordinates, field values,
    and identity fields are overwritten (updatedAt preserved).
    """
    patched = dict(raw)

    # Patch origin coordinates — only overwrite if the point actually
    # moved (>1mm).  The standalone point feature's _origin_lon/_origin_lat
    # can differ slightly from the dualLoc's origin coordinates on the
    # server; preserving the originals avoids false "changed" detection.
    raw_o_lon = _float_val(raw.get("origin_longitude", 0))
    raw_o_lat = _float_val(raw.get("origin_latitude", 0))
    if (round(raw_o_lon, 8) != round(origin_xy[0], 8)
            or round(raw_o_lat, 8) != round(origin_xy[1], 8)):
        patched["origin_longitude"] = origin_xy[0]
        patched["origin_latitude"] = origin_xy[1]

    # Patch destination coordinates (same preservation logic)
    loc_dest = patched.get("LOCDestination")
    if isinstance(loc_dest, dict):
        loc_dest = dict(loc_dest)
        raw_d_lon = _float_val(loc_dest.get("longitude", 0))
        raw_d_lat = _float_val(loc_dest.get("latitude", 0))
        if (round(raw_d_lon, 8) != round(dest_xy[0], 8)
                or round(raw_d_lat, 8) != round(dest_xy[1], 8)):
            loc_dest["longitude"] = dest_xy[0]
            loc_dest["latitude"] = dest_xy[1]
    else:
        loc_dest = {
            "longitude": dest_xy[0],
            "latitude": dest_xy[1],
        }
    patched["LOCDestination"] = loc_dest

    # Patch origin-side fields sub-dict only.
    # Sub-dict uses human-readable names; merge mapped values into the raw
    # dict so unmapped fields keep their server values.
    # Do NOT touch top-level field_N keys — the raw JSON already has the
    # correct values, and the category API field order may not match the
    # server's internal field_N numbering.
    cat_fields = category.fields if category else []
    _origin_top, origin_sub = _numbered_fields(
        cat_fields, mapping.field_mappings, line_feature,
        _DUAL_ORIGIN_KNOWN, top_prefix="field",
        mapped_only=True,
    )
    if origin_sub:
        patched["fields"] = _merge_sub_fields(patched.get("fields"), origin_sub)

    # Patch destination-side fields sub-dict only (same merge strategy).
    cat_dest_fields = category.destination_fields if category else []
    _dest_top, dest_sub = _numbered_fields(
        cat_dest_fields, mapping.field_mappings, line_feature,
        _DUAL_DEST_KNOWN, top_prefix="destination_field",
        mapped_only=True,
    )
    if dest_sub:
        loc_dest["destination_fields"] = _merge_sub_fields(
            loc_dest.get("destination_fields"), dest_sub)

    # Patch identity fields from current QGIS attributes.  When a field is
    # not mapped (or empty) keep the server's own value before falling
    # back to names derived from the route geometry — on real data the
    # structure at a route end does not always carry the name LOC uses.
    raw_dest = raw.get("LOCDestination") if isinstance(raw.get("LOCDestination"), dict) else {}
    route_id_qfield = mapping.qgis_field_for("Route ID")
    unique_asset_id = ""
    if route_id_qfield and line_feature is not None:
        unique_asset_id = _safe_value(line_feature, route_id_qfield)
    if not unique_asset_id:
        unique_asset_id = raw.get("unique_asset_id") or route.line_name
    patched["unique_asset_id"] = unique_asset_id

    aan_qfield = mapping.qgis_field_for("Actual Asset Name")
    actual_asset_name = ""
    if aan_qfield and line_feature is not None:
        actual_asset_name = _safe_value(line_feature, aan_qfield)
    if not actual_asset_name:
        actual_asset_name = raw.get("actual_asset_name") or route.origin
    patched["actual_asset_name"] = actual_asset_name

    dest_qfield = mapping.qgis_field_for("Destination")
    destination = ""
    if dest_qfield and line_feature is not None:
        destination = _safe_value(line_feature, dest_qfield)
    if not destination:
        if "destination" in raw_dest and raw_dest["destination"] is None:
            destination = ""    # LOC has no name for it yet; do not invent one
        else:
            destination = raw_dest.get("destination") or route.destination
    # Patch the nested destination name.  A destination LOC holds as
    # null (end not captured yet) stays null: writing "" over it would
    # count as an edit and bump the record on every push.
    if isinstance(patched["LOCDestination"], dict) and (
            destination or raw_dest.get("destination") is not None):
        patched["LOCDestination"]["destination"] = destination

    # Bump updatedAt if any user-editable value actually changed.
    _changed = False
    if (patched.get("origin_longitude") != raw.get("origin_longitude")
            or patched.get("origin_latitude") != raw.get("origin_latitude")):
        _changed = True
    if patched.get("unique_asset_id") != raw.get("unique_asset_id"):
        _changed = True
    if patched.get("actual_asset_name") != raw.get("actual_asset_name"):
        _changed = True
    if patched.get("fields") != raw.get("fields"):
        _changed = True
    raw_dest = raw.get("LOCDestination") or {}
    pat_dest = patched.get("LOCDestination") or {}
    if (pat_dest.get("longitude") != raw_dest.get("longitude")
            or pat_dest.get("latitude") != raw_dest.get("latitude")):
        _changed = True
    if pat_dest.get("destination") != raw_dest.get("destination"):
        _changed = True
    if pat_dest.get("destination_fields") != raw_dest.get("destination_fields"):
        _changed = True
    if _changed:
        patched["updatedAt"] = now
        if isinstance(patched.get("LOCDestination"), dict):
            patched["LOCDestination"]["updatedAt"] = now

    # Ensure push-required keys are present (from-scratch path sets these)
    patched["category"] = mapping.category_id
    patched["category_name"] = mapping.category_name
    patched["category_type"] = "dual"
    patched["LOC_type"] = "dual"
    if location_id:
        patched["location_id"] = location_id

    return patched


def _rebuild_stops_from_raw(
    raw_mloc: dict,
    intermediates: List[Stop],
    route: Route,
    mapping_by_layer: Dict[str, LayerMapping],
    categories: Dict[str, Category],
    line_mapping: LayerMapping,
    line_feature: Optional[QgsFeature],
    transforms: Dict[str, Optional[QgsCoordinateTransform]],
    location: Location,
    user_id: str,
    now: str,
) -> List[dict]:
    """Rebuild Stops array using raw server stops where possible.

    For each current intermediate stop:
    - If its coordinate matches an original stop, shallow-copy the
      original stop entry and patch coordinates (updatedAt preserved).
    - If coordinate matching fails but stop counts match, fall back to
      sequential (index-based) matching — safe because reconstruction
      preserves stop order from line vertices.
    - If unmatched (new stop), build from scratch using existing logic.

    Stops that existed on server but are no longer present are simply
    omitted — the server handles deletion by omission.
    """
    project = QgsProject.instance()

    # Index original stops by coordinate key → list of entries
    # (to handle IN/OUT pairs at the same coordinate)
    orig_stops = raw_mloc.get("Stops", raw_mloc.get("stops", []))
    sorted_orig = sorted(
        orig_stops, key=lambda s: s.get("stopNumber", 0)
    )
    orig_by_coord: Dict[Tuple[float, float], list] = {}
    for stop_entry in sorted_orig:
        sloc = (stop_entry.get("singleLoc")
                or stop_entry.get("singleLOC")
                or stop_entry.get("single_loc")
                or {})
        lon = _float_val(sloc.get("origin_longitude", 0))
        lat = _float_val(sloc.get("origin_latitude", 0))
        if lon == 0 and lat == 0:
            continue
        key = (round(lon, 8), round(lat, 8))
        orig_by_coord.setdefault(key, []).append(stop_entry)

    # Parse coord→ID map for fallback (same as existing logic)
    stop_id_map: dict = {}
    orig_stop_ids: List[str] = []
    if line_feature is not None:
        raw_ids = _safe_value(line_feature, "_stop_loc_ids")
        if raw_ids:
            stop_id_map = _parse_stop_loc_ids(raw_ids)
        raw_stop_ids_str = _safe_value(line_feature, "_stop_ids")
        if raw_stop_ids_str:
            orig_stop_ids = raw_stop_ids_str.split(",")

    route_uid = route.line_name
    if line_feature is not None:
        route_id_qfield = line_mapping.qgis_field_for("Route ID")
        if route_id_qfield:
            v = _safe_value(line_feature, route_id_qfield)
            if v:
                route_uid = v
    # The route id the server's stop identities were built on; when the
    # Route ID has been edited since the pull, the stops follow it.
    raw_dl = (raw_mloc.get("dualLoc") or raw_mloc.get("dualLOC")
              or raw_mloc.get("dual_loc") or {})
    old_route_uid = raw_dl.get("unique_asset_id") or raw_mloc.get("multiName") or ""

    stop_cat = categories.get(line_mapping.stop_category_id)

    # Determine if sequential fallback is safe: same stop count means
    # reconstruction preserved the exact same stops in the same order.
    can_seq_fallback = len(intermediates) == len(sorted_orig)

    # Pass 1: match every stop by coordinate.  Pass 2 (below) may then
    # fall back to position, but only onto an original entry that no
    # coordinate match has claimed — otherwise a newly added stop could
    # inherit an existing stop's loc_id when one stop was removed and
    # another added (equal counts), giving two stops one record.
    resolved = []  # (stop, pt_feature, pt_xy, matched_entry or None)
    claimed: set = set()

    # Stops without a structure are their own server record: take each
    # one's entry out of the coordinate index first, so no structure
    # that happens to sit there can claim it.
    def _sloc_of(entry):
        return (entry.get("singleLoc") or entry.get("singleLOC")
                or entry.get("single_loc") or {})

    server_only_entry: Dict[str, dict] = {}
    wanted = {s.server_loc_id for s in intermediates if s.is_server_only}
    if wanted:
        for entry in sorted_orig:
            lid = _sloc_of(entry).get("loc_id", "")
            if lid in wanted and lid not in server_only_entry:
                server_only_entry[lid] = entry
                for entries in orig_by_coord.values():
                    if entry in entries:
                        entries.remove(entry)

    def _pop_named(entries, name, route_uid):
        """Take the entry whose stop is called *name* out of *entries*."""
        if not entries or not name:
            return None
        prefixed = f"{route_uid}_{name}" if route_uid else name
        for field, wanted in (("actual_asset_name", (name,)),
                              ("unique_asset_id", (name, prefixed))):
            for entry in entries:
                if _sloc_of(entry).get(field) in wanted:
                    entries.remove(entry)
                    return entry
        return None

    for stop in intermediates:
        if stop.is_server_only:
            entry = server_only_entry.get(stop.server_loc_id)
            if entry is None:
                continue        # no longer in the pulled record: nothing to send
            sl = _sloc_of(entry)
            claimed.add(id(entry))
            resolved.append([stop, None,
                             (_float_val(sl.get("origin_longitude", 0)),
                              _float_val(sl.get("origin_latitude", 0))),
                             entry, None])
            continue
        pt_feature = _get_feature(
            project, stop.point_layer_id, stop.point_feature_id,
        )
        pt_xy = _point_wgs84(
            pt_feature, stop.point_layer_id, transforms,
        )
        coord_key = (round(pt_xy[0], 8), round(pt_xy[1], 8))
        orig_list = orig_by_coord.get(coord_key)
        if not orig_list and pt_feature is not None:
            # A moved structure: its pull-time position still names
            # the server stop it is.
            stored = _stored_xy(pt_feature, "_origin_lon", "_origin_lat")
            if stored:
                orig_list = orig_by_coord.get(
                    (round(stored[0], 8), round(stored[1], 8)))
        # Several server stops can share one coordinate (an enclosure's
        # IN/OUT pair plus the vault it sits in).  A stop takes the record
        # that carries its own name there; only stops no record names
        # share out what is left, below.  Taking the first record in line
        # handed a vault its neighbour's _OUT record once that pair was
        # collapsed, and the vault's own record was binned (Clanton
        # CLA_FIB_24_1, 24 Nov 2026).
        matched_entry = _pop_named(orig_list, stop.original_name, route_uid)
        if matched_entry is not None:
            claimed.add(id(matched_entry))
        resolved.append([stop, pt_feature, pt_xy, matched_entry, orig_list])

    for item in resolved:
        if item[3] is None and item[4] and not item[0].is_server_only:
            item[3] = item[4].pop(0)
            claimed.add(id(item[3]))
    resolved = [tuple(item[:4]) for item in resolved]

    # stop_ids already carried by matched entries; a stop built from
    # scratch must never reuse one of them.
    used_stop_ids = {
        e.get("stop_id") for *_, e in resolved if e is not None
    }

    def _entry_loc_id(entry):
        sl = (entry.get("singleLoc") or entry.get("singleLOC")
              or entry.get("single_loc") or {})
        return sl.get("loc_id", "")

    # Same rule for loc_ids: the coordinate-keyed ID map used for new
    # stops can point at a record a matched stop already carries (two
    # structures at one coordinate).
    used_loc_ids = {
        _entry_loc_id(e) for *_, e in resolved if e is not None
    }

    stops_arr: List[dict] = []
    for idx, (stop, pt_feature, pt_xy, matched_entry) in enumerate(
        resolved, start=1,
    ):
        coord_key = (round(pt_xy[0], 8), round(pt_xy[1], 8))
        if (matched_entry is None and can_seq_fallback
                and idx - 1 < len(sorted_orig)
                and id(sorted_orig[idx - 1]) not in claimed
                and pt_feature is not None
                and _safe_value(pt_feature, "_loc_id")):
            # Sequential fallback: standalone singleLOC coordinates
            # can differ from stop singleLoc coordinates on the server.
            # When stop counts match, reconstruction preserved order
            # from line vertices, so the Nth intermediate is the Nth
            # original stop.  Only a *pulled* structure (it carries its
            # record's _loc_id) can be an original stop that merely
            # moved; a structure drawn after the pull is a new stop even
            # when a removed stop left the count unchanged — otherwise it
            # silently took the removed stop's record (staging Howth
            # OM_FIB_4_4, 6 Nov 2026).
            matched_entry = sorted_orig[idx - 1]
            claimed.add(id(matched_entry))
            used_stop_ids.add(matched_entry.get("stop_id"))
            used_loc_ids.add(_entry_loc_id(matched_entry))
            QgsMessageLog.logMessage(
                f"Stop {idx} of '{route.line_name}': coord mismatch, "
                f"using sequential fallback (pt={coord_key})",
                "LOC", Qgis.MessageLevel.Info,
            )

        if matched_entry is not None:
            orig_entry = dict(matched_entry)
            # Patch the singleLoc within the stop entry
            orig_sloc = (orig_entry.get("singleLoc")
                         or orig_entry.get("singleLOC")
                         or orig_entry.get("single_loc")
                         or {})
            patched_sloc = dict(orig_sloc)
            # Preserve original stop coordinates — the point feature's
            # _origin_lon/_origin_lat may differ slightly from the stop
            # singleLoc's coords (different API objects on the server).
            # Only overwrite if the user actually moved the point feature
            # (geometry differs from stored coords by more than ~1mm).
            orig_lon = _float_val(orig_sloc.get("origin_longitude", 0))
            orig_lat = _float_val(orig_sloc.get("origin_latitude", 0))
            if (round(orig_lon, 8) != round(pt_xy[0], 8)
                    or round(orig_lat, 8) != round(pt_xy[1], 8)):
                patched_sloc["origin_longitude"] = pt_xy[0]
                patched_sloc["origin_latitude"] = pt_xy[1]

            # Identity: a stop the user has not renamed keeps the server's
            # unique_asset_id and name exactly — an unedited pull → push
            # must not rewrite them (LOC counts each as an update).
            orig_uid = orig_sloc.get("unique_asset_id", "")
            renamed = stop.display_name != stop.original_name
            if renamed or not (stop.is_server_only or (
                    orig_uid and orig_sloc.get("actual_asset_name"))):
                # Patch identity fields from the reviewed label / point feature
                pt_mapping = mapping_by_layer.get(stop.point_layer_id)
                new_base_uid, actual_name = _stop_identity(
                    stop, pt_feature, pt_mapping, route_uid,
                )
                # Preserve original unique_asset_id if the base matches — the
                # server may have added a disambiguation suffix (e.g. "_3") for
                # egress stops in IN/OUT pairs. The server needs the suffix
                # to correctly match and delete stops.
                # An IN/OUT suffix is not one of those: a pair collapsed
                # to a pass-through drops it with the rename.
                collapsed = (stop.stop_type == StopType.PASSTHROUGH
                             and orig_uid[len(new_base_uid):] in ("_IN", "_OUT"))
                if orig_uid and orig_uid.startswith(new_base_uid) and not collapsed:
                    patched_sloc["unique_asset_id"] = orig_uid
                else:
                    patched_sloc["unique_asset_id"] = new_base_uid
                patched_sloc["actual_asset_name"] = actual_name
            elif (old_route_uid and route_uid != old_route_uid
                    and orig_uid.startswith(f"{old_route_uid}_")):
                # Route ID edited after the pull: "<route>_<structure>"
                # identities keep the structure part and take the new
                # route part.
                patched_sloc["unique_asset_id"] = (
                    route_uid + orig_uid[len(old_route_uid):])
                patched_sloc["updatedAt"] = now
            patched_sloc["location_id"] = location.location_id

            # LOC creates a stop it no longer holds (deleted on the web
            # since the pull, a backup pushed back) from category_name
            # alone, and the pulled record carries only the category id —
            # without this the stop came back with no category (Bug 28).
            # A stop with no category (LOC's Default) stays that way.
            if not patched_sloc.get("category_name"):
                raw_cat = categories.get(str(orig_sloc.get("category") or ""))
                if raw_cat is not None:
                    patched_sloc["category_name"] = raw_cat.name

            # If stopNumber changed, bump updatedAt and patch name
            orig_snum = matched_entry.get("stopNumber", 0)
            if orig_snum and orig_snum != idx:
                patched_sloc["updatedAt"] = now
                patched_sloc["name"] = f"Stop_{idx}_{route.line_name}"

            # Normalize to canonical "singleLoc" key for push endpoint.
            # Remove any case-variant keys from the original entry.
            for k in list(orig_entry.keys()):
                if k.lower() in ("singleloc", "single_loc"):
                    del orig_entry[k]
            orig_entry["singleLoc"] = patched_sloc
            orig_entry["stopNumber"] = idx
            stops_arr.append(orig_entry)
        else:
            # New stop — build from scratch (existing logic)
            pt_mapping = mapping_by_layer.get(stop.point_layer_id)
            single_loc = _build_single_loc_obj(
                stop, route, pt_feature, pt_mapping,
                stop_cat, line_mapping, line_feature,
                route_uid, pt_xy, idx,
                location.location_id, user_id, now,
                stop_id_map=stop_id_map,
            )
            if single_loc["loc_id"] in used_loc_ids:
                # The ID map handed out a record another stop already
                # carries: this is a genuinely new stop, give it new IDs.
                single_loc["loc_id"] = str(uuid4())
                single_loc["origin_id"] = str(uuid4())
                single_loc["createdAt"] = single_loc["updatedAt"] = now
                single_loc.pop("_matched_stop_id", None)
            used_loc_ids.add(single_loc["loc_id"])
            # Prefer coord-matched stop_id, then positional fallback —
            # but never one another stop in this route already carries.
            sid = single_loc.pop("_matched_stop_id", "")
            if not sid or sid in used_stop_ids:
                sid = (orig_stop_ids[idx - 1]
                       if idx - 1 < len(orig_stop_ids)
                       else "")
            if not sid or sid in used_stop_ids:
                sid = str(uuid4())
            used_stop_ids.add(sid)
            stops_arr.append({
                "stop_id": sid or str(uuid4()),
                "stopNumber": idx,
                "singleLoc": single_loc,
            })

    return stops_arr


# ------------------------------------------------------------------
# Numbered field helpers
# ------------------------------------------------------------------

def _numbered_fields(
    cat_field_list: List[CategoryField],
    field_mappings: List[FieldMapping],
    feature: Optional[QgsFeature],
    known_names: set,
    top_prefix: str = "field",
    use_named_keys: bool = True,
    mapped_only: bool = False,
) -> Tuple[dict, dict]:
    """Build field dicts from a category's field list.

    Returns ``(top_level_dict, sub_dict)`` where:

    - *top_level_dict* has keys like ``field_1: value_or_None``
      (legacy fixed top-level keys on the LOC object)
    - *sub_dict* keys depend on *use_named_keys*:
      - True (default): real field names (e.g. ``"Serial Number": "N/A"``).
        The server stores all ``fields`` / ``destination_fields`` sub-dicts
        with human-readable names.
      - False: numbered keys (e.g. ``"field_1": "N/A"``).
        Not currently used — kept for potential future needs.

    If *mapped_only* is True, fields with no QGIS mapping are omitted
    from both dicts.  Use this when merging into a raw server JSON base
    so that unmapped fields keep their original server values.

    Fields whose names (case-insensitive) appear in *known_names* are
    skipped (they get dedicated top-level keys instead).
    """
    if not cat_field_list:
        return {}, {}

    fm_lookup: Dict[str, str] = {}
    for fm in field_mappings:
        if fm.loc_field and fm.qgis_field:
            fm_lookup[fm.loc_field.lower()] = fm.qgis_field

    top: dict = {}
    sub: dict = {}
    n = 0

    for cf in cat_field_list:
        if cf.name.lower() in known_names:
            continue
        n += 1
        top_key = f"{top_prefix}_{n}"
        sub_key = cf.name if use_named_keys else f"field_{n}"

        qgis_field = fm_lookup.get(cf.name.lower(), "")
        val = ""
        if qgis_field and feature is not None:
            val = _safe_value(feature, qgis_field)

        # In mapped_only mode, skip fields with no QGIS mapping so
        # the caller's merge preserves the raw server value.
        if mapped_only and not qgis_field:
            continue

        top[top_key] = val if val else None
        sub[sub_key] = val if val else "N/A"

    return top, sub


_BLANK_FIELD_VALUES = ("", "N/A", "NULL", "None")


def _merge_sub_fields(raw_fields, sub_fields: dict):
    """Merge mapped QGIS values (*sub_fields*) into a raw server fields dict.

    A blank QGIS value ("N/A" placeholder) only replaces a server value
    that is not blank itself.  A pull leaves fields the server never
    filled in empty in QGIS, so pushing "N/A" back for them would mark an
    unedited record as changed.
    """
    merged = dict(raw_fields) if isinstance(raw_fields, dict) else {}
    changed = False
    for key, val in sub_fields.items():
        old = merged.get(key)
        if (str(val) in _BLANK_FIELD_VALUES
                and (old is None or str(old) in _BLANK_FIELD_VALUES)):
            continue
        if old != val:
            merged[key] = val
            changed = True
    return merged if changed or isinstance(raw_fields, dict) else raw_fields


# ------------------------------------------------------------------
# Coordinate helpers — WGS 84
# ------------------------------------------------------------------

def _build_wgs84_transforms(
    project: QgsProject,
    layer_mappings: List[LayerMapping],
) -> Dict[str, Optional[QgsCoordinateTransform]]:
    """Pre-build CRS transforms (layer CRS → WGS 84) per layer."""
    ctx = project.transformContext()
    transforms: Dict[str, Optional[QgsCoordinateTransform]] = {}
    for lm in layer_mappings:
        lid = lm.layer_id
        if lid in transforms:
            continue
        layer = project.mapLayer(lid)
        if not isinstance(layer, QgsVectorLayer):
            continue
        if layer.crs() != WGS84:
            transforms[lid] = QgsCoordinateTransform(
                layer.crs(), WGS84, ctx,
            )
        else:
            transforms[lid] = None
    return transforms


def _route_endpoint_coords(
    route: Route,
    project: QgsProject,
    transforms: Dict[str, Optional[QgsCoordinateTransform]],
) -> Tuple[Tuple[float, float], Tuple[float, float]]:
    """Return (origin_xy, dest_xy) from the route's origin/destination
    point features rather than from line geometry endpoints.

    The origin and destination of a dualLoc should sit at the first and
    last *structure* (point feature) along the line, not at the raw
    line-geometry vertices which may extend beyond.

    Falls back to line endpoints if the point features cannot be found
    (e.g. on pulled layers that lack the original point features).
    """
    zero = (0.0, 0.0)
    origin_xy = zero
    dest_xy = zero

    for stop in route.stops:
        if stop.removed:
            continue
        if stop.stop_type == StopType.ORIGIN:
            feat = _get_feature(project, stop.point_layer_id,
                                stop.point_feature_id)
            if feat is not None:
                origin_xy = _point_wgs84(feat, stop.point_layer_id,
                                         transforms)
        elif stop.stop_type == StopType.DESTINATION:
            feat = _get_feature(project, stop.point_layer_id,
                                stop.point_feature_id)
            if feat is not None:
                dest_xy = _point_wgs84(feat, stop.point_layer_id,
                                       transforms)

    # Fallback to line endpoints if point features not found
    if origin_xy == zero or dest_xy == zero:
        line_feat = _get_feature(project, route.line_layer_id,
                                 route.line_feature_id)
        fallback_o, fallback_d = _line_endpoints_wgs84(
            line_feat, route.line_layer_id, transforms,
        )
        if origin_xy == zero:
            origin_xy = fallback_o
        if dest_xy == zero:
            dest_xy = fallback_d

    return origin_xy, dest_xy


def _line_endpoints_wgs84(
    line_feature: Optional[QgsFeature],
    layer_id: str,
    transforms: Dict[str, Optional[QgsCoordinateTransform]],
) -> Tuple[Tuple[float, float], Tuple[float, float]]:
    """Return (origin_xy, dest_xy) for a line feature in WGS 84.

    Prefers stored ``_origin_lon``/``_origin_lat`` and
    ``_dest_lon``/``_dest_lat`` string attributes for bit-exact
    coordinate preservation on round-trip.
    """
    zero = (0.0, 0.0)
    if line_feature is None:
        return zero, zero

    stored_o = _stored_xy(line_feature, "_origin_lon", "_origin_lat")
    stored_d = _stored_xy(line_feature, "_dest_lon", "_dest_lat")

    geom = QgsGeometry(line_feature.geometry())
    if geom.isEmpty() or geom.isNull():
        return stored_o or zero, stored_d or zero

    xform = transforms.get(layer_id)
    if xform is not None:
        geom.transform(xform)

    if geom.isMultipart():
        parts = geom.asMultiPolyline()
        if not parts or not parts[0]:
            return stored_o or zero, stored_d or zero
        first = parts[0][0]
        last = parts[-1][-1]
    else:
        pts = geom.asPolyline()
        if not pts:
            return stored_o or zero, stored_d or zero
        first = pts[0]
        last = pts[-1]

    # Stored strings win only while the line ends have not been moved.
    return (_prefer_stored(stored_o, (first.x(), first.y())),
            _prefer_stored(stored_d, (last.x(), last.y())))


def _point_wgs84(
    pt_feature: Optional[QgsFeature],
    layer_id: str,
    transforms: Dict[str, Optional[QgsCoordinateTransform]],
) -> Tuple[float, float]:
    """Return (lon, lat) for a point feature in WGS 84.

    Prefers stored ``_origin_lon``/``_origin_lat`` string attributes
    (set during pull) for bit-exact coordinate preservation on
    round-trip.  Falls back to geometry if the attributes are absent
    (e.g. for features created locally in QGIS).
    """
    if pt_feature is None:
        return (0.0, 0.0)

    stored = _stored_xy(pt_feature, "_origin_lon", "_origin_lat")

    geom = QgsGeometry(pt_feature.geometry())
    if geom.isEmpty() or geom.isNull():
        return stored or (0.0, 0.0)

    xform = transforms.get(layer_id)
    if xform is not None:
        geom.transform(xform)

    pt = geom.asPoint()
    # Stored strings only stand in for the geometry while the point has
    # not been moved; a moved point must push its new position.
    return _prefer_stored(stored, (pt.x(), pt.y()))


# Stored pull-time coordinates are reused (bit-exact round trip) only
# while they agree with the feature geometry to within ~1 cm.
_STORED_COORD_TOLERANCE_DEG = 1e-7


def _stored_xy(feature, lon_field, lat_field) -> Optional[Tuple[float, float]]:
    lon = _safe_value(feature, lon_field)
    lat = _safe_value(feature, lat_field)
    if not (lon and lat):
        return None
    try:
        return (float(lon), float(lat))
    except ValueError:
        return None


def _prefer_stored(
    stored: Optional[Tuple[float, float]],
    actual: Tuple[float, float],
) -> Tuple[float, float]:
    if (stored is not None
            and abs(stored[0] - actual[0]) <= _STORED_COORD_TOLERANCE_DEG
            and abs(stored[1] - actual[1]) <= _STORED_COORD_TOLERANCE_DEG):
        return stored
    return actual


# ------------------------------------------------------------------
# Generic helpers
# ------------------------------------------------------------------

# Tracks the layer that the most recently retrieved/registered feature
# belongs to.  Used by _safe_value to look up stamp-cache entries without
# needing the layer threaded through every function call.
# This works because _get_feature / _set_current_layer is always called
# immediately before _safe_value for the same feature.
_current_stamp_layer: Optional[QgsVectorLayer] = None


def _set_current_layer(layer: QgsVectorLayer) -> None:
    """Set the active layer for stamp-cache lookups in _safe_value."""
    global _current_stamp_layer
    _current_stamp_layer = layer


def _get_feature(
    project: QgsProject,
    layer_id: str,
    feature_id: int,
) -> Optional[QgsFeature]:
    """Retrieve a specific feature from a layer by ID."""
    layer = project.mapLayer(layer_id)
    if not isinstance(layer, QgsVectorLayer):
        return None
    feat = layer.getFeature(feature_id)
    if not feat.isValid():
        return None
    _set_current_layer(layer)
    return feat


def _get_raw_json(
    feature: Optional[QgsFeature], field_name: str,
) -> Optional[dict]:
    """Read a stored raw JSON attribute, returning parsed dict or None."""
    if feature is None:
        return None
    raw = _safe_value(feature, field_name)
    if not raw:
        return None
    try:
        data = _json.loads(raw)
        return data if isinstance(data, dict) else None
    except (ValueError, TypeError):
        return None


def _get_tracking_id(
    feature: Optional[QgsFeature], field_name: str,
) -> str:
    """Return a stored server ID from a feature, or generate a new UUID.

    Pulled features have hidden attributes (``_loc_id``, ``_origin_id``,
    ``_dest_id``) populated with the server's IDs.  If present, we reuse
    them so the push is treated as an update rather than a create.
    Falls back to the sidecar stamp cache for non-pulled features.
    """
    if feature is not None:
        val = _safe_value(feature, field_name)
        if val:
            return val
    return str(uuid4())


def _collect_payload_loc_ids(payload: dict) -> set:
    """Collect all loc_id values present in a push payload."""
    ids: set = set()

    for ml in payload.get("multiLocs", []):
        dl = ml.get("dualLoc", {})
        if dl.get("loc_id"):
            ids.add(dl["loc_id"])
        for stop in ml.get("Stops", []):
            sl = stop.get("singleLoc", {})
            if sl.get("loc_id"):
                ids.add(sl["loc_id"])

    for dl in payload.get("dual_locs", []):
        if dl.get("loc_id"):
            ids.add(dl["loc_id"])

    for sl in payload.get("single_locs", []):
        attrs = sl.get("attributes", {})
        lid = attrs.get("loc_id", sl.get("loc_id", ""))
        if lid:
            ids.add(lid)

    return ids


def _parse_stop_loc_ids(
    raw: str,
) -> Dict[Tuple[float, float], List[tuple]]:
    """Parse a ``_stop_loc_ids`` attribute string into a coord→ID map.

    Format: ``"lon,lat=locid,originid,exactlon,exactlat,stopid,createdAt,updatedAt,stopNumber|..."``
    Returns ``{(lon, lat): [(loc_id, origin_id, exact_lon, exact_lat, stop_id, createdAt, updatedAt, stopNumber), ...]}``.

    Multiple entries at the same coordinate (from ingress/egress pairs)
    are stored as a list; callers pop from the front so each stop at
    the same location gets its own unique server ID and exact coords.
    """
    result: Dict[Tuple[float, float], List[tuple]] = {}
    if not raw:
        return result
    for part in raw.split("|"):
        if "=" not in part:
            continue
        coord_str, ids_str = part.split("=", 1)
        coord_parts = coord_str.split(",")
        id_parts = ids_str.split(",")
        if len(coord_parts) == 2 and len(id_parts) >= 1:
            try:
                lon = float(coord_parts[0])
                lat = float(coord_parts[1])
            except ValueError:
                continue
            loc_id = id_parts[0]
            origin_id = id_parts[1] if len(id_parts) > 1 else ""
            # Exact server coordinates (if stored)
            exact_lon = 0.0
            exact_lat = 0.0
            try:
                if len(id_parts) > 3:
                    exact_lon = float(id_parts[2])
                    exact_lat = float(id_parts[3])
            except ValueError:
                pass
            # stop_id (5th field, added in v1.4+)
            stop_id = id_parts[4] if len(id_parts) > 4 else ""
            # Timestamps (6th/7th fields, added in v1.4+)
            created_at = id_parts[5] if len(id_parts) > 5 else ""
            updated_at = id_parts[6] if len(id_parts) > 6 else ""
            # Original stopNumber (8th field, added in v1.4+)
            orig_stop_num = 0
            if len(id_parts) > 7:
                try:
                    orig_stop_num = int(id_parts[7])
                except (ValueError, TypeError):
                    pass
            key = (round(lon, 8), round(lat, 8))
            result.setdefault(key, []).append(
                (loc_id, origin_id, exact_lon, exact_lat,
                 stop_id, created_at, updated_at, orig_stop_num)
            )
    return result


def _safe_value(feature: QgsFeature, field_name: str) -> str:
    """Read a feature attribute, returning '' for NULL/missing values.

    For ``_`` prefixed tracking fields, the sidecar stamp cache is checked
    FIRST (it always has full-length UUIDs), then falls back to the feature
    attribute.  This avoids using truncated values from Shapefile layers
    where the old field-based approach may have written partial UUIDs.
    """
    is_tracking = field_name.startswith("_")

    # For tracking fields, prefer the stamp cache (always correct).
    # Uses _current_stamp_layer (set by _get_feature / _set_current_layer)
    # + feature.id() to construct the cache key.
    if is_tracking and _current_stamp_layer is not None:
        cached = _get_stamp_value(
            _current_stamp_layer, feature.id(), field_name)
        if cached:
            return cached
    # Feature attribute (works for pulled memory layers + regular fields)
    try:
        val = feature.attribute(field_name)
    except Exception:
        return ""
    if val is None:
        return ""
    text = str(val)
    if text == "NULL":
        return ""
    # Guard against truncated UUIDs left by old field-based stamping on
    # Shapefiles.  UUID fields end in "_id"; valid UUIDs are 36 chars.
    if is_tracking and field_name.endswith("_id") and text:
        if len(text) != 36:
            return ""
    return text


def _float_val(val) -> float:
    """Safe float conversion, returns 0.0 on failure."""
    try:
        return float(val)
    except (TypeError, ValueError):
        return 0.0


def _now_iso() -> str:
    """Current UTC timestamp in ISO 8601 format.

    Matches the shape the server emits (``2026-07-30T14:33:17.662Z``):
    millisecond precision with an explicit UTC marker.  Without the ``Z``
    the value reads as a naive local time to anything that parses it —
    moot for single LOCs, where the server authors its own timestamps,
    but the client value is retained for duals.
    """
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
