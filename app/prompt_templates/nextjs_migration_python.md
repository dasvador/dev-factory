# Python → Next.js 이관 보충

공통 지침(`nextjs_migration_guide.md`)에 더해, 파이썬 원본에서 자주 걸리는 것들만 짚는다.

## 프레임워크별 대응

| 원본 | Next.js 대응 |
|---|---|
| `@app.route("/api/x", methods=["GET"])` (Flask) | `src/app/api/x/route.ts`의 `export async function GET()` |
| `@app.route("/api/x/<int:id>", methods=["DELETE"])` | `src/app/api/x/[id]/route.ts`의 `export async function DELETE(_, { params })` |
| `send_from_directory(STATIC_DIR, "index.html")` | 정적 HTML을 App Router 페이지(`src/app/page.tsx`)로 재구현 |
| `jsonify(obj), 400` | `NextResponse.json(obj, { status: 400 })` |
| `request.get_json(silent=True) or {}` | `await request.json().catch(() => ({}))` |
| Django `models.py` / FastAPI Pydantic 모델 | `ensureSchema()`의 `CREATE TABLE IF NOT EXISTS` DDL |
| Django `urls.py` / FastAPI `APIRouter` | App Router 디렉토리 구조 |

## 파이썬 특유의 주의점

- **경로 파라미터 타입**: Flask의 `<int:id>`는 정수 강제였다. Next에서는 문자열로 오므로
  `Number(params.id)` 변환 + `Number.isInteger` 검증으로 **같은 400/404 동작**을 재현한다.
- **파일 락(`threading.Lock`)으로 지키던 동시성**은 DB 트랜잭션으로 대체된다. 락을 흉내내지 말 것.
- **`float`로 다루던 금액**은 통화 계산에서 오차가 난다. 스키마에서 `DECIMAL(...)`을 쓰고
  화면 표기 형식(소수점 자리)은 원본과 동일하게 맞춘다.
- **날짜 검증**(`datetime.strptime(date, "%Y-%m-%d")`)은 형식 검증까지 포함한다.
  정규식만으로 통과시키지 말고 실제 유효 날짜인지 확인해 원본과 같은 에러 메시지를 낸다.
- **정렬 규칙**을 그대로 옮긴다 (예: `sort(key=lambda e: (e["date"], e["id"]))` → SQL `ORDER BY date, id`).
- `PORT` 환경변수로 포트를 바꾸던 코드는 옮기지 않는다 — 배포는 3000 고정 계약이다.

## 삭제 시 유의

`__pycache__/`, `*.pyc`, `venv/`는 보통 `.gitignore` 대상이라 저장소에 없다.
`.gitignore` 자체는 **Next.js용으로 갱신**한다(`node_modules/`, `.next/` 추가).
