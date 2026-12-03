# Dev Traefik 프록시 기동 런북 (내일 라이브용 — 아직 적용 X)

대상: 공유 dev 박스 `jang2su-dev` (13.192.236.136). alpha 경유 SSH로 접속
(`ec2-user@10.0.130.22` → `root@13.192.236.136`, key `~/.ssh/jang2su-deploy`).

## 근본 원인 (Phase 0 확인)
- `/data/coolify/proxy/docker-compose.yml` 첫 줄이 `version: 3.8` (따옴표 없음).
- 설치된 Docker Compose v5.1.3가 `version must be a string`로 거부 → `docker compose up` 실패 → 프록시 미기동(80/443 REFUSED).

## 실행 순서 (의존성)
1. **먼저 방화벽 제한** — `scripts/dev_firewall_restrict_80_443.py --apply` (80/443 → VPN only).
   프록시가 뜨기 전에 막아야, 떠도 공개 노출이 안 됨.
2. **프록시 compose 수정 + DNS-01 구성** (아래) — DNS-01이라 공개 80 불필요.
3. **프록시 기동 + 검증**.

## 2-a. compose version 버그 수정 (필수)
```bash
# obsolete 'version' 키 제거 (권장)
sed -i '/^version:/d' /data/coolify/proxy/docker-compose.yml
# 대안: 따옴표 추가
# sed -i 's/^version: 3.8/version: "3.8"/' /data/coolify/proxy/docker-compose.yml
```

## 2-b. DNS-01(Route53) 구성 — A안 (P2와 합쳐짐)
현재 compose는 HTTP-01(`acme.httpchallenge`)이라, 80을 VPN으로 막으면 인증서 발급이 실패함.
DNS-01로 교체 필요. compose의 traefik `command:`에서 httpchallenge 라인을 제거하고 추가:
```
  - --certificatesresolvers.letsencrypt.acme.dnschallenge=true
  - --certificatesresolvers.letsencrypt.acme.dnschallenge.provider=route53
  - --certificatesresolvers.letsencrypt.acme.storage=/traefik/acme.json
```
그리고 traefik 서비스에 환경변수(최소권한 Route53 키) 주입. **키는 이미 발급됨** —
로컬 `~/.factory_dev_dns01_route53.env` (chmod 600, repo 밖)에 저장:
```
    environment:
      - AWS_REGION=ap-northeast-1
      - AWS_ACCESS_KEY_ID=<access key id>   # secret은 위 파일에서
      - AWS_SECRET_ACCESS_KEY=<~/.factory_dev_dns01_route53.env 참조>
```
> IAM 유저 `factory-traefik-dev-dns01`, 정책 `factory-traefik-dev-route53-dns01` —
> jan2s.ai zone(Z009048020OKR00KJL0WL)에 대한 ChangeResourceRecordSets/ListResourceRecordSets +
> ListHostedZones(*) + GetChange(change/*)만 보유. 2026-05-27 읽기 검증 완료.

## 2-c. 기동 + 검증
```bash
cd /data/coolify/proxy && docker compose up -d
docker compose ps
ss -tlnp | grep -E ':80|:443'      # listen 확인
```
VPN에서: `curl -kI https://<sub>.dev.jan2s.ai`  (P5 E2E에서 p206로)

## ⚠️ 기동 전 반드시 확인
- **p80(3080) 컨테이너 재시작 안 되는지**: `docker compose up -d`는 proxy만 올리므로 앱 컨테이너는 안 건드려야 정상. up 전후 `docker ps`로 p80 컨테이너 `Up ...` 유지 확인.
- **Coolify가 이 compose를 덮어쓰는지 미확인**: 파일이 5/27 최근 수정됨 → Coolify가 proxy 작업 시 재생성할 가능성. 만약 Coolify-managed로 재생성하면 위 수동 수정이 날아갈 수 있음. → 기동 방식(수동 compose vs Coolify "Start Proxy" + 커스텀 config) 내일 실측 후 확정.
