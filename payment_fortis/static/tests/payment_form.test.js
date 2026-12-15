import { beforeEach, afterEach, describe, expect, test } from "@odoo/hoot";
import { click, queryOne } from "@odoo/hoot-dom";
import { Deferred, animationFrame } from "@odoo/hoot-mock";
import { onRpc, patchWithCleanup } from "@web/../tests/web_test_helpers";
import { setupInteractionWhiteList, startInteractions } from "@web/../tests/public/helpers";

setupInteractionWhiteList("payment.payment_form");
describe.current.tags("desktop");

const INLINE_FORM_VALUES = JSON.stringify({
    environment: "sandbox",
    intention_params: {
        provider_id: 7,
        payment_method_id: 1,
        partner_id: 1,
        amount_minor: 5000,
        currency_id: 1,
        sale_order_id: 0,
        invoice_id: 0,
        is_validation: false,
        signature: "signature",
    },
    theme: "default",
    floating_labels: false,
    hide_agreement_checkbox: false,
    enable_google_pay: false,
    order_button_text: "",
});

// The Fortis payment form as the server renders it for a staff member.
const PAYMENT_FORM = `
    <div id="o_payment_form" data-mode="payment" data-flow="direct">
        <div name="o_payment_option">
            <input name="o_payment_radio" type="radio" checked="checked"
                   data-payment-option-type="payment_method" data-payment-option-id="1"
                   data-payment-method-code="card" data-provider-id="7"
                   data-provider-code="fortis" data-provider-state="test"/>
            <div name="o_payment_inline_form">
                <div name="o_fortis_element_container"
                     data-fortis-inline-form-values='${INLINE_FORM_VALUES}'>
                    <input type="checkbox" name="fortis_moto_checkbox" checked="checked"/>
                    <div name="fortis-payment-element-target"></div>
                </div>
            </div>
        </div>
        <button name="o_payment_submit_button" type="button">Pay</button>
    </div>
`;

let cards; // The Fortis card forms (Commerce.js instances) created so far, oldest first.

beforeEach(() => {
    cards = [];
    window.Commerce = {
        elements: class FakeCommerceElements {
            constructor(clientToken) {
                this.clientToken = clientToken;
                this.handlers = {};
                cards.push(this);
            }
            on(event, handler) {
                this.handlers[event] = handler;
            }
            create(options) {
                this.options = options;
            }
            submit() {}
            emit(event, payload) {
                return this.handlers[event]?.(payload);
            }
        },
    };
});

afterEach(() => {
    delete window.Commerce;
});

function mockIntention({ gate, billing_address = {}, billing_editable = false } = {}) {
    // `gate` holds back the answer of every session after the first one.
    let calls = 0;
    onRpc("/payment/fortis/intention", async (request) => {
        const { params } = await request.json();
        calls++;
        expect.step(`intention moto=${params.fortis_is_moto}`);
        if (gate && calls > 1) {
            await gate;
        }
        return { client_token: `client-token-${calls}`, billing_address, billing_editable, error_message: "" };
    });
}

function mockConfirm() {
    onRpc("/payment/fortis/confirm", () => {
        expect.step("confirm");
        return { success: false, error: "declined" }; // Stays on the page, so the test can go on.
    });
    onRpc("/payment/fortis/void_orphan", () => {
        expect.step("void_orphan");
        return { voided: true };
    });
}

async function startPaymentForm() {
    const { core } = await startInteractions(PAYMENT_FORM);
    const interaction = core.interactions[0].interaction;
    patchWithCleanup(interaction, { _displayErrorDialog: () => expect.step("error dialog") });
    return interaction;
}

test("the card form is created with the staff phone or mail order box ticked", async () => {
    mockIntention();
    await startPaymentForm();
    expect(cards).toHaveLength(1);
    expect(queryOne("[name='fortis_moto_checkbox']").checked).toBe(true);
    expect.verifySteps(["intention moto=true"]);
});

test("the MOTO box is locked while the pay button is disabled", async () => {
    mockIntention();
    const interaction = await startPaymentForm();
    const box = queryOne("[name='fortis_moto_checkbox']");
    expect(box.disabled).toBe(false);
    interaction._disableButton();
    expect(box.disabled).toBe(true);
    interaction._enableButton(false);
    expect(box.disabled).toBe(false);
    expect.verifySteps(["intention moto=true"]);
});

test("unticking the box rebuilds the card form as an e-commerce payment and locks the box meanwhile", async () => {
    const rebuilt = new Deferred();
    mockIntention({ gate: rebuilt });
    await startPaymentForm();
    const box = queryOne("[name='fortis_moto_checkbox']");
    await click(box);
    await animationFrame();
    expect(box.disabled).toBe(true); // Locked while Fortis prepares the new session.
    rebuilt.resolve();
    await animationFrame();
    expect(box.disabled).toBe(false);
    expect(box.checked).toBe(false);
    expect(cards).toHaveLength(2);
    expect.verifySteps(["intention moto=true", "intention moto=false"]);
});

