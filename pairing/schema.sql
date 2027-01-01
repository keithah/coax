CREATE TABLE IF NOT EXISTS servers (
  handle TEXT PRIMARY KEY, id TEXT NOT NULL, url TEXT NOT NULL, expires INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS pairs (
  code TEXT PRIMARY KEY, ticket TEXT UNIQUE NOT NULL, proof TEXT UNIQUE NOT NULL,
  handle TEXT, ready INTEGER DEFAULT 0, expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS pairs_handle ON pairs(handle);
CREATE INDEX IF NOT EXISTS pairs_expiry ON pairs(expires);
CREATE INDEX IF NOT EXISTS server_expiry ON servers(expires);
CREATE TABLE IF NOT EXISTS claim_attempts (
  id TEXT PRIMARY KEY, handle TEXT NOT NULL, bucket TEXT, expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS claim_handle ON claim_attempts(handle,expires);
CREATE INDEX IF NOT EXISTS claim_failures ON claim_attempts(bucket,expires) WHERE bucket IS NOT NULL;
CREATE INDEX IF NOT EXISTS claim_expiry ON claim_attempts(expires);
