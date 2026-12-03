'use strict';

/**
 * minnanocare.jp 문의메일 포워더 (SES inbound -> Lambda -> SES send)
 *
 * 흐름:
 *   고객 -> billing/support/privacy@minnanocare.jp (SES 수신)
 *     -> Receipt Rule: S3 저장(inbound/{messageId}) + 이 Lambda 호출
 *     -> 원본을 S3에서 읽어 From/Reply-To 재작성 후 info@example.com 로 SendRawEmail
 *
 * 전달 형태(2번 "창구주소 표시"):
 *   From:     "홍길동 (hong@example.com)" <billing@minnanocare.jp>
 *   Reply-To: hong@example.com          (답장 누르면 고객에게 직행)
 *   To/제목/본문: 원본 유지 (첨부 등 바이너리 보존)
 *
 * 샌드박스에서도 동작: 발신 도메인 minnanocare.jp(DKIM 검증) + 수신지 info@example.com(이메일 검증)만 있으면 됨.
 */

const { S3Client, GetObjectCommand } = require('@aws-sdk/client-s3');
const { SESClient, SendRawEmailCommand } = require('@aws-sdk/client-ses');

const REGION = process.env.AWS_REGION || 'ap-northeast-1';
const BUCKET = process.env.MAIL_BUCKET || 'minnanocare-jp-inbound-mail';
const KEY_PREFIX = process.env.MAIL_KEY_PREFIX || 'inbound/';
const FORWARD_TO = process.env.FORWARD_TO || 'info@example.com';
const ALLOWED_RECIPIENTS = (process.env.ALLOWED_RECIPIENTS ||
  'billing@minnanocare.jp,support@minnanocare.jp,privacy@minnanocare.jp')
  .split(',').map((s) => s.trim().toLowerCase());

// 문의 인입(선택): 파싱한 문의를 어드민(#81)의 인입 API로 best-effort POST 한다.
// 공개 relay(hooks.jan2s.ai)를 경유해 VPN 뒤 어드민에 닿는다. 인입 실패는 포워딩과 무관(무시).
const INGEST_URL = process.env.INGEST_URL ||
  'https://hooks.jan2s.ai/inquiry/minnanocare-jp-admin-dev/dev';
const INGEST_SECRET = process.env.INQUIRY_INGEST_SECRET || '';

const s3 = new S3Client({ region: REGION });
const ses = new SESClient({ region: REGION });

function streamToBuffer(stream) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    stream.on('data', (c) => chunks.push(c));
    stream.on('error', reject);
    stream.on('end', () => resolve(Buffer.concat(chunks)));
  });
}

