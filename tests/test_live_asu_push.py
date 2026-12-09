"""Real pushes on a location shaped like ASU's (9 Dec 2026), staging only.

ASU's routes have uncategorised cables, so the pull leaves them (and their
stops) off the map, and uncategorised points land on a layer no category
is mapped to.  No push may delete or change any of those records.  On the
structures the map does hold, Brandon's flow: edit → push, remove → push,
add back → push, push again.

    LOC_LIVE_BASE_URL=https://stagingapi.loc.store LOC_LIVE_GID=Arizona \
    LOC_LIVE_LOCATION=<location id> LOC_LIVE_CAPTURE=on \
        tests/run_live_videos.sh --allow-push -k asu_push

Capture ON only on a location holding uncategorised records: in a normal
project the server bins whatever a push leaves out, so those records would
go (the prompt names them).
"""
import json
import uuid

import pytest
from qgis.core import QgsFeature, QgsGeometry, QgsProject, QgsVectorLayer, QgsWkbTypes

from test_live_matrix import (  # noqa: F401  (fixtures)
    _ESSENTIAL, diff, expect, lv, mx, records, target,
)
from test_live_videos import act, pull, title

pytestmark = [pytest.mark.live, pytest.mark.live_write]
RESULTS_FILE = "asu.jsonl"


def _uncarried(data):
    from label_on_a_cable.core.export_builder import uncarried_loc_ids
    return uncarried_loc_ids(data)


def _held_untouched(mx, what, before, after, ids):
    a, b = records(before), records(after)
    gone = sorted(a[i][1].get("unique_asset_id") or i for i in ids if i not in b)
    moved = sorted(a[i][1].get("unique_asset_id") or i for i in ids
                   if i in b and json.dumps(a[i][1], sort_keys=True, default=str)
                   != json.dumps(b[i][1], sort_keys=True, default=str))
    ok = not gone and not moved
    mx.step(what, f"all {len(ids)} records no push can carry identical",
            "identical" if ok else f"{len(gone)} gone, {len(moved)} changed", ok,
            [f"  gone {u}" for u in gone[:20]] + [f"  changed {u}" for u in moved[:20]])
    return ok


def _pick(lv, base, held):
    """A pulled structure on a mapped layer, with a mapped field to edit."""
    singles = {s["loc_id"]: s for s in base.get("singleLOCs", [])}
    for lm in lv.plugin.layer_mappings:
        layer = QgsProject.instance().mapLayer(lm.layer_id)
        if not isinstance(layer, QgsVectorLayer) or not lm.category_id:
            continue
        if QgsWkbTypes.geometryType(layer.wkbType()) != QgsWkbTypes.PointGeometry:
            continue
        if layer.fields().indexOf("_loc_id") < 0:
            continue
        fms = [fm for fm in lm.field_mappings
               if fm.qgis_field and fm.loc_field and fm.loc_field not in _ESSENTIAL]
        uid_q = lm.qgis_field_for("Unique Asset Identifier")
        if not fms or not uid_q:
            continue
        for f in sorted(layer.getFeatures(), key=lambda f: str(f[uid_q])):
            lid = str(f["_loc_id"])
            if lid in singles and lid not in held:
                return dict(layer=layer, fid=f.id(), lid=lid, uid=str(f[uid_q]),
                            fq=fms[0].qgis_field, lf=fms[0].loc_field, rec=singles[lid])
    return None


def _save(layer, fn):
    assert layer.startEditing() or layer.isEditable()
    fn()
    assert layer.commitChanges(), layer.commitErrors()


