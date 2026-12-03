# Coolify 배포 로그 픽스처 (실측 원본)

`GET {COOLIFY}/api/v1/deployments/{deployment_uuid}` 의 `logs` 를 파싱해 `output` 만 이어 붙인 것.
**손으로 쓴 문자열이 아니라 실제 파이프라인이 만든 바이트**다 — `extract_failure_reason` /
`classify_failure` 테스트는 반드시 이 파일을 입력으로 써야 한다. 합성 입력으로 테스트하면
초록인데 실전에서 안 도는 상태가 된다.

## 모집단 (2026-08-21 전수)

**Coolify 등록 앱 42개 · 배포 920건 · 실패 9건 (1.0%)** — 실패 사례는 이게 전부다.
⚠️ 부분 스캔은 결론을 바꾼다: 같은 날 두 번의 부분 스캔이 각각 4건·5건을 봤고,
서로 다른 건을 놓쳐 "lockfile 실패는 0건" / "디스크 풀은 없다" 는 **반대되는 오결론**이 나왔다.
앱 목록은 팩토리 DB(`dev_coolify_app_uuid`)가 아니라 **Coolify `/applications`** 에서 받을 것 —
DB 에 없는 앱(prod 등)이 실제로 실패하고 있다.

마스킹: `COOLIFY_BUILD_SECRETS_HASH` 값, base64 SSH 키. 그 외 비밀값은 원본에 없다
(`SECRET=$NEXTAUTH_SECRET` 은 셸 변수 확장이지 값이 아니다). 메타데이터는 `MANIFEST.json`.

## 이 저장소에 담긴 형태: `.json` (원본 응답), `.log` 아님

README 본문의 표는 파일명을 `.log` 로 적고 있지만, 여기 커밋된 것은 **`.json`** 이다 —
`logs` 를 파싱해 `output` 만 이어 붙인 평문이 아니라, **Coolify 가 돌려주는 항목 배열
그대로**다(비밀값 마스킹만 적용). 이유는 테스트하는 대상이 다르기 때문이다:

`get_deployment_logs` 는 항목 수십~수백 개짜리 JSON 을 돌려주고,
`deploy_failure.extract_failure_block` 이 하는 일의 **절반은 그중 실패 항목 하나를
골라내는 것**이다. 평문으로 이어 붙인 파일을 입력으로 쓰면 그 선별이 검증되지 않고,
정상 빌드 출력(npm 경고 등)까지 분류기에 섞여 들어간다 — 즉 실전과 다른 것을 테스트하게
된다. 파일명·모집단·마커 위치는 표 그대로이며 확장자만 다르다.

## 실패 9건 + 성공 대조군 1건

| 파일 | 앱 | dur | exit | 마커(끝에서 N줄) | 기대 분류 |
|---|---|---|---|---|---|
| `p80_20260706_artifacts_dir_exists.log` | dev-p80 | 52s | 128 | `already exists…` (14) | retryable |
| `p91_20260730_npm_ci_lockfile.log` | dev-p91 | 27s | 1 | `npm error` (25) / `from lock file` (57) | **deterministic** |
| `p70dev_20260731_disk_full.log` | dev-p70 | 116s | 1 | `No space left on device` (25) | retryable |
| `p70prod_20260814_0834_ssh_reset.log` | **prod**-p70 | 432s | 255 | `kex_exchange_identification` (3) | retryable |
| `p70prod_20260814_0852_server_not_functional.log` | **prod**-p70 | — | — | `Server is not functional` (13) | retryable |
| `p70dev_20260814_1025_exit255.log` | dev-p70 | 119s | 255 | **없음** | retryable |
| `p70dev_20260817_nixpkgs_429.log` | dev-p70 | 52s | 1 | `Too Many Requests` (26) | retryable |
| `p70dev_20260820_1054_exit255.log` | dev-p70 | 119s | 255 | **없음** | retryable |
| `p70dev_20260820_2131_exit255.log` | dev-p70 | 396s | 255 | **없음** | retryable |
| `p70dev_20260821_image_reuse_success.log` | dev-p70 | 9s | — | (성공 대조군) | 분류 대상 아님 |

## 이 픽스처가 지켜야 할 함정

### 1. exit 255 는 SSH 연결 끊김이다 — 추론이 아니라 로그에 문자로 있다

