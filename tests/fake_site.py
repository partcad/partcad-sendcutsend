#
# PartCAD, 2026
#
# Licensed under Apache License, Version 2.0.
#
"""A stand-in for SendCutSend's web app, as this plugin calls it, served on 127.0.0.1.

What it answers is what app.sendcutsend.com answered when it was looked at
(December 2026) - its page, a visitor's upload, processing and quotes - and,
for what only a signed-in account reaches (the cart, the customer, Braintree's
saved cards, the order), what the site's own page sends and reads. Each test
changes what it needs on the instance: a drawing's errors, a material out of
stock, no card saved, a page that no longer carries what it did.
"""

import base64
import copy
import http.server
import itertools
import json
import threading
import urllib.parse

CSRF = "csrf-token-1"
GOOD = "good-session"


class FakeSite:
    def __init__(self):
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        self.lock = threading.Lock()
        self.ids = itertools.count(1001)

        # The page, and who is signed in.
        self.drawing_api_version = 6
        self.page = None  # the page's HTML, to replace the usual
        self.sessions = {GOOD: {"id": 7, "name": "Ada", "guest": False, "verified": True, "customer": {"id": 11}}}
        # Drawings: what the site reads every part as, and says of it.
        self.processing = 1  # how many looks a new drawing is still being processed for
        self.thickness = "0.125"
        self.formats = ["sheet", "machining"]
        self.drawing_errors = []
        self.drawing_warnings = []
        self.drawing_state = "complete"
        # Quotes: per SKU, what the configurator prices it at and says of it.
        self.unit_cost = {"ALU6061-125": "8.48", "ALU6061-063": "6.10", "ALU6061-250": "17.80"}
        self.quote_errors = []
        self.quote_warnings = []
        self.review_required = False
        self.quote_drops = {}  # rename a key of every quote: {"unit_cost": "unit_price"}
        self.materials = [
            {"id": 57, "sku": "ALU6061-063", "out_of_stock": False, "form": "sheet", "thickness": ".063"},
            {"id": 59, "sku": "ALU6061-125", "out_of_stock": False, "form": "sheet", "thickness": ".125"},
            {"id": 60, "sku": "ALU6061-250", "out_of_stock": False, "form": "sheet", "thickness": ".250"},
        ]
        # The account: where it ships, what it pays with, what its cart holds.
        self.customer = {"id": 11, "selected_shipping_address_id": 5, "default_address_id": 5}
        self.address = {"id": 5, "address1": "1 Main St", "city": "Reno", "province": "NV", "zip": "89501"}
        self.cards = [
            {"type": "PayPalAccount", "nonce": "paypal-nonce", "default": False, "details": {}},
            {
                "type": "CreditCard",
                "nonce": "card-nonce",
                "default": True,
                "details": {"cardType": "Visa", "lastFour": "4242"},
            },
        ]
        self.cart = []
        self.shipping = {"standard": "12.00", "expedited": "29.00"}
        self.tax_rate = 0.0725
        self.orders = []
        self.order_refusal = None  # (status, answer) for POST /orders
        self.fail = {}  # route -> (status, body, content type)

        self.drawings = {}
        self.uploads = {}
        self.requests = []

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()

    def asked(self, method, prefix=""):
        return [path for m, path, _ in self.requests if m == method and path.startswith(prefix)]

    def body_of(self, method, path):
        return next(body for m, p, body in reversed(self.requests) if m == method and p == path)

    # -- what each route answers: (status, answer, content type, cookie to set) --

    def route(self, method, path, query, body, session, headers):
        user = self.sessions.get(session)
        if (method, path) in self.fail:
            return self.fail[(method, path)]
        if method in ("POST", "PUT", "DELETE") and not path.startswith(("/s3/", "/bt/")):
            if headers.get("X-CSRF-Token") != CSRF:
                return 422, {"error": "Can't verify CSRF token authenticity."}
        parts = [p for p in path.split("/") if p]

        if path == "/customer" and method == "GET":
            return 200, self.page if self.page is not None else self.html(), "text/html"
        if path == "/users/current":
            return (200, {"data": user}) if user else (401, None)
        if path == "/drawings/batch_upload":
            return 200, {
                "data": [
                    {
                        "filename": name,
                        "url": "%s/s3/drawings/%d-%s?x-amz-acl=public-read&X-Amz-Signature=0"
                        % (self.url, next(self.ids), name),
                    }
                    for name in body["filenames"]
                ]
            }
        if parts[:1] == ["s3"] and method == "PUT":
            self.uploads[path] = body
            return 200, None
        if path == "/drawings" and method == "POST":
            uploaded = urllib.parse.urlsplit(body["filename"]).path
            if uploaded not in self.uploads:
                return 422, {"errors": {"filename": ["was not uploaded"]}}
            drawing_id = next(self.ids)
            self.drawings[drawing_id] = {
                "id": drawing_id,
                "customer_filename": body["customer_filename"],
                "state": "pending",
                "looks": self.processing,
                "deleted": False,
            }
            return 200, {"data": self.drawing(drawing_id)}
        if parts[:1] == ["drawings"] and len(parts) == 2 and method == "GET":
            drawing_id = int(parts[1])
            if drawing_id not in self.drawings or self.drawings[drawing_id]["deleted"]:
                return 404, None
            return 200, {"data": self.drawing(drawing_id, look=True)}
        if parts[:1] == ["drawings"] and parts[2:] == ["quotes"]:
            sku = body["material_sku"]
            unit = float(self.unit_cost.get(sku, "9.99"))
            quote = {
                "material_sku": sku,
                "errors": copy.deepcopy(self.quote_errors),
                "warnings": copy.deepcopy(self.quote_warnings),
                "review_required": self.review_required,
                "quantity": body["quantity"],
                "unit_cost": "%.2f" % unit,
                "total_cost": "%.2f" % (unit * body["quantity"]),
            }
            for old, new in self.quote_drops.items():
                quote[new] = quote.pop(old)
            return 200, {"data": [quote], "meta": {"est_ship_date": "2026-12-08T08:00:00Z"}}
        if path == "/materials":
            return 200, {"data": copy.deepcopy(self.materials)}

        if not user:
            return 401, None
        if path == "/users/client_token":
            token = {
                "authorizationFingerprint": "fingerprint",
                "configUrl": self.url + "/bt/merchants/m/client_api/v1/configuration",
            }
            return 200, {"data": base64.b64encode(json.dumps(token).encode()).decode()}
        if path == "/customers/11":
            return 200, {"data": self.customer}
        if path == "/customers/11/addresses/5":
            return 200, {"data": self.address}
        if path == "/cart" and method == "GET":
            return 200, {"data": copy.deepcopy(self.cart), "meta": {"totals": self.totals(query)}}
        if path == "/cart" and method == "POST":
            item = {
                "id": next(self.ids),
                "drawing_id": body["drawing_id"],
                "material_id": body["material_id"],
                "quantity": body["quantity"],
            }
            self.cart.append(item)
            return 200, {"data": item, "meta": {"totals": self.totals({})}}
        if path == "/cart/delete_multiple" and method == "DELETE":
            self.cart = [item for item in self.cart if item["id"] not in body["ids"]]
            return 200, {"meta": {"totals": self.totals({})}}
        if path == "/cart/delivery":
            return 200, {
                "data": [
                    {
                        "shipping_method": "standard",
                        "production_method": "standard",
                        "price": 0,
                        "order_by": "2026-12-07T20:00:00Z",
                    },
                    {"shipping_method": "expedited", "production_method": "standard", "price": "17.0"},
                ],
                "meta": {"freight": False},
            }
        if path == "/orders" and method == "POST":
            if self.order_refusal:
                return self.order_refusal
            if not self.cart:
                return 422, {"base": "Cart is empty"}
            reference = "SCS-%d" % next(self.ids)
            self.orders.append({"reference_number": reference, "body": body, "items": self.cart})
            self.cart = []
            return 200, {"data": {"reference_number": reference, "state": "paid"}}
        return 404, None

    def route_braintree(self, path, query):
        if query.get("authorizationFingerprint") != "fingerprint":
            return 401, {"error": {"message": "Authorization failed"}}
        if path.endswith("/v1/configuration"):
            return 200, {"clientApiUrl": self.url + "/bt/merchants/m/client_api", "merchantId": "m"}
        if path.endswith("/v1/payment_methods"):
            return 200, {"paymentMethods": copy.deepcopy(self.cards)}
        return 404, None

    def html(self):
        app = {
            "app_host": self.url,
            "drawing_api_version": self.drawing_api_version,
            "user_token": "visitor-token",
            "recaptcha_site_key": "key",
        }
        return (
            '<html><head><meta name="csrf-param" content="authenticity_token" />'
            '<meta name="csrf-token" content="%s" /></head><body><script>window.appData = %s; '
            "window.ablyDebug = false</script></body></html>" % (CSRF, json.dumps(app))
        )

    def drawing(self, drawing_id, look=False):
        kept = self.drawings[drawing_id]
        if look and kept["state"] != "complete":
            if kept["looks"] > 0:
                kept["looks"] -= 1
                kept["state"] = "preview_3D"
            else:
                kept["state"] = self.drawing_state
        complete = kept["state"] == "complete"
        return {
            "id": drawing_id,
            "customer_filename": kept["customer_filename"],
            "state": kept["state"],
            "deleted": False,
            "thickness": self.thickness if complete else 0.0,
            "possible_drawing_formats": list(self.formats) if complete else [],
            "drawing_errors": copy.deepcopy(self.drawing_errors) if complete or kept["state"] == "failed" else [],
            "drawing_warnings": copy.deepcopy(self.drawing_warnings) if complete else [],
        }

    def totals(self, query):
        subtotal = 0.0
        for item in self.cart:
            sku = next(m["sku"] for m in self.materials if m["id"] == item["material_id"])
            subtotal += float(self.unit_cost.get(sku, "9.99")) * item["quantity"]
        shipping = float(self.shipping.get(query.get("shipping_method"), 0.0)) if query.get("shipping_method") else 0.0
        tax = round(subtotal * self.tax_rate, 2) if query.get("include_tax") == "true" else 0.0
        return {
            "subtotal": "%.2f" % subtotal,
            "shipping": "%.2f" % shipping,
            "tax": "%.2f" % tax,
            "discount": "0.0",
            "total": "%.2f" % (subtotal + shipping + tax),
        }


