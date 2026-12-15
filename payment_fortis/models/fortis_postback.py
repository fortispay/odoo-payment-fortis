from odoo import fields, models


class FortisPostback(models.Model):
    _name = "fortis.postback"
    _description = "Fortis Transaction Postback"
    _order = "provider_id, environment, product_transaction_id"

    provider_id = fields.Many2one(
        comodel_name="payment.provider",
        required=True,
        ondelete="cascade",
        index=True,
    )
    environment = fields.Selection(
        selection=[("sandbox", "Sandbox"), ("production", "Production")],
        required=True,
    )
    product_transaction_id = fields.Char(required=True)
    webhook_id = fields.Char(string="Fortis Webhook ID", required=True)
    url = fields.Char(string="URL")
    auth_fingerprint = fields.Char(
        help="Hash of the Basic auth credentials last sent to Fortis."
    )
