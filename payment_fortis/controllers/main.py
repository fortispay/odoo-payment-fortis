import json
import logging
import time
from datetime import timedelta

import psycopg2.errors
from werkzeug.exceptions import Forbidden

from odoo import fields, http
from odoo.exceptions import AccessError, ValidationError
from odoo.http import request
from odoo.addons.account_payment.controllers.payment import PaymentPortal
from odoo.addons.payment.controllers.post_processing import PaymentPostProcessing

from .. import const, utils

_logger = logging.getLogger(__name__)

SESSION_INTENTIONS_KEY = "fortis_intentions"
SESSION_INTENTION_HITS_KEY = "fortis_intention_hits"
SESSION_INTENTIONS_MAX_AGE = 2 * 3600
FORTIS_CHARGE_INDEX = "payment_transaction_fortis_charge_uniq"


def fortis_flag(value):
    """Read a boolean that arrives as JSON `true` or as the form text "true"."""
    return value is True or str(value).lower() in ("true", "1")


def fortis_should_tokenize(
    *,
    public_user,
    allow_tokenization,
    payment_method_code,
    tokenization_requested,
    operation,
    flow,
):
    """Return whether this Fortis transaction may create an account vault.

    Guest checkout never vaults. An online sale vaults only when a logged-in
    customer ticked "Save my payment details". The payment-method page
    (validation) vaults because that page exists to store a method. Paying
    with an existing token does not create another one.
    """
    if flow == "token" or public_user or not allow_tokenization:
        return False
    if payment_method_code not in ("card", "ach_direct_debit"):
        return False
    if operation == "validation":
        return True
    return bool(tokenization_requested)


class FortisPaymentPortal(PaymentPortal):

    @staticmethod
    def _compute_show_tokenize_input_mapping(providers_sudo, **kwargs):
        mapping = super(
            FortisPaymentPortal, FortisPaymentPortal
        )._compute_show_tokenize_input_mapping(providers_sudo, **kwargs)
        if request.env.user._is_public():
            for provider in providers_sudo.filtered(lambda p: p.code == "fortis"):
                mapping[provider.id] = False
        return mapping

    @staticmethod
    def _validate_transaction_kwargs(kwargs, additional_allowed_keys=()):
        """Let the payment form send the staff-only MOTO flag to every transaction route."""
        super(FortisPaymentPortal, FortisPaymentPortal)._validate_transaction_kwargs(
            kwargs, additional_allowed_keys=set(additional_allowed_keys) | {"fortis_is_moto"}
        )

    def _get_extra_payment_form_values(self, invoice_id=None, access_token=None, **kwargs):
        """Expose `invoice_id` to the Fortis inline form on `/payment/pay?invoice_id=`.

        `account_payment` checks the access token in `super()` and raises when
        it is invalid, so the ID is only added for an authorised caller.
        """
        form_values = super()._get_extra_payment_form_values(
            invoice_id=invoice_id, access_token=access_token, **kwargs
        )
        if invoice_id and "invoice_id" not in form_values:
            form_values["invoice_id"] = self._cast_as_int(invoice_id)
        return form_values

    def _create_transaction(
        self, provider_id, payment_method_id, token_id, amount, currency_id, partner_id, flow,
        tokenization_requested, landing_route, reference_prefix=None, is_validation=False,
        custom_create_values=None, **kwargs
    ):
        provider_sudo = request.env["payment.provider"].sudo().browse(provider_id).exists()
        is_fortis = provider_sudo.code == "fortis"
        public_user = request.env.user._is_public()
        if (
            is_fortis
            and flow == "token"
            and not request.env.user._is_internal()
            and request.env["payment.token"].sudo().browse(token_id).fortis_is_moto
        ):
            raise AccessError(request.env._("You do not have access to this payment token."))
        if is_fortis and public_user:
            tokenization_requested = False
        tx_sudo = super()._create_transaction(
            provider_id=provider_id,
            payment_method_id=payment_method_id,
            token_id=token_id,
            amount=amount,
            currency_id=currency_id,
            partner_id=partner_id,
            flow=flow,
            tokenization_requested=tokenization_requested,
            landing_route=landing_route,
            reference_prefix=reference_prefix,
            is_validation=is_validation,
            custom_create_values=custom_create_values,
            **kwargs,
        )
        if is_fortis:
            # The flag comes from the browser, so it counts only for staff on an online payment.
            tx_sudo.fortis_is_moto = bool(
                fortis_flag(kwargs.get("fortis_is_moto"))
                and not is_validation
                and provider_sudo._fortis_moto_toggle_available(request.env.user)
            )
            tx_sudo.tokenize = fortis_should_tokenize(
                public_user=public_user,
                allow_tokenization=provider_sudo.allow_tokenization,
                payment_method_code=tx_sudo.payment_method_code,
                tokenization_requested=tokenization_requested,
                operation=tx_sudo.operation,
                flow=flow,
            )
        return tx_sudo


