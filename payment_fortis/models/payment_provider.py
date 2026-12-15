import base64
import hashlib
import hmac
import json
import logging
import secrets

from odoo import SUPERUSER_ID, _, api, fields, models
from odoo.exceptions import ValidationError
from odoo.tools import consteq
from odoo.tools.misc import hmac as hmac_tool

from odoo.addons.payment import utils as payment_utils

from .. import const, utils
from ..lib.fortis_pay_common import (
    ConfigProviderInterface,
    FortisError,
    FortisHttpClient,
    RetryHandler,
)

_logger = logging.getLogger(__name__)

SANDBOX = "sandbox"
PRODUCTION = "production"

# Credential, location and product-transaction-ID fields, per environment.
CREDENTIAL_SUFFIXES = (
    "user_id",
    "user_api_key",
    "location_id",
    "cc_product_transaction_id",
    "ach_product_transaction_id",
    "moto_cc_product_transaction_id",
    "moto_ach_product_transaction_id",
)
# Fields holding a Fortis ID; validated against the SDK ID pattern.
ID_FIELDS = tuple(
    f"fortis_{env}{suffix}"
    for env in ("", "sandbox_")
    for suffix in CREDENTIAL_SUFFIXES
    if suffix not in ("user_id", "user_api_key")
)


class OdooFortisConfigProvider(ConfigProviderInterface):

    def __init__(self, provider, environment=None):
        self.provider = provider
        self.environment = environment or provider._fortis_environment()

    def _value(self, field_suffix):
        prefix = "fortis_sandbox_" if self.environment == SANDBOX else "fortis_"
        return self.provider[prefix + field_suffix] or ""

    def get_user_id(self) -> str:
        return self._value("user_id")

    def get_user_api_key(self) -> str:
        return self._value("user_api_key")

    def get_developer_id(self) -> str:
        return const.DEVELOPER_ID_SANDBOX if self.environment == SANDBOX else const.DEVELOPER_ID_PRODUCTION

    def get_api_url(self) -> str:
        return (
            const.API_URL_SANDBOX
            if self.environment == SANDBOX
            else const.API_URL_PRODUCTION
        )

    def get(self, key: str, default=None):
        if key == "enable_logging":
            return self.provider._fortis_is_logging_active()
        return default


