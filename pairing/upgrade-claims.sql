-- Run after schema.sql and after all old Workers have stopped writing NULL.
-- Preserve unexpired budgets during the table rebuild.
CREATE TABLE claim_upgrade (
  id TEXT PRIMARY KEY, handle TEXT NOT NULL, bucket TEXT NOT NULL, expires INTEGER NOT NULL
);
INSERT INTO claim_upgrade
  SELECT id, handle, coalesce(bucket, id), expires FROM claim_attempts WHERE expires>unixepoch();
DROP TABLE claim_attempts;
ALTER TABLE claim_upgrade RENAME TO claim_attempts;
CREATE INDEX IF NOT EXISTS claim_handle ON claim_attempts(handle,expires);
CREATE INDEX IF NOT EXISTS claim_network ON claim_attempts(bucket,expires);
CREATE INDEX IF NOT EXISTS claim_expiry ON claim_attempts(expires);
