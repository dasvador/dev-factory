-- Migration: Add retry_count to tickets table
-- Date: 2026-02-05
-- Description: Add retry_count field to track automatic retry attempts for timeout/conflict errors

ALTER TABLE tickets
ADD COLUMN retry_count INT NOT NULL DEFAULT 0 COMMENT '자동 재시도 횟수 (timeout/conflict)';

-- Add comment to explain the field
ALTER TABLE tickets
MODIFY COLUMN retry_count INT NOT NULL DEFAULT 0 COMMENT '자동 재시도 횟수 (timeout/conflict시 증가, 수동 재등록시 0으로 초기화)';
