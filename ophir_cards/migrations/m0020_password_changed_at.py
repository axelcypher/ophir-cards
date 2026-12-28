"""When an account's password was last changed (Unix seconds, 0 = not since this migration):
sign-ins made before it no longer count."""

NAME = "password change time"


def apply(connection, context):
    connection.execute("ALTER TABLE users ADD COLUMN password_changed_at INTEGER NOT NULL DEFAULT 0")
