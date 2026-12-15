"""Every call the Fortis payment form (payment_form.js) makes, success and error paths.

This is the frontend contract: intention → create transaction → confirm / void_orphan,
plus the staff MOTO checkbox and portal restrictions.
"""
import re
from datetime import timedelta

from odoo import Command, fields
from odoo.tests import JsonRpcException, tagged

from .common import (
    CC_PRODUCT_ID, LOCATION_ID, MOTO_CC_PRODUCT_ID, FortisHttpCommon, new_fortis_id,
)

STAFF_PASSWORD = "Fortis-staff-pass-1!"


@tagged("post_install", "-at_install")
class TestFrontendPaymentFlow(FortisHttpCommon):
    """Simulate the browser payment form end to end (with a fake Fortis gateway)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.provider.fortis_enable_moto_ecommerce = True
        users = cls.env["res.users"]
        cls.staff = users.create({
            "name": "Frontend Staff", "login": "fortis_fe_staff", "password": STAFF_PASSWORD,
            "group_ids": [Command.set([cls.env.ref("base.group_user").id])],
        })
        cls.portal_customer = users.create({
            "name": "Frontend Portal", "login": "fortis_fe_portal", "password": STAFF_PASSWORD,
            "group_ids": [Command.set([cls.env.ref("base.group_portal").id])],
        })

    def _frontend_pay(self, *, fortis_is_moto=False, product_id=None):
        """Same sequence as payment_form.js: intention → transaction → confirm."""
        intention = self.make_jsonrpc_request("/payment/fortis/intention", {
            **self._intention_params(), "fortis_is_moto": fortis_is_moto,
        })
        self.assertTrue(intention.get("client_token"), intention)
        reference = self._start_payment(fortis_is_moto=fortis_is_moto)
        fortis_id = self.fortis.charge(
            product_transaction_id=product_id or (
                MOTO_CC_PRODUCT_ID if fortis_is_moto else CC_PRODUCT_ID
            ),
        )
        result = self._confirm(reference, fortis_id)
        return reference, result

    def test_staff_ecommerce_checkout_completes_from_the_frontend_sequence(self):
        self.authenticate(self.staff.login, STAFF_PASSWORD)
        reference, result = self._frontend_pay(fortis_is_moto=False)
        self.assertTrue(result["success"])
        tx = self._get_tx(reference)
        self.assertEqual(tx.state, "done")
        self.assertFalse(tx.fortis_is_moto)

    def test_staff_moto_checkout_completes_from_the_frontend_sequence(self):
        self.authenticate(self.staff.login, STAFF_PASSWORD)
        reference, result = self._frontend_pay(fortis_is_moto=True)
        self.assertTrue(result["success"])
        tx = self._get_tx(reference)
        self.assertEqual(tx.state, "done")
        self.assertTrue(tx.fortis_is_moto)
        body = self.fortis.calls_to("POST", "/v1/elements/transaction/intention")[-1]["body"]
        self.assertEqual(body["methods"][0]["product_transaction_id"], MOTO_CC_PRODUCT_ID)

    def test_portal_customer_checkout_stays_ecommerce_even_if_moto_is_sent(self):
        self.authenticate(self.portal_customer.login, STAFF_PASSWORD)
        reference, result = self._frontend_pay(fortis_is_moto=True, product_id=CC_PRODUCT_ID)
        self.assertTrue(result["success"])
        self.assertFalse(self._get_tx(reference).fortis_is_moto)

    def test_visitor_checkout_stays_ecommerce_even_if_moto_is_sent(self):
        self.authenticate(None, None)
        reference, result = self._frontend_pay(fortis_is_moto=True, product_id=CC_PRODUCT_ID)
        self.assertTrue(result["success"])
        self.assertFalse(self._get_tx(reference).fortis_is_moto)

    def test_staff_phone_or_mail_order_checkbox_is_on_the_payment_page_and_ticked(self):
        self.authenticate(self.staff.login, STAFF_PASSWORD)
        page = self._portal_pay(**self._prepare_pay_values()).text
        boxes = re.findall(r'<input[^>]*name="fortis_moto_checkbox"[^>]*>', page)
        self.assertTrue(boxes)
        self.assertTrue(all("checked" in box for box in boxes))
        self.assertIn("Phone or mail order", page)
        self.assertIn(
            "Keep ticked if the customer gave you their payment details by phone, email, or post. "
            "Untick only if the customer is entering their payment details themselves on this screen.",
            " ".join(page.split()),
        )
        self.assertNotIn("Process as MOTO", page)

    def test_the_inline_forms_have_no_header_that_repeats_the_payment_method_label(self):
        """The payment method row already names "Card" or "ACH Direct Debit"; the form must not name it a second time."""
        page = self._portal_pay(**self._prepare_pay_values()).text
        forms = re.findall(r'<div[^>]*o_fortis_payment_container[^>]*>(.*?)name="fortis-payment-element-target"', page, re.S)
        self.assertTrue(forms)
        for form in forms:
            self.assertNotIn("<h4", form)

    def test_portal_and_visitor_pages_have_no_moto_checkbox(self):
        for login in (None, self.portal_customer.login):
            self.authenticate(login, STAFF_PASSWORD if login else None)
            page = self._portal_pay(**self._prepare_pay_values()).text
            self.assertNotIn('name="fortis_moto_checkbox"', page, login)

    def test_frontend_shows_friendly_error_when_fortis_intention_fails(self):
        self.fortis.failing = ["POST /v1/elements"]
        result = self.make_jsonrpc_request("/payment/fortis/intention", self._intention_params())
        self.assertEqual(
            result["error_message"],
            "Could not communicate with Fortis. Please verify your credentials.",
        )
        self.assertFalse(result.get("client_token"))

    def test_frontend_confirm_refuses_moto_charge_on_ecommerce_payment(self):
        reference = self._start_payment()
        result = self._confirm(reference, self.fortis.charge(product_transaction_id=MOTO_CC_PRODUCT_ID))
        self.assertFalse(result["success"])
        self.assertIn("could not be verified", result["error"])
        self.assertEqual(self._get_tx(reference).state, "draft")

    def test_frontend_confirm_refuses_ecommerce_charge_on_moto_payment(self):
        self.authenticate(self.staff.login, STAFF_PASSWORD)
        reference = self._start_payment(fortis_is_moto=True)
        result = self._confirm(reference, self.fortis.charge(product_transaction_id=CC_PRODUCT_ID))
        self.assertFalse(result["success"])
        self.assertIn("could not be verified", result["error"])
        self.assertEqual(self._get_tx(reference).state, "draft")

    def test_frontend_confirm_wrong_session_returns_friendly_error(self):
        reference = self._start_payment()
        self.authenticate(None, None)
        result = self._confirm(reference, self.fortis.charge())
        self.assertFalse(result["success"])
        self.assertIn("does not belong to your session", result["error"])

    def test_frontend_void_orphan_refuses_unknown_charge(self):
        result = self.make_jsonrpc_request("/payment/fortis/void_orphan", {
            "provider_id": self.provider.id,
            "fortis_transaction_id": self.fortis.charge(),
        })
        self.assertFalse(result["voided"])

    def test_frontend_cannot_pay_with_a_staff_keyed_token(self):
        token = self.env["payment.token"].create({
            "provider_id": self.provider.id, "payment_method_id": self.card.id,
            "partner_id": self.partner.id, "provider_ref": new_fortis_id(),
            "payment_details": "1111", "fortis_is_moto": True,
        })
        values = self._prepare_transaction_values(None, token.id, "token")
        values["tokenization_requested"] = False
        with self.assertRaises(JsonRpcException):
            self._portal_transaction(**values)
        self.assertFalse(self.fortis.calls_to("POST", "/v1/transactions"))
        self.assertFalse(self.env["payment.transaction"].search([("token_id", "=", token.id)]))

    def test_staff_token_charge_on_keyed_in_method_uses_moto_product(self):
        self.authenticate(self.staff.login, STAFF_PASSWORD)
        token = self.env["payment.token"].create({
            "provider_id": self.provider.id, "payment_method_id": self.card.id,
            "partner_id": self.partner.id, "provider_ref": new_fortis_id(),
            "payment_details": "1111", "fortis_is_moto": True,
        })
        values = self._prepare_transaction_values(None, token.id, "token")
        values["tokenization_requested"] = False
        self._portal_transaction(**values)
        body = self.fortis.calls_to("POST", "/v1/transactions/cc/sale/token")[-1]["body"]
        self.assertEqual(body["product_transaction_id"], MOTO_CC_PRODUCT_ID)

    def test_tampered_intention_signature_is_forbidden(self):
        params = self._intention_params()
        params["amount_minor"] = 1
        with self.assertRaises(JsonRpcException):
            self.make_jsonrpc_request("/payment/fortis/intention", params)


@tagged("post_install", "-at_install")
class TestVoidOrphan(FortisHttpCommon):
    """/payment/fortis/void_orphan reverses a charge that no Odoo transaction accepted, and nothing else."""

    def _orphan_charge(self, amount_minor=5000):
        """A fresh charge on this location that carries the contact of the visitor's intention."""
        self.make_jsonrpc_request("/payment/fortis/intention", self._intention_params())
        return self.fortis.charge(
            amount_minor=amount_minor, location_id=LOCATION_ID, product_transaction_id=CC_PRODUCT_ID,
            contact_id=self.partner.fortis_contact_id, created_ts=int(fields.Datetime.now().timestamp()),
        )

    def _void(self, fortis_id):
        return self.make_jsonrpc_request("/payment/fortis/void_orphan", {
            "provider_id": self.provider.id, "fortis_transaction_id": fortis_id,
        })

    def test_a_charge_without_an_odoo_transaction_is_voided(self):
        fortis_id = self._orphan_charge()
        self.assertEqual(self._void(fortis_id), {"voided": True})
        self.assertTrue(self.fortis.calls_to("PUT", f"/v1/transactions/{fortis_id}/void"))

    def test_a_charge_is_not_voided_while_the_visitors_payment_is_still_confirming_it(self):
        """The payment form confirms a charge while a duplicate event may ask to void it."""
        fortis_id = self._orphan_charge()
        self._start_payment()  # a draft payment of the same amount, waiting for its charge
        self.assertEqual(self._void(fortis_id), {"voided": False})
        self.assertFalse(self.fortis.calls_to("PUT", "/void"))

    def test_a_pending_payment_of_another_amount_does_not_protect_the_charge(self):
        fortis_id = self._orphan_charge(amount_minor=7300)
        self._start_payment()  # 50.00, not 73.00
        self.assertEqual(self._void(fortis_id), {"voided": True})

    def test_an_old_pending_payment_does_not_protect_the_charge(self):
        fortis_id = self._orphan_charge()
        tx = self._get_tx(self._start_payment())
        self.env.cr.execute(
            "UPDATE payment_transaction SET create_date = %s WHERE id = %s",
            [fields.Datetime.now() - timedelta(hours=1), tx.id],
        )
        tx.invalidate_recordset(["create_date"])
        self.assertEqual(self._void(fortis_id), {"voided": True})

    def test_a_charge_already_bound_to_a_payment_is_never_voided(self):
        fortis_id = self._orphan_charge()
        reference = self._start_payment()
        self.assertTrue(self._confirm(reference, fortis_id)["success"])
        self.assertEqual(self._void(fortis_id), {"voided": False})
        self.assertFalse(self.fortis.calls_to("PUT", "/void"))
