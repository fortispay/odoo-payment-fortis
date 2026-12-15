from odoo.tests import tagged

from .common import FortisCommon, new_fortis_id


@tagged("post_install", "-at_install")
class TestContactData(FortisCommon):
    """Fortis rejects values outside its documented lengths and formats; it never truncates them."""

    def _contact(self, **values):
        return self.provider._fortis_prepare_contact_payload(self._create_us_partner("Test Customer", **values))

    def test_email_longer_than_64_characters_is_left_out(self):
        self.assertNotIn("email", self._contact(email="a" * 60 + "@example.com"))

    def test_city_longer_than_36_characters_is_cut_in_contact_and_billing_address(self):
        partner = self._create_us_partner("Test Customer", city="C" * 40)
        self.assertEqual(len(self.provider._fortis_prepare_contact_payload(partner)["address"]["city"]), 36)
        self.assertEqual(len(self.provider._fortis_prepare_billing_address(partner)["city"]), 36)

    def test_postal_codes_are_cleaned_to_fortis_rules(self):
        expected = {"K1A 0B1": "K1A 0B1", "12": None, "AB#12 34!": "AB12 34", "12345-6789-0000": "12345-6789"}
        got = {zip_: self.provider._fortis_prepare_billing_address(self._create_us_partner("T", zip=zip_)).get("postal_code") for zip_ in expected}
        self.assertEqual(got, expected)

    def test_street_and_names_are_cut_to_32_characters_and_a_single_name_is_a_last_name(self):
        payload = self._contact(street="S" * 50)
        self.assertEqual(len(payload["address"]["street"]), 32)
        long_name = self.provider._fortis_prepare_contact_payload(self._create_us_partner("F" * 40 + " " + "L" * 40))
        self.assertEqual((len(long_name["first_name"]), len(long_name["last_name"])), (32, 32))
        single = self.provider._fortis_prepare_contact_payload(self._create_us_partner("Cher"))
        self.assertNotIn("first_name", single)
        self.assertEqual(single["last_name"], "Cher")

    def test_only_north_american_phone_numbers_are_sent(self):
        uk = self._create_us_partner("T", country_id=self.env.ref("base.uk").id, state_id=False, phone="+44 20 7946 0958")
        self.assertNotIn("cell_phone", self.provider._fortis_prepare_contact_payload(uk))
        us = self._create_us_partner("T", phone="(415) 555-0123")
        self.assertEqual(self.provider._fortis_prepare_contact_payload(us)["cell_phone"], "4155550123")

    def test_countries_are_sent_as_iso_alpha_2_codes(self):
        for code in ("US", "CA"):
            partner = self._create_us_partner("T", country_id=self.env.ref(f"base.{code.lower()}").id, state_id=False)
            self.assertEqual(self.provider._fortis_prepare_billing_address(partner)["country"], code)


@tagged("post_install", "-at_install")
class TestPaymentData(FortisCommon):
    """Values sent when a payment, refund or saved card is created."""

    def test_saved_card_title_is_cut_to_16_characters(self):
        partner = self._create_us_partner("Wolfeschlegelsteinhausen Smith")
        tx = self._new_transaction(partner_id=partner.id, tokenize=True, provider_reference=new_fortis_id())
        tx._fortis_ensure_account_vault({"id": tx.provider_reference})
        title = self.fortis.calls_to("POST", "/v1/tokens/previous-transaction")[0]["body"]["title"]
        self.assertLessEqual(len(title), 16)

    def test_refund_order_number_is_cut_to_32_characters(self):
        source = self._new_transaction(amount=100.0, reference="long-reference-" + "X" * 40, provider_reference=new_fortis_id())
        source._set_done()
        source._refund(amount_to_refund=10.0)
        body = self.fortis.calls_to("POST", "refund")[0]["body"]
        self.assertLessEqual(len(body["order_number"]), 32)
        self.assertLessEqual(len(body["description"]), 64)

    def test_payment_order_number_and_description_respect_fortis_limits(self):
        tx = self._new_transaction(operation="offline", reference="long-reference-" + "Y" * 50)
        payload = self.provider._fortis_prepare_transaction_payload(tx, account_vault_id="token")
        self.assertLessEqual(len(payload["order_number"]), 32)
        self.assertLessEqual(len(payload["description"]), 64)

    def test_amounts_outside_what_fortis_accepts_cannot_be_paid(self):
        message = "This amount cannot be paid with Fortis. Please choose another payment method."
        for amount_minor in (0, 1_000_000_000):
            result = self.provider._fortis_create_intention(self.card, self.partner, amount_minor, self.currency)
            self.assertEqual(result["error_message"], message)

    def test_currencies_other_than_usd_and_cad_are_refused(self):
        result = self.provider._fortis_create_intention(self.card, self.partner, 5000, self.currency_euro)
        self.assertEqual(result["error_message"], "Only USD and CAD currencies are supported by Fortis.")

    def test_a_terminal_restricted_to_another_currency_refuses_a_payment(self):
        self.fortis.restricted_currency = "USD"
        cad = self.env.ref("base.CAD")
        cad.active = True
        result = self.provider._fortis_create_intention(self.card, self.partner, 5000, cad)
        self.assertEqual(result["error_message"], "The configured Fortis terminal does not support CAD currency.")
        self.assertFalse(result["client_token"])

    def test_saving_a_card_is_not_refused_over_the_currency_of_the_page(self):
        self.fortis.restricted_currency = "USD"
        cad = self.env.ref("base.CAD")
        cad.active = True
        result = self.provider._fortis_create_intention(self.card, self.partner, 0, cad, is_validation=True)
        self.assertEqual(result["error_message"], "")
        self.assertTrue(result["client_token"])


