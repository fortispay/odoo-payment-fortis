import logging
from datetime import timedelta

from odoo import Command, fields
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import Form, tagged

from .common import LOCATION_ID, FortisCommon, new_fortis_id

LOGGER = "odoo.addons.payment_fortis.models.payment_provider"


@tagged("post_install", "-at_install")
class TestWebhookRegistration(FortisCommon):
    """Registering the Fortis postbacks that report transaction updates to Odoo."""

    def setUp(self):
        super().setUp()
        self.env["ir.config_parameter"].set_param("web.base.url", "https://shop.example.test")

    def _register(self):
        return self.provider.action_fortis_register_webhooks()["params"]["message"]

    def _unprivileged_users(self):
        users = self.env["res.users"]
        return (
            users.create({
                "name": "Fortis Employee", "login": "fortis_employee",
                "group_ids": [Command.set([self.env.ref("base.group_user").id])],
            }),
            users.create({
                "name": "Fortis Portal", "login": "fortis_portal_user",
                "group_ids": [Command.set([self.env.ref("base.group_portal").id])],
            }),
        )

    def test_only_administrators_can_register_webhooks(self):
        for user in self._unprivileged_users():
            with self.assertRaises(AccessError, msg=user.login):
                self.provider.with_user(user).action_fortis_register_webhooks()
        self.assertFalse(self.fortis.calls, "a refused call must not reach Fortis")
        self.assertFalse(self.provider.fortis_postback_ids)
        message = self.provider.with_user(self.admin_user).action_fortis_register_webhooks()["params"]["message"]
        self.assertEqual(message.count("Registered postback"), 2)

    def test_only_administrators_can_review_ach_settlements(self):
        tx = self._new_transaction(payment_method_id=self.ach.id, provider_reference=new_fortis_id())
        tx._set_done()
        for user in self._unprivileged_users():
            with self.assertRaises(AccessError, msg=user.login):
                self.provider.with_user(user).action_fortis_review_ach_settlements()
        self.assertFalse(self.fortis.calls, "a refused call must not reach Fortis")
        action = self.provider.with_user(self.admin_user).action_fortis_review_ach_settlements()
        self.assertIn(tx.id, action["domain"][0][2])

    def test_one_postback_per_product_id_points_at_this_provider_and_carries_the_credentials(self):
        message = self._register()
        self.assertEqual(message.count("Registered postback"), 2)
        body = self.fortis.calls_to("POST", "/v1/webhooks/transaction")[0]["body"]
        self.assertEqual(body["url"], f"https://shop.example.test/payment/fortis/webhook/{self.provider.id}/{self.provider.fortis_webhook_url_token}")
        self.assertEqual((body["number_of_attempts"], body["basic_auth_username"]), (3, self.provider.fortis_webhook_user))
        self.assertEqual(len(self.provider.fortis_postback_ids), 2)

    def test_enabling_moto_registers_postbacks_for_the_moto_product_ids(self):
        self.provider.with_context(fortis_skip_webhook_sync=True).fortis_enable_moto_ecommerce = True
        message = self._register()
        self.assertEqual(message.count("Registered postback"), 4)
        self.assertEqual(len(self.provider.fortis_postback_ids), 4)

    def test_registering_again_confirms_every_stored_postback_with_fortis(self):
        self._register()
        self.fortis.calls.clear()
        message = self._register()
        self.assertEqual(message.count("is registered in Fortis"), 2)
        self.assertEqual(len(self.fortis.calls_to("PATCH", "/v1/webhooks")), 2)
        self.assertFalse(self.fortis.calls_to("POST"), "nothing is created when every postback still exists")

    def test_changed_webhook_credentials_update_the_postbacks(self):
        self._register()
        self.provider.with_context(fortis_skip_webhook_sync=True).fortis_webhook_secret = "a-new-secret-value"
        self.assertEqual(self._register().count("Updated postback"), 2)

    def test_a_postback_deleted_in_fortis_is_registered_again(self):
        self._register()
        deleted, kept = self.provider.fortis_postback_ids
        deleted_product, deleted_webhook, kept_webhook = deleted.product_transaction_id, deleted.webhook_id, kept.webhook_id
        self.fortis.missing_webhooks.add(deleted_webhook)
        message = self._register()
        self.assertIn(f"The postback for product {deleted_product} no longer exists in Fortis", message)
        self.assertEqual(message.count("Registered postback"), 1)
        webhook_ids = self.provider.fortis_postback_ids.mapped("webhook_id")
        self.assertEqual(len(webhook_ids), 2)
        self.assertNotIn(deleted_webhook, webhook_ids)
        self.assertIn(kept_webhook, webhook_ids)

    def test_a_row_for_a_postback_removed_in_the_fortis_portal_can_be_removed_from_the_form(self):
        self._register()
        stale_webhook = self.provider.fortis_postback_ids[0].webhook_id
        self.fortis.missing_webhooks.add(stale_webhook)
        self.fortis.calls.clear()
        with Form(self.provider) as form:
            form.fortis_postback_ids.remove(index=0)
        self.assertEqual(len(self.provider.fortis_postback_ids), 1)
        self.assertNotIn(stale_webhook, self.provider.fortis_postback_ids.mapped("webhook_id"))
        self.assertFalse(self.fortis.calls, "removing a row only forgets it in Odoo")

    def test_saving_settings_does_not_check_unchanged_postbacks_with_fortis(self):
        self._register()
        self.fortis.calls.clear()
        self.assertEqual(self.provider._fortis_sync_webhooks(), [])
        self.assertFalse(self.fortis.calls)

    def test_a_stored_postback_can_be_removed_from_the_form_without_calling_fortis(self):
        self._register()
        self.fortis.calls.clear()
        with Form(self.provider) as form:
            form.fortis_postback_ids.remove(index=0)
        self.assertEqual(len(self.provider.fortis_postback_ids), 1)
        self.assertFalse(self.fortis.calls, "removing a row only forgets it in Odoo")

    def test_postbacks_of_an_environment_without_credentials_are_skipped_with_a_clear_message(self):
        self._register()
        self.provider.with_context(fortis_skip_webhook_sync=True).write({
            "state": "enabled", "fortis_sandbox_user_api_key": False,
            "fortis_user_id": "u", "fortis_user_api_key": "k", "fortis_location_id": "66ef0000aaaabbbbccccdddd",
            "fortis_cc_product_transaction_id": "66ef1111aaaabbbbccccdddd",
            "fortis_ach_product_transaction_id": "66ef2222aaaabbbbccccdddd",
        })
        self.fortis.calls.clear()
        message = self._register()
        self.assertEqual(message.count("Skipped removing the Sandbox postback"), 2)
        self.assertIn("no Sandbox credentials are configured", message)
        self.assertNotIn("Unauthorized", message)
        self.assertFalse(self.fortis.calls_to("DELETE"), "nothing can be deleted without credentials")
        self.assertEqual(message.count("Registered postback"), 2, "the active environment is still registered")

    def test_rejected_credentials_are_explained_instead_of_reported_as_unauthorized(self):
        self.fortis.unauthorized = ["POST /v1/webhooks"]
        message = self._register()
        self.assertIn("Fortis rejected the Sandbox API credentials (HTTP 401)", message)
        self.assertNotIn("Unauthorized", message)

    def test_switching_environment_replaces_the_postbacks(self):
        self._register()
        self.provider.with_context(fortis_skip_webhook_sync=True).write({
            "state": "enabled", "fortis_user_id": "u", "fortis_user_api_key": "k",
            "fortis_location_id": "66ef0000aaaabbbbccccdddd",
            "fortis_cc_product_transaction_id": "66ef1111aaaabbbbccccdddd",
            "fortis_ach_product_transaction_id": "66ef2222aaaabbbbccccdddd",
        })
        message = self._register()
        self.assertEqual((message.count("Removed postback"), message.count("Registered postback")), (2, 2))

    def test_no_postback_is_registered_for_a_site_that_is_not_public(self):
        self.env["ir.config_parameter"].set_param("web.base.url", "http://localhost:8069")
        self.assertIn("not public", self._register())
        self.assertFalse(self.fortis.calls)

    def test_saving_provider_settings_makes_no_fortis_call_inside_the_transaction(self):
        self.provider.fortis_sandbox_cc_product_transaction_id = "77ef1111aaaabbbbccccdddd"
        self.assertFalse(self.fortis.calls, "the postback sync must run after commit, not inside write()")


