#
# PartCAD, 2026
#
# Licensed under Apache License, Version 2.0.
#
"""SendCutSend's own site: the second level of the test, logging in, quoting and ordering.

Against a stand-in for the site (see 'fake_site.py'), with the pause between
requests SendCutSend asks for shortened to nothing.
"""

import base64
import os
import runpy
import time

import pytest
from fake_site import GOOD, FakeSite
from test_sendcutsend import AL5052, DATA, SCRIPT, angle, part, plate, scs, step_of


@pytest.fixture
def site(monkeypatch, tmp_path):
    monkeypatch.setattr(scs, "REQUEST_GAP", 0.0)
    monkeypatch.setattr(scs, "POLL_SECONDS", 0.0)
    monkeypatch.setattr(scs, "state_dir", lambda: str(tmp_path / "state"))
    with FakeSite() as fake:
        yield fake


def parameters(site, session=GOOD, **more):
    found = {
        "catalogUrl": os.path.join(DATA, "catalog.json"),
        "specsUrl": os.path.join(DATA, "specs.json"),
        "appUrl": site.url,
        "session": session,
    }
    found.update(more)
    return found


def cart(*entries):
    parts = {}
    for name, shape, count, declared in entries:
        parts["//pub/example:" + name] = dict(
            part(**declared), name="//pub/example:" + name, count=count, format="step", binary=step_of(shape)
        )
    return {"qos": "normal", "parts": parts}


def site_tested(site, *entries, **more):
    return scs.test({"api": "test", "parameters": parameters(site, **more), "cart": cart(*entries)})


def messages(answer, severity):
    return [f["message"] for f in answer["findings"] if f["severity"] == severity]


BRACKET = ("bracket", plate(), 2, {})


#
# The second level of the test
#


def test_a_part_that_passes_here_is_uploaded_and_quoted_on_the_site(site):
    answer = site_tested(site, BRACKET)
    assert answer["passed"] is True, answer
    assert messages(answer, "error") == [] and messages(answer, "warning") == []
    assert any(
        m.startswith(
            "bracket: SendCutSend's site prices 2 from ALU6061-125 at $16.96 ($8.48 each), shipping 2026-12-08"
        )
        for m in messages(answer, "info")
    )
    # Uploaded as the page uploads: an address, the file put there, a drawing.
    assert site.asked("POST", "/drawings/batch_upload") and len(site.uploads) == 1
    assert site.body_of("POST", "/drawings")["customer_filename"] == "bracket.step"
    assert site.body_of("POST", "/drawings")["processor_version"] == 6
    asked = [body for m, path, body in site.requests if path.endswith("/quotes")][0]
    assert asked["material_sku"] == "ALU6061-125" and asked["quantity"] == 2


def test_a_part_uploaded_once_is_not_uploaded_again(site):
    site_tested(site, BRACKET)
    site_tested(site, BRACKET)
    assert len(site.uploads) == 1 and len(site.asked("POST", "/drawings/batch_upload")) == 1


def test_a_part_that_fails_here_is_not_sent_to_the_site(site):
    answer = site_tested(site, ("thin", plate(thickness=2.0), 1, {}))
    assert answer["passed"] is False
    assert site.requests == []


def test_without_a_login_the_site_is_not_asked_and_the_test_says_how_to(site):
    answer = site_tested(site, BRACKET, session="")
    assert answer["passed"] is True
    assert any("pc login" in m and "was not asked" in m for m in messages(answer, "info"))
    assert site.requests == []


def test_web_check_off_asks_nothing_of_the_site(site):
    answer = site_tested(site, BRACKET, webCheck=False)
    assert answer["passed"] is True and site.requests == []


def test_a_login_the_site_no_longer_takes_asks_to_log_in_again(site):
    answer = site_tested(site, BRACKET, session="expired")
    assert set(answer) == {"login"}
    assert "log in again" in answer["login"] and "pc login" in answer["login"]


