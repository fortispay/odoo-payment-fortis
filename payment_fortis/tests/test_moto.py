import re

from odoo import Command
from odoo.tests import JsonRpcException, tagged

from .common import (
    ACH_PRODUCT_ID, CC_PRODUCT_ID, LOCATION_ID, MOTO_ACH_PRODUCT_ID, MOTO_CC_PRODUCT_ID,
    FortisCommon, FortisHttpCommon, new_fortis_id,
)

STAFF_PASSWORD = "Fortis-staff-pass-1!"
CUSTOMER_ADDRESS = {
    "street": "1 Main St", "city": "Springfield", "state": "CA", "postal_code": "62704", "country": "US",
}


def _product_id(provider, tx):
    return provider._fortis_prepare_transaction_payload(tx, account_vault_id="token")["product_transaction_id"]


@tagged("post_install", "-at_install")
class TestMotoCharges(FortisCommon):
    """MOTO is a flag on the payment or on the saved payment method, never a guess from the user."""

    def setUp(self):
        super().setUp()
        self.provider.fortis_enable_moto_ecommerce = True

    def _token(self, moto, payment_method):
        return self.env["payment.token"].create({
            "provider_id": self.provider.id, "payment_method_id": payment_method.id, "partner_id": self.partner.id,
            "provider_ref": new_fortis_id(), "payment_details": "1111", "fortis_is_moto": moto,
        })

    def test_a_payment_staff_marked_as_moto_uses_the_moto_product_ids(self):
        card = self._new_transaction(fortis_is_moto=True)
        ach = self._new_transaction(payment_method_id=self.ach.id, fortis_is_moto=True)
        self.assertEqual(_product_id(self.provider, card), MOTO_CC_PRODUCT_ID)
        self.assertEqual(_product_id(self.provider, ach), MOTO_ACH_PRODUCT_ID)

    def test_an_online_payment_that_staff_did_not_mark_uses_the_ecommerce_product_ids(self):
        card = self._new_transaction()
        ach = self._new_transaction(payment_method_id=self.ach.id)
        self.assertEqual(_product_id(self.provider, card), CC_PRODUCT_ID)
        self.assertEqual(_product_id(self.provider, ach), ACH_PRODUCT_ID)

    def test_a_staff_member_paying_online_without_marking_it_still_uses_the_ecommerce_product(self):
        tx = self._new_transaction()
        self.assertEqual(_product_id(self.provider, tx.with_user(self.admin_user)), CC_PRODUCT_ID)

    def test_a_back_office_charge_on_a_card_that_staff_keyed_in_uses_the_moto_product_id(self):
        token = self._token(True, self.card)
        tx = self._new_transaction(flow="token", operation="offline", token_id=token.id)
        self.assertEqual(_product_id(self.provider, tx), MOTO_CC_PRODUCT_ID)

    def test_a_back_office_charge_on_an_account_that_staff_keyed_in_uses_the_moto_product_id(self):
        token = self._token(True, self.ach)
        tx = self._new_transaction(flow="token", operation="offline", payment_method_id=self.ach.id, token_id=token.id)
        self.assertEqual(_product_id(self.provider, tx), MOTO_ACH_PRODUCT_ID)

    def test_a_back_office_charge_on_a_payment_method_the_customer_saved_uses_the_ecommerce_product_id(self):
        card = self._new_transaction(flow="token", operation="offline", token_id=self._token(False, self.card).id)
        ach = self._new_transaction(
            flow="token", operation="offline", payment_method_id=self.ach.id, token_id=self._token(False, self.ach).id,
        )
        self.assertEqual(_product_id(self.provider, card), CC_PRODUCT_ID)
        self.assertEqual(_product_id(self.provider, ach), ACH_PRODUCT_ID)

    def test_without_moto_support_nothing_is_charged_as_moto(self):
        self.provider.fortis_enable_moto_ecommerce = False
        flagged = self._new_transaction(fortis_is_moto=True)
        on_token = self._new_transaction(flow="token", operation="offline", token_id=self._token(True, self.card).id)
        self.assertEqual(_product_id(self.provider, flagged), CC_PRODUCT_ID)
        self.assertEqual(_product_id(self.provider, on_token), CC_PRODUCT_ID)

    def test_a_payment_method_staff_keyed_in_is_never_offered_on_online_payment_pages(self):
        keyed_in, saved = self._token(True, self.card), self._token(False, self.card)
        tokens = self.env["payment.token"]
        for is_validation in (False, True):
            available = tokens._get_available_tokens([self.provider.id], self.partner.id, is_validation=is_validation)
            self.assertIn(saved, available)
            self.assertNotIn(keyed_in, available)

    def test_a_payment_method_saved_from_a_moto_payment_is_marked_as_moto(self):
        moto = self._new_transaction(fortis_is_moto=True, tokenize=True)
        moto._tokenize({"id": new_fortis_id()})
        self.assertTrue(moto.token_id.fortis_is_moto)
        online = self._new_transaction(tokenize=True)
        online._tokenize({"id": new_fortis_id()})
        self.assertFalse(online.token_id.fortis_is_moto)

    def test_a_payment_method_saved_on_the_payment_method_page_is_not_moto(self):
        tx = self._new_transaction(operation="validation", fortis_is_moto=True)
        tx._tokenize({"fortis_token": {"id": new_fortis_id(), "last_four": "1111"}})
        self.assertFalse(tx.token_id.fortis_is_moto)

    def _binding_error(self, tx, product_id):
        charge = {"id": new_fortis_id(), "location_id": LOCATION_ID, "product_transaction_id": product_id}
        return tx._fortis_binding_error(charge, None)

    def test_a_moto_payment_charged_on_an_ecommerce_product_is_refused(self):
        tx = self._new_transaction(fortis_is_moto=True)
        self.assertEqual(self._binding_error(tx, CC_PRODUCT_ID), "product")
        self.assertEqual(self._binding_error(tx, ACH_PRODUCT_ID), "product")
        self.assertIsNone(self._binding_error(tx, MOTO_CC_PRODUCT_ID))

    def test_an_ecommerce_payment_charged_on_a_moto_product_is_refused(self):
        tx = self._new_transaction()
        self.assertEqual(self._binding_error(tx, MOTO_CC_PRODUCT_ID), "product")
        self.assertEqual(self._binding_error(tx, MOTO_ACH_PRODUCT_ID), "product")
        self.assertIsNone(self._binding_error(tx, CC_PRODUCT_ID))

    def test_a_moto_card_payment_refuses_the_moto_ach_product(self):
        """Binding is method-specific: card and ACH products are not interchangeable."""
        tx = self._new_transaction(fortis_is_moto=True)
        self.assertEqual(self._binding_error(tx, MOTO_ACH_PRODUCT_ID), "product")

    def test_a_moto_card_payment_refuses_ecommerce_ach_when_moto_ach_is_unset(self):
        """Fallback ACH for MOTO must not widen the allow-set of a MOTO card charge."""
        self.provider.fortis_sandbox_moto_ach_product_transaction_id = False
        tx = self._new_transaction(fortis_is_moto=True)
        self.assertEqual(self._binding_error(tx, ACH_PRODUCT_ID), "product")
        self.assertIsNone(self._binding_error(tx, MOTO_CC_PRODUCT_ID))

    def test_a_payment_flagged_as_moto_is_ecommerce_when_moto_support_is_off(self):
        self.provider.fortis_enable_moto_ecommerce = False
        tx = self._new_transaction(fortis_is_moto=True)
        self.assertEqual(self._binding_error(tx, MOTO_CC_PRODUCT_ID), "product")
        self.assertIsNone(self._binding_error(tx, CC_PRODUCT_ID))

    def test_a_product_id_configured_for_both_channels_is_accepted_for_both(self):
        self.provider.fortis_sandbox_moto_cc_product_transaction_id = CC_PRODUCT_ID
        for is_moto in (True, False):
            tx = self._new_transaction(fortis_is_moto=is_moto)
            self.assertIsNone(self._binding_error(tx, CC_PRODUCT_ID), is_moto)

    def test_a_moto_ach_payment_without_a_moto_ach_product_is_accepted_on_the_ecommerce_ach_product(self):
        self.provider.fortis_sandbox_moto_ach_product_transaction_id = False
        tx = self._new_transaction(payment_method_id=self.ach.id, fortis_is_moto=True)
        self.assertEqual(_product_id(self.provider, tx), ACH_PRODUCT_ID)
        self.assertIsNone(self._binding_error(tx, ACH_PRODUCT_ID))
        self.assertEqual(self._binding_error(tx, CC_PRODUCT_ID), "product")


