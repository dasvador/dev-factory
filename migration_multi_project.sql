-- Multi-Project Architecture Migration Script
-- Date: 2026-01-15
-- Description: Migrate from single-project to multi-project structure
-- Note: NO foreign key constraints (REFERENCES privilege not available)

-- ============================================================================
-- STEP 1: Create projects table
-- ============================================================================

CREATE TABLE IF NOT EXISTS projects (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(255) NOT NULL UNIQUE,
    project_type ENUM('fe', 'be') NOT NULL,
    repository_url VARCHAR(512) NOT NULL,
    repository_branch VARCHAR(255) DEFAULT NULL,
    is_active BOOLEAN DEFAULT TRUE,
    display_order INT DEFAULT 0,
    created_time DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_time DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    INDEX idx_is_active (is_active),
    INDEX idx_project_type (project_type),
    INDEX idx_display_order (display_order)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- ============================================================================
-- STEP 2: Alter tickets table
-- ============================================================================

-- Add project reference columns
ALTER TABLE tickets
ADD COLUMN fe_project_id INT DEFAULT NULL AFTER type,
ADD COLUMN be_project_id INT DEFAULT NULL AFTER fe_project_id;

-- Add composite indexes for filtering (without FK constraints)
CREATE INDEX idx_tickets_fe_project ON tickets(fe_project_id);
CREATE INDEX idx_tickets_be_project ON tickets(be_project_id);
CREATE INDEX idx_tickets_fe_project_status ON tickets(fe_project_id, status);
CREATE INDEX idx_tickets_be_project_status ON tickets(be_project_id, status);

-- ============================================================================
-- STEP 3: Alter test_execution_reports table
-- ============================================================================

ALTER TABLE test_execution_reports
ADD COLUMN project_id INT DEFAULT NULL AFTER app_type;

-- Add index for filtering (without FK constraint)
CREATE INDEX idx_test_reports_project ON test_execution_reports(project_id);

-- ============================================================================
-- STEP 4: Verification
-- ============================================================================

-- Verify projects table created
SHOW CREATE TABLE projects;

-- Verify tickets table altered
SHOW CREATE TABLE tickets;

-- Verify test_execution_reports table altered
SHOW CREATE TABLE test_execution_reports;

-- Show all indexes on tickets
SHOW INDEX FROM tickets;

SELECT 'Migration completed successfully!' AS status;