def _handler(site):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _serve(self):
            address = urllib.parse.urlsplit(self.path)
            query = dict(urllib.parse.parse_qsl(address.query))
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            body = raw
            if self.headers.get("Content-Type", "").startswith("application/json") and raw:
                body = json.loads(raw)
            cookies = {}
            for pair in (self.headers.get("Cookie") or "").split(";"):
                if "=" in pair:
                    name, value = pair.strip().split("=", 1)
                    cookies[name] = value
            with site.lock:
                site.requests.append((self.command, address.path, body))
                if address.path.startswith("/bt/"):
                    answer = site.route_braintree(address.path, query)
                else:
                    answer = site.route(
                        self.command, address.path, query, body, cookies.get("_sendcutsend_session"), self.headers
                    )
            status, content = answer[0], answer[1]
            kind = answer[2] if len(answer) > 2 else "application/json"
            if isinstance(content, (dict, list)):
                payload = json.dumps(content).encode()
            elif isinstance(content, str):
                payload = content.encode()
            else:
                payload = b""
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(payload)))
            if address.path == "/customer" and "_sendcutsend_session" not in cookies:
                self.send_header("Set-Cookie", "_sendcutsend_session=visitor; path=/; HttpOnly")
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = do_PUT = do_DELETE = _serve

    return Handler
