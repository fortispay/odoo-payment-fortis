from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class ProductTemplate(models.Model):
    _inherit = "product.template"

    # Not in the default prefetch: core code must not read these columns
    # before the module upgrade creates them.
    fortis_commodity_code = fields.Char(
        string="Commodity Code",
        size=12,
        prefetch="fortis",
        help="An international description code of the individual good or service being supplied (1-12 characters).",
    )
    fortis_unit_code = fields.Char(
        string="Unit Code",
        size=3,
        prefetch="fortis",
        help="Units of measurement as used in international trade (3 characters, e.g. EA, KGM, LTR).",
    )

    @api.constrains("fortis_commodity_code")
    def _check_fortis_commodity_code(self):
        for product in self:
            if product.fortis_commodity_code:
                code = product.fortis_commodity_code.strip()
                if not (1 <= len(code) <= 12):
                    raise ValidationError(
                        _("Commodity Code must be between 1 and 12 characters.")
                    )

    @api.constrains("fortis_unit_code")
    def _check_fortis_unit_code(self):
        for product in self:
            if product.fortis_unit_code:
                code = product.fortis_unit_code.strip()
                if not (2 <= len(code) <= 3):
                    raise ValidationError(
                        _("Unit Code must be 2 or 3 characters long (e.g. EA, KGM).")
                    )
