"""Read-only probe of a real location's data shape (ASU, 9 Dec 2026).

Pull → Push → server dry run → Cancel, then Generate → the same.  Every
reconcile prompt is recorded with its full content and answered so the push
reaches Push Preview (nothing is ever confirmed).  The payload is compared
with what LOC holds, record by record: field values the push would drop or
overwrite.  LOC is re-read at the end and must be unchanged.

    LOC_LIVE_BASE_URL=... LOC_LIVE_GID=Arizona LOC_LIVE_LOCATION=<location id> \
        tests/run_live_videos.sh -k asu_probe

Report: tests/reports/asu/<location id>.json
"""
import json
import os

import pytest

from test_live_videos import (  # noqa: F401  (fixtures)
    act, close_review, generate, lv, open_location, preview_then_cancel, pull, sign_in,
    target, title,
)

pytestmark = pytest.mark.live

BLANK = ("", "N/A", "NULL", "None", None)


def _records(obj, out=None):
    """loc_id → record dict, for every record (single, cable, stop) in a
    pull snapshot or a push payload."""
    out = {} if out is None else out
    if isinstance(obj, dict):
        lid = obj.get("loc_id")
        if lid and ("fields" in obj or "unique_asset_id" in obj):
            out.setdefault(lid, obj)
        for v in obj.values():
            _records(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _records(v, out)
    return out


def _fields(rec, key="fields"):
    f = rec.get(key)
    return f if isinstance(f, dict) else {}


def _by_uid(recs):
    return {r.get("unique_asset_id"): r for r in recs.values() if r.get("unique_asset_id")}


def _sent_records(payload):
    """loc_id (or "uid:" + asset id when the payload has no id) → record."""
    out = dict(_records(payload))
    for sl in payload.get("single_locs", []) or []:
        lid = (sl.get("attributes") or {}).get("loc_id") or sl.get("loc_id")
        rec = dict(sl.get("attributes") or {}, **{k: v for k, v in sl.items() if k != "attributes"})
        out.setdefault(lid or "uid:" + str(sl.get("unique_asset_id")), rec)
    return out


def _compare(before, payload):
    held, sent = _records(before), _sent_records(payload)
    held_uid = _by_uid(held)
    sent = {(lid if lid in held else (held_uid.get(r.get("unique_asset_id")) or {}).get("loc_id", lid)): r
            for lid, r in sent.items()}
    lost, overwritten, blanked, added = [], [], [], []
    for lid, p in sent.items():
        h = held.get(lid)
        if h is None:
            continue
        for key in ("fields", "destination_fields"):
            hf, pf = _fields(h, key), _fields(p, key)
            if key not in p:
                continue
            for k, v in hf.items():
                if k not in pf:
                    if v not in BLANK:
                        lost.append((h.get("unique_asset_id"), key, k, v))
                elif str(pf[k]) != str(v):
                    (blanked if pf[k] in BLANK else overwritten).append(
                        (h.get("unique_asset_id"), key, k, v, pf[k]))
            for k, v in pf.items():
                if k not in hf and v not in BLANK:
                    added.append((h.get("unique_asset_id"), key, k, v))
    diffs = []
    for lid, p in sent.items():
        h = held.get(lid)
        if h is None:
            diffs.append({"uid": p.get("unique_asset_id"), "new": True})
            continue
        d = {k: (h.get(k), v) for k, v in p.items()
             if not isinstance(v, (dict, list)) and k in h and str(h.get(k)) != str(v)}
        if d:
            diffs.append({"uid": h.get("unique_asset_id"), "diff": d})
    return dict(records_held=len(held), records_sent=len(sent), top_level_diffs=diffs[:50],
                not_sent=sorted(h.get("unique_asset_id") or lid
                                for lid, h in held.items() if lid not in sent)[:400],
                not_sent_count=sum(1 for lid in held if lid not in sent),
                lost=lost[:200], lost_count=len(lost),
                overwritten=overwritten[:200], overwritten_count=len(overwritten),
                blanked=blanked[:200], blanked_count=len(blanked),
                added=added[:50], added_count=len(added))


@title("ASU probe · pull → push dry run, prompts and payload recorded, nothing pushed")
def test_live_asu_probe(lv, monkeypatch):
    from label_on_a_cable.ui import reconcile_dialog as rd
    from conftest import TESTS

    seen = {"prompts": []}

    def rec(name, **kw):
        seen["prompts"].append({"prompt": name, **kw})
        act(lv, f"Probe: {name} — " + json.dumps(kw, default=str)[:300])

    monkeypatch.setattr(rd, "confirm_dropped_layers", lambda parent, problems: (
        rec("Features Excluded From Push", problems=problems), True)[1])
    monkeypatch.setattr(rd, "confirm_stale_map", lambda parent, captures, changed_in_loc=(),
                        stops_added=(), stops_removed=(), local_changes=0: (
        rec("Map Is Behind LOC", field_captures=list(captures),
            changed_in_loc=list(changed_in_loc), stops_added=list(stops_added),
            stops_removed=list(stops_removed)), rd.STALE_PUSH)[1])
    monkeypatch.setattr(rd, "confirm_conflicts", lambda parent, conflicts: (
        rec("Changed in QGIS and in LOC", conflicts=[str(c) for c in conflicts]),
        rd.KEEP_THEIRS)[1])
    monkeypatch.setattr(rd, "confirm_deletions", lambda parent, doomed, total_server, **kw: (
        rec("LOCs Will Be Deleted", doomed=list(doomed), total_server=total_server,
            **{k: v for k, v in kw.items()}), True)[1])

    sign_in(lv)
    open_location(lv)
    lid = lv.plugin.active_location.location_id
    before = lv.plugin.api.get_locs_for_location(lid)
    report = {"location": lv.t.location, "location_id": lid,
              "project": lv.plugin.active_location.project.name,
              "held": {k: len(before.get(k, [])) for k in ("singleLOCs", "dualLOCs", "multiLoc")},
              "held_stops": sum(len(m.get("Stops") or []) for m in before.get("multiLoc", []))}
    pull(lv)
    if os.environ.get("LOC_ASU_OWN") == "1":
        from qgis.core import QgsProject, QgsVectorLayer, QgsWkbTypes
        from test_live_own_layers import _own_copy
        lm = next(m for m in lv.plugin.layer_mappings if m.category_id and isinstance(
            QgsProject.instance().mapLayer(m.layer_id), QgsVectorLayer) and QgsWkbTypes.geometryType(
            QgsProject.instance().mapLayer(m.layer_id).wkbType()) == QgsWkbTypes.PointGeometry)
        _own_copy(lv, {"layer": QgsProject.instance().mapLayer(lm.layer_id), "lm": lm}, lv.tmp)
        report["own_layer"] = lm.layer_name
    report["pulled_routes"] = len(lv.plugin.cached_routes or [])
    report["layers"] = [lm.layer_name for lm in lv.plugin.layer_mappings]

    for tag in ("unedited", "after Generate"):
        if tag == "after Generate":
            generate(lv)
            close_review(lv)
            report["generated_routes"] = len(lv.plugin.cached_routes or [])
            report["generated_stops"] = sum(len(r.stops) for r in (lv.plugin.cached_routes or []))
        seen["prompts"] = []
        n = len(lv.msgbox.calls)
        got = preview_then_cancel(lv)
        if got.get("payload"):
            (TESTS / "reports" / "asu" / f"{lid}-{tag.replace(' ', '_')}-payload.json").write_text(
                json.dumps(got["payload"], default=str), encoding="utf-8")
        report[tag] = {
            "prompts": seen["prompts"],
            "message_boxes": [list(c) for c in lv.msgbox.calls[n:]],
            "reached_preview": "stats" in got,
            "stats": got.get("stats", {}),
            "payload": _compare(before, got["payload"]) if got.get("payload") else None,
        }

    after = lv.plugin.api.get_locs_for_location(lid)
    report["loc_unchanged"] = json.dumps(before, sort_keys=True) == json.dumps(after, sort_keys=True)
    out = TESTS / "reports" / "asu"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{lid}.json").write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    assert report["loc_unchanged"], "LOC changed during a read-only probe"
