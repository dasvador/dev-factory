# Deployment Architecture (Dev vs RC vs Prod)

> 이 문서는 `CLAUDE.md` 에서 분리됐다. 본문은 **한 글자도 바뀌지 않았다** —
> 옮긴 이유와 방법은 `scripts/split_claude_md.py` 에 있다.

3-phase deployment: **Dev** (개발자 자동 배포) → **RC** (QA/이해관계자 사전 검수) → **Prod** (실 사용자).

**Dev deployment** uses Coolify on a single **shared** Lightsail instance (`jang2su-dev`):
```
Post-commit pipeline → cd_client.deploy(env="dev")
→ Coolify API → Docker container on shared dev instance
  (host port 3000 + project_id%300, range 3001-3299, firewall-restricted to VPN + alpha NAT)
```

**Dev custom HTTPS domains (VPN-only)**: a dev app can be given `{sub}.dev.jan2s.ai` via Settings → project edit (`POST /api/deploy/dev-domain/{id}`). The shared dev instance runs a Coolify-managed **Traefik** proxy on 80/443 — both firewall-restricted to VPN — issuing **DNS-01 (Route53)** certs (port 80 isn't public, so HTTP-01 can't be used). The endpoint creates a Route53 A record (`{sub}.dev.jan2s.ai` → shared dev IP) + sets the Coolify FQDN + redeploys that app; the result is saved to `Project.dev_domain`. Traefik's Route53 creds live in `data/app_settings.json` (`dev_dns01_*`) and are written to the proxy's `.aws.env`; `LEGO_DISABLE_CNAME_SUPPORT=true` + `AWS_HOSTED_ZONE_ID` are required because the `*.jan2s.ai → ELB` wildcard otherwise hijacks `_acme-challenge` lookups. ⚠️ **도메인이 있으면 그게 그 앱의 정규 origin이다** — 배포는 `NEXTAUTH_URL=https://{dev_domain}`을 박고(`cd_client_service._deploy_dev_via_coolify`), 앱의 `csrf.ts`(`isTrustedAuthHost`)는 **그 origin의 host만** 신뢰한다. 그래서 IP:port로 접속하는 쪽은 로그인을 할 수 없다. Browser Test는 예전에 IP:port만 썼는데(도메인 기능이 나중에 붙었고, 그땐 csrf가 요청 자신의 `x-forwarded-host`를 기대값으로 삼아 IP도 통과했다), ticket #2983 [CODE REVIEW]가 그 self-referential 구멍을 막으면서 **IP 로그인이 구조적으로 불가능**해졌다 — 실측(2026-08-11, project 70): 로그인 뒤 화면을 바꾼 diff에서 14회 연속 403, 미검수 3시간 52분, opus 약 2시간 소모. 그래서 origin 선택은 **`cd_client_service.dev_app_origin` 한 함수**로 통일했다(배포·테스트가 같은 규칙 → 갈라질 수 없다). 대시보드 "open" 링크도 같은 도메인.

**RC deployment** runs on the **same shared `jang2su-dev` Lightsail instance** as dev — RC is a 2nd lane on the same hardware, not new infra. Differences vs dev: Coolify app named `jang2su-rc-p{id}`, host port `3300 + project_id%300` (range 3300-3599, no collision with dev's 3000-3299), health check enabled (rolling update), manual trigger only (no auto-deploy), and `Project.rc_domain` is always set (first deploy auto-creates `{sub}.rc.jan2s.ai`). VPN-only HTTPS via the same dev Traefik + DNS-01 setup. RC is sized for ≤4 concurrent apps (per current product scale); larger fleets would need a dedicated `jang2su-rc` instance.

```
UI "RC 배포" button → cd_client.deploy(env="rc", subdomain=...)
→ Route53 A: {sub}.rc.jan2s.ai → dev_server_ip
→ Coolify: create jang2su-rc-p{id} (port 3300+, health_check_enabled)
→ Coolify FQDN = https://{sub}.rc.jan2s.ai (Traefik reissues DNS-01 LE cert)
→ App at https://{sub}.rc.jan2s.ai (VPN-only)
```

**RC shares the PROD RDS schema `p{id}_db` with prod** (not dev). All envs use the same DB **name** `p{id}_db`, but different **hosts**: dev→BETA RDS, **rc→PROD RDS (same as prod)**, prod→PROD RDS (see `CDClient.ENV_CONFIG`). So **RC and PROD use the same database + the same data on PROD RDS** — by design, so RC QA/testing (data insert/delete, Browser Test) reflects directly onto real prod data. There is no separate `p{id}_rc_db`. `CoolifyService.set_db_env()` injects `DB_NAME=p{id}_db` for all envs (only the host differs, via `ENV_CONFIG`). `web_dev_guide.md`'s `lib/db.ts` `ensureSchema()` lazily creates the DB with `CREATE DATABASE IF NOT EXISTS`, so the `p{id}_db` an RC deploy first creates on PROD RDS is reused (not recreated) by the subsequent prod deploy. **Session isolation still comes from per-environment JWT/NextAuth secrets** (RC's `factory-rc-shared-*` vs prod) — cross-env login reuse is blocked even though the rows are shared. ⚠️ **Because RC's DB *is* the prod DB, no RC teardown may DROP it**: `rc-cleanup` deliberately never touches the DB (only Coolify app + DNS). The dev-cleanup / project-delete DROPs are pinned to `ENV_CONFIG["dev"]` (BETA RDS), so they only drop the beta copy, never prod.

**Prod deployment** uses Coolify (Docker container-based):
```
UI "prod 배포" button → cd_client.deploy(env="prod")
→ LightsailService: auto-create instance (1 instance = 1 app)
  → Docker + Traefik + SSH setup
  → Register in Coolify
→ CoolifyService: create app + enable health check + set env vars + set domain + deploy
  → Nixpacks build → Docker container → Traefik reverse proxy (HTTPS + Let's Encrypt)
  → Health check: GET http://localhost:3000/ (rolling update with automatic rollback)
→ App available at https://{name}.apps.jan2s.ai
```

#### 배포 실패 복구 (자동 재배포 + 검수 정체 알림)

