from odoo.tests import tagged

from .common import FortisHttpCommon, new_fortis_id


@tagged("post_install", "-at_install")
class TestConfirmPayment(FortisHttpCommon):
    """/payment/fortis/confirm binds one verified Fortis charge to the visitor's own transaction."""

    def test_confirm_only_works_for_the_visitors_own_transaction(self):
        reference = self._start_payment()
        self.authenticate(None, None)  # another visitor, who never started a payment
        result = self._confirm(reference, self.fortis.charge())
        self.assertFalse(result["success"])
        self.assertIn("does not belong to your session", result["error"])
        self.assertEqual(self._get_tx(reference).state, "draft")

    def test_confirm_cannot_touch_another_customers_transaction(self):
        victim_reference = self._start_payment()
        self.authenticate(None, None)
        attacker_reference = self._start_payment()  # the attacker has a transaction of their own
        result = self._confirm(victim_reference, self.fortis.charge())  # a perfectly valid charge
        self.assertFalse(result["success"])
        self.assertEqual(self._get_tx(victim_reference).state, "draft", "the victim's transaction must not be changed")
        self.assertEqual(self._get_tx(attacker_reference).state, "draft", "a reference that is not the visitor's own must not confirm anything")

    def test_a_used_fortis_charge_cannot_pay_a_second_order(self):
        fortis_id = self.fortis.charge()
        first = self._start_payment()
        self.assertTrue(self._confirm(first, fortis_id)["success"])
        second = self._start_payment()
        result = self._confirm(second, fortis_id)
        self.assertFalse(result["success"])
        self.assertIn("could not be verified", result["error"])
        self.assertEqual(self._get_tx(first).state, "done")
        self.assertEqual(self._get_tx(second).state, "draft")

    def test_malformed_fortis_ids_are_refused_without_calling_fortis(self):
        reference = self._start_payment()
        for bad_id in ("../contacts", "abc"):
            result = self._confirm(reference, bad_id)
            self.assertEqual(result["error"], "Fortis did not return the transaction.")
        self.assertFalse(self.fortis.calls)

    def test_confirmed_charge_is_bound_and_tagged_with_the_odoo_reference(self):
        fortis_id = self.fortis.charge()
        reference = self._start_payment()
        self.assertTrue(self._confirm(reference, fortis_id)["success"])
        tx = self._get_tx(reference)
        self.assertEqual((tx.state, tx.provider_reference), ("done", fortis_id))
        tag = self.fortis.calls_to("PATCH", f"/v1/transactions/{fortis_id}")
        self.assertEqual(tag[0]["body"]["description"], reference)

    def test_confirming_the_same_payment_twice_is_harmless(self):
        fortis_id = self.fortis.charge()
        reference = self._start_payment()
        self._confirm(reference, fortis_id)
        tx = self._get_tx(reference)
        written = tx.write_date
        self.assertTrue(self._confirm(reference, fortis_id)["success"])
        self.assertEqual((tx.state, tx.write_date), ("done", written))

    def test_confirm_leaves_post_processing_level3_and_card_saving_to_the_cron(self):
        reference = self._start_payment()
        self._confirm(reference, self.fortis.charge())
        self.assertFalse(self._get_tx(reference).is_post_processed)
        self.assertFalse(self.fortis.calls_to(path="level3"))
        self.assertFalse(self.fortis.calls_to(path="/v1/tokens"))

    def test_charge_with_the_wrong_amount_is_voided_when_it_belongs_to_the_visitors_session(self):
        reference = self._start_payment()
        self.make_jsonrpc_request("/payment/fortis/intention", self._intention_params())  # remembers the visitor's contact
        order = self._create_sale_order()
        tx = self._get_tx(reference)
        tx.sale_order_ids = order
        fortis_id = self.fortis.charge(amount_minor=6000, contact_id=self.partner.fortis_contact_id)
        result = self._confirm(reference, fortis_id)
        self.assertFalse(result["success"])
        self.assertIn("amount does not match", result["error"])
        self.assertTrue(self.fortis.calls_to("PUT", f"/v1/transactions/{fortis_id}/void"), "the charge must be voided")
        self.assertNotEqual(tx.state, "done")
        activity = self.env["mail.activity"].search([("res_model", "=", "sale.order"), ("res_id", "=", order.id)])
        self.assertTrue(activity, "accounting must be alerted")

    def test_charge_with_the_wrong_amount_is_alerted_not_voided_when_it_cannot_be_tied_to_the_session(self):
        reference = self._start_payment()
        fortis_id = self.fortis.charge(amount_minor=6000)
        with self.assertLogs("odoo.addons.payment_fortis.models.payment_transaction", "WARNING") as logs:
            result = self._confirm(reference, fortis_id)
        self.assertFalse(result["success"])
        self.assertFalse(self.fortis.calls_to("PUT"), "a charge of unknown origin must never be voided automatically")
        self.assertIn("not voided automatically", " ".join(logs.output))

    def test_saving_a_payment_method_refuses_a_token_that_belongs_to_another_customer(self):
        other = self._create_us_partner("Someone Else")
        token_id = new_fortis_id()
        self._create_token(partner_id=other.id, provider_ref=token_id)
        reference = self._start_payment(is_validation=True, amount=None, currency_id=None)
        result = self._confirm(reference, None, token_id)
        self.assertFalse(result["success"])
        self.assertIn("could not be verified", result["error"])
        self.assertFalse(self.env["payment.token"].search([("partner_id", "=", self.partner.id), ("provider_ref", "=", token_id)]))
