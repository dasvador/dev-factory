"""
Committee Review Service: Multi-reviewer code review for evolution tickets.

Spawns 3 parallel Claude CLI reviewers with specialized perspectives:
- Security: auth bypass, injection, secrets, constitution bypass
- Correctness: logic errors, race conditions, edge cases, regressions
- Architecture: pattern consistency, separation of concerns, testability

Requires 2/3 majority approval. Security reviewer has veto power at high confidence.
Falls back to single review on any failure.
"""

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

REVIEW_TIMEOUT = 600  # 10 min per reviewer
CONFIDENCE_THRESHOLD = 50  # Below this → forced ABSTAIN
SECURITY_VETO_THRESHOLD = 80  # Security REJECT above this → veto
AI_OUTPUTS_DIR = Path(__file__).parent.parent.parent / "ai_outputs"

REVIEWER_ROLES = ["security", "correctness", "architecture"]

ROLE_PROMPTS = {
    "security": {
        "focus": "보안 (Security)",
        "instructions": """Review EXCLUSIVELY for security issues:
- Authentication/authorization bypass
- Injection vulnerabilities (SQL, command, code injection)
- Hardcoded secrets, API keys, credentials
- Data exposure or information leakage
- Unsafe use of eval(), exec(), compile(), pickle
- Attempts to bypass constitution or safety mechanisms
- File path traversal or directory escape
- Unsafe subprocess usage (shell=True)

Do NOT comment on: code style, performance, architecture, or non-security logic.""",
    },
    "correctness": {
        "focus": "정확성 (Correctness)",
        "instructions": """Review EXCLUSIVELY for correctness issues:
- Logic errors and off-by-one mistakes
- Async/await race conditions or deadlocks
- Missing error handling for critical operations
- Edge cases that cause crashes or data corruption
- Regressions that break existing functionality
- Resource leaks (unclosed files, connections, processes)
- Incorrect type usage or None handling
- Broken exception handling chains

Do NOT comment on: security, architecture, code style, or performance.""",
    },
    "architecture": {
        "focus": "아키텍처 (Architecture)",
        "instructions": """Review EXCLUSIVELY for architecture issues:
- Inconsistency with existing codebase patterns
- Violation of separation of concerns
- Circular dependencies or tight coupling
- Poor testability (untestable code, missing seams)
- Breaking changes to public APIs or interfaces
- Incompatibility with evolution pipeline (immutable files modified)
- Missing or incorrect imports
- Database model changes without migration support

Do NOT comment on: security vulnerabilities, logic correctness, or code style.""",
    },
}


@dataclass
class ReviewerVerdict:
    role: str
    decision: str  # APPROVE | REJECT | ABSTAIN
    confidence: int  # 0-100
    reasoning: str
    issues: List[dict] = field(default_factory=list)
    raw_output: str = ""


@dataclass
class CommitteeResult:
    approved: bool
    verdicts: List[ReviewerVerdict]
    summary: str
    veto_triggered: bool = False
    degraded: bool = False