// RFC2047 encoded-word (UTF-8 base64) for non-ASCII display names; quote ASCII names with specials.
function encodeDisplayName(str) {
  if (/^[\x20-\x7E]*$/.test(str)) {
    if (/[(),<>@;:\\".\[\]]/.test(str)) {
      return '"' + str.replace(/\\/g, '\\\\').replace(/"/g, '\\"') + '"';
    }
    return str;
  }
  return '=?UTF-8?B?' + Buffer.from(str, 'utf8').toString('base64') + '?=';
}

// Unfold a header value (joins continuation lines) for parsing.
function unfold(v) {
  return v.replace(/\r?\n[ \t]+/g, ' ').trim();
}

// Remove a header (incl. folded continuation lines) from a header string block.
function stripHeader(headers, name) {
  const re = new RegExp('^' + name + ':[^\\n]*(?:\\r?\\n[ \\t][^\\n]*)*\\r?\\n?', 'gim');
  return headers.replace(re, '');
}

function getHeader(headers, name) {
  const re = new RegExp('^' + name + ':([^\\n]*(?:\\r?\\n[ \\t][^\\n]*)*)', 'im');
  const m = headers.match(re);
  return m ? unfold(m[1]) : '';
}

function parseAddress(addr) {
  // "Name" <email> | Name <email> | email
  let m = addr.match(/^\s*(.*?)\s*<([^>]+)>\s*$/);
  if (m) {
    let name = m[1].trim().replace(/^"(.*)"$/, '$1').trim();
    return { name, email: m[2].trim() };
  }
  return { name: '', email: addr.trim() };
}

function buildRawMessage(rawBuf, channelAddress) {
  // Split headers / body, keep body as raw bytes (preserve attachments).
  let sep = '\r\n\r\n';
  let idx = rawBuf.indexOf(sep);
  if (idx === -1) { sep = '\n\n'; idx = rawBuf.indexOf(sep); }
  if (idx === -1) { // no body
    idx = rawBuf.length; sep = '';
  }
  const headerStr = rawBuf.slice(0, idx).toString('utf8');
  const bodyBuf = rawBuf.slice(idx); // includes the blank-line separator

  const origFrom = getHeader(headerStr, 'From');
  const { name, email } = parseAddress(origFrom);
  const display = name ? `${name} (${email})` : email;
  const newFrom = `From: ${encodeDisplayName(display)} <${channelAddress}>`;
  const replyTo = `Reply-To: ${email || channelAddress}`;

  let h = headerStr;
  // Drop headers that become invalid / conflicting after rewrite.
  ['From', 'Reply-To', 'Return-Path', 'Sender', 'DKIM-Signature', 'X-SES-RECEIPT', 'X-SES-DKIM-SIGNATURE']
    .forEach((n) => { h = stripHeader(h, n); });
  h = h.replace(/^[\r\n]+/, ''); // tidy leading blank lines

  const newHeaderStr = newFrom + '\r\n' + replyTo + '\r\n' + h.replace(/\r?\n$/, '');
  return Buffer.concat([Buffer.from(newHeaderStr, 'utf8'), bodyBuf]);
}

// ── 문의 인입용 파싱 헬퍼 (best-effort, 실패는 무시) ──────────────────

// 수신 창구주소 → 문의구분(channel). billing/support/privacy 외는 'other'.
function channelCategory(addr) {
  const a = (addr || '').toLowerCase();
  if (a.startsWith('billing@')) return 'billing';
  if (a.startsWith('support@')) return 'support';
  if (a.startsWith('privacy@')) return 'privacy';
  return 'other';
}

// RFC2047 encoded-word 디코딩(제목/이름). charset 은 UTF-8 가정(best-effort).
function decodeMimeWords(str) {
  if (!str) return '';
  return String(str)
    .replace(/\?=[ \t]*=\?/g, '?==?') // 인접 encoded-word 사이 공백 제거
    .replace(/=\?([^?]+)\?([BbQq])\?([^?]*)\?=/g, (m, cs, enc, txt) => {
      try {
        if (enc.toUpperCase() === 'B') return Buffer.from(txt, 'base64').toString('utf8');
        const q = txt.replace(/_/g, ' ')
          .replace(/=([0-9A-Fa-f]{2})/g, (x, h) => String.fromCharCode(parseInt(h, 16)));
        return Buffer.from(q, 'binary').toString('utf8');
      } catch (e) { return m; }
    });
}

// Content-Transfer-Encoding 에 맞춰 본문 조각을 디코딩.
function decodeBody(content, enc) {
  const e = (enc || '').trim().toLowerCase();
  if (e === 'base64') return Buffer.from(content.replace(/\s/g, ''), 'base64').toString('utf8');
  if (e === 'quoted-printable') {
    return content.replace(/=\r?\n/g, '')
      .replace(/=([0-9A-Fa-f]{2})/g, (m, h) => String.fromCharCode(parseInt(h, 16)));
  }
  return Buffer.from(content, 'binary').toString('utf8');
}

// 원문에서 text/plain 본문을 best-effort 추출(멀티파트/단일 모두). 실패 시 ''.
function extractPlainText(rawBuf, headerStr, bodyBuf) {
  try {
    const ct = (getHeader(headerStr, 'Content-Type') || '').toLowerCase();
    if (ct.startsWith('multipart/')) {
      const bm = ct.match(/boundary="?([^";]+)"?/);
      if (!bm) return '';
      const parts = bodyBuf.toString('binary').split('--' + bm[1]);
      for (const p of parts) {
        if (!/content-type:\s*text\/plain/i.test(p)) continue;
        let pidx = p.indexOf('\r\n\r\n');
        let off = 4;
        if (pidx < 0) { pidx = p.indexOf('\n\n'); off = 2; }
        if (pidx < 0) continue;
        const enc = (p.slice(0, pidx).match(/content-transfer-encoding:\s*([^\r\n;]+)/i) || [])[1];
        return decodeBody(p.slice(pidx + off), enc).trim().slice(0, 20000);
      }
      return '';
    }
    if (ct.startsWith('text/plain') || ct === '') {
      const enc = (headerStr.match(/content-transfer-encoding:\s*([^\r\n;]+)/i) || [])[1];
      return decodeBody(bodyBuf.toString('binary'), enc).trim().slice(0, 20000);
    }
    return '';
  } catch (e) { return ''; }
}

function toMysqlDate(ts) {
  try { return new Date(ts).toISOString().slice(0, 19).replace('T', ' '); }
  catch (e) { return null; }
}

// 파싱한 문의를 어드민 인입 API로 POST. 절대 throw 하지 않음(호출부에서도 try/catch).
async function ingestToAdmin(rawBuf, channelAddr, messageId, timestamp) {
  if (!INGEST_SECRET) { console.warn('INQUIRY_INGEST_SECRET unset — skip ingest'); return; }
  let sep = '\r\n\r\n';
  let idx = rawBuf.indexOf(sep);
  if (idx === -1) { sep = '\n\n'; idx = rawBuf.indexOf(sep); }
  const headerStr = idx === -1 ? rawBuf.toString('utf8') : rawBuf.slice(0, idx).toString('utf8');
  const bodyBuf = idx === -1 ? Buffer.alloc(0) : rawBuf.slice(idx + sep.length);
  const { name, email } = parseAddress(getHeader(headerStr, 'From'));
  const payload = {
    channel: channelCategory(channelAddr),
    from_email: email,
    from_name: decodeMimeWords(name) || null,
    subject: decodeMimeWords(getHeader(headerStr, 'Subject')) || null,
    rfc_message_id: getHeader(headerStr, 'Message-ID') || ('<ses-' + messageId + '@minnanocare.jp>'),
    body_text: extractPlainText(rawBuf, headerStr, bodyBuf),
    s3_key: KEY_PREFIX + messageId,
    received_at: toMysqlDate(timestamp),
  };
  const res = await fetch(INGEST_URL, {
    method: 'POST',
    headers: { 'content-type': 'application/json', 'x-ingest-secret': INGEST_SECRET },
    body: JSON.stringify(payload),
  });
  console.log('Ingest POST status=' + res.status + ' channel=' + payload.channel);
}

exports.handler = async (event) => {
  const ses0 = event.Records && event.Records[0] && event.Records[0].ses;
  if (!ses0) { console.error('Not an SES event'); return { status: 'skipped' }; }

  const messageId = ses0.mail.messageId;
  const recipients = (ses0.receipt.recipients || []).map((r) => r.toLowerCase());
  const channel = recipients.find((r) => ALLOWED_RECIPIENTS.includes(r)) || ALLOWED_RECIPIENTS[0];

  console.log(`Forwarding messageId=${messageId} channel=${channel} -> ${FORWARD_TO}`);

  const obj = await s3.send(new GetObjectCommand({ Bucket: BUCKET, Key: KEY_PREFIX + messageId }));
  const rawBuf = await streamToBuffer(obj.Body);

  const data = buildRawMessage(rawBuf, channel);

  await ses.send(new SendRawEmailCommand({
    Source: channel,            // envelope MAIL FROM (verified domain minnanocare.jp)
    Destinations: [FORWARD_TO],
    RawMessage: { Data: data },
  }));

  console.log('Forwarded OK');

  // best-effort: 어드민 문의관리로 인입(실패해도 포워딩 성공엔 영향 없음).
  try {
    await ingestToAdmin(rawBuf, channel, messageId, ses0.mail.timestamp);
  } catch (e) {
    console.error('Ingest failed (non-fatal):', e && e.message);
  }

  return { status: 'ok' };
};