`p70prod_20260814_0834_ssh_reset.log` 에만 남아 있다:

```
SSH connection failed. Retrying... (Attempt 2/3, waiting 4s)
Error: Connection timed out during banner exchange
kex_exchange_identification: read: Connection reset by peer
```

⚠️ **Coolify 는 연결 '설정' 만 3회 재시도하고 빌드는 재시도하지 않는다.** 그래서 dev 의 exit 255
3건은 설정은 성공하고 `docker exec` 도중에 끊겨 **마커가 하나도 안 남고 로그가 문장 중간에서
끊긴다.** 미분류를 `deterministic` 으로 두면 실측 9건 중 3건이 재시도를 못 받는다
→ **미분류 → `retryable`** 비대칭의 근거가 이 3개 파일이다.

### 2. `npm ERR!` 는 9건 어디에도 없다

실제 접두사는 **`npm error`** (npm 10+ 에서 바뀌었다). `npm ERR!` 로 매칭하면
유일한 deterministic 사례를 못 잡는다.

### 3. 분류를 발췌 길이에 묶지 말 것

판독 가능한 마커는 전부 끝에서 3~26줄 안에 있어 `N=26` 이면 **우연히** 전부 걸린다.
그러나 같은 파일의 `from lock file` 은 **57줄**이다 — 즉 안전 여유가 없고, 어떤 패턴을 고르느냐에
분류 정확도가 걸린다. ⇒ **분류 입력은 블록 전체**(최대 12KB, 비용 0), 로그에 남기는 발췌만 짧게.

### 4. 429 와 디스크 풀은 서로 반대 방향의 압력이다

- `p70dev_20260817_nixpkgs_429.log` — docker cleanup(23:00 KST) **19분 뒤**. 캐시가 지워져
  nixpkgs 를 GitHub 에서 새로 받다가 rate limit.
- `p70dev_20260731_disk_full.log` — 공유 dev 호스트 **디스크 고갈**.

⚠️ **그래서 "cleanup 빈도를 낮추자" 는 단순 처방은 위험하다.** 디스크는 이미 빠듯하고,
`jang2su-dev` 만 하루 2회(`0 0,14 * * *` UTC = 09:00·23:00 KST)로 올라가 있는 데에는 이유가 있다.
필요한 건 빈도 조정이 아니라 **nix 레이어만 살리는 것**이다.

## 폴링 예산 (`deploy_warmup_service`) — 실측 근거

성공 배포 911건:

| 범위 | n | 중앙 | p90 | p99 | max | 360s 초과 |
|---|---|---|---|---|---|---|
| dev | 878 | 152s | 208s | 284s | **439s** | 3건 |
| rc | 12 | 167s | 203s | 261s | 261s | 0건 |
| prod | 21 | **305s** | 346s | 432s | **432s** | 1건 |
| 전체 | 911 | 153s | 233s | 341s | **439s** | **4건** |

현재 예산은 `range(18) × sleep(20)` = **정확히 360초**.

- **성공한 배포 4건이 이미 이 예산을 넘는다** — warm-up 이 정상 배포를 놓치고 있었다.
- **prod 는 중앙값이 305s** 로 예산에 상시 근접한다.
- 실패 최댓값은 **396s** 로 성공 dev 최댓값(439s)보다 작지만 예산(360s)보다는 크다.
  ⚠️ 08-20 21:31 건은 **21:37:45 에 warm-up 이 포기 → 21:38:19 에 Coolify `failed`** 로,
  포기 시점엔 아직 `in_progress` 였다. 즉 3값 반환(finished/failed/timeout)을 넣어도
  그 사고는 `failed` 가 아니라 `timeout` 으로 잡히고, `failed` 에 매달린 재시도는 **0회 발화**한다.
- ⇒ 예산은 "성공 분포"가 아니라 **종결 상태 도달**로 잡을 것. 상한은 관측 최댓값(439s)의 배수로
  넉넉히(예: 1200s). Coolify 자체 상한은 `dynamic_timeout = 3600`.

## 범위 밖이지만 기록해 둘 것

**prod 배포 실패는 아무도 보고 있지 않다.** 9건 중 2건이 prod(`jang2su-p70`, 08-14)인데,
정체 감시(C)는 dev 브라우저 테스트 경로에만 붙는다.
