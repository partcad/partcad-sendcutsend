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
files for agents to read (see its [llms.txt](https://app.sendcutsend.com/llms.txt)), and those are what the test reads:

* the [catalogue](https://app.sendcutsend.com/sendcutsend-catalog.json): every material's SKU, thickness, services
  and part sizes;
* the [specifications](https://app.sendcutsend.com/sendcutsend-specs.json): each SKU's minimum hole, bend radius,
  thickness tolerance, and so on.

Stock is not among them: SendCutSend's site says whether a sheet is in stock when it is ordered.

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
| A SKU out of stock, where the catalogue says so (it did until April 2026)               | error    |
| Larger than the largest part cut from the SKU, or smaller than the smallest             | error    |
| Larger than SendCutSend prices on its site: made on a custom quote                      | warning  |
| A hole smaller than the smallest hole cut from the SKU                                  | error    |
| A pocket or a step (a face parallel to the sheet, between its two sides)                | error, and a warning (below) |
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

### A part that is not one thickness

SendCutSend cuts through the sheet, so a part with pockets or steps fails. With that error comes a warning: one
manufacturing step could be two. The part can be cut out of the sheet first, then milled or engraved, and that is
two parts, the first an intermediate state of the second:

```yaml
parts:
  plate-cut:            # what SendCutSend cuts: the outline, through the whole sheet
    type: extrude
    sketch: plate-outline
    depth: 6.35
    parameters:
      material: {type: string, default: //pub/std/manufacturing/material/metal:al-6061-t6}
      tolerance: {type: float, default: 0.13}
    manufacturing:
      method: subtractive
      source: plate-blank   # a subtractive part names its stock, as the bracket does
  plate-blank:
    type: basic
    cuboid: [110, 70, 6.35]
    offset: [[0, 0, 3.175], [0, 0, 1], 0]
    parameters:
      material: {type: string, default: //pub/std/manufacturing/material/metal:al-6061-t6}
  plate:                # the pockets, milled into it
    type: build123d
    path: plate.py
    parameters:
      material: {type: string, default: //pub/std/manufacturing/material/metal:al-6061-t6}
      tolerance: {type: float, default: 0.13}
    manufacturing:
      method: subtractive
      source: plate-cut
```

`plate-cut` is bought from SendCutSend. Mark `plate` "build" in Build vs Buy, and it is tested as milled here out of
`plate-cut`, which is tested as bought from SendCutSend. Unmarked, `plate` is bought too, and fails unless a
manufacturer that mills is loaded and would make it: SendCutSend is asked as well, and says no again.

SendCutSend also machines 6061-T6 aluminium billet, pockets and all, but this provider only knows its sheet; the
billet appears in the catalogue under the same name, and is never taken for a sheet.

## Development

The tests build parts with build123d, write them to STEP and review them against a trimmed copy of the real files
(`tests/data`):

```shell
pip install build123d pytest
pytest
SCS_LIVE=1 pytest -m live    # against the files SendCutSend publishes
```

CI runs both, the second daily, so that a change to SendCutSend's catalogue is noticed.

## License

Apache License 2.0; see [LICENSE](LICENSE). SendCutSend is a trademark of its owner. This package is not made or
endorsed by SendCutSend; it reads the files SendCutSend publishes.
