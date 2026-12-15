from odoo.tests import JsonRpcException, tagged

from .common import CC_PRODUCT_ID, FortisHttpCommon


@tagged("post_install", "-at_install")
class TestPaymentIntention(FortisHttpCommon):
    """The payment form asks /payment/fortis/intention for a Fortis Elements session when it is selected."""

    def _intention(self, params):
        return self.make_jsonrpc_request("/payment/fortis/intention", params)

    def test_tampered_intention_parameters_are_rejected(self):
        params = self._intention_params()
        params["amount_minor"] = 100  # keeps the old signature
        with self.assertRaises(JsonRpcException):
            self._intention(params)
        self.assertFalse(self.fortis.calls_to(path="/v1/elements"))

    def test_signed_intention_returns_a_client_token_and_uses_the_ecommerce_product(self):
        result = self._intention(self._intention_params())
        self.assertTrue(result["client_token"])
        body = self.fortis.calls_to("POST", "/v1/elements/transaction/intention")[0]["body"]
        self.assertEqual(body["amount"], 5000)
        self.assertEqual(body["methods"][0]["product_transaction_id"], CC_PRODUCT_ID)

    def test_changed_order_total_asks_the_customer_to_reload(self):
        order = self._create_sale_order()
        result = self._intention(self._intention_params(amount_minor=4000, sale_order=order))
        self.assertEqual(result["error_message"], "The order or invoice has changed. Please reload the page.")
        self.assertFalse(self.fortis.calls)

    def test_a_visitor_is_rate_limited_after_thirty_intentions(self):
        params = self._intention_params()
        for _ in range(30):
            self.assertFalse(self._intention(params)["error_message"])
        self.assertIn("Too many payment attempts", self._intention(params)["error_message"])
        self.assertEqual(len(self.fortis.calls_to("POST", "/v1/elements/transaction/intention")), 30)

    def test_fortis_errors_are_not_shown_to_the_customer(self):
        self.fortis.failing = ["POST /v1/elements"]
        result = self._intention(self._intention_params())
        self.assertEqual(result["error_message"], "Could not communicate with Fortis. Please verify your credentials.")
        self.assertNotIn("forced", str(result))

    def test_customer_contact_is_synced_with_fortis_only_when_the_profile_changed(self):
        params = self._intention_params()
        self._intention(params)
        self.assertTrue(self.fortis.calls_to("POST", "/v1/contacts"), "the first intention creates the contact")
        self.fortis.calls.clear()
        self._intention(params)
        self.assertFalse(self.fortis.calls_to(path="/v1/contacts"), "an unchanged profile needs no contact call")
        self.partner.street = "500 New Street"
        self.fortis.calls.clear()
        self._intention(params)
        self.assertEqual(len(self.fortis.calls_to("PATCH", "/v1/contacts")), 1)
