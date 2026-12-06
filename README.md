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

That much needs no account. SendCutSend publishes what it makes as two JSON files for agents to read (see its
[llms.txt](https://app.sendcutsend.com/llms.txt)), and those are what the test reads:

* the [catalogue](https://app.sendcutsend.com/sendcutsend-catalog.json): every material's SKU, thickness, services
  and part sizes;
* the [specifications](https://app.sendcutsend.com/sendcutsend-specs.json): each SKU's minimum hole, bend radius,
  thickness tolerance, and so on.

Stock is not among them: SendCutSend's site says whether a sheet is in stock when it is ordered.

They are fetched when a test first needs them and reused for a day (`catalogMaxAgeHours`). Fetching them is the one
thing that can fail, and then the test fails: it cannot pass without SendCutSend's own numbers.

Logged in to SendCutSend with `pc login`, it does more, through SendCutSend's own web app,
[app.sendcutsend.com](https://app.sendcutsend.com), the way its pages do (SendCutSend has no public API):

* the test goes on to a **second level** for every part that passed the first: the part is uploaded to your account
  and priced there, and what the site says of it is part of the test (see [The site's own check](#the-sites-own-check));
* `pc supply quote` prices parts on the site;
* `pc supply order` orders a quote and pays for it with your saved card, once you have seen the total and agreed to it
  (see [Quoting and ordering](#quoting-and-ordering)).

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
      method: subtractive   # cut from SendCutSend's own sheet: it names none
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

`plate-cut` is bought from SendCutSend, which cuts it from its own sheet, so it names no stock: a part bought made to
order may leave its `source` (and a bent part its `instructions`) to the manufacturer, when the manufacturer would make
it. That is what `manufacturability-subtractive` checks then: it asks the `manufacturability` check whether
SendCutSend would make it, even when `-f` asked for the one check alone. Marked "build", the same part has to name
what it is cut from, like the bracket above, whose `blank` is there for that. (PartCAD 0.10.50 and earlier require a
`source` of every subtractive part.)

Mark `plate` "build" in Build vs Buy, and it is tested as milled here out of `plate-cut`, which is tested as bought
from SendCutSend. Unmarked, `plate` is bought too, and fails unless a manufacturer that mills is loaded and would
make it: SendCutSend is asked as well, and says no again.

SendCutSend also machines 6061-T6 aluminium billet, pockets and all, but this provider only knows its sheet; the
billet appears in the catalogue under the same name, and is never taken for a sheet.

## Logging in

```shell
pc login sendcutsend:sendcutsend
```

`sendcutsend` before the colon is whatever your `partcad.yaml` names the dependency. This opens SendCutSend's account
page in a browser window. Log in there as you always do; when your account settings show, the window closes, and
the session SendCutSend's site gave it is kept, in your PartCAD configuration (`~/.partcad/config.yaml`, readable
by you only), as this provider's `session` parameter. Nothing else is: not your password, not your card.

If SendCutSend asks you to prove you are a person, you answer it, in that window. This provider never answers such a
check, and never tries to get around one: if the site puts one in front of a request made later, the request fails and
says to open SendCutSend in your browser and answer it there, or to run `pc login` again.

A session SendCutSend no longer takes fails the test with a request to log in again. `pc login` run again keeps a
session the site still takes, and opens the browser only when it does not.

## The site's own check

Once you are logged in, a part that passes every check above is uploaded to your SendCutSend account, as the quote
page uploads a file, and priced as it would be ordered: its SKU, the number the cart asks for. A part that fails a
check here is never sent. What the site says is added to the test:

| Found by the site                                                                       | Severity |
|-----------------------------------------------------------------------------------------|----------|
| An error it found in the drawing, or a drawing it could not process                     | error    |
| It does not take the part for one cut from sheet                                        | error    |
| It reads the part as another thickness than the SKU it would be cut from                | error    |
| The SKU is no longer offered, or is out of stock                                        | error    |
| An error in the quote that stops it being made (SendCutSend's `..._hard` errors)        | error    |
| A warning on the drawing or the quote, an error it would make the part anyway with, or a review by its team | warning |
| The price, for how many, and when it would ship                                          | info     |

The price is for the cut alone: a part with bends, countersinks or a finish says so, since those are chosen on the
site. The upload is made once per file and account: the same STEP model is not uploaded again.

That puts your parts in your SendCutSend account, as drawings, whatever the test ends in. A part that says
`private: true` is never sent here at all, and `webCheck: false` keeps the test to the first level: for one run,

```shell
pc --extra-param sendcutsend:sendcutsend.webCheck=false qual test -f manufacturability bracket
```

or for good, as an override in the `parameters:` section of `~/.partcad/config.yaml`, next to the `session` that
`pc login` keeps there.

## Quoting and ordering

```shell
pc supply quote -p sendcutsend:sendcutsend bracket,10
pc supply order -p sendcutsend:sendcutsend scs1.eJyrVs...
```

A quote holds each part to the same checks as the test, both levels, and is refused for a part that would fail them.
It prices parts cut and nothing more: a part with bends, countersinks or a finish is refused, with a pointer to
SendCutSend's site, where those are configured. Its price is for the parts alone; shipping and tax are added when it is
ordered. Its id carries everything ordering needs, so it can be ordered later, from another machine, for a week.

Ordering is never done without you. `pc supply order` first asks the site what the order would come to, delivered to
your address and taxed, prints that total, the address and the card, and asks whether to order. Nothing is paid for
until you say yes, and then at most that total: if the site's total has changed in between, nothing is ordered.
`--yes` answers for you, and is the only way to order without a terminal to ask in.

What it orders with is your account's own: the saved card it would pay with first (your default card), the shipping
address the site has selected, or else your default one, standard production and standard shipping (or the cheapest,
if those are not offered). It orders nothing, and says why, when:

* your account has no saved card: add one at
  [app.sendcutsend.com/customer#/settings/payments](https://app.sendcutsend.com/customer#/settings/payments);
* it has no shipping address: add one at
  [app.sendcutsend.com/customer#/settings/addresses](https://app.sendcutsend.com/customer#/settings/addresses);
* your cart is not empty, since an order is for everything in it: empty it, or order it on the site;
* the quote is more than a week old, was made for another account, or the site now prices a part differently, offers
  its SKU no longer or has it out of stock: quote again.

The cart is used to order and left as it was found, emptied of what was put in it, unless the order was placed. If
whether it was placed cannot be known (the connection dropped as it was sent), the cart is left alone and the error
says to look at your orders before ordering again.

**Cart and checkout were written from SendCutSend's own pages, not tried against a paid account.** The upload,
processing, quotes and materials were checked against the live site; the cart, the delivery options, tax, saved cards
and placing an order are only reached signed in, and were written from the requests SendCutSend's web app makes, as
it was in December 2026. The total shown before ordering is the site's own, and the cap is checked against it, so a
misunderstanding should end in an error rather than in an order you did not agree to; but order something small first.

### When SendCutSend's site changes

This provider uses SendCutSend's web app as its pages do, and that changes when SendCutSend changes it. Every answer is
checked for what this provider relies on, and anything missing, renamed or of another kind fails with exactly what
changed, as in:

```text
SendCutSend's web app has changed in a way this plugin does not follow: POST /drawings/{id}/quotes answered without
'unit_cost'. Please file a pull request for the SendCutSend PartCAD plugin to follow it:
https://github.com/partcad/partcad-sendcutsend/pulls
```

Requests are made one at a time, a little over a second apart, across every process on the machine, as SendCutSend
asks of automated clients.

## Development

The tests build parts with build123d, write them to STEP and review them against a trimmed copy of the real files
(`tests/data`). The site is a stand-in served on 127.0.0.1 (`tests/fake_site.py`), answering as SendCutSend's did:

```shell
pip install build123d pytest
pytest
SCS_LIVE=1 pytest -m live    # against the files SendCutSend publishes
```

CI runs both, the second daily, so that a change to SendCutSend's catalogue is noticed.

## License

Apache License 2.0; see [LICENSE](LICENSE). SendCutSend is a trademark of its owner. This package is not made or
endorsed by SendCutSend; it reads the files SendCutSend publishes, and uses its web app as its pages do, signed in as
you.
