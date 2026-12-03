# OpenAI Vision / OCR Form Auto-Population Guide (Next.js Web)

> 🔵 **CANONICAL STANDARD.** This is the single source of truth for OCR / image-based
> form auto-population in **web** projects. When a feature lets the user upload a photo
> or screen capture and have a registration form filled in automatically, implement it
> EXACTLY as shown here. This guide builds on `ai_api_guide.md` — every rule there
> still applies. The full contract is spelled out just below.

## Overview

The flow has four stages, each with a Single Responsibility:

```
[1] User uploads image (file picker / camera / screen capture)
      ↓ (client converts to base64)
[2] Frontend POSTs the image to OWN backend route  /api/openai/vision
      ↓ (backend adds Authorization header, calls OpenAI)
[3] OpenAI gpt-4o returns structured JSON (the extracted fields)
      ↓ (frontend parses defensively + cross-validates)
[4] Form fields are populated; user reviews & confirms before saving
```

**Critical contract (from `ai_api_guide.md`):** the frontend must never call
`https://api.openai.com` directly (always through the project's own API Route), the
`openai` npm package is BANNED (webpack 404 in prod — use `fetch(...)` instead), missing
key degrades to HTTP 200 with `{ choices: [] }` rather than a 503, every AI response is
parsed via the two-stage `parseAIJson` helper (bare `JSON.parse` is banned), text content
blocks are capped at 30,000 chars, and the client uses a three-step error fallback. These
are implemented in §1–§2 below and re-verified in the Checklist at the end of this guide.

**Key resolution**: the factory resolves the OpenAI key via the priority chain
*project-specific key (`project_api_keys`) → catalog common key (`api_catalogs`)* and
injects the winner as `OPENAI_API_KEY`. The Next.js app only ever reads
`process.env.OPENAI_API_KEY`; it does NOT query the catalog itself.

---

## 1. Backend Vision route — `src/app/api/openai/vision/route.ts`

This is a thin proxy: it attaches the key and forwards the image payload to OpenAI.

```typescript
// src/app/api/openai/vision/route.ts
import { NextRequest, NextResponse } from "next/server";
import { logger } from "@/utils/logger";

export const dynamic = "force-dynamic"; // MANDATORY — never statically cached

const MAX_MESSAGE_LENGTH = 30000; // MANDATORY minimum (ai_api_guide.md)

export async function POST(request: NextRequest) {
  const apiKey = process.env.OPENAI_API_KEY;

  // Missing key → HTTP 200 with empty choices (NOT 503). logger.debug, never warn/error.
  if (!apiKey) {
    logger.debug("OPENAI_API_KEY not configured; Vision feature unavailable");
    return NextResponse.json({ choices: [] });
  }

  try {
    const body = await request.json();

    // Length guard (text content blocks only)
    for (const msg of body.messages ?? []) {
      if (Array.isArray(msg?.content)) {
        for (const block of msg.content) {
          if (block?.type === "text" && typeof block.text === "string" && block.text.length > MAX_MESSAGE_LENGTH) {
            return NextResponse.json(
              { error: `Message content too long (max ${MAX_MESSAGE_LENGTH} chars)` },
              { status: 400 },
            );
          }
        }
      }
    }

    const res = await fetch("https://api.openai.com/v1/chat/completions", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${apiKey}`,
      },
      body: JSON.stringify({
        model: body.model || "gpt-4o", // gpt-4o supports vision
        messages: body.messages,
        max_tokens: body.max_tokens ?? 4000,
        // Ask the model for strict JSON so the client can parse reliably
        response_format: { type: "json_object" },
      }),
    });

    if (!res.ok) {
      const error = await res.json().catch(() => ({ error: res.statusText }));
      return NextResponse.json(error, { status: res.status });
    }

    const data = await res.json();
    return NextResponse.json(data);
  } catch (error) {
    if (error instanceof Error) {
      logger.warn("OpenAI Vision API request failed", error);
    } else {
      logger.warn(`OpenAI Vision API request failed: ${String(error)}`);
    }
    return NextResponse.json({ error: "Internal server error" }, { status: 500 });
  }
}
```

**Notes:**
- `response_format: { type: "json_object" }` makes gpt-4o return valid JSON. When you use it,
  your prompt MUST contain the word "JSON" or OpenAI rejects the request.
- Image size: base64 inflates bytes ~33%. Resize/compress large captures client-side
  (e.g. max ~1600px longest edge) before encoding to stay well under the proxy cap and to
  cut token cost. The base64 lives in the `image_url` content block (which is not subject to
  the text length cap above).

---

## 2. Client helper — upload, encode, extract

```typescript
// src/services/visionExtractor.ts
import { logger } from "@/utils/logger";

