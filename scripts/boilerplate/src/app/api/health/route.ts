// PRE-BUILT health / warm-up endpoint. AI: 이 파일은 수정/삭제하지 말 것.
//
// 공개(인증 불필요) GET 라우트. `initDb()`를 호출해 ensureSchema + boot seed를
// 실행한다. 배포 직후 dev-factory의 deploy warm-up이 이 경로를 핑하면, 무트래픽
// 컨테이너에서도 로그인/방문 없이 스키마 마이그레이션·시드가 적용된다.
// (앱-불문 트리거 — 인증이 필요한 라우트와 달리 항상 DB init을 보장한다.)
// 부작용은 멱등 DB init뿐. 일반 API 라우트이므로 mysql2 import는 빌드에 안전하다
// (instrumentation.ts 와 달리 Node.js 런타임에서만 번들된다).
import { initDb } from '@/lib/db';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function GET() {
  try {
    await initDb();
    return Response.json({ ok: true });
  } catch (err) {
    return Response.json(
      { ok: false, error: err instanceof Error ? err.message : String(err) },
      { status: 500 },
    );
  }
}
