"""Unit tests for core/rebase.py: records pushed with no pulled copy."""

from label_on_a_cable.core.rebase import PulledBase, rebase_payload


def _single(lid, fields, **extra):
    at = {"loc_id": lid, "unique_asset_id": "LA-001", "actual_asset_name": "LA-001",
          "origin_longitude": -6.1, "origin_latitude": 53.4, "fields": fields, **extra}
    return {"attributes": at, "fields": dict(fields)}


def _live(lid, fields, dest_fields=None):
    rec = {"loc_id": lid, "unique_asset_id": "LA-001", "actual_asset_name": "LA-001",
           "origin_longitude": -6.1, "origin_latitude": 53.4, "fields": fields}
    if dest_fields is not None:
        rec["LOCDestination"] = {"destination_fields": dest_fields}
        return {"dualLOCs": [rec]}
    return {"singleLOCs": [rec]}


def test_blank_placeholder_does_not_add_a_field_loc_never_had():
    """Own layer (no pulled copy): an empty category field went out as
    "N/A" and LOC stored it, so an unedited push updated the record
    (staging own-layers run, 2 Dec 2026)."""
    entry = _single("a", {"Color": "red", "Size": "N/A"})
    payload = {"single_locs": [entry]}
    report = rebase_payload(payload, PulledBase(), _live("a", {"Color": "red"}))
    assert entry["attributes"]["fields"] == {"Color": "red"}
    assert entry["fields"] == {"Color": "red"}
    assert report.without_base == 1 and report.local_changes == 0


def test_blank_placeholder_keeps_locs_own_blank():
    entry = _single("a", {"Color": "red", "Size": "N/A"})
    rebase_payload({"single_locs": [entry]}, PulledBase(),
                   _live("a", {"Color": "red", "Size": ""}))
    assert entry["attributes"]["fields"] == {"Color": "red", "Size": ""}


def test_field_cleared_in_qgis_still_goes_out():
    entry = _single("a", {"Color": "N/A"})
    report = rebase_payload({"single_locs": [entry]}, PulledBase(),
                            _live("a", {"Color": "red"}))
    assert entry["attributes"]["fields"] == {"Color": "N/A"}
    assert report.local_changes == 1


def test_cable_destination_fields_too():
    dual = {"loc_id": "c", "unique_asset_id": "LA-001", "actual_asset_name": "LA-001",
            "origin_longitude": -6.1, "origin_latitude": 53.4,
            "fields": {"Fibres": "N/A"},
            "LOCDestination": {"destination_fields": {"Fibres": "N/A", "Duct": "D1"}}}
    report = rebase_payload({"dual_locs": [dual]}, PulledBase(),
                            _live("c", {}, dest_fields={"Duct": "D1"}))
    assert dual["fields"] == {}
    assert dual["LOCDestination"]["destination_fields"] == {"Duct": "D1"}
    assert report.local_changes == 0


def test_blank_over_blank_base_is_not_an_edit():
    """Own layer beside the pulled layer: the pulled copy is the base, but
    the own layer has no raw JSON to patch, so its empty fields come out
    as "N/A" and read as edits (staging re-run, 2 Dec 2026: LA-001)."""
    base_rec = _live("a", {"Color": "red", "MAC": ""})["singleLOCs"][0]
    entry = _single("a", {"Color": "red", "MAC": "N/A", "Size": "N/A"})
    report = rebase_payload({"single_locs": [entry]}, PulledBase({"a": base_rec}),
                            _live("a", {"Color": "red", "MAC": ""}))
    assert entry["attributes"]["fields"] == {"Color": "red", "MAC": ""}
    assert report.local_changes == 0 and not report.base_updates


def test_blank_over_blank_base_takes_what_loc_filled_in():
    base_rec = _live("a", {"Color": "red"})["singleLOCs"][0]
    entry = _single("a", {"Color": "red", "Size": "N/A"})
    report = rebase_payload({"single_locs": [entry]}, PulledBase({"a": base_rec}),
                            _live("a", {"Color": "red", "Size": "L"}))
    assert entry["attributes"]["fields"] == {"Color": "red", "Size": "L"}
    assert report.local_changes == 0