**배포가 실패해도 앱은 멀쩡해 보인다** — Coolify 의 롤링 롤백이 새 컨테이너만 지우고 구 컨테이너를 계속 서비스하기 때문이다. 그래서 실패가 조용하다. 실측(2026-08-20 #70): 21:38 에 dev 배포가 실패했고, 재배포를 미는 주체가 아무 데도 없어(재배포는 **다음 티켓의 파이프라인이 끝날 때만** 일어난다) **12시간 30분** 동안 dev 가 하루치 커밋 2개(#3523·#3524)를 반영하지 못한 채 미검수로 남았다. 그 사이 브라우저 테스트는 fail-closed 라 10분마다 건너뛰기만 했고, 그 **78줄이 전부 INFO** 였다 — 사람이 우연히 발견할 때까지 아무 신호가 없었다. ⚠️ 배치 배포라 손실은 커밋 1개가 아니다: 대기 티켓이 있으면 배포가 미뤄지므로(`Deploy deferred: N ticket(s) remaining`) 실패 1건이 여러 커밋을 한꺼번에 붙잡는다.

- **실패 사유를 팩토리 로그에 남긴다** (`deploy_failure.py`, 순수 함수 + `coolify_service.get_deployment_logs`). 예전에는 이 값이 **팩토리 어디에도 없어** 사람이 Coolify API 를 직접 두드려야 했다. `DEPLOY_FAILED` 로그에 커밋·deployment_uuid·사유 발췌·분류가 남는다. ⚠️ **분류 입력과 표시 발췌를 분리한다** — "마지막 N줄"을 분류에 쓰면 N 이 판정을 바꾼다(실측 lockfile 건은 `npm error` 가 끝에서 25줄, `from lock file` 은 57줄이라 여유가 없다). ⚠️ 앵커는 `Deployment failed: ` **접두사**다 — `Command execution failed` 로 좁히면 빌드 전에 죽는 `Server is not functional` 유형(실측 1건)의 사유를 통째로 놓친다.
- **실패하면 자동 재배포**(`RETRY_DELAYS = (60, 300, 900)`, `force=False`). ⚠️ **`force=False` 가 맞다** — 실측 2026-08-20 의 실패는 **이미지가 만들어진 뒤**에 났고(이미지 created 12:38:09 / 실패 12:38:18), 같은 커밋 재배포가 완성 이미지를 재사용해 **9초**에 복구됐다. `force=true` 는 그 캐시를 버려 nixpkgs 를 다시 받게 만드는데, 그건 실패 원인 중 하나(GitHub 429)를 키운다. 빌드 도중 실패해 이미지가 없으면 어차피 새로 빌드된다. 재배포 후 폴링은 **직전 실패 uuid 를 무시**한다(안 그러면 옛 `failed` 를 즉시 다시 읽고 재시도가 소진된다).
- ⚠️ **폴링 예산을 성공 분포로 잡지 않는다.** 예전에는 `finished` 만 기다리다 정확히 360초(`range(18)`)에 포기했다. Coolify `/applications` **전수** 실측(앱 42 · 배포 920 · 2026-07-06~08-21): 성공 911건은 dev 중앙 152s / max **439s**, prod 중앙 **305s** / max 432s 로 **360s 를 넘는 성공이 4건**이고, 실패 9건은 최대 **432·396s** 로 대다수 성공보다 느리다 — 죽는 빌드는 죽기 전에 느려지기 때문이다. 그래서 360s 예산은 ① 느린 성공을 timeout 으로 오인하고 ② **재시도가 가장 필요한 느린 실패부터 놓쳤다**(2026-08-20 건은 warm-up 이 21:37:45 에 포기하고 34초 뒤 `failed` 가 찍혔다 — `failed` 에 매달린 재배포는 그 상태로 한 번도 발화하지 않는다). 이제 **종결 상태 도달**까지 기다리고 상한만 넉넉히 둔다(`DEPLOY_BUDGET_SECONDS = 1200`).
- **분류는 좁게, 미분류는 재시도로.** 실측 9건 중 재시도가 무의미한 것은 **lockfile 불일치 1건뿐**이고 **3건은 판독 가능한 에러 문구를 아예 남기지 않는다**(`exit 255`). 그래서 미분류는 `RETRYABLE` 이다 — 반대로 두면 주된 대상이 통째로 빠지고, 반대 실수의 대가는 빌드 약 8.5분으로 유한하다. ⚠️ **"코드 오류는 배포 전 `npm run build` 가 이미 거른다"는 틀린 근거다** — lockfile 불일치는 `npm ci` 에서만 터진다(팩토리는 `npm install`, Coolify 는 `npm ci`). ⚠️ **`exit 255` 의 원인은 확정됐다**: `kex_exchange_identification: read: Connection reset by peer` = Coolify→서버 **SSH 연결 끊김**이고, Coolify 는 연결 *설정*만 3회 재시도하고 **빌드는 재시도하지 않는다**.
- **켜는 곳은 티켓 파이프라인뿐**(`spawn_warmup(auto_redeploy=)`, 기본 False) — `trigger_browser_test` 와 같은 관용구이자 같은 이유다(rc 는 PROD RDS, 수동 dev 는 사람이 그 앱을 만지는 중).
- **검수 정체 알림**(`e2e_stall_monitor.py` → FACTORY_All 텔레그램). `prod_health_monitor` 와 **같은 구조**다: 판정은 순수 함수(`evaluate`), 상태는 `data/e2e_stall_state.json`, 정체 1통 + 해소 1통, 반복 금지, **전송 실패 시 상태 미전진**(전진시키면 다음 주기에 "이미 알렸다"로 억제돼 영영 통보되지 않는다). 임계는 **시각 기준 1시간**(횟수 아님 — 주기가 바뀌어도 의미가 안 변한다). ⚠️ 단 **재배포 3회 소진은 즉시 알린다** — 그건 팩토리가 추정이 아니라 사실로 아는 값이고, 백오프상 소진 시점이 이미 약 25분이라 1시간을 마저 기다리면 확정 뒤 30분을 버린다.
- ⚠️ **정체 판정은 자격 판정보다 먼저 한다**(`browser_test_service._probe_stall`, 티켓 게이트 앞). 자격 게이트 중 "진행 중 티켓 N건"은 정상 운영에서 늘 걸리므로, 시계를 그 뒤에 두면 **배포가 계속 실패하면서 티켓도 계속 도는 조합에서 시계가 영영 시작되지 않는다**. 2026-08-20 사고가 관측된 것은 21:31 에 큐가 비었기 때문이지 설계 덕이 아니다. 프로브는 `e2e_stall_monitor` 의 **유일한 기록자**다 — 상태 키 하나를 두 곳에서 쓰면 한쪽이 다른 쪽의 알림을 조용히 지운다(그래서 도메인 도달성도 여기서 재고, 자격 게이트는 그 결과를 읽는다).
- ⚠️ **범위 밖(알려진 구멍)**: prod 배포 실패는 여전히 아무도 안 본다 — 실측 9건 중 2건이 prod 인데 정체 감시는 dev 브라우저 테스트 경로에만 붙는다(메모리 `prod-instance-memory-asymmetry` 의 "#70 prod 빌드 9일 조용한 실패"와 같은 구멍). 실패 **원인 자체**(SSH 끊김·디스크)도 고치지 않았다 — `DEPLOY_FAILED` 가 사유 분포를 쌓는 것이 그 선행 단계다.
- Tests: `tests/test_deploy_failure.py`, `tests/test_deploy_warmup_retry.py`, `tests/test_e2e_stall_monitor.py`. ⚠️ **입력은 지어내지 않는다** — `tests/fixtures/coolify_deploy_logs/` 는 실패 9건 전량의 Coolify 원본이다(README 에 모집단·함정 기록). 손으로 쓴 `npm ERR!` 로 테스트하면 통과하지만 실제 파이프라인은 그 문자열을 만들지 않는다(920건에 0건, 실제는 npm 10+ 의 `npm error`). ⚠️ **부분 스캔은 결론을 뒤집는다** — 같은 날 두 번의 부분 스캔이 각각 4·5건만 보고 "lockfile 0건" / "디스크 풀 없음"이라는 **반대되는 오결론**을 냈다. 앱 목록은 팩토리 DB(`dev_coolify_app_uuid`)가 아니라 Coolify `/applications` 에서 받을 것.

**Infrastructure**:
| Environment | Server | Role |
|------------|--------|------|
| Dev/RC/Prod (shared) | `10.0.130.22:8888` | dev-factory (UI + API) |
| Dev + RC | `10.0.142.111:8000` (shared `jang2su-dev` Lightsail) | Docker containers, Coolify-managed, port 3000-3299 (dev) + 3300-3599 (rc) |
| Prod | Lightsail (per-project) | Docker container via Coolify |
| Prod (orchestrator) | `18.178.164.80:8000` | Coolify server (factory-coolify-host, dedicated) |

**DNS**:
- `*.apps.jan2s.ai` → per-instance A record (prod, Route 53)
- `{sub}.dev.jan2s.ai` → shared dev IP (dev custom domains, Route 53)
- `{sub}.rc.jan2s.ai` → shared dev IP (rc domains, always set on RC deploy, Route 53)

## 로컬 모드 (`CD_MODE=local`) — Coolify·AWS 없이 돌리기

`CD_MODE=local` 은 원래 `post_commit_pipeline` 만 읽던 스위치였다(티켓 배포를
`local_deploy_service` 로). 그 밖의 Coolify 호출 — 브라우저 검수 스케줄러의 자격 판정
(`list_project_apps`)과 정체 프로브(`get_latest_deployment`), prod 헬스 모니터, 배포
warm-up, 배포 키 등록, 프로젝트 삭제 시 dev 앱 정리 — 는 모드와 무관하게 AWS 쪽으로
나갔다. AWS 가 사라진 뒤(2026-09-24 alpha 소멸) 그 호출은 하나하나가 응답 없는 SYN 으로
30초 타임아웃까지 기다리는 일이 됐고, 테스트 suite 가 "멈춘" 것처럼 보인 원인이었다.

이제 스위치는 `app/services/deploy_mode.py` 한 곳에서 읽고(`deploy_mode()`,
`coolify_enabled()`), Coolify 에 닿는 진입점이 전부 그것을 본다.

| 지점 | 로컬 모드에서 |
|---|---|
| `CoolifyService._request` | 네트워크 전에 `CoolifyDisabledError` — 어떤 경로도 우연히 나가지 못한다. `{}` 를 돌려주지 않는 이유: 빈 dict 는 "앱 없음/배포 없음"으로 읽혀 판정을 조용히 바꾼다 |
| 스케줄러 | `prod_health_monitor` 잡을 **등록하지 않는다**(로그 한 줄). `browser_test` 는 등록한다 — 아래 |
| `browser_test_service` | **로컬 배포를 검수한다**(2026-10-04) — 아래 "로컬 모드의 브라우저 검수" |
| `prod_health_monitor.run_once` | 즉시 반환 |
| `deploy_warmup_service.spawn_warmup` | 태스크를 만들지 않음 |
| `deploy_key_service.ensure_deploy_key` | `(None, "배포 키 등록 건너뜀 — …")` |
| 프로젝트 삭제 (`api/projects.py`) | Coolify 정리 블록을 건너뛰고 나머지 삭제는 진행 |

`FACTORY_COOLIFY_ENABLED=true|false` 로 파생값을 뒤집을 수 있다(예: 티켓은 로컬 배포하되
도달 가능한 Coolify 는 계속 쓰기). 로컬 기동 스크립트(`start-local.sh`, 저장소 밖)는
`export CD_MODE=local` 을 넣어야 한다. AWS SDK(boto3) 를 직접 쓰는 `lightsail_service`,
`storage_provisioning_service`, `batch_promote_service` 는 이 스위치 밖이다 — 전부
사람이 누르는 API 경로라 명시적으로 실패하고, 스케줄러가 부르지 않는다.

Tests: `tests/test_coolify_local_mode.py`. `tests/test_browser_test_deploy_trigger.py` 의
`_wire_eligibility` 는 이제 `get_latest_deployment` 도 대역으로 바꾼다 — 안 바꾸면
정체 프로브가 실제 Coolify 호스트로 TCP 를 열어 호스트가 침묵할 때 테스트당 30초를 잃는다.

### 로컬 모드의 브라우저 검수 (2026-10-04)

처음엔 "검수 대상 = 공유 박스의 Coolify dev 앱"이라 로컬 모드에서 통째로 껐다. 그러면 로컬에서는 어떤 프로젝트도
`is_verified` 가 켜지지 않고 기능 지도(218)도 돌 곳이 없다. 이제 대상은 **티켓이 배포된 곳**을 따른다
(`deploy_mode.browser_test_target()`: `CD_MODE=local` → `"local"`, `FACTORY_COOLIFY_ENABLED=true` 여도 — 티켓이 만든
것은 로컬 앱이다).

- 대상 = `local_deploy_service.serving_apps()`: 이 호스트의 `running` 행 중 프로세스/컨테이너가 살아 있는 것,
  커밋은 그 행의 배포 기록(`deployments.commit_hash`).
- 자격 판정은 **Coolify 쪽과 같은 루프**다(미검수·진행 중 티켓·차단 실패). 빠지는 것은 Coolify 에만 있는 것 —
  정체 프로브, app_uuid, dev 도메인(클라우드 시절 값이 남아 있어도 무시). "최신 커밋이 떠 있다"는 배포 기록의 커밋과
  `git ls-remote` HEAD 비교(`_is_deployed_commit_head`, Coolify 경로와 같은 함수).
- 접속 URL = `http://localhost:<port>` — 배포가 `NEXTAUTH_URL` 로 박는 origin 과 같다(`local_app_db.app_env`).
- 배포 직후 트리거: 파이프라인의 로컬 배포 성공 뒤 `_spawn_deploy_warmup` 이 Coolify 워밍업 대신
  `trigger_after_deploy` 를 바로 부른다(로컬 배포는 헬스 체크까지 끝내고 돌아온다). 수동 `/api/deploy/local/deploy` 는
  켜지 않는다 — Coolify 쪽과 같은 이유(사람이 그 앱을 만지는 중, `_cleanup_test_data` 가 사람의 행을 구분 못 함).
  ⚠️ 그 정리는 2026-10-09 부터 **실행 표지**로 좁혀졌다: 검수 실행마다 `e2e…` 표지를 만들어 프롬프트가
  "입력하는 모든 텍스트에 넣으라"고 지시하고, 소유자 컬럼이 없는 테이블은 `id > 스냅샷` **이면서 텍스트 컬럼에
  그 표지가 든** 행만 지운다(텍스트 컬럼이 없거나 표지가 없으면 지우지 않고 로그). 종전 규칙(`id > 스냅샷`)은
  검수 중 사람이 만든 행까지 지웠다(실측: 검수 도중 넣은 메모가 삭제). 소유자 컬럼이 있는 테이블은 종전대로
  E2E 계정 소유 행만. 표지 없이 남은 새 행 수는 로그에 남는다. 지운 행을 **가리키는** 자식·조인 행(텍스트가
  없어 표지가 없는)도 함께 지운다(`_delete_child_rows`, 2026-10-09 리뷰 — 전엔 고아로 남았다): 선언된 FK
  (`<부모>.id` 참조) **또는** `<부모 단수>_id`/`<부모단수>Id` 이름 규칙(가이드대로면 FK 가 없다)으로 찾고, 그
  자식의 자식까지 5단계. 🔴 "테스트 행을 가리킨다 ≠ 테스트 행"(리뷰 재현: 에이전트가 기존 메모를 표지 폴더로
  UPDATE, 다른 사용자가 표지 메모에 댓글) — 그래서 자식도 **스냅샷 이후 행**(`id > max_ids`, 스냅샷이 잰
  테이블만)이고 소유자 컬럼이 있으면 **E2E 계정 소유**여야 지운다. `id` 없는 조인 테이블은 구분할 수 없어 남긴다.
  감수하는 대가: 소유자 컬럼이 **없는** 자식 테이블(익명 방명록 댓글 등)에 사람이 실행 중 표지 행을 가리키는 새
  행을 만들면 함께 지워진다.
  계정 테이블·`m_` 마스터·제외 테이블은 건드리지 않는다. 자식 단계는 SAVEPOINT 안 — 실패해도 표지 행 정리는
  유지된다. 실DB 테스트는 `FACTORY_TEST_MYSQL_PASSWORD` 가 있을 때만.
- 수동 전체 검수(`/api/admin/projects/{id}/run-full-browser-test`)도 같은 대상 — 로컬 배포가 없으면 409.
- 떠 있는 로컬 배포가 없는 것은 폴링에서는 **정상 사유**(benign, 사람이 4000 을 끄는 게 평상시)지만, 배포 직후
  트리거(`only_project_id`)에서는 비정상(WARNING) — 방금 성공한 배포가 안 보이면 호스트 이름이 바뀌었거나 앱이 죽었다.
- ⚠️ **검수 중 재배포는 그 판을 버린다.** 로컬 재배포는 옛 앱을 먼저 내리고 클론·빌드한다(Coolify 는 새 컨테이너가 뜬
  뒤 교체). 검수(최대 30분) 도중 다음 티켓이 재배포하면 에이전트는 연결 거부를 보고 가짜 버그 티켓이나 재시도 예산
  차감(3회면 자동 검수 중지)이 된다. 시작·종료 때 그 프로젝트의 로컬 배포(url·commit·deployment_id·started_at — 같은 커밋 재배포는 배포 기록을 재사용해 started_at 만 바뀐다, 실측)를 비교해 다르면
  검수 통과·버그 신고·예산 차감 없이 `deploy_changed` 로 기록하고 다음 판에 맡긴다(리뷰 지적).
- ⚠️ 저장소를 옮긴 프로젝트는 `last_tested_commit` 이 새 저장소 이력에 없을 수 있다(memo-app 은 사본에서 복구해
  이력이 다르다). 그대로면 diff 가 `Invalid revision range` 로 실패해 **매 사이클 건너뛰고 영영 검수되지 않았다**
  (실측 #206) — 전체 이력에도 없으면 첫 검수처럼 기준을 다시 잡는다. 단 "전체 이력"은 **unshallow 가 성공했을 때만**
  (`_unshallow`, 로컬 경로 클론의 "complete repository" 포함) 믿는다 — 네트워크 실패로 얕은 채면 커밋이 "없는" 게
  당연하고, 그때 기준을 다시 잡으면 diff 가 마지막 운영 커밋 하나로 줄어 그 사이 변경이 검수 없이 통과된다(리뷰 재현).
  그 경우는 종전처럼 이번 판을 건너뛴다.
- 배포 기록의 커밋이 SHA 가 아니면(수동 배포에서 ls-remote 가 실패해 `HEAD` 로 남음) 다시 배포할 때까지 "live 아님"으로
  빠졌다 — `serving_apps` 가 그때만 배포 디렉터리의 `git rev-parse --verify HEAD^{commit}` 로 실제 커밋을 읽는다(배포 경로는 그대로). 앱 컨테이너가 그 `.git` 을 쓸 수 있어 없는 커밋을 가리키는 HEAD 는 거부하지만, 다른 실재 커밋으로 바꾸는 것까지는 막지 못한다 — 기록이 SHA 가 아닐 때만 타는 드문 경로라 받아들였다(리뷰).
- 한계: 호스트가 여럿이면 폴링(싱글턴)은 자기 호스트의 앱만 본다 — 다른 호스트의 앱은 배포 직후 트리거가 유일한 기회다.

Tests: `tests/test_browser_test_local_mode.py`.

## 로컬 배포는 호스트 서비스다 — 인스턴스가 여럿일 때 (2026-10-03)

`app/services/local_deploy_service.py` · `app/models/local_deployment.py` (`local_deployments`) ·
`tests/test_local_deploy_service.py`

`CD_MODE=local` 의 배포 상태는 배포를 돌린 **프로세스의 메모리**(`self._running`)에만 있었다. 한 호스트에
팩토리 프로세스가 하나일 때는 맞았지만, 역할 분리·CI 선점·오토스케일러로 여럿이 되자 네 갈래로 깨졌다.

| 증상 | 원인 |
|---|---|
| 두 워커가 둘 다 4000 번 | 포트를 "**내** dict 에 없는 첫 포트"로 골랐다. 두 번째 `next start` 는 EADDRINUSE 로 죽고, 그 헬스 체크(`localhost:4000`)는 **첫 앱**이 받아 성공으로 보고 |
| 재배포·중지가 아무것도 못 내림 | 다른 워커의 재배포는 항목이 없어 옛 앱을 그대로 두고 그 디렉터리를 밑에서 다시 클론. UI 중지 버튼은 :8888(배포한 적 없는 프로세스)로 간다 |
| 워커가 떠나면 앱도 떠남 | 종료 훅 `stop_all` — 강제 종료면 아무도 추적 안 하는 고아(실측: 이전 실험의 고아 `next-server` 두 개가 4000·4001) |
| 오토스케일러가 축소 못 함 | 그래서 배포한 적 있는 워커는 드레인 대상에서 빠졌다 |

### 지금 계약

- **행이 진실이다.** `local_deployments`(project_id PK, host, port, pid, status, working_dir, owner).
  **(host, port) UNIQUE** — 행을 넣는 것이 곧 포트 예약이라, 같은 호스트의 어떤 두 프로세스도 같은 포트를 못
  받는다. 테이블 밖의 점유(고아·다른 앱)는 바인드 검사로 건너뛴다.
- **같은 호스트의 어느 인스턴스든** 행으로 찾아 중지·교체한다. 자기 핸들의 pid 가 행의 pid 와 다르면 그 핸들은
  낡은 것(다른 인스턴스가 교체함)이라 버리고 행의 프로세스를 죽인다.
  ⚠️ 행의 pid 는 몇 시간 전 값일 수 있다 — 그 **프로세스 그룹** 중 하나가 배포 디렉터리에서 돌 때만 그룹을 죽인다.
  그룹 단위인 이유: 앱은 자기 세션(pgid = 리더 pid)이고, 리더(`npx`, 서버를 백그라운드로 띄우는 `start.sh`)가
  먼저 끝나도 서버는 산다 — `os.getpgid(리더)` 는 그때 ProcessLookupError 라 옛 코드는 서버를 못 죽였다(실측 재현).
  다른 호스트의 행은 건드리지 않는다. 호스트 이름이 불안정하면(macOS 는 HostName 미설정 시 네트워크에서 가져온다)
  `FACTORY_HOST_ID` 로 고정.
- **한 프로젝트에 배포는 한 번에 하나.** `starting` 행 = 어딘가에서 클론·빌드·헬스 체크 중인 배포 — 아무도 그걸
  멈추지 않고 그 위에 배포하지 않는다(새 배포는 "in progress" 로 거절). 첫 구현은 그걸 멈췄고, 같은 프로젝트의 두 번째
  배포가 진행 중인 배포의 행을 지우고 그 디렉터리를 빌드 밑에서 `rmtree` 했다(리뷰 재현 + 실측 로그). 배포가 자기 행에
  하는 쓰기는 전부 자기 **`token`** 으로 조건을 걸어, 행을 잃은 배포가 남의 행을 덮거나 지우지 못한다. pid 는 시작 직후
  (헬스 체크 2분 전) 기록한다. 30분 넘은 `starting` 은 죽은 배포라 교체 가능. 프로젝트 PK 충돌은 "포트 없음"이 아니라
  "진행 중" 으로 보고한다.
- 앱은 자기 세션으로 떠서 **띄운 인스턴스보다 오래 산다.** **어떤 인스턴스의 종료도 앱을 내리지 않는다**
  (2026-10-08 — 이전엔 호스트 주인(scheduler / all)의 종료가 전부 내렸다). 머지된 팩토리 PR 이 팩토리를 스스로
  재기동하므로(`factory_apply.py`) 재기동이 앱을 끌고 내려가면 안 된다는 결정(2026-10-05). 살아남지 못한 앱의 행은
  다음 기동의 `reconcile()` 이 지우고, 전부 내리기는 명시적 동작이다(`POST /api/deploy/local/stop-all`).
- 기동 시(호스트 주인) `reconcile()`: pid 가 죽은 `running` 행, 30분 넘은 `starting` 행을 지운다.
- **프로젝트 삭제**(`DELETE /api/projects/{id}`, 2026-10-09~): 로컬 모드면 실행 중인 앱을 먼저 내린다 —
  **배포 행이 있는데 내리지 못하면(배포 진행 중·다른 호스트) 삭제를 409 로 거절한다**(DB 만 지우고 살아 있는
  앱과 포트 행을 남기면 기동 청소도 못 거둔다). 이어서 CI 요청·결과와 배포 기록을 지우고(모드 무관 — PENDING
  요청이 없는 프로젝트를 집지 않게), 그 프로젝트의 자격증명·플랫폼 설정(`project_api_keys` 와 `ps_*` 설정·계정·
  OAuth 클라이언트·결제/스토리지 계정·상품·배치 — `projects.PROJECT_OWNED_CONFIG_TABLES`, 실측 10-09: 지운 프로젝트의
  설정 25행·API 키 1개가 남아 있었다; 감사 로그 `ps_audit_logs` 는 남긴다 — 외부 실행자의 배치 결과 보고
  `POST /api/project-settings/{id}/batch/{job}/report` 는 인증 전에 비밀을 **읽기만** 한다(`get_cron_secret`):
  예전 `get_or_create` 는 지운 프로젝트로 온 보고 하나가 설정 행을 되살렸다 — 발급된 비밀이 없으면 401)도 지우고 — ⚠️ 그 행이 가리키는 **외부
  자원(S3 버킷·IAM 사용자, EventBridge 스케줄)은 내리지 않는다**(삭제 경로에 디프로비저닝이 없다), 대신 지우기 전에
  식별자(키·비밀 제외)를 WARNING 로그로 남긴다 — 커밋 뒤 `p{id}_db` 와 남은
  `p{id}_t*_test` 를 지운다
  (`local_app_db.drop_project_db` — **앱이 쓰는 DB 서버**(`FACTORY_LOCAL_APP_DB_HOST`)에 앱 계정으로, 설정이
  안 됐으면 지우지 않고 경고, 실패하면 2초·5초 뒤 재시도 — 프로젝트 행이 이미 없어 다시 거둘 길이 없다).
  템플릿 저장소의 `project_{id}` 브랜치는 지우지 않는다(원격 자산).
  ⚠️ 삭제와 배포는 **프로젝트별 MySQL 락**(`local_deploy_service.project_lifecycle_lock`, `GET_LOCK`
  `factory_project_lifecycle_{id}`, 전용 커넥션, 기다리지 않음, **연결 실패 = 못 잡음**(fail-closed — claim_lock 처럼
  "못 잡으면 통과"면 경쟁이 조용히 되살아난다))을 같이 잡는다 — 배포는 락 안에서 프로젝트가 아직
  있는지 보고 시작하고, 삭제는 배포가 락을 쥐고 있으면 409. 전엔 삭제의 "배포 행 있나?" 확인 직후 시작한
  배포가 삭제된 프로젝트의 앱과 DB 를 되살렸다(리뷰).
- 헬스 체크는 **무언가가 그 포트에 답한다**만 증명한다 — 그래서 성공 직후 **우리 프로세스가 살아 있는지**를
  확인한다(EADDRINUSE 로 죽었는데 옛 앱이 답한 경우를 실패로).
- ⚠️ `started_at` 은 파이썬 시계로 넣는다. DB 기본값은 서버 시간대(RDS = UTC)라 `reconcile` 의
  `datetime.now()` 와 9시간 어긋나, 방금 예약한 `starting` 행이 배포 도중 지워졌다(테스트에서 재현).
- 배포 기록(`deployments`) 생성이 실패하면 예약한 포트 행을 즉시 돌려준다.

### 실측 (2026-10-03, 로컬, 스케줄러 :8888 + 워커 :8901/:8902, LLM 0)

리뷰 반영 후 최종 런:

- **같은 프로젝트를 두 워커가 동시에 배포** → 나중 것 `a deploy of project 245 is in progress (by w1 …)` 로 거절,
  먼저 것 정상 완료(4000).
- 다른 프로젝트 → 자기 포트(4001). w2 가 w1 의 245 를 재배포 → 옛 앱 내려가고 새 앱.
- **낡은 핸들**: 교체당한 w1 이 245 중지 → **살아 있는 w2 의 앱**이 내려감(4000 비고 고아 없음).
- w2 종료 → 246 생존. 스케줄러 종료 → 전부 내림, 행 0, `Dev Factory stopped`. 남은 `next` 프로세스 0.
- 실제 프로세스로 그룹 헬퍼 확인: `sh -c 'sleep 60 & exit 0'`(start.sh 모양) → 리더 종료 후에도 그룹 살아 있음,
  `getpgid(리더)` ProcessLookupError, `_group_in_dir` 참(다른 디렉터리는 거짓), `_kill_process` 후 그룹 소멸.

첫 런(리뷰 전):

- 두 워커가 245·246 을 **동시에** 배포 → **4000·4001 로 갈림**, 각 포트의 프로세스 cwd = 그 프로젝트 디렉터리.
- 스케줄러(:8888)의 `/api/deploy/local/services` 가 두 워커의 배포를 모두 보여줌.
- w2 가 **w1 이 띄운 245 를 재배포** → w1 의 앱(4001) 내려가고 새 앱이 4000 에.
- 그 앱을 든 w2 종료 → **앱 생존**(4000 응답, 행 유지).
- 새 스케줄러 기동 → 그 앱을 테이블로 인지 → 스케줄러 종료 시 **내림**(4000 비고 행 0, `Dev Factory stopped`).
- 강제 종료로 남은 죽은 행 2개 → 다음 기동 `Reconciled 2 dead local deployment row(s)`.
- 246 은 `deployments` (project, commit) 유니크 충돌로 기록 실패 → 예약한 포트를 즉시 반납(남은 행 없음).

### 함께 고친 회귀 (#24)

호스트 전체 복구를 `_recover_host_wide_state()` 로 옮기며 `browser_test_service` import 도 그 안으로 갔는데,
종료 경로는 여전히 `browser_test_service.shutdown()` 을 불렀다 — **NameError 로 모든 종료가 중간에 멈춰**
로컬 배포 중지·워크스페이스 정리·샌드박스 컨테이너 정리가 실행되지 않았다. 종료를 도는 테스트가 없어 머지됐고,
이 실측에서 드러났다. `tests/test_main_undefined_names.py` 가 `app/main.py` 의 모든 함수에 대해 정의되지 않은
전역 이름을 stdlib `symtable` 로 잡는다(이 venv 에 pyflakes/ruff 가 없다).

### 남은 것 (이번 범위 밖)

- ~~로컬 배포 앱이 팩토리 env 전체를 받고 호스트에서 install·빌드~~ — 아래 "로컬 배포 앱 격리" 절에서 해소.
- ~~수동 배포 API 의 기본 `HEAD` 가 두 번째부터 500~~ — 아래 "같은 커밋 재배포" 절에서 해소.
- 호스트가 여럿이면 프로젝트의 배포는 한 호스트에 있다 — 다른 호스트의 인스턴스는 그걸 내리지 못하고 경고만 남긴다.
  "호스트 주인"은 실제로는 **함대의 싱글턴**(scheduler/all)이라, 스케줄러가 없는 호스트에서는 `reconcile` 이
  돌지 않는다 — 로컬 모드는 사실상 한 호스트라 지금은 문제가 아니다.

## 로컬 배포 앱 격리 — 배포된 앱도 컨테이너에서 (2026-10-03)

`local_deploy_service.resolve_deploy_backend` / `_container_up` / `_app_container_args` / `_build_env` ·
`tests/test_local_deploy_service.py` (`TestHostEnvIsAllowlisted`, `TestBackendSelection`, `TestAppContainer`)

로컬 배포된 앱은 **모델이 쓴 코드**다. 그런데 `env = os.environ.copy()` 로 떠서 팩토리 프로세스의 비밀 전부
(Google OAuth 시크릿, 세션 시크릿, RAG DB 비밀번호, 팩토리 DB 자격증명)를 환경변수로 받았고, `npm install`
(postinstall)·`npm run build`(`next.config.*`)도 호스트에서 돌았다. 실행기(#20)·CI(#22)·선설치(#23)를 격리한 뒤
남은 마지막 구멍이었다. ⚠️ 앱은 팩토리의 `MYSQL_*` 를 쓰지 않았다(템플릿 `lib/db.ts` 는 `DB_*` 를 읽고 팩토리
env 에는 `DB_*` 가 없다) — 그러니 env 를 줄여도 깨지는 것은 없었다.

`FACTORY_DEPLOY_BACKEND` = `auto`(기본: 도커 데몬 + 러너 이미지가 있으면 컨테이너) / `container`(못 쓰면 배포 실패) /
`local`(호스트). 컨테이너는 **Node 앱만** — web(Next.js)과 TypeScript 스택(SPA + API, API 만 — 타입이 api 라도,
[project-stacks.md](project-stacks.md)). 러너 이미지에 node 가 있고, Python API 는 패키지를 읽기 전용
이미지에 설치해야 해서 범위 밖(호스트). 실행 명령은 스택으로 고른다(`app_start_argv`): Next.js 는
`npx next start`, TS 스택은 `npm start`.

| 단계 | 컨테이너 백엔드 |
|---|---|
| install | `ci_sandbox.run`, deps 망(+프록시) + npm 캐시, env 는 `CI=1` 뿐 |
| build | `ci_sandbox.run`, **`--network none`**, env = 프로젝트 변수 + `NODE_ENV=production` |
| 실행 | `docker run -d` — 포트는 **루프백에만** 게시(`-p 127.0.0.1:P:P`), bridge 망(앱이 자기 API 를 부른다), 읽기 전용 루트, `--cap-drop ALL`, 리소스 상한, **배포 디렉터리만** 마운트, env = 프로젝트 변수 + `next start` 에 필요한 것, 출력은 `docker logs`. 라벨 `factory.local-deploy.project=<id>` |

- 행은 pid 대신 **`container`** 이름을 기록한다. 중지는 `docker rm -f` — 그 컨테이너의 **프로젝트 라벨이 맞을 때만**.
  살아 있음 = `docker inspect .State.Running`. `reconcile` 은 멈춘 컨테이너의 행을 지우고 컨테이너도 치운다.
- 호스트 프로세스와 컨테이너를 같은 인터페이스(`_HostApp` / `_ContainerApp`: `alive` / `kill` / `matches(row)`)로
  다뤄 `deploy`·`stop`·낡은 핸들 판정이 백엔드를 모른다.
- **호스트 백엔드도 env 는 허용 목록**(`HOST_ENV_ALLOW` — PATH·HOME·LANG·TZ·TMPDIR·NODE_OPTIONS 등) + 프로젝트 변수.
  파일시스템 격리는 없다(호스트 프로세스) — 격리는 컨테이너 백엔드다.
- DB 호스트가 `localhost` 인 프로젝트 변수는 컨테이너 안에서 `host.docker.internal`(+ `host-gateway`).
- 테스트는 `conftest` 가 `FACTORY_DEPLOY_BACKEND=local` 로 고정한다 — `auto` 면 이 기계의 도커가 응답할 때 진짜
  컨테이너를 띄운다(구현 중 실제로 그랬다).

### 🔴 리뷰가 잡은 것 — 로그 디렉터리로 호스트에 쓰기

첫 구현은 앱 출력을 남기려고 **공유 로그 디렉터리**(`local_deploys/logs/`, 모든 프로젝트의 로그)를 앱 컨테이너에
쓰기 가능으로 마운트했다. 모델이 쓴 앱이 `project_<n>.log` 를 **호스트 파일로의 심볼릭 링크**로 바꾸면, 다음 배포 때
호스트가 그 링크를 따라 npm 출력(=postinstall 이 정하는 내용)을 덧붙인다 — `~/.zshrc` 에 붙이면 팩토리 사용자로 코드
실행. 리뷰어가 러너 컨테이너(uid 1000, 읽기 전용 루트)에서 재현했다. 격리를 통째로 무력화하는 구멍이었다.

- 앱 컨테이너에는 **배포 디렉터리만** 마운트한다. 앱 출력은 `docker logs` 로 — 실패 시 호스트가 받아 로그에 붙인다.
- 호스트의 로그 쓰기는 `_open_log` — `O_NOFOLLOW` 라 링크면 ELOOP 로 거부(2선).
- `shutil.rmtree` 는 링크를 따라가지 않는다(배포 디렉터리 정리는 안전).

같은 리뷰에서 함께:

- `docker run -d` 실패(포트 이미 할당 rc 125, 클라이언트 타임아웃) → 남은 컨테이너를 `rm -f`. 안 하면 추적되지 않는
  컨테이너가 포트를 쥔 채 남는다.
- **도커 오류는 "없음"이 아니다**: `_container_state` = running/stopped/absent/**unknown**. 데몬 오류·inspect 타임아웃에서
  `stop` 은 행을 지우지 않고(앱이 아직 돌 수 있다), `reconcile` 도 지우지 않는다. "No such container" 일 때만 없음.
- 시작 3초 뒤 컨테이너가 죽어 있으면 2분 헬스 체크를 기다리지 않고 실패(로그 첨부).
- 호스트 백엔드 허용 목록에 프록시(`HTTP(S)_PROXY`, `NO_PROXY`)·CA(`NODE_EXTRA_CA_CERTS`, `SSL_CERT_*`)·`npm_config_*`·
  Windows 필수 변수 추가 — 단 이름에 auth/token/password/secret 이 들어간 것은 제외(npm 레지스트리 토큰).
- `localhost`/`127.0.0.1` 을 가리키는 URL 값(`*_BASE_URL` — 같은 호스트의 형제 앱)은 컨테이너 안에서 `host.docker.internal`.

### 실측 (2026-10-03, 로컬 Docker 29.8, memo-sandbox, LLM 0)

리뷰 반영 후:

- 배포 → 컨테이너, `127.0.0.1:4000` HTTP 200, 게시 `4000/tcp -> 127.0.0.1:4000`, 앱 env 의 팩토리 비밀 0개,
  마운트는 배포 디렉터리 하나.
- **리뷰어의 공격 재현 시도**: 앱 컨테이너 안에서 로그 디렉터리 → 보이지 않음, 링크 생성 → `No such file or directory`.
  호스트에 링크를 일부러 심어도 `_open_log` → `Too many levels of symbolic links`, 피해 파일 그대로.
- 앱 출력은 `docker logs` 로 확인(`✓ Ready in 279ms` …). API 중지 → 컨테이너 0.
- ~~앱 로그의 `initDb failed: connect ECONNREFUSED`~~ — 아래 "로컬 모드의 앱 DB" 절에서 해소.

리뷰 전:

- 배포 → 컨테이너 `factory-deploy-p245-…` 기동, `:4000` HTTP 200.
- 앱 컨테이너의 환경변수: `HOME HOSTNAME LANG LC_ALL NEXT_TELEMETRY_DISABLED NO_COLOR NODE_ENV NODE_VERSION PATH PORT YARN_VERSION`
  — 팩토리 비밀(**GOOGLE_CLIENT_SECRET·SESSION_SECRET·RAG_DB_PASSWORD·MYSQL_PASSWORD·ANTHROPIC_API_KEY**) **0개**
  (팩토리 프로세스는 이 값들을 갖고 있었다).
- `/usr` 쓰기 → `Read-only file system`, 팩토리 사용자 홈(`~/.factory` 의 OAuth 토큰) → 보이지 않음.
- 다른 워커의 재배포 → 컨테이너 교체, 배포한 워커 종료 → 컨테이너 생존(200).
- 호스트 주인 정상 종료 → `Stopped project 245`, 컨테이너·행 0.
- 팩토리 SIGKILL(종료 훅 없음) → 컨테이너는 생존. 그 컨테이너도 멈춘 뒤 다음 기동 → `Reconciled 1 dead local
  deployment row`, 행·컨테이너 0.
- 기존 테이블에 `container` 컬럼은 기동 시 자동 마이그레이션이 추가(`added 1 column(s): local_deployments.container`).

## 로컬 모드의 앱 DB — dev 는 팩토리 자신의 MySQL (2026-10-03)

`app/services/local_app_db.py` · `local_deploy_service._platform_env` · `tests/test_local_app_db.py`

Coolify 모드에서 배포된 앱은 `CDClient.ENV_CONFIG[env]`(호스트·사용자·비밀번호) + `DB_NAME=p{id}_db` 를 받고, 템플릿
`lib/db.ts` 가 스키마를 lazy 생성한다(`coolify_service.set_db_env`). 로컬 모드에는 그게 없었다.

- 로컬 배포는 아무 DB 변수도 주지 않았다 → 모든 앱이 `initDb failed: connect ECONNREFUSED 127.0.0.1:3306` — DB 를 쓰는
  기능은 로컬에서 검수할 방법이 없었다(E2E 포함).
- `ENV_CONFIG["dev"]` 는 여전히 **사라진 BETA RDS**(2026-09-24)를 가리켰다 → 팩토리가 그걸로 프로젝트 dev DB 를 쓰는
  경로(db_operation 티켓, Batch E2E 테스트 스키마, 데이터 마이그레이션)도 로컬에서 실패. (대화하기 코드 모드의 DB 접근은
  Coolify 앱 UUID 가 있어야 열리므로 로컬에서는 여전히 닫혀 있다 — 이 변경 범위 밖.)

**로컬 모드에서 "dev" = 팩토리 자신의 MySQL 서버**, 단 **최소 권한 사용자 `factory_app`** 으로.

| | |
|---|---|
| 호스트·포트 | 팩토리 MySQL(`settings.database_url`), `FACTORY_LOCAL_APP_DB_HOST/PORT` 로 변경 |
| 사용자 | `factory_app`, 비밀번호는 **팩토리 DB 의 `platform_secrets`** 에(모든 인스턴스가 공유 — 아래 🔴). 운영자가 관리하면 `FACTORY_LOCAL_APP_DB_USER/PASSWORD` (그때는 생성 안 함) |
| 권한 | `p%\_db`, `p%\_t%\_test` 패턴만 ALL — 프로젝트 DB 와 Batch E2E 테스트 스키마 |
| 적용 | 기동 시(모든 역할): 공유 비밀번호로 **로그인을 시도해 실패할 때만** 팩토리 연결로 `CREATE USER IF NOT EXISTS` + `ALTER USER` + GRANT. 그리고 `CDClient.ENV_CONFIG["dev"]` 의 DB_* 를 교체 — dev DB 를 읽는 경로가 이 dict 하나를 본다. JWT/NextAuth 시크릿 유지, rc/prod 는 손대지 않음 |
| 앱 env | `local_app_db.app_env` = Coolify 의 dev 주입과 같은 집합: DB_*·`DB_NAME`·JWT/NextAuth·TZ·`NEXTAUTH_URL`(=`NEXT_PUBLIC_…`, `http://localhost:{port}`)·어드민이면 `SOURCE_DB_*`. **우선순위도 Coolify 와 같다** — 플랫폼 먼저, 프로젝트 자기 변수가 나중(프로젝트가 정한 `NEXTAUTH_URL` 이 이긴다). 설정이 적용되지 않았으면(사용자 준비 실패 등) **아무것도 주입하지 않는다** — 죽은 RDS 자격증명을 넣지 않게 |

- 🔴 **비밀번호는 파일이 아니라 팩토리 DB 에.** 첫 구현은 `data/local_app_db.json`(체크아웃마다 하나)에 두고 기동마다
  `ALTER USER` 했다 — 그런데 MySQL 사용자는 서버에 하나다. 메인과 워크트리(같은 MySQL)가 각자 비밀번호를 만들어
  기동할 때마다 **서로의 비밀번호를 뒤집어**, 상대의 앱·dev-DB 경로가 간헐적으로 1045 가 났을 것이다(리뷰 지적).
  이제 `platform_secrets` 행 하나를 모든 인스턴스가 공유하고(먼저 온 쪽이 넣고 PK 가 경합을 정한다), 서버는 그
  비밀번호로 로그인이 안 될 때만 건드린다. 파일 생성의 빈 파일·경합 문제도 함께 사라졌다.
- ⚠️ GRANT 패턴은 `_` 를 이스케이프한다 — GRANT 데이터베이스 패턴에서 `_`·`%` 는 와일드카드이고, `p%` 만 쓰면
  `performance_schema` 도 걸린다(실측: `SHOW DATABASES LIKE 'p%'`).
- ⚠️ 비밀번호를 바인딩하는 `CREATE/ALTER USER` 는 드라이버가 `%` 포맷을 하므로 호스트 `'%'` 를 `'%%'` 로, 인자 없는
  GRANT 는 `%` 그대로 — `grant_statements()` 가 둘을 구분한다.
- ⚠️ 생성 비밀번호는 `validate_password`(MEDIUM)를 반드시 통과하게 만든다 — `token_urlsafe` 는 특수문자가 없을 수 있어
  로컬 서버에서 1819 로 거부됐다(실측).
- 컨테이너 앱은 `*DB_HOST` 가 localhost 면 `host.docker.internal`. Docker Desktop 은 그걸 호스트 루프백으로 중계한다
  (실측: MySQL `bind_address=127.0.0.1` 에서도 접속). **Linux 에서는 MySQL 이 도커 브리지에서도 받아야 한다.**
- 사용자 생성이 실패하면(권한 없는 팩토리 계정 등) 경고만 남기고 설정은 적용한다 — 운영자가 같은 이름으로 만들어 둘 수
  있다. 그 경우 앱·dev-DB 경로가 접속에 실패하며, 원인은 기동 로그 `[LocalAppDB] … user setup FAILED`.
- 테스트는 `conftest` 가 `FACTORY_LOCAL_APP_DB_USER` 를 고정한다 — 기동을 도는 테스트가 MySQL 사용자를 만들거나
  `data/` 에 파일을 쓰지 않게.
- 한계(Coolify dev 와 같은 수준):
  - **모든 프로젝트가 한 사용자**를 공유한다 — 앱(과 어드민 앱의 `SOURCE_DB_*`)이 다른 프로젝트의 `p…_db` 를 읽고 지울 수
    있다. 프로젝트별 사용자는 별도 과제.
  - 모든 로컬 앱이 dev `JWT_SECRET`/`NEXTAUTH_SECRET` 를 공유하고, 브라우저 쿠키는 포트가 아니라 호스트 단위라
    `localhost:4001` 의 세션 쿠키가 `localhost:4002` 에도 전송·검증된다(Coolify dev 의 `http://{ip}:{port}` 도 같았다).
  - 사용자에 연결 수·디스크 한도가 없다.
- 프로젝트를 지워도 로컬 `p{id}_db` 는 남는다 — 삭제 경로의 DROP 이 로컬 모드에서는 그 전에 멈춘다(Coolify 비활성).
- `factory_app@'localhost'` 계정을 따로 만들면 로컬 접속에서 `'%'` 보다 먼저 매칭된다 — 만들지 말 것.
- Linux 에서 도커 브리지로 MySQL 을 열면 `'%'` 계정이 그 망에 노출된다(비밀번호로만 보호) — 브리지 주소로 한정할 것.
- RAG(`RAG_DB_*`, prod RDS 의 `factory_rag`)는 로컬에서 주입하지 않는다.

### 실측 (2026-10-03, 로컬 MySQL 9.6, Docker 29.8, LLM 0)

- **두 프로세스가 같은 MySQL 로 차례로 기동**(메인·워크트리 역할): 첫 프로세스만 `created / reset to the shared password`
  (파일 방식 때 비밀번호와 달라서), 두 번째·재기동은 같은 비밀번호로 로그인만 — 비밀번호 해시 3번 모두 같음, 서버 미변경.

- 권한 탐침(`factory_app` 으로 접속): `p999_db`·`p999_t1_test` 생성/삭제 허용 / 팩토리 DB 읽기 1142 · `pxdb`·`p9db` 생성 1044 ·
  `mysql.user` 1142 · `CREATE USER` 1227 거부. `SHOW GRANTS` = 두 패턴 + USAGE.
- **컨테이너 백엔드**(246): `/api/health` → `{"ok":true}`, 앱이 `p246_db` 를 스스로 생성, 앱 env `DB_HOST=host.docker.internal
  DB_USER=factory_app DB_NAME=p246_db`, 앱 로그의 `initDb failed` 0건.
- **팩토리 dev-DB 경로**: `DbOpsService._connect(246)` → `('p246_db', 'factory_app@%')` — 로컬에서 처음으로 동작.
- **호스트 백엔드**(245): `/api/health` → `{"ok":true}`, `p245_db` 생성, 앱 env 의 팩토리 비밀 0개.

### 대화하기·질문 코드 모드의 DB — 프로젝트별 읽기 전용 계정 `factory_ro_p{id}` (2026-10-03)

> 첫 구현(#30)은 공유 계정 `factory_ro` 하나(`p%\_db` 전체 SELECT)였다. 아래 「프로젝트별 계정」 절이 그것을 대체한다 —
> 이 절의 나머지는 그 이력과 여전히 유효한 원칙(자기 SHOW GRANTS 검증·운영자 모드)이다.

`local_app_db._setup_read_only` · `chat_db_access` · `questions._resolve_deployed_db_info` ·
`conversation_service.resolve_db_env` · `tests/test_local_app_db.py`

코드 모드는 모델이 직접 쓴 SQL 을 프로젝트 DB 에 돌린다("실제 데이터로 답하기"). Coolify 에서는 dev 앱의 공유 사용자를
받는다 — **쓰기 권한이 있고**, SELECT 만 쓰라는 프롬프트 지시뿐이다. 로컬 모드에서는 그 경로가 `dev_coolify_app_uuid` 가
없어 아예 꺼져 있었다(DB 없이 소스만으로 답함).

- (#30, 지금은 쓰지 않음) `setup()` 끝에서 **`factory_ro`** 를 앱 사용자와 같은 방식으로 만들었다: 비밀번호는 `platform_secrets` 의
  `local_app_db_ro_password`(인스턴스 공유), 권한은 **``SELECT, SHOW VIEW ON `p%\_db`.*`` 하나**였다.
- 🔴 **읽기 전용은 기동마다 검증한다.** `ensure_app_user` 는 비밀번호만 증명한다 — 로그인되는 계정은 예전에 받은
  권한(손으로 친 GRANT, 이전 버전)을 그대로 지닌다(리뷰 실측: INSERT/DROP·팩토리 DB SELECT 를 심어 두면 "ready" 로
  통과했다). 그래서 그 계정으로 접속해 **자기 `SHOW GRANTS`** 를 읽고 판정한다 — 허용은 전역 USAGE 와 정해진 스키마의
  SELECT/SHOW VIEW 뿐, 다른 스키마·쓰기 권한·`WITH GRANT OPTION`·역할·PROXY 는 전부 실패. (우리 계정의 수리 방식과
  "빠진 권한" 판정은 아래 「프로젝트별 계정」 절의 후속 수정이 바꿨다.)
- 운영자가 `FACTORY_LOCAL_RO_DB_USER/PASSWORD` 를 주면 생성·수리하지 않고 **검사만** 한다 — 읽기 전용이 아니면(예:
  실수로 `factory_app`) 대화에 DB 를 주지 않는다. **앱 사용자는 운영자 관리인데 읽기 전용은 안 줬으면 역시 DB 없음** —
  우리가 보증할 수 없는 계정을 만들지 않는다.
- `chat_db_access(project)` 는 web 프로젝트 + 계정 준비됨 + **`p{id}_db` 가 실제로 있음**일 때만 접속 정보를 낸다. 배포된
  적 없는 프로젝트는 스키마가 없으니 Coolify 에서 dev 앱이 없을 때처럼 소스 전용으로 답한다.
- 두 진입점(질문 `_process_question`, 대화하기 code mode)이 모드로 가른다: Coolify → 기존 `_build_deployed_db_info` /
  `build_db_env`(변경 없음), 로컬 → `chat_db_access`. 이 경로가 모델에 넘기는 DB 자격증명은 읽기 계정의 것뿐이다
  (#30 에선 `factory_ro`, 지금은 프로젝트별 `factory_ro_p{id}`).

#### 프로젝트별 계정 + 허용 목록 env (2026-10-03, #30 의 두 한계를 닫음)

`local_app_db.ensure_project_reader` · `drop_project_reader` · `claude_pty_runtime.model_cli_env` ·
`claude_service.MODEL_ENV_PHASES` · `tests/test_local_app_db.py`

- **계정이 프로젝트마다 하나다** — `factory_ro_p{id}`, 권한은 ``SELECT, SHOW VIEW ON `p{id}\_db`.*`` 하나(숫자는 와일드카드가
  아니고 `\_` 는 리터럴이라 정확히 그 DB 하나). 비밀번호는 `platform_secrets` 의 `local_app_db_ro_password_p{id}`.
  `setup()` 은 아무 계정도 만들지 않고 "만들어도 된다"(`_reader_base`)만 정한다 — 계정은 그 프로젝트의 **첫 코드 모드 턴에**
  만들어지고, 그것도 **스키마가 실제로 있을 때만**(팩토리 연결로 `information_schema` 확인 — 배포 안 된 프로젝트엔 계정 없음).
- 🔴 **사용할 때마다** 그 계정의 자기 `SHOW GRANTS` 로 검증하고 어긋나면 수리한다(`_enforce_read_only(cfg, patterns)`,
  어긋날 때만 서버를 만진다). 로그인 1회(~ms) — 코드 모드 턴은 모델 시간이 분 단위라 무시할 만하다. 실패하면 DB 없음(fail-closed).
  - 🔴 **판정은 "정확히 같다"이다**(`grant_plan` / `reader_grants_exact`) — 넘치는 것만 보던 첫 판정(부분집합)은 `USAGE` 한 줄만
    남은 계정도 통과시켰다: 로그인은 되니 "ready" 인데 모든 쿼리가 1142, 그리고 스스로 낫지 않았다(리뷰 재현: root 로 SELECT
    를 REVOKE). 이제 **빠진** SELECT/SHOW VIEW 도 수리 대상이다.
  - 🔴 **수리는 GRANT 먼저, 그다음 넘치는 것만 하나씩 REVOKE** 다. 옛 `REVOKE ALL → GRANT` 는 그 사이에 같은 계정의 쿼리가 1142 를
    받았고, 둘 사이에서 연결이 끊기면 USAGE 만 남은 계정이 되었다. 정확히 쪼갤 수 없는 줄 — `WITH GRANT OPTION`·
    `ALL PRIVILEGES`·**컬럼 권한**(`SELECT (a, b), UPDATE (a)` 는 쉼표로 쪼개면 `SELECT (\`a\`` 같은 조각이 되어 REVOKE 가
    1064 였고 영영 스스로 낫지 않았다 — #36 리뷰) — 이 있을 때만 `REVOKE ALL PRIVILEGES, GRANT OPTION` 후 다시 준다(컬럼
    권한도 함께 회수된다). **PROXY** 는 `GRANT … ON … TO` 모양이라 개별 `REVOKE PROXY` 로 떼어진다 — `REVOKE ALL` 은 PROXY 를
    가져가지 않으므로 **reset 경로에서도** 그 뒤에 `REVOKE PROXY` 를 한다(컬럼 권한 + PROXY 가 함께 있으면 첫 수리가 실패해
    그 턴은 DB 없이 돌고 두 번째에야 나았다 — #36 재검증). **역할**은 `REVOKE ALL` 로도
    빠지지 않으므로(MySQL 은 `REVOKE role FROM user` 로만 뗀다) 역할을 받은 계정은 **영구히 DB 없음**(fail-closed) — 운영자가
    역할을 떼야 한다. 수리 뒤 다시 읽어 정확하지 않으면 DB 없음.
  - 동시 수리(여러 턴·인스턴스가 같은 계정을 동시에 고침)에서 이미 회수된 권한의 REVOKE 는 1141/1147/1403 으로 실패한다 — 그건
    실패가 아니라 무시하고, 판정은 수리 뒤 **다시 읽은** 권한으로 한다(#36 리뷰: 병렬 6개 중 1개가 DB 없이 진행).
- **어드민 프로젝트**(`db_source_project_id`)의 reader 는 자기 `p{id}_db` 에 더해 **관리 대상(부모) 앱의 `p{src}_db`** 도 읽는다
  (`reader_patterns`) — 어드민 앱의 실제 데이터는 거기(`SOURCE_DB_NAME`) 있다. Coolify 와 #30 의 공유 사용자는 그걸 읽을 수
  있었는데 첫 프로젝트별 계정은 자기 DB 만 줘서 어드민의 "실제 데이터로 답하기"가 1142 였다(리뷰 지적). 부모 스키마가 있으면
  모델 env 에 `SOURCE_DB_NAME` 으로 이름을 넘기고(대화·질문 프롬프트도 안내 — 질문 프롬프트는 값이 있을 때만), 그 두 스키마
  외에는 여전히 거부. 어드민의 부모가 **바뀌거나 해제되면 `update_project` 가 그 reader 를 즉시 DROP** 한다(비밀번호는 둔다 —
  다음 사용 때 같은 비밀번호·새 권한으로 다시 만들어진다). "다음 사용 때 회수"에만 맡기면 그 어드민으로 대화하기를 다시 쓰지
  않는 한 옛 부모 SELECT 가 무기한 남았다(#36 리뷰 실측).
- 프로젝트 삭제(`DELETE /api/projects/{id}`)가 그 계정과 비밀번호를 지운다(`drop_project_reader`, best effort). **이 프로세스가
  reader 를 켰는지와 무관하게**(Coolify 모드만 제외) — 운영자 모드로 바꾼 뒤나 setup 이 일찍 실패한 인스턴스에서 지워도 고아
  계정이 남지 않게. 그리고 **지워졌거나 비활성인 프로젝트에는 계정을 (다시) 만들지 않는다**(`_project_is_live`) — 삭제 중에 돌던
  턴이 방금 지운 계정을 되살리지 않게.
- 운영자 경로는 그대로: `FACTORY_LOCAL_RO_DB_USER` 를 주면 그 공유 계정을 검사만 하고 쓴다(프로젝트 간 범위는 운영자의 선택).
  앱 사용자가 운영자 관리이고 읽기 계정이 없으면 DB 없음.
- 옛 공유 계정 `factory_ro` 는 더 이상 쓰지 않는다. **자동으로 지우지 않는다**(옛 코드로 도는 인스턴스가 있을 수 있다) —
  모두 새 코드면 `DROP USER 'factory_ro'@'%'` 와 `platform_secrets` 의 `local_app_db_ro_password` 행을 손으로 지워도 된다.
  (로컬 팩토리는 2026-10-04 에 지웠다. 프로젝트별 `local_app_db_ro_password_p{id}` 행은 지우면 안 된다 — 지금 쓰는 키다.)
- **CLI env 는 허용 목록이다.** 대화하기 턴(`stream_turn`)과 질문(`answer_project_question` phase)은 이제 팩토리 env 를
  물려받지 않는다 — `PATH`·`HOME`·로캘·`TMPDIR`·인증서·프록시 같은 실행에 필요한 것, `ANTHROPIC_*`·`CLAUDE_CODE_*`(인증·설정),
  그리고 코드 모드면 그 프로젝트 reader 의 `DB_*`(어드민이면 `SOURCE_DB_NAME`) 뿐. 🔴 `CLAUDE_CODE_*` 는 **접두사가 아니라 이름
  허용 목록**(`_MODEL_ENV_CLAUDE_CODE`: `OAUTH_TOKEN`·`OAUTH_REFRESH_TOKEN`·`USE_BEDROCK/VERTEX/FOUNDRY/GATEWAY/MANTLE/ANTHROPIC_AWS/
  ANTHROPIC_GOOGLE_CLOUD`·`GATEWAY_TOKEN`·각 `SKIP_*_AUTH`·`CERT_STORE`·`HTTP(S)_PROXY`·`PROXY_URL`·클라이언트 인증서·
  `DISABLE_EXPERIMENTAL_BETAS`·`MAX_OUTPUT_TOKENS` 등 인증·백엔드·프록시·설정만)이다. ⚠️ 여기서 이름이 빠지면 그 설치는 **조용히
  키체인 인증으로 떨어지거나 인증에 실패한다** — 첫 목록이 10개를 빠뜨렸다(#36 재검증). 테스트가 목록의 이름이 설치된 CLI
  바이너리에 실제로 있는지 대조한다(오타 방지). `ANTHROPIC_*` 는 접두사로 통과하되 **세션 신원·비밀**(`ANTHROPIC_SESSION_ID`·
  `WORK_ID`·`WORK_SECRET`·`WEBHOOK_SIGNING_KEY`·`ENVIRONMENT_KEY`·`SECRET_*`)은 뺀다 — 인증용 `API_KEY`·`AUTH_TOKEN`·`BASE_URL`·
  백엔드별 `*_BASE_URL`/`*_API_KEY`·`IDENTITY_TOKEN`·모델 이름은 유지. 그 접두사에는 팩토리를 띄운 **부모 Claude Code 세션의 신원**(세션·원격·브리지·호스트 id, 메시징 소켓·토큰,
  tool-use·task id, MCP serve 토큰, 코디네이터·에이전트 팀 스위치)도 실려 오는데, 거부 목록(#33 후속)은 CLI 바이너리에서 뽑은
  이름 10개를 더 흘렸다(#36 리뷰) — 새 CLI 버전마다 또 생긴다. 목록에 없는 것은 `FACTORY_MODEL_ENV_EXTRA` 로. `MYSQL_PASSWORD`·`FACTORY_LOCAL_APP_DB_PASSWORD`·`AWS_*`·봇 토큰은 없다.
  Bedrock/Vertex 처럼 CLI 인증이 `AWS_*`/`GOOGLE_*` 에 기대는 설치는 `FACTORY_MODEL_ENV_EXTRA=AWS_ACCESS_KEY_ID,…` 로
  **이름을 명시해** 넘긴다(허용 목록을 모두에게 넓히지 않는다).
  ⚠️ `build_runtime_env({})` 는 빈 dict 를 "기준 없음"으로 읽어 `os.environ` 을 통째로 복사하므로 `model_cli_env` 는 그것을
  쓰지 않는다(테스트로 고정). 다른 phase(티켓 실행 등)는 바뀌지 않았다.

⚠️ **여전히 경계는 아니다 — 디스크가 남았다.** 호스트에서 `--dangerously-skip-permissions` 로 도는 CLI 는 팩토리 사용자가
읽을 수 있는 파일을 읽는다: `db_config.json`(팩토리 DB 비밀번호), `~/.aws/credentials`, `data/app_settings.json`. env 를 비운
것은 "모델이 실수로 쓰는 경로"를 닫은 것이고, 적대적 모델은 파일로 간다. 막으려면 이 CLI 들을 티켓 실행기처럼 컨테이너에서
돌려야 한다(별도 과제 — 클론과 DB 만 보이게, egress 는 모델 API 와 MySQL 만).
- reader 계정에 자원 한도(`MAX_USER_CONNECTIONS`·`max_execution_time`)가 없다 — 모델이 쓴 무거운 쿼리가 팩토리
  자신의 MySQL 을 짓누를 수 있다.
- (프로젝트별 계정에서는 매 사용 시 준비·검증하므로 「기동 때 실패하면 재기동까지 DB 없음」은 더 이상 없다.)

실측(로컬 MySQL 9.6, LLM 1회): `factory_ro` 로 `p246_db.memos` SELECT 허용 / INSERT·UPDATE·DROP TABLE 1142 ·
`CREATE DATABASE p999_db` 1044 · 팩토리 DB 읽기 1142. 배포 안 된 `p999` → `chat_db_access` = None. 실제
`answer_project_question` 이 `mysql` 로 조회해 "총 3개 — 장보기·운동·독서" 로 답함(저장소 README 엔 데이터 없음).
권한 강제: `factory_ro` 에 `INSERT, DROP ON p%\_db`·`SELECT ON dev_factory` 를 심고 `setup()` → "held more than read-only —
revoked and re-granted", 결과 `SHOW GRANTS` = USAGE + `SELECT, SHOW VIEW ON p%\_db` 만. `FACTORY_LOCAL_RO_DB_USER=factory_app`
→ 대화 DB 없음.

실측(프로젝트별, 로컬 MySQL 9.6, LLM 1회): `p99901_db`(3행)·`p99902_db` 를 만들고 99901 의 첫 `chat_db_access` → `factory_ro_p99901`
생성. 자기 DB SELECT 허용 / `p99902_db.notes` SELECT 1142 · `p99902_db` 접속 1044 · 자기 DB INSERT 1142 · 팩토리 DB 1142.
`SHOW GRANTS` = USAGE + ``SELECT, SHOW VIEW ON `p99901\_db`.*``. root 로 `p99902_db` SELECT 를 심으면 읽혔다가, 다음 사용에서
"held more than read-only — revoked and re-granted" 후 다시 1142. 배포 안 된 99903 → None, 계정 생성 안 됨. 실제
`answer_project_question` 1회(프로세스 env 에 `MYSQL_PASSWORD`·`AWS_SECRET_ACCESS_KEY` 를 둔 채) → 모델의 `echo` 출력
`MYSQL_PASSWORD=UNSET AWS=UNSET DB_USER=factory_ro_p99901`, 조회 "3행". 끝에 `drop_project_reader` → 계정·비밀번호 0, 탐침 스키마 삭제.

실측(후속 수정, 로컬 MySQL 9.6, LLM 0): 부모 99701·어드민 99702(`db_source_project_id=99701`)·제3 99703 스키마와 프로젝트 행 →
어드민 `chat_db_access` 가 `source_database=p99701_db` 를 내고, 자기 DB OK·부모 DB OK·제3 DB 1044. root 로 자기 DB 의 SELECT 를
REVOKE → 다음 사용에서 "missing=[p99702\_db]" 로 GRANT 복구, 조회 OK. `INSERT` 와 제3 DB SELECT 를 심음 → "revoked=[…]" 로
**개별 REVOKE**(REVOKE ALL 없음), 결과 두 스키마의 SELECT/SHOW VIEW 만. 어드민을 비활성으로 바꾸고 계정을 지운 뒤 호출 → None,
계정 재생성 없음. `_reader_base` 를 비운 채 `drop_project_reader` → 계정 삭제됨. Claude Code 세션 안에서 `model_cli_env()` →
`CLAUDE_CODE_SESSION_ID`·`MESSAGING_TOKEN`·`MESSAGING_SOCKET`·`CHILD_SESSION`·`ENTRYPOINT`·`EXECPATH` 빠짐, 그 env 로
`claude auth status` → loggedIn true. 탐침 스키마·계정·비밀번호·프로젝트 행 삭제, `factory_app`·`factory_ro` 권한 불변.

실측(#36 리뷰 반영, 로컬 MySQL 9.6, LLM 0): `SELECT (a, b), UPDATE (a) ON p99712_db.t` 를 심음 → 다음 사용에서 `reset=True` 로
복구, 남은 권한 = USAGE + 자기 DB SELECT/SHOW VIEW. 어드민 99711 을 부모 99713 으로 쓰다가 `drop_project_reader(…, forget_password=False)`
(부모 변경 경로) → 계정 없음, 옛 자격증명으로 99713 접속 1045. 부모 99712 로 다음 사용 → 99712 OK·99713 1044·같은 비밀번호.
자기 DB 에 INSERT/DELETE 를 심고 병렬 8개 → 8개 모두 준비 완료(1141 무시), 결과 두 스키마의 SELECT/SHOW VIEW 만. 허용 목록 env
(`CLAUDE_CODE_*` 0개) 로 `claude auth status` → loggedIn true(키체인 인증). 탐침 스키마·계정·비밀번호 0.
재검증 반영 실측: 다른 스키마 컬럼 권한(`SELECT (a, b), UPDATE (a)`) + `PROXY ON ''@''` 를 함께 심음 → **한 번의 수리**로
`reset=True` + `REVOKE PROXY`, 결과 USAGE + 자기 DB SELECT/SHOW VIEW 만. 허용 목록 env 로 `claude auth status` loggedIn true.

## 같은 커밋 재배포 — 배포 기록은 (프로젝트, 커밋) 당 한 행 (2026-10-03)

`local_deploy_service._create_deployment_record` / `_resolve_commit` · `tests/test_local_deploy_service.py`

어떤 DB 에는 모델에도 이력에도 없는 **`UNIQUE (project_id, commit_hash)`** 인덱스(`uniq_deployments_project_commit`)가
있다 — 로컬 DB 가 그렇다(외부 CD 서비스나 수동 마이그레이션이 남긴 것으로 보인다). 거기서는 이미 배포한 커밋의 기록을 새로
넣는 순간 1062 로, **같은 커밋 재배포라는 평범한 일**이 전부 실패했다: CI 요청 재실행, 수동 재배포, 그리고 수동 배포 API 의
기본 `commit_hash="HEAD"` 는 두 번째부터 매번(실측에서 반복해서 걸렸다).

- 기록은 **(프로젝트, 커밋)의 기존 행을 이번 시도로 되돌려 재사용**한다(status·ticket·payload·시각, 오류·URL 비움). 없으면
  새로 넣고, 다른 인스턴스가 그 사이 넣어 경합에서 지면 갱신으로 재시도. 인덱스가 있든 없든 같은 동작.
- 경합이 아닌 무결성 오류(NOT NULL 등)는 **원래 예외를 그대로** 올린다 — 재시도 뒤 일반 메시지로 바꾸면 원인이 사라진다.
- 수동 배포의 `HEAD` 는 `ls-remote <repo> refs/heads/<branch>` 로 **실제 SHA** 로 해석해 기록한다(실패하면 `HEAD` 그대로).
  `GIT_TERMINAL_PROMPT=0`(비공개 https 저장소가 tty 에서 자격증명을 기다리지 않게), 30초 타임아웃이면 프로세스를 죽인다.
- ⚠️ **한 행을 재사용하므로 시도마다 자기 결과만 쓴다**: 기록 갱신은 `started_at` = 이번 시도의 시작 시각일 때만. 같은 커밋의
  멈춘 이전 시도가 깨어나 "deployment row lost" 로 FAILED 를 쓰면, 그 사이 행을 재사용해 성공한 새 시도의 결과를 덮었을
  것이다(리뷰). `queued_at`·`started_at` 은 이번 시도, `id`·`created_at` 은 첫 시도의 것이다 — (프로젝트, 커밋) 당 한 행이라
  시도별 이력(이전 실패 기록)은 남지 않는다. 의도한 설계다(인덱스가 있는 DB 에서는 애초에 둘 수 없다).
- CI 의 모바일 APK 기록(`ci_worker_service`)도 같은 규칙 — 그냥 넣으면 같은 커밋 CI 재실행에서 1062 가 나고 **CI 요청의 상태
  변경까지 함께 롤백**돼 요청이 다시 돌았을 것이다.

실측(로컬 DB, 인덱스 있음): 기본 `HEAD` 배포 두 번 → 둘 다 성공, `HEAD` 가 tip `67e1d8ed` 로 해석돼 그 커밋의 기존 기록
(id 44) 재사용(기록 수 1 유지, `HEAD` 로 적힌 기록 0), 이전에 배포한 커밋 `162fc88a` 재배포 → 기존 기록(id 64) 재사용, 성공.
