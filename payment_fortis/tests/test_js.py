import odoo.tests
import odoo.addons.web.tests.test_js as web_js


@odoo.tests.tagged("post_install", "-at_install")
class TestPaymentFormJs(odoo.tests.HttpCase):
    """Runs the Hoot unit tests of the Fortis payment form (static/tests) in headless Chrome."""

    @odoo.tests.no_retry
    def test_payment_form_unit_tests(self):
        suite = web_js.HOOTCommon._generate_hash(None, "@payment_fortis")
        self.browser_js(
            f"/web/tests?headless&loglevel=2&preset=desktop&timeout=15000&id={suite}", "", "",
            login="admin", timeout=600,
            success_signal="[HOOT] Test suite succeeded", error_checker=web_js.unit_test_error_checker,
        )
