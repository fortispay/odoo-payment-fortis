import time
import uuid
from unittest.mock import patch

from odoo.http import root
from odoo.addons.payment.tests.common import PaymentCommon
from odoo.addons.payment.tests.http_common import PaymentHttpCommon

CLIENT_MODULE = "odoo.addons.payment_fortis.lib.fortis_pay_common.client"

LOCATION_ID = "11ef0000aaaabbbbccccdddd"
CC_PRODUCT_ID = "11ef1111aaaabbbbccccdddd"
ACH_PRODUCT_ID = "11ef2222aaaabbbbccccdddd"
MOTO_CC_PRODUCT_ID = "11ef3333aaaabbbbccccdddd"
MOTO_ACH_PRODUCT_ID = "11ef4444aaaabbbbccccdddd"


def new_fortis_id():
    return uuid.uuid4().hex[:24]


class FakeResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("no JSON body")
        return self._body


class FakeFortis:
    """Stands in for the Fortis API: answers like Fortis documents and records every call."""

    def __init__(self):
        self.calls = []
        self.charges = {}          # fortis id -> fields that override the default charge
        self.tokens = {}           # fortis token id -> fields that override the default token
        self.failing = []          # "METHOD /path" fragments that answer HTTP 400
        self.unauthorized = []     # "METHOD /path" fragments that answer HTTP 401 (credentials rejected)
        self.restricted_currency = None  # a terminal that only takes this currency answers with it
        self.missing_webhooks = set()  # postback ids that no longer exist in Fortis (HTTP 404)
        self.contacts = []         # answer of GET /v1/contacts
        self.voided = set()
        self.refund_status = None  # default: 111 for cards, 131 for ACH
        self.sale_status = None
        self.session = self

    # --- the part of requests.Session the module's HTTP client uses
    def get(self, url, params=None, headers=None, timeout=None):
        return self._handle("GET", url, params, None, headers)

    def request(self, method, url, json=None, headers=None, timeout=None):
        return self._handle(method, url, None, json, headers)

    # --- helpers for tests
    def charge(self, amount_minor=5000, fortis_id=None, **fields):
        """Register a charge that Fortis will return for GET /v1/transactions/<id>."""
        fortis_id = fortis_id or new_fortis_id()
        self.charges[fortis_id] = dict(fields, transaction_amount=amount_minor)
        return fortis_id

    def calls_to(self, method=None, path=None):
        return [
            c for c in self.calls
            if (method is None or c["method"] == method) and (path is None or path in c["path"])
        ]

    # --- the fake gateway
    def _handle(self, method, url, params, body, headers=None):
        path = url.split("?")[0].split("fortis.tech", 1)[-1]
        self.calls.append({"method": method, "url": url, "path": path, "params": params, "body": body, "headers": headers})
        for fragment in self.failing:
            if fragment in f"{method} {path}":
                return FakeResponse(400, {"title": "Forced failure", "detail": "forced", "meta": {"errors": {"x": ["forced"]}}})
        for fragment in self.unauthorized:
            if fragment in f"{method} {path}":
                return FakeResponse(401, {"title": "Unauthorized"})
        parts = path.strip("/").split("/")
        now = int(time.time())
        ok = lambda data: FakeResponse(200, {"data": data})  # noqa: E731
        if parts[:2] == ["v1", "transactions"]:
            if method == "GET" and len(parts) == 3:
                charge_id = parts[2]
                data = {
                    "id": charge_id, "status_code": 101, "transaction_amount": 5000, "currency_code": "USD",
                    "location_id": LOCATION_ID, "product_transaction_id": CC_PRODUCT_ID, "created_ts": now,
                    "account_type": "visa", "is_voided": False,
                }
                data.update(self.charges.get(charge_id, {}))
                if charge_id in self.voided:
                    data.update(status_code=201, is_voided=True)
                return ok(data)
            if method == "PATCH" and len(parts) == 3:
                return ok({"id": parts[2]})
            if method == "PUT" and parts[-1] == "void":
                self.voided.add(parts[2])
                return ok({"id": parts[2], "status_code": 201, "is_voided": True})
            if method == "PATCH" and parts[-1] == "auth-complete":
                return ok({"id": parts[2], "status_code": 101, "currency_code": "USD",
                           "transaction_amount": (body or {}).get("transaction_amount")})
            if method == "POST" and "refund" in parts:
                ach = "ach" in parts
                return ok({"id": new_fortis_id(), "status_code": self.refund_status or (131 if ach else 111),
                           "transaction_amount": (body or {}).get("transaction_amount"), "currency_code": "USD"})
            if method == "POST" and "level3" in parts:
                return ok({})
            if method == "POST":
                ach, auth = "ach" in parts, "auth-only" in parts
                return ok({"id": new_fortis_id(), "status_code": self.sale_status or (131 if ach else (102 if auth else 101)),
                           "transaction_amount": (body or {}).get("transaction_amount"), "currency_code": "USD",
                           "account_type": "visa", "location_id": LOCATION_ID, "product_transaction_id": CC_PRODUCT_ID})
        if parts[:2] == ["v1", "tokens"]:
            if method == "GET" and len(parts) == 3:
                data = {"id": parts[2], "location_id": LOCATION_ID, "contact_id": None, "created_ts": now,
                        "last_four": "1111", "account_number_masked": "************1111"}
                data.update(self.tokens.get(parts[2], {}))
                return ok(data)
            if method == "POST":
                return ok({"id": new_fortis_id(), "last_four": "1111"})
        if parts[:2] == ["v1", "contacts"]:
            if method == "GET" and len(parts) == 2:
                return FakeResponse(200, {"list": self.contacts})
            if method == "GET":
                return ok({"id": parts[2], "location_id": LOCATION_ID})
            if method == "POST":
                return ok({"id": new_fortis_id()})
            if method == "PATCH":
                return ok({"id": parts[2]})
        if parts[:3] == ["v1", "elements", "transaction"]:
            return ok({"client_token": "client-token-" + new_fortis_id(), "currency_code": self.restricted_currency or (body or {}).get("currency_code") or "USD"})
        if parts[:2] == ["v1", "webhooks"]:
            if method != "POST" and parts[2] in self.missing_webhooks:
                return FakeResponse(404, {"title": "Not Found"})
            return ok({"id": new_fortis_id() if method == "POST" else parts[2]})
        return ok({})


