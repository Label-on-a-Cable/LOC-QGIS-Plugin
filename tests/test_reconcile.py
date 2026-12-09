"""Tests for push/sync reconciliation in core.export_builder.

    python -m unittest discover tests

These cover the prediction of what a push would delete.  The push is a
full replacement, so getting this wrong in either direction is costly:
under-reporting bins assets without warning, over-reporting trains
operators to click through a warning that is usually wrong.
"""

import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.join(_HERE, ".."))

import qgis_stub  # noqa: E402

qgis_stub.install()

from qgis.core import Qgis, QgsProject, QgsVectorLayer  # noqa: E402

from label_on_a_cable.core.export_builder import (  # noqa: E402
    SyncReport,
    align_route_ids,
    audit_export_coverage,
    matched_loc_ids,
    plan_deletions,
    predict_deletions,
    server_loc_index,
)
from label_on_a_cable.models.category import Category  # noqa: E402
from label_on_a_cable.models.mapping import LayerMapping  # noqa: E402

POINT = Qgis.GeometryType.Point
LINE = Qgis.GeometryType.Line


def _single(loc_id, uid):
    return {"loc_id": loc_id, "unique_asset_id": uid}


def _payload(singles=(), duals=(), multis=()):
    return {
        "single_locs": list(singles),
        "dual_locs": list(duals),
        "multiLocs": list(multis),
    }


def _sl_entry(uid, loc_id=""):
    """A standalone single as build_payload emits it."""
    return {
        "unique_asset_id": uid,
        "attributes": {"loc_id": loc_id, "unique_asset_id": uid},
    }


class ServerLocIndexTests(unittest.TestCase):
    def test_indexes_every_bucket(self):
        data = {
            "singleLOCs": [_single("s1", "NID")],
            "dualLOCs": [_single("d1", "CABLE-1")],
            "multiLoc": [{
                "id": "m1",
                "dualLoc": _single("d2", "ROUTE-A"),
                "Stops": [{"stop_id": "t1", "stopNumber": 1,
                           "singleLoc": _single("s2", "ROUTE-A_MH1")}],
            }],
        }
        index = server_loc_index(data)
        self.assertEqual(index, {
            "s1": ("NID", "single"),
            "d1": ("CABLE-1", "dual"),
            "d2": ("ROUTE-A", "dual"),
            "s2": ("ROUTE-A_MH1", "single"),
        })

    def test_tolerates_junk(self):
        self.assertEqual(server_loc_index(None), {})
        self.assertEqual(server_loc_index({}), {})


