# Browser feature map

A project can commit `.factory/feature-map.json` to connect changed source files to
small, repeatable browser scenarios. Start with a few important flows; this is not
an inventory of the whole application. Update the relevant entry in the same PR
when its route, permissions, expected behavior, or source paths change.

```json
{
  "schema_version": 1,
  "features": [{
    "id": "facility-search",
    "name": "Find a facility",
    "paths": ["src/app/facilities/", "src/components/facility/", "src/lib/apiFetch.ts"],
    "route": "/facilities",
    "role": "Existing E2E account with access to facilities",
    "steps": ["Open the search tab", "Search for Tokyo", "Clear the filters"],
    "expected": "Results or an explicit empty state appear; clearing restores the initial filters."
  }]
}
```

Paths are repository-relative **exact files** or **directory prefixes ending in
`/`**. They are not glob patterns. Next.js `[id]` and route groups are literal
path names. A shared file may select several features. IDs must be unique lowercase
letters/digits/underscores/hyphens, starting with a letter. Routes must be relative
to the tested dev origin. Maximums: 64 KiB, 40 features, 20 paths and 12 steps per
feature. Keep expectations observable and steps short; do not put credentials,
shell commands, production URLs, or real user data in the map.

## Selection and completion

- The factory reads the map from the **resolved target Git commit**, not the clone's
  current working tree. Both sides of renamed paths and deleted paths enter matching.
- Diff mode selects all features matching any changed production file. A map edit
  selects every current feature. Full mode selects every feature and still explores
  the rest of the application.
- In a mapped project, unmatched files remain in the prompt under `scope:unmapped`.
  A project **without** a map keeps exactly the baseline contract — no feature section
  in the prompt and no extra required check. `scope:unmapped` would only duplicate
  `interaction` there, and as a new required id on every unmapped project it could be
  omitted and pause auto-verification. The map does not replace baseline access,
  interaction, layout, console, or full-mode checks.
- Each selected `feature:<id>` must be present and `passed`. Missing permissions,
  obsolete routes, and unexecuted steps are `blocked`/`not_run`, never
  `not_applicable`. Fallback `scope:unmapped` may be `not_applicable` only with a
  concrete reason why there is no additional user flow to exercise.
- An **invalid** map makes verification impossible, so the browser is **not run**
  (no model call, no retry-budget strike). One Telegram alert per map content (blob)
  names the file and the parse error; verification waits until a commit fixes it.
  (Running anyway used to spend three model runs and then pause with a misleading
  "report parse failure" alert.)
- An **unreadable** map (git failure — never classified as invalid) still runs and
  only blocks completion, as before: it is transient, and a held manual full scan
  would have returned `started` and silently done nothing.
- Bug tickets from real runs follow the normal dedup/park process and never consume
  the incomplete-report retry budget.

The latest `ai_outputs/browser_test_reports/p{id}.json` contains the map path,
source commit, selected scenarios, unmatched files, required IDs and gate reasons.
A full scan's map source commit identifies the map only; `target_commit` stays null.
Neither the map nor a model's report independently proves the deployed container's
commit, actual browser clicks, or complete product coverage.

## Pilot: project 218

Project `care-dev2` uses `dasvador/minnanocare-jp`, branch `dev2`. Its initial map
covers password login, user-list filtering/modal cancellation, and facility search
without favorites/data mutations. Shared auth/shell paths select several flows.
Care-plan generation, billing, uploads, and remaining flows stay in fallback scope.
The pilot map belongs in that repository; there is no project-ID special case here.
