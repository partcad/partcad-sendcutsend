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
import hashlib
import json
import math
import os
import tempfile
import time
import urllib.request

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


def review(part: dict, measured: dict, catalog: dict, specs: dict) -> list:
    """What SendCutSend would say of 'part', modelled as 'measured', by its catalogue and specifications.

    'part' is the cart's entry for it - its material, colour, finish and how it
    is made - and the findings are '{"severity", "message"}', errors first.
    """
    findings = []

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


def test(request: dict) -> dict:
    """The answer to 'test': every part in the cart reviewed, each finding naming the part it is about."""
    parameters = request.get("parameters") or {}
    max_age = float(parameters.get("catalogMaxAgeHours") or CATALOG_MAX_AGE_HOURS)
    catalog = by_sku(fetch_json(parameters.get("catalogUrl") or CATALOG_URL, max_age))
    specs = by_sku(fetch_json(parameters.get("specsUrl") or SPECS_URL, max_age))

    findings = []
    for name, part in (request.get("cart") or {}).get("parts", {}).items():
        binary = binary_of(part)
        if not binary or part.get("format") != "step":
            found = [{"severity": ERROR, "message": "no STEP file was sent: SendCutSend cuts from one"}]
        else:
            found = review(part, measure(binary), catalog, specs)
        label = name.rsplit(":", 1)[-1]
        findings.extend({"severity": f["severity"], "message": "%s: %s" % (label, f["message"])} for f in found)
    return {"passed": not any(finding["severity"] == ERROR for finding in findings), "findings": findings}


def unavailable(api: str):
    raise Exception(
        "SendCutSend has no API to %s through. Upload the part's STEP file at %s, which prices it at once "
        "with no login ('pc export -t step <part>' writes it; 'pc qual test -f manufacturability <part>' "
        "has checked it against SendCutSend's specifications)" % (api, QUOTE_URL)
    )


# Run by PartCAD as one of the APIs above, with the request in 'request';
# imported as a module (by this package's tests) it does nothing.
if "request" in globals():
    if __name__ == "caps":
        output = caps()
    elif __name__ == "test":
        output = test(request)  # noqa: F821
    elif __name__ in ("quote", "order"):
        unavailable(__name__)
    else:
        raise Exception("Unknown API: {}".format(__name__))
