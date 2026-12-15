import logging

from odoo import _, api, models
from odoo.exceptions import ValidationError

_logger = logging.getLogger(__name__)


class AccountPaymentRegister(models.TransientModel):
    _inherit = "account.payment.register"

    @api.depends("payment_method_line_id")
    def _compute_use_electronic_payment_method(self):
        res = super()._compute_use_electronic_payment_method()
        for wizard in self:
            if (
                wizard.use_electronic_payment_method
                and wizard.payment_method_code == "fortis"
                and wizard.payment_type == "outbound"
            ):
                wizard.use_electronic_payment_method = False
        return res

    def _reconcile_payments(self, to_process, edit_mode=False):
        res = super()._reconcile_payments(to_process, edit_mode=edit_mode)
        for vals in to_process:
            payment = vals["payment"]
            self._fortis_try_refund(payment, vals.get("to_reconcile"))
        return res

    @api.model
    def _fortis_allocate_refund(self, source_txs, refund_amount):
        """Split `refund_amount` over `source_txs`, capped at what each can still refund.

        :return: A list of `(source_tx, amount)`.
        :raise ValidationError: When the transactions cannot cover the amount.
        """
        allocations = []
        remaining = refund_amount
        for tx in source_txs:
            if tx.currency_id.compare_amounts(remaining, 0) <= 0:
                break
            part = min(tx._fortis_refundable_amount(), remaining)
            if tx.currency_id.compare_amounts(part, 0) > 0:
                allocations.append((tx, part))
                remaining = tx.currency_id.round(remaining - part)
        currency = source_txs[:1].currency_id
        if currency and currency.compare_amounts(remaining, 0) > 0:
            raise ValidationError(_(
                "The refund exceeds the amount that can still be refunded on the "
                "Fortis payments of the reversed invoices (%(missing)s missing).",
                missing=remaining,
            ))
        return allocations

    def _fortis_try_refund(self, payment, to_reconcile):
        if payment.payment_method_code != "fortis":
            return
        credit_notes = self.env["account.move"]
        if to_reconcile:
            credit_notes = to_reconcile.move_id.filtered(
                lambda m: m.move_type == "out_refund"
            )
        if not credit_notes:
            credit_notes = payment.reconciled_invoice_ids.filtered(
                lambda m: m.move_type == "out_refund"
            )
        if not credit_notes:
            return
        reversed_invoices = credit_notes.mapped("reversed_entry_id")
        if not reversed_invoices:
            return
        source_txs = self.env["payment.transaction"].sudo().search([
            ("provider_code", "=", "fortis"),
            ("state", "=", "done"),
            ("operation", "!=", "refund"),
            ("invoice_ids", "in", reversed_invoices.ids),
        ], order="id")
        if not source_txs:
            return

        allocations = self._fortis_allocate_refund(source_txs, abs(payment.amount))
        declined = _(
            "Fortis declined the refund. The credit note was not paid; please try "
            "again or contact support."
        )
        refund_txs = self.env["payment.transaction"]
        for source_tx, amount in allocations:
            # Refunds already sent to Fortis cannot be rolled back: once one
            # succeeded, a later failure is reported instead of raised.
            try:
                with self.env.cr.savepoint():
                    refund_tx = source_tx.with_context(
                        fortis_skip_post_process=True
                    )._refund(amount_to_refund=amount)
                    refund_tx.write({"payment_id": payment.id, "is_post_processed": True})
                    if refund_tx.state == "error":
                        _logger.warning(
                            "Fortis refund %s failed: %s",
                            refund_tx.reference, refund_tx.state_message,
                        )
                        raise ValidationError(declined)
            except ValidationError:
                if not refund_txs:
                    raise ValidationError(declined) from None
                source_tx._fortis_alert(_(
                    "Fortis did not refund %(amount)s of transaction %(ref)s for "
                    "payment %(payment)s; the other refunds of this credit note were "
                    "sent. Please refund the rest manually.",
                    amount=amount, ref=source_tx.reference, payment=payment.name,
                ))
                continue
            refund_txs |= refund_tx
        if refund_txs:
            payment.write({"payment_transaction_id": refund_txs[:1].id})
