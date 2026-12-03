import mysql, { Pool, RowDataPacket, ResultSetHeader } from 'mysql2/promise';
import { logger } from '@/utils/logger';

// 스키마명은 배포 시 주입되는 DB_NAME 에서만 읽는다.
//
// ⚠️ AI: 이 함수를 하드코딩 상수로 되돌리지 말 것. 두 가지가 동시에 지켜져야 한다.
//   (1) 하드코딩·fallback 없음 — `'p90_db'` 같은 리터럴을 남기면, 이 저장소에서 파생된
//       프로젝트가 DB_NAME 을 정상 주입받고도 **부모 프로젝트의 DB에 붙는다.**
//       (실제 사고 2026-07-30: project_91 이 p90_db 에 붙어 부모의 계정 데이터를 덮어씀)
//   (2) 모듈 최상단이 아니라 함수 안에서 읽는다 — 최상단에서 throw 하면 `next build` 가 깨진다.
//       page data 수집 단계가 API 라우트 모듈을 import 하고, import 만으로 최상단 코드가
//       실행되는데 빌드 환경에는 DB_NAME 이 없는 것이 정상이기 때문이다.
function schemaName(): string {
  const name = process.env.DB_NAME;
  if (!name) throw new Error('DB_NAME 환경변수가 없어 DB에 접속할 수 없습니다.');
  return name;
}

let pool: Pool | null = null;
let initPromise: Promise<void> | null = null;

async function ensureSchema(): Promise<void> {
  const tempConn = await mysql.createConnection({
    host: process.env.DB_HOST,
    port: Number(process.env.DB_PORT) || 3306,
    user: process.env.DB_USER,
    password: process.env.DB_PASSWORD,
  });
  try {
    await tempConn.execute(
      `CREATE DATABASE IF NOT EXISTS \`${schemaName()}\` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci`
    );
  } finally {
    await tempConn.end(); // MUST be in finally — execute 실패 시 커넥션 누수 방지 (Ticket #1311)
  }
}

export function getPool(): Pool {
  if (!pool) {
    pool = mysql.createPool({
      host: process.env.DB_HOST,
      port: Number(process.env.DB_PORT) || 3306,
      user: process.env.DB_USER,
      password: process.env.DB_PASSWORD,
      database: schemaName(),
      waitForConnections: true,
      connectionLimit: 10,
      queueLimit: 0,
      charset: 'utf8mb4',
      dateStrings: ['DATE'], // ← MANDATORY: DATE 컬럼을 'YYYY-MM-DD' 문자열로 (UTC Date 객체 아님, Ticket #2298)
    });
  }
  return pool;
}

// Promise caching prevents race conditions
export async function initDb() {
  if (pool) return;
  if (!initPromise) { initPromise = _doInit(); }
  return initPromise;
}

async function _doInit() {
  try {
    await ensureSchema();
    const p = getPool();
    // AI: Add your CREATE TABLE statements here
  } catch (error) {
    pool = null;
    initPromise = null;
    throw error;
  }
}

export type { RowDataPacket, ResultSetHeader };
