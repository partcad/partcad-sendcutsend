#
# PartCAD, 2026
#
# Licensed under Apache License, Version 2.0.
#
"""Whether SendCutSend would make a part: measured from its STEP model, held to SendCutSend's numbers.

The catalogue and specifications here are SendCutSend's own, trimmed to a few
SKUs (see 'data/'): 6061-T6 aluminium, which it cuts and does not bend, in
0.063", 0.125" and 0.250"; 5052-H32, which it bends, in 0.063" and 0.125"; and
clear and black acrylic. The parts are built with build123d and written to STEP,
which is what PartCAD sends.
"""

import base64
import copy
import importlib.util
import json
import os
import runpy
import tempfile
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "sendcutsend.py")
DATA = os.path.join(ROOT, "tests", "data")

# Imported as a module, which runs no API (see the end of the script).
_spec = importlib.util.spec_from_file_location("sendcutsend", SCRIPT)
scs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scs)

AL6061 = "//pub/std/manufacturing/material/metal:al-6061-t6"
AL5052 = "//pub/std/manufacturing/material/metal:al-5052-h32"
PMMA = "//pub/std/manufacturing/material/plastic:pmma"
INCH = 25.4


def _load(name):
    with open(os.path.join(DATA, name)) as stream:
        return scs.by_sku(json.load(stream))


@pytest.fixture
def catalog():
    return _load("catalog.json")


@pytest.fixture
def specs():
    return _load("specs.json")


#
# Parts, as STEP
#


bd = pytest.importorskip("build123d")


def step_of(shape) -> bytes:
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "part.step")
        bd.export_step(shape, path)
        with open(path, "rb") as stream:
            return stream.read()


def plate(length=100.0, width=60.0, thickness=3.175, holes=((-42, -22, 6.0), (42, 22, 6.0))):
    shape = bd.Box(length, width, thickness)
    for x, y, diameter in holes:
        shape -= bd.Pos(x, y, 0) * bd.Cylinder(diameter / 2.0, 2 * thickness)
    return shape


def angle(thickness=1.6, radius=0.9, flange=30.0, width=40.0):
    """An L bent through 90 degrees: two flanges joined by a quarter of a ring, inside radius 'radius'."""
    outer = radius + thickness
    ring = bd.Rot(90, 0, 0) * bd.Cylinder(outer, width) - bd.Rot(90, 0, 0) * bd.Cylinder(radius, width)
    ring &= bd.Pos(-outer / 2.0, 0, -outer / 2.0) * bd.Box(outer, width, outer)
    horizontal = bd.Pos(flange / 2.0, 0, -(radius + outer) / 2.0) * bd.Box(flange, width, thickness)
    vertical = bd.Pos(-(radius + outer) / 2.0, 0, flange / 2.0) * bd.Box(thickness, width, flange)
    return ring + horizontal + vertical


def part(material=AL6061, color=None, finish="none", method="subtractive"):
    return {"material": material, "color": color, "finish": finish, "manufacturing": {"method": method}}


def review(shape, catalog, specs, **declared):
    return scs.review(part(**declared), scs.measure(step_of(shape)), catalog, specs)


def errors(findings):
    return [finding["message"] for finding in findings if finding["severity"] == "error"]


def warnings(findings):
    return [finding["message"] for finding in findings if finding["severity"] == "warning"]


def notes(findings):
    return [finding["message"] for finding in findings if finding["severity"] == "info"]


#
# What it says it can do
#


def test_it_takes_step_and_cuts_and_bends():
    caps = scs.caps()
    assert caps["formats"] == ["step"]
    assert caps["methods"] == ["subtractive", "sheet_metal"]
    assert caps["apis"] == ["test"]


def test_it_lists_the_materials_it_stocks_by_the_names_parts_use():
    materials = scs.caps()["materials"]
    assert {"name": "anodized"} in materials[AL6061]["finishes"]
    assert {"name": "natural"} in materials[AL6061]["colors"]
    # A sheet that comes in colours offers each.
    assert {"name": "black"} in materials[PMMA]["colors"]
    assert materials[PMMA]["finishes"] == [{"name": "none"}]
    # Not what it does not stock.
    assert "//pub/std/manufacturing/material/metal:steel-1018" not in materials


def test_its_caps_need_no_network(monkeypatch):
    """So that whether a part is routed here never depends on the network: only the test does."""

    def fetch_json(*args, **kwargs):
        raise AssertionError("caps fetched %r" % (args,))

    monkeypatch.setattr(scs, "fetch_json", fetch_json)
    assert scs.caps()["materials"]


#
# Reading SendCutSend's numbers
#