class PredictDeletionsTests(unittest.TestCase):
    def test_no_server_data_predicts_nothing(self):
        self.assertEqual(predict_deletions(_payload(), {}), [])

    def test_standalone_single_matches_on_asset_id_without_loc_id(self):
        """The hand-built-layer case: no loc_id, but the asset ID matches.

        The server's applyStandaloneSingle looks up by unique_asset_id, so
        this is an update and must not be reported as a deletion.
        """
        data = {"singleLOCs": [_single("s1", "NID")]}
        payload = _payload(singles=[_sl_entry("NID")])
        self.assertEqual(predict_deletions(payload, data), [])

    def test_standalone_single_matches_despite_stale_loc_id(self):
        data = {"singleLOCs": [_single("s1", "NID")]}
        payload = _payload(singles=[_sl_entry("NID", loc_id="wrong-uuid")])
        self.assertEqual(predict_deletions(payload, data), [])

    def test_missing_asset_is_reported(self):
        data = {"singleLOCs": [_single("s1", "NID"), _single("s2", "FDH")]}
        payload = _payload(singles=[_sl_entry("NID")])
        self.assertEqual(predict_deletions(payload, data), [("FDH", "single")])

    def test_empty_payload_reports_whole_location(self):
        data = {
            "singleLOCs": [_single("s1", "NID")],
            "dualLOCs": [_single("d1", "CABLE-1")],
        }
        self.assertEqual(
            predict_deletions(_payload(), data),
            [("CABLE-1", "dual"), ("NID", "single")],
        )

    def test_standalone_dual_matches_on_asset_id(self):
        data = {"dualLOCs": [_single("d1", "CABLE-1")]}
        payload = _payload(duals=[{"loc_id": "", "unique_asset_id": "CABLE-1"}])
        self.assertEqual(predict_deletions(payload, data), [])

    def test_type_mismatch_is_not_a_match(self):
        """A single-bucket entry cannot claim a dual record, and vice versa."""
        data = {"dualLOCs": [_single("d1", "CABLE-1")]}
        payload = _payload(singles=[_sl_entry("CABLE-1")])
        self.assertEqual(predict_deletions(payload, data), [("CABLE-1", "dual")])

    def test_routed_entries_match_on_loc_id(self):
        data = {"multiLoc": [{
            "id": "m1",
            "dualLoc": _single("d2", "ROUTE-A"),
            "Stops": [{"stop_id": "t1", "stopNumber": 1,
                       "singleLoc": _single("s2", "ROUTE-A_MH1")}],
        }]}
        payload = _payload(multis=[{
            "id": "m1",
            "dualLoc": {"loc_id": "d2", "unique_asset_id": "ROUTE-A"},
            "Stops": [{"stop_id": "t1", "stopNumber": 1,
                       "singleLoc": {"loc_id": "s2",
                                     "unique_asset_id": "ROUTE-A_MH1"}}],
        }])
        self.assertEqual(predict_deletions(payload, data), [])

    def test_routed_stop_with_lost_loc_id_matches_within_the_route(self):
        """loc-next 1.32.1: a routed stop whose loc_id the location does
        not hold matches the stop in the same route with the same asset
        ID, so it is not reported (it used to be, by loc_id only)."""
        data = {"multiLoc": [{
            "id": "m1",
            "dualLoc": _single("d2", "ROUTE-A"),
            "Stops": [{"stop_id": "t1", "stopNumber": 1,
                       "singleLoc": _single("s2", "ROUTE-A_MH1")}],
        }]}
        payload = _payload(multis=[{
            "id": "m1",
            "dualLoc": {"loc_id": "d2", "unique_asset_id": "ROUTE-A"},
            "Stops": [{"stop_id": "t1", "stopNumber": 1,
                       "singleLoc": {"loc_id": "",
                                     "unique_asset_id": "ROUTE-A_MH1"}}],
        }])
        self.assertEqual(predict_deletions(payload, data), [])


def _stop(lid, uid, n):
    return {"stopNumber": n, "singleLoc": {"loc_id": lid, "origin_id": "o-" + lid,
                                           "unique_asset_id": uid}}


def _revived():
    """Brandon, 7 Dec 2026: Vault 28 removed and pushed (binned with its
    route stops), added back and pushed: Generate minted new stop ids and
    LOC revived the binned stops under their old ones."""
    live = {"multiLoc": [{
        "id": "m1", "dualLoc": _single("d1", "OM_DUCT_1"),
        "Stops": [_stop("s1", "OM_DUCT_1_Vault 27", 1),
                  _stop("OLD", "OM_DUCT_1_Vault 28", 2)],
    }], "singleLOCs": [_single("OLDCH", "Vault 28")]}
    payload = _payload(
        singles=[_sl_entry("Vault 28", "NEWCH")],
        multis=[{"id": "m1", "dualLoc": {"loc_id": "d1", "unique_asset_id": "OM_DUCT_1"},
                 "Stops": [_stop("s1", "OM_DUCT_1_Vault 27", 1),
                           _stop("NEW", "OM_DUCT_1_Vault 28", 2)]}])
    return payload, live


