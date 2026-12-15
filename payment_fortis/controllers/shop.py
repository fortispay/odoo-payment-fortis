from odoo.exceptions import AccessError, MissingError
from odoo.http import request, route
from odoo.addons.website_sale.controllers.main import WebsiteSale


class FortisWebsiteSale(WebsiteSale):
    @route("/shop/payment/validate", type="http", auth="public", website=True, sitemap=False)
    def shop_payment_validate(self, sale_order_id=None, **post):
        """Keep a guest's draft cart when Fortis declines the payment.

        The standard finish route clears the cart session before showing
        the decline message. A logged-in customer gets the draft order
        back as an abandoned cart. A guest does not, so this route shows
        the same message and leaves the guest cart in the session.
        Successful payments still use the standard finish route.
        """
        order_sudo = self._fortis_declined_guest_order(
            sale_order_id, access_token=post.get("access_token")
        )
        if order_sudo:
            request.session["sale_order_id"] = order_sudo.id
            request.session["website_sale_cart_quantity"] = order_sudo.cart_quantity
            return request.redirect("/shop/confirmation")
        return super().shop_payment_validate(sale_order_id=sale_order_id, **post)

    def _fortis_guest_order_from_id(self, sale_order_id, access_token=None):
        """Return the order only when it is the session's last order or the token grants access."""
        Order = request.env["sale.order"]
        try:
            sale_order_id = int(sale_order_id)
        except (TypeError, ValueError):
            return Order
        if sale_order_id == request.session.get("sale_last_order_id"):
            return Order.sudo().browse(sale_order_id).exists()
        if access_token:
            try:
                return self._document_check_access("sale.order", sale_order_id, access_token)
            except (AccessError, MissingError):
                return Order
        return Order

    def _fortis_declined_guest_order(self, sale_order_id, access_token=None):
        if not request.env.user._is_public():
            return request.env["sale.order"]
        if sale_order_id is None:
            order_sudo = request.cart
            if not order_sudo and request.session.get("sale_last_order_id"):
                order_sudo = request.env["sale.order"].sudo().browse(
                    request.session["sale_last_order_id"]
                ).exists()
        else:
            order_sudo = self._fortis_guest_order_from_id(sale_order_id, access_token)
        if not order_sudo or order_sudo.state != "draft":
            return request.env["sale.order"]
        tx_sudo = order_sudo.get_portal_last_transaction()
        if (
            tx_sudo
            and tx_sudo.provider_code == "fortis"
            and tx_sudo.state in ("error", "cancel")
        ):
            return order_sudo
        return request.env["sale.order"]