@tagged("post_install", "-at_install")
class TestCustomerContact(FortisCommon):
    """Odoo customers are linked to Fortis contacts only when the e-mail really matches."""

    def test_a_contact_with_another_email_is_never_adopted(self):
        email = "match@example.com"
        self.fortis.contacts = [{"id": new_fortis_id(), "location_id": LOCATION_ID, "email": "someone.else@example.com"}]
        self.assertIsNone(self.provider._fortis_find_contact_by_email(email))

    def test_a_contact_is_matched_regardless_of_letter_case(self):
        contact_id = new_fortis_id()
        self.fortis.contacts = [{"id": contact_id, "location_id": LOCATION_ID, "email": "MATCH@EXAMPLE.COM"}]
        self.assertEqual(self.provider._fortis_find_contact_by_email("match@example.com"), contact_id)

    def _contact_updates(self):
        return len(self.fortis.calls_to("PATCH", "/v1/contacts"))

    def test_a_customer_used_repeatedly_causes_no_contact_updates(self):
        partner = self._create_us_partner("Repeat Customer")
        for _ in range(5):
            self.provider._fortis_get_or_create_contact(partner)
        self.assertEqual(self._contact_updates(), 0)

    def test_a_contact_stored_by_an_older_version_is_not_overwritten_on_first_use(self):
        partner = self._create_us_partner("Older Customer")
        partner.write({"fortis_contact_id": new_fortis_id(), "fortis_contact_location_id": LOCATION_ID})
        self.provider._fortis_get_or_create_contact(partner)
        self.assertEqual(self._contact_updates(), 0)

    def test_adopting_an_existing_fortis_contact_by_email_does_not_overwrite_it(self):
        partner = self._create_us_partner("Existing Contact")
        contact_id = new_fortis_id()
        self.fortis.contacts = [{"id": contact_id, "location_id": LOCATION_ID, "email": partner.email}]
        self.assertEqual(self.provider._fortis_get_or_create_contact(partner), contact_id)
        self.assertEqual(self._contact_updates(), 0)

    def test_several_addresses_sharing_one_email_do_not_overwrite_the_shared_contact(self):
        first = self._create_us_partner("Account Holder")
        self.fortis.contacts = [{"id": new_fortis_id(), "location_id": LOCATION_ID, "email": first.email}]
        shipping = [self._create_us_partner(f"Account Holder {n}", email=first.email, street=f"{n} Shipping St") for n in range(2, 5)]
        for partner in [first] + shipping:
            self.provider._fortis_get_or_create_contact(partner)
        self.assertEqual(self._contact_updates(), 0)

    def test_a_real_profile_change_is_sent_to_fortis_exactly_once(self):
        partner = self._create_us_partner("Changing Customer")
        self.provider._fortis_get_or_create_contact(partner)
        partner.street = "500 New Street"
        for _ in range(3):
            self.provider._fortis_get_or_create_contact(partner)
        self.assertEqual(self._contact_updates(), 1)


