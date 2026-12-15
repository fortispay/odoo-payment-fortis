from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class AccountTax(models.Model):
    _inherit = "account.tax"

    # Not in the default prefetch: core code must not read these columns
    # before the module upgrade creates them.
    fortis_tax_type_id = fields.Char(
        string="Fortis Tax Type",
        size=2,
        prefetch="fortis",
        help="Mastercard Level 3 tax type identifier (2 digits, for example 01 "
        "for state sales tax). Leave empty to send the generic sales tax type.",
    )
    fortis_tax_type_applied = fields.Char(
        string="Fortis Tax Type Applied",
        size=4,
        prefetch="fortis",
        help="Mastercard Level 3 tax type applied (4 digits).",
    )

    @api.constrains("fortis_tax_type_id", "fortis_tax_type_applied")
    def _check_fortis_tax_type(self):
        for tax in self:
            if tax.fortis_tax_type_id and not tax.fortis_tax_type_id.isdigit():
                raise ValidationError(_("The Fortis tax type must contain digits only."))
            if tax.fortis_tax_type_applied and not tax.fortis_tax_type_applied.isdigit():
                raise ValidationError(_("The Fortis tax type applied must contain digits only."))
