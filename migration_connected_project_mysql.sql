-- Migration: Add connected_project_id to projects table (MySQL)
-- Date: 2026-01-23
-- Description: Add 1:1 relationship between mobile and API projects

-- Add connected_project_id column
ALTER TABLE projects
ADD COLUMN connected_project_id INT NULL AFTER repository_branch;

-- Add index for better query performance
CREATE INDEX idx_connected_project_id ON projects(connected_project_id);

-- Add comment
ALTER TABLE projects
MODIFY COLUMN connected_project_id INT NULL COMMENT '1:1 relationship: mobile <-> API project';