def test_what_the_site_says_of_a_drawing_is_reported(site):
    site.drawing_errors = [
        {"code": "no_quotable_formats", "message": "Part does not match any of our available formats"}
    ]
    site.drawing_warnings = [{"code": "face_area_variance", "message": "Variance between the opposing face areas"}]
    answer = site_tested(site, BRACKET)
    assert answer["passed"] is False
    assert messages(answer, "error") == [
        "bracket: SendCutSend's site says: Part does not match any of our available formats (no_quotable_formats)"
    ]
    assert messages(answer, "warning") == [
        "bracket: SendCutSend's site says: Variance between the opposing face areas (face_area_variance)"
    ]


def test_a_thickness_the_site_reads_otherwise_is_an_error(site):
    site.thickness = "0.25"
    answer = site_tested(site, BRACKET)
    assert any(
        m.startswith("bracket: SendCutSend's site reads it as 0.250\" (6.35 mm) thick") and "from ALU6061-125" in m
        for m in messages(answer, "error")
    )


def test_a_part_the_site_does_not_take_for_sheet_is_an_error(site):
    site.formats = ["machining"]
    answer = site_tested(site, BRACKET)
    assert any("not take it for a part cut from sheet, but for machining" in m for m in messages(answer, "error"))


def test_a_sku_out_of_stock_on_the_site_is_an_error(site):
    site.materials[1]["out_of_stock"] = True
    answer = site_tested(site, BRACKET)
    assert any("ALU6061-125 is out of stock" in m for m in messages(answer, "error"))


def test_the_quote_s_hard_errors_fail_and_its_soft_ones_warn(site):
    site.quote_errors = [{"code": "min_length_short_side_hard"}, {"code": "deformed_geometry_soft"}]
    site.quote_warnings = ["tight_tolerance"]
    site.review_required = True
    answer = site_tested(site, BRACKET)
    assert messages(answer, "error") == [
        "bracket: SendCutSend's quote says: min length short side (min_length_short_side_hard)"
    ]
    assert messages(answer, "warning") == [
        "bracket: SendCutSend's quote says: deformed geometry (deformed_geometry_soft)",
        "bracket: SendCutSend's quote says: tight tolerance (tight_tolerance)",
        "bracket: SendCutSend's quote says its team reviews the part before it is made",
    ]


def test_a_drawing_still_processing_is_waited_for(site):
    site.processing = 3
    answer = site_tested(site, BRACKET)
    assert answer["passed"] is True
    assert len(site.asked("GET", "/drawings/")) == 4


def test_a_drawing_the_site_fails_to_process_fails_the_test(site):
    site.drawing_state = "failed"
    site.drawing_errors = [{"code": "unreadable_step"}]
    answer = site_tested(site, BRACKET)
    assert any(
        "could not process bracket.step: unreadable step (unreadable_step)" in m for m in messages(answer, "error")
    )


def test_a_bent_part_is_priced_for_its_cut_alone(site):
    site.thickness = "0.063"
    site.materials.append({"id": 61, "sku": "ALU-063", "out_of_stock": False, "form": "sheet", "thickness": ".063"})
    answer = site_tested(site, ("angle", angle(), 1, {"material": AL5052, "method": "sheet_metal"}))
    assert answer["passed"] is True, answer
    priced = [m for m in messages(answer, "info") if "prices" in m]
    assert priced and priced[0].endswith(": the cut alone, without its bending")


#
# A site that is not as this plugin knows it
#


def _changed(answer):
    failed = messages(answer, "error")
    assert len(failed) == 1, answer
    assert "SendCutSend's web app has changed in a way this plugin does not follow" in failed[0]
    assert scs.PULL_REQUESTS_URL in failed[0] and scs.PULL_REQUESTS_URL.startswith("https://github.com/")
    return failed[0]


def test_a_page_without_its_csrf_token_is_a_change_named_exactly(site):
    site.page = "<html><script>window.appData = {}</script></html>"
    assert 'no longer carries its CSRF token, <meta name="csrf-token">' in _changed(site_tested(site, BRACKET))


def test_a_page_without_app_data_is_a_change(site):
    site.page = '<html><head><meta name="csrf-token" content="x" /></head></html>'
    assert "no longer sets window.appData" in _changed(site_tested(site, BRACKET))