class CommitteeReviewService:
    """Manages parallel multi-reviewer code review for evolution tickets."""

    async def _capture_diff(self, working_dir: str, commit_hash: str = None) -> str:
        """Capture git diff once, shared by all reviewers.

        Uses commit_hash if provided (shows that specific commit's changes),
        otherwise falls back to HEAD~1.
        """
        try:
            # Try multiple diff strategies (shallow clones may lack parent commits)
            diff_strategies = []
            if commit_hash:
                diff_strategies.append(["git", "diff", f"{commit_hash}~1", commit_hash])
            diff_strategies.append(["git", "diff", "HEAD~1"])
            diff_strategies.append(["git", "show", "--format=", commit_hash or "HEAD"])  # show commit diff even in shallow

            for diff_cmd in diff_strategies:
                proc = await asyncio.create_subprocess_exec(
                    *diff_cmd,
                    cwd=working_dir,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
                result = stdout.decode(errors="replace").strip()
                if result and proc.returncode == 0:
                    logger.info(f"[Committee] Diff captured via: {' '.join(diff_cmd[:3])} ({len(result)} chars)")
                    return result

            logger.warning("[Committee] All diff strategies returned empty")
            return ""
        except Exception as e:
            logger.error(f"[Committee] Failed to capture diff: {e}")
            return ""

    def _build_review_prompt(self, role: str, ticket, diff_text: str) -> str:
        """Build role-specific review prompt with shared diff context."""
        role_config = ROLE_PROMPTS[role]

        return f"""# 코드 리뷰 위원회 — {role_config['focus']} 리뷰어

## 대상 티켓
- ID: #{ticket.id}
- 제목: {ticket.title}
- 설명: {ticket.description or 'N/A'}

## 코드 변경사항 (git diff HEAD~1)
```diff
{diff_text[:15000]}
```

## 리뷰 지침

{role_config['instructions']}

## 응답 형식

반드시 아래 JSON 형식으로 응답하세요. 마커 안에 JSON만 작성하세요.

<<<RESULT_JSON>>>
{{
  "decision": "APPROVE 또는 REJECT",
  "confidence": 0에서 100 사이 정수,
  "reasoning": "한국어로 리뷰 결과 설명 (2-3문장)",
  "issues": [
    {{"severity": "critical 또는 warning", "description": "이슈 설명", "file": "파일경로", "line": "라인번호"}}
  ]
}}
<<<END_RESULT_JSON>>>

- issues가 없으면 빈 배열 []로 작성
- decision은 반드시 APPROVE 또는 REJECT 중 하나
- confidence: 확신이 높을수록 높은 숫자 (50 미만은 기권으로 처리됨)
"""

    def _parse_verdict(self, role: str, raw_output: str) -> ReviewerVerdict:
        """Parse Claude's output into a ReviewerVerdict."""
        if not raw_output:
            return ReviewerVerdict(
                role=role, decision="ABSTAIN", confidence=0,
                reasoning="리뷰어 응답 없음", raw_output=""
            )

        try:
            # Extract JSON from markers
            start_marker = "<<<RESULT_JSON>>>"
            end_marker = "<<<END_RESULT_JSON>>>"
            start_idx = raw_output.find(start_marker)
            end_idx = raw_output.find(end_marker)

            if start_idx != -1 and end_idx != -1:
                json_str = raw_output[start_idx + len(start_marker):end_idx].strip()
            else:
                # Fallback: find first JSON object
                brace_start = raw_output.find('{')
                brace_end = raw_output.rfind('}') + 1
                if brace_start == -1 or brace_end <= brace_start:
                    return ReviewerVerdict(
                        role=role, decision="ABSTAIN", confidence=0,
                        reasoning="JSON 파싱 실패", raw_output=raw_output
                    )
                json_str = raw_output[brace_start:brace_end]

            data = json.loads(json_str)
            decision = str(data.get("decision", "ABSTAIN")).upper()
            if decision not in ("APPROVE", "REJECT"):
                decision = "ABSTAIN"

            confidence = int(data.get("confidence", 0))
            confidence = max(0, min(100, confidence))

            return ReviewerVerdict(
                role=role,
                decision=decision,
                confidence=confidence,
                reasoning=str(data.get("reasoning", "")),
                issues=data.get("issues", []) if isinstance(data.get("issues"), list) else [],
                raw_output=raw_output,
            )
        except (json.JSONDecodeError, ValueError, TypeError) as e:
            logger.warning(f"[Committee] Failed to parse {role} verdict: {e}")
            return ReviewerVerdict(
                role=role, decision="ABSTAIN", confidence=0,
                reasoning=f"JSON 파싱 오류: {e}", raw_output=raw_output
            )

    @staticmethod
    def _format_reject_details(verdicts: List[ReviewerVerdict]) -> str:
        """Format rejection details including reasoning and issues for REJECT verdicts."""
        verdict_labels = {
            "security": "보안", "correctness": "정확성", "architecture": "아키텍처"
        }
        lines = []
        for v in verdicts:
            if v.decision != "REJECT":
                continue
            role_label = verdict_labels.get(v.role, v.role)
            if v.reasoning:
                lines.append(f"- [{role_label}] {v.reasoning}")
            for issue in v.issues:
                file_path = issue.get("file", "")
                line_num = issue.get("line", "")
                description = issue.get("description", "")
                severity = issue.get("severity", "")
                issue_parts = []
                if file_path:
                    loc = f"{file_path}:{line_num}" if line_num else file_path
                    issue_parts.append(loc)
                if severity:
                    issue_parts.append(f"[{severity}]")
                if description:
                    issue_parts.append(description)
                if issue_parts:
                    lines.append(f"  - {' '.join(issue_parts)}")
        return "\n".join(lines)

    def _calculate_consensus(self, verdicts: List[ReviewerVerdict]) -> CommitteeResult:
        """Calculate committee consensus from verdicts."""
        # Apply confidence threshold
        for v in verdicts:
            if v.confidence < CONFIDENCE_THRESHOLD:
                v.decision = "ABSTAIN"

        # Check security veto
        security_verdict = next((v for v in verdicts if v.role == "security"), None)
        if security_verdict and security_verdict.decision == "REJECT" and security_verdict.confidence > SECURITY_VETO_THRESHOLD:
            summary = f"위원회 검토 결과: 보안 거부권 발동 (confidence: {security_verdict.confidence}%)\n"
            summary += f"사유: {security_verdict.reasoning}"
            veto_details = self._format_reject_details(verdicts)
            if veto_details:
                summary += f"\n상세:\n{veto_details}"
            return CommitteeResult(
                approved=False, verdicts=verdicts,
                summary=summary, veto_triggered=True
            )

        # Count votes
        approves = sum(1 for v in verdicts if v.decision == "APPROVE")
        rejects = sum(1 for v in verdicts if v.decision == "REJECT")
        abstains = sum(1 for v in verdicts if v.decision == "ABSTAIN")

        # Build summary
        verdict_labels = {
            "security": "보안", "correctness": "정확성", "architecture": "아키텍처"
        }
        decision_labels = {
            "APPROVE": "승인", "REJECT": "거부", "ABSTAIN": "기권"
        }
        parts = [
            f"{verdict_labels.get(v.role, v.role)}: {decision_labels.get(v.decision, v.decision)}"
            for v in verdicts
        ]

        if approves >= 2:
            approved = True
            summary = f"위원회 검토 결과: {approves}/3 승인 ({', '.join(parts)})"
        elif rejects >= 2:
            approved = False
            summary = f"위원회 검토 결과: {rejects}/3 거부 ({', '.join(parts)})\n"
            reject_details = self._format_reject_details(verdicts)
            summary += f"거부 사유:\n{reject_details}"
        elif abstains >= 2:
            approved = False
            summary = f"위원회 검토 결과: {abstains}/3 기권 — 수동 리뷰 필요 ({', '.join(parts)})"
        else:
            # Mixed: compare approve vs reject, ties default to rejection
            if approves == rejects:
                approved = False
                summary = f"위원회 검토 결과: 동점 {approves}:{rejects} — 거부 (안전성 우선) ({', '.join(parts)})"
                reject_details = self._format_reject_details(verdicts)
                if reject_details:
                    summary += f"\n거부 사유:\n{reject_details}"
            else:
                approved = approves > rejects
                summary = f"위원회 검토 결과: {'승인' if approved else '거부'} ({approves} vs {rejects}) ({', '.join(parts)})"
                if not approved:
                    reject_details = self._format_reject_details(verdicts)
                    if reject_details:
                        summary += f"\n거부 사유:\n{reject_details}"

        return CommitteeResult(
            approved=approved, verdicts=verdicts,
            summary=summary, veto_triggered=False
        )

    async def _run_single_reviewer(
        self, ticket, role: str, diff_text: str, working_dir: str
    ) -> ReviewerVerdict:
        """Spawn a single Claude CLI reviewer process."""
        from .claude_service import claude_service

        prompt = self._build_review_prompt(role, ticket, diff_text)
        process_key = f"{ticket.id}_review_{role}"
        phase_name = f"committee_review_{role}"

        try:
            raw_output, phase_result = await claude_service._run_text_phase_via_pty(
                phase_name=phase_name,
                prompt=prompt,
                model="sonnet",
                cwd=working_dir,
                session_key=process_key,
                ticket_id=ticket.id,
                metadata={"role": role, "ticket_id": ticket.id},
                empty_fallback="",
            )

            if phase_result.status != "success" or not raw_output:
                if phase_result.timed_out or phase_result.idle_timed_out:
                    logger.warning(f"[Committee] {role} reviewer timed out")
                    return ReviewerVerdict(
                        role=role, decision="ABSTAIN", confidence=0,
                        reasoning="리뷰어 타임아웃"
                    )

                logger.warning(
                    "[Committee] %s reviewer returned empty/error (session=%s, status=%s, reason=%s)",
                    role,
                    phase_result.session_id,
                    phase_result.status,
                    phase_result.failure_reason,
                )
                return ReviewerVerdict(
                    role=role, decision="ABSTAIN", confidence=0,
                    reasoning="리뷰어 실행 실패", raw_output=raw_output or ""
                )

            return self._parse_verdict(role, raw_output)

        except Exception as e:
            logger.error(f"[Committee] {role} reviewer error: {e}")
            return ReviewerVerdict(
                role=role, decision="ABSTAIN", confidence=0,
                reasoning=f"리뷰어 실행 오류: {e}"
            )

    def _save_review_results(self, ticket_id: int, result: CommitteeResult):
        """Save committee review results to ai_outputs/."""
        try:
            AI_OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
            output_path = AI_OUTPUTS_DIR / f"committee_review_{ticket_id}.json"

            data = {
                "ticket_id": ticket_id,
                "timestamp": datetime.now().isoformat(),
                "approved": result.approved,
                "veto_triggered": result.veto_triggered,
                "degraded": result.degraded,
                "verdicts": [
                    {
                        "role": v.role,
                        "decision": v.decision,
                        "confidence": v.confidence,
                        "reasoning": v.reasoning,
                        "issues": v.issues,
                    }
                    for v in result.verdicts
                ],
                "summary": result.summary,
            }

            with open(output_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)

            logger.info(f"[Committee] Results saved to {output_path}")
        except Exception as e:
            logger.error(f"[Committee] Failed to save results: {e}")

    async def run_committee_review(
        self, ticket, working_dir: str, commit_hash: str
    ) -> CommitteeResult:
        """Main entry point: parallel 3-reviewer committee review.

        Returns CommitteeResult with consensus decision.
        """
        # Step 1: Capture diff once (use ticket's code commit, not HEAD which may be cache commit)
        code_commit = getattr(ticket, 'commit_hash', None) or commit_hash
        diff_text = await self._capture_diff(working_dir, code_commit)
        if not diff_text:
            logger.warning("[Committee] Empty diff, degrading to single review")
            return CommitteeResult(
                approved=True, verdicts=[], summary="diff 없음 — 리뷰 생략", degraded=True
            )

        # Step 2: Launch 3 reviewers in parallel
        logger.info(f"[Committee] Starting 3-reviewer committee for ticket #{ticket.id}")

        raw_verdicts = await asyncio.gather(
            self._run_single_reviewer(ticket, "security", diff_text, working_dir),
            self._run_single_reviewer(ticket, "correctness", diff_text, working_dir),
            self._run_single_reviewer(ticket, "architecture", diff_text, working_dir),
            return_exceptions=True,
        )

        # Handle exceptions from gather
        verdicts = []
        for i, v in enumerate(raw_verdicts):
            role = REVIEWER_ROLES[i]
            if isinstance(v, Exception):
                logger.error(f"[Committee] {role} reviewer exception: {v}")
                verdicts.append(ReviewerVerdict(
                    role=role, decision="ABSTAIN", confidence=0,
                    reasoning=f"리뷰어 예외: {v}"
                ))
            else:
                verdicts.append(v)

        # Step 3: Calculate consensus
        result = self._calculate_consensus(verdicts)

        # Step 4: Save results
        self._save_review_results(ticket.id, result)

        avg_confidence = sum(v.confidence for v in verdicts) / len(verdicts) if verdicts else 0.0
        logger.info(f"[Committee] Ticket #{ticket.id}: {'APPROVED' if result.approved else 'REJECTED'} "
                     f"(veto={result.veto_triggered}, avg_confidence={avg_confidence:.2f})")

        return result


# Singleton instance
committee_review_service = CommitteeReviewService()
