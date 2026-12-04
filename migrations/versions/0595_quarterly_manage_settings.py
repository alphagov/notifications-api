"""
Create Date: 2026-12-04 14:30:00.000000
"""

import textwrap
from alembic import op
from flask import current_app


revision = "0595_quarterly_manage_settings"
down_revision = "0594_add_template_to_reminder"


template_id = "3307d7cf-90c3-4c22-ad2c-c6f1f50cb289"
template_content = textwrap.dedent(
    """\
    Hi ((name))

    # It's time to check your team members

    You have the 'manage settings, team and usage' permission for the following GOV.UK Notify service(s):

    ^ ((service names))

    This means you're responsible for keeping your team members up to date.

    ## What you need to do

    1. Sign in to GOV.UK Notify.
    1. Go to the 'Team members' page for each of your services.
    1. Remove any team members who should no longer have access to your service.
    1. Check and update the details for team members with the 'manage settings' permission.

    Team members with the 'manage settings' permission must sign in at least once every 12 months.

    ## If you do not sign in

    We will send you a reminder email.

    If you do not keep your team members up to date:

    * your service(s) could become a security risk
    * your team members may lose access to their Notify account
    * you will be in breach of our [terms of use](https://www.notifications.service.gov.uk/terms-of-use)

    ## If you have left your service(s)

    Please ask a team member with the 'manage settings' permission to remove you.

    Kind regards

    GOV.​UK Notify
    https://www.gov.uk/notify

    ---

    We sent you this email because you have a GOV.​UK Notify account.

    You cannot unsubscribe from emails like this one.

    [Contact us](https://www.notifications.service.gov.uk/support) if you need to delete your account.
    """
).replace("'", "''")  # escape single quotes for the SQL string literal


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
                archived,
                service_id,
                created_by_id,
                version,
                hidden,
                has_unsubscribe_link
            )
            VALUES (
                '{template_id}',
                'Quarterly manage settings review',
                'email',
                current_timestamp,
                'You need to sign in and check your team members',
                '{template_content}',
                false,
                '{current_app.config["NOTIFY_SERVICE_ID"]}',
                '{current_app.config["NOTIFY_USER_ID"]}',
                1,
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
            '{current_app.config["NOTIFY_USER_ID"]}'
        )
        ON CONFLICT DO NOTHING
        """
    )


def downgrade():
    pass