@tagged("post_install", "-at_install")
class TestLogging(FortisCommon):
    """Request logging is off by default, redacted when on, and expires."""

    def _create_contact(self):
        self.provider._fortis_make_request("/v1/contacts", payload={"email": "jane.private@example.com", "first_name": "Jane"}, method="POST")

    def test_logging_is_off_by_default_on_a_new_provider(self):
        provider = self.env["payment.provider"].create({"name": "Second Fortis", "code": "fortis", "state": "disabled"})
        self.assertFalse(provider.fortis_enable_logging)
        self.assertFalse(provider.fortis_logging_until)

    def test_nothing_is_logged_while_logging_is_off(self):
        with self.assertNoLogs(LOGGER, logging.DEBUG):
            self._create_contact()

    def test_logged_lines_hold_only_method_path_status_and_id(self):
        self.provider.fortis_enable_logging = True
        with self.assertLogs(LOGGER, logging.DEBUG) as logs:
            self._create_contact()
        text = "\n".join(logs.output)
        self.assertIn("Fortis Request: POST /v1/contacts", text)
        for private in ("jane.private@example.com", "Jane", "key"):
            self.assertNotIn(private, text)

    def test_expired_logging_is_switched_off_by_the_scheduled_action(self):
        self.provider.write({"fortis_enable_logging": True, "fortis_logging_until": fields.Datetime.now() - timedelta(minutes=5)})
        self.env["payment.provider"]._cron_fortis_disable_expired_logging()
        self.assertFalse(self.provider.fortis_enable_logging)


