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
  id TEXT PRIMARY KEY, handle TEXT NOT NULL, bucket TEXT NOT NULL, expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS claim_handle ON claim_attempts(handle,expires);
CREATE INDEX IF NOT EXISTS claim_network ON claim_attempts(bucket,expires);
CREATE INDEX IF NOT EXISTS claim_expiry ON claim_attempts(expires);

-- v2 sessions are separate from legacy six-digit pairs. Tombstones (ready=-1)
-- stay until the original expiry; capacity includes them to bound storage churn.
CREATE TABLE IF NOT EXISTS pairs_v2 (
  code TEXT PRIMARY KEY, ticket TEXT UNIQUE NOT NULL, proof TEXT UNIQUE NOT NULL,
  bucket TEXT NOT NULL, handle TEXT, ready INTEGER NOT NULL DEFAULT 0, expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS pairs_v2_handle ON pairs_v2(handle);
CREATE INDEX IF NOT EXISTS pairs_v2_expiry ON pairs_v2(expires);
CREATE INDEX IF NOT EXISTS pairs_v2_network ON pairs_v2(bucket,expires);
CREATE TABLE IF NOT EXISTS server_networks (
  handle TEXT PRIMARY KEY, bucket TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS server_network_bucket ON server_networks(bucket);
