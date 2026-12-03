"""
Failure Root Cause Analysis (RCA) Service

Analyzes failed tickets to classify root cause as:
- project_issue: target project code has bugs
- factory_issue: the factory (Renaissance Factory) itself has a bug
- environment_issue: external factors (network, CLI, rate limits)
- unknown: cannot determine

If classified as factory_issue, auto-creates an evolution ticket.
Works independently of L5 immune system toggle.
"""

import json
import logging
import os
import re
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from sqlalchemy import select

from app.core import workspace_paths
from app.models import async_session_maker
from app.models.ticket import Ticket, TicketCategory, TicketStatus

logger = logging.getLogger(__name__)

# Classification constants
PROJECT_ISSUE = "project_issue"
FACTORY_ISSUE = "factory_issue"
ENVIRONMENT_ISSUE = "environment_issue"
UNKNOWN = "unknown"

RCA_TAG_PATTERN = re.compile(r'\[RCA:(\w+)\]')

MAX_DAILY_RCA_TICKETS = 3
COOLDOWN_MINUTES = 30
CROSS_PROJECT_THRESHOLD = 3  # Same error across N different projects => factory_issue
CROSS_PROJECT_WINDOW_HOURS = 24
RCA_HISTORY_MAX = 200

# Rule-based classification patterns: (compiled_regex, classification)
ENVIRONMENT_PATTERNS = [
    re.compile(r'timeout|did not respond|timed out', re.IGNORECASE),
    re.compile(r'empty.*(response|stdout)|blank response', re.IGNORECASE),
    re.compile(r'git.*(clone|fetch).*fail', re.IGNORECASE),
    re.compile(r'rate.?limit|429|quota.*(exceed|limit)', re.IGNORECASE),
    re.compile(r'(cli|command|claude).*(not found|not installed|unavailable)', re.IGNORECASE),
    re.compile(r'push\s+fail|failed to push', re.IGNORECASE),
    re.compile(r'merge.?conflict', re.IGNORECASE),
    re.compile(r'network|connection.*(refused|reset|timeout)', re.IGNORECASE),
]

FACTORY_PATTERNS = [
    re.compile(r'safety.?check.?fail', re.IGNORECASE),
    re.compile(r'configuration.?error', re.IGNORECASE),
    re.compile(r'system.?error|unexpected.*exception', re.IGNORECASE),
    re.compile(r'repository.*branch.*mismatch', re.IGNORECASE),
    re.compile(r'no.*project.*assigned|project.*not found', re.IGNORECASE),
    re.compile(r'no.*ai.*provider', re.IGNORECASE),
]

PROJECT_PATTERNS = [
    re.compile(r'bug.?loop|same.?bug.?repeated', re.IGNORECASE),
    re.compile(r'build\s+fail|compile.?error|syntax.?error', re.IGNORECASE),
    re.compile(r'test\s+fail|test.?error|assertion.?error', re.IGNORECASE),
    re.compile(r'no.*changes.*commit|nothing to commit', re.IGNORECASE),
]