@pytest.mark.parametrize(
    "written, read",
    [("44 x 30", (44.0, 30.0)), ("3.0x3.0", (3.0, 3.0)), ("0.375x0.25", (0.375, 0.25)), ("1 x 3", (3.0, 1.0))],
)
def test_a_size_is_read_larger_side_first(written, read):
    assert scs.size(written) == read


@pytest.mark.parametrize("written", [None, "", "N/A"])
def test_no_size_is_none(written):
    assert scs.size(written) is None


def test_a_number_of_inches_is_read_however_it_is_written():
    assert scs.inches("+0.005") == 0.005
    assert scs.inches("0.063") == 0.063
    assert scs.inches(0.375) == 0.375
    assert scs.inches("N/A") is None


def test_a_file_is_read_as_it_is(tmp_path):
    path = tmp_path / "catalog.json"
    path.write_text('{"materials": []}')
    assert scs.fetch_json(str(path)) == {"materials": []}
    assert scs.fetch_json("file://" + str(path)) == {"materials": []}


def test_a_catalogue_that_cannot_be_had_is_an_error():
    with pytest.raises(RuntimeError, match="could not be fetched"):
        scs.fetch_json("http://127.0.0.1:9/no-catalogue-here.json")


#
# Measuring a part
#


def test_a_plate_is_measured_as_a_sheet():
    measured = scs.measure(step_of(plate()))
    assert measured["solids"] == 1
    assert measured["thickness"] == pytest.approx(3.175, abs=1e-3)
    assert measured["extent"] == pytest.approx([100.0, 60.0, 3.175], abs=1e-3)
    assert measured["holes"] == pytest.approx([6.0, 6.0], abs=1e-3)
    assert measured["bends"] == []
    assert measured["levels"] == []


def test_a_plate_drawn_at_an_angle_is_as_large_as_it_is():
    # Not the box along the model's axes: the smallest one around the plate.
    tilted = bd.Rot(20, 35, 30) * plate()
    assert scs.measure(step_of(tilted))["extent"] == pytest.approx([100.0, 60.0, 3.175], abs=1e-3)


def test_a_round_plate_is_as_large_as_its_diameter():
    disc = bd.Cylinder(25.0, 3.175) - bd.Cylinder(4.0, 8.0)
    assert scs.measure(step_of(disc))["extent"] == pytest.approx([50.0, 50.0, 3.175], abs=1e-2)


def test_rounded_corners_are_not_holes():
    rounded = bd.fillet(plate(holes=()).edges().filter_by(bd.Axis.Z), radius=4)
    assert scs.measure(step_of(rounded))["holes"] == []


def test_a_bend_is_measured_with_its_radius_and_angle():
    measured = scs.measure(step_of(angle(thickness=1.6, radius=0.9)))
    assert measured["thickness"] == pytest.approx(1.6, abs=1e-3)
    assert len(measured["bends"]) == 1
    assert measured["bends"][0]["radius"] == pytest.approx(0.9, abs=1e-3)
    assert measured["bends"][0]["angle"] == pytest.approx(90.0, abs=1e-3)


#
# What SendCutSend would say
#


def test_a_plate_of_a_stocked_sheet_is_made(catalog, specs):
    findings = review(plate(), catalog, specs)
    assert errors(findings) == []
    assert warnings(findings) == []
    assert any(note.startswith("cut from ALU6061-125") for note in notes(findings))


def test_a_thickness_it_does_not_stock_is_not(catalog, specs):
    found = errors(review(plate(thickness=2.0), catalog, specs))
    assert len(found) == 1
    assert 'only in 0.063", 0.125", 0.250"' in found[0]


def test_a_metric_thickness_within_what_the_sheet_is_sold_to_comes_out_as_the_sheet(catalog, specs):
    findings = review(plate(thickness=3.1), catalog, specs)
    assert errors(findings) == []
    assert any("comes out that thick" in warning for warning in warnings(findings))


def test_a_hole_smaller_than_it_cuts_is_not(catalog, specs):
    found = errors(review(plate(holes=((0, 0, 0.5),)), catalog, specs))
    assert len(found) == 1
    assert "smaller than the smallest hole" in found[0]


def test_a_part_larger_than_it_makes_is_not(catalog, specs):
    # ALU6061-125 is priced up to 68" x 44" and made up to 119" x 59".
    found = errors(review(plate(length=3100.0, holes=()), catalog, specs))
    assert any("larger than the largest part SendCutSend cuts from ALU6061-125" in error for error in found)


def test_a_part_larger_than_it_prices_is_made_on_a_custom_quote(catalog, specs):
    findings = review(plate(length=2000.0, holes=()), catalog, specs)
    assert errors(findings) == []
    assert any("custom quote from its Commercial Projects Team" in warning for warning in warnings(findings))


