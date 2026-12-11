"""
Create Date: 2026-12-09 15:44:49.174051
"""

import textwrap

from alembic import op

revision = '0596_api_keys_reminder_template'
down_revision = '0595_add_reminder_user_notific'

# pre-existing IDs needed for this migration
NOTIFY_SERVICE_ID = "d6aa2c68-a2d9-4437-ab19-3ae8eb202553"
NOTIFY_USER_ID = "6af522d0-2915-4e52-83a3-3690455a5fe6"

# new data needed for the migration
template_id = "40c9d7c1-1d37-48ab-98da-51863749cbc7"
template_content = textwrap.dedent(
    """\
    Hi ((name)) 

    #You need to rotate your API key(s) 
    It’s been at least 12 months since you last rotated one or more of your API keys.

    If you use the GOV.​UK Notify API to send messages, you must rotate your API keys:
    * at least once every year 
    * when someone with access to a key leaves your team 
    * whenever you suspect that a key may have been compromised 

    For details, see our [terms of use](https://www.notifications.service.gov.uk/terms-of-use#api-keys).

    ---

    #What you need to do
    For security, please rotate the following API key(s):
    ((List of services and keys))

    ##How to rotate an API key
    1. Sign in to GOV.​UK Notify.
    2. Go to the ‘API integration’ page.
    3. Select ‘API keys’.
    4. Select ‘Create an API key’.
    5. Update your application code to use the new API key.
    6. Test that your API integration is working correctly.
    7. Go back to ‘API keys’ and select ‘Revoke’ for the old key.

    If you are not a web developer yourself, you should forward these instructions to the developer for your team. 

    If you have any questions you can reply to this email.

    Kind regards

    GOV.​UK Notify
    https://www.gov.uk/notify

    ---

    We sent you this email because you have a GOV.​UK Notify account.

    You cannot unsubscribe from emails like this one.

    Contact us if you need to delete your account.
    """
)

def upgrade():
    for table_name in ("templates", "templates_history"):
        op.execute(
            f"""
            INSERT INTO {table_name} (
                id,
                name,
                template_type,
                created_at,
                subject,
                content,
                service_id,
                created_by_id,
                version,
                archived,
                hidden,
                has_unsubscribe_link
            )
            VALUES (
                '{template_id}',
                'API key rotation reminder',
                'email',
                current_timestamp,
                'You need to rotate your API key(s)',
                '{template_content}',
                '{NOTIFY_SERVICE_ID}',
                '{NOTIFY_USER_ID}',
                1,
                false,
                false,
                false
            )
            ON CONFLICT DO NOTHING
            """
        )

    op.execute(
        f"""
        INSERT INTO template_redacted
        (
            template_id,
            redact_personalisation,
            updated_at,
            updated_by_id
        ) VALUES (
            '{template_id}',
            false,
            current_timestamp,
            '{NOTIFY_USER_ID}'
        )
        ON CONFLICT DO NOTHING
        """
    )


def downgrade():
    for table, column_name in (
        ("notifications", "template_id"),
        ("notification_history", "template_id"),
        ("template_redacted", "template_id"),
        ("template_folder_map", "template_id"),
        ("templates", "id"),
        ("templates_history", "id"),
    ):
        op.execute(f"DELETE FROM {table} WHERE {column_name} = '{template_id}'")
