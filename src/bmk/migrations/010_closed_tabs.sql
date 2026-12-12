-- 010: a Safari tab that is no longer open on its device. Set by the scan when a tab that an earlier scan
-- saw is missing from the device's latest list; cleared when the tab is seen again.
ALTER TABLE sources ADD COLUMN closed_at TEXT;