class RevivedRouteRecordTests(unittest.TestCase):
    def test_revived_stop_is_not_a_field_capture(self):
        payload, live = _revived()
        plan = plan_deletions(payload, live, True, {"d1", "s1", "NEW", "NEWCH"})
        self.assertEqual(plan.kept, [])
        self.assertEqual(plan.delete, [])

    def test_revived_stop_is_not_listed_for_deletion(self):
        payload, live = _revived()
        self.assertEqual(predict_deletions(payload, live), [])

    def test_align_gives_the_stop_locs_ids(self):
        payload, live = _revived()
        changed = align_route_ids(payload, live)
        self.assertEqual(changed, [("NEW", "OLD", "OM_DUCT_1_Vault 28")])
        sl = payload["multiLocs"][0]["Stops"][1]["singleLoc"]
        self.assertEqual((sl["loc_id"], sl["origin_id"]), ("OLD", "o-OLD"))
        self.assertEqual(align_route_ids(payload, live), [])

    def test_known_ids_after_push_are_locs(self):
        """A second delete of the re-added chamber must find LOC's id."""
        payload, live = _revived()
        self.assertEqual(matched_loc_ids(payload, live), {"d1", "s1", "OLD", "OLDCH"})

    def test_stop_named_elsewhere_in_the_route_is_not_taken(self):
        payload, live = _revived()
        payload["multiLocs"][0]["Stops"].append(_stop("OLD", "OM_DUCT_1_Vault 28", 3))
        self.assertEqual(align_route_ids(payload, live), [])

    def test_two_new_stops_with_one_asset_id_take_one_record(self):
        payload, live = _revived()
        payload["multiLocs"][0]["Stops"].append(_stop("NEW2", "OM_DUCT_1_Vault 28", 3))
        self.assertEqual([c[:2] for c in align_route_ids(payload, live)], [("NEW", "OLD")])

    def test_other_route_is_not_searched(self):
        payload, live = _revived()
        payload["multiLocs"][0]["id"] = "m2"
        self.assertEqual(align_route_ids(payload, live), [])
        self.assertEqual(predict_deletions(payload, live),
                         [("OM_DUCT_1_Vault 28", "single")])


#: These tests build layers from the stub's constructor, so they only run
#: under ``python -m unittest``.  Under pytest the real QGIS is loaded and
#: tests/test_export_builder.py::TestAuditExportCoverage covers the same
#: ground with real layers.
_STUBBED = QgsProject is qgis_stub.QgsProject


@unittest.skipUnless(_STUBBED, "needs the qgis stub; see TestAuditExportCoverage")
class AuditExportCoverageTests(unittest.TestCase):
    def setUp(self):
        self.project = QgsProject.reset()

    def _map(self, layer, category_id="cat-1", enabled=True):
        return LayerMapping(
            layer_id=layer.id(), layer_name=layer.name(),
            category_id=category_id, enabled_for_export=enabled,
        )

    def test_healthy_layer_is_not_reported(self):
        layer = self.project.add(
            QgsVectorLayer("L1", "NIDs", POINT, features=3))
        cats = {"cat-1": Category(category_id="cat-1", name="NID",
                                  loc_type="single")}
        self.assertEqual(audit_export_coverage([self._map(layer)], cats), [])

    def test_empty_layer_is_not_reported(self):
        layer = self.project.add(
            QgsVectorLayer("L1", "NIDs", POINT, features=0))
        self.assertEqual(audit_export_coverage([self._map(layer)], {}), [])

    def test_uncategorised_layer_with_features_is_reported(self):
        """LOCs pulled from the Uncategorised group land in a layer with an
        empty category_id and were silently dropped from the payload."""
        layer = self.project.add(
            QgsVectorLayer("L1", "Uncategorised", POINT, features=5))
        problems = audit_export_coverage(
            [self._map(layer, category_id="")], {})
        self.assertEqual(len(problems), 1)
        name, count, reason = problems[0]
        self.assertEqual((name, count), ("Uncategorised", 5))
        self.assertIn("category", reason)

    def test_unknown_category_is_reported(self):
        layer = self.project.add(
            QgsVectorLayer("L1", "Splices", POINT, features=2))
        problems = audit_export_coverage([self._map(layer)], {})
        self.assertEqual(len(problems), 1)
        self.assertIn("Uncategorised", problems[0][2])

    def test_disabled_layer_is_reported(self):
        layer = self.project.add(
            QgsVectorLayer("L1", "NIDs", POINT, features=4))
        cats = {"cat-1": Category(category_id="cat-1", name="NID",
                                  loc_type="single")}
        problems = audit_export_coverage(
            [self._map(layer, enabled=False)], cats)
        self.assertEqual(len(problems), 1)
        self.assertIn("Create in LOC", problems[0][2])

    def test_point_layer_on_dual_category_is_reported(self):
        layer = self.project.add(
            QgsVectorLayer("L1", "Poles", POINT, features=6))
        cats = {"cat-1": Category(category_id="cat-1", name="Fiber Cable",
                                  loc_type="dual")}
        problems = audit_export_coverage([self._map(layer)], cats)
        self.assertEqual(len(problems), 1)
        self.assertIn("dual category", problems[0][2])

    def test_line_layer_on_dual_category_is_fine(self):
        layer = self.project.add(
            QgsVectorLayer("L1", "Fiber Cable", LINE, features=2))
        cats = {"cat-1": Category(category_id="cat-1", name="Fiber Cable",
                                  loc_type="dual")}
        self.assertEqual(audit_export_coverage([self._map(layer)], cats), [])


