-- Migration: Add connected_project_id to projects table (SQLite)
-- Date: 2026-01-23
-- Description: Add 1:1 relationship between mobile and API projects

-- SQLite doesn't support ADD COLUMN with AFTER, so we just add it
ALTER TABLE projects
ADD COLUMN connected_project_id INTEGER NULL;

-- Add index for better query performance
CREATE INDEX IF NOT EXISTS idx_connected_project_id ON projects(connected_project_id);
