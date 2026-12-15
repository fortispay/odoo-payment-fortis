import secrets


def migrate(cr, version):
    """Switch Fortis logging off and give each provider its own webhook credentials.

    Plain SQL on purpose: an ORM write would schedule the postback sync, and
    a migration must not call Fortis. Postbacks are registered afterwards
    with the "Register webhooks" button.
    """
    cr.execute(
        """
        UPDATE payment_provider
           SET fortis_enable_logging = FALSE,
               fortis_logging_until = NULL
         WHERE code = 'fortis'
        """
    )
    # The ORM fills a new column of existing rows with a single default
    # value, so providers may share credentials; regenerate those.
    cr.execute(
        """
        SELECT id
          FROM payment_provider p
         WHERE code = 'fortis'
           AND (fortis_webhook_user IS NULL
                OR fortis_webhook_secret IS NULL
                OR fortis_webhook_url_token IS NULL
                OR EXISTS (
                    SELECT 1
                      FROM payment_provider o
                     WHERE o.id != p.id
                       AND (o.fortis_webhook_secret = p.fortis_webhook_secret
                            OR o.fortis_webhook_url_token = p.fortis_webhook_url_token)
                ))
        """
    )
    for (provider_id,) in cr.fetchall():
        cr.execute(
            """
            UPDATE payment_provider
               SET fortis_webhook_user = %s,
                   fortis_webhook_secret = %s,
                   fortis_webhook_url_token = %s
             WHERE id = %s
            """,
            (
                f"odoo-{secrets.token_hex(6)}",
                secrets.token_urlsafe(32),
                secrets.token_urlsafe(24),
                provider_id,
            ),
        )
