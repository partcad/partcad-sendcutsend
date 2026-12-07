#
# PartCAD, 2026
#
# Licensed under Apache License, Version 2.0.
#
"""SendCutSend (sendcutsend.com) as a PartCAD manufacturer: parts cut, and bent, out of sheet.

SendCutSend cuts parts out of sheet - by laser, waterjet or router - and bends
them, from the file a customer uploads. It has no API to quote or order
through: its instant quote is a web page (app.sendcutsend.com), which prices a
STEP file with no login. What it does publish is what it makes, as two JSON
files for agents to read - the catalogue (every material's SKU, thickness,
services and part sizes) and the specifications (each SKU's minimum hole,
bend radius, tolerances...) - and those are what this provider checks a part
against.

So this provider answers:

* 'caps': what PartCAD routes to it - a part cut ('subtractive') or bent
  ('sheet_metal') from one of the materials it stocks, as STEP. Read off the
  table below, without the network, so that routing never depends on it.
* 'test': whether SendCutSend would make each part it is sent, as
  'pc qual test -f manufacturability' asks: the part is measured from its STEP
  model (one solid, one thickness, its size, holes and bends) and held to the
  catalogue and specifications of the SKU of its material and thickness. Each
  finding is an error (it would not make it), a warning (it would, but not
  exactly as modelled) or a note. Fetching the two files is the one thing that
  can fail, and then the test fails: it cannot pass without SendCutSend's own
  numbers.
* 'quote' and 'order': not available, and saying where to go instead.
"""

import base64
import contextlib
import hashlib
import http.cookiejar
import json
import math
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

# Where SendCutSend publishes them for agents: its 'robots.txt' keeps crawlers
# off the rest of app.sendcutsend.com and allows these two. (The copies on its
# CDN, which this read first, stopped being updated in April 2026.)
CATALOG_URL = "https://app.sendcutsend.com/sendcutsend-catalog.json"
SPECS_URL = "https://app.sendcutsend.com/sendcutsend-specs.json"
QUOTE_URL = "https://app.sendcutsend.com"

# How long a fetched catalogue is reused, in hours. SendCutSend regenerates the
# files daily at most.
CATALOG_MAX_AGE_HOURS = 24.0

INCH = 25.4  # mm

# What the catalogue's SKUs are cut by, and the PartCAD methods that ask for it.
METHODS = ["subtractive", "sheet_metal"]

METAL = "//pub/std/manufacturing/material/metal:"
PLASTIC = "//pub/std/manufacturing/material/plastic:"

# PartCAD's standard materials, by the reference a part names them by, and the
# SendCutSend grades (the catalogue's 'name') each one is, with the colour each
# grade is. A grade whose sheet comes in colours is listed once per colour, and
# a part's colour then picks among them.
#
# Only what is the same material: a part that names an alloy SendCutSend does
# not stock (1018, 6082...) is not routed here, rather than quietly cut from
# the nearest. The base alloys are listed where the temper SendCutSend stocks
# is the one the catalogue defaults them to.
GRADES = {
    METAL + "al-5052": [("5052 H32 Aluminum", "natural")],
    METAL + "al-5052-h32": [("5052 H32 Aluminum", "natural")],
    METAL + "al-6061": [("6061 T6 Aluminum", "natural")],
    METAL + "al-6061-t6": [("6061 T6 Aluminum", "natural")],
    METAL + "al-7075": [("7075 T6 Aluminum", "natural")],
    METAL + "al-7075-t6": [("7075 T6 Aluminum", "natural")],
    METAL + "al-2024": [("2024 T3 Aluminum", "natural")],
    METAL + "al-2024-t3": [("2024 T3 Aluminum", "natural")],
    METAL + "steel-a36": [("A36/1008 Mild Steel", "natural")],
    METAL + "steel-4130": [("4130 Chromoly", "natural")],
    METAL + "ss-304": [("Stainless Steel (304 Series)", "natural")],
    METAL + "ss-316l": [("Stainless Steel (316 Series)", "natural")],
    METAL + "ti-6al-4v": [("Grade 5 Titanium", "natural")],
    METAL + "ti-cp": [("Grade 2 Titanium", "natural")],
    METAL + "ti-grade-2": [("Grade 2 Titanium", "natural")],
    METAL + "cu-c110": [("Copper", "natural")],
    METAL + "brass": [("Brass", "natural")],
    PLASTIC + "abs": [("ABS Black", "black"), ("ABS White", "white")],
    PLASTIC
    + "pmma": [
        ("Acrylic-Clear", "clear"),
        ("Acrylic-Black", "black"),
        ("Acrylic-White", "white"),
        ("Acrylic-Red", "red"),
        ("Acrylic-Blue", "blue"),
        ("Acrylic-Green", "green"),
        ("Acrylic-Yellow", "yellow"),
        ("Acrylic-Dark Grey", "dark grey"),
        ("Acrylic-Light Grey", "light grey"),
        ("Acrylic-Mirror", "mirror"),
    ],
    PLASTIC + "pc": [("Polycarbonate-Clear", "clear"), ("Polycarbonate-Black", "black")],
    PLASTIC + "hdpe": [("HDPE Black", "black"), ("HDPE White", "white")],
    PLASTIC + "uhmwpe": [("UHMW Black", "black"), ("UHMW White", "white")],
    PLASTIC + "pom": [("Delrin", "natural")],
    PLASTIC + "pp": [("Clear Polypropylene Sheet", "clear")],
    PLASTIC + "cfrp": [("Carbon Fiber", "black")],
    PLASTIC + "gfrp": [("G10 Black Fiberglass", "black")],
    PLASTIC + "nbr": [("Synthetic Nitrile Rubber (nbr, Buna-N)", "black")],
    PLASTIC + "fkm": [("Viton Rubber (fkm)", "black")],
}

# The finishes a part may name, and the catalogue's service that gives each.
# 'none' needs none.
FINISHES = {
    "none": None,
    "anodized": "anodizing",
    "anodised": "anodizing",
    "powder coated": "powder",
    "powder-coated": "powder",
    "powder": "powder",
    "plated": "plating",
    "zinc plated": "plating",
}

# Which finishes 'caps' offers for a grade, before the catalogue says exactly
# which thickness has which service: what SendCutSend offers the family.
FAMILY_FINISHES = {
    "aluminum": ["none", "anodized", "powder coated"],
    "steel": ["none", "powder coated", "plated"],
    "metal": ["none", "powder coated"],
    "other": ["none"],
}

# How far apart two numbers may be and still be one, in mm: what a STEP file
# carries through a round trip, and far below anything SendCutSend cuts to.
EPSILON = 1e-3

# How near a modelled thickness is to a SKU's for the two to be the same sheet:
# 0.001", well inside every thickness tolerance in the specifications.
SAME_THICKNESS_IN = 0.001

ERROR = "error"
WARNING = "warning"
INFO = "info"

# What a part that is not one thickness could be made as: two steps rather than
# one, and so two parts, the first the second's intermediate state.
TWO_STEPS = (
    "one step could be split into two: cut out of %s (%s) first, then milled or engraved. Model it as two "
    "parts: the first as it is after cutting - its outline through the whole sheet, its pockets and steps "
    "filled in - which SendCutSend can cut, and this one made from it ('manufacturing: {method: subtractive, "
    'source: <the first>}\'), marked "build" in Build vs Buy or made by a shop that mills or engraves'
)


#
# What it can do
#


def family(grade: str) -> str:
    lowered = grade.lower()
    if "aluminum" in lowered:
        return "aluminum"
    if "steel" in lowered or "chromoly" in lowered:
        return "steel"
    if any(word in lowered for word in ("titanium", "copper", "brass")):
        return "metal"
    return "other"


def caps() -> dict:
    """What PartCAD routes here: the materials of the table above, cut or bent, sent as STEP."""
    materials = {}
    for material, grades in GRADES.items():
        colors = []
        finishes = []
        for grade, color in grades:
            if color not in colors:
                colors.append(color)
            for finish in FAMILY_FINISHES[family(grade)]:
                if finish not in finishes:
                    finishes.append(finish)
        materials[material] = {
            "colors": [{"name": color} for color in colors],
            "finishes": [{"name": finish} for finish in finishes],
        }
    return {"materials": materials, "formats": ["step"], "methods": list(METHODS), "apis": ["test"]}


#
# SendCutSend's own numbers
#


