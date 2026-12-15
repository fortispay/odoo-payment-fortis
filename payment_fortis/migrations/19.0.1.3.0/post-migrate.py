from odoo import Command, api, SUPERUSER_ID


def migrate(cr, version):
    """Link CAD and Canada to the ACH payment method once.

    The core record is `noupdate`, so `data/payment_method_data.xml` only
    applies on new installations. This replaces the write that ran in
    `_register_hook` on every registry load.
    """
    env = api.Environment(cr, SUPERUSER_ID, {})
    ach_method = env.ref("payment.payment_method_ach_direct_debit", raise_if_not_found=False)
    cad = env.ref("base.CAD", raise_if_not_found=False)
    canada = env.ref("base.ca", raise_if_not_found=False)
    if not ach_method:
        return
    values = {}
    if cad and cad not in ach_method.supported_currency_ids:
        values["supported_currency_ids"] = [Command.link(cad.id)]
    if canada and canada not in ach_method.supported_country_ids:
        values["supported_country_ids"] = [Command.link(canada.id)]
    if values:
        ach_method.write(values)
