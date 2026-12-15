from odoo import api, SUPERUSER_ID


def migrate(cr, version):
    """Create the inbound `fortis` payment method missing on 19.0.1.3.0 installations.

    On a new 19.0.1.3.0 database the outbound method of the XML data was found
    by code, so no inbound method was created and the provider journal line used
    the outbound method: card and ACH payments could not be posted.
    """
    env = api.Environment(cr, SUPERUSER_ID, {})
    Provider = env["payment.provider"]
    Provider._setup_payment_method("fortis")
    for provider in Provider.search([("code", "=", "fortis")]):
        provider._ensure_payment_method_line()