test("the MOTO box cannot be toggled while a payment is in flight", async () => {
    mockIntention();
    const interaction = await startPaymentForm();
    const box = queryOne("[name='fortis_moto_checkbox']");
    interaction.fortisTxReference = "S00001"; // The payment has been submitted to Fortis.
    await click(box);
    await animationFrame();
    expect(box.checked).toBe(true); // Put back in line with the payment in flight.
    expect(cards).toHaveLength(1); // The card form that reports the result is still there.
    expect(interaction.fortisTxReference).toBe("S00001");
    expect.verifySteps(["intention moto=true"]); // No new Fortis session.
});

test("the card form is not rebuilt while a payment is in flight", async () => {
    mockIntention();
    const interaction = await startPaymentForm();
    interaction.fortisTxReference = "S00001";
    await interaction._prepareInlineForm(7, "fortis", 1, "card", "direct");
    expect(cards).toHaveLength(1);
    expect(interaction.fortisTxReference).toBe("S00001");
    expect.verifySteps(["intention moto=true"]);
});

test("a card form that failed validation is no longer in flight", async () => {
    mockIntention();
    const interaction = await startPaymentForm();
    interaction.fortisTxReference = "S00001";
    cards[0].emit("validationError");
    expect(interaction.fortisTxReference).toBe(null);
    await click("[name='fortis_moto_checkbox']"); // So the box works again.
    await animationFrame();
    expect(cards).toHaveLength(2);
    expect.verifySteps(["intention moto=true", "intention moto=false"]);
});

test("only the current card form acts on a completed payment", async () => {
    mockIntention();
    mockConfirm();
    const interaction = await startPaymentForm();
    await click("[name='fortis_moto_checkbox']");
    await animationFrame();
    expect(cards).toHaveLength(2);
    expect.verifySteps(["intention moto=true", "intention moto=false"]);

    interaction.fortisTxReference = "S00001";
    const payment = { data: { id: "31f1c7e2680accc8bb8bd2a2" } };
    // Older card forms keep listening, so they receive the same completion event.
    await cards[0].emit("done", payment);
    expect.verifySteps([]); // The older form neither confirms the payment nor voids its charge.

    await cards[1].emit("done", payment);
    expect.verifySteps(["confirm", "error dialog"]); // The current form confirms it, once.
});

const CUSTOMER_ADDRESS = {
    street: "1 Main St",
    city: "Springfield",
    state: "CA",
    postal_code: "62704",
    country: "US",
};

test("the billing address of a payment staff keyed in is shown filled in, to be checked", async () => {
    mockIntention({ billing_address: CUSTOMER_ADDRESS, billing_editable: true });
    await startPaymentForm();
    expect(cards[0].options.fields.billing).toEqual([
        { name: "address", value: "1 Main St", hidden: false },
        { name: "country", value: "US", hidden: false },
        { name: "state", value: "CA", hidden: false },
        { name: "city", value: "Springfield", hidden: false },
        { name: "postal_code", value: "62704", hidden: false },
    ]);
    expect.verifySteps(["intention moto=true"]);
});

test("the parts of the address that staff keyed in without are still shown, empty", async () => {
    mockIntention({ billing_address: { city: "Springfield" }, billing_editable: true });
    await startPaymentForm();
    expect(cards[0].options.fields.billing).toEqual([
        { name: "address", hidden: false },
        { name: "country", hidden: false },
        { name: "state", hidden: false },
        { name: "city", value: "Springfield", hidden: false },
        { name: "postal_code", hidden: false },
    ]);
    expect.verifySteps(["intention moto=true"]);
});

test("the billing address of any other payment goes to Fortis hidden", async () => {
    mockIntention({ billing_address: CUSTOMER_ADDRESS });
    await startPaymentForm();
    expect(cards[0].options.fields.billing).toEqual([
        { name: "address", value: "1 Main St", hidden: true },
        { name: "country", value: "US", hidden: true },
        { name: "state", value: "CA", hidden: true },
        { name: "city", value: "Springfield", hidden: true },
        { name: "postal_code", value: "62704", hidden: true },
    ]);
    expect.verifySteps(["intention moto=true"]);
});

test("a payment without a known address shows no billing fields", async () => {
    mockIntention();
    await startPaymentForm();
    expect(cards[0].options.fields.billing).toBe(false);
    expect.verifySteps(["intention moto=true"]);
});
