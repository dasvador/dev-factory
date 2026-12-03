# ts_app(vitest) 실제 출력 — stdout·stderr 를 따로 동결

**손으로 쓰지 않았다.** 로컬 팩토리 시험 프로젝트 `ts-trial-notes`(#99787) 의 `project_99787` 브랜치
(커밋 `14d29fd`)를 `factory-ticket-runner` 컨테이너에서 `CI=1 npm test >stdout 2>stderr` 로 돌린 그대로다
(2026-11-06, rc=1, api 12 실패 / 66 통과, web 51 통과).

둘을 **따로** 둔 이유: vitest 는 워크스페이스 머리줄·`RUN`·파일 목록·`Test Files` 요약을 stdout 에,
`FAIL <파일> > <테스트>` 상세를 stderr 에 쓴다. 파이프라인 실패 경로의 `output` 은 stderr + stdout 의
키워드 줄만 남겨 구조를 잃으므로, 해석기는 `StepResult.raw_output`(stdout + stderr 원본)을 읽는다.
셸 `2>&1` 로 섞은 출력만으로 시험하면 이 차이가 가려진다(리뷰 재현 — 처음 구현이 그렇게 통과했다).

| 파일 | 내용 |
|---|---|
| `ts_trial_notes.stdout` | 실패 파일 `api/test/auth.test.ts`(11)·`api/test/memos.test.ts`(1) |
| `ts_trial_notes.stderr` | 같은 실행의 stderr |
