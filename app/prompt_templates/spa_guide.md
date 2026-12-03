# SPA Guide (Vite + React)

Rules for the `web/` workspace of **SPA + API** projects (`dasvador/project-default-ts`).
React 18 + React Router 6 + TypeScript, built by Vite into `web/dist`, which the API server
(`api/`) serves from the same origin. The API side follows `ts_api_guide`.

## 1. Layout and pre-built files

```
web/index.html                 entry HTML — loads the CJK web font (runtime Google Fonts <link>)
web/src/main.tsx               BrowserRouter + globals.css
web/src/App.tsx                all routes (<Routes>)
web/src/pages/*.tsx            one component per screen, with a *.module.css next to it
web/src/components/*.tsx       shared UI pieces
web/src/lib/api.ts             api<T>(path, init) — PRE-BUILT: same-origin /api, JSON, ApiError
web/src/styles/globals.css     design tokens — the single source of font sizes, colours, spacing
web/src/test/*.test.tsx        Vitest + Testing Library
```

- Add a screen: `src/pages/XxxPage.tsx` + `XxxPage.module.css`, then a `<Route>` in `App.tsx`.
  The server sends `index.html` for every non-`/api` GET, so any client route works on reload.
- **All data goes through `api()` to `/api/...`.** No direct database access, no secrets, and no
  server logic in `web/` — everything here is shipped to the browser.

## 2. Data loading and forms

- Every screen that loads data shows a loading state, an error state, and an empty state.
- `api()` throws `ApiError` with `status`: on 401 send the user to the sign-in screen; show
  `error.message` (the server's `{ error }`) for 4xx.
- Forms: controlled inputs, disable the submit button while the request is pending (no double
  submit), show the server's validation message next to the form, keep the user's input on failure.
- Cancel or ignore responses for an unmounted component (an `ignore` flag in the `useEffect`
  cleanup) so a slow request cannot overwrite newer state.

## 3. Styling

- CSS Modules (`*.module.css`) per component; `globals.css` for tokens and resets only.
- **Font sizes, colours and spacing use the `:root` tokens** (`var(--text-body)`,
  `var(--color-primary)`, `var(--space-3)`). Never write a literal `font-size` in a module; add a
  new token with a role name to `:root` if none fits.
- The CJK font is loaded at runtime in `index.html`. Do not import fonts at build time (the build
  host has no outbound network) and do not replace the `--font-sans` stack with system-only fonts.
- Layouts must work from 360px wide upward.

## 4. Configuration

- Only non-secret values may come from `import.meta.env.VITE_*`. The API base is always the same
  origin (`/api`) — never hardcode a host or port.

## 5. Tests and build (must pass before you finish)

- The test runner is **Vitest** with jsdom and Testing Library (already configured in
  `vite.config.ts`) — do not add Jest or `jest.config.*`.
- Test screens with Testing Library; stub `fetch` with `vi.stubGlobal` and render inside a
  `MemoryRouter`. Give interactive elements a `data-testid`.
- Run at the repository root: `npm run build` (runs `tsc --noEmit` then `vite build` — a type
  error fails the deploy) and `npm test`.