class SyncReportTests(unittest.TestCase):
    def test_not_ok_when_server_locs_are_unmatched(self):
        r = SyncReport(matched=9, total_server=14,
                       unmatched_server=[("FDH", "single")])
        self.assertFalse(r.ok)

    def test_not_ok_when_nothing_on_server(self):
        self.assertFalse(SyncReport().ok)

    def test_ok_when_everything_matched(self):
        self.assertTrue(SyncReport(matched=14, total_server=14).ok)


if __name__ == "__main__":
    unittest.main()


def _rec(loc_id, uid, cat):
    return {"loc_id": loc_id, "unique_asset_id": uid, "category": cat}


def _asu():
    """ASU, 9 Dec 2026 (Tempe › OSP Passive Fiber Hub): the routes' cables
    have no category, so the pull leaves them and their stops off the map;
    an uncategorised point lands on a layer no category is mapped to."""
    live = {
        "singleLOCs": [_rec("spare", "Spare", None), _rec("v9", "Vault 9", "VAULT")],
        "multiLoc": [{"id": "m1", "dualLoc": _rec("d1", "ISTB1-CDN", None),
                      "Stops": [{"stopNumber": 1,
                                 "singleLoc": _rec("st1", "ISTB1-CDN-Vault1", "VAULT")}]}],
    }
    payload = _payload(singles=[_sl_entry("Vault 9", "v9")])
    return payload, live


class UncarriedRecordTests(unittest.TestCase):
    known = {"spare", "v9", "d1", "st1"}

    def test_capture_mode_never_deletes_what_no_push_can_carry(self):
        payload, live = _asu()
        plan = plan_deletions(payload, live, True, self.known, categories={"VAULT"})
        self.assertEqual(plan.delete, [])
        self.assertEqual(plan.kept, [])
        self.assertEqual(sorted(u for _l, u, _t in plan.held_back),
                         ["ISTB1-CDN", "ISTB1-CDN-Vault1", "Spare"])

    def test_nor_without_a_record_of_what_the_project_knows(self):
        payload, live = _asu()
        plan = plan_deletions(payload, live, True, None, categories={"VAULT"})
        self.assertEqual(plan.delete, [])

    def test_a_removed_categorised_record_is_still_deleted(self):
        payload, live = _asu()
        payload["single_locs"] = []
        plan = plan_deletions(payload, live, True, self.known, categories={"VAULT"})
        self.assertEqual([u for _l, u, _t in plan.delete], ["Vault 9"])

    def test_a_category_loc_no_longer_has_is_not_carried(self):
        payload, live = _asu()
        payload["single_locs"] = []
        plan = plan_deletions(payload, live, True, self.known, categories={"OTHER"})
        self.assertIn("Vault 9", [u for _l, u, _t in plan.held_back])
        self.assertEqual(plan.delete, [])

    def test_normal_project_still_names_them(self):
        """Without capture mode the server bins what the push leaves out,
        so the prompt must still list them."""
        payload, live = _asu()
        plan = plan_deletions(payload, live, False, self.known, categories={"VAULT"})
        self.assertEqual(sorted(u for _l, u, _t in plan.delete),
                         ["ISTB1-CDN", "ISTB1-CDN-Vault1", "Spare"])
