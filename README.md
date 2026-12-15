# Odoo Fortis

## Fortis Payment Addon for Odoo v19.0 (Community)

This is the Fortis Payment addon for Odoo. Please contact your Fortis representative should you require any assistance.

## Features

1. **Credit/Debit Card & ACH Support**: Secure payments in USD and CAD.
2. **Fortis Elements (Inline Iframe Fields)**: PCI-DSS compliant hosted fields.
3. **Manual Capture & Voids**: Authorization-only checkouts with manual capture and void capabilities.
4. **Linked Electronic Refunds**: Automated refund integration on transactions and Credit Notes.
5. **Level 2/3 Data Sync**: Automatic line-item details transmission for lower commercial card rates.
6. **Customer Profile Sync**: Links Odoo Partners directly to Fortis Contacts.
7. **Webhook Autoregistration**: Automatically registers `/payment/fortis/webhook` upon credentials setup.

## Installation

1. **Download the Plugin**
    - Download the latest release (**payment_fortis.zip**) from the releases page.
    - Unzip the downloaded file.

2. **Install the Plugin**
    - Upload the **payment_fortis** folder to your Odoo addons directory. Ensure you supplement the files and folders already in place instead of replacing them.
    - Login to your Odoo admin area and navigate to **Settings** -> **Activate the developer mode**.
    - Navigate to **Apps** -> **Update Apps List**, and click the **Update** button.
    - Restart your Odoo instance.

3. **Activate the Plugin**
    - Search for **Fortis** in the Apps search bar, then click **Install**.

## Configuration

1. Navigate to **Website -> Configuration -> Payment Providers** or **Accounting -> Configuration -> Payment Providers**.
2. Select **Fortis Pay**.
3. Set the state to **Test Mode** or **Enabled**.
4. In the **Credentials** tab, configure:
   * **User ID**
   * **User API Key**
   * **Developer ID**
   * **Location ID**
   * **Product ID (CC)**
   * **Product ID (ACH)**
5. Save the configuration. Odoo will automatically register the webhook postback url.

## Getting Your Credentials

Your payment credentials, and any support with setup, are provided directly by Fortis. Please contact your Fortis representative to obtain these before configuring the plugin.

## Odoo.sh

Odoo.sh support is planned for a future release and is not yet available. This addon currently supports **On-Premise** deployments only.

---

## Local Dev Setup
This module provides a native Odoo integration with the **Fortis** payment gateway (using the Elements secure tokenization fields), supporting Credit/Debit Cards and ACH/Direct Debit payments in both frontend (E-Commerce portal checkouts) and backend (MOTO / back-office invoicing).

**Prerequisites:** Docker and Docker Compose are required.

**Step 1:** Copy the example override file.

```bash
cp docker-compose.override.yml.example docker-compose.override.yml
```

**Step 2:** Start the stack.

```bash
docker compose up -d --build
```

**Step 3:** The application will be bound to http://localhost:8080. This port automatically routes to our team's standard dev tunnels, so the local environment can be accessed via https://[NAME]-appdev.appinlet.com (replace [NAME] with your developer name).

**Step 4:** The docker-compose.override.yml file cleanly maps the persistent database and filestore into a hidden local folder (.local-data/) to prevent conflicts with the production AWS EBS /storage/ paths.

**Note:** If host port 5432 is already in use on your machine, map the local database port as 5433:5432 in docker-compose.override.yml and connect local DB clients to localhost:5433.

---

## Tests

The module has Odoo tests in `custom_addons/payment_fortis/tests/`. Each test is named after the behaviour it protects,
and they run in GitHub Actions on every pull request (`.github/workflows/tests.yml`).

Run them locally against a database that has the module installed:

```bash
odoo -d <database> -u payment_fortis --test-enable --test-tags /payment_fortis --stop-after-init
```

Fortis is replaced by a fake gateway in the tests, so no credentials or network access are needed.

The payment form's JavaScript has Hoot unit tests in `custom_addons/payment_fortis/static/tests/`. Odoo runs them in
headless Chrome through the same command, but skips them when Chrome or the `websocket-client` Python package is missing
(the `odoo` Docker image has neither; the workflow installs them). They need a database whose administrator login and
password are `admin`.
