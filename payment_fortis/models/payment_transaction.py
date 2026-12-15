import logging
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

from odoo.addons.payment import utils as payment_utils

from .. import const, utils
from ..lib.fortis_pay_common import FortisError

_logger = logging.getLogger(__name__)

# Reasons why a Fortis charge cannot be bound to an Odoo transaction. The
# charge may belong to someone else, so it must never be voided automatically.
OWNERSHIP_ERRORS = ("bound", "contact", "location", "product", "too_old")

COMMODITY_ATTRIBUTE_NAMES = ("commodity_code", "commodity code")
UNIT_ATTRIBUTE_NAMES = ("unit_code", "unit code")


class PaymentTransaction(models.Model):
    _inherit = "payment.transaction"

    # Not in the default prefetch: core code must not read these columns
    # before the module upgrade creates them.
    fortis_status_code = fields.Char(
        string="Fortis Status Code",
        help="Last status code verified with Fortis.",
        copy=False,
        readonly=True,
        prefetch="fortis",
    )
    fortis_account_type = fields.Char(
        string="Fortis Account Type", copy=False, readonly=True, prefetch="fortis"
    )
    fortis_level3_sent = fields.Boolean(
        string="Fortis Level 3 Sent", copy=False, readonly=True, prefetch="fortis"
    )
    fortis_level3_skip_reason = fields.Char(
        string="Fortis Level 3 Not Sent",
        help="Why Level 3 data is not sent for this transaction.",
        copy=False,
        readonly=True,
        prefetch="fortis",
    )
    fortis_last_check = fields.Datetime(
        string="Fortis Last Status Check", copy=False, readonly=True, prefetch="fortis"
    )
    fortis_tokenize_pending = fields.Boolean(
        string="Fortis Token Pending",
        help="The payment method is saved by the post-processing cron.",
        copy=False,
        readonly=True,
        prefetch="fortis",
    )
    fortis_is_moto = fields.Boolean(
        string="Fortis MOTO",
        help="Keyed in by staff on the payment page and charged with the MOTO product ID.",
        copy=False,
        readonly=True,
        prefetch="fortis",
    )
    # Set on root charges only: captures, voids and refunds are child
    # transactions that reuse or reference the Fortis ID of their parent.
    fortis_charge_id = fields.Char(
        string="Fortis Charge ID",
        help="Fortis charge settled by this transaction. A charge settles one transaction only.",
        copy=False,
        readonly=True,
        prefetch="fortis",
    )

    _fortis_charge_uniq = models.UniqueIndex(
        "(fortis_charge_id) WHERE fortis_charge_id IS NOT NULL",
        "This Fortis charge is already linked to another payment.",
    )

    def _post_process(self):
        fortis_txs = self.filtered(lambda tx: tx.provider_code == "fortis")
        fortis_txs._fortis_lock_rows()
        # `account.payment.action_post` does not post the payment of a token charge
        # that is not done yet (ACH pending, card authorized). Cancel it and unlink
        # it so the settled transaction gets a new payment and the invoice is paid.
        unposted = fortis_txs.filtered(
            lambda tx: tx.state == "done"
            and tx.operation != "validation"
            and tx.payment_id
            and tx.payment_id.move_id.state != "posted"
            and not any(child.state in ("done", "cancel") for child in tx.child_transaction_ids)
        )
        unposted.payment_id.filtered(lambda payment: payment.state != "canceled").action_cancel()
        unposted.payment_id = False
        super()._post_process()
        for tx in fortis_txs.filtered("fortis_tokenize_pending"):
            tx.fortis_tokenize_pending = False
            if tx.tokenize and not tx.token_id and tx.state in ("authorized", "done"):
                tx._tokenize({"id": tx.provider_reference})
        if any(tx._fortis_needs_level3() for tx in fortis_txs):
            self.env.ref("payment_fortis.cron_fortis_send_level3")._trigger()

    def _fortis_try_lock(self):
        """Lock the transaction row for this request; False when another request holds it."""
        self.ensure_one()
        self.env.cr.execute(
            """
                SELECT id
                  FROM payment_transaction
                 WHERE id = %s
                   FOR NO KEY UPDATE SKIP LOCKED
            """,
            [self.id],
        )
        return bool(self.env.cr.fetchone())

    def _fortis_lock_rows(self):
        """Wait for any other worker post-processing these transactions.

        The cron and the status poll can post-process the same transaction at
        once. The Fortis token is created outside the database transaction, and
        the order confirmation e-mail turns a later serialization error into a
        rendering error that the status poll does not retry. The second worker
        therefore fails here, before any work, with a serialization error that
        both callers roll back and retry.
        """
        if not self:
            return
        self.env.cr.execute(
            """
                SELECT id
                  FROM payment_transaction
                 WHERE id IN %s
              ORDER BY id
                   FOR NO KEY UPDATE
            """,
            [tuple(self.ids)],
        )

    def _fortis_trigger_post_processing(self):
        """Let the post-processing cron confirm orders and payments."""
        if self.filtered(lambda tx: tx.state in ("authorized", "done") and not tx.is_post_processed):
            self.env.ref("payment.cron_post_process_payment_tx")._trigger()

    # === REQUESTS === #

    def _send_payment_request(self):
        super()._send_payment_request()
        if self.provider_code != "fortis":
            return
        if not self.token_id:
            raise ValidationError(
                _("No payment token found for this transaction.")
            )
        endpoint = self.provider_id._fortis_get_transaction_endpoint(
            self.payment_method_code, operation=self.operation
        )
        payload = self.provider_id._fortis_prepare_transaction_payload(
            self, account_vault_id=self.token_id.provider_ref
        )
        res = self.provider_id._fortis_make_request(
            endpoint, payload=payload, method="POST"
        )
        self._process("fortis", res.get("data", {}))
        self._fortis_trigger_post_processing()

    def _fortis_find_source_provider_reference(self):
        self.ensure_one()
        tx_ref = self.provider_reference
        parent = self.source_transaction_id
        visited = {self.id}
        while not tx_ref and parent and parent.id not in visited:
            visited.add(parent.id)
            tx_ref = parent.provider_reference
            parent = parent.source_transaction_id
        if not tx_ref:
            raise ValidationError(
                _("No Fortis transaction reference found for this operation.")
            )
        return tx_ref

    def _send_capture_request(self):
        super()._send_capture_request()
        if self.provider_code != "fortis":
            return
        if self.payment_method_code == "ach_direct_debit":
            raise ValidationError(
                _(
                    "ACH Direct Debit transactions cannot be captured. ACH transactions "
                    "are direct debits and do not support manual authorization capture."
                )
            )
        tx_ref = self._fortis_find_source_provider_reference()
        endpoint = f"/v1/transactions/{utils.quote_path_id(tx_ref)}/auth-complete"
        payload = {
            "transaction_amount": payment_utils.to_minor_currency_units(
                self.amount, self.currency_id
            ),
        }
        res = self.provider_id._fortis_make_request(
            endpoint, payload=payload, method="PATCH"
        )
        self._process("fortis", res.get("data", {}))
        self._fortis_trigger_post_processing()

    def _send_void_request(self):
        super()._send_void_request()
        if self.provider_code != "fortis":
            return
        tx_ref = self._fortis_find_source_provider_reference()
        payload = {
            "description": utils.sanitize(self.reference or "Void", "description"),
        }
        data = None
        void_error = None
        try:
            res = self.provider_id._fortis_make_request(
                f"/v1/transactions/{utils.quote_path_id(tx_ref)}/void",
                payload=payload,
                method="PUT",
            )
            data = res.get("data") if isinstance(res, dict) else None
        except ValidationError as e:
            void_error = e

        if not self._fortis_is_voided(data):
            data = self.provider_id._fortis_fetch_transaction(tx_ref)
            if not self._fortis_is_voided(data):
                raise void_error or ValidationError(
                    _("Fortis did not confirm the void of transaction %s.", tx_ref)
                )
        self.with_context(payment_void_action=True)._process("fortis", data)

    @staticmethod
    def _fortis_is_voided(data):
        return isinstance(data, dict) and (
            utils.status_code_of(data) == const.STATUS_VOIDED or bool(data.get("is_voided"))
        )

    def _send_refund_request(self):
        super()._send_refund_request()
        if self.provider_code != "fortis":
            return
        is_ach = self.payment_method_code == "ach_direct_debit"
        endpoint = (
            "/v1/transactions/ach/refund/prev-trxn"
            if is_ach
            else "/v1/transactions/cc/refund/prev-trxn"
        )
        tx_ref = self._fortis_find_source_provider_reference()
        reference = self.reference or "Refund"
        payload = {
            "previous_transaction_id": tx_ref,
            "transaction_amount": payment_utils.to_minor_currency_units(
                abs(self.amount), self.currency_id
            ),
            "currency_code": self.currency_id.name,
            "description": utils.sanitize(reference, "description"),
            "order_number": utils.sanitize(reference, "order_number"),
        }
        # The refund inherits the contact of the original charge; the stored
        # ID is sent without syncing the contact again.
        contact_id = self.provider_id._fortis_stored_contact_id(self.partner_id)
        if contact_id:
            payload["contact_id"] = contact_id
        if self.partner_email:
            payload["notification_email_address"] = self.partner_email

        res = self.provider_id._fortis_make_request(
            endpoint, payload=payload, method="POST"
        )
        self._process("fortis", res.get("data", {}))
        # The credit-note wizard links its own `account.payment` to the refund.
        if not self.env.context.get("fortis_skip_post_process"):
            self._fortis_trigger_post_processing()

    def _fortis_refundable_amount(self):
        """Amount of this transaction that has not been refunded yet."""
        self.ensure_one()
        refunded = sum(
            abs(child.amount)
            for child in self.child_transaction_ids
            if child.operation == "refund" and child.state not in ("error", "cancel")
        )
        return max(0.0, self.currency_id.round(self.amount - refunded))

    # === STATUS === #

    def _fortis_target_state(self, status_code, payment_data):
        """Map a Fortis status code to the Odoo state it leads to.

        `chargeback` means the money was returned after the transaction was
        settled; the state is kept and accounting is alerted.
        """
        self.ensure_one()
        if status_code == const.STATUS_VOIDED or payment_data.get("is_voided"):
            return "cancel"
        if status_code == const.STATUS_AUTH_ONLY:
            return "authorized"
        if status_code == const.STATUS_SALE_APPROVED:
            if (
                self.provider_id.capture_manually
                and self.payment_method_code != "ach_direct_debit"
                and not self.source_transaction_id
                and self.state not in ("authorized", "done")
            ):
                return "authorized"
            return "done"
        if status_code == const.STATUS_REFUNDED:
            return "done" if self.operation == "refund" else "pending"
        if status_code in const.STATUS_ACH_PENDING:
            return "pending"
        if status_code == const.STATUS_ACH_SETTLED:
            return "done"
        if status_code == const.STATUS_CHARGED_BACK:
            return "chargeback"
        if status_code == const.STATUS_DECLINED and self.state == "done":
            return "chargeback"
        return "error"

    def _fortis_is_notification_already_processed(self, payment_data):
        self.ensure_one()
        if self.operation == "validation" and payment_data.get("fortis_token"):
            return (
                self.provider_reference == payment_data["fortis_token"].get("id")
                and self.state == "done"
            )
        provider_reference = payment_data.get("id")
        if not provider_reference or self.provider_reference != provider_reference:
            return False
        status_code = utils.status_code_of(payment_data)
        target_state = self._fortis_target_state(status_code, payment_data)
        if target_state == "chargeback":
            return self.fortis_status_code == str(status_code)
        return self.state == target_state

    def _extract_amount_data(self, payment_data):
        if self.provider_code != "fortis":
            return super()._extract_amount_data(payment_data)

        status_code = utils.status_code_of(payment_data)
        if (
            status_code == const.STATUS_VOIDED
            or payment_data.get("is_voided")
            or self.env.context.get("payment_void_action")
            or self.operation == "validation"
        ):
            return None

        amount = utils.parse_amount(
            payment_data.get("transaction_amount") or payment_data.get("amount")
        )
        currency_code = utils.parse_currency(
            payment_data.get("currency_code") or payment_data.get("currency")
        )
        if amount is None or not currency_code:
            raise ValidationError(_(
                "Fortis returned no amount or currency for transaction %s.",
                self.reference,
            ))
        return {
            "amount": amount,
            "currency_code": currency_code,
            "precision_digits": 2,
        }

    def _apply_updates(self, payment_data):
        if self.provider_code != "fortis":
            return super()._apply_updates(payment_data)

        token_data = payment_data.get("fortis_token")
        if self.operation == "validation" and token_data:
            self.provider_reference = token_data.get("id")
            self._set_done(extra_allowed_states=("done",))
            return

        provider_reference = payment_data.get("id")
        if provider_reference:
            self.provider_reference = provider_reference
            if not self.source_transaction_id:
                self.fortis_charge_id = provider_reference
        if payment_data.get("account_type"):
            self.fortis_account_type = payment_data["account_type"]

        status_code = utils.status_code_of(payment_data)
        target_state = self._fortis_target_state(status_code, payment_data)
        previous_status = self.fortis_status_code
        if status_code:
            self.fortis_status_code = str(status_code)

        if target_state == "authorized":
            self._set_authorized(extra_allowed_states=("authorized",))
        elif target_state == "pending":
            self._set_pending(extra_allowed_states=("pending",))
        elif target_state == "done":
            self._set_done(extra_allowed_states=("done",))
        elif target_state == "cancel":
            self._set_canceled(extra_allowed_states=("cancel", "authorized", "done", "error"))
        elif target_state == "chargeback":
            if previous_status != str(status_code):
                self._fortis_handle_chargeback(status_code, payment_data)
        else:
            was_posted = self.operation == "refund" and self.state in ("pending", "done")
            verbiage = payment_data.get("verbiage") or payment_data.get(
                "response_message"
            )
            if previous_status != str(status_code):
                reason = verbiage or payment_data.get("reason_code_id") or status_code
                _logger.info("Fortis declined %s: %s", self.reference, reason)
                self._log_message_on_linked_documents(_(
                    "Fortis declined transaction %(ref)s: %(reason)s",
                    ref=self.reference,
                    reason=reason,
                ))
            # The shopper sees this message; the Fortis reason is for staff only.
            self._set_error(
                _("The payment was declined. Please check your details or use another payment method."),
                extra_allowed_states=("error",),
            )
            if was_posted and self.payment_id and previous_status != str(status_code):
                self._fortis_alert(
                    _(
                        "Fortis declined refund %(ref)s (status %(code)s) after the "
                        "refund payment was posted in Odoo. The customer has not "
                        "received the money; please review the credit note.",
                        ref=self.reference,
                        code=status_code,
                    )
                )

    def _fortis_handle_chargeback(self, status_code, payment_data):
        self.ensure_one()
        if status_code == const.STATUS_CHARGED_BACK:
            event = _("charged back")
        else:
            event = _("returned or declined after approval")
        if self.operation == "refund":
            message = _(
                "Fortis reported that refund %(ref)s was %(event)s (status %(code)s) "
                "after the refund payment was posted in Odoo. The customer may not "
                "have received the money; please review the credit note.",
                ref=self.reference, event=event, code=status_code,
            )
        else:
            message = _(
                "Fortis reported that transaction %(ref)s was %(event)s (status "
                "%(code)s). The payment in Odoo is unchanged; please review it.",
                ref=self.reference, event=event, code=status_code,
            )
        self._fortis_alert(message)

    def _fortis_alert_documents(self):
        """Documents that receive Fortis alerts: credit notes and the payment for
        refunds, the orders, invoices and payment otherwise."""
        self.ensure_one()
        documents = []
        if self.operation == "refund":
            documents.extend(self.payment_id.reconciled_invoice_ids)
            documents.extend(self.invoice_ids)
            documents.extend(self.payment_id)
        else:
            documents.extend(self.sale_order_ids)
            documents.extend(self.invoice_ids)
            documents.extend(self.payment_id)
        unique = []
        for document in documents:
            if document not in unique:
                unique.append(document)
        return unique

    def _fortis_alert_user(self):
        self.ensure_one()
        user = self.sale_order_ids.user_id[:1] or self.invoice_ids.invoice_user_id[:1]
        if not user:
            group = self.env.ref("account.group_account_manager", raise_if_not_found=False)
            user = group and group.sudo().all_user_ids.filtered(
                lambda u: u.active and not u.share
            )[:1]
        return user or self.env.ref("base.user_admin", raise_if_not_found=False)

    def _fortis_alert(self, message):
        """Log, post on the linked documents and schedule an activity for accounting."""
        self.ensure_one()
        _logger.warning("Fortis alert for %s: %s", self.reference, message)
        documents = self._fortis_alert_documents()
        for document in documents:
            document.sudo().message_post(body=message)
        if not documents:
            return
        user = self._fortis_alert_user()
        documents[0].sudo().activity_schedule(
            "mail.mail_activity_data_todo",
            summary=_("Fortis: review payment %s", self.reference),
            note=message,
            user_id=user.id if user else self.env.uid,
        )

    # === BINDING CHECKS (confirm route) === #

    def _fortis_binding_error(self, fortis_data, not_before):
        """Return why `fortis_data` cannot be bound to this transaction, or None.

        Fields that Fortis does not return are not checked.
        """
        self.ensure_one()
        provider = self.provider_id
        fortis_id = fortis_data.get("id")
        if self.provider_reference and self.provider_reference != fortis_id:
            return "bound"
        if self.sudo().search_count([
            ("provider_code", "=", "fortis"),
            ("provider_reference", "=", fortis_id),
            ("id", "!=", self.id),
        ], limit=1):
            return "bound"
        location_id = fortis_data.get("location_id")
        if location_id and location_id != provider._fortis_location_id():
            return "location"
        # Method-specific: a MOTO card charge must use the MOTO card product, not
        # an ACH product (even when MOTO ACH falls back to the e-commerce ACH ID).
        product_id = (fortis_data.get("product_transaction_id") or "").strip()
        if product_id and product_id != provider._fortis_expected_product_id(
            self.payment_method_code, provider._fortis_is_moto(tx=self),
        ):
            return "product"
        contact_id = fortis_data.get("contact_id")
        partner_contact_id = self.partner_id.fortis_contact_id
        if contact_id and partner_contact_id and contact_id != partner_contact_id:
            return "contact"
        created = utils.parse_timestamp(fortis_data.get("created_ts"))
        tolerance = timedelta(seconds=const.CREATED_TS_TOLERANCE_SECONDS)
        if created and not_before and created < not_before - tolerance:
            return "too_old"
        return None

    def _fortis_token_binding_error(self, token_data, not_before):
        """Return why the Fortis token cannot be saved for this transaction, or None."""
        self.ensure_one()
        provider = self.provider_id
        token_id = token_data.get("id")
        if self.env["payment.token"].sudo().with_context(active_test=False).search_count([
            ("provider_id.code", "=", "fortis"),
            ("provider_ref", "=", token_id),
        ], limit=1):
            return "bound"
        location_id = token_data.get("location_id")
        if location_id and location_id != provider._fortis_location_id():
            return "location"
        contact_id = token_data.get("contact_id")
        partner_contact_id = self.partner_id.fortis_contact_id
        if contact_id and contact_id != partner_contact_id:
            return "contact"
        created = utils.parse_timestamp(token_data.get("created_ts"))
        tolerance = timedelta(seconds=const.CREATED_TS_TOLERANCE_SECONDS)
        if created and not_before and created < not_before - tolerance:
            return "too_old"
        return None

    def _fortis_amount_error(self, fortis_data):
        """Return `amount` or `currency` when the charge does not match this transaction."""
        self.ensure_one()
        amount = utils.parse_amount(
            fortis_data.get("transaction_amount") or fortis_data.get("amount")
        )
        if amount is None or abs(amount - abs(self.amount)) > 0.01:
            return "amount"
        currency = utils.parse_currency(fortis_data.get("currency_code"))
        if currency and currency != self.currency_id.name:
            return "currency"
        return None

    # === LEVEL 3 === #

    def _fortis_needs_level3(self):
        self.ensure_one()
        return bool(
            self.provider_code == "fortis"
            and self.state == "done"
            and self.operation not in ("refund", "validation")
            and self.payment_method_code != "ach_direct_debit"
            and self.provider_id.fortis_enable_level_3
            and self.provider_reference
            and not self.fortis_level3_sent
            and not self.fortis_level3_skip_reason
        )

    @api.model
    def _cron_fortis_send_level3(self, limit=100):
        """Send Level 3 data for confirmed card transactions, outside user requests."""
        txs = self.sudo().search([
            ("provider_code", "=", "fortis"),
            ("state", "=", "done"),
            ("operation", "not in", ("refund", "validation")),
            ("payment_method_code", "!=", "ach_direct_debit"),
            ("provider_reference", "!=", False),
            ("fortis_level3_sent", "=", False),
            ("fortis_level3_skip_reason", "=", False),
            ("provider_id.fortis_enable_level_3", "=", True),
            ("last_state_change", ">=", fields.Datetime.now() - timedelta(days=const.LEVEL3_MAX_AGE_DAYS)),
        ], limit=limit)
        for tx in txs:
            try:
                with self.env.cr.savepoint():
                    tx._fortis_send_level3_data()
            except ValidationError as e:
                cause = e.__cause__
                if isinstance(cause, FortisError) and cause.status_code:
                    tx.fortis_level3_skip_reason = _("Fortis rejected the Level 3 data.")
                    _logger.warning("Fortis rejected the Level 3 data of %s.", tx.reference)
                else:
                    _logger.warning("Level 3 data of %s not sent; retrying later.", tx.reference)

    def _fortis_level3_brand(self):
        """Return `visa`, `master-card` or None when Level 3 is not supported for the card."""
        self.ensure_one()
        account_type = (self.fortis_account_type or "").lower()
        if "visa" in account_type:
            return "visa"
        if any(brand in account_type for brand in ("mc", "master")):
            return "master-card"
        return None

    def _fortis_level3_lines(self):
        """Return `(line_type, lines)` of the orders or invoices paid by this transaction."""
        self.ensure_one()
        source = self.source_transaction_id
        orders = self.sale_order_ids or source.sale_order_ids
        if orders:
            return "sale_order", orders.order_line.filtered(
                lambda line: line.product_id and not line.display_type
            )
        invoices = self.invoice_ids or source.invoice_ids
        return "invoice", invoices.invoice_line_ids.filtered(
            lambda line: line.product_id and line.display_type == "product"
        )

    @staticmethod
    def _fortis_attribute_codes(products, attribute_names):
        """Map product ID to the value of the first attribute named in `attribute_names`."""
        values = products.product_template_attribute_value_ids.filtered(
            lambda v: v.attribute_id.name.strip().lower() in attribute_names
        )
        codes = {}
        for product in products:
            value = (values & product.product_template_attribute_value_ids)[:1]
            if value and value.name.strip():
                codes[product.id] = value.name.strip()
        return codes

    def _fortis_level3_codes(self, products):
        """Commodity and unit codes per product ID, read once for all lines."""
        commodity_attributes = self._fortis_attribute_codes(products, COMMODITY_ATTRIBUTE_NAMES)
        unit_attributes = self._fortis_attribute_codes(products, UNIT_ATTRIBUTE_NAMES)
        has_unspsc = "unspsc_code_id" in products._fields
        default_commodity = (self.provider_id.fortis_level3_commodity_code or "").strip()
        codes = {}
        for product in products:
            commodity = (
                (product.fortis_commodity_code or "").strip()
                or commodity_attributes.get(product.id)
                or (has_unspsc and product.unspsc_code_id.code)
                or default_commodity
            )
            unit = (product.fortis_unit_code or unit_attributes.get(product.id) or "").strip().upper()
            codes[product.id] = (
                utils.sanitize(commodity, "level3_commodity_code") if commodity else None,
                unit if 2 <= len(unit) <= 3 else None,
            )
        return codes

    @staticmethod
    def _fortis_uom_unit_code(uom):
        uom_name = (uom.name or "").lower()
        if "hour" in uom_name:
            return "HUR"
        if "day" in uom_name:
            return "DAY"
        if "kg" in uom_name or "kilogram" in uom_name:
            return "KGM"
        if "gram" in uom_name or uom_name == "g":
            return "GRM"
        if "liter" in uom_name or "litre" in uom_name or uom_name == "l":
            return "LTR"
        if "meter" in uom_name or "metre" in uom_name or uom_name == "m":
            return "MTR"
        return "EA"

    @staticmethod
    def _fortis_get_tax_type(taxes, tax_amount):
        """Return the Mastercard `tax_type_id` and `tax_type_applied` of `taxes`.

        Uses the codes configured on the taxes; otherwise the generic sales tax
        codes (`01`/`0001`), or `00`/`0000` when no tax applies.
        """
        configured = taxes.filtered("fortis_tax_type_id")[:1]
        if configured:
            return (
                configured.fortis_tax_type_id.zfill(2)[:2],
                (configured.fortis_tax_type_applied or configured.fortis_tax_type_id).zfill(4)[:4],
            )
        if tax_amount > 0:
            return "01", "0001"
        return "00", "0000"

    @staticmethod
    def _fortis_scale_tax_rate(rate):
        """Fortis expects the tax rate as an integer: 8.25 % is sent as 825."""
        return int(round(abs(rate or 0.0) * 100))

    def _fortis_build_level3_line_item(self, line_type, line, codes):
        product = line.product_id
        commodity_code, unit_code = codes[product.id]
        currency = self.currency_id
        description = utils.sanitize(
            (line.name or product.name or "").split("\n")[0], "level3_description"
        ) or "Item"
        product_code = utils.sanitize(
            product.default_code or str(product.id), "level3_product_code"
        )
        if line_type == "sale_order":
            quantity = line.product_uom_qty
            tax_amount = line.price_tax
        else:
            quantity = line.quantity
            tax_amount = line.price_total - line.price_subtotal
        taxes = line.tax_ids
        discount_amount = line.discount * line.price_unit * quantity / 100.0 if line.discount else 0.0
        tax_rate = sum(taxes.mapped("amount"))
        unit_cost = payment_utils.to_minor_currency_units(line.price_unit, currency)
        tax_amount_minor = abs(payment_utils.to_minor_currency_units(tax_amount, currency))
        tax_type_id, tax_type_applied = self._fortis_get_tax_type(taxes, tax_amount_minor)
        item = {
            "description": description,
            "product_code": product_code,
            "commodity_code": commodity_code,
            "quantity": round(float(abs(quantity)), 4) if quantity else 1.0,
            "unit_code": unit_code or self._fortis_uom_unit_code(line.product_uom_id),
            "unit_cost": abs(unit_cost),
            "discount_amount": abs(payment_utils.to_minor_currency_units(discount_amount, currency)),
            "tax_amount": tax_amount_minor,
            "tax_rate": self._fortis_scale_tax_rate(tax_rate),
            "tax_type_id": tax_type_id,
            "tax_type_applied": tax_type_applied,
            "debit_credit": "C" if unit_cost < 0 or line.price_subtotal < 0 else "D",
        }
        return item, tax_rate

    def _fortis_level3_freight(self, line_type, lines):
        """Subtotal of the delivery lines."""
        carrier_product_ids = set()
        if "delivery.carrier" in self.env and lines.product_id:
            carrier_product_ids = set(self.env["delivery.carrier"].sudo().search([
                ("product_id", "in", lines.product_id.ids),
            ]).product_id.ids)
        freight = 0.0
        for line in lines:
            if line_type == "sale_order":
                is_delivery = "is_delivery" in line._fields and line.is_delivery
            else:
                is_delivery = any(
                    "is_delivery" in sale_line._fields and sale_line.is_delivery
                    for sale_line in line.sale_line_ids
                )
            if is_delivery or line.product_id.id in carrier_product_ids:
                freight += line.price_subtotal
        return freight

    def _fortis_send_level3_data(self):
        """Send Level 3 data once for this transaction (`fortis_level3_sent`).

        When the data cannot be valid for Fortis, nothing is sent and the
        reason is stored in `fortis_level3_skip_reason`.
        """
        self.ensure_one()
        transaction_id = self.provider_reference
        if not transaction_id or self.fortis_level3_sent or self.fortis_level3_skip_reason:
            return

        brand = self._fortis_level3_brand()
        if not brand:
            self.fortis_level3_skip_reason = _("Card brand not supported for Level 3.")
            return
        line_type, lines = self._fortis_level3_lines()
        if not lines:
            self.fortis_level3_skip_reason = _("No product lines.")
            return
        quantity_field = "product_uom_qty" if line_type == "sale_order" else "quantity"
        if any(abs(line[quantity_field]) > const.LEVEL3_MAX_QUANTITY for line in lines):
            self.fortis_level3_skip_reason = _("A line quantity exceeds the Fortis limit.")
            return
        codes = self._fortis_level3_codes(lines.product_id)
        if any(commodity is None for commodity, _unit in codes.values()):
            self.fortis_level3_skip_reason = _("A product has no commodity code.")
            return

        line_items = []
        total_tax_rate = 0.0
        for line in lines:
            item, tax_rate = self._fortis_build_level3_line_item(line_type, line, codes)
            total_tax_rate = max(total_tax_rate, tax_rate)
            line_items.append(item)

        documents = lines.order_id if line_type == "sale_order" else lines.move_id
        total_tax = sum(documents.mapped("amount_tax"))
        shipping_partner = documents[:1].partner_shipping_id or self.partner_id
        freight_amount = self._fortis_level3_freight(line_type, lines)
        currency = self.currency_id

        level3_data = {
            "sales_tax": payment_utils.to_minor_currency_units(max(0.0, total_tax), currency),
            "tax_amount": payment_utils.to_minor_currency_units(max(0.0, total_tax), currency),
            "tax_exempt": "0" if total_tax > 0 else "1",
            "freight_amount": payment_utils.to_minor_currency_units(max(0.0, freight_amount), currency),
        }
        country_code = (shipping_partner.country_id.code or self.partner_id.country_id.code or "").upper()
        if country_code in const.COUNTRY_NUMERIC_CODES:
            level3_data["destination_country_code"] = const.COUNTRY_NUMERIC_CODES[country_code]
        zip_from = utils.clean_postal_code(self.provider_id.company_id.zip)
        if zip_from:
            level3_data["shipfrom_zip_code"] = zip_from
        zip_to = utils.clean_postal_code(shipping_partner.zip or self.partner_id.zip)
        if zip_to:
            level3_data["shipto_zip_code"] = zip_to

        quoted_id = utils.quote_path_id(transaction_id)
        if brand == "master-card":
            payload = {
                "level3_data": {
                    **level3_data,
                    "line_items": [
                        {k: v for k, v in item.items() if k != "commodity_code"}
                        for item in line_items[:const.LEVEL3_MAX_MASTERCARD_LINES]
                    ],
                }
            }
        else:
            visa_data = {
                **level3_data,
                "order_date": (self.create_date or fields.Datetime.now()).strftime("%y%m%d"),
                "tax_rate": self._fortis_scale_tax_rate(total_tax_rate),
                "line_items": [
                    {
                        **{
                            k: v
                            for k, v in item.items()
                            if k not in ("tax_type_id", "tax_type_applied", "debit_credit")
                        },
                        "other_tax_amount": 0,
                    }
                    for item in line_items[:const.LEVEL3_MAX_VISA_LINES]
                ],
            }
            vat_values = (
                ("customer_vat_registration", self.partner_id.vat),
                ("merchant_vat_registration", self.provider_id.company_id.vat),
                ("unique_vat_ref_number", self.reference),
            )
            for key, value in vat_values:
                cleaned = utils.sanitize("".join(c for c in (value or "") if c.isalnum()), key)
                if cleaned:
                    visa_data[key] = cleaned
            payload = {"level3_data": visa_data}

        self.provider_id._fortis_make_request(
            f"/v1/transactions/{quoted_id}/level3/{brand}",
            payload=payload,
            method="POST",
            log_error=False,
        )
        self.fortis_level3_sent = True

    # === TOKENS === #

    def _tokenize(self, payment_data):
        if self.provider_code == "fortis":
            if self.env.context.get("fortis_defer_tokenize") and self.operation != "validation":
                self.fortis_tokenize_pending = True
                return None
            payment_data = self._fortis_ensure_account_vault(payment_data)
        return super()._tokenize(payment_data)

    def _fortis_token_title(self):
        self.ensure_one()
        first_name = (self.partner_id.name or "").strip().split(" ")[0]
        if first_name:
            return utils.sanitize(first_name, "token_title")
        if self.payment_method_code == "ach_direct_debit":
            return _("Saved account")
        return _("Saved card")

    def _fortis_ensure_account_vault(self, payment_data):
        """Create a Fortis token only when the shopper asked to save.

        `save_account` on the Elements intention vaults every sale. That flag is
        omitted. When `tokenize` is set, Fortis stores the account from the
        completed transaction via POST /v1/tokens/previous-transaction.
        """
        self.ensure_one()
        data = dict(payment_data or {})
        if not self.tokenize or self.operation == "validation":
            return data
        if self._fortis_token_reference(data):
            return data
        transaction_id = data.get("id")
        if not transaction_id:
            return data

        payload = {
            "location_id": self.provider_id._fortis_location_id(),
            "previous_transaction_id": transaction_id,
            "title": self._fortis_token_title(),
        }
        contact_id = (
            self.provider_id._fortis_stored_contact_id(self.partner_id)
            or self.provider_id._fortis_get_or_create_contact(self.partner_id)
        )
        if contact_id:
            payload["contact_id"] = contact_id
        try:
            res = self.provider_id._fortis_make_request(
                "/v1/tokens/previous-transaction",
                payload=payload,
                method="POST",
            )
        except ValidationError:
            _logger.warning("Fortis token was not created for %s.", self.reference)
            self._fortis_notify_token_failure()
            return data

        token = res.get("data") if isinstance(res, dict) else None
        if isinstance(token, dict) and token.get("id"):
            data["account_vault_id"] = token["id"]
            data["account_vault"] = token
            if token.get("last_four") and not data.get("last_four"):
                data["last_four"] = token["last_four"]
        else:
            self._fortis_notify_token_failure()
        return data

    def _fortis_notify_token_failure(self):
        self.ensure_one()
        message = _(
            "Your payment was successful, but your payment method could not be "
            "saved. You can save it later from your account."
        )
        self.state_message = message
        self._log_message_on_linked_documents(
            _("Fortis could not save the payment method of transaction %s.", self.reference)
        )

    def _fortis_token_reference(self, payment_data):
        vault = payment_data.get("account_vault") or {}
        return (
            vault.get("id")
            or payment_data.get("account_vault_id")
            or payment_data.get("token_id")
        )

    def _extract_token_values(self, payment_data):
        if self.provider_code != "fortis":
            return super()._extract_token_values(payment_data)
        vault = payment_data.get("fortis_token") or payment_data.get("account_vault") or {}
        provider_ref = vault.get("id") if payment_data.get("fortis_token") else (
            self._fortis_token_reference(payment_data)
        )
        if not provider_ref:
            return {}
        last_four = vault.get("last_four") or payment_data.get("last_four")
        payment_details = (
            vault.get("account_number_masked")
            or payment_data.get("account_number_masked")
            or (f"•••• {last_four}" if last_four else None)
        )
        return {
            "payment_details": payment_details,
            "provider_ref": provider_ref,
            "fortis_is_moto": self.fortis_is_moto and self.operation != "validation",
        }

    # === LOOKUP === #

    @api.model
    def _search_by_reference(self, provider_code, payment_data):
        """Find the transaction by the Fortis ID bound to it; posted references are not trusted."""
        if provider_code != "fortis":
            return super()._search_by_reference(provider_code, payment_data)

        tx_id = utils.validate_fortis_id(payment_data.get("id"))
        tx = self.env["payment.transaction"]
        if tx_id:
            tx = self.search([
                ("provider_reference", "=", tx_id),
                ("provider_code", "=", "fortis"),
            ], order="id desc", limit=1)
        if not tx:
            _logger.warning("No Fortis transaction found for ID %s.", tx_id)
        return tx

    # === RECONCILIATION === #

    def _fortis_refresh_from_fortis(self):
        """Re-read the status from Fortis and apply it; return True when it changed."""
        self.ensure_one()
        self.fortis_last_check = fields.Datetime.now()
        data = self.provider_id._fortis_fetch_transaction(self.provider_reference)
        if not data or self._fortis_is_notification_already_processed(data):
            return False
        if not self._fortis_try_lock():
            return False
        self._process("fortis", data)
        return True

    @api.model
    def _cron_fortis_reconcile_pending(self, limit=200):
        """Apply the Fortis status of transactions still waiting in Odoo.

        Covers ACH settlement (131–133 to 134) when a postback was lost, and
        transactions bound by the confirm route whose processing did not finish.
        Status reads are retried here (GET only), never in user requests.
        """
        now = fields.Datetime.now()
        txs = self.sudo().with_context(fortis_retry=True).search([
            ("provider_code", "=", "fortis"),
            ("state", "in", ("draft", "pending")),
            ("operation", "!=", "validation"),
            ("provider_reference", "!=", False),
            ("last_state_change", "<=", now - timedelta(minutes=30)),
            ("create_date", ">=", now - timedelta(days=30)),
        ], order="fortis_last_check asc, id asc", limit=limit)
        updated = False
        for tx in txs:
            try:
                with self.env.cr.savepoint():
                    updated |= tx._fortis_refresh_from_fortis()
            except ValidationError:
                _logger.warning("Fortis status check failed for %s.", tx.reference)
        if updated:
            self.env.ref("payment.cron_post_process_payment_tx")._trigger()

    @api.model
    def _fortis_review_ach_settlements(self, provider, days=60):
        """Return ACH transactions marked done whose Fortis status is not settled (134).

        The states are not changed; the result is for accounting to review.
        """
        txs = self.sudo().search([
            ("provider_id", "=", provider.id),
            ("payment_method_code", "=", "ach_direct_debit"),
            ("state", "=", "done"),
            ("operation", "!=", "validation"),
            ("provider_reference", "!=", False),
            ("create_date", ">=", fields.Datetime.now() - timedelta(days=days)),
        ])
        not_settled = self.browse()
        for tx in txs:
            data = provider._fortis_fetch_transaction(tx.provider_reference)
            status_code = utils.status_code_of(data or {})
            tx.write({
                "fortis_status_code": str(status_code) if status_code else tx.fortis_status_code,
                "fortis_last_check": fields.Datetime.now(),
            })
            if status_code != const.STATUS_ACH_SETTLED:
                not_settled |= tx
        return not_settled
