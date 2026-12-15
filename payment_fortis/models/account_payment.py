from odoo import api, models


class AccountPayment(models.Model):
    _inherit = "account.payment"

    @api.depends("payment_method_line_id")
    def _compute_use_electronic_payment_method(self):
        res = super()._compute_use_electronic_payment_method()
        for payment in self:
            if (
                payment.use_electronic_payment_method
                and payment.payment_method_code == "fortis"
                and payment.payment_type == "outbound"
            ):
                payment.use_electronic_payment_method = False
        return res
