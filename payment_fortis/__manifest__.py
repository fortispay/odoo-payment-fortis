# noinspection PyStatementEffect
{
    "name": "Fortis Payments for Odoo",
    "version": "19.0.1.4.4",
    "category": "Accounting/Payment Providers",
    "summary": "Fortis Integration using Elements, Credit Card and ACH",
    "author": "Fortis Payment Systems",
    "website": "https://fortispay.com/",
    "images": ["static/description/banner.jpg"],
    "maintainer": "Fortis Payment Systems",
    "support": "sales@fortispay.com",
    "depends": [
        "payment",
        "account",
        "account_payment",
        "product",
        "sale",
        "website_sale",
    ],
    "data": [
        "security/ir.model.access.csv",
        "views/payment_fortis_templates.xml",
        "views/payment_provider_views.xml",
        "views/payment_token_views.xml",
        "views/res_partner_views.xml",
        "views/product_template_views.xml",
        "data/account_payment_method_data.xml",
        "data/payment_method_data.xml",
        "data/payment_provider_data.xml",
        "data/ir_cron.xml",
    ],
    "assets": {
        "web.assets_frontend": [
            "payment_fortis/static/src/scss/payment_fortis.scss",
            "payment_fortis/static/src/interactions/payment_form.js",
        ],
        "web.assets_unit_tests_setup": [
            "payment_fortis/static/src/interactions/payment_form.js",
        ],
        "web.assets_unit_tests": [
            "payment_fortis/static/tests/**/*.test.js",
        ],
    },
    "installable": True,
    "application": False,
    "post_init_hook": "post_init_hook",
    "uninstall_hook": "uninstall_hook",
    "license": "OPL-1",
}
