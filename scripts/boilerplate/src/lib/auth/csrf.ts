// Ticket #2165: CSRF protection for the password-auth POST routes.
//
// NextAuth's own endpoints are CSRF-protected by its double-submit token, but
// the bespoke /api/auth/password/* routes are not — so they enforce a
// same-origin check by comparing the request's Origin (or, as a fallback,
// Referer) against the application's own origin.
//
// Expected origin is derived from NEXTAUTH_URL (the canonical deploy origin)
// AND from the forwarded host headers, so the check also passes when the app
// is reached on its direct container origin (dev IP:port) where the Origin
// header legitimately differs from NEXTAUTH_URL.
//
// fail-closed: a request with NO Origin and NO Referer header is REJECTED.

export class CsrfError extends Error {
  constructor(message = 'CSRF check failed') {
    super(message);
    this.name = 'CsrfError';
  }
}

function safeOrigin(value: string | null): string | null {
  if (!value) return null;
  try {
    return new URL(value).origin;
  } catch {
    return null;
  }
}

function configuredOrigin(): string | null {
  return safeOrigin(
    process.env.NEXTAUTH_URL ||
      process.env.NEXT_PUBLIC_NEXTAUTH_URL ||
      process.env.NEXT_PUBLIC_BASE_URL ||
      null,
  );
}

function expectedOrigins(req: Request): string[] {
  const out = new Set<string>();
  const configured = configuredOrigin();
  if (configured) out.add(configured);

  // Derive the origin the request was actually served on from the forwarded
  // host headers (set by the reverse proxy) so same-origin requests on the
  // direct container origin still pass.
  const host = req.headers.get('x-forwarded-host') || req.headers.get('host');
  if (host) {
    const proto = (req.headers.get('x-forwarded-proto') || 'https').split(',')[0].trim();
    const derived = safeOrigin(`${proto}://${host}`);
    if (derived) out.add(derived);
  }
  return [...out];
}

/**
 * Throws {@link CsrfError} when the request does not originate from a trusted
 * same-origin context. Call this as the first statement of every password-auth
 * POST handler.
 */
export function assertSameOrigin(req: Request): void {
  const origin =
    safeOrigin(req.headers.get('origin')) ?? safeOrigin(req.headers.get('referer'));

  // fail-closed: no Origin and no Referer → reject.
  if (!origin) {
    throw new CsrfError('Missing Origin/Referer header');
  }

  const expected = expectedOrigins(req);
  // If we cannot determine any expected origin (no config, no host header),
  // reject rather than blindly trust — fail-closed.
  if (expected.length === 0) {
    throw new CsrfError('Unable to determine expected origin');
  }

  if (!expected.includes(origin)) {
    throw new CsrfError('Origin mismatch');
  }
}