// Whatever fields your registration form needs. Keep nullable — OCR is fuzzy.
export interface ExtractedFields {
  name?: string | null;
  birthDate?: string | null; // ISO yyyy-mm-dd when possible
  gender?: string | null;
  address?: string | null;
  phone?: string | null;
  [key: string]: string | null | undefined;
}

function fileToBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve((reader.result as string).split(",")[1]);
    reader.onerror = reject;
    reader.readAsDataURL(file);
  });
}

const EXTRACTION_PROMPT = `You are an OCR assistant for an elderly-resident registration form.
Extract the following fields from the image and return ONLY a JSON object (no prose):
{ "name": string|null, "birthDate": "YYYY-MM-DD"|null, "gender": string|null,
  "address": string|null, "phone": string|null }
If a field is not present in the image, set it to null. Do not invent values.`;

export async function extractFieldsFromImage(imageFile: File): Promise<ExtractedFields> {
  const base64 = await fileToBase64(imageFile);

  const response = await fetch("/api/openai/vision", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      messages: [
        {
          role: "user",
          content: [
            {
              type: "image_url",
              image_url: { url: `data:${imageFile.type};base64,${base64}` },
            },
            { type: "text", text: EXTRACTION_PROMPT },
          ],
        },
      ],
    }),
  });

  if (!response.ok) {
    const e = await response.json().catch(() => ({}));
    // Three-step fallback (ai_api_guide.md)
    throw new Error(e.error?.message || e.error || "API error");
  }

  const data = await response.json();

  // Missing-key path returns { choices: [] } with HTTP 200 — treat as "no data".
  const content: string | undefined = data?.choices?.[0]?.message?.content;
  if (!content) {
    logger.debug("Vision API returned no content (feature may be unconfigured)");
    return {};
  }

  return parseAIJson(content) as ExtractedFields;
}
```

### Defensive JSON parse (MANDATORY — bare `JSON.parse` is BANNED)

```typescript
// src/utils/parseAIJson.ts
export function fixJsonControlChars(str: string): string {
  let out = "";
  let inString = false;
  let escaped = false;
  for (let i = 0; i < str.length; i++) {
    const ch = str[i];
    if (escaped) { out += ch; escaped = false; continue; }
    if (ch === "\\" && inString) { out += ch; escaped = true; continue; }
    if (ch === '"') { inString = !inString; out += ch; continue; }
    if (inString) {
      if (ch === "\n") { out += "\\n"; continue; }
      if (ch === "\r") { out += "\\r"; continue; }
      if (ch === "\t") { out += "\\t"; continue; }
      const code = ch.charCodeAt(0);
      if (code < 0x20) { out += "\\u" + code.toString(16).padStart(4, "0"); continue; }
    }
    out += ch;
  }
  return out;
}

export function parseAIJson(rawContent: string): unknown {
  try {
    return JSON.parse(rawContent);
  } catch (firstErr) {
    try {
      return JSON.parse(fixJsonControlChars(rawContent));
    } catch (secondErr) {
      throw new Error("AI 응답을 해석할 수 없습니다. 다시 시도해주세요.");
    }
  }
}
```

---

## 3. Populate the form (with cross-validation)

> 🔴 **Never trust AI-computed values without cross-validation** (base_ticket_execution
> "AI/LLM Response Parsing Must Be Defensive"). OCR mis-reads digits, drops fields, and
> guesses dates. Always (a) fill only known-valid fields, (b) re-derive computed values
> locally, and (c) require the user to review before saving.

```typescript
// Inside the registration page/component
async function handleAutoFill(file: File) {
  setLoading(true);
  try {
    const fields = await extractFieldsFromImage(file);

    setForm((prev) => ({
      ...prev,
      name: fields.name ?? prev.name,
      gender: normalizeGender(fields.gender) ?? prev.gender,
      address: fields.address ?? prev.address,
      phone: fields.phone ?? prev.phone,
      // Derive age locally from birthDate — do NOT take an AI-computed "age".
      birthDate: fields.birthDate ?? prev.birthDate,
    }));

    // Differentiate the banner by what actually happened (recommendation #3)
    const filled = Object.values(fields).filter(Boolean).length;
    if (filled === 0) setNotice("이미지에서 정보를 추출하지 못했습니다. 직접 입력해주세요.");
    else setNotice(`${filled}개 항목을 자동 입력했습니다. 내용을 확인 후 저장해주세요.`);
  } catch (e) {
    setError(e instanceof Error ? e.message : "자동 입력에 실패했습니다.");
  } finally {
    setLoading(false);
  }
}

