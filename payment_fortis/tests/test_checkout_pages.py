import html
import json
import re

import lxml.html
from odoo.tests import tagged

from .common import FortisHttpCommon


@tagged("post_install", "-at_install")
class TestCheckoutPages(FortisHttpCommon):
    """What the shop and portal payment pages render and what they refuse to render."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.victim = cls._create_us_partner("Victor Victim", street="99 Secret Lane", city="Hiddenville", zip="90210")
        cls.victim_invoice = cls._create_invoice(cls.victim)

    def _open_checkout(self, **query):
        order = self._create_sale_order()
        self._authenticate(None, None, sale_order_id=order.id)
        query_string = "&".join(f"{k}={v}" for k, v in query.items())
        return self.url_open("/shop/payment" + (f"?{query_string}" if query_string else ""))

    def _inline_form_values(self, page):
        match = re.search(r'data-fortis-inline-form-values="([^"]*)"', page)
        return json.loads(html.unescape(match.group(1))) if match else None

    def _fortis_save_boxes(self, page):
        """The "Save my payment details" boxes in the Fortis options of a page (other providers may show their own)."""
        return lxml.html.fromstring(page).xpath(
            "//div[@name='o_payment_inline_form'][.//div[@name='o_fortis_element_container']]"
            "//input[@name='o_payment_tokenize_checkbox']"
        )

    def test_checkout_page_makes_no_fortis_call(self):
        page = self._open_checkout().text
        self.assertIsNotNone(self._inline_form_values(page), "the Fortis payment form must be on the page")
        self.assertFalse(self.fortis.calls, "the page may only prepare the form; Fortis is called when the option is selected")

    def test_inline_form_values_hold_no_personal_data(self):
        values = self._inline_form_values(self._open_checkout().text)
        self.assertTrue(values["intention_params"]["signature"])
        self.assertFalse({"first_name", "last_name", "billing_address", "address"} & set(values))

    def test_a_guest_is_not_offered_to_save_payment_details_at_the_shop_checkout(self):
        page = self._open_checkout().text
        self.assertIsNotNone(self._inline_form_values(page))
        self.assertFalse(self._fortis_save_boxes(page))

    def test_a_guest_is_not_offered_to_save_payment_details_when_paying_a_quotation(self):
        order = self._create_sale_order()
        self.authenticate(None, None)
        page = self.url_open(f"/my/orders/{order.id}?access_token={order._portal_ensure_token()}").text
        self.assertIn("o_fortis_payment_container", page)
        self.assertFalse(self._fortis_save_boxes(page))

    def test_a_logged_in_customer_is_offered_to_save_payment_details_when_paying_a_quotation(self):
        order = self._create_sale_order(partner=self.portal_user.partner_id)
        self.authenticate(self.portal_user.login, self.portal_user.login)
        page = self.url_open(f"/my/orders/{order.id}").text
        self.assertIn("o_fortis_payment_container", page)
        self.assertTrue(self._fortis_save_boxes(page))

    def test_another_customers_invoice_id_in_the_url_leaks_nothing(self):
        page = self._open_checkout(invoice_id=self.victim_invoice.id).text
        for secret in ("Victor Victim", "99 Secret Lane", "Hiddenville", "90210", self.victim.email):
            self.assertNotIn(secret, page)
        values = self._inline_form_values(page)
        self.assertEqual(values["intention_params"]["invoice_id"], 0)

    def test_payment_method_page_refuses_another_customers_invoice(self):
        self.authenticate(self.portal_user.login, self.portal_user.login)
        response = self.url_open(f"/my/payment_method?invoice_id={self.victim_invoice.id}")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.url_open("/my/payment_method").status_code, 200)

    def test_no_apple_pay_verification_route_is_exposed(self):
        self.assertEqual(self.url_open("/.well-known/apple-developer-merchantid-domain-association").status_code, 404)
