from odoo.exceptions import UserError
from odoo.tools import sql


def migrate(cr, version):
    """Store the Fortis charge of each root transaction for the unique index.

    Odoo only logs a warning when a unique index cannot be created, which
    would leave one charge able to settle several payments. Duplicates are
    possible past abuse and must be reviewed, so the upgrade stops instead.
    """
    cr.execute(
        """
        SELECT t.provider_reference, array_agg(t.reference ORDER BY t.id)
          FROM payment_transaction t
          JOIN payment_provider p ON p.id = t.provider_id
         WHERE p.code = 'fortis'
           AND t.source_transaction_id IS NULL
           AND t.provider_reference IS NOT NULL
           AND t.operation != 'validation'
      GROUP BY t.provider_reference
        HAVING count(*) > 1
        """
    )
    duplicates = cr.fetchall()
    if duplicates:
        details = "\n".join(
            f"- Fortis charge {charge_id}: {', '.join(references)}"
            for charge_id, references in duplicates
        )
        raise UserError(
            "payment_fortis cannot be upgraded: these Fortis charges are linked to "
            "more than one payment transaction. Review them in the Fortis portal and "
            "clear the Provider Reference of the transactions that the charge did not "
            f"pay, then run the upgrade again.\n{details}"
        )

    if not sql.column_exists(cr, "payment_transaction", "fortis_charge_id"):
        sql.create_column(cr, "payment_transaction", "fortis_charge_id", "varchar")
    cr.execute(
        """
        UPDATE payment_transaction t
           SET fortis_charge_id = t.provider_reference
          FROM payment_provider p
         WHERE p.id = t.provider_id
           AND p.code = 'fortis'
           AND t.source_transaction_id IS NULL
           AND t.provider_reference IS NOT NULL
           AND t.operation != 'validation'
        """
    )
