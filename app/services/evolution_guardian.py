"""
Evolution Guardian: Validates evolution commits against the constitution
and manages immune memory for the autopilot self-evolution system.
"""

import hashlib
import json
import logging
import re
import asyncio
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).parent.parent.parent / "data"
CONSTITUTION_FILE = DATA_DIR / "evolution_constitution.json"
MEMORY_FILE = DATA_DIR / "evolution_memory.json"

_memory_lock = Lock()


class EvolutionGuardian:
    """Validates evolution commits and manages immune memory."""

    def __init__(self):
        self._constitution_cache = None
        self._constitution_mtime = 0.0

    def load_constitution(self) -> dict:
        """Load constitution from JSON file (auto-reloads on file change)."""
        try:
            current_mtime = CONSTITUTION_FILE.stat().st_mtime if CONSTITUTION_FILE.exists() else 0.0
        except OSError:
            current_mtime = 0.0

        if self._constitution_cache is not None and (self._constitution_mtime == float('inf') or current_mtime == self._constitution_mtime):
            return self._constitution_cache

        try:
            with open(CONSTITUTION_FILE, 'r', encoding='utf-8') as f:
                self._constitution_cache = json.load(f)
                self._constitution_mtime = current_mtime
                if current_mtime != 0.0:
                    logger.info("[Guardian] Constitution loaded/reloaded from disk")
                return self._constitution_cache
        except (FileNotFoundError, json.JSONDecodeError) as e:
            logger.error(f"Failed to load constitution: {e}")
            return {}

    def save_constitution(self, constitution: dict):
        """Save constitution to JSON file and invalidate cache."""
        try:
            with open(CONSTITUTION_FILE, 'w', encoding='utf-8') as f:
                json.dump(constitution, f, indent=2, ensure_ascii=False)
            self._constitution_cache = None
            self._constitution_mtime = 0.0
            logger.info("[Guardian] Constitution saved to disk")
        except IOError as e:
            logger.error(f"Failed to save constitution: {e}")
            raise

    def reload_constitution(self):
        """Force reload constitution from disk."""
        self._constitution_cache = None
        self._constitution_mtime = 0.0
        return self.load_constitution()

    def load_memory(self) -> dict:
        """Load immune memory from JSON file."""
        with _memory_lock:
            if not MEMORY_FILE.exists():
                default = {
                    "failed_patterns": [],
                    "evolution_history": [],
                    "canary_results": [],
                    "ticket_outcomes": []
                }
                self._save_memory_internal(default)
                return default

            try:
                with open(MEMORY_FILE, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except (json.JSONDecodeError, IOError) as e:
                logger.error(f"Failed to load evolution memory: {e}")
                return {"failed_patterns": [], "evolution_history": [], "canary_results": [], "ticket_outcomes": []}

    def save_memory(self, memory: dict):
        """Save immune memory to JSON file."""
        with _memory_lock:
            self._save_memory_internal(memory)

    def _save_memory_internal(self, memory: dict):
        """Internal save (assumes lock is held)."""
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            with open(MEMORY_FILE, 'w', encoding='utf-8') as f:
                json.dump(memory, f, indent=2, ensure_ascii=False)
        except IOError as e:
            logger.error(f"Failed to save evolution memory: {e}")

    # ========== Constitution Validation ==========

    async def validate_diff(self, working_dir: str) -> Tuple[bool, List[str]]:
        """Validate git diff against constitution rules.

        Checks:
        1. No immutable files modified
        2. No dangerous patterns introduced
        3. Diff size within limits
        4. No similarity to previously failed patterns

        Args:
            working_dir: Git working directory path.

        Returns:
            (is_valid, list_of_violations)
        """
        constitution = self.load_constitution()
        if not constitution:
            return False, ["Constitution file not found or invalid"]

        violations = []

        # Step 1: Get changed files
        changed_files, lines_added, lines_deleted = await self._get_diff_stats(working_dir)
        if changed_files is None:
            return False, ["Failed to get git diff stats"]

        # Step 2: Check immutable paths
        immutable_paths = constitution.get("immutable_paths", [])
        for filepath in changed_files:
            for immutable in immutable_paths:
                if filepath.startswith(immutable) or filepath == immutable:
                    violations.append(f"IMMUTABLE: {filepath} is protected by constitution")

        # Step 3: Check diff size limits
        diff_limits = constitution.get("diff_limits", {})
        max_files = diff_limits.get("max_files_changed", 20)
        max_added = diff_limits.get("max_lines_added", 500)
        max_deleted = diff_limits.get("max_lines_deleted", 300)

        if len(changed_files) > max_files:
            violations.append(f"DIFF_SIZE: {len(changed_files)} files changed (max: {max_files})")
        if lines_added > max_added:
            violations.append(f"DIFF_SIZE: {lines_added} lines added (max: {max_added})")
        if lines_deleted > max_deleted:
            violations.append(f"DIFF_SIZE: {lines_deleted} lines deleted (max: {max_deleted})")

        # Step 4: Check dangerous patterns in diff content
        dangerous_patterns = constitution.get("dangerous_patterns", [])
        if dangerous_patterns:
            diff_content = await self._get_diff_content(working_dir)
            if diff_content:
                # Only check added lines (lines starting with +)
                added_lines = [
                    line[1:] for line in diff_content.split('\n')
                    if line.startswith('+') and not line.startswith('+++')
                ]
                added_text = '\n'.join(added_lines)

                for pattern in dangerous_patterns:
                    try:
                        matches = re.findall(pattern, added_text)
                        if matches:
                            violations.append(f"DANGEROUS: Pattern '{pattern}' found in added code")
                    except re.error:
                        logger.warning(f"Invalid regex in dangerous_patterns: {pattern}")

                # Step 5: Detect DB schema changes (flag for auto-migration, not a violation)
                schema_change_patterns = [
                    r"Column\s*\(",
                    r"class\s+\w+\s*\(\s*Base\s*\)",
                    r"__tablename__\s*=",
                ]
                self._schema_change_detected = False
                for pattern in schema_change_patterns:
                    try:
                        if re.search(pattern, added_text):
                            self._schema_change_detected = True
                            logger.info(f"[Guardian] Schema change detected: {pattern}. Auto-migration will run.")
                            break
                    except re.error:
                        pass

                # Block direct SQL DDL (AI should modify models, not raw SQL)
                raw_ddl_patterns = [
                    r"(?i)DROP\s+TABLE",
                    r"(?i)DROP\s+DATABASE",
                    r"(?i)TRUNCATE\s+",
                ]
                for pattern in raw_ddl_patterns:
                    try:
                        if re.search(pattern, added_text):
                            violations.append(
                                f"DB_SCHEMA: Destructive SQL detected ('{pattern}'). "
                                f"Use SQLAlchemy model changes instead of raw DDL."
                            )
                            break
                    except re.error:
                        pass

                # Step 6: Check ODD prohibited keywords
                odd = constitution.get("operational_design_domain", {})
                prohibited_keywords = odd.get("prohibited_keywords", [])
                for keyword in prohibited_keywords:
                    try:
                        if re.search(re.escape(keyword), added_text, re.IGNORECASE):
                            violations.append(
                                f"ODD: Prohibited keyword '{keyword}' found in added code. "
                                f"This type of change is outside the operational design domain."
                            )
                    except re.error:
                        pass

        if violations:
            logger.warning(f"Constitution violations found: {violations}")
        else:
            logger.info("Constitution validation passed")

        return len(violations) == 0, violations

    @property
    def schema_change_detected(self) -> bool:
        """Whether the last validate_diff found schema changes that need migration."""
        return getattr(self, '_schema_change_detected', False)

    async def run_auto_migration(self) -> Tuple[bool, str]:
        """Run auto-migration by syncing SQLAlchemy models to MySQL.

        1. Creates missing tables (create_all)
        2. Adds missing columns to existing tables (ALTER TABLE ADD COLUMN)
        Does NOT drop existing columns/tables (safe).

        Returns:
            (success, message)
        """
        try:
            from app.models.database import engine, Base
            from sqlalchemy import text as sql_text, inspect as sa_inspect

            # Step 1: Create missing tables
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)

            # Step 2: Add missing columns to existing tables
            added_columns = []
            async with engine.begin() as conn:
                # Get current DB columns
                db_columns = {}
                result = await conn.execute(sql_text(
                    "SELECT TABLE_NAME, COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE()"
                ))
                for row in result.all():
                    table = row[0]
                    col = row[1]
                    if table not in db_columns:
                        db_columns[table] = set()
                    db_columns[table].add(col)

                # Compare with model definitions
                for table_name, table in Base.metadata.tables.items():
                    if table_name not in db_columns:
                        continue  # New table, already created by create_all

                    existing_cols = db_columns.get(table_name, set())
                    for column in table.columns:
                        if column.name not in existing_cols:
                            # Build ALTER TABLE ADD COLUMN
                            col_type = column.type.compile(dialect=engine.dialect)
                            nullable = "NULL" if column.nullable else "NOT NULL"
                            default = ""
                            if column.default is not None and column.default.arg is not None:
                                default_val = column.default.arg
                                if callable(default_val):
                                    default = ""  # Skip callable defaults
                                elif isinstance(default_val, str):
                                    default = f"DEFAULT '{default_val}'"
                                elif isinstance(default_val, bool):
                                    default = f"DEFAULT {1 if default_val else 0}"
                                elif isinstance(default_val, (int, float)):
                                    default = f"DEFAULT {default_val}"

                            sql = f"ALTER TABLE `{table_name}` ADD COLUMN `{column.name}` {col_type} {nullable} {default}"
                            try:
                                await conn.execute(sql_text(sql.strip()))
                                added_columns.append(f"{table_name}.{column.name}")
                                logger.info(f"[Guardian] Added column: {table_name}.{column.name} ({col_type})")
                            except Exception as col_err:
                                if "Duplicate column" in str(col_err):
                                    pass  # Already exists, safe to ignore
                                else:
                                    logger.warning(f"[Guardian] Failed to add column {table_name}.{column.name}: {col_err}")

            if added_columns:
                msg = f"Schema synced: added {len(added_columns)} column(s): {', '.join(added_columns)}"
            else:
                msg = "Schema synced (no changes needed)"
            logger.info(f"[Guardian] Auto-migration completed: {msg}")
            return True, msg
        except Exception as e:
            logger.error(f"[Guardian] Auto-migration failed: {e}")
            return False, str(e)

    async def save_schema_snapshot(self) -> dict:
        """Save current DB schema as snapshot for rollback reference.

        Returns dict of {table_name: [column_names]}.
        """
        try:
            from sqlalchemy import text as sql_text
            from app.models import async_session_maker

            async with async_session_maker() as db:
                result = await db.execute(sql_text(
                    "SELECT TABLE_NAME, COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() ORDER BY TABLE_NAME, ORDINAL_POSITION"
                ))
                rows = result.all()

            snapshot = {}
            for table, column in rows:
                if table not in snapshot:
                    snapshot[table] = []
                snapshot[table].append(column)

            # Save to memory
            memory = self.load_memory()
            memory["schema_snapshot"] = snapshot
            memory["schema_snapshot_time"] = datetime.now().isoformat()
            self.save_memory(memory)

            logger.info(f"[Guardian] Schema snapshot saved: {len(snapshot)} tables")
            return snapshot
        except Exception as e:
            logger.error(f"[Guardian] Failed to save schema snapshot: {e}")
            return {}

    async def _get_diff_stats(self, working_dir: str) -> Tuple[Optional[List[str]], int, int]:
        """Get changed files and line counts from git diff."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "git", "diff", "--stat", "--numstat", "HEAD~1",
                cwd=working_dir,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)

            if proc.returncode != 0:
                logger.error(f"git diff --stat failed: {stderr.decode()}")
                return None, 0, 0

            changed_files = []
            total_added = 0
            total_deleted = 0

            for line in stdout.decode().strip().split('\n'):
                if not line.strip():
                    continue
                parts = line.split('\t')
                if len(parts) >= 3:
                    try:
                        added = int(parts[0]) if parts[0] != '-' else 0
                        deleted = int(parts[1]) if parts[1] != '-' else 0
                        filepath = parts[2]
                        changed_files.append(filepath)
                        total_added += added
                        total_deleted += deleted
                    except ValueError:
                        continue

            return changed_files, total_added, total_deleted
        except Exception as e:
            logger.error(f"Failed to get diff stats: {e}")
            return None, 0, 0

    async def _get_diff_content(self, working_dir: str) -> Optional[str]:
        """Get full diff content."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "git", "diff", "HEAD~1",
                cwd=working_dir,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
            return stdout.decode(errors='replace')
        except Exception as e:
            logger.error(f"Failed to get diff content: {e}")
            return None

    # ========== Immune Memory Management ==========

    def record_evolution(
        self,
        ticket_id: int,
        commit_hash: str,
        files_changed: List[str],
        description: str = "",
        success: bool = True
    ):
        """Record an evolution attempt to memory."""
        memory = self.load_memory()
        entry = {
            "ticket_id": ticket_id,
            "commit_hash": commit_hash,
            "files_changed": files_changed,
            "description": description,
            "success": success,
            "timestamp": datetime.now().isoformat(),
            "canary_complete": False
        }
        memory["evolution_history"].append(entry)

        # Keep last 100 entries
        if len(memory["evolution_history"]) > 100:
            memory["evolution_history"] = memory["evolution_history"][-100:]

        self.save_memory(memory)
        logger.info(f"Recorded evolution: ticket={ticket_id}, commit={commit_hash}, success={success}")

    def record_failed_pattern(
        self,
        ticket_id: int,
        description: str,
        failure_reason: str
    ):
        """Record a failed evolution pattern to prevent repeats."""
        memory = self.load_memory()
        pattern_hash = hashlib.md5(description.encode()).hexdigest()[:12]

        entry = {
            "pattern_hash": pattern_hash,
            "description": description[:500],
            "failure_reason": failure_reason[:500],
            "ticket_id": ticket_id,
            "timestamp": datetime.now().isoformat()
        }
        memory["failed_patterns"].append(entry)

        # Keep last 50 failed patterns
        if len(memory["failed_patterns"]) > 50:
            memory["failed_patterns"] = memory["failed_patterns"][-50:]

        self.save_memory(memory)
        logger.info(f"Recorded failed pattern: hash={pattern_hash}, ticket={ticket_id}")

    def is_similar_to_failed_pattern(self, description: str) -> Tuple[bool, str]:
        """Check if a proposed evolution matches a previously failed pattern.

        Uses simple hash comparison. For more sophisticated matching,
        could be extended with embedding similarity.

        Returns:
            (is_similar, failure_reason_if_similar)
        """
        memory = self.load_memory()
        pattern_hash = hashlib.md5(description.encode()).hexdigest()[:12]

        for pattern in memory.get("failed_patterns", []):
            if pattern.get("pattern_hash") == pattern_hash:
                return True, pattern.get("failure_reason", "Previously failed")

        return False, ""

    # ========== Canary Monitoring ==========

    def record_ticket_outcome(
        self,
        ticket_id: int,
        project_id: int,
        success: bool,
        timestamp: str
    ):
        """Record a ticket outcome for canary monitoring."""
        memory = self.load_memory()
        entry = {
            "ticket_id": ticket_id,
            "project_id": project_id,
            "success": success,
            "timestamp": timestamp
        }
        memory["ticket_outcomes"].append(entry)

        # Keep last 500 outcomes
        if len(memory["ticket_outcomes"]) > 500:
            memory["ticket_outcomes"] = memory["ticket_outcomes"][-500:]

        self.save_memory(memory)

    def get_active_canaries(self) -> List[dict]:
        """Get evolution entries that haven't completed canary monitoring."""
        memory = self.load_memory()
        return [
            e for e in memory.get("evolution_history", [])
            if not e.get("canary_complete", False) and e.get("success", False)
        ]

    def get_canary_metrics(self, evolution_timestamp: str, window_size: int = 30) -> dict:
        """Calculate success rate for tickets after a specific evolution,
        compared against the baseline (before evolution).

        Args:
            evolution_timestamp: ISO timestamp of the evolution.
            window_size: Number of tickets to evaluate.

        Returns:
            {
                "total": int, "success": int, "fail": int, "rate": float,
                "baseline_rate": float, "degraded": bool
            }
        """
        memory = self.load_memory()
        outcomes = memory.get("ticket_outcomes", [])

        # Get outcomes after the evolution timestamp
        after_evolution = [
            o for o in outcomes
            if o.get("timestamp", "") > evolution_timestamp
        ]

        # Get baseline: outcomes before the evolution (same window size)
        before_evolution = [
            o for o in outcomes
            if o.get("timestamp", "") <= evolution_timestamp
        ]
        baseline_window = before_evolution[-window_size:] if before_evolution else []

        # Calculate baseline rate
        if baseline_window:
            baseline_success = sum(1 for o in baseline_window if o.get("success", False))
            baseline_rate = baseline_success / len(baseline_window)
        else:
            baseline_rate = 1.0  # No baseline data, assume perfect

        # Take only the window
        window = after_evolution[:window_size]

        if not window:
            return {"total": 0, "success": 0, "fail": 0, "rate": 1.0,
                    "baseline_rate": baseline_rate, "degraded": False}

        success_count = sum(1 for o in window if o.get("success", False))
        fail_count = len(window) - success_count

        rate = success_count / len(window) if window else 1.0
        # Degraded = rate dropped more than 15% from baseline
        degraded = (baseline_rate - rate) > 0.15

        return {
            "total": len(window),
            "success": success_count,
            "fail": fail_count,
            "rate": rate,
            "baseline_rate": baseline_rate,
            "degraded": degraded
        }

    def mark_canary_complete(self, ticket_id: int, verdict: str):
        """Mark a canary monitoring as complete."""
        memory = self.load_memory()
        for entry in memory.get("evolution_history", []):
            if entry.get("ticket_id") == ticket_id:
                entry["canary_complete"] = True
                entry["canary_verdict"] = verdict
                break

        self.save_memory(memory)
        logger.info(f"Canary complete for ticket {ticket_id}: {verdict}")

    # ========== Error Budget ==========

    def check_error_budget(self) -> Tuple[bool, str]:
        """Check if evolution is allowed based on error budget.

        Calculates the success rate over the evaluation window.
        If below the target, evolution is frozen.

        Returns:
            (allowed: bool, reason: str)
        """
        constitution = self.load_constitution()
        budget_config = constitution.get("error_budget", {})

        if not budget_config.get("enabled", False):
            return True, "Error budget disabled"

        target_rate = budget_config.get("target_success_rate", 0.85)
        window_hours = budget_config.get("evaluation_window_hours", 168)  # 7 days
        min_tickets = budget_config.get("min_tickets_for_evaluation", 20)

        memory = self.load_memory()
        outcomes = memory.get("ticket_outcomes", [])

        # Filter to evaluation window
        cutoff = (datetime.now() - __import__('datetime').timedelta(hours=window_hours)).isoformat()
        recent = [o for o in outcomes if o.get("timestamp", "") > cutoff]

        if len(recent) < min_tickets:
            return True, f"Not enough data ({len(recent)}/{min_tickets} tickets)"

        success_count = sum(1 for o in recent if o.get("success", False))
        current_rate = success_count / len(recent)

        if current_rate >= target_rate:
            remaining = current_rate - target_rate
            return True, f"Budget OK: {current_rate:.0%} (target: {target_rate:.0%}, remaining: {remaining:.0%})"
        else:
            deficit = target_rate - current_rate
            return False, (
                f"Error budget exceeded: {current_rate:.0%} success rate "
                f"(target: {target_rate:.0%}, deficit: {deficit:.0%}, "
                f"window: {len(recent)} tickets over {window_hours}h)"
            )


# Singleton instance
evolution_guardian = EvolutionGuardian()
