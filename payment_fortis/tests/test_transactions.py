from datetime import timedelta

from psycopg2 import IntegrityError

from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tests import tagged
from odoo.tools import mute_logger

from .common import FortisCommon, new_fortis_id


def fortis_data(fortis_id, status_code, amount_minor=5000):
    return {"id": fortis_id, "status_code": status_code, "transaction_amount": amount_minor, "currency_code": "USD"}


@tagged("post_install", "-at_install")
class TestTransactionStatus(FortisCommon):
    """How Fortis status codes become Odoo transaction states."""

    def test_ach_payment_stays_pending_until_it_is_settled(self):
        tx = self._new_transaction(payment_method_id=self.ach.id)
        fortis_id = new_fortis_id()
        for status in (131, 132, 133):  # pending origination, originating, originated
            tx._process("fortis", fortis_data(fortis_id, status))
            self.assertEqual(tx.state, "pending", f"status {status} is not settled yet")
        tx._process("fortis", fortis_data(fortis_id, 134))
        self.assertEqual(tx.state, "done")

    def test_declined_payment_shows_a_generic_message(self):
        tx = self._new_transaction()
        tx._process("fortis", fortis_data(new_fortis_id(), 301))
        self.assertEqual(tx.state, "error")
        self.assertEqual(tx.state_message, "The payment was declined. Please check your details or use another payment method.")

    def test_chargeback_keeps_the_state_and_alerts_accounting(self):
        order = self._create_sale_order()
        tx = self._new_transaction(payment_method_id=self.ach.id, sale_order_ids=[(6, 0, order.ids)])
        fortis_id = new_fortis_id()
        tx._process("fortis", fortis_data(fortis_id, 134))
        tx._process("fortis", fortis_data(fortis_id, 331))
        self.assertEqual(tx.state, "done", "a chargeback is reported, not applied")
        activity = self.env["mail.activity"].search([("res_model", "=", "sale.order"), ("res_id", "=", order.id), ("summary", "like", "Fortis: review")])
        self.assertTrue(activity)
        self.assertTrue(order.message_ids.filtered(lambda m: "charged back" in (m.body or "")))

    def test_voided_status_cancels_an_authorized_transaction(self):
        tx = self._new_transaction()
        fortis_id = new_fortis_id()
        tx._process("fortis", fortis_data(fortis_id, 102))
        self.assertEqual(tx.state, "authorized")
        tx._process("fortis", dict(fortis_data(fortis_id, 201), is_voided=True))
        self.assertEqual(tx.state, "cancel")

    def test_lost_postbacks_are_recovered_by_the_scheduled_check_of_pending_transactions(self):
        tx = self._new_transaction(payment_method_id=self.ach.id)
        fortis_id = new_fortis_id()
        tx._process("fortis", fortis_data(fortis_id, 131))
        tx.last_state_change = fields.Datetime.now() - timedelta(hours=2)
        self.fortis.charge(fortis_id=fortis_id, status_code=134)
        self.env["payment.transaction"]._cron_fortis_reconcile_pending()
        self.assertEqual(tx.state, "done")

    def test_review_lists_done_ach_transactions_that_fortis_has_not_settled(self):
        tx = self._new_transaction(payment_method_id=self.ach.id, provider_reference=new_fortis_id())
        tx._set_done()
        action = self.provider.action_fortis_review_ach_settlements()
        self.assertIn(tx.id, action["domain"][0][2])
        self.assertEqual(tx.state, "done", "reviewing must not change any state")


@tagged("post_install", "-at_install")
class TestAchSettlementConfirmsOrder(FortisCommon):
    """Orders are confirmed by the real post-processing only once an ACH payment has settled."""

    enable_post_process_patcher = False

    def test_order_is_confirmed_only_after_settlement(self):
        order = self._create_sale_order()
        tx = self._new_transaction(payment_method_id=self.ach.id, sale_order_ids=[(6, 0, order.ids)])
        fortis_id = new_fortis_id()
        tx._process("fortis", fortis_data(fortis_id, 131))
        tx._post_process()
        self.assertNotEqual(order.state, "sale", "a pending ACH payment must not confirm the order")
        self.env.invalidate_all()  # settlement arrives in a later request
        tx._process("fortis", fortis_data(fortis_id, 134))
        self.env.invalidate_all()
        tx._post_process()
        self.assertEqual(order.state, "sale")