@tagged("post_install", "-at_install")
class TestMotoOnThePaymentPage(FortisHttpCommon):
    """Only staff can mark a payment as MOTO from the payment page, and the server enforces it."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.provider.fortis_enable_moto_ecommerce = True
        users = cls.env["res.users"]
        cls.staff = users.create({
            "name": "Fortis Staff", "login": "fortis_staff", "password": STAFF_PASSWORD,
            "group_ids": [Command.set([cls.env.ref("base.group_user").id])],
        })
        cls.portal_customer = users.create({
            "name": "Fortis Portal", "login": "fortis_portal", "password": STAFF_PASSWORD,
            "group_ids": [Command.set([cls.env.ref("base.group_portal").id])],
        })

    def _intention_product_id(self, **extra):
        params = dict(self._intention_params(), **extra)
        self.assertTrue(self.make_jsonrpc_request("/payment/fortis/intention", params)["client_token"])
        body = self.fortis.calls_to("POST", "/v1/elements/transaction/intention")[-1]["body"]
        return body["methods"][0]["product_transaction_id"]

    def _transaction(self, **extra):
        return self._get_tx(self._start_payment(**extra))

    def _intention_billing(self, payer, **extra):
        """The billing address and the editable flag the intention returns for a payment of the customer's invoice."""
        invoice = self._create_invoice(self.partner)
        params = dict(self._intention_params(partner=payer, invoice=invoice), **extra)
        result = self.make_jsonrpc_request("/payment/fortis/intention", params)
        self.assertTrue(result["client_token"])
        return result["billing_address"], result["billing_editable"]

    def _moto_checkboxes(self):
        response = self._portal_pay(**self._prepare_pay_values())
        self.assertEqual(response.status_code, 200)
        return re.findall(r'<input[^>]*name="fortis_moto_checkbox"[^>]*>', response.text)

    def _pay_with_token(self, token):
        values = self._prepare_transaction_values(None, token.id, "token")
        values["tokenization_requested"] = False
        return self._portal_transaction(**values)

    def _keyed_in_token(self):
        return self.env["payment.token"].create({
            "provider_id": self.provider.id, "payment_method_id": self.card.id, "partner_id": self.partner.id,
            "provider_ref": new_fortis_id(), "payment_details": "1111", "fortis_is_moto": True,
        })

    def test_staff_see_the_moto_checkbox_ticked(self):
        self.authenticate(self.staff.login, STAFF_PASSWORD)
        checkboxes = self._moto_checkboxes()
        self.assertTrue(checkboxes)
        self.assertTrue(all("checked" in checkbox for checkbox in checkboxes))

    def test_customers_and_visitors_do_not_see_the_moto_checkbox(self):
        for login in (None, self.portal_customer.login):
            self.authenticate(login, STAFF_PASSWORD if login else None)
            self.assertFalse(self._moto_checkboxes(), login)

    def test_staff_do_not_see_the_moto_checkbox_when_moto_support_is_off(self):
        self.provider.fortis_enable_moto_ecommerce = False
        self.authenticate(self.staff.login, STAFF_PASSWORD)
        self.assertFalse(self._moto_checkboxes())

    def test_visitors_cannot_pay_with_a_payment_method_staff_keyed_in(self):
        token = self._keyed_in_token()
        with self.assertRaises(JsonRpcException):
            self._pay_with_token(token)
        self.assertFalse(self.fortis.calls_to("POST", "/v1/transactions"))
        self.assertFalse(self.env["payment.transaction"].search([("token_id", "=", token.id)]))

    def test_staff_paying_with_a_payment_method_they_keyed_in_charge_the_moto_product(self):
        self.authenticate(self.staff.login, STAFF_PASSWORD)
        self._pay_with_token(self._keyed_in_token())
        body = self.fortis.calls_to("POST", "/v1/transactions/cc/sale/token")[-1]["body"]
        self.assertEqual(body["product_transaction_id"], MOTO_CC_PRODUCT_ID)

    def test_the_intention_of_a_payment_staff_marked_as_moto_uses_the_moto_product(self):
        self.authenticate(self.staff.login, STAFF_PASSWORD)
        self.assertEqual(self._intention_product_id(fortis_is_moto=True), MOTO_CC_PRODUCT_ID)

    def test_the_intention_of_a_payment_staff_did_not_mark_uses_the_ecommerce_product(self):
        self.authenticate(self.staff.login, STAFF_PASSWORD)
        self.assertEqual(self._intention_product_id(), CC_PRODUCT_ID)
        self.assertEqual(self._intention_product_id(fortis_is_moto=False), CC_PRODUCT_ID)

    def test_a_payment_staff_marked_as_moto_shows_the_address_of_the_customer_to_check(self):
        self.staff.partner_id.write({"street": "9 Staff Rd", "city": "Elsewhere"})
        self.authenticate(self.staff.login, STAFF_PASSWORD)
        billing, editable = self._intention_billing(self.staff.partner_id, fortis_is_moto=True)
        self.assertEqual(billing, CUSTOMER_ADDRESS, "the customer's address, not the staff member's")
        self.assertTrue(editable)

    def test_the_address_of_a_quotation_staff_marked_as_moto_is_its_invoice_address(self):
        order = self._create_sale_order()
        self.authenticate(self.staff.login, STAFF_PASSWORD)
        params = dict(self._intention_params(partner=self.staff.partner_id, sale_order=order), fortis_is_moto=True)
        result = self.make_jsonrpc_request("/payment/fortis/intention", params)
        self.assertEqual(result["billing_address"], CUSTOMER_ADDRESS)
        self.assertTrue(result["billing_editable"])

    def test_the_address_of_a_payment_staff_did_not_mark_is_the_payers_and_stays_hidden(self):
        self.staff.partner_id.write({"street": "9 Staff Rd", "city": "Elsewhere"})
        self.authenticate(self.staff.login, STAFF_PASSWORD)
        billing, editable = self._intention_billing(self.staff.partner_id)
        self.assertEqual(billing, {"street": "9 Staff Rd", "city": "Elsewhere"})
        self.assertFalse(editable)

    def test_customers_and_visitors_cannot_ask_for_the_customers_address_to_be_shown(self):
        for login in (None, self.portal_customer.login):
            self.authenticate(login, STAFF_PASSWORD if login else None)
            billing, editable = self._intention_billing(self.partner, fortis_is_moto=True)
            self.assertEqual(billing, CUSTOMER_ADDRESS, login)  # their own address
            self.assertFalse(editable, login)

    def test_customers_and_visitors_cannot_ask_for_the_moto_product(self):
        for login in (None, self.portal_customer.login):
            self.authenticate(login, STAFF_PASSWORD if login else None)
            self.assertEqual(self._intention_product_id(fortis_is_moto=True), CC_PRODUCT_ID, login)

    def test_the_moto_flag_is_ignored_when_moto_support_is_off(self):
        self.provider.fortis_enable_moto_ecommerce = False
        self.authenticate(self.staff.login, STAFF_PASSWORD)
        self.assertEqual(self._intention_product_id(fortis_is_moto=True), CC_PRODUCT_ID)

    def test_a_payment_staff_marked_as_moto_is_created_as_moto(self):
        self.authenticate(self.staff.login, STAFF_PASSWORD)
        self.assertTrue(self._transaction(fortis_is_moto=True).fortis_is_moto)
        self.assertFalse(self._transaction().fortis_is_moto)

    def test_a_payment_customers_and_visitors_mark_as_moto_is_created_as_ecommerce(self):
        for login in (None, self.portal_customer.login):
            self.authenticate(login, STAFF_PASSWORD if login else None)
            self.assertFalse(self._transaction(fortis_is_moto=True).fortis_is_moto, login)

    def test_a_moto_payment_is_confirmed_only_with_a_charge_on_the_moto_product(self):
        self.authenticate(self.staff.login, STAFF_PASSWORD)
        reference = self._start_payment(fortis_is_moto=True)
        wrong = self._confirm(reference, self.fortis.charge(product_transaction_id=CC_PRODUCT_ID))
        self.assertFalse(wrong["success"])
        self.assertEqual(self._get_tx(reference).state, "draft")
        right = self._confirm(reference, self.fortis.charge(product_transaction_id=MOTO_CC_PRODUCT_ID))
        self.assertTrue(right["success"])
        self.assertEqual(self._get_tx(reference).state, "done")

    def test_an_online_payment_is_not_confirmed_with_a_charge_on_the_moto_product(self):
        reference = self._start_payment()
        result = self._confirm(reference, self.fortis.charge(product_transaction_id=MOTO_CC_PRODUCT_ID))
        self.assertFalse(result["success"])
        self.assertEqual(self._get_tx(reference).state, "draft")

    def test_a_keyed_in_payment_method_is_not_listed_on_the_portal_payment_page(self):
        """Never offer staff-keyed methods on checkout or portal pages."""
        partner = self.portal_customer.partner_id
        keyed_in = self.env["payment.token"].create({
            "provider_id": self.provider.id, "payment_method_id": self.card.id, "partner_id": partner.id,
            "provider_ref": new_fortis_id(), "payment_details": "1111", "fortis_is_moto": True,
        })
        customer_saved = self.env["payment.token"].create({
            "provider_id": self.provider.id, "payment_method_id": self.card.id, "partner_id": partner.id,
            "provider_ref": new_fortis_id(), "payment_details": "4242", "fortis_is_moto": False,
        })
        self.authenticate(self.portal_customer.login, STAFF_PASSWORD)
        context = self._get_portal_payment_method_context()
        self.assertIn(customer_saved.id, context["token_ids"])
        self.assertNotIn(keyed_in.id, context["token_ids"])
