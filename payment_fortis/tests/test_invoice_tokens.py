from odoo.tests import tagged

from .common import FortisCommon, new_fortis_id


@tagged("post_install", "-at_install")
class TestInvoicePaidWithSavedPaymentMethod(FortisCommon):
    """An invoice paid with a saved card or bank account is paid once Fortis has settled the charge."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Set here because the base class resets it: the payment is created by the real post-processing.
        cls.enable_post_process_patcher = False

    def setUp(self):
        super().setUp()
        self.invoice = self._create_invoice(self.partner)

    def _token(self, payment_method):
        return self.env["payment.token"].create({
            "provider_id": self.provider.id, "payment_method_id": payment_method.id, "partner_id": self.partner.id,
            "provider_ref": new_fortis_id(), "payment_details": "1111",
        })

    def _pay_on_the_invoice_page(self, payment_method):
        """What the payment link does: a transaction on the saved method, sent straight to Fortis."""
        tx = self._new_transaction(
            flow="token", operation="offline", payment_method_id=payment_method.id,
            token_id=self._token(payment_method).id, invoice_ids=[(6, 0, self.invoice.ids)],
        )
        tx._send_payment_request()
        return tx

    def _pay_with_the_wizard(self, payment_method):
        """What staff do with the Pay button on the invoice and a saved payment method."""
        line = self.provider.journal_id.inbound_payment_method_line_ids.filtered(
            lambda method_line: method_line.payment_provider_id == self.provider
        )
        wizard = self.env["account.payment.register"].with_context(
            active_model="account.move", active_ids=self.invoice.ids,
        ).create({"payment_method_line_id": line.id, "payment_token_id": self._token(payment_method).id})
        wizard.action_create_payments()
        return self.env["payment.transaction"].search([("invoice_ids", "in", self.invoice.ids)])

    def _post_process_as_the_status_page_does(self, tx):
        self.env.invalidate_all()  # each request starts with an empty cache
        tx._post_process()

    def _settle(self, tx, status_code=134):
        self.env.invalidate_all()  # the postback arrives in a later request
        tx._process("fortis", {
            "id": tx.provider_reference, "status_code": status_code, "transaction_amount": 5000, "currency_code": "USD",
        })
        self.env.invalidate_all()
        tx._post_process()

    def test_an_invoice_paid_on_its_page_with_a_saved_bank_account_is_paid_after_settlement(self):
        tx = self._pay_on_the_invoice_page(self.ach)
        self.assertEqual(tx.state, "pending")
        self._post_process_as_the_status_page_does(tx)
        self.assertEqual(self.invoice.payment_state, "not_paid", "a pending debit has not paid the invoice")
        self._settle(tx)
        self.assertEqual(tx.state, "done")
        self.assertIn(self.invoice.payment_state, ("paid", "in_payment"))

    def test_an_invoice_paid_by_staff_with_a_saved_bank_account_is_paid_after_settlement(self):
        tx = self._pay_with_the_wizard(self.ach)
        self.assertEqual(tx.state, "pending")
        self._post_process_as_the_status_page_does(tx)
        self.assertEqual(self.invoice.payment_state, "not_paid", "a pending debit has not paid the invoice")
        started_by_staff = tx.payment_id
        self._settle(tx)
        self.assertEqual(tx.state, "done")
        self.assertIn(self.invoice.payment_state, ("paid", "in_payment"))
        self.assertEqual(tx.payment_id.move_id.state, "posted")
        self.assertEqual(started_by_staff.state, "canceled", "the payment staff started is not left to be posted again")
        self.assertNotEqual(tx.payment_id, started_by_staff)

    def test_an_invoice_paid_by_staff_with_a_saved_card_is_paid_at_once(self):
        tx = self._pay_with_the_wizard(self.card)
        self.assertEqual(tx.state, "done")
        self.assertIn(self.invoice.payment_state, ("paid", "in_payment"))