@tagged("post_install", "-at_install")
class TestRefundsCaptureAndVoid(FortisCommon):
    """Operations that start from Odoo: refunds, capture and void."""

    def _paid_transaction(self, amount=100.0, **values):
        tx = self._new_transaction(amount=amount, provider_reference=new_fortis_id(), **values)
        tx._set_done()
        return tx

    def test_card_refund_completes_when_fortis_reports_it_refunded(self):
        refund = self._paid_transaction()._refund(amount_to_refund=50.0)
        self.assertEqual((refund.state, refund.fortis_status_code), ("done", "111"))

    def test_declined_refund_ends_in_error(self):
        self.fortis.refund_status = 301
        self.assertEqual(self._paid_transaction()._refund(amount_to_refund=10.0).state, "error")

    def test_ach_refund_is_pending_until_it_is_settled(self):
        source = self._paid_transaction(payment_method_id=self.ach.id)
        refund = source._refund(amount_to_refund=20.0)
        self.assertEqual(refund.state, "pending")
        refund._process("fortis", fortis_data(refund.provider_reference, 134, 2000))
        self.assertEqual(refund.state, "done")

    def test_refunds_cannot_exceed_what_is_still_refundable(self):
        source = self._paid_transaction()
        source._refund(amount_to_refund=40.0)
        source._refund(amount_to_refund=30.0)
        self.assertEqual(source._fortis_refundable_amount(), 30.0)
        calls = len(self.fortis.calls)
        with self.assertRaisesRegex(ValidationError, "exceeds"):
            self.env["account.payment.register"]._fortis_allocate_refund(source, 50.0)
        self.assertEqual(len(self.fortis.calls), calls, "an impossible refund must not reach Fortis")

    def test_refund_neither_looks_up_nor_syncs_the_customer_contact(self):
        self._paid_transaction()._refund(amount_to_refund=10.0)
        self.assertFalse(self.fortis.calls_to(path="/v1/contacts"))

    def test_authorized_payment_can_be_captured(self):
        self.provider.capture_manually = True
        tx = self._new_transaction()
        tx._process("fortis", fortis_data(new_fortis_id(), 102))
        self.assertEqual(tx.state, "authorized")
        tx._send_capture_request()
        self.assertEqual(tx.state, "done")

    def test_void_cancels_the_transaction_only_after_fortis_confirms_it(self):
        self.provider.capture_manually = True
        tx = self._new_transaction()
        tx._process("fortis", fortis_data(new_fortis_id(), 102))
        tx._send_void_request()
        self.assertEqual(tx.state, "cancel")

    def test_void_is_not_assumed_successful_when_fortis_refuses(self):
        self.provider.capture_manually = True
        tx = self._new_transaction()
        tx._process("fortis", fortis_data(new_fortis_id(), 102))
        self.fortis.failing = ["PUT"]
        with self.assertRaises(ValidationError):
            tx._send_void_request()
        self.assertEqual(tx.state, "authorized")

    def test_capture_void_and_refund_children_may_share_the_parents_fortis_id(self):
        fortis_id = new_fortis_id()
        parent = self._new_transaction(amount=100.0, provider_reference=fortis_id)
        parent._set_done()
        capture = parent._create_child_transaction(20.0)
        capture._process("fortis", fortis_data(fortis_id, 101, 2000))
        refund = parent._refund(amount_to_refund=10.0)
        self.assertEqual((capture.provider_reference, capture.state, refund.state), (fortis_id, "done", "done"))

    def test_a_cyclic_chain_of_source_transactions_ends_with_an_error(self):
        first, second = self._new_transaction(), self._new_transaction()
        first.source_transaction_id, second.source_transaction_id = second, first
        with self.assertRaises(ValidationError):
            first._fortis_find_source_provider_reference()


@tagged("post_install", "-at_install")
class TestOneChargeOneTransaction(FortisCommon):
    """A Fortis charge must settle exactly one Odoo transaction."""

    def test_the_database_refuses_a_second_transaction_bound_to_the_same_fortis_charge(self):
        """Two simultaneous confirmations can both pass the application-level check, so only the database can guarantee this.

        Capture, void and refund children legitimately share the parent's Fortis id, so the rule must exclude them.
        """
        fortis_id = new_fortis_id()
        first, second = self._new_transaction(), self._new_transaction()
        first._process("fortis", fortis_data(fortis_id, 101))
        self.env.flush_all()
        with mute_logger("odoo.sql_db"), self.assertRaises(IntegrityError), self.env.cr.savepoint():
            second._process("fortis", fortis_data(fortis_id, 101))
            self.env.flush_all()
