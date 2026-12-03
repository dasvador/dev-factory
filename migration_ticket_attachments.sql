-- Migration: Create ticket_attachments table
-- Date: 2026-01-19
-- Description: Add table for storing ticket attachment metadata

CREATE TABLE IF NOT EXISTS ticket_attachments (
    id INT AUTO_INCREMENT PRIMARY KEY,

    -- Ticket reference (0 means unassigned/temporary)
    -- Note: No FK constraint due to MySQL REFERENCES privilege limitation
    ticket_id INT NOT NULL DEFAULT 0,

    -- File information
    original_filename VARCHAR(255) NOT NULL,
    storage_path VARCHAR(512) NOT NULL,
    file_size BIGINT NOT NULL,
    content_type VARCHAR(100) NOT NULL,
    checksum VARCHAR(64) NULL,  -- SHA256 checksum

    -- Image metadata (NULL for non-image files)
    width INT NULL,
    height INT NULL,
    is_compressed TINYINT(1) NOT NULL DEFAULT 0,

    -- Timestamps
    created_time DATETIME DEFAULT CURRENT_TIMESTAMP,

    -- Indexes
    INDEX idx_ticket_id (ticket_id),
    INDEX idx_created_time (created_time)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Add comment to table
ALTER TABLE ticket_attachments
COMMENT = 'Stores metadata for ticket attachments (images, files)';