class FortisController(http.Controller):

    # === SESSION HELPERS === #

    @staticmethod
    def _fortis_session_intentions(provider_id):
        now = time.time()
        return [
            item for item in request.session.get(SESSION_INTENTIONS_KEY, [])
            if item.get("provider_id") == provider_id
            and now - item.get("ts", 0) < SESSION_INTENTIONS_MAX_AGE
        ]

    @staticmethod
    def _fortis_remember_intention(provider_id, contact_id):
        now = time.time()
        intentions = [
            item for item in request.session.get(SESSION_INTENTIONS_KEY, [])
            if now - item.get("ts", 0) < SESSION_INTENTIONS_MAX_AGE
        ]
        intentions.append({"provider_id": provider_id, "contact_id": contact_id, "ts": now})
        request.session[SESSION_INTENTIONS_KEY] = intentions[-10:]

    @staticmethod
    def _fortis_is_rate_limited():
        now = time.time()
        hits = [
            ts for ts in request.session.get(SESSION_INTENTION_HITS_KEY, [])
            if now - ts < const.INTENTION_RATE_WINDOW
        ]
        limited = len(hits) >= const.INTENTION_RATE_LIMIT
        if not limited:
            hits.append(now)
        request.session[SESSION_INTENTION_HITS_KEY] = hits
        return limited

    def _fortis_not_before(self, tx_sudo):
        """Earliest moment a Fortis charge for this payment can have been created."""
        not_before = tx_sudo.create_date
        intentions = self._fortis_session_intentions(tx_sudo.provider_id.id)
        if intentions:
            first_intention = utils.parse_timestamp(int(min(i["ts"] for i in intentions)))
            not_before = min(not_before, first_intention) if not_before else first_intention
        return not_before

    def _fortis_may_auto_void(self, provider_sudo, fortis_data):
        """Safety rule: void only charges tied to this session.

        The charge must be unbound, belong to the provider's location and
        product, be only a few minutes old, and carry the Fortis contact of an
        intention created in this browser session. It is never voided while a
        payment of this session is still waiting for its charge: that payment's
        confirmation may be binding this very charge.
        """
        fortis_id = fortis_data.get("id")
        if request.env["payment.transaction"].sudo().search_count([
            ("provider_code", "=", "fortis"),
            ("provider_reference", "=", fortis_id),
        ], limit=1):
            return False
        if self._fortis_is_awaiting_this_charge(provider_sudo, fortis_data):
            return False
        if fortis_data.get("location_id") != provider_sudo._fortis_location_id():
            return False
        if fortis_data.get("product_transaction_id") not in provider_sudo._fortis_product_transaction_ids():
            return False
        created = utils.parse_timestamp(fortis_data.get("created_ts"))
        if not created:
            return False
        now = fields.Datetime.now()
        if now - created > timedelta(seconds=const.AUTO_VOID_MAX_AGE_SECONDS):
            return False
        contact_id = fortis_data.get("contact_id")
        intentions = self._fortis_session_intentions(provider_sudo.id)
        tolerance = timedelta(seconds=const.CREATED_TS_TOLERANCE_SECONDS)
        return bool(contact_id) and any(
            item.get("contact_id") == contact_id
            and created >= utils.parse_timestamp(int(item["ts"])) - tolerance
            for item in intentions
        )

    @staticmethod
    def _fortis_is_awaiting_this_charge(provider_sudo, fortis_data):
        """Whether this session has a recent payment waiting for a charge of this amount."""
        tx_sudo = request.env["payment.transaction"].sudo().browse(
            request.session.get(PaymentPostProcessing.MONITORED_TX_ID_KEY)
        ).exists()
        if (
            not tx_sudo
            or tx_sudo.provider_id != provider_sudo
            or tx_sudo.state != "draft"
            or tx_sudo.provider_reference
            or tx_sudo.operation == "validation"
            or fields.Datetime.now() - tx_sudo.create_date > timedelta(seconds=const.AUTO_VOID_MAX_AGE_SECONDS)
        ):
            return False
        amount = utils.parse_amount(fortis_data.get("transaction_amount") or fortis_data.get("amount"))
        return amount is not None and abs(amount - abs(tx_sudo.amount)) <= 0.01

    def _fortis_handle_rejected_charge(self, tx_sudo, fortis_data, reason):
        """Void a verified, rejected charge when the safety rule allows it; alert otherwise."""
        provider_sudo = tx_sudo.provider_id
        fortis_id = fortis_data.get("id")
        _ = request.env._
        if self._fortis_may_auto_void(provider_sudo, fortis_data):
            outcome = provider_sudo._fortis_cancel_unbound_charge(
                fortis_data, _("%(ref)s: %(reason)s", ref=tx_sudo.reference, reason=reason)
            )
            if outcome == "failed":
                tx_sudo._fortis_alert(_(
                    "Fortis charge %(id)s was rejected for transaction %(ref)s (%(reason)s). "
                    "Voiding or refunding it failed; please cancel it in the Fortis portal.",
                    id=fortis_id, ref=tx_sudo.reference, reason=reason,
                ))
            else:
                tx_sudo._fortis_alert(_(
                    "Fortis charge %(id)s was rejected for transaction %(ref)s (%(reason)s) "
                    "and has been %(outcome)s automatically.",
                    id=fortis_id, ref=tx_sudo.reference, reason=reason, outcome=outcome,
                ))
            return
        tx_sudo._fortis_alert(_(
            "Fortis charge %(id)s was rejected for transaction %(ref)s (%(reason)s). "
            "It was not voided automatically because it could not be tied to the "
            "customer's session; please review it in the Fortis portal.",
            id=fortis_id, ref=tx_sudo.reference, reason=reason,
        ))

    # === INTENTION === #

    @http.route(
        "/payment/fortis/intention",
        type="jsonrpc",
        auth="public",
        methods=["POST"],
    )
    def fortis_intention(
        self, provider_id, payment_method_id, partner_id, amount_minor, currency_id,
        sale_order_id=0, invoice_id=0, is_validation=False, signature=None,
        fortis_is_moto=False, **kwargs
    ):
        provider_sudo = request.env["payment.provider"].sudo().browse(
            int(provider_id)
        ).exists()
        if not provider_sudo or provider_sudo.code != "fortis" or provider_sudo.state == "disabled":
            raise Forbidden()
        values = {
            "payment_method_id": int(payment_method_id),
            "partner_id": int(partner_id or 0),
            "amount_minor": int(amount_minor or 0),
            "currency_id": int(currency_id or 0),
            "sale_order_id": int(sale_order_id or 0),
            "invoice_id": int(invoice_id or 0),
            "is_validation": bool(is_validation),
        }
        if not provider_sudo._fortis_check_intention_signature(signature, **values):
            raise Forbidden()
        if self._fortis_is_rate_limited():
            return {"error_message": request.env._("Too many payment attempts. Please wait a few minutes.")}

        env = request.env
        payment_method_sudo = env["payment.method"].sudo().browse(values["payment_method_id"]).exists()
        partner_sudo = env["res.partner"].sudo().browse(values["partner_id"]).exists()
        currency = env["res.currency"].sudo().browse(values["currency_id"]).exists()
        sale_order_sudo = (
            env["sale.order"].sudo().browse(values["sale_order_id"]).exists()
            if values["sale_order_id"] else env["sale.order"]
        )
        invoice_sudo = (
            env["account.move"].sudo().browse(values["invoice_id"]).exists()
            if values["invoice_id"] else env["account.move"]
        )
        if not payment_method_sudo or (values["currency_id"] and not currency):
            raise Forbidden()

        result = provider_sudo._fortis_create_intention(
            payment_method_sudo,
            partner_sudo,
            values["amount_minor"],
            currency,
            sale_order=sale_order_sudo,
            invoice=invoice_sudo,
            is_validation=values["is_validation"],
            is_moto=bool(
                fortis_flag(fortis_is_moto)
                and not values["is_validation"]
                and provider_sudo._fortis_moto_toggle_available(env.user)
            ),
        )
        if result.get("client_token"):
            self._fortis_remember_intention(provider_sudo.id, result.get("contact_id"))
        return {
            "client_token": result.get("client_token") or "",
            "billing_address": result.get("billing_address") or {},
            "billing_editable": bool(result.get("billing_editable")),
            "error_message": result.get("error_message") or "",
        }

    # === CONFIRM === #

    @http.route(
        "/payment/fortis/confirm",
        type="jsonrpc",
        auth="public",
        methods=["POST"],
    )
    def fortis_confirm(self, reference, fortis_transaction_id=None, fortis_token_id=None, **kwargs):
        _ = request.env._
        tx_sudo = request.env["payment.transaction"].sudo().browse(
            request.session.get(PaymentPostProcessing.MONITORED_TX_ID_KEY)
        ).exists()
        if (
            not tx_sudo
            or tx_sudo.provider_code != "fortis"
            or tx_sudo.reference != reference
        ):
            _logger.warning(
                "Fortis confirm refused: reference %s is not the transaction of this session.",
                reference,
            )
            return {
                "success": False,
                "error": _("This payment does not belong to your session. Please reload the page."),
            }
        provider_sudo = tx_sudo.provider_id
        not_before = self._fortis_not_before(tx_sudo)

        if tx_sudo.operation == "validation":
            token_data = provider_sudo._fortis_fetch_token(fortis_token_id)
            if not token_data:
                return {"success": False, "error": _("Fortis did not return the saved payment method.")}
            binding_error = tx_sudo._fortis_token_binding_error(token_data, not_before)
            if binding_error:
                _logger.warning(
                    "Fortis token %s refused for %s: %s", fortis_token_id, reference, binding_error
                )
                return {"success": False, "error": _("The payment method could not be verified.")}
            payment_data = {"fortis_token": token_data}
        else:
            fortis_data = provider_sudo._fortis_fetch_transaction(fortis_transaction_id)
            if not fortis_data:
                return {"success": False, "error": _("Fortis did not return the transaction.")}
            binding_error = tx_sudo._fortis_binding_error(fortis_data, not_before)
            if binding_error:
                _logger.warning(
                    "Fortis transaction %s refused for %s: %s",
                    fortis_transaction_id, reference, binding_error,
                )
                return {"success": False, "error": _("The payment could not be verified.")}
            amount_error = tx_sudo._fortis_amount_error(fortis_data)
            if amount_error:
                _logger.warning(
                    "Fortis transaction %s refused for %s: %s mismatch",
                    fortis_transaction_id, reference, amount_error,
                )
                if utils.status_code_of(fortis_data) not in (
                    const.STATUS_DECLINED, const.STATUS_VOIDED
                ):
                    self._fortis_handle_rejected_charge(
                        tx_sudo, fortis_data, _("%s mismatch", amount_error)
                    )
                return {
                    "success": False,
                    "error": _("The paid amount does not match the order. The payment was not accepted."),
                }
            payment_data = fortis_data

        if not tx_sudo._fortis_try_lock():
            return {"success": True, "landing_route": tx_sudo.landing_route}
        tx_sudo.invalidate_recordset()
        if not tx_sudo._fortis_is_notification_already_processed(payment_data):
            try:
                # The savepoint flushes on exit: a concurrent request binding the
                # same charge waits on the unique index and fails here.
                with request.env.cr.savepoint():
                    tx_sudo.with_context(fortis_defer_tokenize=True)._process(
                        "fortis", payment_data
                    )
            except ValidationError as e:
                _logger.warning("Fortis confirm failed for %s: %s", reference, e)
                return {
                    "success": False,
                    "error": _("The payment could not be confirmed. Please contact support."),
                }
            except psycopg2.errors.UniqueViolation as e:
                if e.diag.constraint_name != FORTIS_CHARGE_INDEX:
                    raise
                _logger.warning(
                    "Fortis transaction %s refused for %s: bound", fortis_transaction_id, reference
                )
                return {"success": False, "error": _("The payment could not be verified.")}
            if tx_sudo.operation != "validation":
                self._fortis_tag_transaction(tx_sudo)
            tx_sudo._fortis_trigger_post_processing()
        return {"success": True, "landing_route": tx_sudo.landing_route}

    @staticmethod
    def _fortis_tag_transaction(tx_sudo):
        """Write the Odoo reference on the bound Fortis transaction."""
        try:
            tx_sudo.provider_id._fortis_make_request(
                f"/v1/transactions/{utils.quote_path_id(tx_sudo.provider_reference)}",
                payload={"description": utils.sanitize(tx_sudo.reference, "description")},
                method="PATCH",
                log_error=False,
            )
        except ValidationError:
            _logger.info("Could not tag Fortis transaction %s.", tx_sudo.provider_reference)

    @http.route(
        "/payment/fortis/void_orphan",
        type="jsonrpc",
        auth="public",
        methods=["POST"],
    )
    def fortis_void_orphan(self, provider_id, fortis_transaction_id, **kwargs):
        """Void a wallet charge whose Odoo transaction could not be created."""
        provider_sudo = request.env["payment.provider"].sudo().browse(int(provider_id)).exists()
        if not provider_sudo or provider_sudo.code != "fortis":
            raise Forbidden()
        fortis_data = provider_sudo._fortis_fetch_transaction(fortis_transaction_id)
        if not fortis_data or not self._fortis_may_auto_void(provider_sudo, fortis_data):
            _logger.warning(
                "Fortis charge %s has no Odoo transaction and was not voided automatically.",
                fortis_transaction_id,
            )
            return {"voided": False}
        outcome = provider_sudo._fortis_cancel_unbound_charge(
            fortis_data, "Odoo transaction not created"
        )
        _logger.warning("Fortis charge %s without Odoo transaction: %s", fortis_transaction_id, outcome)
        return {"voided": outcome != "failed"}

    # === WEBHOOK === #

    @http.route(
        "/payment/fortis/webhook",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
    )
    def fortis_webhook_legacy(self, **kwargs):
        """Postbacks registered before 19.0.1.2.0 carry no credentials."""
        _logger.info("Refused a Fortis postback on the unauthenticated legacy URL.")
        return request.make_response("FORBIDDEN", status=403)

    @http.route(
        "/payment/fortis/webhook/<int:provider_id>/<string:url_token>",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
    )
    def fortis_webhook(self, provider_id, url_token, **kwargs):
        provider_sudo = request.env["payment.provider"].sudo().browse(provider_id).exists()
        authorization = request.httprequest.headers.get("Authorization")
        if (
            not provider_sudo
            or provider_sudo.code != "fortis"
            or not provider_sudo._fortis_check_webhook_auth(url_token, authorization)
        ):
            _logger.warning("Refused an unauthenticated Fortis postback for provider %s.", provider_id)
            return request.make_response("FORBIDDEN", status=403)

        # Fortis posts a form (type, resource, data=<JSON string>); a JSON body is accepted too.
        try:
            raw_body = request.httprequest.get_data()
            payload = json.loads(raw_body) if raw_body else request.httprequest.form.to_dict()
            data = payload.get("data") if isinstance(payload, dict) else None
            if isinstance(data, str):
                data = json.loads(data)
        except ValueError:
            return request.make_response("INVALID_DATA", status=400)
        if not isinstance(data, dict):
            data = payload if isinstance(payload, dict) else {}
        fortis_id = utils.validate_fortis_id(data.get("id"))
        if not fortis_id:
            return request.make_response("NO_ID", status=400)

        tx_sudo = request.env["payment.transaction"].sudo().search([
            ("provider_id", "=", provider_sudo.id),
            ("provider_reference", "=", fortis_id),
        ], order="id desc", limit=1)
        if not tx_sudo:
            _logger.info("Fortis postback for unknown transaction %s ignored.", fortis_id)
            return self._fortis_ok()

        fortis_data = provider_sudo._fortis_fetch_transaction(fortis_id)
        if not fortis_data:
            return request.make_response("UNAVAILABLE", status=503)
        if not tx_sudo._fortis_try_lock():
            return request.make_response("BUSY", status=409)
        tx_sudo.invalidate_recordset()
        if tx_sudo._fortis_is_notification_already_processed(fortis_data):
            return self._fortis_ok()
        try:
            tx_sudo.with_context(fortis_defer_tokenize=True)._process("fortis", fortis_data)
        except ValidationError as e:
            _logger.warning("Fortis postback for %s not applied: %s", tx_sudo.reference, e)
            return self._fortis_ok()
        tx_sudo._fortis_trigger_post_processing()
        return self._fortis_ok()

    @staticmethod
    def _fortis_ok():
        return request.make_response("OK", headers=[("Content-Type", "text/plain")])
