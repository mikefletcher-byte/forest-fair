CREATE TABLE IF NOT EXISTS web_chat_threads (
    id TEXT PRIMARY KEY,
    user_id INTEGER UNIQUE REFERENCES users(user_id) ON DELETE CASCADE,
    guest_hash TEXT UNIQUE,
    updated_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    mode TEXT NOT NULL DEFAULT 'ai' CHECK (mode IN ('ai', 'pending', 'active', 'closed')),
    manager_id INTEGER,
    notice TEXT CHECK (notice IN ('sending', 'sent', 'failed')),
    CHECK ((user_id IS NULL) != (guest_hash IS NULL))
);
CREATE INDEX IF NOT EXISTS web_chat_thread_expiry ON web_chat_threads(expires_at);

CREATE TABLE IF NOT EXISTS web_chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id TEXT NOT NULL REFERENCES web_chat_threads(id) ON DELETE CASCADE,
    client_id TEXT,
    role TEXT NOT NULL CHECK (role IN ('buyer', 'ai', 'manager', 'system')),
    text TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'done' CHECK (status IN ('processing', 'done', 'failed', 'cancelled')),
    UNIQUE (thread_id, client_id)
);
CREATE INDEX IF NOT EXISTS web_chat_message_thread_id ON web_chat_messages(thread_id, id);
CREATE UNIQUE INDEX IF NOT EXISTS web_chat_one_processing ON web_chat_messages(thread_id) WHERE status = 'processing';

CREATE TABLE IF NOT EXISTS web_chat_limits (
    scope TEXT NOT NULL,
    bucket INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (scope, bucket)
);
CREATE INDEX IF NOT EXISTS web_chat_limit_expiry ON web_chat_limits(expires_at);

CREATE TABLE IF NOT EXISTS web_chat_cases (
    thread_id TEXT PRIMARY KEY REFERENCES web_chat_threads(id) ON DELETE CASCADE,
    case_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS web_chat_telegram_messages (
    manager_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    thread_id TEXT NOT NULL REFERENCES web_chat_threads(id) ON DELETE CASCADE,
    case_id TEXT NOT NULL,
    PRIMARY KEY (manager_id, message_id)
);
