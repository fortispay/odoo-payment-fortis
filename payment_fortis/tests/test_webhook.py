import base64
import json

from odoo.tests import tagged

from .common import FortisHttpCommon, new_fortis_id


@tagged("post_install", "-at_install")
class TestWebhook(FortisHttpCommon):
    """Fortis postbacks are untrusted notifications: only a re-fetch from Fortis changes a transaction."""

    def test_legacy_webhook_url_without_credentials_is_refused(self):
        tx = self._new_transaction()
        response = self.url_open("/payment/fortis/webhook", json={"data": {"id": "x", "reference": tx.reference, "status_code": 101}})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(tx.state, "draft")

    def test_webhook_with_wrong_url_token_is_refused(self):
        self.assertEqual(self._post_webhook({"data": {"id": new_fortis_id()}}, token="wrong-token").status_code, 403)

    def test_webhook_for_a_non_fortis_provider_is_refused(self):
        response = self._post_webhook({"data": {"id": new_fortis_id()}}, provider=self.dummy_provider, token=self.provider.fortis_webhook_url_token)
        self.assertEqual(response.status_code, 403)

    def test_webhook_for_unknown_fortis_id_changes_nothing(self):
        """The transaction is found by Fortis id only, never by a reference posted in the body."""
        tx = self._new_transaction()
        response = self._post_webhook({"data": {"id": new_fortis_id(), "reference": tx.reference, "status_code": 101}})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(tx.state, "draft")
        self.assertFalse(self.fortis.calls, "Fortis must not be contacted for an unknown transaction")

    def test_webhook_with_invalid_id_or_body_is_rejected(self):
        self.assertEqual(self._post_webhook({"data": {"id": "x"}}).status_code, 400)
        response = self.url_open(self._webhook_url(), data="not json", headers={"Content-Type": "application/json"})
        self.assertEqual(response.status_code, 400)

    def test_webhook_sent_as_form_fields_the_way_fortis_delivers_it_is_applied(self):
        """Fortis posts type, resource and a JSON string in `data` as a form, not a JSON body."""
        fortis_id = self.fortis.charge(fortis_id=new_fortis_id(), status_code=201, is_voided=True)
        tx = self._new_transaction(provider_reference=fortis_id)
        tx._set_authorized()
        response = self.url_open(self._webhook_url(), data={
            "type": "UPDATE", "resource": "transaction", "number_of_attempts": "1",
            "data": json.dumps({"id": fortis_id, "status_id": 201}),
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(tx.state, "cancel")

    def test_webhook_form_with_unreadable_data_is_rejected(self):
        response = self.url_open(self._webhook_url(), data={"type": "UPDATE", "resource": "transaction", "data": "not json"})
        self.assertEqual(response.status_code, 400)

    def test_webhook_basic_auth_is_optional_but_must_match_when_sent(self):
        body = {"data": {"id": new_fortis_id()}}
        self.assertEqual(self._post_webhook(body).status_code, 200)
        self.assertEqual(self._post_webhook(body, headers={"Authorization": "Basic Zm9vOmJhcg=="}).status_code, 403)

    def test_webhook_can_require_basic_auth(self):
        self.provider.fortis_webhook_require_basic_auth = True
        body = {"data": {"id": new_fortis_id()}}
        self.assertEqual(self._post_webhook(body).status_code, 403)
        credentials = f"{self.provider.fortis_webhook_user}:{self.provider.fortis_webhook_secret}".encode()
        header = {"Authorization": "Basic " + base64.b64encode(credentials).decode()}
        self.assertEqual(self._post_webhook(body, headers=header).status_code, 200)

    def test_forged_status_in_webhook_body_cannot_change_a_paid_transaction(self):
        fortis_id = new_fortis_id()
        tx = self._new_transaction(provider_reference=fortis_id)
        tx._set_done()
        self._post_webhook({"data": {"id": fortis_id, "status_code": 201}})  # claims "voided"
        self.assertEqual(tx.state, "done", "state must come from Fortis, not from the posted body")

    def test_webhook_applies_the_status_fortis_reports(self):
        fortis_id = self.fortis.charge(fortis_id=new_fortis_id(), status_code=201, is_voided=True)
        tx = self._new_transaction(provider_reference=fortis_id)
        tx._set_authorized()
        self._post_webhook({"data": {"id": fortis_id}})
        self.assertEqual(tx.state, "cancel")
