from odoo.tests import BaseCase, tagged

from odoo.addons.payment_fortis import utils
from odoo.addons.payment_fortis.lib.fortis_pay_common import client
from odoo.addons.payment_fortis.lib.fortis_pay_common.client import ApiResponse, RetryHandler


@tagged("post_install", "-at_install")
class TestHttpClient(BaseCase):
    """The Fortis HTTP client: safe retries, connection reuse, validated ids and amounts."""

    def test_only_get_requests_are_retried(self):
        attempts = {}
        handler = RetryHandler(max_attempts=3, base_delay_ms=0)
        for method in ("POST", "PUT", "PATCH", "DELETE", "GET"):
            attempts[method] = 0

            def unavailable(method=method):
                attempts[method] += 1
                return ApiResponse.error_response(503, "unavailable")

            handler.execute(method, unavailable)
        self.assertEqual(attempts, {"POST": 1, "PUT": 1, "PATCH": 1, "DELETE": 1, "GET": 3})

    def test_one_keep_alive_session_is_reused_within_a_thread(self):
        self.assertIs(client.get_session(), client.get_session())

    def test_the_timeout_is_a_connect_and_read_pair_below_the_worker_limit(self):
        self.assertIsInstance(client.TIMEOUT, tuple)
        self.assertLessEqual(sum(client.TIMEOUT), 60)

    def test_ids_are_validated_and_quoted_before_they_reach_an_api_path(self):
        self.assertIsNone(utils.validate_fortis_id("../contacts"))
        self.assertEqual(utils.quote_path_id("../contacts"), "..%2Fcontacts")

    def test_amounts_must_be_whole_cents(self):
        self.assertEqual([utils.parse_amount(v) for v in (1000, "1000", 1000.0)], [10.0, 10.0, 10.0])
        self.assertIsNone(utils.parse_amount(10.5))
        self.assertIsNone(utils.parse_amount("10.50"))
