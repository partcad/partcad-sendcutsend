# SendCutSend for PartCAD

[SendCutSend](https://sendcutsend.com) as a [PartCAD](https://github.com/partcad/partcad) manufacturer: parts cut
out of sheet (by laser, waterjet or router) and bent, made to order from their STEP models.

What it gives a PartCAD package is a **manufacturability test**: `pc qual test -f manufacturability` asks it whether
SendCutSend would make each part routed to it. It measures the part's STEP model and holds it to SendCutSend's own
catalogue and specifications.

```shell
pc qual test -f manufacturability bracket
```

```text
INFO:partcad:Qualification: //:bracket: manufacturability: //:sendcutsend says: info: bracket: cut from ALU6061-125: 6061 T6 Aluminum, 0.125" (3.17 mm), by Fiber Laser
```

SendCutSend has no API to quote or order through: its instant quote is a web page,
[app.sendcutsend.com](https://app.sendcutsend.com), which prices a STEP file without a login. So this provider
answers `caps` and `test`. Its `quote` and `order` fail, saying to go there. It does publish what it makes, as two JSON
files on its CDN, and those are what the test reads:

* the [catalogue](https://cdn.sendcutsend.com/specs/sendcutsend-catalog.json): every material's SKU, thickness,
  stock, services and part sizes;
* the [specifications](https://cdn.sendcutsend.com/specs/sendcutsend-specs.json): each SKU's minimum hole, bend
  radius, thickness tolerance, and so on.

They are fetched when a test first needs them and reused for a day (`catalogMaxAgeHours`). Fetching them is the one
thing that can fail, and then the test fails: it cannot pass without SendCutSend's own numbers.

## Using it

Depend on this package, and name its provider among the suppliers of the package whose parts it is to make:

```yaml
dependencies:
  sendcutsend:
    type: git
    url: https://github.com/partcad/partcad-sendcutsend.git
    track: main

suppliers:
  sendcutsend:sendcutsend:
```

A supplier is asked first, but it does not keep the others out: a part is routed to every manufacturer loaded in the
context whose capabilities match it. For this one, that is a part that:

* declares a `material` that SendCutSend stocks, among the `//pub/std/manufacturing/material` references in the
  table at the top of `sendcutsend.py` (with a `color` to pick between acrylics, say);
* declares a `manufacturing:` `method` of `subtractive` (cut) or `sheet_metal` (cut and bent);
* asks for no finish SendCutSend does not offer for that material.

A part routed here is **bought** made to order, unless it is marked "build" in Build vs Buy. It also has to say how
precisely it is made (`tolerance`). A part that says `private: true` fails the test here, because this provider does
not say `private: true`: its CAD model would leave for SendCutSend.

## What the test checks

The part's STEP model is measured as a sheet: the plane of its largest flat face is the sheet's, and its thickness is
the distance across it. A part with bends is measured from them: coaxial cylinders pairing up as the inside and
outside of a bend, a thickness apart. Then it is held to the SKU of its material nearest that thickness:

| Found                                                                                   | Severity |
|-----------------------------------------------------------------------------------------|----------|
| More than one solid, no material, a material or grade SendCutSend does not stock        | error    |
| A thickness no SKU of its grade is sold to (beyond that SKU's thickness tolerance)       | error    |
| A thickness within that tolerance but off the nominal: it comes out the sheet's         | warning  |
| A SKU out of stock                                                                      | error    |
| Larger than the largest part cut from the SKU, or smaller than the smallest             | error    |
| A hole smaller than the smallest hole cut from the SKU                                  | error    |
| A pocket or a step (a face parallel to the sheet, between its two sides)                | error    |
| A bevel or a chamfer                                                                    | error    |
| A countersink (a cone): ordered as the countersinking service, where the SKU has it     | warning, else error |
| A bend in a SKU SendCutSend does not bend, or bent further than it bends                | error    |
| A bend radius other than the one its tooling bends the SKU to; bent, not `sheet_metal` | warning  |
| A finish SendCutSend does not offer for the SKU                                         | error    |
| Which SKU it is cut from and how; that its bends are ordered as the bending service     | info     |

Errors are why SendCutSend would not make the part. A warning means it would make it, but not exactly as modelled.
A part's size is the smallest rectangle around its outline across the sheet, so a part drawn at an angle is as large
as it is. For a bent part that is its folded size, which is smaller than its flat pattern. Being too large folded is
an error, but being too small folded is only a warning, because unfolded it may not be.

## Development

The tests build parts with build123d, write them to STEP and review them against a trimmed copy of the real files
(`tests/data`):

```shell
pip install build123d pytest
pytest
SCS_LIVE=1 pytest -m live    # against the files on SendCutSend's CDN
```

CI runs both, the second daily, so that a change to SendCutSend's catalogue is noticed.

## License

Apache License 2.0; see [LICENSE](LICENSE). SendCutSend is a trademark of its owner. This package is not made or
endorsed by SendCutSend; it reads the files SendCutSend publishes.
