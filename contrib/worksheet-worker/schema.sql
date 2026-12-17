-- claude-worksheet の外の置き場（D1）。何度入れても同じ（IF NOT EXISTS）。仕様は docs/worksheet.md
CREATE TABLE IF NOT EXISTS worksheets (
  id TEXT PRIMARY KEY,              -- ワークシートの ID（22 字。手元の ID と同じ）
  title TEXT NOT NULL,
  html TEXT NOT NULL,               -- 置いた頁（1 MiB まで）
  created INTEGER NOT NULL,         -- 秒（UNIX 時刻）
  expires INTEGER NOT NULL,         -- 秒。これを過ぎたら読むときに断り、cron が消す
  max_bytes INTEGER NOT NULL,       -- 返答 1 件の上限（手元の relay.max_bytes）
  max_replies INTEGER NOT NULL,     -- 預かる返答の数の上限
  replies INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS worksheets_expires ON worksheets(expires);
CREATE TABLE IF NOT EXISTS links (
  token_hash TEXT PRIMARY KEY,      -- URL の token の SHA-256（token そのものは置かない）
  ws_id TEXT NOT NULL,
  name TEXT                         -- --to の名前（共用の URL なら NULL）
);
CREATE INDEX IF NOT EXISTS links_ws ON links(ws_id);
CREATE TABLE IF NOT EXISTS replies (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,  -- 手元の続きの位置
  ws_id TEXT NOT NULL,
  via TEXT NOT NULL,                -- 返答の流れ（link。段 3 で login・owner）
  name TEXT,
  value TEXT NOT NULL,              -- {"value": …} の value を JSON にしたもの
  at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS replies_via_seq ON replies(via, seq);
CREATE INDEX IF NOT EXISTS replies_ws ON replies(ws_id);
