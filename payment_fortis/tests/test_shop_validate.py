from odoo.tests import tagged
from odoo.tools import mute_logger

from .common import FortisHttpCommon


@tagged("post_install", "-at_install")
class TestShopValidate(FortisHttpCommon):
    """/shop/payment/validate shows the result of a payment, and a declined cart only to its owner."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.order = cls._create_sale_order(cls._create_us_partner("Alice Guest"))

    def setUp(self):
        super().setUp()
        declined = self._create_transaction("direct", reference="declined-order", sale_order_ids=[(6, 0, self.order.ids)])
        declined._set_error("declined")

    def _validate(self, query="", **session):
        return self.url_open("/shop/payment/validate" + query, allow_redirects=False)

    def test_a_visitor_cannot_open_another_visitors_declined_cart_by_order_id(self):
        self.authenticate(None, None)  # not the owner: no cart, no last order in this session
        with mute_logger("odoo.http"):
            response = self._validate(f"?sale_order_id={self.order.id}")
        self.assertNotIn("/shop/confirmation", response.headers.get("Location", ""))
        self.assertNotIn(self.order.partner_id.name, response.text)

    def test_the_owner_keeps_the_declined_cart_and_can_retry(self):
        self._authenticate(None, None, sale_last_order_id=self.order.id)
        response = self._validate()
        self.assertIn("/shop/confirmation", response.headers["Location"])
        self.assertIn("Test widget", self.url_open("/shop/cart").text)

    def test_a_valid_order_access_token_restores_the_declined_cart_and_a_wrong_one_does_not(self):
        self.authenticate(None, None)
        valid = self._validate(f"?sale_order_id={self.order.id}&access_token={self.order._portal_ensure_token()}")
        self.assertIn("/shop/confirmation", valid.headers["Location"])
        self.authenticate(None, None)
        with mute_logger("odoo.http"):
            wrong = self._validate(f"?sale_order_id={self.order.id}&access_token=wrong")
        self.assertNotIn("/shop/confirmation", wrong.headers.get("Location", ""))

    def test_a_paid_order_lands_on_the_confirmation_page(self):
        order = self._create_sale_order(self._create_us_partner("Bob Guest"))
        tx = self._create_transaction("direct", reference="paid-order", sale_order_ids=[(6, 0, order.ids)])
        tx._set_done()
        self._authenticate(None, None, sale_last_order_id=order.id, sale_order_id=order.id)
        self.assertIn("/shop/confirmation", self._validate().headers["Location"])
