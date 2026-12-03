// Ticket #2169: HaveIBeenPwned (HIBP) k-anonymity 侵害パスワード照会。
//
// 平文パスワードは外部に一切送らない。SHA-1 ハッシュの先頭 5 文字（prefix）だけを
// https://api.pwnedpasswords.com/range/{prefix} に送り、返ってきた候補リストの中に
// 残り 35 文字（suffix）が含まれるかをローカルで突き合わせる（k-anonymity）。
// API キー不要。
//
// fail-open 方針: HIBP API が落ちている／タイムアウト／非 200 の場合は侵害判定を
// スキップして false（=未侵害扱い）を返し、外部依存の障害でサインアップを止めない。

import { createHash } from 'node:crypto';
import { logger } from '@/utils/logger';

const HIBP_RANGE_URL = 'https://api.pwnedpasswords.com/range/';

/** 外部 API がハングしても呼び出し側を止めないためのタイムアウト（ms）。 */
const HIBP_TIMEOUT_MS = 3000;

/**
 * パスワードが既知の漏洩データに含まれるかを HIBP k-anonymity で判定する。
 * 侵害済みなら true、未侵害もしくは API 障害時（fail-open）は false を返す。
 */
export async function isBreachedPassword(password: string): Promise<boolean> {
  if (typeof password !== 'string' || password.length === 0) return false;

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), HIBP_TIMEOUT_MS);
  try {
    const sha1 = createHash('sha1').update(password, 'utf8').digest('hex').toUpperCase();
    const prefix = sha1.slice(0, 5);
    const suffix = sha1.slice(5);

    const res = await fetch(`${HIBP_RANGE_URL}${prefix}`, {
      // Add-Padding: レスポンスサイズから当たり判定を推測されないようにする（任意）。
      headers: { 'Add-Padding': 'true' },
      signal: controller.signal,
    });
    if (!res.ok) {
      // fail-open: API 障害ではサインアップを止めない。ユーザー入力の失敗ではない
      // ので warn 相当（インフラ事象）として記録する。
      logger.warn('HIBP breach check skipped (non-ok response)', { status: res.status });
      return false;
    }

    const text = await res.text();
    for (const line of text.split('\n')) {
      const candidate = line.split(':')[0]?.trim().toUpperCase();
      if (candidate && candidate === suffix) {
        return true;
      }
    }
    return false;
  } catch (err) {
    // ネットワークエラー／タイムアウト（abort）→ fail-open。
    logger.warn('HIBP breach check skipped (request failed)', {
      error: err instanceof Error ? err.message : String(err),
    });
    return false;
  } finally {
    clearTimeout(timer);
  }
}
