-- How a commit's hash was made (D-138). Those made before now (1) were hashed over JSON in an order
-- the database doesn't keep, so nothing can recompute them; new ones (2) can be checked.
ALTER TABLE commits ADD COLUMN IF NOT EXISTS hash_version SMALLINT NOT NULL DEFAULT 1;