def test_another_drawing_processing_version_is_a_change(site):
    site.drawing_api_version = 7
    assert "drawing_api_version 7" in _changed(site_tested(site, BRACKET))


def test_a_quote_without_its_price_is_a_change(site):
    site.quote_drops = {"unit_cost": "unit_price"}
    assert "POST /drawings/{id}/quotes answered without 'unit_cost'" in _changed(site_tested(site, BRACKET))


def test_an_address_that_is_gone_is_a_change(site):
    site.fail[("POST", "/drawings/batch_upload")] = (404, None)
    assert "POST /drawings/batch_upload answered 404" in _changed(site_tested(site, BRACKET))


def test_json_turned_page_is_a_change(site):
    site.fail[("GET", "/materials")] = (200, "<html>Materials</html>", "text/html")
    assert "GET /materials answered a page rather than JSON" in _changed(site_tested(site, BRACKET))


def test_a_check_that_a_person_is_there_is_never_answered(site):
    site.fail[("POST", "/drawings/batch_upload")] = (403, "<html>Please complete the CAPTCHA</html>", "text/html")
    answer = site_tested(site, BRACKET)
    failed = messages(answer, "error")
    assert len(failed) == 1 and "never answered for you" in failed[0] and "in your browser" in failed[0]


def test_requests_are_a_second_apart_across_sessions(site, monkeypatch):
    monkeypatch.setattr(scs, "REQUEST_GAP", 0.3)
    started = time.time()
    scs.Web(GOOD, site.url).open()
    scs.Web(GOOD, site.url).open()
    scs.Web(GOOD, site.url).open()
    assert time.time() - started >= 0.6


#
# Logging in
#


class Browser:
    """'partcad_login', with a browser that brings back 'session' (or asks for one, if None)."""

    def __init__(self, session):
        self.session = session
        self.asked = []
        self.check = False
        self.non_interactive = False

    def open_browser(self, **spec):
        self.asked.append(spec)
        if self.session is None:
            raise RuntimeError("the browser was asked for")
        return {"session": self.session}


def test_login_opens_the_site_and_keeps_the_session_it_brings_back(site):
    browser = Browser(GOOD)
    answer = scs.login({"parameters": parameters(site, session="")}, browser)
    assert answer == {"parameters": {"session": GOOD}, "message": "Logged in to SendCutSend as Ada"}
    (spec,) = browser.asked
    assert spec["url"] == site.url + "/customer#/settings/account"
    assert spec["capture"] == [{"name": "session", "cookie": {"url": site.url + "/", "name": "_sendcutsend_session"}}]
    assert spec["done_when"] == {"selector": ".account-settings"}
    assert "check that a person is there yourself" in spec["instructions"]


def test_login_keeps_a_session_the_site_still_takes(site):
    browser = Browser(None)
    answer = scs.login({"parameters": parameters(site)}, browser)
    assert answer["parameters"] == {"session": GOOD} and browser.asked == []


def test_login_fails_on_a_session_that_is_not_signed_in(site):
    with pytest.raises(RuntimeError, match="does not take the session the browser brought back"):
        scs.login({"parameters": parameters(site, session="")}, Browser("visitor"))


def test_the_login_api_answers_as_pc_login_expects(site):
    request = {"api": "login", "parameters": parameters(site, session="")}
    output = runpy.run_path(
        SCRIPT, init_globals={"request": request, "partcad_login": Browser(GOOD)}, run_name="login"
    )["output"]
    assert output["result"]["parameters"] == {"session": GOOD}


#
# Quoting
#


def quoted(site, *entries, **more):
    return scs.quote({"api": "quote", "parameters": parameters(site, **more), "cart": cart(*entries)})


