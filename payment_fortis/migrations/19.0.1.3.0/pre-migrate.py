from odoo.tools import sql

RENAMED_COLUMNS = (
    ("commodity_code", "fortis_commodity_code"),
    ("unit_code", "fortis_unit_code"),
)


def migrate(cr, version):
    """Keep the Level 3 product codes and the outbound Fortis payment method.

    - `commodity_code` and `unit_code` on `product.template` are renamed with
      the `fortis_` prefix; the data moves with the column.
    - The outbound `account.payment.method` used to be created at runtime; it
      is now declared in XML, so the existing record gets the XML ID instead
      of a duplicate being created.
    """
    for old_name, new_name in RENAMED_COLUMNS:
        if sql.column_exists(cr, "product_template", old_name) and not sql.column_exists(
            cr, "product_template", new_name
        ):
            sql.rename_column(cr, "product_template", old_name, new_name)

    cr.execute(
        """
        INSERT INTO ir_model_data (module, name, model, res_id, noupdate)
             SELECT 'payment_fortis', 'account_payment_method_fortis_outbound',
                    'account.payment.method', m.id, FALSE
               FROM account_payment_method m
              WHERE m.code = 'fortis'
                AND m.payment_type = 'outbound'
                AND NOT EXISTS (
                    SELECT 1
                      FROM ir_model_data d
                     WHERE d.module = 'payment_fortis'
                       AND d.name = 'account_payment_method_fortis_outbound'
                )
              LIMIT 1
        """
    )