// Normalize fuzzy AI category output against a known valid list (defensive parsing rule #4)
function normalizeGender(raw?: string | null): string | null {
  if (!raw) return null;
  const v = raw.trim().toLowerCase();
  if (["남", "남자", "male", "m", "남성"].includes(v)) return "남성";
  if (["여", "여자", "female", "f", "여성"].includes(v)) return "여성";
  return null;
}
```

### "신규등록" entry flow (photo vs. direct input)

The new-registration button opens a choice: **사진/화면 캡처로 자동 등록** vs **직접 입력**.

- Photo path → show the upload control, run `handleAutoFill`, then show the editable form
  pre-filled. The form is the SAME component as the direct-input form (reuse, don't fork).
- Direct path → show the empty editable form immediately.

Both paths land on the same review-and-save form so OCR output is always user-confirmed.

---

## 4. data-testid requirements (MANDATORY)

Add stable `data-testid` to every element the test/E2E suite needs to drive:

| Element | `data-testid` |
|---------|---------------|
| "신규등록" button | `new-registration-btn` |
| "자동 등록" (photo) choice | `register-mode-photo` |
| "직접 입력" choice | `register-mode-manual` |
| Image upload input | `vision-image-upload` |
| Auto-fill trigger button | `vision-autofill-btn` |
| Each OCR-populated field | `field-name`, `field-birthDate`, `field-gender`, `field-address`, `field-phone` |

---

## 5. Tests (Jest, in `src/test/` — NEVER in source dirs)

Cover at minimum (see `unit_test_writing_guide.md` and `ai_api_guide.md`):

1. **API route**: missing `OPENAI_API_KEY` → HTTP 200 with `{ choices: [] }` (NOT 503).
   Use `/** @jest-environment node */` in the FIRST docblock (Bug #748/#793).
2. **API route**: text content block over 30,000 chars → 400; exactly 30,000 → forwarded.
3. **`parseAIJson`**: valid JSON → object; JSON with literal control chars → repair path
   works; unrecoverable → throws the user-facing Korean message.
4. **Frontend error parser**: handles both `e.error.message` (object) and `e.error` (string).
5. **`normalizeGender`** / field mapping: nulls are skipped (form keeps previous values),
   fuzzy inputs map to the valid list, unknown → null.
6. **Cross-validation**: age is derived locally from `birthDate`, not taken from AI output.

```typescript
/** @jest-environment node */
import { POST } from "@/app/api/openai/vision/route";

describe("POST /api/openai/vision", () => {
  it("returns 200 with empty choices when key is missing", async () => {
    delete process.env.OPENAI_API_KEY;
    const req = new Request("http://localhost/api/openai/vision", {
      method: "POST",
      body: JSON.stringify({ messages: [] }),
    });
    const res = await POST(req as never);
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ choices: [] });
  });
});
```

---

## Checklist before finishing

- [ ] Backend route reads `process.env.OPENAI_API_KEY`; missing → 200 `{ choices: [] }`.
- [ ] `export const dynamic = "force-dynamic"` present on the route.
- [ ] Frontend never calls OpenAI directly; no `openai` npm import anywhere.
- [ ] All AI-response parsing uses `parseAIJson` (two-stage), never bare `JSON.parse`.
- [ ] Form fields are pre-filled but user-editable; nothing saved without user confirm.
- [ ] AI-derived values cross-validated locally (age from birthDate, gender normalized).
- [ ] `data-testid` added to upload, trigger, mode choices, and every populated field.
- [ ] Jest tests in `src/test/` cover the route, JSON parse, and field mapping.
