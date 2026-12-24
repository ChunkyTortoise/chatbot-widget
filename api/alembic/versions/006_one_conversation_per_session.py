"""One conversation per chatbot and session

Merges conversations that share a chatbot and session into the oldest one, then adds
the unique constraint. Downgrade drops the constraint; it cannot split merged rows.

Revision ID: 006
Revises: 005
Create Date: 2026-12-24
"""

import sqlalchemy as sa
from alembic import op

revision = "006"
down_revision = "005"
branch_labels = None
depends_on = None

CONSTRAINT = "uq_conversations_chatbot_session"


def upgrade() -> None:
    # Taken first, so nothing changes between the merge and the constraint. It also
    # stops new messages, whose foreign key check needs this table.
    op.execute("LOCK TABLE conversations IN ACCESS EXCLUSIVE MODE")

    # A database the API created at startup with this constraint already in the model.
    existing = sa.inspect(op.get_bind()).get_unique_constraints("conversations")
    if CONSTRAINT in {constraint["name"] for constraint in existing}:
        return

    # Each conversation to merge and the oldest one it goes into. chat_service picks
    # the same one.
    op.execute(
        """
        CREATE TEMPORARY TABLE conversation_merges ON COMMIT DROP AS
        SELECT id, kept_id FROM (
            SELECT id, first_value(id) OVER (
                PARTITION BY chatbot_id, session_id ORDER BY created_at, id
            ) AS kept_id
            FROM conversations
        ) AS ranked
        WHERE id <> kept_id
        """
    )
    op.execute(
        """
        UPDATE messages SET conversation_id = merges.kept_id
        FROM conversation_merges AS merges
        WHERE messages.conversation_id = merges.id
        """
    )
    op.execute(
        """
        UPDATE conversations SET message_count = (
            SELECT count(*) FROM messages WHERE conversation_id = conversations.id
        )
        WHERE id IN (SELECT kept_id FROM conversation_merges)
        """
    )
    # Deleting a conversation deletes its messages, so only empty ones are deleted.
    # If one were left, the constraint would fail and undo the whole migration.
    op.execute(
        """
        DELETE FROM conversations USING conversation_merges AS merges
        WHERE conversations.id = merges.id AND NOT EXISTS (
            SELECT 1 FROM messages WHERE conversation_id = conversations.id
        )
        """
    )
    op.create_unique_constraint(
        CONSTRAINT, "conversations", ["chatbot_id", "session_id"]
    )


def downgrade() -> None:
    op.drop_constraint(CONSTRAINT, "conversations", type_="unique")
