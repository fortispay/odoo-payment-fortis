from odoo import fields, models


class PaymentToken(models.Model):
    _inherit = "payment.token"

    # Not in the default prefetch: core code must not read this column
    # before the module upgrade creates it.
    fortis_is_moto = fields.Boolean(
        string="Fortis MOTO",
        help="Keyed in by staff. Charged with the MOTO product ID and never offered to customers.",
        copy=False,
        readonly=True,
        prefetch="fortis",
    )

    def _get_available_tokens(self, providers_ids, partner_id, is_validation=False, **kwargs):
        """Online payment pages never offer a payment method that staff keyed in.

        Always filter after `super()`, including when another module (e.g.
        `sale_subscription`) short-circuits with its own search — provided this
        module is outer in the MRO. The payment form QWeb inherit and the portal
        AccessError are the remaining defenses when it is not.
        """
        tokens = super()._get_available_tokens(
            providers_ids, partner_id, is_validation=is_validation, **kwargs
        )
        return tokens.filtered(lambda token: not token.fortis_is_moto)
