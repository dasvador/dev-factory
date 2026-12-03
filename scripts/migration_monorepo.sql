-- Monorepo integration migration
-- Run this against the dev_factory database

-- 1. New table: spec_generations
CREATE TABLE IF NOT EXISTS spec_generations (
    id INT AUTO_INCREMENT PRIMARY KEY,
    project_id INT NULL,
    idea_text TEXT NOT NULL,
    service_name VARCHAR(255) NULL,
    spec_summary TEXT NULL,
    dev_summary TEXT NULL,
    review_summary TEXT NULL,
    output_dir VARCHAR(512) NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'pending',
    failure_reason TEXT NULL,
    created_time DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_time DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
);

-- 2. New table: design_generations
CREATE TABLE IF NOT EXISTS design_generations (
    id INT AUTO_INCREMENT PRIMARY KEY,
    spec_generation_id INT NULL,
    project_id INT NULL,
    spec_content TEXT NOT NULL,
    design_prompt TEXT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'pending',
    design_count INT DEFAULT 0,
    output_dir VARCHAR(512) NULL,
    failure_reason TEXT NULL,
    created_time DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_time DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
);

-- 3. New table: ci_test_results
CREATE TABLE IF NOT EXISTS ci_test_results (
    id INT AUTO_INCREMENT PRIMARY KEY,
    request_id INT NOT NULL,
    test_type VARCHAR(20) NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'PENDING',
    total_tests INT DEFAULT 0,
    passed_tests INT DEFAULT 0,
    failed_tests INT DEFAULT 0,
    line_coverage DECIMAL(5,2) NULL,
    branch_coverage DECIMAL(5,2) NULL,
    function_coverage DECIMAL(5,2) NULL,
    error_message TEXT NULL,
    raw_output LONGTEXT NULL,
    commit_hash VARCHAR(40) NULL,
    test_items JSON NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_request_id (request_id),
    INDEX idx_status (status)
);

-- 4. Add pipeline_stage to projects
ALTER TABLE projects ADD COLUMN IF NOT EXISTS pipeline_stage VARCHAR(30) DEFAULT 'idle';

-- 5. Add new columns to ci_test_request
ALTER TABLE ci_test_request ADD COLUMN IF NOT EXISTS working_dir VARCHAR(512) DEFAULT '.';
ALTER TABLE ci_test_request ADD COLUMN IF NOT EXISTS env_vars JSON NULL;
ALTER TABLE ci_test_request ADD COLUMN IF NOT EXISTS dependencies JSON NULL;
ALTER TABLE ci_test_request ADD COLUMN IF NOT EXISTS last_ci_id INT NULL;
ALTER TABLE ci_test_request ADD COLUMN IF NOT EXISTS escalation_reason TEXT NULL;
ALTER TABLE ci_test_request ADD COLUMN IF NOT EXISTS bug_ticket_content TEXT NULL;
ALTER TABLE ci_test_request ADD COLUMN IF NOT EXISTS updated_at DATETIME NULL;
ALTER TABLE ci_test_request MODIFY COLUMN status VARCHAR(20) NOT NULL;
