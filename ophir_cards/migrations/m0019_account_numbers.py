"""Account numbers are never given out twice: users.id becomes AUTOINCREMENT.

A session, the shared sign-in cookie and users.auth_subject of a slave name an account by nothing
but its number. SQLite reuses the highest number once its row is gone, so after deleting an account
all of them would mean the next one created.

An existing table cannot be given AUTOINCREMENT, so it is rebuilt. Migrations run without foreign
keys being enforced (schema.init_database), so dropping the old table leaves every row that refers
to an account as it is. Numbers freed before this migration are not known; the gap keeps them from
coming back.
"""

NAME = "account numbers are not reused"

GAP = 1000


def apply(connection, context):
    columns = "id,username,display_name,password_hash,role,created_at,email,oauth_provider,oauth_subject,auth_subject"
    context.run_script(f"""
CREATE TABLE users_new (
  id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL, display_name TEXT NOT NULL,
  password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', created_at TEXT NOT NULL,
  email TEXT NOT NULL DEFAULT '', oauth_provider TEXT NOT NULL DEFAULT '', oauth_subject TEXT NOT NULL DEFAULT '',
  auth_subject TEXT NOT NULL DEFAULT ''
);
INSERT INTO users_new({columns}) SELECT {columns} FROM users;
DROP TABLE users;
ALTER TABLE users_new RENAME TO users;
UPDATE sqlite_sequence SET seq=seq+{GAP} WHERE name='users';
CREATE UNIQUE INDEX idx_users_oauth_identity ON users(oauth_provider,oauth_subject) WHERE oauth_subject != '';
CREATE UNIQUE INDEX idx_users_auth_subject ON users(auth_subject) WHERE auth_subject != '';
""")