def fetch_json(url: str, max_age_hours: float = CATALOG_MAX_AGE_HOURS) -> dict:
    """The JSON at 'url': a path or 'file://' read as it is, else fetched, and reused for 'max_age_hours'.

    Raises when it cannot be had: a stale copy is not used past its age, since
    what changes in it is what SendCutSend makes.
    """
    if url.startswith("file://"):
        url = url[len("file://") :]
    if os.path.exists(url):
        with open(url, "rb") as stream:
            return json.load(stream)

    directory = os.path.join(tempfile.gettempdir(), "partcad-sendcutsend")
    path = os.path.join(directory, hashlib.sha256(url.encode("utf-8")).hexdigest()[:24] + ".json")
    try:
        if time.time() - os.path.getmtime(path) < max_age_hours * 3600.0:
            with open(path, "rb") as stream:
                return json.load(stream)
    except (OSError, ValueError):
        pass

    request = urllib.request.Request(url, headers={"User-Agent": "partcad-sendcutsend"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = response.read()
        parsed = json.loads(body)
    except Exception as e:
        raise RuntimeError("SendCutSend's specifications could not be fetched from %s: %s" % (url, e)) from e

    try:
        os.makedirs(directory, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=directory, suffix=".tmp")
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
        os.replace(temporary, path)
    except OSError:
        pass
    return parsed


def by_sku(document: dict) -> dict:
    return {entry["sku"]: entry for entry in document.get("materials") or [] if isinstance(entry, dict)}


def inches(value):
    """A number of inches as the files write one ('0.063', 0.375, '+0.005'), or None."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip().lstrip("+").rstrip('"'))
    except ValueError:
        return None


def size(value):
    """A part size as the files write one ('44 x 30', '3.0x3.0'), as (larger, smaller) inches, or None."""
    if not value or str(value).strip().upper() in ("N/A", "NONE"):
        return None
    sides = [inches(side) for side in str(value).lower().replace(" ", "").split("x")]
    if len(sides) != 2 or None in sides:
        return None
    return (max(sides), min(sides))


def mm(value_in: float) -> str:
    return '%.3f" (%.2f mm)' % (value_in, value_in * INCH)


#
# What the part is
#


def measure(step: bytes) -> dict:
    """What a STEP model is, as a sheet: its solids, thickness, extent, levels, holes and bends, in mm.

    The sheet's plane is that of its largest flat face. A part with bends is
    one whose coaxial cylinders pair up: the inside and the outside of a bend,
    each turning through the same angle, their radii a thickness apart - and
    that difference is its thickness. A flat part's thickness is the distance
    between the furthest-apart faces parallel to the sheet, and every other
    face parallel to it is a step or a pocket. A hole is a cylinder through the
    sheet that goes all the way round, facing its axis.
    """
    from OCP.Bnd import Bnd_OBB
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepBndLib import BRepBndLib
    from OCP.BRepGProp import BRepGProp
    from OCP.GeomAbs import GeomAbs_Cone, GeomAbs_Cylinder, GeomAbs_Plane
    from OCP.GProp import GProp_GProps
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_Reader
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED, TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "part.step")
        with open(path, "wb") as stream:
            stream.write(step)
        reader = STEPControl_Reader()
        if reader.ReadFile(path) != IFSelect_RetDone:
            return {"readable": False}
        reader.TransferRoots()
        shape = reader.OneShape()

    solids = 0
    explorer = TopExp_Explorer(shape, TopAbs_SOLID)
    while explorer.More():
        solids += 1
        explorer.Next()
    if solids != 1:
        return {"readable": True, "solids": solids}

    planes, cylinders, cones = [], [], 0
    explorer = TopExp_Explorer(shape, TopAbs_FACE)
    while explorer.More():
        face = _static(TopoDS, "Face")(explorer.Current())
        surface = BRepAdaptor_Surface(face)
        kind = surface.GetType()
        if kind == GeomAbs_Plane:
            props = GProp_GProps()
            _static(BRepGProp, "SurfaceProperties")(face, props)
            plane = surface.Plane()
            direction = plane.Axis().Direction()
            location = plane.Location()
            planes.append(
                {
                    "area": props.Mass(),
                    "normal": (direction.X(), direction.Y(), direction.Z()),
                    "point": (location.X(), location.Y(), location.Z()),
                }
            )
        elif kind == GeomAbs_Cylinder:
            cylinder = surface.Cylinder()
            axis = cylinder.Axis()
            direction, location = axis.Direction(), axis.Location()
            cylinders.append(
                {
                    "radius": cylinder.Radius(),
                    "axis": (direction.X(), direction.Y(), direction.Z()),
                    "point": (location.X(), location.Y(), location.Z()),
                    "span": surface.LastUParameter() - surface.FirstUParameter(),
                    "inward": face.Orientation() == TopAbs_REVERSED,
                }
            )
        elif kind == GeomAbs_Cone:
            cones += 1
        explorer.Next()

    if not planes:
        # Nothing flat to measure across: OpenCASCADE's oriented box, which is
        # a little larger than the part.
        obb = Bnd_OBB()
        _static(BRepBndLib, "AddOBB")(shape, obb, True, True, False)
        extent = sorted((2.0 * obb.XHSize(), 2.0 * obb.YHSize(), 2.0 * obb.ZHSize()), reverse=True)
        return {
            "readable": True,
            "solids": 1,
            "extent": extent,
            "cones": cones,
            "thickness": None,
            "bends": [],
            "holes": [],
            "levels": [],
            "angled": 0,
        }
    sheet = max(planes, key=lambda plane: plane["area"])
    normal, origin = sheet["normal"], sheet["point"]
    measured = {"readable": True, "solids": 1, "extent": _extent(_outline(shape), normal), "cones": cones}

    bends, paired = _bends(cylinders)
    if bends:
        thicknesses = sorted(bend["thickness"] for bend in bends)
        thickness = thicknesses[len(thicknesses) // 2]
        levels = []
    else:
        offsets = []
        for plane in planes:
            if abs(abs(_dot(plane["normal"], normal)) - 1.0) < 1e-6:
                offset = _dot(_minus(plane["point"], origin), normal)
                if not any(abs(offset - known) < EPSILON for known in offsets):
                    offsets.append(offset)
        offsets.sort()
        thickness = offsets[-1] - offsets[0]
        # Levels between the two faces of the sheet, from its top.
        levels = [offsets[-1] - offset for offset in offsets[1:-1]]
    # A flat face neither in the sheet's plane nor across it: a chamfer or a bevel.
    angled = 0
    if not bends:
        for plane in planes:
            cosine = abs(_dot(plane["normal"], normal))
            if 1e-6 < cosine < 1.0 - 1e-6:
                angled += 1

    holes = []
    for index, cylinder in enumerate(cylinders):
        if index in paired or not cylinder["inward"]:
            continue
        if bends or abs(abs(_dot(cylinder["axis"], normal)) - 1.0) < 1e-6:
            holes.append(index)
    measured.update(
        {
            "thickness": thickness,
            "bends": [{"radius": bend["radius"], "angle": bend["angle"]} for bend in bends],
            "holes": _round_holes([cylinders[index] for index in holes]),
            "levels": levels,
            "angled": angled,
        }
    )
    return measured


def _static(cls, name):
    """OCP's static method 'name' of 'cls': 'Face_s' up to OCP 7.9, 'Face' from OCP 8."""
    return getattr(cls, name + "_s", None) or getattr(cls, name)


def _outline(shape) -> list:
    """Points along every edge of 'shape', none of its curves cut short by more than a micrometre."""
    from OCP.BRep import BRep_Tool
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.GCPnts import GCPnts_QuasiUniformDeflection
    from OCP.GeomAbs import GeomAbs_Line
    from OCP.TopAbs import TopAbs_EDGE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    points = []
    explorer = TopExp_Explorer(shape, TopAbs_EDGE)
    while explorer.More():
        edge = _static(TopoDS, "Edge")(explorer.Current())
        explorer.Next()
        if _static(BRep_Tool, "Degenerated")(edge):
            continue
        curve = BRepAdaptor_Curve(edge)
        first, last = curve.FirstParameter(), curve.LastParameter()
        parameters = [first, last]
        if curve.GetType() != GeomAbs_Line:
            sampler = GCPnts_QuasiUniformDeflection(curve, 1e-3)
            if sampler.IsDone():
                parameters = [sampler.Parameter(index) for index in range(1, sampler.NbPoints() + 1)]
            else:
                parameters = [first + (last - first) * index / 256.0 for index in range(257)]
        for parameter in parameters:
            point = curve.Value(parameter)
            points.append((point.X(), point.Y(), point.Z()))
    return points


def _extent(points, normal) -> list:
    """The sides of the smallest box around 'points' with one side along 'normal', largest first.

    Across the sheet that is the smallest rectangle around the part's outline,
    which is what SendCutSend's sizes are of - not the box along the model's
    axes, which is larger for a part drawn at an angle.
    """
    helper = (1.0, 0.0, 0.0) if abs(normal[0]) < 0.9 else (0.0, 1.0, 0.0)
    u = _unit(_cross(normal, helper))
    v = _cross(normal, u)
    along = [_dot(point, normal) for point in points]
    hull = _hull([(_dot(point, u), _dot(point, v)) for point in points])
    best = None
    for index, start in enumerate(hull):
        end = hull[(index + 1) % len(hull)]
        length = math.hypot(end[0] - start[0], end[1] - start[1])
        if length < 1e-12:
            continue
        dx, dy = (end[0] - start[0]) / length, (end[1] - start[1]) / length
        xs = [x * dx + y * dy for x, y in hull]
        ys = [-x * dy + y * dx for x, y in hull]
        sides = (max(xs) - min(xs), max(ys) - min(ys))
        if best is None or sides[0] * sides[1] < best[0] * best[1]:
            best = sides
    if best is None:
        best = (0.0, 0.0)
    return sorted((best[0], best[1], max(along) - min(along)), reverse=True)


def _hull(points) -> list:
    """The convex hull of 2D 'points', counter-clockwise (Andrew's monotone chain)."""
    points = sorted(set(points))
    if len(points) < 3:
        return points

    def turn(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower, upper = [], []
    for point in points:
        while len(lower) >= 2 and turn(lower[-2], lower[-1], point) <= 0:
            lower.pop()
        lower.append(point)
    for point in reversed(points):
        while len(upper) >= 2 and turn(upper[-2], upper[-1], point) <= 0:
            upper.pop()
        upper.append(point)
    return lower[:-1] + upper[:-1]


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _unit(a):
    length = math.sqrt(_dot(a, a))
    return (a[0] / length, a[1] / length, a[2] / length)


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _minus(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _coaxial(a, b) -> bool:
    if abs(abs(_dot(a["axis"], b["axis"])) - 1.0) > 1e-6:
        return False
    between = _minus(b["point"], a["point"])
    along = _dot(between, a["axis"])
    off = _minus(between, tuple(along * component for component in a["axis"]))
    return math.sqrt(_dot(off, off)) < EPSILON


def _bends(cylinders):
    """The bends among 'cylinders': coaxial pairs turning through one angle short of a full turn."""
    bends, paired = [], set()
    for i, inner in enumerate(cylinders):
        if i in paired or inner["span"] >= 2.0 * math.pi - 1e-6:
            continue
        for j, outer in enumerate(cylinders):
            if j <= i or j in paired or outer["span"] >= 2.0 * math.pi - 1e-6:
                continue
            if abs(inner["span"] - outer["span"]) > 1e-4 or abs(inner["radius"] - outer["radius"]) < EPSILON:
                continue
            if not _coaxial(inner, outer):
                continue
            small, large = sorted((inner["radius"], outer["radius"]))
            bends.append({"radius": small, "thickness": large - small, "angle": math.degrees(inner["span"])})
            paired.update((i, j))
            break
    return bends, paired


def _round_holes(cylinders) -> list:
    """The diameters of the holes among 'cylinders': coaxial faces of one radius that go all the way round."""
    holes, used = [], set()
    for i, cylinder in enumerate(cylinders):
        if i in used:
            continue
        span = cylinder["span"]
        used.add(i)
        for j in range(i + 1, len(cylinders)):
            other = cylinders[j]
            if j not in used and abs(other["radius"] - cylinder["radius"]) < EPSILON and _coaxial(cylinder, other):
                span += other["span"]
                used.add(j)
        if span >= 2.0 * math.pi - 1e-3:
            holes.append(2.0 * cylinder["radius"])
    return sorted(holes)


#
# Whether SendCutSend would make it
#


def sheets_of(names, catalog: dict) -> list:
    """The catalogue's sheets of the grades 'names', which it writes in either case ('304 Series', '304 series').

    Not its billet, which is named for its grade too: that is machined, not cut.
    """
    folded = {name.casefold() for name in names}
    return [
        entry
        for entry in catalog.values()
        if (entry.get("name") or "").casefold() in folded and entry.get("form", "sheet") == "sheet"
    ]


def grades_of(part: dict) -> list:
    """The grades the part's material and colour can be cut from, as (grade, colour)."""
    material = part.get("material")
    grades = GRADES.get(material) or []
    color = (part.get("color") or "").strip().lower()
    if color and len(grades) > 1:
        chosen = [grade for grade in grades if grade[1] == color]
        if chosen:
            return chosen
    return grades


def review(part: dict, measured: dict, catalog: dict, specs: dict, chosen: dict = None) -> list:
    """What SendCutSend would say of 'part', modelled as 'measured', by its catalogue and specifications.

    'part' is the cart's entry for it - its material, colour, finish and how it
    is made - and the findings are '{"severity", "message"}', errors first.
    'chosen', when given, is filled with what it would be ordered as: the
    'sku', its 'nominal' thickness in inches, and the 'bends', 'cones' and
    'finish' that ordering it would have to ask for besides the cut.
    """
    findings = []
    chosen = {} if chosen is None else chosen

    def say(severity, message):
        findings.append({"severity": severity, "message": message})

    method = (part.get("manufacturing") or {}).get("method")
    if not measured.get("readable", True):
        say(ERROR, "its STEP file cannot be read")
        return findings
    solids = measured.get("solids", 1)
    if solids != 1:
        say(
            ERROR,
            (
                "it is %d solids: SendCutSend makes a part out of one piece of sheet, so one solid is one part" % solids
                if solids
                else "there is no solid in its STEP file to cut"
            ),
        )
        return findings

    material = part.get("material")
    if not material:
        say(ERROR, "it declares no material: SendCutSend has to be told which sheet to cut it from")
        return findings
    grades = grades_of(part)
    if not grades:
        say(ERROR, "SendCutSend does not stock %s" % material)
        return findings

    thickness_mm = measured.get("thickness")
    if not thickness_mm or thickness_mm <= 0.0:
        say(ERROR, "it has no flat face to be a sheet, so it has no thickness to cut it from")
        return findings
    thickness = thickness_mm / INCH

    names = {grade for grade, _ in grades}
    stocked = sheets_of(names, catalog)
    if not stocked:
        say(ERROR, "SendCutSend's catalogue no longer lists %s" % " or ".join(sorted(names)))
        return findings

    # The SKU: the sheet of its grade nearest its thickness, if within what
    # that sheet is sold to.
    nearest = min(stocked, key=lambda entry: abs((inches(entry.get("thickness")) or 0.0) - thickness))
    nominal = inches(nearest.get("thickness")) or 0.0
    spec = specs.get(nearest["sku"]) or {}
    general = spec.get("general_specs") or {}
    above = inches(general.get("thickness_tolerance_positive")) or SAME_THICKNESS_IN
    below = inches(general.get("thickness_tolerance_negative")) or SAME_THICKNESS_IN
    grade = nearest.get("name")
    if not (nominal - below - SAME_THICKNESS_IN <= thickness <= nominal + above + SAME_THICKNESS_IN):
        sizes = sorted({inches(entry.get("thickness")) for entry in stocked} - {None})
        say(
            ERROR,
            "it is %s thick, and SendCutSend cuts %s only in %s"
            % (mm(thickness), grade, ", ".join('%.3f"' % value for value in sizes)),
        )
        return findings
    sku = nearest["sku"]
    chosen.update(sku=sku, nominal=nominal, bends=len(measured.get("bends") or []), cones=measured.get("cones") or 0)
    if abs(nominal - thickness) > SAME_THICKNESS_IN:
        say(
            WARNING,
            "it is %s thick, and is cut from %s (%s %s, sold %s thick): it comes out that thick"
            % (mm(thickness), sku, grade, '%.3f"' % nominal, '+%.3f"/-%.3f"' % (above, below)),
        )
    say(INFO, "cut from %s: %s, %s, by %s" % (sku, grade, mm(nominal), nearest.get("cutting_process") or "laser"))

    # Said by the files up to April 2026; the configurator says it since.
    if nearest.get("out_of_stock"):
        say(ERROR, "%s (%s %s) is out of stock: it cannot be ordered until it is restocked" % (sku, grade, mm(nominal)))
    if nearest.get("limited_material"):
        say(INFO, "%s is a limited material: SendCutSend may stop stocking it" % sku)

    services = set(nearest.get("available_services") or [])
    cutting = spec.get("cutting_specs") or {}
    bends = measured.get("bends") or []
    extent = [value / INCH for value in (measured.get("extent") or [])]
    # A folded model is smaller than its flat pattern, which is what the sizes
    # SendCutSend states are of: what is folded is a floor under it.
    length, width = (extent[0], extent[1]) if extent else (None, None)

    def limit(key):
        return size(nearest.get(key) or cutting.get(key))

    smallest = limit("min_part_size")
    # The largest it prices on its site, and the largest it makes at all, on a
    # quote of its Commercial Projects Team. Files up to April 2026 had one
    # largest size, which was both.
    priced = limit("max_instant_pricing_part_size") or limit("max_part_size")
    largest = limit("max_custom_quote_part_size") or priced

    def larger(than):
        return length is not None and than and (length > than[0] + 1e-6 or width > than[1] + 1e-6)

    if length is not None and smallest and (length < smallest[0] - 1e-6 or width < smallest[1] - 1e-6):
        message = 'it is %.3f" x %.3f", smaller than the smallest part SendCutSend cuts from %s, %.3f" x %.3f"' % (
            length,
            width,
            sku,
            smallest[0],
            smallest[1],
        )
        if bends:
            say(WARNING, message + " - folded: unfolded it may not be")
        else:
            say(ERROR, message)
    if larger(largest):
        say(
            ERROR,
            'it is %.3f" x %.3f"%s, larger than the largest part SendCutSend cuts from %s, %.3f" x %.3f"'
            % (length, width, " folded" if bends else "", sku, largest[0], largest[1]),
        )
    elif larger(priced):
        say(
            WARNING,
            'it is %.3f" x %.3f"%s, larger than SendCutSend prices on its site from %s, %.3f" x %.3f": it is made '
            "on a custom quote from its Commercial Projects Team"
            % (length, width, " folded" if bends else "", sku, priced[0], priced[1]),
        )

    smallest_hole = inches(cutting.get("min_hole_size"))
    if smallest_hole:
        small = [diameter for diameter in measured.get("holes") or [] if diameter / INCH < smallest_hole - 1e-6]
        if small:
            say(
                ERROR,
                "%s %s across, smaller than the smallest hole SendCutSend cuts in %s, %s"
                % (
                    "a hole is" if len(small) == 1 else "%d holes are" % len(small),
                    mm(min(small) / INCH),
                    sku,
                    mm(smallest_hole),
                ),
            )

    levels = measured.get("levels") or []
    if levels:
        say(
            ERROR,
            "it is not one thickness: it has faces %s mm down from its top. SendCutSend cuts parts out of sheet "
            "through it, and cuts no pockets or steps" % ", ".join("%.2f" % level for level in sorted(levels)),
        )
        # What it can be made as instead: the step it takes here, and another.
        say(WARNING, TWO_STEPS % (sku, mm(nominal)))
    if measured.get("angled"):
        say(
            ERROR,
            "it has %d flat faces at an angle to the sheet - chamfers or bevels - and SendCutSend cuts square "
            "through it" % measured["angled"],
        )
    if measured.get("cones"):
        if "countersinking" in services:
            say(WARNING, "it has countersinks: order them as SendCutSend's countersinking service, with the part")
        else:
            say(ERROR, "it has countersinks or cones, and SendCutSend does not countersink %s" % sku)

    if bends:
        bending = spec.get("bending_specs") or {}
        if "bending" not in services:
            say(ERROR, "it is bent, and SendCutSend does not bend %s (%s %s)" % (sku, grade, mm(nominal)))
        else:
            radius = inches(bending.get("effective_bend_radius") or bending.get("bend_radius"))
            modelled = [bend["radius"] / INCH for bend in bends]
            if radius is not None:
                off = [value for value in modelled if abs(value - radius) > max(0.25 * radius, 0.005)]
                if off:
                    say(
                        WARNING,
                        "it is bent to an inside radius of %s, and SendCutSend bends %s to %s with its tooling: "
                        "the flanges come out of a flat pattern worked out for that" % (mm(off[0]), sku, mm(radius)),
                    )
            steepest = inches(bending.get("max_bend_angle"))
            angles = [bend["angle"] for bend in bends]
            if steepest and max(angles) > steepest + 1e-6:
                say(
                    ERROR,
                    "it is bent through %.1f degrees, and SendCutSend bends %s through %.0f at most"
                    % (max(angles), sku, steepest),
                )
            say(
                INFO,
                "%d bend%s, ordered as SendCutSend's bending service" % (len(bends), "" if len(bends) == 1 else "s"),
            )
        if method and method != "sheet_metal":
            say(WARNING, "it is bent, and says it is made '%s' rather than 'sheet_metal'" % method)
    elif method == "sheet_metal":
        say(INFO, "it is flat: nothing to bend")

    finish = (part.get("finish") or "none").strip().lower()
    finish = finish.rsplit(":", 1)[-1]
    if finish and finish != "none":
        chosen["finish"] = finish
        service = FINISHES.get(finish)
        if service is None:
            say(ERROR, "it is to be %s, which is not a finish SendCutSend offers" % finish)
        elif service not in services:
            say(ERROR, "it is to be %s, and SendCutSend does not offer %s for %s" % (finish, service, sku))

    findings.sort(key=lambda finding: {ERROR: 0, WARNING: 1, INFO: 2}[finding["severity"]])
    return findings


def binary_of(part: dict):
    binary = part.get("binary")
    if isinstance(binary, str):
        binary = base64.b64decode(binary)
    return binary


def label_of(name: str) -> str:
    """What a part is called in what is said of it: its name, without its package."""
    return name.rsplit(":", 1)[-1]


def count_of(part: dict) -> int:
    try:
        return max(1, int(part.get("count") or 1))
    except (TypeError, ValueError):
        return 1


#
# SendCutSend's own site: the second level of the test, quoting and ordering
#
# SendCutSend publishes no API. Its web app, app.sendcutsend.com, is a page
# that calls a JSON API of SendCutSend's own, and this plugin calls that API
# the way the page does, signed in as the user ('pc login'). None of it is
# published or promised, so everything it answers is checked against what this
# plugin knows of it, and an answer that is not as known is reported as exactly
# what changed, with where to send the fix: a WebChanged error. Nothing is ever
# ordered or paid for on an answer that was not understood.
#
# SendCutSend asks automated clients for a second between requests at least,
# and to automate checkout only with the user's explicit authorisation. The
# first is 'REQUEST_GAP', kept across every run of this plugin on the machine.
# The second is 'order', which PartCAD's 'pc supply order' calls only after
# showing what it would cost and the user agreeing to it, and which never
# charges more than was agreed.

APP_URL = "https://app.sendcutsend.com"
PLUGIN_URL = "https://github.com/partcad/partcad-sendcutsend"
PULL_REQUESTS_URL = PLUGIN_URL + "/pulls"
# Pages of the web app, after its address. The settings asks a visitor to log
# in, and shows the account settings - '.account-settings' - once they have.
LOGIN_PAGE = "/customer#/settings/account"
LOGGED_IN_SELECTOR = ".account-settings"
PAYMENTS_PAGE = "/customer#/settings/payments"
ADDRESSES_PAGE = "/customer#/settings/addresses"
CART_PAGE = "/customer#/cart"
ORDERS_PAGE = "/customer#/orders"
ORDER_PAGE = "/customer#/orders/%s"
LOGIN_HINT = (
    "'pc login <package>:sendcutsend', <package> being what your partcad.yaml imports this package as "
    "(as in 'pc login sendcutsend:sendcutsend')"
)

# The cookie that holds a session of the web app, signed in or not.
SESSION_COOKIE = "_sendcutsend_session"
# The version of the web app's drawing processing this plugin uploads for: the
# page's 'appData.drawing_api_version'. Before 6, a drawing was converted by
# another service first.
DRAWING_API_VERSION = 6
# Seconds between requests to SendCutSend, from any run of this plugin here.
REQUEST_GAP = 1.1
# How often, and for how long, a drawing being processed is looked at again.
# Under the three minutes PartCAD gives a plugin's answer ('plugin.query.timeout'),
# so that a drawing still processing is said as that rather than as a plugin
# that did not answer.
POLL_SECONDS = 2.0
PROCESSING_TIMEOUT = 150.0
# How old a quote may be when it is ordered.
QUOTE_MAX_AGE_DAYS = 7

# What SendCutSend charges in, and so what every total here is in.
CURRENCY = "USD"

# How far apart SendCutSend's reading of a part's thickness and the sheet it
# is cut from may be, in inches, before they are not the same sheet.
SITE_THICKNESS_IN = 0.010
USER_AGENT = "PartCAD SendCutSend plugin (+%s)" % PLUGIN_URL
# What SendCutSend's checkout page asks Braintree, its payment processor, for
# the cards an account has saved - the version of braintree-web it loads.
BRAINTREE_LIBRARY = "braintree/web/3.134.0"
BRAINTREE_DOMAINS = ("braintreegateway.com", "braintree-api.com", "braintreepayments.com")
UPLOAD_DOMAINS = ("amazonaws.com",)
# Pages that ask whether a person is there, rather than answer.
CHALLENGE_MARKERS = (
    "captcha",
    "challenge-platform",
    "cf-challenge",
    "verify you are human",
    "are you a robot",
    "unusual traffic",
)


class WebChanged(Exception):
    """SendCutSend's web app answered other than this plugin knows it to; 'change' says exactly how."""

    def __init__(self, change: str):
        self.change = change
        super().__init__(
            "SendCutSend's web app has changed in a way this plugin does not follow: %s. Please file a pull "
            "request for the SendCutSend PartCAD plugin to follow it: %s" % (change, PULL_REQUESTS_URL)
        )


class NotLoggedIn(Exception):
    """There is no saved login, or the site no longer takes it."""


class PersonNeeded(Exception):
    """The site asked to check that a person is there - a CAPTCHA - which is never answered for anyone."""


class Refused(Exception):
    """The site, or this plugin on the user's behalf, will not do what was asked; the message says why."""


def state_dir() -> str:
    """Where this plugin keeps what it keeps on this machine: fetched files, uploads, the time of the last request."""
    return os.path.join(tempfile.gettempdir(), "partcad-sendcutsend")


@contextlib.contextmanager
def _locked(path: str):
    """Hold the lock 'path' names, between processes, for as long as the block runs."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a+b") as stream:
        try:
            import fcntl
        except ImportError:  # Windows
            fcntl = None
        if fcntl is not None:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            return
        import msvcrt

        stream.seek(0)
        while True:
            try:
                # Retries for ten seconds before it raises, and then again.
                msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
                break
            except OSError:
                continue
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def _pace(gap: float):
    """Wait until 'gap' seconds have passed since the last request any run of this plugin made here."""
    if gap <= 0:
        return
    path = os.path.join(state_dir(), "last-request")
    with _locked(path + ".lock"):
        try:
            with open(path, encoding="utf-8") as stream:
                last = float(stream.read().strip() or 0.0)
        except (OSError, ValueError):
            last = 0.0
        wait = last + gap - time.time()
        if wait > 0:
            time.sleep(min(wait, gap))
        with open(path, "w", encoding="utf-8") as stream:
            stream.write("%.3f" % time.time())


def _remembered(name: str) -> dict:
    try:
        with open(os.path.join(state_dir(), name + ".json"), encoding="utf-8") as stream:
            kept = json.load(stream)
        return kept if isinstance(kept, dict) else {}
    except (OSError, ValueError):
        return {}


def _remember(name: str, key: str, value):
    path = os.path.join(state_dir(), name + ".json")
    with _locked(path + ".lock"):
        kept = _remembered(name)
        kept[key] = value
        try:
            fd, temporary = tempfile.mkstemp(dir=state_dir(), suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(kept, stream)
            os.replace(temporary, path)
        except OSError:
            pass


_KINDS = {dict: "an object", list: "a list", str: "text", int: "a whole number", bool: "true or false"}


def need(value, path: str, kind, where: str):
    """What is at the dotted 'path' of 'value', which must be a 'kind' - else what changed, as a WebChanged."""
    for key in path.split("."):
        if not isinstance(value, dict) or key not in value or value[key] is None:
            raise WebChanged("%s answered without '%s'" % (where, path))
        value = value[key]
    if kind is not None and (not isinstance(value, kind) or (kind is int and isinstance(value, bool))):
        raise WebChanged(
            "%s answered '%s' as %s, not as %s" % (where, path, type(value).__name__, _KINDS.get(kind, kind.__name__))
        )
    return value


def money(value, where: str) -> float:
    """An amount of dollars, which the site writes as a number or as text ("8.48")."""
    if isinstance(value, bool):
        raise WebChanged("%s is true or false, not an amount" % where)
    try:
        amount = float(value)
    except (TypeError, ValueError):
        raise WebChanged("%s is %r, not an amount" % (where, value))
    if math.isnan(amount) or math.isinf(amount):
        raise WebChanged("%s is %r, not an amount" % (where, value))
    return amount


def cents(amount: float) -> int:
    return int(round(amount * 100))


def dollars(amount: float) -> str:
    return "$%.2f" % amount


def _reason(answer) -> str:
    """What an error answer of the site says, as one line."""
    said = []

    def walk(value, key=""):
        if isinstance(value, str):
            text = value.strip()
            if text:
                said.append(
                    "%s %s" % (key, text) if key and key not in ("base", "error", "message", "errors") else text
                )
        elif isinstance(value, dict):
            for name, item in value.items():
                walk(item, name)
        elif isinstance(value, list):
            for item in value:
                walk(item, key)

    walk(answer)
    return "; ".join(said[:5])


def describe(problem) -> str:
    """One of the site's errors or warnings, said: '{"code", "message"}' or a code alone."""
    if isinstance(problem, dict):
        message = problem.get("message")
        code = problem.get("code")
        if isinstance(message, str) and message.strip():
            return message.strip() + (" (%s)" % code if isinstance(code, str) and code else "")
        problem = code
    code = str(problem or "unknown")
    words = code
    for suffix in ("_hard", "_soft"):
        if words.endswith(suffix):
            words = words[: -len(suffix)]
    return "%s (%s)" % (words.replace("_", " "), code)


def is_hard(problem) -> bool:
    """Whether one of the site's quote errors stops the part being ordered: its code says 'hard'."""
    code = problem.get("code") if isinstance(problem, dict) else problem
    return "hard" in str(code or "")


def filename_for(label: str) -> str:
    """The name a part's STEP file is uploaded under, which the site shows."""
    name = "".join(c if c.isalnum() or c in "-_." else "-" for c in label).strip("-.") or "part"
    return name + ".step"


class Web:
    """A session of SendCutSend's web app, held as its own page holds one: its cookies, CSRF token and 'appData'."""

    def __init__(self, session: str = None, app_url: str = None, gap: float = None):
        self.app_url = (app_url or APP_URL).rstrip("/")
        self.gap = REQUEST_GAP if gap is None else gap
        address = urllib.parse.urlsplit(self.app_url)
        self.host = address.hostname or ""
        self.secure = address.scheme == "https"
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.csrf = None
        self.app = None
        self.user = None
        self._materials = None
        if session:
            self.jar.set_cookie(self._cookie(SESSION_COOKIE, session))

    def url(self, page: str) -> str:
        return self.app_url + page

    def _cookie_domain(self) -> str:
        # The site sets its session for the whole of sendcutsend.com; one set
        # here for anything narrower would be sent beside it, not instead.
        labels = self.host.split(".")
        if len(labels) > 2 and not self.host.replace(".", "").isdigit():
            return "." + ".".join(labels[1:])
        return self.host

    def _cookie(self, name: str, value: str):
        domain = self._cookie_domain()
        return http.cookiejar.Cookie(
            0,
            name,
            value,
            None,
            False,
            domain,
            True,
            domain.startswith("."),
            "/",
            True,
            self.secure,
            None,
            True,
            None,
            None,
            {"HttpOnly": None},
        )

    def session(self) -> str:
        """The session cookie as the site last set it, which is what to keep."""
        for cookie in self.jar:
            if cookie.name == SESSION_COOKIE:
                return cookie.value
        return ""

    def token(self) -> str:
        # What the page sends as 'user_token': a visitor's own, and nothing
        # once signed in.
        return "" if self.user else (self.app or {}).get("user_token", "")

    def request(
        self, method, path, body=None, query=None, what=None, page=False, absolute=False, raw=None, missing=False
    ):
        """Ask the site - or, 'absolute', the payment processor or the upload store - and answer what it said.

        The JSON it answered ({} for nothing), or with 'page' the text of the
        page. 'missing' answers None for a 404 rather than reporting the
        address as gone, for things that may have been deleted.
        """
        what = what or "%s %s" % (method, path)
        address = path if absolute else self.app_url + path
        if query:
            address += ("&" if "?" in address else "?") + urllib.parse.urlencode(query, doseq=True)
        headers = {"User-Agent": USER_AGENT, "Accept": "text/html" if page else "application/json"}
        data = None
        if raw is not None:
            data = raw
            headers["Content-Type"] = "application/octet-stream"
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.csrf and not absolute:
            headers["X-CSRF-Token"] = self.csrf
        _pace(self.gap)
        sent = urllib.request.Request(address, data=data, method=method, headers=headers)
        try:
            with self.opener.open(sent, timeout=60) as response:
                status, text = response.status, response.read()
        except urllib.error.HTTPError as e:
            status, text = e.code, e.read()
        except (urllib.error.URLError, OSError) as e:
            raise Refused("%s could not be reached (%s): %s" % (self.host if not absolute else address, what, e))
        text = text.decode("utf-8", "replace") if text else ""
        if missing and status == 404:
            return None
        return self._answer(what, status, text, page, absolute)

    def _answer(self, what, status, text, page, absolute):
        if status in (403, 429, 503) and any(marker in text.lower() for marker in CHALLENGE_MARKERS):
            raise PersonNeeded(
                "SendCutSend's site asked to check that a person is there (%s answered with a challenge), and that "
                "is never answered for you: open %s in your browser and answer it there, or log in again with %s, "
                "then try once more" % (what, self.app_url, LOGIN_HINT)
            )
        if status == 401 and not absolute:
            raise NotLoggedIn("SendCutSend's site does not take the saved login (%s answered 401)" % what)
        if status in (404, 405, 410):
            raise WebChanged("%s answered %d: it is not there any more" % (what, status))
        if status == 429:
            raise Refused("SendCutSend's site asked for fewer requests (%s answered 429): try again later" % what)
        if status >= 500:
            raise Refused("%s failed on the server (%d): try again later" % (what, status))
        if page:
            if status != 200:
                raise WebChanged("%s answered %d rather than the page" % (what, status))
            return text
        parsed = None
        if text.strip():
            try:
                parsed = json.loads(text)
            except ValueError:
                if 200 <= status < 300:
                    raise WebChanged(
                        "%s answered %s rather than JSON" % (what, "a page" if "<html" in text.lower() else "text")
                    )
        if status >= 300:
            raise Refused("%s was refused (%d): %s" % (what, status, _reason(parsed) or text.strip()[:200]))
        return parsed if parsed is not None else {}

    # -- the session --

    def open(self):
        """Load the web app's page, as a browser does first: it carries the CSRF token and 'appData'."""
        where = "the page %s/customer" % self.app_url
        html = self.request("GET", "/customer", page=True, what=where)
        token = re.search(r'<meta\s+name="csrf-token"\s+content="([^"]*)"', html)
        if not token:
            raise WebChanged('%s no longer carries its CSRF token, <meta name="csrf-token">' % where)
        self.csrf = token.group(1).replace("&amp;", "&").replace("&#x2F;", "/").replace("&#x3D;", "=")
        assignment = re.search(r"appData\s*=\s*\{", html)
        if not assignment:
            raise WebChanged("%s no longer sets window.appData" % where)
        try:
            self.app = json.JSONDecoder().raw_decode(html, assignment.end() - 1)[0]
        except ValueError:
            raise WebChanged("the window.appData of %s is no longer a JSON object" % where)
        version = self.app.get("drawing_api_version")
        if version != DRAWING_API_VERSION:
            raise WebChanged(
                "the window.appData of %s says drawing_api_version %r, and this plugin uploads drawings the way "
                "version %d takes them" % (where, version, DRAWING_API_VERSION)
            )
        need(self.app, "user_token", str, "the window.appData of %s" % where)
        return self

    def whoami(self) -> dict:
        """The user the session is signed in as; NotLoggedIn when it is a visitor's."""
        where = "GET /users/current"
        user = need(self.request("GET", "/users/current", what=where), "data", dict, where)
        if not user.get("id") or user.get("guest"):
            raise NotLoggedIn("the saved SendCutSend login is a visitor's, not a user's")
        self.user = user
        return user

    def user_id(self):
        return (self.user or {}).get("id")

    # -- drawings: a STEP file, uploaded and processed --

    def drawing(self, step: bytes, filename: str, timeout: float = PROCESSING_TIMEOUT) -> dict:
        """The site's drawing of 'step', processed: uploaded once per account, and found again after.

        Uploading is the page's: an address to put the file at, the file put
        there, the drawing made of it, and the drawing looked at until it is
        processed.
        """
        key = "%s:%s:%s" % (self.host, self.user_id(), hashlib.sha256(step).hexdigest())
        known = _remembered("drawings").get(key)
        if isinstance(known, int):
            drawing = self.get_drawing(known, missing=True)
            if drawing and drawing.get("state") == "complete" and not drawing.get("deleted"):
                return drawing

        where = "POST /drawings/batch_upload"
        uploads = need(self.request("POST", "/drawings/batch_upload", {"filenames": [filename]}), "data", list, where)
        if not uploads or not isinstance(uploads[0], dict):
            raise WebChanged("%s answered no address to upload %s to" % (where, filename))
        target = need(uploads[0], "url", str, where)
        host = urllib.parse.urlsplit(target).hostname or ""
        if host != self.host and not host.endswith(UPLOAD_DOMAINS):
            raise WebChanged("%s answered an upload address at %s, which is not Amazon S3" % (where, host))
        self.request("PUT", target, raw=step, absolute=True, what="the upload of %s" % filename)

        where = "POST /drawings"
        created = self.request(
            "POST",
            "/drawings",
            {
                "user_token": self.token(),
                "filename": target,
                # What the page sends, whoever is uploading.
                "email": "SUPPORT@SENDCUTSEND.COM",
                "customer_filename": filename,
                "processor_version": DRAWING_API_VERSION,
            },
            what=where,
        )
        drawing_id = need(created, "data.id", int, where)
        drawing = self.wait(drawing_id, filename, timeout)
        _remember("drawings", key, drawing_id)
        return drawing

    def get_drawing(self, drawing_id: int, missing: bool = False):
        where = "GET /drawings/{id}"
        answer = self.request(
            "GET", "/drawings/%d" % drawing_id, query={"user_token": self.token()}, what=where, missing=missing
        )
        if answer is None:
            return None
        return need(answer, "data", dict, where)

    def wait(self, drawing_id: int, filename: str, timeout: float) -> dict:
        deadline = time.time() + timeout
        while True:
            drawing = self.get_drawing(drawing_id)
            state = need(drawing, "state", str, "GET /drawings/{id}")
            if state == "complete":
                return drawing
            if state in ("failed", "error"):
                problems = "; ".join(describe(p) for p in drawing.get("drawing_errors") or []) or state
                raise Refused("SendCutSend's site could not process %s: %s" % (filename, problems))
            if time.time() >= deadline:
                raise Refused(
                    "SendCutSend's site had not processed %s after %d seconds (it is '%s'): try again later"
                    % (filename, timeout, state)
                )
            time.sleep(POLL_SECONDS)

    # -- prices and materials --

    def price(self, drawing_id: int, sku: str, quantity: int) -> dict:
        """The site's quote for 'quantity' of a drawing cut from 'sku', as its configurator asks for it."""
        where = "POST /drawings/{id}/quotes"
        answer = self.request(
            "POST",
            "/drawings/%d/quotes" % drawing_id,
            {
                "drawing_id": drawing_id,
                "quantity": quantity,
                "material_sku": sku,
                "bend_compensation": False,
                "user_token": self.token(),
            },
            what=where,
        )
        quotes = need(answer, "data", list, where)
        entry = next((q for q in quotes if isinstance(q, dict) and q.get("material_sku") == sku), None)
        if entry is None:
            raise WebChanged("%s answered no quote for the SKU it was asked about, %s" % (where, sku))
        meta = answer.get("meta") if isinstance(answer.get("meta"), dict) else {}
        return {
            "errors": need(entry, "errors", list, where),
            "warnings": need(entry, "warnings", list, where),
            "review": bool(entry.get("review_required")),
            "unit": money(need(entry, "unit_cost", None, where), where + " 'unit_cost'"),
            "total": money(need(entry, "total_cost", None, where), where + " 'total_cost'"),
            "ships": meta.get("est_ship_date"),
        }

    def materials(self) -> dict:
        """The site's materials by SKU, with what the catalogue no longer says: whether each is in stock."""
        if self._materials is None:
            where = "GET /materials"
            entries = need(
                self.request("GET", "/materials", query={"summary": "true"}, what=where), "data", list, where
            )
            self._materials = {
                entry["sku"]: entry
                for entry in entries
                if isinstance(entry, dict) and isinstance(entry.get("sku"), str)
            }
            if entries and not self._materials:
                raise WebChanged("%s answered materials with no 'sku'" % where)
        return self._materials

    # -- paying --

    def saved_cards(self) -> list:
        """The cards the account has saved, its default first, each with a nonce to pay with once.

        Asked of Braintree, SendCutSend's payment processor, as its checkout
        page asks: with the client token SendCutSend hands its own page.
        """
        where = "GET /users/client_token"
        token = need(self.request("GET", "/users/client_token", what=where), "data", str, where)
        try:
            client = json.loads(base64.b64decode(token + "=" * (-len(token) % 4)).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise WebChanged("%s answered a client token that is not Braintree's (base64-encoded JSON)" % where)
        where = "the Braintree client token GET /users/client_token answers"
        fingerprint = need(client, "authorizationFingerprint", str, where)
        config_url = self._braintree(need(client, "configUrl", str, where), where)
        asked = {"authorizationFingerprint": fingerprint, "braintreeLibraryVersion": BRAINTREE_LIBRARY}
        where = "Braintree's client configuration"
        config = self.request("GET", config_url, query=dict(asked, configVersion="3"), absolute=True, what=where)
        client_api = self._braintree(need(config, "clientApiUrl", str, where), where).rstrip("/")
        where = "Braintree's saved payment methods"
        methods = self.request(
            "GET", client_api + "/v1/payment_methods", query=dict(asked, defaultFirst="1"), absolute=True, what=where
        )
        found = need(methods, "paymentMethods", list, where)
        # The page offers saved cards alone, and so does this.
        cards = [m for m in found if isinstance(m, dict) and m.get("type") == "CreditCard" and m.get("nonce")]
        return sorted(cards, key=lambda card: not card.get("default"))

    def _braintree(self, address: str, where: str) -> str:
        host = urllib.parse.urlsplit(address).hostname or ""
        if host != self.host and not any(host == d or host.endswith("." + d) for d in BRAINTREE_DOMAINS):
            raise WebChanged("%s names %s, which is not Braintree's" % (where, host))
        return address

    def ship_to(self) -> dict:
        """The address the account ships to: the one its checkout last chose, else its default."""
        user = self.user or self.whoami()
        customer_id = need(user, "customer.id", int, "GET /users/current")
        where = "GET /customers/{id}"
        customer = need(self.request("GET", "/customers/%d" % customer_id, what=where), "data", dict, where)
        address_id = customer.get("selected_shipping_address_id") or customer.get("default_address_id")
        if not address_id:
            raise Refused(
                "your SendCutSend account has no address to ship to: add one at %s, then order again"
                % self.url(ADDRESSES_PAGE)
            )
        where = "GET /customers/{id}/addresses/{id}"
        address = self.request("GET", "/customers/%d/addresses/%d" % (customer_id, int(address_id)), what=where)
        address = need(address, "data", dict, where)
        for key in ("address1", "city", "province", "zip"):
            need(address, key, str, where)
        return address

    # -- the cart and the order --

    @staticmethod
    def totals_query(address: dict, delivery: dict = None) -> dict:
        """What the page adds to every cart request to have it priced to the address, tax and shipping included."""
        asked = {
            "include_tax": True,
            "to_street": address["address1"],
            "to_city": address["city"],
            "to_province": address["province"],
            "to_zip": address["zip"],
            "discount_code": "",
            "tax_exempt": False,
        }
        if delivery:
            asked["shipping_method"] = delivery["shipping_method"]
            asked["production_method"] = delivery["production_method"]
        return asked

    def cart(self, asked: dict = None):
        """(the items in the account's cart, its totals)."""
        where = "GET /cart"
        query = {
            key: ("true" if value is True else "false" if value is False else value)
            for key, value in (asked or {}).items()
        }
        answer = self.request("GET", "/cart", query=query, what=where)
        return need(answer, "data", list, where), need(answer, "meta.totals", dict, where)

    def add_to_cart(self, drawing_id: int, material_id: int, quantity: int, address: dict) -> int:
        """Put a drawing in the cart, cut from a material and nothing else done to it; its cart item's id."""
        where = "POST /cart"
        body = {
            "drawing_id": drawing_id,
            "material_id": material_id,
            "quantity": quantity,
            "operations": [],
            "bend_config": {"agreed_to_deformation": False},
            "bends": [],
            "acknowledgements": [],
            "attachments": [],
            "finishing_explicit": True,
        }
        body.update(self.totals_query(address))
        return need(self.request("POST", "/cart", body, what=where), "data.id", int, where)

    def remove_from_cart(self, ids: list):
        self.request("DELETE", "/cart/delete_multiple", {"ids": list(ids)}, what="DELETE /cart/delete_multiple")

    def delivery(self) -> dict:
        """How it is to be made and shipped: standard production and shipping, else the cheapest offered."""
        where = "GET /cart/delivery"
        options = need(self.request("GET", "/cart/delivery", what=where), "data", list, where)
        options = [
            o for o in options if isinstance(o, dict) and o.get("shipping_method") and o.get("production_method")
        ]
        if not options:
            raise WebChanged("%s answered no way to make and ship the cart" % where)
        for option in options:
            if option["shipping_method"] == "standard" and option["production_method"] == "standard":
                return option
        return min(options, key=lambda o: money(o.get("price") or 0, where + " 'price'"))

    def place_order(self, nonce: str, delivery: dict) -> dict:
        """Order what is in the cart, paid for with the card 'nonce' is for: what the checkout page's Pay does."""
        body = {
            "client_tz": "UTC",
            "customer_note": "Ordered with PartCAD",
            "po_number": "",
            "liftgate_required": False,
            "local": False,
            "payment_method": "card",
            "production_method": delivery["production_method"],
            "shipping_method": delivery["shipping_method"],
            "quoted_order_by": delivery.get("order_by"),
            "tax_exempt": False,
            "tax_exempt_certificate": None,
            "blind_invoice": False,
            "shop_dog": False,
            "discount_code": "",
            "attachments": [],
            "nonce": nonce,
            "punch_out": False,
        }
        return self.request("POST", "/orders", body, what="POST /orders")


def connect(parameters: dict) -> Web:
    """A session of the site signed in with the saved login; NotLoggedIn when there is none, or it is not taken."""
    session = parameters.get("session") or ""
    if not session:
        raise NotLoggedIn("you are not logged in to SendCutSend: log in with %s" % LOGIN_HINT)
    web = Web(session, parameters.get("appUrl"))
    web.open()
    try:
        web.whoami()
    except NotLoggedIn as e:
        raise NotLoggedIn("%s: log in again with %s" % (e, LOGIN_HINT))
    return web


def flag(value, default=True) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off")
    return bool(value)


#
# 'test'
#


def site_review(web: Web, label: str, binary: bytes, chosen: dict, count: int) -> tuple:
    """What SendCutSend's own site says of a part the checks here passed: (findings, drawing, price).

    Its STEP file is uploaded to the user's account as the site's own page
    uploads it, and the site's reading of it, its stock and its quote for the
    sheet chosen here are what is reported.
    """
    findings = []

    def say(severity, message):
        findings.append({"severity": severity, "message": message})

    sku = chosen["sku"]
    drawing = web.drawing(binary, filename_for(label))
    for problem in drawing.get("drawing_errors") or []:
        say(ERROR, "SendCutSend's site says: %s" % describe(problem))
    for problem in drawing.get("drawing_warnings") or []:
        say(WARNING, "SendCutSend's site says: %s" % describe(problem))
    formats = drawing.get("possible_drawing_formats")
    if isinstance(formats, list) and formats and "sheet" not in formats:
        say(ERROR, "SendCutSend's site does not take it for a part cut from sheet, but for %s" % " or ".join(formats))
    thickness = inches(drawing.get("thickness"))
    if thickness and abs(thickness - chosen["nominal"]) > SITE_THICKNESS_IN:
        say(
            ERROR,
            "SendCutSend's site reads it as %s thick, and it would be cut from %s, %s"
            % (mm(thickness), sku, mm(chosen["nominal"])),
        )

    material = web.materials().get(sku)
    if material is None:
        say(ERROR, "SendCutSend's site no longer offers %s" % sku)
        return findings, drawing, None
    if material.get("out_of_stock"):
        say(ERROR, "%s is out of stock on SendCutSend's site: it cannot be ordered until it is restocked" % sku)

    price = web.price(need(drawing, "id", int, "GET /drawings/{id}"), sku, count)
    for problem in price["errors"]:
        say(ERROR if is_hard(problem) else WARNING, "SendCutSend's quote says: %s" % describe(problem))
    for problem in price["warnings"]:
        say(WARNING, "SendCutSend's quote says: %s" % describe(problem))
    if price["review"]:
        say(WARNING, "SendCutSend's quote says its team reviews the part before it is made")
    extras = extras_of(chosen)
    say(
        INFO,
        "SendCutSend's site prices %d from %s at %s (%s each)%s%s"
        % (
            count,
            sku,
            dollars(price["total"]),
            dollars(price["unit"]),
            ", shipping %s" % str(price["ships"])[:10] if price.get("ships") else "",
            ": the cut alone, without %s" % " or ".join(extras) if extras else "",
        ),
    )
    return findings, drawing, price


def extras_of(chosen: dict) -> list:
    """What ordering a part would have to ask for besides the cut, which this plugin does not order."""
    extras = []
    if chosen.get("bends"):
        extras.append("its bending")
    if chosen.get("cones"):
        extras.append("its countersinking")
    if chosen.get("finish"):
        extras.append("its finish (%s)" % chosen["finish"])
    return extras


def catalogue(parameters: dict) -> tuple:
    max_age = float(parameters.get("catalogMaxAgeHours") or CATALOG_MAX_AGE_HOURS)
    catalog = by_sku(fetch_json(parameters.get("catalogUrl") or CATALOG_URL, max_age))
    specs = by_sku(fetch_json(parameters.get("specsUrl") or SPECS_URL, max_age))
    return catalog, specs


def test(request: dict) -> dict:
    """The answer to 'test': every part in the cart reviewed, each finding naming the part it is about.

    Two levels. The first is here: the part measured and held to SendCutSend's
    published files. The second, only for a part that passed the first and
    only once the user has logged in ('pc login'), is SendCutSend's own site:
    the part uploaded to the user's account and quoted there. A saved login
    the site no longer takes answers '{"login": ...}', which fails the test.
    """
    parameters = request.get("parameters") or {}
    catalog, specs = catalogue(parameters)
    site = flag(parameters.get("webCheck"), True)
    web = None

    findings = []
    for name, part in (request.get("cart") or {}).get("parts", {}).items():
        label = label_of(name)
        binary = binary_of(part)
        chosen = {}
        if not binary or part.get("format") != "step":
            found = [{"severity": ERROR, "message": "no STEP file was sent: SendCutSend cuts from one"}]
        else:
            found = review(part, measure(binary), catalog, specs, chosen)
        if site and chosen.get("sku") and not any(f["severity"] == ERROR for f in found):
            if not parameters.get("session"):
                found.append(
                    {
                        "severity": INFO,
                        "message": "SendCutSend's own site was not asked: log in with %s to have it check and "
                        "price the part as well" % LOGIN_HINT,
                    }
                )
            else:
                try:
                    if web is None:
                        web = connect(parameters)
                    found.extend(site_review(web, label, binary, chosen, count_of(part))[0])
                except NotLoggedIn as e:
                    return {"login": str(e)}
                except (WebChanged, PersonNeeded, Refused) as e:
                    found.append({"severity": ERROR, "message": "SendCutSend's site could not check it: %s" % e})
                found.sort(key=lambda finding: {ERROR: 0, WARNING: 1, INFO: 2}[finding["severity"]])
        findings.extend({"severity": f["severity"], "message": "%s: %s" % (label, f["message"])} for f in found)
    return {"passed": not any(finding["severity"] == ERROR for finding in findings), "findings": findings}


#
# 'login'
#


def login(request: dict, partcad_login) -> dict:
    """Sign in to SendCutSend in the user's browser, and keep the session it leaves.

    The user signs in on SendCutSend's own page, answering whatever it asks -
    a check that a person is there included, which nothing answers for them -
    and PartCAD's browser extension brings back the session cookie once the
    account's settings show. A saved session the site still takes is kept as
    it is.
    """
    parameters = request.get("parameters") or {}
    app_url = (parameters.get("appUrl") or APP_URL).rstrip("/")
    if parameters.get("session"):
        try:
            web = connect(parameters)
            return {
                "parameters": {"session": web.session() or parameters["session"]},
                "message": "Logged in to SendCutSend as %s" % (web.user.get("name") or "your account"),
            }
        except NotLoggedIn:
            pass
    got = partcad_login.open_browser(
        url=app_url + LOGIN_PAGE,
        title="SendCutSend",
        capture=[{"name": "session", "cookie": {"url": app_url + "/", "name": SESSION_COOKIE}}],
        done_when={"selector": LOGGED_IN_SELECTOR},
        instructions=(
            "Sign in to SendCutSend at %s in a browser, answering any check that a person is there yourself. Then "
            "copy the value of its '%s' cookie (in the browser's developer tools: Application or Storage, Cookies, "
            "%s)." % (app_url + LOGIN_PAGE, SESSION_COOKIE, app_url)
        ),
    )
    web = Web(got["session"], app_url)
    web.open()
    try:
        user = web.whoami()
    except NotLoggedIn:
        raise RuntimeError(
            "SendCutSend's site does not take the session the browser brought back as signed in: run 'pc login' "
            "again and sign in before closing the window"
        )
    return {
        "parameters": {"session": web.session() or got["session"]},
        "message": "Logged in to SendCutSend as %s" % (user.get("name") or "your account"),
    }


#
# 'quote' and 'order'
#


def encode_quote(record: dict) -> str:
    """A quote as the id 'pc supply order' is handed back: everything ordering it needs, in the id itself."""
    packed = zlib.compress(json.dumps(record, separators=(",", ":"), sort_keys=True).encode("utf-8"), 9)
    return "scs1." + base64.urlsafe_b64encode(packed).decode("ascii").rstrip("=")


def decode_quote(cart_id) -> dict:
    if not isinstance(cart_id, str) or not cart_id.startswith("scs1."):
        raise Refused("%r is not a quote of this plugin: quote again with 'pc supply quote'" % (cart_id,))
    try:
        packed = cart_id[len("scs1.") :]
        record = json.loads(zlib.decompress(base64.urlsafe_b64decode(packed + "=" * (-len(packed) % 4))))
        lines = [(int(d), str(s), int(n), int(c)) for d, s, n, c in record["l"]]
        return {"u": record["u"], "h": str(record["h"]), "t": float(record["t"]), "l": lines, "p": int(record["p"])}
    except Exception:
        raise Refused("%r is not a whole quote of this plugin: copy it again, or quote again" % (cart_id,))


def quote(request: dict) -> dict:
    """The price of the cart on SendCutSend's site, parts only, and the id to order it by.

    Each part is held to the checks here first, then uploaded to the user's
    account and priced there. Only a part that is cut and nothing more is
    quoted: bends, countersinks and finishes are configured on the site, and a
    quote that left them out would order the part without them.
    """
    parameters = request.get("parameters") or {}
    try:
        web = connect(parameters)
    except NotLoggedIn as e:
        raise Refused("SendCutSend quotes once you are logged in: %s" % e)
    catalog, specs = catalogue(parameters)

    lines = []
    total = 0.0
    for name, part in (request.get("cart") or {}).get("parts", {}).items():
        label = label_of(name)
        count = count_of(part)
        binary = binary_of(part)
        if not binary or part.get("format") != "step":
            raise Refused("%s: no STEP file was sent: SendCutSend cuts from one" % label)
        chosen = {}
        found = review(part, measure(binary), catalog, specs, chosen)
        extras = extras_of(chosen)
        if extras:
            raise Refused(
                "%s: it needs %s besides the cut, which this plugin does not quote or order: upload its STEP file "
                "at %s and choose them there" % (label, " and ".join(extras), web.app_url)
            )
        # Sent to the site only once it passes here, as in the test.
        errors = [f["message"] for f in found if f["severity"] == ERROR]
        if errors:
            raise Refused("%s: SendCutSend would not make it: %s" % (label, "; ".join(errors)))
        site, drawing, price = site_review(web, label, binary, chosen, count)
        errors = [f["message"] for f in site if f["severity"] == ERROR]
        if errors or price is None:
            raise Refused("%s: SendCutSend would not make it: %s" % (label, "; ".join(errors)))
        lines.append([drawing["id"], chosen["sku"], count, cents(price["total"])])
        total += price["total"]
    if not lines:
        raise Refused("there is nothing in the cart to quote")
    record = {"u": web.user_id(), "h": web.host, "t": int(time.time()), "l": lines, "p": cents(total)}
    return {
        "price": round(total, 2),
        "currency": CURRENCY,
        "cartId": encode_quote(record),
        "message": "the parts alone: shipping and tax are added when it is ordered",
    }


def order(request: dict) -> dict:
    """Order a quote on SendCutSend's site and pay for it with the account's saved card.

    'request["cartId"]' is the id 'quote' answered. With 'request["dryRun"]'
    nothing is ordered: the cart is filled, priced to the account's address,
    shipping and tax included, emptied again, and that total answered - which
    is what PartCAD shows the user and asks them to agree to. Without it, the
    order is placed only for at most 'request["maxTotal"]', the total they
    agreed to, and only when they agreed to it in US dollars
    ('request["currency"]'), which is what SendCutSend charges in; anything
    else leaves the cart as it was and orders nothing.
    """
    dry_run = flag(request.get("dryRun"), False)
    cap = request.get("maxTotal")
    if not dry_run and cap is None:
        raise Refused(
            "nothing is ordered without a total somebody agreed to pay ('maxTotal'): 'pc supply order' shows it "
            "and asks"
        )
    agreed = str(request.get("currency") or "").strip().upper()
    if not dry_run and agreed != CURRENCY:
        raise Refused(
            "SendCutSend charges in %s, and the total was agreed in %s ('currency'): nothing was ordered"
            % (CURRENCY, agreed or "no currency")
        )
    record = decode_quote(request.get("cartId"))
    parameters = request.get("parameters") or {}
    try:
        web = connect(parameters)
    except NotLoggedIn as e:
        raise Refused("SendCutSend takes orders once you are logged in: %s" % e)
    if record["h"] != web.host or record["u"] != web.user_id():
        raise Refused("this quote was made for another SendCutSend account: quote again")
    age = (time.time() - record["t"]) / 86400.0
    if age > QUOTE_MAX_AGE_DAYS:
        raise Refused("this quote is %d days old: quote again" % age)

    cards = web.saved_cards()
    if not cards:
        raise Refused(
            "your SendCutSend account has no saved payment method to pay with: add a card at %s, then order again"
            % web.url(PAYMENTS_PAGE)
        )
    card = cards[0]
    address = web.ship_to()
    items, _ = web.cart()
    if items:
        raise Refused(
            "your SendCutSend cart already has %d item%s, and an order is for everything in it: empty it at %s, "
            "or order it there, then order again" % (len(items), "" if len(items) == 1 else "s", web.url(CART_PAGE))
        )

    materials = web.materials()
    for drawing_id, sku, count, quoted in record["l"]:
        material = materials.get(sku)
        if material is None:
            raise Refused("SendCutSend's site no longer offers %s: nothing was ordered" % sku)
        if material.get("out_of_stock"):
            raise Refused("%s is out of stock on SendCutSend's site: nothing was ordered" % sku)
        price = web.price(drawing_id, sku, count)
        hard = [describe(p) for p in price["errors"] if is_hard(p)]
        if hard:
            raise Refused("SendCutSend's quote for %d from %s now says: %s" % (count, sku, "; ".join(hard)))
        if cents(price["total"]) != quoted:
            raise Refused(
                "SendCutSend now prices %d from %s at %s, not the %s quoted: quote again"
                % (count, sku, dollars(price["total"]), dollars(quoted / 100.0))
            )

    added = []
    try:
        for drawing_id, sku, count, _ in record["l"]:
            material_id = need(materials[sku], "id", int, "GET /materials")
            added.append(web.add_to_cart(drawing_id, material_id, count, address))
        delivery = web.delivery()
        items, totals = web.cart(web.totals_query(address, delivery))
        if sorted(item.get("id") for item in items if isinstance(item, dict)) != sorted(added):
            raise Refused("SendCutSend's cart changed while it was being ordered: nothing was ordered")
        total = money(need(totals, "total", None, "GET /cart 'meta.totals'"), "GET /cart 'meta.totals.total'")
        parts = [
            "%s parts" % dollars(money(totals.get("subtotal") or 0, "GET /cart 'meta.totals.subtotal'")),
            "%s shipping (%s production, %s shipping)"
            % (
                dollars(money(totals.get("shipping") or 0, "GET /cart 'meta.totals.shipping'")),
                delivery["production_method"],
                delivery["shipping_method"],
            ),
            "%s tax" % dollars(money(totals.get("tax") or 0, "GET /cart 'meta.totals.tax'")),
        ]
        card_name = "%s ending %s" % (
            (card.get("details") or {}).get("cardType") or "card",
            (card.get("details") or {}).get("lastFour") or "?",
        )
        where = ", ".join(str(address.get(key)) for key in ("city", "province", "zip") if address.get(key))
        summary = "%s: %s, to %s, paid with the %s" % (dollars(total), ", ".join(parts), where, card_name)
        if dry_run:
            return {"dryRun": True, "total": round(total, 2), "currency": CURRENCY, "message": summary}
        if cents(total) > cents(float(cap)):
            raise Refused(
                "it comes to %s now, more than the %s agreed to: nothing was ordered" % (dollars(total), dollars(cap))
            )
        try:
            answer = web.place_order(card["nonce"], delivery)
        except Refused as e:
            raise Refused("SendCutSend did not take the order: %s. Nothing was ordered" % e)
        except Exception as e:
            added = []  # whether it was placed is not known: the cart is left as it is
            raise Refused(
                "the order may or may not have been placed (%s): see %s before ordering again"
                % (e, web.url(ORDERS_PAGE))
            )
        added = []  # the order took the cart
        placed = need(answer, "data", dict, "POST /orders")
        reference = placed.get("reference_number") or placed.get("reference_id")
        if not reference:
            raise WebChanged(
                "POST /orders answered an order with no 'reference_number' - it was placed: see %s"
                % web.url(ORDERS_PAGE)
            )
        state = placed.get("state")
        return {
            "orderId": str(reference),
            "total": round(total, 2),
            "currency": CURRENCY,
            "state": state,
            "url": web.url(ORDER_PAGE % reference),
            "message": "SendCutSend order %s: %s%s"
            % (reference, summary, " - it awaits approval" if state == "needs_approval" else ""),
        }
    finally:
        if added:
            try:
                web.remove_from_cart(added)
            except Exception:
                pass


# Run by PartCAD as one of the APIs above, with the request in 'request';
# imported as a module (by this package's tests) it does nothing.
if "request" in globals():
    if __name__ == "caps":
        output = caps()
    elif __name__ == "test":
        output = test(request)  # noqa: F821
    elif __name__ == "quote":
        output = quote(request)  # noqa: F821
    elif __name__ == "order":
        output = order(request)  # noqa: F821
    elif __name__ == "login":
        output = {"result": login(request, partcad_login)}  # noqa: F821
    else:
        raise Exception("Unknown API: {}".format(__name__))
