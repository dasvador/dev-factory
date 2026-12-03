-- Migration: Consolidate fe_project_id and be_project_id into single project_id
-- Date: 2026-01-15
-- Description: Simplify ticket-project relationship by using single project_id field

-- Step 1: Add new project_id column
ALTER TABLE tickets ADD COLUMN project_id INT NULL AFTER type;

-- Step 2: Migrate existing data
-- For FE tickets, use fe_project_id
UPDATE tickets SET project_id = fe_project_id WHERE type = 'fe' AND fe_project_id IS NOT NULL;

-- For BE tickets, use be_project_id
UPDATE tickets SET project_id = be_project_id WHERE type = 'be' AND be_project_id IS NOT NULL;

-- For FULLSTACK tickets, prefer fe_project_id, fallback to be_project_id
UPDATE tickets SET project_id = fe_project_id WHERE type = 'fullstack' AND fe_project_id IS NOT NULL;
UPDATE tickets SET project_id = be_project_id WHERE type = 'fullstack' AND project_id IS NULL AND be_project_id IS NOT NULL;

-- Convert FULLSTACK tickets to FE or BE based on which project_id was used
-- If fe_project_id was used, change type to 'fe'
UPDATE tickets t
JOIN projects p ON t.project_id = p.id
SET t.type = p.project_type
WHERE t.type = 'fullstack';

-- Step 3: Consolidate commit fields
ALTER TABLE tickets ADD COLUMN commit_hash VARCHAR(64) NULL AFTER status;
ALTER TABLE tickets ADD COLUMN commit_url VARCHAR(512) NULL AFTER commit_hash;

-- Migrate commit data (prefer fe, fallback to be)
UPDATE tickets SET commit_hash = commit_hash_fe WHERE commit_hash_fe IS NOT NULL;
UPDATE tickets SET commit_hash = commit_hash_be WHERE commit_hash IS NULL AND commit_hash_be IS NOT NULL;
UPDATE tickets SET commit_url = commit_url_fe WHERE commit_url_fe IS NOT NULL;
UPDATE tickets SET commit_url = commit_url_be WHERE commit_url IS NULL AND commit_url_be IS NOT NULL;

-- Step 4: Drop old columns
ALTER TABLE tickets DROP COLUMN fe_project_id;
ALTER TABLE tickets DROP COLUMN be_project_id;
ALTER TABLE tickets DROP COLUMN commit_hash_fe;
ALTER TABLE tickets DROP COLUMN commit_url_fe;
ALTER TABLE tickets DROP COLUMN commit_hash_be;
ALTER TABLE tickets DROP COLUMN commit_url_be;

-- Step 5: Verify migration
SELECT
    type,
    COUNT(*) as count,
    COUNT(project_id) as with_project,
    COUNT(*) - COUNT(project_id) as without_project
FROM tickets
GROUP BY type;