def test_a_quote_prices_the_parts_on_the_site_and_carries_what_ordering_needs(site):
    answer = quoted(site, BRACKET, ("small", plate(length=60.0), 3, {}))
    assert answer["price"] == pytest.approx(16.96 + 25.44)
    assert answer["currency"] == "USD"
    record = scs.decode_quote(answer["cartId"])
    assert record["u"] == 7 and record["h"] == "127.0.0.1"
    assert [(sku, count, quoted) for _, sku, count, quoted in record["l"]] == [
        ("ALU6061-125", 2, 1696),
        ("ALU6061-125", 3, 2544),
    ]
    assert site.cart == []  # quoting fills no cart


def test_quoting_needs_a_login(site):
    with pytest.raises(scs.Refused, match="once you are logged in.*pc login"):
        quoted(site, BRACKET, session="")


def test_a_part_needing_more_than_the_cut_is_not_quoted(site):
    with pytest.raises(scs.Refused, match="needs its bending besides the cut"):
        quoted(site, ("angle", angle(), 1, {"material": AL5052, "method": "sheet_metal"}))


def test_a_part_sendcutsend_would_not_make_is_not_quoted(site):
    site.quote_errors = [{"code": "min_length_short_side_hard"}]
    with pytest.raises(scs.Refused, match="would not make it: .*min_length_short_side_hard"):
        quoted(site, BRACKET)


def test_a_part_that_fails_here_is_not_quoted_nor_sent(site):
    with pytest.raises(scs.Refused, match='thin: SendCutSend would not make it: it is 0.079"'):
        quoted(site, ("thin", plate(thickness=2.0), 1, {}))
    assert site.asked("POST", "/drawings") == []


def test_a_quote_id_that_is_not_one_is_refused():
    with pytest.raises(scs.Refused, match="not a quote of this plugin"):
        scs.decode_quote("12345")
    with pytest.raises(scs.Refused, match="not a whole quote"):
        scs.decode_quote("scs1.garbage")


#
# Ordering
#


def ordering(site, cart_id, **asked):
    request = {"api": "order", "parameters": parameters(site), "cartId": cart_id}
    if "maxTotal" in asked:
        # The currency the total was agreed in, as 'pc supply order' sends it.
        request["currency"] = "USD"
    request.update(asked)
    return scs.order(request)


@pytest.fixture
def cart_id(site):
    return quoted(site, BRACKET)["cartId"]


def test_a_dry_run_prices_the_order_to_the_address_and_leaves_the_cart_as_it_was(site, cart_id):
    answer = ordering(site, cart_id, dryRun=True)
    assert answer["dryRun"] is True and answer["currency"] == "USD"
    # $16.96 of parts, $12 standard shipping, 7.25% tax on the parts.
    assert answer["total"] == pytest.approx(16.96 + 12.0 + 1.23)
    assert answer["message"] == (
        "$30.19: $16.96 parts, $12.00 shipping (standard production, standard shipping), $1.23 tax, "
        "to Reno, NV, 89501, paid with the Visa ending 4242"
    )
    assert site.cart == [] and site.orders == []
    # Put in the cart as the configurator does, cut from the SKU's material.
    added = site.body_of("POST", "/cart")
    assert (added["material_id"], added["quantity"], added["operations"], added["to_zip"]) == (59, 2, [], "89501")


def test_an_order_is_placed_and_paid_with_the_default_card(site, cart_id):
    answer = ordering(site, cart_id, maxTotal=30.19)
    (placed,) = site.orders
    assert answer["orderId"] == placed["reference_number"] and answer["state"] == "paid"
    assert answer["total"] == pytest.approx(30.19)
    assert answer["url"] == site.url + "/customer#/orders/" + placed["reference_number"]
    assert placed["body"]["nonce"] == "card-nonce" and placed["body"]["payment_method"] == "card"
    assert (placed["body"]["shipping_method"], placed["body"]["production_method"]) == ("standard", "standard")
    assert site.cart == []


def test_nothing_is_ordered_without_an_agreed_total(site, cart_id):
    with pytest.raises(scs.Refused, match="without a total somebody agreed to pay"):
        ordering(site, cart_id)
    assert site.asked("POST", "/cart") == [] and site.orders == []