@tagged("post_install", "-at_install")
class TestProviderConfiguration(FortisCommon):
    """Provider settings, access rights and data the module installs."""

    def test_invalid_fortis_ids_are_rejected_when_saving(self):
        with self.assertRaisesRegex(ValidationError, "not a valid Fortis ID"):
            self.provider.fortis_sandbox_location_id = "abc"

    def test_a_duplicated_provider_does_not_copy_credentials_or_webhook_secrets(self):
        copy = self.provider.copy()
        self.assertFalse(copy.fortis_sandbox_user_api_key)
        self.assertFalse(copy.fortis_sandbox_location_id)
        self.assertFalse(copy.fortis_sandbox_cc_product_transaction_id)
        self.assertNotEqual(copy.fortis_webhook_secret, self.provider.fortis_webhook_secret)
        self.assertNotEqual(copy.fortis_webhook_url_token, self.provider.fortis_webhook_url_token)

    def test_credentials_are_readable_by_administrators_only(self):
        with self.assertRaises(AccessError):
            self.provider.with_user(self.internal_user).read(["fortis_sandbox_user_api_key"])

    def test_the_fortis_contact_id_is_shown_on_the_partner_form_to_administrators_only(self):
        self.assertIn("fortis_contact_id", self.env["res.partner"].with_user(self.admin_user).get_view(view_type="form")["arch"])
        self.assertNotIn("fortis_contact_id", self.env["res.partner"].with_user(self.internal_user).get_view(view_type="form")["arch"])

    def _developer_id_sent(self, environment):
        self.fortis.calls.clear()
        self.provider._fortis_get_api(environment=environment).get("/v1/contacts")
        return self.fortis.calls[-1]["headers"]["developer-id"]

    def test_sandbox_calls_send_the_sandbox_developer_id(self):
        self.assertEqual(self._developer_id_sent("sandbox"), "odtest26")

    def test_production_calls_send_the_developer_id_issued_for_this_release(self):
        self.assertEqual(self._developer_id_sent("production"), "od01026")

    def test_a_provider_in_enabled_mode_uses_the_production_developer_id_and_test_mode_the_sandbox_one(self):
        self.assertEqual(self.provider._fortis_developer_id(), "odtest26")  # the test provider is in Test Mode
        self.provider.with_context(fortis_skip_webhook_sync=True).state = "enabled"
        self.assertEqual(self.provider._fortis_developer_id(), "od01026")

    def test_scheduled_actions_run_hourly(self):
        crons = self.env["ir.cron"].search([("name", "like", "Fortis:")])
        self.assertEqual(len(crons), 3)
        self.assertTrue(all(c.active and (c.interval_number, c.interval_type) == (1, "hours") for c in crons))

    def test_core_state_labels_are_not_overridden(self):
        labels = dict(self.env["payment.provider"]._fields["state"].selection)
        self.assertEqual(labels, {"disabled": "Disabled", "enabled": "Enabled", "test": "Test Mode"})

    def test_the_outbound_payment_method_comes_from_a_data_file_and_exists_once(self):
        self.assertTrue(self.env.ref("payment_fortis.account_payment_method_fortis_outbound", raise_if_not_found=False))
        self.assertEqual(self.env["account.payment.method"].search_count([("code", "=", "fortis"), ("payment_type", "=", "outbound")]), 1)

    def test_saving_a_card_during_payment_is_deferred_out_of_the_request(self):
        tx = self._new_transaction(tokenize=True, provider_reference=new_fortis_id())
        tx.with_context(fortis_defer_tokenize=True)._tokenize({"id": tx.provider_reference})
        self.assertTrue(tx.fortis_tokenize_pending)
        self.assertFalse(self.fortis.calls_to(path="/v1/tokens"))

    def test_guests_are_never_offered_card_saving(self):
        from odoo.addons.payment_fortis.controllers.main import fortis_should_tokenize
        values = dict(allow_tokenization=True, payment_method_code="card", tokenization_requested=True, operation="online_direct", flow="direct")
        self.assertFalse(fortis_should_tokenize(public_user=True, **values))
        self.assertTrue(fortis_should_tokenize(public_user=False, **values))