def test_a_catalogue_from_before_the_custom_quote_has_one_largest_size(catalog, specs):
    # The files up to April 2026: 'max_part_size', and nothing about quotes.
    catalog, specs = copy.deepcopy(catalog), copy.deepcopy(specs)
    for entry in (catalog["ALU6061-125"], specs["ALU6061-125"]["cutting_specs"]):
        entry.pop("max_instant_pricing_part_size", None)
        entry.pop("max_custom_quote_part_size", None)
    catalog["ALU6061-125"]["max_part_size"] = "44 x 30"
    found = errors(review(plate(length=1200.0, holes=()), catalog, specs))
    assert any("larger than the largest part" in error for error in found)


def test_a_part_smaller_than_it_cuts_is_not(catalog, specs):
    found = errors(review(plate(length=5.0, width=5.0, thickness=1.6, holes=()), catalog, specs))
    assert any("smaller than the smallest part" in error for error in found)


def test_a_pocket_is_not_cut_from_sheet(catalog, specs):
    pocketed = plate(thickness=6.35, holes=()) - bd.Pos(0, 0, 2) * bd.Box(20, 20, 4)
    findings = review(pocketed, catalog, specs)
    assert any("it is not one thickness" in error for error in errors(findings))
    # And what it could be instead: two parts, the first cut, the second made from it.
    (split,) = [warning for warning in warnings(findings) if "split into two" in warning]
    assert split.startswith('one step could be split into two: cut out of ALU6061-250 (0.250" (6.35 mm)) first')
    assert "source: <the first>" in split


def test_a_part_of_one_thickness_is_not_told_to_split(catalog, specs):
    assert not any("split into two" in warning for warning in warnings(review(plate(), catalog, specs)))


def test_a_bevel_is_not_cut_square(catalog, specs):
    bevelled = bd.chamfer(plate(holes=()).edges().group_by(bd.Axis.Z)[-1], length=1)
    found = errors(review(bevelled, catalog, specs))
    assert any("at an angle to the sheet" in error for error in found)


def test_two_solids_are_two_parts(catalog, specs):
    pair = bd.Compound([plate(holes=()), bd.Pos(200, 0, 0) * plate(holes=())])
    found = errors(review(pair, catalog, specs))
    assert found == ["it is 2 solids: SendCutSend makes a part out of one piece of sheet, so one solid is one part"]


def test_a_part_with_no_material_cannot_be_cut(catalog, specs):
    found = errors(review(plate(), catalog, specs, material=None))
    assert found == ["it declares no material: SendCutSend has to be told which sheet to cut it from"]


def test_a_material_it_does_not_stock_is_not_cut(catalog, specs):
    found = errors(review(plate(), catalog, specs, material="//pub/std/manufacturing/material/metal:steel-1018"))
    assert found == ["SendCutSend does not stock //pub/std/manufacturing/material/metal:steel-1018"]


def test_a_grade_is_found_whichever_case_the_catalogue_writes_it_in(catalog, specs):
    catalog = copy.deepcopy(catalog)
    for entry in catalog.values():
        entry["name"] = entry["name"].lower()
    findings = review(plate(), catalog, specs)
    assert errors(findings) == []
    assert any(note.startswith("cut from ALU6061-125") for note in notes(findings))


def test_the_billet_it_machines_is_not_taken_for_a_sheet(catalog, specs):
    # ALU6061A-CNC is '6061 T6 Aluminum' too, and has no thickness: taken for
    # a sheet, it was one nothing thick, and a foil was cut from it.
    findings = review(plate(thickness=0.03, holes=()), catalog, specs)
    assert not any("ALU6061A-CNC" in finding["message"] for finding in findings)
    found = errors(findings)
    assert len(found) == 1
    assert 'only in 0.063", 0.125", 0.250"' in found[0]


def test_a_sheet_out_of_stock_cannot_be_ordered(catalog, specs):
    # As the files up to April 2026 said it.
    catalog = copy.deepcopy(catalog)
    catalog["ALU6061-125"]["out_of_stock"] = True
    found = errors(review(plate(), catalog, specs))
    assert any("out of stock" in error for error in found)


def test_a_sheet_it_does_not_bend_is_not_bent(catalog, specs):
    found = errors(review(angle(thickness=1.6, radius=0.9), catalog, specs, method="sheet_metal"))
    assert any("SendCutSend does not bend ALU6061-063" in error for error in found)


