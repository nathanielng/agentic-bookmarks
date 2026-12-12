-- 011: cloud sync (PLAN06). Changes made in the cloud arrive as operations; applied_ops records the ones
-- already handled. classified_for is the category list a bookmark was last classified against, so a
-- scheduled run doesn't ask the model about the same bookmark again.
CREATE TABLE applied_ops (
  op_id      TEXT PRIMARY KEY,
  op_type    TEXT,
  applied_at TEXT NOT NULL,
  outcome    TEXT NOT NULL CHECK (outcome IN ('applied', 'skipped', 'failed')),
  detail     TEXT
);
ALTER TABLE bookmarks ADD COLUMN classified_for TEXT;