@pytest.mark.parametrize("currency", ["EUR", None])
def test_nothing_is_ordered_for_a_total_agreed_in_another_currency(site, cart_id, currency):
    with pytest.raises(scs.Refused, match="SendCutSend charges in USD, and the total was agreed in"):
        ordering(site, cart_id, maxTotal=1000, currency=currency)
    assert site.asked("POST", "/cart") == [] and site.orders == []


def test_nothing_is_ordered_for_more_than_was_agreed(site, cart_id):
    with pytest.raises(
        scs.Refused, match=r"comes to \$30.19 now, more than the \$30.00 agreed to: nothing was ordered"
    ):
        ordering(site, cart_id, maxTotal=30.0)
    assert site.orders == [] and site.cart == []


def test_no_saved_card_errors_with_the_payment_methods_page(site, cart_id):
    site.cards = [card for card in site.cards if card["type"] != "CreditCard"]
    with pytest.raises(scs.Refused) as refused:
        ordering(site, cart_id, dryRun=True)
    assert "no saved payment method" in str(refused.value)
    assert site.url + "/customer#/settings/payments" in str(refused.value)
    assert site.asked("POST", "/cart") == []


def test_no_shipping_address_errors_with_the_addresses_page(site, cart_id):
    site.customer = {"id": 11, "selected_shipping_address_id": None, "default_address_id": None}
    with pytest.raises(scs.Refused, match="no address to ship to: add one at .*/customer#/settings/addresses"):
        ordering(site, cart_id, dryRun=True)


def test_a_cart_holding_something_else_is_not_ordered(site, cart_id):
    site.cart = [{"id": 1, "drawing_id": 2, "material_id": 59, "quantity": 1}]
    with pytest.raises(scs.Refused, match="cart already has 1 item, and an order is for everything in it"):
        ordering(site, cart_id, maxTotal=1000)
    assert len(site.cart) == 1 and site.orders == []


def test_a_price_that_changed_since_the_quote_is_not_ordered(site, cart_id):
    site.unit_cost["ALU6061-125"] = "9.00"
    with pytest.raises(
        scs.Refused, match=r"now prices 2 from ALU6061-125 at \$18.00, not the \$16.96 quoted: quote again"
    ):
        ordering(site, cart_id, maxTotal=1000)
    assert site.orders == [] and site.cart == []


def test_an_order_the_site_refuses_leaves_the_cart_empty(site, cart_id):
    site.order_refusal = (422, {"base": "Transaction Declined"})
    with pytest.raises(scs.Refused, match="did not take the order: .*Transaction Declined.*Nothing was ordered"):
        ordering(site, cart_id, maxTotal=1000)
    assert site.cart == []


def test_a_quote_for_another_account_is_not_ordered(site, cart_id):
    site.sessions[GOOD]["id"] = 8
    with pytest.raises(scs.Refused, match="another SendCutSend account"):
        ordering(site, cart_id, maxTotal=1000)


def test_an_old_quote_is_not_ordered(site, cart_id):
    record = scs.decode_quote(cart_id)
    record["t"] -= 8 * 24 * 3600
    with pytest.raises(scs.Refused, match="8 days old: quote again"):
        ordering(site, scs.encode_quote(record), maxTotal=1000)
    assert site.asked("POST", "/cart") == []


def test_the_order_api_answers_as_pc_supply_order_expects(site, cart_id):
    request = {"api": "order", "parameters": parameters(site), "cartId": cart_id, "dryRun": True}
    output = runpy.run_path(SCRIPT, init_globals={"request": request}, run_name="order")["output"]
    assert output["dryRun"] is True and output["total"] == pytest.approx(30.19)


def test_the_quote_api_answers_as_pc_supply_quote_expects(site):
    request = {
        "api": "quote",
        "parameters": parameters(site),
        "cart": {
            "parts": {
                "//pub/example:bracket": dict(
                    part(), count=1, format="step", binary=base64.b64encode(step_of(plate())).decode("ascii")
                )
            }
        },
    }
    output = runpy.run_path(SCRIPT, init_globals={"request": request}, run_name="quote")["output"]
    assert output["price"] == pytest.approx(8.48) and output["cartId"].startswith("scs1.")