class FortisCommon(PaymentCommon):
    """A Fortis provider in test mode, a US customer, and a fake Fortis gateway."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.currency = cls.currency_usd
        cls.amount = 50.0
        cls.provider = cls._prepare_provider("fortis")
        cls.provider.with_context(fortis_skip_webhook_sync=True).write({
            # Newer Odoo refuses a payment on an unpublished provider unless an employee pays.
            "is_published": True,
            "fortis_enable_moto_ecommerce": False,
            "fortis_sandbox_user_id": "user",
            "fortis_sandbox_user_api_key": "key",
            "fortis_sandbox_location_id": LOCATION_ID,
            "fortis_sandbox_cc_product_transaction_id": CC_PRODUCT_ID,
            "fortis_sandbox_ach_product_transaction_id": ACH_PRODUCT_ID,
            "fortis_sandbox_moto_cc_product_transaction_id": MOTO_CC_PRODUCT_ID,
            "fortis_sandbox_moto_ach_product_transaction_id": MOTO_ACH_PRODUCT_ID,
        })
        cls.card = cls.env.ref("payment.payment_method_card")
        cls.ach = cls.env.ref("payment.payment_method_ach_direct_debit")
        (cls.card + cls.ach).write({"active": True})
        cls.payment_method = cls.card
        cls.payment_method_id = cls.card.id
        cls.payment_method_code = "card"
        cls.partner = cls._create_us_partner("Alice Buyer")

    @classmethod
    def _create_us_partner(cls, name, **values):
        us = cls.env.ref("base.us")
        state = cls.env["res.country.state"].search([("country_id", "=", us.id), ("code", "=", "CA")], limit=1)
        return cls.env["res.partner"].create(dict({
            "name": name, "email": f"{uuid.uuid4().hex[:8]}@example.com", "street": "1 Main St", "city": "Springfield",
            "zip": "62704", "country_id": us.id, "state_id": state.id, "phone": "4155550123",
        }, **values))

    def setUp(self):
        super().setUp()
        self.fortis = FakeFortis()
        self.startPatcher(patch(f"{CLIENT_MODULE}.get_session", return_value=self.fortis))

    @classmethod
    def _create_sale_order(cls, partner=None, price=50.0, **values):
        """A website quotation without tax that is confirmed once it is fully paid."""
        product = cls.env["product.product"].create({
            "name": "Test widget", "type": "consu", "list_price": price, "sale_ok": True,
            "website_published": True, "taxes_id": [(5, 0, 0)],
        })
        return cls.env["sale.order"].create(dict({
            "partner_id": (partner or cls.partner).id,
            "website_id": cls.env["website"].search([], limit=1).id,
            "require_signature": False, "require_payment": True, "prepayment_percent": 1.0,
            "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 1})],
        }, **values))

    @classmethod
    def _create_invoice(cls, partner, price=50.0):
        invoice = cls.env["account.move"].create({
            "move_type": "out_invoice", "partner_id": partner.id,
            "invoice_line_ids": [(0, 0, {"name": "Service", "quantity": 1, "price_unit": price})],
        })
        invoice.action_post()
        return invoice

    def _new_transaction(self, flow="direct", **values):
        """Create a Fortis transaction with a unique reference."""
        values.setdefault("reference", f"test-{uuid.uuid4().hex[:10]}")
        return self._create_transaction(flow, **values)


class FortisHttpCommon(FortisCommon, PaymentHttpCommon):
    """Adds helpers to drive the Fortis controllers as a visitor would."""

    def _authenticate(self, user=None, password=None, **session_values):
        """Log in and optionally put cart / last-order keys in the session."""
        session = self.authenticate(user, password)
        if session_values:
            session.update(session_values)
            root.session_store.save(session)
        return session

    def _webhook_url(self, token=None, provider=None):
        provider = provider or self.provider
        return f"/payment/fortis/webhook/{provider.id}/{token or provider.fortis_webhook_url_token}"

    def _post_webhook(self, body, token=None, provider=None, headers=None):
        return self.url_open(self._webhook_url(token, provider), json=body, headers=headers)

    def _start_payment(self, **values):
        """Create a transaction through the public payment route, so the current visitor monitors it."""
        route_values = self._prepare_transaction_values(self.payment_method_id, None, "direct")
        route_values["tokenization_requested"] = False
        route_values.update(values)
        route_values["access_token"] = self._generate_test_access_token(
            route_values["partner_id"], route_values["amount"], route_values["currency_id"]
        )
        return self._portal_transaction(**route_values)["reference"]

    def _confirm(self, reference, fortis_id=None, token_id=None):
        return self.make_jsonrpc_request("/payment/fortis/confirm", {
            "reference": reference, "fortis_transaction_id": fortis_id, "fortis_token_id": token_id,
        })

    def _intention_params(self, amount_minor=None, partner=None, sale_order=None, invoice=None):
        """Parameters the payment form passes to the intention route, signed as the server signs them."""
        partner = partner or self.partner
        amount_minor = 5000 if amount_minor is None else amount_minor
        values = {
            "payment_method_id": self.payment_method_id, "partner_id": partner.id, "amount_minor": amount_minor,
            "currency_id": self.currency.id, "sale_order_id": sale_order.id if sale_order else 0,
            "invoice_id": invoice.id if invoice else 0, "is_validation": False,
        }
        return dict(values, provider_id=self.provider.id, signature=self.provider._fortis_intention_signature(**values))
