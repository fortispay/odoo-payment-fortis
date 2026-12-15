from odoo import fields, models


class ResPartner(models.Model):
    _inherit = "res.partner"

    fortis_contact_id = fields.Char(
        string="Fortis Contact ID", copy=False, index=True
    )
    # Not in the default prefetch: core code must not read these columns
    # before the module upgrade creates them.
    fortis_contact_location_id = fields.Char(
        string="Fortis Contact Location", copy=False, prefetch="fortis"
    )
    fortis_contact_hash = fields.Char(
        help="Hash of the contact data last sent to Fortis.", copy=False, prefetch="fortis"
    )