@title("ASU · push, edit, remove, add back, push again; uncategorised records untouched")
def test_live_asu_push(mx):
    lv = mx.lv
    if not mx.capture:
        pytest.skip("ASU-shaped locations are tested with capture mode ON")
    pull(lv)
    base = mx.baseline
    held = _uncarried(base)
    act(lv, f"{len(held)} records have no category or sit on a route whose cable has none")

    # 1. unedited pull → push
    _seen, _ok = mx.push("unedited pull → push", want_prompt=None)
    s1 = mx.server()
    ok, lines = expect(diff(base, s1))
    mx.step("LOC after the unedited push", "identical", "identical" if ok else "differs", ok, lines)
    _held_untouched(mx, "records no push can carry, after the unedited push", base, s1, held)

    p = _pick(lv, base, held)
    if p is None:
        mx.step("structure to edit, remove and add back", "one on a mapped layer",
                "none on this location (nothing but uncategorised records)", True)
        return
    act(lv, f"Structure for the edit / remove / add back: {p['uid']} ({p['lf']})")

    # 2. edit one field → push: only that value changes, keys outside the
    #    category (ASU: Size, Lid Type, ...) keep their values
    value = f"ASU-QA-{uuid.uuid4().hex[:6]}"
    layer = p["layer"]
    _save(layer, lambda: layer.changeAttributeValue(
        p["fid"], layer.fields().indexOf(p["fq"]), value))
    act(lv, f"Action: attribute table → {p['uid']}.{p['lf']} = {value!r} → Save Edits")
    mx.push(f"{p['uid']}.{p['lf']} edited → push", want_prompt=None)
    s2 = mx.server()
    mx.check("LOC after the edit", s1, s2, changed={p["lid"]: ["fields"]})
    before_f = p["rec"].get("fields") or {}
    after_f = records(s2)[p["lid"]][1].get("fields") or {}
    kept = [k for k, v in before_f.items() if k != p["lf"] and after_f.get(k) == v]
    lost = [f"{k}: {v!r} → {after_f.get(k)!r}" for k, v in before_f.items()
            if k != p["lf"] and after_f.get(k) != v]
    mx.step("the edited record keeps its other field values", "all kept",
            f"{len(kept)} kept, {len(lost)} changed", not lost and after_f.get(p["lf"]) == value,
            [f"  {x}" for x in lost[:20]] + [f"  {p['lf']} = {after_f.get(p['lf'])!r}"])
    _held_untouched(mx, "records no push can carry, after the edit", base, s2, held)

    # 3. remove it → push → Yes: only it leaves LOC
    f = next(x for x in layer.getFeatures() if x.id() == p["fid"])
    again = QgsFeature(layer.fields())
    again.setAttributes([None if n.startswith("_") else f[n] for n in layer.fields().names()])
    again.setGeometry(QgsGeometry(f.geometry()))
    _save(layer, lambda: layer.deleteFeature(p["fid"]))
    act(lv, f"Action: select {p['uid']} → Delete Selected → Save Edits")
    mx.push(f"{p['uid']} removed → push → Yes", want_prompt=[p["lid"]])
    s3 = mx.server()
    mx.check("LOC after the removal", s2, s3, removed=[p["lid"]])
    _held_untouched(mx, "records no push can carry, after the removal", base, s3, held)

    # 4. add it back where it stood → push: LOC restores it from the bin
    _save(layer, lambda: layer.addFeature(again))
    act(lv, f"Action: Add Point Feature → {p['uid']} drawn back where it stood → Save Edits")
    mx.push(f"{p['uid']} added back → push", want_prompt=None)
    s4 = mx.server()
    back = p["lid"] in records(s4)
    mx.step(f"{p['uid']} restored under its old id", "same id as before",
            "same id" if back else "not restored under its old id", back)
    ok, lines = expect(diff(s2, s4), allow_changed=[p["lid"]])
    mx.step("LOC after the add-back equals LOC before the removal", "identical",
            "identical" if ok else "differs", ok, lines)
    _held_untouched(mx, "records no push can carry, after the add-back", base, s4, held)

    # 5. push again from the same map: nothing to do
    mx.push("push again from the same map", want=(0, 0), want_prompt=None)
    s5 = mx.server()
    ok, lines = expect(diff(s4, s5))
    mx.step("LOC unchanged by the push again", "identical", "identical" if ok else "differs",
            ok, lines)