@tagged("post_install", "-at_install")
class TestLevel3Data(FortisCommon):
    """Level 3 (line item) data is sent once, after payment, and only when it is valid."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.provider.write({"fortis_enable_level_3": True, "fortis_level3_commodity_code": "5046"})
        cls.tax = cls.env["account.tax"].create({"name": "Sales 8.25", "amount": 8.25, "amount_type": "percent", "type_tax_use": "sale"})

    def _paid_taxed_transaction(self, card_brand="visa"):
        product = self.env["product.product"].create({"name": "Taxed item", "type": "consu", "list_price": 100.0, "taxes_id": [(5, 0, 0)]})
        order = self.env["sale.order"].create({
            "partner_id": self.partner.id,
            "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 1, "price_unit": 100.0, "tax_ids": [(6, 0, self.tax.ids)]})],
        })
        tx = self._new_transaction(amount=108.25, sale_order_ids=[(6, 0, order.ids)], provider_reference=new_fortis_id())
        tx._set_done()
        tx.fortis_account_type = card_brand
        return tx

    def _level3_payload(self, brand, endpoint):
        self._paid_taxed_transaction(brand)._fortis_send_level3_data()
        return self.fortis.calls_to("POST", f"level3/{endpoint}")[0]["body"]["level3_data"]

    def test_tax_rate_is_sent_as_an_integer_for_visa_and_mastercard(self):
        visa = self._level3_payload("visa", "visa")
        self.assertEqual(visa["tax_rate"], 825)
        self.assertTrue(all(isinstance(line["tax_rate"], int) and line["tax_rate"] == 825 for line in visa["line_items"]))
        self.assertLessEqual(len(visa["unique_vat_ref_number"]), 15)
        self.assertLessEqual(len(visa["line_items"][0]["description"]), 26)
        mastercard = self._level3_payload("mc", "master-card")
        self.assertTrue(all(isinstance(line["tax_rate"], int) for line in mastercard["line_items"]))

    def test_level3_data_is_sent_only_once_per_transaction(self):
        tx = self._paid_taxed_transaction()
        tx._fortis_send_level3_data()
        self.fortis.calls.clear()
        tx._fortis_send_level3_data()
        self.assertTrue(tx.fortis_level3_sent)
        self.assertFalse(self.fortis.calls_to(path="level3"))

    def test_level3_is_skipped_when_a_product_has_no_commodity_code(self):
        self.provider.fortis_level3_commodity_code = False
        tx = self._paid_taxed_transaction()
        tx._fortis_send_level3_data()
        self.assertEqual(tx.fortis_level3_skip_reason, "A product has no commodity code.")
        self.assertFalse(self.fortis.calls_to(path="level3"))

    def test_level3_is_skipped_for_an_unknown_card_brand(self):
        tx = self._paid_taxed_transaction(card_brand=False)
        tx._fortis_send_level3_data()
        self.assertEqual(tx.fortis_level3_skip_reason, "Card brand not supported for Level 3.")
        self.assertFalse(self.fortis.calls)

    def test_nothing_is_sent_while_level3_is_switched_off(self):
        self.provider.fortis_enable_level_3 = False
        tx = self._paid_taxed_transaction()
        self.assertFalse(tx._fortis_needs_level3())
        self.env["payment.transaction"]._cron_fortis_send_level3()
        self.assertFalse(self.fortis.calls_to(path="level3"))