def test_a_sheet_it_bends_is_bent(catalog, specs):
    findings = review(angle(thickness=1.6, radius=0.9), catalog, specs, material=AL5052, method="sheet_metal")
    assert errors(findings) == []
    assert "1 bend, ordered as SendCutSend's bending service" in notes(findings)


def test_a_bend_radius_other_than_its_tooling_s_is_a_warning(catalog, specs):
    findings = review(angle(thickness=1.6, radius=5.0), catalog, specs, material=AL5052, method="sheet_metal")
    assert errors(findings) == []
    assert any("inside radius" in warning for warning in warnings(findings))


@pytest.mark.parametrize("finish", ["anodized", "powder coated", "none"])
def test_a_finish_it_offers_is_had(catalog, specs, finish):
    assert errors(review(plate(), catalog, specs, finish=finish)) == []


def test_a_finish_it_does_not_offer_is_not(catalog, specs):
    assert errors(review(plate(), catalog, specs, finish="gold leaf")) == [
        "it is to be gold leaf, which is not a finish SendCutSend offers"
    ]


def test_a_colour_picks_the_sheet(catalog, specs):
    findings = review(plate(thickness=3.0), catalog, specs, material=PMMA, color="black")
    assert errors(findings) == []
    assert any(note.startswith("cut from ACRYLICBK-118") for note in notes(findings))


#
# As PartCAD runs it
#


def test_the_test_api_answers_for_every_part_in_the_cart():
    request = {
        "api": "test",
        "parameters": {
            "catalogUrl": os.path.join(DATA, "catalog.json"),
            "specsUrl": os.path.join(DATA, "specs.json"),
        },
        "cart": {
            "qos": "normal",
            "parts": {
                "//pub/example:bracket": dict(
                    part(), name="//pub/example:bracket", count=2, format="step", binary=step_of(plate())
                ),
                "//pub/example:thin": dict(
                    part(),
                    name="//pub/example:thin",
                    count=1,
                    format="step",
                    binary=base64.b64encode(step_of(plate(thickness=2.0))).decode("ascii"),
                ),
            },
        },
    }
    output = runpy.run_path(SCRIPT, init_globals={"request": request}, run_name="test")["output"]
    assert output["passed"] is False
    failed = [finding["message"] for finding in output["findings"] if finding["severity"] == "error"]
    assert len(failed) == 1 and failed[0].startswith('thin: it is 0.079"')
    assert any(finding["message"].startswith("bracket: cut from ALU6061-125") for finding in output["findings"])


def test_the_caps_api_answers_as_caps_does():
    output = runpy.run_path(SCRIPT, init_globals={"request": {"api": "caps"}}, run_name="caps")["output"]
    assert output == scs.caps()


def test_quoting_and_ordering_ask_to_log_in_first_and_send_nothing_before():
    # Neither has a session to send, so neither reaches the network (see 'test_site.py' for the rest).
    with pytest.raises(
        Exception, match="SendCutSend quotes once you are logged in: .*'pc login <package>:sendcutsend'"
    ):
        runpy.run_path(SCRIPT, init_globals={"request": {"api": "quote", "parameters": {}}}, run_name="quote")
    cart_id = scs.encode_quote({"u": 7, "h": "app.sendcutsend.com", "t": time.time(), "l": [], "p": 0})
    request = {"api": "order", "parameters": {}, "cartId": cart_id, "dryRun": True}
    with pytest.raises(
        Exception, match="SendCutSend takes orders once you are logged in: .*'pc login <package>:sendcutsend'"
    ):
        runpy.run_path(SCRIPT, init_globals={"request": request}, run_name="order")


#
# Against the real files, as fetched: 'SCS_LIVE=1 pytest -m live'
#

live = pytest.mark.skipif(os.environ.get("SCS_LIVE") != "1", reason="reads SendCutSend's site: set SCS_LIVE=1")


@pytest.mark.live
@live
def test_the_real_catalogue_still_reads_as_the_one_these_tests_are_trimmed_from():
    catalog = scs.by_sku(scs.fetch_json(scs.CATALOG_URL, 0.0))
    specs = scs.by_sku(scs.fetch_json(scs.SPECS_URL, 0.0))
    # Every grade in the table is one SendCutSend still lists as a sheet.
    grades = {grade for grades in scs.GRADES.values() for grade, _ in grades}
    missing = sorted(grade for grade in grades if not scs.sheets_of({grade}, catalog))
    assert missing == [], "no longer in SendCutSend's catalogue: %s" % ", ".join(missing)
    # And a plate of what the tests use most is made, from the real numbers.
    findings = review(plate(), catalog, specs)
    assert errors(findings) == []
    assert any(note.startswith("cut from ALU6061-125") for note in notes(findings))