def test_cable_destination_blank_over_blank_base():
    rec = {"loc_id": "c", "unique_asset_id": "LA-001", "actual_asset_name": "LA-001",
           "origin_longitude": -6.1, "origin_latitude": 53.4, "fields": {},
           "LOCDestination": {"destination_fields": {"Duct": "D1"}}}
    import copy
    dual = copy.deepcopy(rec)
    dual["LOCDestination"]["destination_fields"]["Fibres"] = "N/A"
    report = rebase_payload({"dual_locs": [dual]}, PulledBase({"c": copy.deepcopy(rec)}),
                            {"dualLOCs": [copy.deepcopy(rec)]})
    assert dual["LOCDestination"]["destination_fields"] == {"Duct": "D1"}
    assert report.local_changes == 0


def test_own_layer_record_under_a_new_loc_id_matches_loc_by_asset_id():
    """The own-layer push as it really goes out (staging re-run, 2 Dec
    2026): a loc_id LOC does not know, the asset id only on the wrapper.
    LOC matches it by asset id, so the merge must too."""
    entry = _single("new-id", {"Color": "red", "Size": "N/A"})
    entry["attributes"].pop("unique_asset_id")
    entry["unique_asset_id"] = "LA-001"
    report = rebase_payload({"single_locs": [entry]}, PulledBase(),
                            _live("a", {"Color": "red"}))
    assert entry["fields"] == {"Color": "red"}
    assert report.new_records == 0 and report.without_base == 1
    assert report.local_changes == 0


def test_asset_id_two_loc_records_share_is_not_matched():
    entry = _single("new-id", {"Color": "red", "Size": "N/A"})
    live = _live("a", {"Color": "red"})
    live["singleLOCs"].append(dict(live["singleLOCs"][0], loc_id="b"))
    report = rebase_payload({"single_locs": [entry]}, PulledBase(), live)
    assert entry["fields"]["Size"] == "N/A" and report.new_records == 1


def test_own_layer_push_keeps_keys_outside_the_category():
    """ASU Blue Light Stanchions (staging, 9 Dec 2026): LOC holds legacy
    field_1..3 and values under names the category does not list; the
    user's own layer has no column for them, and the server replaces a
    record's fields whole, so an unedited push deleted them."""
    entry = _single("new-id", {"Zone": "Zone 5", "Building": "N/A"})
    entry["attributes"].pop("unique_asset_id")
    entry["unique_asset_id"] = "LA-001"
    held = {"Zone": "Zone 5", "Building": "", "field_1": "N/A", "Lid Type": "Cast Iron"}
    report = rebase_payload({"single_locs": [entry]}, PulledBase(), _live("a", held))
    assert entry["fields"] == held
    assert report.local_changes == 0


def test_own_layer_edit_still_goes_out_beside_kept_keys():
    entry = _single("a", {"Zone": "Zone 6"})
    rebase_payload({"single_locs": [entry]}, PulledBase(),
                   _live("a", {"Zone": "Zone 5", "Size": "8x10"}))
    assert entry["fields"] == {"Zone": "Zone 6", "Size": "8x10"}


def test_own_layer_cable_destination_keeps_locs_keys():
    dual = {"loc_id": "c", "unique_asset_id": "LA-001", "actual_asset_name": "LA-001",
            "origin_longitude": -6.1, "origin_latitude": 53.4, "fields": {},
            "LOCDestination": {"destination_fields": {"Fibres": "N/A"}}}
    rebase_payload({"dual_locs": [dual]}, PulledBase(),
                   _live("c", {}, dest_fields={"destination_field_1": "", "Duct": "D1"}))
    assert dual["LOCDestination"]["destination_fields"] == {"destination_field_1": "", "Duct": "D1"}