class PaymentProvider(models.Model):
    _inherit = "payment.provider"

    code = fields.Selection(
        selection_add=[("fortis", "Fortis")],
        ondelete={"fortis": "set default"},
    )
    fortis_enable_moto_ecommerce = fields.Boolean(
        string="Enable MOTO support for merchant-initiated orders",
        help="Payments keyed in by staff, and charges on a payment method that "
        "staff keyed in, use the MOTO product IDs. Staff mark a payment as MOTO "
        "with a checkbox on the payment page. Website and portal payments, and "
        "payment methods saved by customers, always use the e-commerce product IDs.",
        default=False,
        groups="base.group_system",
    )
    fortis_user_id = fields.Char(
        string="User ID", copy=False, groups="base.group_system"
    )
    fortis_user_api_key = fields.Char(
        string="User API Key", copy=False, groups="base.group_system"
    )
    fortis_location_id = fields.Char(
        string="Location ID", copy=False, groups="base.group_system"
    )
    fortis_cc_product_transaction_id = fields.Char(
        string="Product ID (CC)", copy=False, groups="base.group_system"
    )
    fortis_ach_product_transaction_id = fields.Char(
        string="Product ID (ACH)", copy=False, groups="base.group_system"
    )
    fortis_moto_cc_product_transaction_id = fields.Char(
        string="MOTO Product ID (CC)", copy=False, groups="base.group_system"
    )
    fortis_moto_ach_product_transaction_id = fields.Char(
        string="MOTO Product ID (ACH)", copy=False, groups="base.group_system"
    )

    fortis_sandbox_user_id = fields.Char(
        string="Sandbox User ID", copy=False, groups="base.group_system"
    )
    fortis_sandbox_user_api_key = fields.Char(
        string="Sandbox User API Key", copy=False, groups="base.group_system"
    )
    fortis_sandbox_location_id = fields.Char(
        string="Sandbox Location ID", copy=False, groups="base.group_system"
    )
    fortis_sandbox_cc_product_transaction_id = fields.Char(
        string="Sandbox Product ID (CC)", copy=False, groups="base.group_system"
    )
    fortis_sandbox_ach_product_transaction_id = fields.Char(
        string="Sandbox Product ID (ACH)", copy=False, groups="base.group_system"
    )
    fortis_sandbox_moto_cc_product_transaction_id = fields.Char(
        string="Sandbox MOTO Product ID (CC)", copy=False, groups="base.group_system"
    )
    fortis_sandbox_moto_ach_product_transaction_id = fields.Char(
        string="Sandbox MOTO Product ID (ACH)", copy=False, groups="base.group_system"
    )
    # The fields with prefetch="fortis" are not in the default prefetch: core
    # code (e.g. the provider colour recomputed when the module is upgraded)
    # must not read these columns before the upgrade creates them.
    fortis_webhook_user = fields.Char(
        string="Webhook Username",
        help="Sent to Fortis as the postback Basic auth username.",
        default=lambda self: f"odoo-{secrets.token_hex(6)}",
        copy=False,
        groups="base.group_system",
        prefetch="fortis",
    )
    fortis_webhook_secret = fields.Char(
        string="Webhook Password",
        help="Sent to Fortis as the postback Basic auth password.",
        default=lambda self: secrets.token_urlsafe(32),
        copy=False,
        groups="base.group_system",
        prefetch="fortis",
    )
    fortis_webhook_url_token = fields.Char(
        string="Webhook URL Token",
        help="Secret part of the postback URL registered with Fortis.",
        default=lambda self: secrets.token_urlsafe(24),
        copy=False,
        groups="base.group_system",
        prefetch="fortis",
    )
    fortis_webhook_require_basic_auth = fields.Boolean(
        string="Require Basic Auth on Webhooks",
        help="Reject postbacks without an Authorization header. Enable once "
        "Fortis confirms that postbacks carry the Basic auth credentials.",
        default=False,
        groups="base.group_system",
        prefetch="fortis",
    )
    fortis_postback_ids = fields.One2many(
        string="Fortis Postbacks",
        comodel_name="fortis.postback",
        inverse_name="provider_id",
        groups="base.group_system",
    )
    fortis_theme = fields.Selection(
        string="Theme",
        selection=[("default", "Default"), ("dark", "Dark")],
        default="default",
        required_if_provider="fortis",
        groups="base.group_system",
    )
    fortis_floating_labels = fields.Boolean(
        string="Floating Labels",
        default=True,
        groups="base.group_system",
    )
    fortis_hide_agreement_checkbox = fields.Boolean(
        string="Hide Agreement Checkbox",
        default=False,
        groups="base.group_system",
    )
    fortis_enable_google_pay = fields.Boolean(
        string="Enable Google Pay",
        default=False,
        groups="base.group_system",
    )
    fortis_enable_logging = fields.Boolean(
        string="Enable Logging",
        help="For Fortis support investigations only. Requests are logged at "
        "DEBUG level with the method, endpoint, status code and Fortis ID; "
        "payloads are never logged.",
        default=False,
        groups="base.group_system",
    )
    fortis_logging_until = fields.Datetime(
        string="Logging Until",
        help="Logging switches itself off after this date. Leave empty to "
        "keep it on until it is switched off manually.",
        groups="base.group_system",
        prefetch="fortis",
    )
    fortis_title = fields.Char(
        string="Title",
        default="Credit Card Payment",
        groups="base.group_system",
    )
    fortis_description = fields.Text(
        string="Description",
        groups="base.group_system",
    )
    fortis_order_button_text = fields.Char(
        string="Order Button Text",
        default="Make Payment",
        groups="base.group_system",
    )
    fortis_enable_level_3 = fields.Boolean(
        string="Enable Level 3",
        default=False,
        groups="base.group_system",
    )
    fortis_level3_commodity_code = fields.Char(
        string="Default Commodity Code",
        help="Level 3 commodity code for products without one (1-12 characters). "
        "Level 3 is not sent for a transaction when a line has no commodity code.",
        size=12,
        default="5046",
        groups="base.group_system",
        prefetch="fortis",
    )
    fortis_color_btn_selected_text = fields.Char(
        string="Color Button Selected Text",
        default="#ffffff",
        groups="base.group_system",
    )
    fortis_color_btn_selected_bg = fields.Char(
        string="Color Button Selected Background",
        default="#4472e8",
        groups="base.group_system",
    )
    fortis_color_btn_action_bg = fields.Char(
        string="Color Button Action Background",
        default="#d5d5d5",
        groups="base.group_system",
    )
    fortis_color_btn_action_text = fields.Char(
        string="Color Button Action Text",
        default="#ffffff",
        groups="base.group_system",
    )
    fortis_color_btn_bg = fields.Char(
        string="Color Button Background",
        default="#d5d5d5",
        groups="base.group_system",
    )
    fortis_color_btn_text = fields.Char(
        string="Color Button Text",
        default="#000000",
        groups="base.group_system",
    )
    fortis_color_field_bg = fields.Char(
        string="Color Field Background",
        default="#ffffff",
        groups="base.group_system",
    )
    fortis_color_field_border = fields.Char(
        string="Color Field Border",
        default="#000000",
        groups="base.group_system",
    )
    fortis_color_text = fields.Char(
        string="Color Text",
        default="#000000",
        groups="base.group_system",
    )
    fortis_color_link = fields.Char(
        string="Color Link",
        default="#d5d5d5",
        groups="base.group_system",
    )
    fortis_font_size = fields.Char(
        string="Font Size",
        default="11px",
        groups="base.group_system",
    )
    fortis_margin_spacing = fields.Char(
        string="Margin Spacing",
        default="0.5rem",
        groups="base.group_system",
    )
    fortis_border_radius = fields.Char(
        string="Border Radius",
        default="0px",
        groups="base.group_system",
    )

    _WEBHOOK_SYNC_FIELDS = (
        "fortis_enable_moto_ecommerce",
        *(f"fortis_{suffix}" for suffix in CREDENTIAL_SUFFIXES),
        *(f"fortis_sandbox_{suffix}" for suffix in CREDENTIAL_SUFFIXES),
        "fortis_webhook_user",
        "fortis_webhook_secret",
        "fortis_webhook_url_token",
        "state",
    )

    @api.constrains(*ID_FIELDS)
    def _check_fortis_ids(self):
        for provider in self.filtered(lambda p: p.code == "fortis"):
            for field_name in ID_FIELDS:
                value = (provider[field_name] or "").strip()
                if value and not utils.is_fortis_id(value):
                    raise ValidationError(_(
                        "%(field)s is not a valid Fortis ID (24 to 36 hexadecimal "
                        "characters or dashes).",
                        field=provider._fields[field_name].string,
                    ))

    @api.constrains("capture_manually")
    def _check_manual_capture_supported_by_payment_methods(self):
        fortis_providers = self.filtered(lambda p: p.code == "fortis")
        other_providers = self - fortis_providers
        if other_providers:
            super(
                PaymentProvider, other_providers
            )._check_manual_capture_supported_by_payment_methods()

        for provider in fortis_providers:
            if provider.capture_manually:
                incompatible_pms = provider.payment_method_ids.filtered(
                    lambda m: (
                        m.active
                        and m.code != "ach_direct_debit"
                        and m.support_manual_capture == "none"
                    )
                )
                if incompatible_pms:
                    raise ValidationError(_(
                        "The following payment methods must be disabled in order "
                        "to enable manual capture: %s",
                        ", ".join(incompatible_pms.mapped("name")),
                    ))

    def _get_supported_currencies(self):
        supported_currencies = super()._get_supported_currencies()
        if self.code == "fortis":
            supported_currencies = supported_currencies.filtered(
                lambda c: c.name in const.SUPPORTED_CURRENCIES
            )
        return supported_currencies

    def _get_default_payment_method_codes(self):
        default_codes = super()._get_default_payment_method_codes()
        if self.code != "fortis":
            return default_codes
        return {"card", "ach_direct_debit"}

    def _compute_feature_support_fields(self):
        res = super()._compute_feature_support_fields()
        self.filtered(lambda p: p.code == "fortis").update(
            {
                "support_manual_capture": "partial",
                "support_refund": "partial",
                "support_tokenization": True,
            }
        )
        return res

    @api.model_create_multi
    def create(self, vals_list):
        providers = super().create(vals_list)
        providers.filtered(
            lambda p: p.code == "fortis" and p.state != "disabled"
        )._fortis_schedule_webhook_sync()
        return providers

    def write(self, vals):
        if vals.get("fortis_enable_logging") is False:
            vals = dict(vals, fortis_logging_until=False)
        res = super().write(vals)
        if any(f in vals for f in self._WEBHOOK_SYNC_FIELDS):
            self.filtered(lambda p: p.code == "fortis")._fortis_schedule_webhook_sync()
        return res

    # === CREDENTIALS === #

    def _fortis_environment(self):
        self.ensure_one()
        return SANDBOX if self.state == "test" else PRODUCTION

    def _fortis_credential(self, suffix):
        """Return the value of `fortis_<suffix>` for the active environment."""
        self.ensure_one()
        prefix = "fortis_sandbox_" if self.state == "test" else "fortis_"
        return self[prefix + suffix] or ""

    def _fortis_user_id(self):
        return self._fortis_credential("user_id")

    def _fortis_user_api_key(self):
        return self._fortis_credential("user_api_key")

    def _fortis_developer_id(self):
        self.ensure_one()
        return const.DEVELOPER_ID_SANDBOX if self.state == "test" else const.DEVELOPER_ID_PRODUCTION

    def _fortis_location_id(self):
        return self._fortis_credential("location_id")

    def _fortis_cc_product_transaction_id(self):
        return self._fortis_credential("cc_product_transaction_id")

    def _fortis_ach_product_transaction_id(self):
        return self._fortis_credential("ach_product_transaction_id")

    def _fortis_moto_cc_product_transaction_id(self):
        return self._fortis_credential("moto_cc_product_transaction_id")

    def _fortis_moto_ach_product_transaction_id(self):
        return self._fortis_credential("moto_ach_product_transaction_id")

    # === LOGGING === #

    def _fortis_is_logging_active(self):
        self.ensure_one()
        if not self.fortis_enable_logging:
            return False
        return not (
            self.fortis_logging_until
            and self.fortis_logging_until < fields.Datetime.now()
        )

    @api.model
    def _cron_fortis_disable_expired_logging(self):
        expired = self.sudo().search([
            ("code", "=", "fortis"),
            ("fortis_enable_logging", "=", True),
            ("fortis_logging_until", "!=", False),
            ("fortis_logging_until", "<", fields.Datetime.now()),
        ])
        if expired:
            expired.with_context(fortis_skip_webhook_sync=True).write(
                {"fortis_enable_logging": False}
            )

    # === API === #

    def _fortis_get_api(self, *, environment=None):
        """Return the Fortis client. GET requests are retried in cron jobs only
        (context key `fortis_retry`)."""
        self.ensure_one()
        config = OdooFortisConfigProvider(self, environment=environment)
        retry_handler = RetryHandler() if self.env.context.get("fortis_retry") else None
        return FortisHttpClient(config, logger=_logger, retry_handler=retry_handler)

    def _fortis_make_request(
        self, endpoint, payload=None, method="POST", log_error=True
    ):
        """Call Fortis and return the decoded body.

        The Fortis error details are logged; the raised error only carries a
        generic message because it can be shown to the customer.

        :raise ValidationError: When the call failed.
        """
        self.ensure_one()
        try:
            return self._fortis_get_api().make_request(
                endpoint, method=method, payload=payload, log_error=log_error
            )
        except FortisError as e:
            _logger.warning(
                "Fortis %s %s failed (HTTP %s): %s %s",
                method, endpoint.split("?")[0], e.status_code, e.message, e.errors or "",
            )
            if not e.status_code:
                raise ValidationError(_("Could not communicate with Fortis.")) from e
            raise ValidationError(_(
                "Fortis could not process the request. Please try again or "
                "contact support."
            )) from e

    def _fortis_fetch_resource(self, resource, resource_id):
        """Fetch a Fortis v1 resource by ID, or return None.

        :param str resource: `transactions` or `tokens`.
        """
        self.ensure_one()
        resource_id = utils.validate_fortis_id(resource_id)
        if not resource_id:
            return None
        try:
            res = self._fortis_make_request(
                f"/v1/{resource}/{utils.quote_path_id(resource_id)}",
                method="GET",
                log_error=False,
            )
        except ValidationError:
            _logger.warning("Could not fetch Fortis %s %s.", resource, resource_id)
            return None
        data = res.get("data") if isinstance(res, dict) else None
        if not isinstance(data, dict) or data.get("id") != resource_id:
            return None
        return data

    def _fortis_fetch_transaction(self, fortis_transaction_id):
        return self._fortis_fetch_resource("transactions", fortis_transaction_id)

    def _fortis_fetch_token(self, fortis_token_id):
        return self._fortis_fetch_resource("tokens", fortis_token_id)

    # === PRODUCTS AND MOTO === #

    def _fortis_is_moto(self, tx=None):
        """MOTO applies to a payment staff marked as keyed in, and to charges on a
        payment method staff keyed in. It never depends on who is logged in."""
        self.ensure_one()
        return bool(
            self.fortis_enable_moto_ecommerce
            and tx
            and (tx.fortis_is_moto or tx.token_id.fortis_is_moto)
        )

    def _fortis_moto_toggle_available(self, user=None):
        """Whether `user` may mark a payment on the payment page as MOTO."""
        self.ensure_one()
        user = user or self.env.user
        return bool(self.fortis_enable_moto_ecommerce and user._is_internal())

    def _fortis_expected_product_id(self, payment_method_code, is_moto):
        """Product ID a charge for this method and channel must use.

        A MOTO ACH charge falls back to the e-commerce ACH product when no MOTO
        ACH product is configured. Shared IDs (same value on both channels) are
        accepted because the expected ID is that shared value.
        """
        self.ensure_one()
        return (self._fortis_get_product_transaction_id(
            payment_method_code, is_moto=is_moto,
        ) or "").strip()

    def _fortis_check_configuration_for_method(
        self, payment_method_code, is_moto=False
    ):
        self.ensure_one()
        missing = []
        required_values = [
            (_("User ID"), self._fortis_user_id()),
            (_("User API Key"), self._fortis_user_api_key()),
            (_("Developer ID"), self._fortis_developer_id()),
            (_("Location ID"), self._fortis_location_id()),
        ]
        is_ach = payment_method_code == "ach_direct_debit"
        if is_ach:
            required_values.append(
                (_("ACH Product Transaction ID"), self._fortis_ach_product_transaction_id())
            )
        elif self.fortis_enable_moto_ecommerce and is_moto:
            required_values.append((
                _("MOTO Credit Card Product Transaction ID"),
                self._fortis_moto_cc_product_transaction_id(),
            ))
        else:
            required_values.append(
                (_("Credit Card Product Transaction ID"), self._fortis_cc_product_transaction_id())
            )
        for label, value in required_values:
            if not value:
                missing.append(label)
        if missing:
            raise ValidationError(
                _(
                    "The Fortis provider is missing required settings: %s",
                    ", ".join(missing),
                )
            )

    def _fortis_get_product_transaction_id(
        self, payment_method_code, is_moto=False
    ):
        is_ach = payment_method_code == "ach_direct_debit"
        if self.fortis_enable_moto_ecommerce and is_moto:
            if is_ach:
                return (
                    self._fortis_moto_ach_product_transaction_id()
                    or self._fortis_ach_product_transaction_id()
                )
            return (
                self._fortis_moto_cc_product_transaction_id()
                or self._fortis_cc_product_transaction_id()
            )
        if is_ach:
            return self._fortis_ach_product_transaction_id()
        return self._fortis_cc_product_transaction_id()

    def _fortis_get_transaction_endpoint(
        self, payment_method_code, operation=None
    ):
        is_ach = payment_method_code == "ach_direct_debit"
        if is_ach:
            return "/v1/transactions/ach/debit/token"
        if self.capture_manually and operation != "validation":
            return "/v1/transactions/cc/auth-only/token"
        return "/v1/transactions/cc/sale/token"

    def _fortis_product_transaction_ids(self):
        """Product transaction ids of the active environment, without duplicates."""
        self.ensure_one()
        product_ids = [
            self._fortis_cc_product_transaction_id(),
            self._fortis_ach_product_transaction_id(),
        ]
        if self.fortis_enable_moto_ecommerce:
            product_ids.extend([
                self._fortis_moto_cc_product_transaction_id(),
                self._fortis_moto_ach_product_transaction_id(),
            ])
        unique_ids = []
        for product_id in product_ids:
            product_id = (product_id or "").strip()
            if product_id and product_id not in unique_ids:
                unique_ids.append(product_id)
        return unique_ids

    @staticmethod
    def _fortis_split_tax(amount, records):
        """Return the tax part of `amount` for orders or invoices, prorated when partial."""
        if not records:
            return 0.0
        total = sum(records.mapped("amount_total"))
        tax = sum(records.mapped("amount_tax"))
        if abs(total - (amount or 0.0)) < 0.01:
            return tax
        if amount and total > 0:
            return round(tax * (amount / total), 2)
        return 0.0

    @staticmethod
    def _fortis_amount_in_range(amount_minor):
        return const.AMOUNT_MIN_MINOR <= amount_minor <= const.AMOUNT_MAX_MINOR

    def _fortis_prepare_transaction_payload(self, tx, account_vault_id=None):
        self.ensure_one()
        is_moto = self._fortis_is_moto(tx=tx)
        self._fortis_check_configuration_for_method(
            tx.payment_method_code, is_moto=is_moto
        )
        amount_minor = payment_utils.to_minor_currency_units(tx.amount, tx.currency_id)
        if not self._fortis_amount_in_range(amount_minor):
            raise ValidationError(_(
                "Fortis only accepts amounts between %(min)s and %(max)s.",
                min=0.01, max=9_999_999.99,
            ))
        total_tax = self._fortis_split_tax(
            tx.amount, tx.sale_order_ids or tx.invoice_ids
        )
        subtotal = round(tx.amount - total_tax, 2)
        reference = tx.reference or "Payment"

        payload = {
            "transaction_amount": amount_minor,
            "product_transaction_id": self._fortis_get_product_transaction_id(
                tx.payment_method_code, is_moto=is_moto
            ),
            "tax": payment_utils.to_minor_currency_units(total_tax, tx.currency_id),
            "subtotal_amount": payment_utils.to_minor_currency_units(
                subtotal, tx.currency_id
            ),
            "description": utils.sanitize(reference, "description"),
            "order_number": utils.sanitize(reference, "order_number"),
        }
        if account_vault_id:
            payload["token_id"] = account_vault_id
            return payload

        payload.update({
            "location_id": self._fortis_location_id(),
            "currency_code": tx.currency_id.name,
        })
        contact_id = self._fortis_get_or_create_contact(tx.partner_id)
        if contact_id:
            payload["contact_id"] = contact_id
        if tx.partner_email:
            payload["notification_email_address"] = tx.partner_email
        return payload

    # === CONTACTS === #

    @staticmethod
    def _fortis_partner_value(partner, field_name):
        return (
            partner[field_name]
            or partner.commercial_partner_id[field_name]
            or partner.parent_id[field_name]
        )

    def _fortis_prepare_billing_address(self, partner):
        """Address fields for the Elements billing section and the contact (no name)."""
        street = self._fortis_partner_value(partner, "street")
        city = self._fortis_partner_value(partner, "city")
        state = self._fortis_partner_value(partner, "state_id")
        zip_code = utils.clean_postal_code(self._fortis_partner_value(partner, "zip"))
        country = self._fortis_partner_value(partner, "country_id")
        address = {}
        if street:
            address["street"] = utils.sanitize(street, "street")
        if city:
            address["city"] = utils.sanitize(city, "city")
        if state and state.code:
            address["state"] = state.code
        if zip_code:
            address["postal_code"] = zip_code
        if country and country.code:
            address["country"] = country.code
        return address

    @staticmethod
    def _fortis_cell_phone(partner, country):
        """Return the 10-digit number of a NANP partner, otherwise None."""
        if not country or country.code not in const.NANP_COUNTRIES:
            return None
        phone = partner.phone or partner.commercial_partner_id.phone or ""
        digits = "".join(c for c in phone if c.isdigit())
        if len(digits) == 11 and digits.startswith("1"):
            digits = digits[1:]
        return digits if len(digits) == 10 else None

    def _fortis_prepare_contact_payload(self, partner):
        name = (
            partner.name
            or partner.parent_id.name
            or partner.commercial_partner_id.name
            or ""
        ).strip()
        words = name.split()
        payload = {"location_id": self._fortis_location_id()}
        if len(words) > 1:
            payload["first_name"] = utils.sanitize(words[0], "first_name")
            payload["last_name"] = utils.sanitize(" ".join(words[1:]), "last_name")
        else:
            payload["last_name"] = utils.sanitize(
                words[0] if words else _("Customer"), "last_name"
            )
        email = (partner.email or partner.commercial_partner_id.email or "").strip()
        if email and len(email) <= const.LIMITS["email"]:
            payload["email"] = email
        cell_phone = self._fortis_cell_phone(
            partner, self._fortis_partner_value(partner, "country_id")
        )
        if cell_phone:
            payload["cell_phone"] = cell_phone
        address = self._fortis_prepare_billing_address(partner)
        if address:
            payload["address"] = address
        return payload

    def _fortis_sync_contact(self, contact_id, payload):
        """PATCH the contact; return True when Fortis accepted the update."""
        if not contact_id:
            return False
        try:
            self._fortis_make_request(
                f"/v1/contacts/{utils.quote_path_id(contact_id)}",
                payload=payload,
                method="PATCH",
            )
        except ValidationError:
            _logger.warning("Fortis contact %s was not updated.", contact_id)
            return False
        return True

    def _fortis_find_contact_by_email(self, email):
        """Return the ID of the contact of this location whose e-mail equals `email`."""
        if not email:
            return None
        location_id = self._fortis_location_id()
        try:
            res = self._fortis_make_request(
                "/v1/contacts",
                payload={
                    "filter_by[0][key]": "email",
                    "filter_by[0][operator]": "=",
                    "filter_by[0][value]": email,
                    "filter_by[1][key]": "location_id",
                    "filter_by[1][operator]": "=",
                    "filter_by[1][value]": location_id,
                },
                method="GET",
                log_error=False,
            )
        except ValidationError:
            _logger.warning("Fortis contact search failed; a new contact is created.")
            return None
        items = []
        if isinstance(res, dict):
            items = res.get("list") or res.get("data") or []
        if not isinstance(items, list):
            return None
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("location_id") != location_id:
                continue
            if (item.get("email") or "").strip().lower() != email.strip().lower():
                continue
            if utils.is_fortis_id(item.get("id")):
                return item["id"]
        return None

    def _fortis_stored_contact_id(self, partner):
        """Return the contact ID stored on `partner` for this location, without calling Fortis."""
        self.ensure_one()
        partner = partner.sudo()
        if (
            partner.fortis_contact_id
            and partner.fortis_contact_location_id == self._fortis_location_id()
        ):
            return partner.fortis_contact_id
        return None

    def _fortis_get_or_create_contact(self, partner):
        """Return the Fortis contact ID of `partner` in this provider's location.

        The contact is only fetched or patched when the partner's data changed
        since the last sync (hash stored on the partner).
        """
        self.ensure_one()
        if isinstance(partner, int):
            partner = self.env["res.partner"].browse(partner)
        partner = partner.sudo().exists() if partner else partner
        if not partner:
            return None

        location_id = self._fortis_location_id()
        payload = self._fortis_prepare_contact_payload(partner)
        payload_hash = utils.payload_hash(payload)
        contact_id = partner.fortis_contact_id

        if contact_id and not partner.fortis_contact_location_id:
            # Contacts created before 19.0.1.2.0 have no stored location.
            try:
                res = self._fortis_make_request(
                    f"/v1/contacts/{utils.quote_path_id(contact_id)}",
                    method="GET",
                    log_error=False,
                )
            except ValidationError:
                res = {}
            contact_data = res.get("data") if isinstance(res, dict) else None
            if isinstance(contact_data, dict) and contact_data.get("location_id") == location_id:
                partner.fortis_contact_location_id = location_id

        if contact_id and partner.fortis_contact_location_id == location_id:
            if not partner.fortis_contact_hash:
                # Contacts saved by older versions take the current data as the
                # reference; Fortis is only updated when the partner changes.
                partner.fortis_contact_hash = payload_hash
            elif partner.fortis_contact_hash != payload_hash and self._fortis_sync_contact(
                contact_id, payload
            ):
                partner.fortis_contact_hash = payload_hash
            return contact_id

        email = payload.get("email")
        contact_id = self._fortis_find_contact_by_email(email)
        if contact_id:
            partner.write({
                "fortis_contact_id": contact_id,
                "fortis_contact_location_id": location_id,
                "fortis_contact_hash": payload_hash,
            })
            return contact_id
        try:
            res = self._fortis_make_request(
                "/v1/contacts", payload=payload, method="POST", log_error=False
            )
        except ValidationError:
            _logger.warning("Fortis contact was not created for partner %s.", partner.id)
            return None
        data = res.get("data") if isinstance(res, dict) else None
        contact_id = data.get("id") if isinstance(data, dict) else None
        if contact_id:
            partner.write({
                "fortis_contact_id": contact_id,
                "fortis_contact_location_id": location_id,
                "fortis_contact_hash": payload_hash,
            })
            return contact_id
        return None

    # === WEBHOOKS === #

    def _fortis_webhook_url(self):
        """Return the public HTTPS listener Fortis should POST transaction updates to.

        Fortis records a 307 when the listener is plain HTTP and the site redirects
        to HTTPS, and it does not deliver the payload. Local hosts are skipped
        because they are not reachable from Fortis.
        """
        self.ensure_one()
        base_url = (self.get_base_url() or "").strip()
        if not base_url or not self.fortis_webhook_url_token:
            return None
        lowered = base_url.lower()
        if "localhost" in lowered or "127.0.0.1" in lowered:
            return None
        if lowered.startswith("http://"):
            base_url = "https://" + base_url[len("http://"):]
        elif not lowered.startswith("https://"):
            base_url = "https://" + base_url
        return (
            f"{base_url.rstrip('/')}/payment/fortis/webhook/"
            f"{self.id}/{self.fortis_webhook_url_token}"
        )

    @staticmethod
    def _fortis_secret_equals(received, expected):
        if not received or not expected:
            return False
        return hmac.compare_digest(
            str(received).encode("utf-8"), str(expected).encode("utf-8")
        )

    def _fortis_check_webhook_auth(self, url_token, authorization_header):
        """Check the URL token and, when present or required, the Basic auth header."""
        self.ensure_one()
        if not self._fortis_secret_equals(url_token, self.fortis_webhook_url_token):
            return False
        if not authorization_header:
            return not self.fortis_webhook_require_basic_auth
        expected = "Basic " + base64.b64encode(
            f"{self.fortis_webhook_user}:{self.fortis_webhook_secret}".encode()
        ).decode()
        return self._fortis_secret_equals(authorization_header, expected)

    def _fortis_webhook_auth_fingerprint(self):
        self.ensure_one()
        return hashlib.sha256(
            f"{self.fortis_webhook_user}:{self.fortis_webhook_secret}".encode()
        ).hexdigest()

    def _fortis_schedule_webhook_sync(self):
        """Sync the Fortis postbacks after the current transaction commits."""
        if not self or self.env.context.get("fortis_skip_webhook_sync"):
            return
        provider_ids = self.ids
        registry = self.env.registry

        def _sync():
            with registry.cursor() as cr:
                env = api.Environment(cr, SUPERUSER_ID, {})
                for provider in env["payment.provider"].browse(provider_ids).exists():
                    try:
                        provider._fortis_sync_webhooks()
                    except (ValidationError, FortisError):
                        _logger.warning(
                            "Fortis postback sync failed for provider %s.", provider.id
                        )

        self.env.cr.postcommit.add(_sync)

    def _fortis_postback_payload(self, product_id, webhook_url):
        return {
            "is_active": True,
            "on_create": True,
            "on_update": True,
            "on_delete": True,
            "location_id": self._fortis_location_id(),
            "product_transaction_id": product_id,
            "url": webhook_url,
            "number_of_attempts": const.WEBHOOK_NUMBER_OF_ATTEMPTS,
            "attempt_interval": const.WEBHOOK_ATTEMPT_INTERVAL,
            # Fortis rejects `false`; an empty string clears the Basic auth.
            "basic_auth_username": self.fortis_webhook_user or "",
            "basic_auth_password": self.fortis_webhook_secret or "",
        }

    @staticmethod
    def _fortis_response_error(response):
        """Return the Fortis error with its field messages, e.g. the 5-postback limit."""
        errors = response.errors
        details = []
        if isinstance(errors, dict):
            for field_name, messages in errors.items():
                messages = messages if isinstance(messages, list) else [messages]
                details += [f"{field_name}: {message}" for message in messages if message]
        elif isinstance(errors, list):
            details = [
                error.get("message") if isinstance(error, dict) else str(error)
                for error in errors
            ]
        message = response.message or ""
        details = [detail for detail in details if detail]
        return f"{message} ({'; '.join(details)})" if details else message

    @staticmethod
    def _fortis_environment_label(environment):
        return _("Sandbox") if environment == SANDBOX else _("Production")

    def _fortis_has_api_credentials(self, environment):
        config = OdooFortisConfigProvider(self, environment=environment)
        return bool(config.get_user_id() and config.get_user_api_key())

    def _fortis_postback_error(self, response, environment):
        """Explain a failed postback call; rejected credentials get a message of their own."""
        if response.status_code in (401, 403):
            return _(
                "Fortis rejected the %(environment)s API credentials (HTTP %(code)s). "
                "Check the User ID and API Key of that environment.",
                environment=self._fortis_environment_label(environment),
                code=response.status_code,
            )
        return self._fortis_response_error(response)

    def _fortis_sync_webhooks(self, verify=False):
        """Create, update or delete the `/v1/webhooks/transaction` postbacks.

        One postback per product transaction ID of the active environment.
        Postbacks of an environment that is no longer active are deleted.

        :param bool verify: Also confirm the unchanged postbacks with Fortis, and register
            again any that no longer exist there (for example deleted in the Fortis portal).
        :return: The list of human-readable results.
        :rtype: list[str]
        """
        self.ensure_one()
        sudo_self = self.sudo()
        results = []
        active_environment = {
            "test": SANDBOX, "enabled": PRODUCTION
        }.get(sudo_self.state)
        postbacks = sudo_self.fortis_postback_ids

        for postback in postbacks.filtered(lambda p: p.environment != active_environment):
            if not sudo_self._fortis_has_api_credentials(postback.environment):
                results.append(_(
                    "Skipped removing the %(environment)s postback for product %(product)s: no "
                    "%(environment)s credentials are configured. Add them, or remove the row from the list.",
                    environment=self._fortis_environment_label(postback.environment),
                    product=postback.product_transaction_id,
                ))
                continue
            api_client = sudo_self._fortis_get_api(environment=postback.environment)
            response = api_client.delete(f"/v1/webhooks/{utils.quote_path_id(postback.webhook_id)}")
            if response.success or response.status_code == 404:
                results.append(_("Removed postback for product %s.", postback.product_transaction_id))
                postback.unlink()
            else:
                results.append(_(
                    "Could not remove postback for product %(product)s: %(error)s",
                    product=postback.product_transaction_id,
                    error=self._fortis_postback_error(response, postback.environment),
                ))

        if not active_environment:
            return results
        if not (
            sudo_self._fortis_user_id()
            and sudo_self._fortis_user_api_key()
            and sudo_self._fortis_location_id()
        ):
            results.append(_("Credentials are incomplete; no postback was registered."))
            return results
        webhook_url = sudo_self._fortis_webhook_url()
        if not webhook_url:
            results.append(_("The website URL is not public; no postback was registered."))
            return results

        api_client = sudo_self._fortis_get_api()
        fingerprint = sudo_self._fortis_webhook_auth_fingerprint()
        desired = sudo_self._fortis_product_transaction_ids()
        postbacks = sudo_self.fortis_postback_ids.filtered(
            lambda p: p.environment == active_environment
        )
        for product_id in desired:
            postback = postbacks.filtered(lambda p: p.product_transaction_id == product_id)[:1]
            payload = sudo_self._fortis_postback_payload(product_id, webhook_url)
            if postback:
                unchanged = postback.url == webhook_url and postback.auth_fingerprint == fingerprint
                if unchanged and not verify:
                    continue
                response = api_client.patch(
                    f"/v1/webhooks/{utils.quote_path_id(postback.webhook_id)}/transaction",
                    payload,
                )
                if response.success:
                    if unchanged:
                        results.append(_("Postback for product %s is registered in Fortis.", product_id))
                    else:
                        postback.write({"url": webhook_url, "auth_fingerprint": fingerprint})
                        results.append(_("Updated postback for product %s.", product_id))
                    continue
                if response.status_code != 404:
                    results.append(_(
                        "Could not update postback for product %(product)s: %(error)s",
                        product=product_id,
                        error=self._fortis_postback_error(response, active_environment),
                    ))
                    continue
                results.append(_(
                    "The postback for product %s no longer exists in Fortis; registering it again.",
                    product_id,
                ))
                postbacks -= postback
                postback.unlink()
            response = api_client.post("/v1/webhooks/transaction", payload)
            webhook_id = (response.data or {}).get("data", {}).get("id") if response.success else None
            if webhook_id:
                self.env["fortis.postback"].sudo().create({
                    "provider_id": sudo_self.id,
                    "environment": active_environment,
                    "product_transaction_id": product_id,
                    "webhook_id": webhook_id,
                    "url": webhook_url,
                    "auth_fingerprint": fingerprint,
                })
                results.append(_("Registered postback for product %s.", product_id))
            else:
                results.append(_(
                    "Could not register postback for product %(product)s: %(error)s",
                    product=product_id,
                    error=self._fortis_postback_error(response, active_environment) or _("no ID returned"),
                ))

        for postback in postbacks.filtered(lambda p: p.product_transaction_id not in desired):
            response = api_client.delete(f"/v1/webhooks/{utils.quote_path_id(postback.webhook_id)}")
            if response.success or response.status_code == 404:
                results.append(_("Removed postback for product %s.", postback.product_transaction_id))
                postback.unlink()
            else:
                results.append(_(
                    "Could not remove postback for product %(product)s: %(error)s",
                    product=postback.product_transaction_id,
                    error=self._fortis_postback_error(response, active_environment),
                ))
        return results

    def action_fortis_register_webhooks(self):
        self.ensure_one()
        # The sync runs with the Fortis credentials as superuser, so callers need provider write access.
        self.check_access("write")
        results = self._fortis_sync_webhooks(verify=True) or [_("Postbacks are already up to date.")]
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Fortis postbacks"),
                "message": "\n".join(str(r) for r in results),
                "sticky": True,
                "type": "info",
            },
        }

    # === INLINE FORM AND INTENTION === #

    def _fortis_intention_signature(
        self, payment_method_id, partner_id, amount_minor, currency_id,
        sale_order_id, invoice_id, is_validation,
    ):
        self.ensure_one()
        message = "|".join(str(v) for v in (
            self.id, payment_method_id, partner_id, amount_minor, currency_id,
            sale_order_id or 0, invoice_id or 0, int(bool(is_validation)),
        ))
        return hmac_tool(self.env(su=True), "payment_fortis_intention", message)

    def _fortis_check_intention_signature(self, signature, **values):
        return bool(signature) and consteq(
            str(signature), self._fortis_intention_signature(**values)
        )

    def _fortis_resolve_currency(self, currency, payment_method_sudo):
        if currency:
            return currency
        return (
            self.with_context(validation_pm=payment_method_sudo)._get_validation_currency()
            or self.main_currency_id
            or self.company_id.currency_id
        )

    def _fortis_get_inline_form_values(
        self, amount, currency, partner_id, is_validation,
        payment_method_sudo, sale_order_id=None, invoice_id=None, **kwargs
    ):
        """Return the display settings and the signed intention parameters.

        Uses only its arguments, which the template takes from the rendering
        context after core checked access to the order or invoice. No Fortis
        call is made here; the intention is created by `/payment/fortis/intention`
        when the shopper selects the Fortis option.
        """
        self.ensure_one()
        currency = self._fortis_resolve_currency(currency, payment_method_sudo)
        amount_minor = (
            0 if is_validation
            else payment_utils.to_minor_currency_units(amount or 0.0, currency)
        )
        sale_order_id = int(sale_order_id or 0)
        invoice_id = int(invoice_id or 0)
        partner_id = int(partner_id or 0)
        intention_params = {
            "provider_id": self.id,
            "payment_method_id": payment_method_sudo.id,
            "partner_id": partner_id,
            "amount_minor": amount_minor,
            "currency_id": currency.id if currency else 0,
            "sale_order_id": sale_order_id,
            "invoice_id": invoice_id,
            "is_validation": bool(is_validation),
        }
        intention_params["signature"] = self._fortis_intention_signature(
            payment_method_id=payment_method_sudo.id,
            partner_id=partner_id,
            amount_minor=amount_minor,
            currency_id=intention_params["currency_id"],
            sale_order_id=sale_order_id,
            invoice_id=invoice_id,
            is_validation=is_validation,
        )
        return json.dumps({
            "environment": SANDBOX if self.state == "test" else PRODUCTION,
            "intention_params": intention_params,
            "theme": self.fortis_theme,
            "floating_labels": self.fortis_floating_labels,
            "hide_agreement_checkbox": self.fortis_hide_agreement_checkbox,
            "enable_google_pay": self.fortis_enable_google_pay,
            "color_btn_selected_text": self.fortis_color_btn_selected_text,
            "color_btn_selected_bg": self.fortis_color_btn_selected_bg,
            "color_btn_action_bg": self.fortis_color_btn_action_bg,
            "color_btn_action_text": self.fortis_color_btn_action_text,
            "color_btn_bg": self.fortis_color_btn_bg,
            "color_btn_text": self.fortis_color_btn_text,
            "color_field_bg": self.fortis_color_field_bg,
            "color_field_border": self.fortis_color_field_border,
            "color_text": self.fortis_color_text,
            "color_link": self.fortis_color_link,
            "font_size": self.fortis_font_size,
            "margin_spacing": self.fortis_margin_spacing,
            "border_radius": self.fortis_border_radius,
            "order_button_text": self.fortis_order_button_text or "",
        })

    def _fortis_check_document_amount(self, amount, sale_order, invoice):
        """Return an error message when the order or invoice no longer allows `amount`."""
        changed = _("The order or invoice has changed. Please reload the page.")
        if invoice:
            if (
                invoice.state != "posted"
                or invoice.amount_residual <= 0
                or amount > invoice.amount_residual + 0.01
            ):
                return changed
        if sale_order:
            if sale_order.state == "cancel" or amount > sale_order.amount_total + 0.01:
                return changed
            if sale_order.state == "draft" and abs(sale_order.amount_total - amount) > 0.01:
                return changed
        return None

    def _fortis_create_intention(
        self, payment_method_sudo, partner, amount_minor, currency,
        sale_order=None, invoice=None, is_validation=False, is_moto=False,
    ):
        """Create the Elements intention.

        :return: `client_token`, `contact_id`, `billing_address`, `billing_editable` and `error_message`.
        :rtype: dict
        """
        self.ensure_one()
        result = {
            "client_token": "",
            "contact_id": None,
            "billing_address": {},
            "billing_editable": False,
            "error_message": "",
        }
        if currency and currency.name not in const.SUPPORTED_CURRENCIES:
            result["error_message"] = _("Only USD and CAD currencies are supported by Fortis.")
            return result
        if not is_validation and not self._fortis_amount_in_range(amount_minor):
            result["error_message"] = _(
                "This amount cannot be paid with Fortis. Please choose another payment method."
            )
            return result
        amount = payment_utils.to_major_currency_units(amount_minor, currency) if currency else 0.0
        if not is_validation:
            error = self._fortis_check_document_amount(amount, sale_order, invoice)
            if error:
                result["error_message"] = error
                return result
        try:
            self._fortis_check_configuration_for_method(
                payment_method_sudo.code, is_moto=is_moto
            )
        except ValidationError as e:
            _logger.warning("Fortis configuration error: %s", e)
            result["error_message"] = _(
                "Could not communicate with Fortis. Please verify your credentials."
            )
            return result

        is_ach = payment_method_sudo.code == "ach_direct_debit"
        product_tx_id = self._fortis_get_product_transaction_id(
            payment_method_sudo.code, is_moto=is_moto
        )
        currency_code = currency.name if currency else "USD"
        methods = [{
            "type": "ach" if is_ach else "cc",
            "product_transaction_id": product_tx_id,
        }]
        if is_validation:
            payload = {
                "action": "tokenization",
                "location_id": self._fortis_location_id(),
                "methods": methods,
            }
        else:
            is_auth = self.capture_manually and not is_ach
            payload = {
                "action": "auth-only" if is_auth else "sale",
                "amount": amount_minor,
                "location_id": self._fortis_location_id(),
                "currency_code": currency_code,
                "methods": methods,
            }
            tax = self._fortis_split_tax(amount, invoice or sale_order)
            tax_minor = payment_utils.to_minor_currency_units(tax, currency) if tax else 0
            if tax_minor > 0:
                payload["tax_amount"] = tax_minor
            # save_account tokenizes inside the Elements transaction. Omit it here.
            # A token is created afterwards, only when the shopper ticked
            # "Save my payment details", via POST /v1/tokens/previous-transaction.
        contact_id = self._fortis_get_or_create_contact(partner) if partner else None
        if contact_id:
            payload["contact_id"] = contact_id
        result["contact_id"] = contact_id
        # Staff key in what the customer gave them, so the form shows the customer's address to check and complete.
        # A payment the customer makes keeps the address of whoever pays, hidden in the form.
        billing_partner = partner
        if is_moto:
            billing_partner = (sale_order and sale_order.partner_invoice_id) or (invoice and invoice.partner_id) or partner
            result["billing_editable"] = True
        if billing_partner:
            result["billing_address"] = self._fortis_prepare_billing_address(billing_partner)

        try:
            res = self._fortis_make_request(
                "/v1/elements/transaction/intention",
                payload=payload,
                method="POST",
            )
        except ValidationError:
            result["error_message"] = _(
                "Could not communicate with Fortis. Please verify your credentials."
            )
            return result
        data = res.get("data", {}) if isinstance(res, dict) else {}
        returned_currency = data.get("currency_code")
        # A card saved on its own has no amount; Fortis answers with the currency of the terminal, which says
        # nothing about the currency of the page the customer is on.
        if not is_validation and returned_currency and returned_currency != currency_code:
            _logger.warning(
                "The Fortis terminal of provider %s is restricted to %s; %s was requested.",
                self.id, returned_currency, currency_code,
            )
            result["error_message"] = _(
                "The configured Fortis terminal does not support %(currency)s currency.",
                currency=currency_code,
            )
            return result
        result["client_token"] = data.get("client_token") or ""
        return result

    # === ORPHANED CHARGES === #

    def _fortis_cancel_unbound_charge(self, fortis_data, reason):
        """Void, or refund when voiding is no longer possible, a charge that no
        Odoo transaction accepted.

        Callers must have checked the safety rule first (see
        `FortisController._fortis_may_auto_void`).

        :return: `voided`, `refunded` or `failed`.
        :rtype: str
        """
        self.ensure_one()
        fortis_id = utils.validate_fortis_id(fortis_data.get("id"))
        if not fortis_id:
            return "failed"
        status_code = utils.status_code_of(fortis_data)
        if status_code == const.STATUS_VOIDED or fortis_data.get("is_voided"):
            return "voided"
        description = utils.sanitize(reason or "Void", "description")
        try:
            self._fortis_make_request(
                f"/v1/transactions/{utils.quote_path_id(fortis_id)}/void",
                payload={"description": description},
                method="PUT",
            )
        except ValidationError:
            _logger.info("Void of Fortis charge %s refused; refunding.", fortis_id)
        else:
            checked = self._fortis_fetch_transaction(fortis_id) or {}
            if (
                utils.status_code_of(checked) == const.STATUS_VOIDED
                or checked.get("is_voided")
            ):
                return "voided"

        is_ach = (fortis_data.get("payment_method") or "").lower() == "ach"
        endpoint = (
            "/v1/transactions/ach/refund/prev-trxn"
            if is_ach
            else "/v1/transactions/cc/refund/prev-trxn"
        )
        amount_minor = utils.parse_cents(fortis_data.get("transaction_amount"))
        if not amount_minor:
            return "failed"
        payload = {
            "previous_transaction_id": fortis_id,
            "transaction_amount": amount_minor,
            "description": description,
        }
        try:
            self._fortis_make_request(endpoint, payload=payload, method="POST")
        except ValidationError:
            _logger.warning("Refund of unbound Fortis charge %s failed.", fortis_id)
            return "failed"
        return "refunded"

    # === BACK OFFICE === #

    def action_fortis_review_ach_settlements(self):
        """List ACH transactions marked done by earlier versions that Fortis has not settled."""
        self.ensure_one()
        self.check_access("write")
        txs = self.env["payment.transaction"]._fortis_review_ach_settlements(self)
        return {
            "type": "ir.actions.act_window",
            "name": _("ACH transactions not settled by Fortis"),
            "res_model": "payment.transaction",
            "view_mode": "list,form",
            "domain": [("id", "in", txs.ids)],
            "context": {"create": False},
        }

    @api.model
    def _get_provider_payment_method(self, code):
        # Both Fortis methods share the code; payments use the inbound one.
        if code != "fortis":
            return super()._get_provider_payment_method(code)
        return self.env["account.payment.method"].search(
            [("code", "=", code), ("payment_type", "=", "inbound")], limit=1
        )

    def _fortis_ensure_inbound_line(self, journal, allow_create):
        """Link the provider to an inbound line before the core method runs.

        The core method falls back to any unlinked line with the `fortis` code,
        which can be the outbound refund line.

        :return: Whether the provider has an inbound line.
        """
        MethodLine = self.env["account.payment.method.line"]
        provider_lines = MethodLine.search([("payment_provider_id", "=", self.id)])
        provider_lines.filtered(
            lambda line: line.payment_method_id.payment_type == "outbound"
        ).payment_provider_id = False
        if provider_lines.filtered(
            lambda line: line.payment_method_id.payment_type == "inbound" and line.journal_id
        ):
            return True
        inbound_method = self._get_provider_payment_method(self.code)
        if not journal or not inbound_method:
            return False
        line = MethodLine.search([
            *MethodLine._check_company_domain(self.company_id),
            ("payment_method_id", "=", inbound_method.id),
            ("payment_provider_id", "=", False),
            ("journal_id", "!=", False),
        ], limit=1)
        if line:
            line.payment_provider_id = self
            return True
        if not allow_create:
            return False
        MethodLine.create({
            "name": self.name,
            "payment_method_id": inbound_method.id,
            "journal_id": journal.id,
            "payment_provider_id": self.id,
            "payment_account_id": self._get_payment_method_outstanding_account_id(inbound_method),
        })
        return True

    def _ensure_payment_method_line(self, allow_create=True):
        """Give the provider journal an inbound line for payments and an outbound
        Fortis line for credit-note refunds."""
        self.ensure_one()
        if self.code != "fortis" or not self.id:
            return super()._ensure_payment_method_line(allow_create=allow_create)
        # Read before the lines change: without a linked line, the core compute
        # of `journal_id` calls this method again.
        journal = self.journal_id
        if not self._fortis_ensure_inbound_line(journal, allow_create):
            return
        super()._ensure_payment_method_line(allow_create=allow_create)
        if not self.journal_id or not allow_create:
            return
        outbound_method = self.env.ref(
            "payment_fortis.account_payment_method_fortis_outbound", raise_if_not_found=False
        )
        if not outbound_method:
            return
        if not self.journal_id.outbound_payment_method_line_ids.filtered(
            lambda line: line.payment_method_id == outbound_method
        ):
            self.env["account.payment.method.line"].create({
                "name": self.name,
                "payment_method_id": outbound_method.id,
                "journal_id": self.journal_id.id,
                "payment_account_id": self._get_payment_method_outstanding_account_id(
                    outbound_method
                ),
            })