class FailureRCAService:
    """Analyzes ticket failures and auto-creates evolution tickets for Factory issues."""

    def _simplify_error_pattern(self, failure_reason: str) -> str:
        """Simplify error message for cross-ticket pattern matching."""
        if not failure_reason:
            return ""
        # Remove ticket IDs, timestamps, numbers, paths
        simplified = re.sub(r'#\d+|\d{4}-\d{2}-\d{2}|/[\w/.-]+', '', failure_reason)
        simplified = re.sub(r'\d+', 'N', simplified)
        simplified = re.sub(r'\s+', ' ', simplified).strip()
        return simplified[:200]

    def classify_rule_based(self, failure_reason: str, ticket: Ticket = None) -> Optional[str]:
        """Classify failure using rule-based pattern matching.

        Returns classification string or None if ambiguous.
        """
        if not failure_reason:
            return None

        # Check cross-project pattern first
        cross_result = self._check_cross_project_pattern(failure_reason)
        if cross_result:
            return cross_result

        # Environment patterns
        for pattern in ENVIRONMENT_PATTERNS:
            if pattern.search(failure_reason):
                return ENVIRONMENT_ISSUE

        # Factory patterns
        for pattern in FACTORY_PATTERNS:
            if pattern.search(failure_reason):
                return FACTORY_ISSUE

        # Project patterns
        for pattern in PROJECT_PATTERNS:
            if pattern.search(failure_reason):
                return PROJECT_ISSUE

        # Max retry wrapper - try to classify the underlying reason
        max_retry_match = re.search(r'Max retry.*exceeded:\s*(.+?)(?:\s+error occurred|\s*$)', failure_reason, re.IGNORECASE)
        if max_retry_match:
            underlying = max_retry_match.group(1).strip()
            return self.classify_rule_based(underlying, ticket)

        return None

    def _check_cross_project_pattern(self, failure_reason: str) -> Optional[str]:
        """Check if same error appears across multiple projects (=> factory_issue)."""
        from app.services.evolution_guardian import evolution_guardian

        simplified = self._simplify_error_pattern(failure_reason)
        if not simplified:
            return None

        memory = evolution_guardian.load_memory()
        rca_history = memory.get("rca_history", [])

        cutoff = (datetime.now() - timedelta(hours=CROSS_PROJECT_WINDOW_HOURS)).isoformat()
        recent = [
            entry for entry in rca_history
            if entry.get("timestamp", "") > cutoff
        ]

        # Find entries with similar error pattern
        matching_project_ids = set()
        for entry in recent:
            if entry.get("simplified_error") == simplified:
                matching_project_ids.add(entry.get("project_id"))

        if len(matching_project_ids) >= CROSS_PROJECT_THRESHOLD:
            logger.info(
                f"[RCA] Cross-project pattern detected: '{simplified[:60]}' across {len(matching_project_ids)} projects"
            )
            return FACTORY_ISSUE

        return None

    async def classify_ai_based(self, ticket: Ticket) -> dict:
        """Classify failure using AI (sonnet model) as fallback.

        Returns: {"classification": str, "reasoning": str, "suggested_fix": str}
        """
        from app.services.claude_service import claude_service

        prompt = f"""You are analyzing why a ticket failed in the Renaissance Factory system (an automated AI ticket-processing factory).

Ticket: #{ticket.id} "{ticket.title}"
Project ID: {ticket.project_id}
Category: {ticket.category.value if ticket.category else "unknown"}
Failure reason: {ticket.failure_reason or "N/A"}
AI work summary: {(ticket.solution or "N/A")[:500]}
Retry count: {ticket.retry_count}

Classify the root cause as exactly one of:
- "project_issue": The target project's code has bugs or the task requirements are impossible
- "factory_issue": the factory (Renaissance Factory) itself has a bug (wrong guide template, broken pipeline, bad prompt, misconfiguration)
- "environment_issue": External factors (network, CLI unavailable, rate limits, infrastructure)
- "unknown": Cannot determine from available information

        Respond in this exact JSON format:
{{"classification": "...", "reasoning": "brief explanation in 1-2 sentences", "suggested_fix": "one-line actionable suggestion"}}"""

        try:
            result, phase_result = await claude_service._run_json_phase_via_pty(
                phase_name="failure_rca_classification",
                prompt=prompt,
                model="sonnet",
                cwd=workspace_paths.prompt_only_cwd(),   # classification from ticket text only
                session_key=f"failure_rca:{ticket.id}",
                ticket_id=ticket.id,
                metadata={"project_id": ticket.project_id, "retry_count": ticket.retry_count},
            )
            if not result:
                logger.warning(
                    "[RCA] Empty/invalid AI classification response (session=%s, status=%s)",
                    phase_result.session_id,
                    phase_result.status,
                )
                return {"classification": UNKNOWN, "reasoning": "Empty AI response", "suggested_fix": ""}
            if "classification" not in result:
                return {"classification": UNKNOWN, "reasoning": "Failed to parse AI response", "suggested_fix": ""}

            classification = result.get("classification", UNKNOWN)
            if classification not in (PROJECT_ISSUE, FACTORY_ISSUE, ENVIRONMENT_ISSUE, UNKNOWN):
                classification = UNKNOWN

            return {
                "classification": classification,
                "reasoning": str(result.get("reasoning", "")),
                "suggested_fix": str(result.get("suggested_fix", ""))
            }
        except Exception as e:
            logger.error(f"[RCA] AI classification error: {e}")
            return {"classification": UNKNOWN, "reasoning": f"AI error: {e}", "suggested_fix": ""}

    async def _tag_ticket_with_classification(self, db, ticket: Ticket, classification: str):
        """Prepend [RCA:classification] tag to ticket.failure_reason."""
        tag = f"[RCA:{classification}]"

        # Don't double-tag
        if ticket.failure_reason and RCA_TAG_PATTERN.search(ticket.failure_reason):
            return

        if ticket.failure_reason:
            ticket.failure_reason = f"{tag} {ticket.failure_reason}"
        else:
            ticket.failure_reason = tag

        await db.commit()

    def _record_rca_history(self, ticket: Ticket, classification: str, failure_reason: str):
        """Record RCA result to evolution_memory.json for cross-ticket analysis."""
        from app.services.evolution_guardian import evolution_guardian

        memory = evolution_guardian.load_memory()
        if "rca_history" not in memory:
            memory["rca_history"] = []

        memory["rca_history"].append({
            "ticket_id": ticket.id,
            "project_id": ticket.project_id,
            "classification": classification,
            "simplified_error": self._simplify_error_pattern(failure_reason),
            "timestamp": datetime.now().isoformat()
        })

        # Truncate to max size
        if len(memory["rca_history"]) > RCA_HISTORY_MAX:
            memory["rca_history"] = memory["rca_history"][-RCA_HISTORY_MAX:]

        evolution_guardian.save_memory(memory)

    async def _should_create_rca_ticket(self) -> bool:
        """Check cooldown and daily limits for RCA ticket creation."""
        from app.services.evolution_guardian import evolution_guardian

        # Must have the factory project configured
        from app.core.identity import factory_project_id
        if factory_project_id() is None:
            logger.debug("[RCA] FACTORY_PROJECT_ID not configured, skipping RCA ticket creation")
            return False

        memory = evolution_guardian.load_memory()

        # Check cooldown
        last_time_str = memory.get("last_rca_ticket_time")
        if last_time_str:
            try:
                last_time = datetime.fromisoformat(last_time_str)
                if datetime.now() - last_time < timedelta(minutes=COOLDOWN_MINUTES):
                    logger.debug("[RCA] Cooldown active, skipping ticket creation")
                    return False
            except (ValueError, TypeError):
                pass

        # Check daily limit
        today_str = datetime.now().strftime("%Y-%m-%d")
        daily_counts = memory.get("rca_daily_count", {})
        if daily_counts.get(today_str, 0) >= MAX_DAILY_RCA_TICKETS:
            logger.debug("[RCA] Daily limit reached, skipping ticket creation")
            return False

        return True

    async def _has_open_rca_ticket(self) -> bool:
        """Check if there's already an open RCA-Fix ticket."""
        async with async_session_maker() as db:
            result = await db.execute(
                select(Ticket).where(
                    Ticket.title.like("[RCA-Fix]%"),
                    Ticket.status.in_([TicketStatus.REGISTERED, TicketStatus.PROCESSING])
                )
            )
            return result.scalar_one_or_none() is not None

    async def _create_evolution_ticket(self, ticket: Ticket, detail: dict) -> Optional[int]:
        """Create an evolution ticket for a factory issue."""
        from app.services.evolution_guardian import evolution_guardian

        if not await self._should_create_rca_ticket():
            return None

        if await self._has_open_rca_ticket():
            logger.debug("[RCA] Open RCA ticket exists, skipping")
            return None

        from app.core.identity import factory_project_id
        evo_project_id = factory_project_id()
        if not evo_project_id:
            return None

        suggested_fix = detail.get("suggested_fix", "Analyze and fix factory issue")
        title = f"[RCA-Fix] {suggested_fix[:80]}"
        if len(title) > 100:
            title = title[:97] + "..."

        description = f"""## Factory Issue (Auto-generated by RCA)

### Failed Ticket
- ID: #{ticket.id}
- Title: {ticket.title}
- Project ID: {ticket.project_id}
- Category: {ticket.category.value if ticket.category else "N/A"}
- Retry Count: {ticket.retry_count}

### Failure Reason
{ticket.failure_reason or "N/A"}

### RCA Analysis
- Classification: factory_issue
- Reasoning: {detail.get("reasoning", "N/A")}

### Suggested Fix
{detail.get("suggested_fix", "N/A")}

### Instructions
Analyze the factory system code to find and fix the root cause of this failure.
Check prompt templates, service logic, pipeline configuration, and guide templates.
The fix should prevent this type of failure from recurring.
"""

        async with async_session_maker() as db:
            new_ticket = Ticket(
                title=title,
                description=description,
                project_id=evo_project_id,
                category=TicketCategory.BUG,
                status=TicketStatus.REGISTERED,
                recommended_model="opus"
            )
            db.add(new_ticket)
            await db.commit()
            await db.refresh(new_ticket)

            # Update memory: cooldown + daily count
            memory = evolution_guardian.load_memory()
            memory["last_rca_ticket_time"] = datetime.now().isoformat()
            today_str = datetime.now().strftime("%Y-%m-%d")
            if "rca_daily_count" not in memory:
                memory["rca_daily_count"] = {}
            memory["rca_daily_count"][today_str] = memory["rca_daily_count"].get(today_str, 0) + 1
            # Clean old daily counts (keep 7 days)
            cutoff = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
            memory["rca_daily_count"] = {
                k: v for k, v in memory["rca_daily_count"].items() if k >= cutoff
            }
            evolution_guardian.save_memory(memory)

            logger.info(f"[RCA] Created evolution ticket #{new_ticket.id}: {title}")
            return new_ticket.id

    @staticmethod
    def _build_rule_based_detail(classification: str, failure_reason: str) -> dict:
        """Build detail dict with suggested_fix for rule-based classifications."""
        suggestions = {
            ENVIRONMENT_ISSUE: {
                "reasoning": "환경/인프라 문제로 판정 (네트워크, CLI, 외부 서비스)",
                "suggested_fix": "네트워크 연결, CLI 상태, 외부 서비스 가용성 확인"
            },
            FACTORY_ISSUE: {
                "reasoning": f"Factory 시스템 자체 문제로 판정: {failure_reason[:100]}",
                "suggested_fix": "프롬프트 템플릿, 파이프라인 설정, 서비스 로직 점검 필요"
            },
            PROJECT_ISSUE: {
                "reasoning": "대상 프로젝트 코드 문제로 판정 (빌드 실패, 테스트 실패, 버그 루프)",
                "suggested_fix": "프로젝트 코드 수정 필요 (Factory 수정 불필요)"
            },
        }
        return suggestions.get(classification, {"reasoning": "Rule-based pattern match", "suggested_fix": ""})

    async def analyze_and_act(self, ticket_id: int, failure_reason: str):
        """Main entry point. Classifies failure and optionally creates evolution ticket.

        Designed to run as fire-and-forget via asyncio.create_task().
        Opens its own DB session and never propagates exceptions.
        """
        try:
            async with async_session_maker() as db:
                result = await db.execute(select(Ticket).where(Ticket.id == ticket_id))
                ticket = result.scalar_one_or_none()
                if not ticket:
                    return

                # Skip if already analyzed
                if ticket.failure_reason and RCA_TAG_PATTERN.search(ticket.failure_reason):
                    return

                # Step 1: Rule-based classification
                classification = self.classify_rule_based(failure_reason, ticket)
                detail = self._build_rule_based_detail(classification, failure_reason)

                # Step 2: AI fallback if ambiguous
                if classification is None:
                    detail = await self.classify_ai_based(ticket)
                    classification = detail.get("classification", UNKNOWN)

                # Step 3: Tag ticket with classification
                await self._tag_ticket_with_classification(db, ticket, classification)

                # Step 4: Record to RCA history
                self._record_rca_history(ticket, classification, failure_reason)

                # Step 5: Create evolution ticket if factory issue
                if classification == FACTORY_ISSUE:
                    await self._create_evolution_ticket(ticket, detail)

                logger.info(f"[RCA] Ticket #{ticket_id} classified as {classification}")

        except Exception as e:
            logger.error(f"[RCA] Failed to analyze ticket {ticket_id}: {e}")


# Singleton instance
failure_rca_service = FailureRCAService()
