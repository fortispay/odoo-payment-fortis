import { loadJS } from "@web/core/assets";
import { _t } from "@web/core/l10n/translation";
import { patch } from "@web/core/utils/patch";
import { rpc } from "@web/core/network/rpc";

import { PaymentForm } from "@payment/interactions/payment_form";

// Fortis publishes no versioned file with a stable hash, so Subresource
// Integrity cannot be used; only these two origins are ever loaded.
const COMMERCE_JS_URLS = {
    sandbox: "https://js.sandbox.fortis.tech/commercejs-v1.0.0.min.js",
    production: "https://js.fortis.tech/commercejs-v1.0.0.min.js",
};

patch(PaymentForm.prototype, {
    setup() {
        super.setup();
        this.fortisElements = null;
        this.fortisTxReference = null;
        this.fortisInitCounter = 0;
    },

    _fortisTeardown() {
        // Only one Elements instance may live on the page.
        this.fortisElements = null;
        this.fortisTxReference = null;
        for (const target of document.querySelectorAll(
            '[name="fortis-payment-element-target"]'
        )) {
            target.replaceChildren();
            target.removeAttribute("id");
        }
    },

    _fortisShowInlineError(targetDiv, message) {
        if (!targetDiv) {
            this._displayErrorDialog(_t("Configuration Error"), message);
            return;
        }
        const alert = document.createElement("div");
        alert.className = "alert alert-danger mt-2";
        alert.setAttribute("role", "alert");
        alert.textContent = message;
        targetDiv.replaceChildren(alert);
    },

    _fortisReadInlineValues(inlineForm) {
        const container = inlineForm?.querySelector(
            '[name="o_fortis_element_container"]'
        );
        if (!container) {
            return null;
        }
        try {
            return JSON.parse(container.dataset.fortisInlineFormValues);
        } catch {
            return null;
        }
    },

    _fortisLockMoto(locked) {
        // The product ID is fixed when the Fortis session is created, so the box
        // must not change while the pay button is disabled (submitting or rebuilding).
        for (const checkbox of document.querySelectorAll('[name="fortis_moto_checkbox"]')) {
            checkbox.disabled = locked;
        }
    },

    _disableButton() {
        super._disableButton(...arguments);
        this._fortisLockMoto(true);
    },

    _enableButton() {
        super._enableButton(...arguments);
        this._fortisLockMoto(false);
    },

    _fortisMotoChecked(inlineForm) {
        return Boolean(
            inlineForm?.querySelector('[name="fortis_moto_checkbox"]')?.checked
        );
    },

    _prepareTransactionRouteParams() {
        const params = super._prepareTransactionRouteParams(...arguments);
        if (this.paymentContext.providerCode === "fortis") {
            const radio = document.querySelector(
                'input[name="o_payment_radio"]:checked'
            );
            params.fortis_is_moto = this._fortisMotoChecked(this._getInlineForm(radio));
        }
        return params;
    },

    async _fortisLoadCommerce(isTestMode) {
        if (window.Commerce) {
            return;
        }
        await loadJS(isTestMode ? COMMERCE_JS_URLS.sandbox : COMMERCE_JS_URLS.production);
    },

    async _prepareInlineForm(
        providerId, providerCode, paymentOptionId, paymentMethodCode, flow
    ) {
        if (this.fortisTxReference) {
            // A payment is in flight. Rebuilding the form would destroy the card
            // frame that reports its result, and the charge would go unconfirmed.
            return;
        }
        this._fortisTeardown();
        if (providerCode !== "fortis" || flow === "token") {
            await super._prepareInlineForm(...arguments);
            return;
        }
        this._setPaymentFlow("direct");
        const initId = ++this.fortisInitCounter;
        const radio = document.querySelector(
            'input[name="o_payment_radio"]:checked'
        );
        const inlineForm = this._getInlineForm(radio);
        const values = this._fortisReadInlineValues(inlineForm);
        const targetDiv = inlineForm?.querySelector(
            '[name="fortis-payment-element-target"]'
        );
        if (!values || !values.intention_params) {
            this._fortisShowInlineError(
                targetDiv, _t("Invalid payment configuration returned by server.")
            );
            return;
        }

        // The product ID of the intention depends on the box, so a change starts over.
        const motoCheckbox = inlineForm?.querySelector('[name="fortis_moto_checkbox"]');
        if (motoCheckbox && !motoCheckbox.dataset.fortisBound) {
            motoCheckbox.dataset.fortisBound = "1";
            motoCheckbox.addEventListener("change", async () => {
                if (this.fortisTxReference) {
                    motoCheckbox.checked = !motoCheckbox.checked; // keep the box in line with the payment in flight
                    return;
                }
                this._disableButton();
                try {
                    await this._prepareInlineForm(
                        providerId, providerCode, paymentOptionId, paymentMethodCode, flow
                    );
                } finally {
                    this._enableButton(false);
                }
            });
        }

        let intention;
        try {
            intention = await rpc("/payment/fortis/intention", {
                ...values.intention_params,
                fortis_is_moto: this._fortisMotoChecked(inlineForm),
            });
        } catch {
            intention = null;
        }
        if (initId !== this.fortisInitCounter) {
            return; // Another payment option was selected meanwhile.
        }
        if (!intention || intention.error_message || !intention.client_token) {
            this._fortisShowInlineError(
                targetDiv,
                (intention && intention.error_message)
                    || _t("Could not initialize Fortis. Please verify provider credentials.")
            );
            return;
        }

        try {
            await this._fortisLoadCommerce(values.environment === "sandbox");
        } catch (error) {
            console.error("Fortis Commerce.js could not be loaded", error);
            this._fortisShowInlineError(
                targetDiv, _t("The payment form could not be loaded. Please try again later.")
            );
            return;
        }
        if (!targetDiv || initId !== this.fortisInitCounter) {
            return;
        }
        const uniqueId = `fortis-payment-element-${paymentOptionId}`;
        targetDiv.id = uniqueId;

        const elements = new Commerce.elements(intention.client_token);
        this.fortisElements = elements;
        // Capture the generation so a stale Elements instance after a MOTO
        // toggle cannot confirm against the new intention / checkbox state.
        const doneInitId = initId;

        elements.on("done", async (response) => {
            if (doneInitId !== this.fortisInitCounter) {
                // Older instances keep listening after a rebuild and receive the
                // completion of the current form too. Only the current one acts.
                return;
            }
            await this._fortisOnDone(response && response.data, providerId);
        });

        const handleError = (err) => {
            console.error("Fortis payment error", err);
            this.fortisTxReference = null;
            this._displayErrorDialog(
                _t("Payment failed"),
                _t("The payment was declined or could not be processed. Please check your details or use another payment method.")
            );
            this._enableButton();
        };

        elements.on("error", handleError);
        elements.on("payment_error", handleError);
        elements.on("validationError", () => {
            // Nothing was charged, so the transaction created for this attempt is not in flight.
            this.fortisTxReference = null;
            this._enableButton();
        });

        const digitalWallets = [];
        if (values.enable_google_pay && this.paymentContext.mode !== "validation") {
            digitalWallets.push("GooglePay");
        }

        const createOptions = {
            container: `#${uniqueId}`,
            theme: values.theme || "default",
            environment: values.environment,
            showSubmitButton: false,
            showReceipt: true,
            floatingLabels: values.floating_labels,
            hideAgreementCheckbox: values.hide_agreement_checkbox,
            // A space hides the header. Null and "" are rejected by Commerce.js.
            sectionHeaderLabels: {
                main: " ",
                billing: " ",
                additional: " ",
            },
            appearance: {
                colorButtonSelectedBackground:
                    values.color_btn_selected_bg || "#ffffff",
                colorButtonSelectedText:
                    values.color_btn_selected_text || "#000000",
                colorButtonActionBackground:
                    values.color_btn_action_bg || "#0700ff",
                colorButtonActionText:
                    values.color_btn_action_text || "#ffffff",
                colorButtonBackground:
                    values.color_btn_bg || "#ffffff",
                colorButtonText:
                    values.color_btn_text || "#000000",
                colorFieldBackground:
                    values.color_field_bg || "#ffffff",
                colorFieldBorder:
                    values.color_field_border || "#000000",
                colorText:
                    values.color_text || "#000000",
                colorLink:
                    values.color_link || "#0000ff",
                fontSize:
                    values.font_size || "14px",
                marginSpacing:
                    values.margin_spacing || "10px",
                borderRadius:
                    values.border_radius || "4px",
            },
        };
        if (digitalWallets.length > 0) {
            createOptions.digitalWallets = digitalWallets;
        }

        // Keyed in by staff, every address field shows, filled in with what is known, so it can be
        // checked and completed. Otherwise the known parts go to Fortis hidden.
        const addr = intention.billing_address || {};
        const editable = Boolean(intention.billing_editable);
        const billingFields = [];
        for (const [name, key] of [
            ["address", "street"],
            ["country", "country"],
            ["state", "state"],
            ["city", "city"],
            ["postal_code", "postal_code"],
        ]) {
            if (addr[key] || editable) {
                billingFields.push({
                    name,
                    ...(addr[key] ? { value: addr[key] } : {}),
                    hidden: !editable,
                });
            }
        }
        createOptions.fields = { billing: billingFields.length ? billingFields : false };

        try {
            elements.create(createOptions);
        } catch (error) {
            // Edge blocks pay.google.com, and Commerce.js then throws
            // "google is not defined" before the card iframe is mounted.
            // Chrome and Firefox still receive Google Pay on the first call.
            if (!createOptions.digitalWallets) {
                throw error;
            }
            delete createOptions.digitalWallets;
            elements.create(createOptions);
        }
    },

    async _fortisCreateWalletTransaction() {
        // Google Pay charges inside the iframe before the Odoo transaction exists.
        const radio = document.querySelector(
            'input[name="o_payment_radio"]:checked'
        );
        if (radio) {
            const paymentOptionId = this._getPaymentOptionId(radio);
            this.paymentContext.providerId = this._getProviderId(radio);
            this.paymentContext.providerCode = this._getProviderCode(radio);
            this.paymentContext.paymentMethodCode = this._getPaymentMethodCode(radio);
            if (this._getPaymentOptionType(radio) === "token") {
                this.paymentContext.tokenId = paymentOptionId;
                this.paymentContext.paymentMethodId = null;
            } else {
                this.paymentContext.paymentMethodId = paymentOptionId;
                this.paymentContext.tokenId = null;
            }
            const inlineForm = this._getInlineForm(radio);
            const tokenizeCb = inlineForm?.querySelector(
                '[name="o_payment_tokenize_checkbox"]'
            );
            this.paymentContext.tokenizationRequested =
                tokenizeCb?.checked ?? this.paymentContext.mode === "validation";
        }
        const processingValues = await rpc(
            this.paymentContext.transactionRoute,
            this._prepareTransactionRouteParams()
        );
        return processingValues.reference;
    },

    async _fortisOnDone(data, providerId) {
        if (!data || !data.id) {
            this.fortisTxReference = null;
            this._displayErrorDialog(
                _t("Payment confirmation failed"),
                _t("No transaction data returned from gateway.")
            );
            this._enableButton();
            return;
        }
        const isValidation = this.paymentContext.mode === "validation";
        let txReference = this.fortisTxReference;
        if (!txReference) {
            this._disableButton(true);
            try {
                txReference = await this._fortisCreateWalletTransaction();
            } catch (err) {
                try {
                    await rpc("/payment/fortis/void_orphan", {
                        provider_id: providerId,
                        fortis_transaction_id: data.id,
                    });
                } catch {
                    // The server logs charges it could not void.
                }
                console.error("Fortis transaction could not be created", err);
                this._displayErrorDialog(
                    _t("Payment confirmation failed"),
                    _t("The payment could not be registered. Please contact support.")
                );
                this._enableButton();
                return;
            }
        }
        try {
            const result = await rpc("/payment/fortis/confirm", {
                reference: txReference,
                fortis_transaction_id: isValidation ? null : data.id,
                fortis_token_id: isValidation ? (data.token_id || data.id) : (data.token_id || null),
            });
            if (result.success) {
                window.location = "/payment/status";
                return;
            }
            this.fortisTxReference = null;
            this._displayErrorDialog(
                _t("Payment confirmation failed"),
                result.error
            );
        } catch (err) {
            console.error("Fortis confirmation failed", err);
            this.fortisTxReference = null;
            this._displayErrorDialog(
                _t("Payment confirmation failed"),
                _t("The payment could not be confirmed. Please contact support.")
            );
        }
        this._enableButton();
    },

    _processDirectFlow(
        providerCode, paymentOptionId, paymentMethodCode, processingValues
    ) {
        if (providerCode !== "fortis") {
            super._processDirectFlow(...arguments);
            return;
        }
        if (!this.fortisElements) {
            this._displayErrorDialog(
                _t("Payment Error"),
                _t("The payment form could not be loaded because of a configuration or currency mismatch. Please choose another payment method or contact support.")
            );
            this._enableButton();
            return;
        }
        this.fortisTxReference = processingValues.reference;
        this.fortisElements.submit();
    },

    _adaptSubmitButtonLabel(paymentMethodCode) {
        super._adaptSubmitButtonLabel(...arguments);
        const radio = document.querySelector(
            'input[name="o_payment_radio"]:checked'
        );
        if (radio && radio.dataset.providerCode === "fortis") {
            const values = this._fortisReadInlineValues(this._getInlineForm(radio));
            if (values) {
                if (values.order_button_text) {
                    const buttons = document.querySelectorAll(
                        'button[name="o_payment_submit_button"]'
                    );
                    for (const btn of buttons) {
                        if (btn.textContent !== values.order_button_text) {
                            btn.textContent = values.order_button_text;
                        }
                    }
                }
                this._styleSubmitButton(values);
                return;
            }
        }
        this._resetSubmitButtonStyle();
    },

    _styleSubmitButton(values) {
        const buttons = document.querySelectorAll(
            'button[name="o_payment_submit_button"]'
        );
        buttons.forEach((btn) => {
            if (!btn.dataset.originalStyle) {
                btn.dataset.originalBg = btn.style.backgroundColor || "";
                btn.dataset.originalColor = btn.style.color || "";
                btn.dataset.originalBorderColor = btn.style.borderColor || "";
                btn.dataset.originalBorderRadius = btn.style.borderRadius || "";
                btn.dataset.originalFontSize = btn.style.fontSize || "";
                btn.dataset.originalStyle = "true";
            }

            btn.style.backgroundColor = values.color_btn_action_bg || "";
            btn.style.color = values.color_btn_action_text || "";
            btn.style.borderColor = values.color_btn_action_bg || "";
            btn.style.borderRadius = values.border_radius || "";
            btn.style.fontSize = values.font_size || "";

            const handleMouseOver = () => {
                btn.style.backgroundColor = values.color_btn_selected_bg || "";
                btn.style.color = values.color_btn_selected_text || "";
                btn.style.borderColor = values.color_btn_selected_bg || "";
            };
            const handleMouseOut = () => {
                btn.style.backgroundColor = values.color_btn_action_bg || "";
                btn.style.color = values.color_btn_action_text || "";
                btn.style.borderColor = values.color_btn_action_bg || "";
            };

            if (btn._fortisHoverOver) {
                btn.removeEventListener("mouseover", btn._fortisHoverOver);
            }
            if (btn._fortisHoverOut) {
                btn.removeEventListener("mouseout", btn._fortisHoverOut);
            }

            btn._fortisHoverOver = handleMouseOver;
            btn._fortisHoverOut = handleMouseOut;

            btn.addEventListener("mouseover", handleMouseOver);
            btn.addEventListener("mouseout", handleMouseOut);
        });
    },

    _resetSubmitButtonStyle() {
        const buttons = document.querySelectorAll(
            'button[name="o_payment_submit_button"]'
        );
        buttons.forEach((btn) => {
            if (btn.dataset.originalStyle) {
                btn.style.backgroundColor = btn.dataset.originalBg;
                btn.style.color = btn.dataset.originalColor;
                btn.style.borderColor = btn.dataset.originalBorderColor;
                btn.style.borderRadius = btn.dataset.originalBorderRadius;
                btn.style.fontSize = btn.dataset.originalFontSize;
                delete btn.dataset.originalBg;
                delete btn.dataset.originalColor;
                delete btn.dataset.originalBorderColor;
                delete btn.dataset.originalBorderRadius;
                delete btn.dataset.originalFontSize;
                delete btn.dataset.originalStyle;
            }

            if (btn._fortisHoverOver) {
                btn.removeEventListener("mouseover", btn._fortisHoverOver);
                delete btn._fortisHoverOver;
            }
            if (btn._fortisHoverOut) {
                btn.removeEventListener("mouseout", btn._fortisHoverOut);
                delete btn._fortisHoverOut;
            }
        });
    },
});
