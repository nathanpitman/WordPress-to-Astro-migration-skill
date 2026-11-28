# Refreshing a run from the live site

A migration takes days or weeks, and editors keep publishing on the WordPress site while it runs. Before cutover the Astro site has to match the live site **as it is at cutover**, not as it was on the day of the first crawl. This policy says how to bring an existing run up to date: **re-crawl, report what changed in plain English, let the user choose what to take, rebuild only what is affected, protect hand edits, and prove the result with the verifier.**

It is separate from `policies/updating-a-run.md`. That policy re-runs phases because the **skill** changed, from the same cache. This one re-runs phases because the **site** changed, from a new cache. Never do both in one rebuild: if both are due, update the skill first from the existing cache (so the verifier shows only what the skill changed), then refresh.

## 1. When

- The user asks ("the site has changed", "pick up the new posts", "re-check the site before we go live"), or passes `--refresh`.
- On resume (`policies/run-state.md`), if `crawledAt` is more than 14 days old, mention it in the resume summary and offer a refresh as an option. Resume stays the default; never refresh unasked.
- **Before cutover only.** After cutover the WordPress site is no longer the source of truth, and a re-crawl would read the new site or nothing. If `docs/decisions.md` records the cutover, or the domain now serves the Astro build, stop and say so.

## 2. What the first crawl records so this works

Phase 1 stores, for every HTML page in `.crawl-cache/crawl-index.json`:

- `hash.raw`: SHA-256 of the bytes as served
- `hash.content`: SHA-256 of the page in the verifier's comparison form (hosting layers reversed, volatile tokens masked, whitespace normalised; `policies/what-identical-means.md`), so a nonce or cache stamp that changes on every visit is not a change
- `hash.regions`: the same per region (head, header, main, footer, and the markup between them), so one footer edit reads as one change, not hundreds
- `etag`, `lastModified` (the validators the server sent) and `fetchedAt`

The diff never trusts stored content hashes on their own: it re-hashes both sides under the **current** config, because a mask added since the first crawl would otherwise show up as a change on every page. Older caches without hashes still work; they are hashed when they are compared.

## 3. Re-crawl

1. Read `policies/crawler-identity-and-scope.md` again; the same User-Agent, scope and robots.txt rules apply. Check free disk first: the previous crawl is kept as a snapshot, so a refresh needs room for two copies of the cache.
2. Run the crawler in refresh mode (reference: `python scripts/crawl.py --refresh`). It copies the current crawl to `.crawl-cache/snapshots/<crawledAt>/`, then fetches every page again: the homepage, the sitemaps and links as usual, **plus every URL the previous crawl requested**, so a deleted page is seen as deleted rather than simply not found. Where the previous response carried an `ETag` or `Last-Modified`, the request is conditional, and a `304 Not Modified` reuses the previous copy (faster, and lighter on the site).
3. Re-fetch what the crawler does not: the unlinked pages found in Phase 2 and the listing variants from Phase 8, using the same methods as those phases.
4. An interrupted refresh resumes with the same command; it does not take a second snapshot.

## 4. The change report

Run the diff (reference: `python scripts/source_diff.py`). It writes `docs/source-changes-YYYYMMDD-HHMM.md` (generated tables between markers), `docs/source-changes.json` (the same data, used by the commands below) and `.crawl-cache/changed-paths.txt` (the pages the verifier should check first). It reports:

- pages **added** (with template, how they were found, and whether the template is new), **removed** (and what the old address does now: 404, a redirect, blocked by robots.txt) and **changed** (which regions, with the first edit in each)
- **shared changes**: the same edit on three or more pages, reported once with a page count (a new footer link, a menu item, a stylesheet version)
- **SEO facts** that changed, before and after: title, description, robots, canonical, hreflang, Open Graph, Twitter, alternates, JSON-LD
- redirects added, removed or retargeted; robots.txt, sitemap and feed changes
- pages that differ **only** in per-request values (counted, not listed as changes) and pages unchanged (including how many answered 304)
- **sitemap dates against content**: pages whose content changed but whose sitemap `lastmod` did not, and pages whose `lastmod` moved with no content change. Both are recorded, not fixed (`phases/07-seo-inventory.md`, modified dates)
- pages still live but no longer linked or in any sitemap (found only because the previous crawl had them)
- new asset files referenced, and **which phases to re-run** if the changes are taken, with the reason for each

Write two or three plain-English sentences at the top of the report, above the generated block: what changed, what it means for the migration, and what will be redone. Explain any WordPress term as usual (`policies/plain-language.md`).

## 5. The gate

Stop and give a checkpoint in the usual template, headed `Refresh from source`, with the headline numbers, up to three notable changes (an SEO fact on an important page, a new template that needs manual work, a removed page with inbound links), the phases that will be re-run and what that costs, and the decision:

- **Apply all** (default, and the auto-mode choice): the migration must match the live site at cutover.
- **Apply some**: hold back individual pages or shared changes (`source_diff.py hold /path/ …` or `hold --group G1`). A held page is built exactly as it was at the previous crawl until it is released. Holds are per page: holding a page reverts all of its changes, not one region. The next refresh reports held pages again.
- **Don't apply now** (`source_diff.py decline`): everything is held, the build stays at the previous crawl, and the refreshed copy is kept for later.

Record the choice, and every hold with its reason, in `docs/decisions.md`. `docs/run-state.json` keeps a `sourceRefreshes` entry per refresh with its counts, report, holds and status (`reported`, `applying`, `applied`, `declined`).

## 6. Applying

1. Mark the affected phases stale (reference: `python scripts/source_diff.py apply`, which uses the report's suggested phases). Phases 1 and 2 are already refreshed; Stage 2 phases re-read the cache and are cheap; Phase 5 regenerates the page records and shared regions; 6, 8 and 9 only when the report says stylesheets, listings or assets changed.
2. Re-run them in stage order, re-reading each phase file as you start it, with the normal gates.
3. **Hand edits are protected as in an update** (`policies/updating-a-run.md`, section 5): a generated file that was edited by hand is kept, and the regenerated version is written beside it as `<name>.updated` for the user to merge. Generators only rewrite files whose content actually changed, so an unchanged page's record is left as it is.
4. **New pages** go through the normal pipeline. If a page uses a template the build has not seen, or cannot be split into regions, say so at the gate: it needs manual work, and it is listed as an open decision until it is done.
5. **Removed pages** are removed from the build, because the build mirrors the live site. If the old address now redirects, Phase 7 reproduces the redirect as usual. If it now returns 404, do not add a redirect on your own: add a Review entry to `docs/recommended-fixes.md` ("page deleted on the live site; consider a redirect if it had traffic or links") and record it. Never invent a destination.
6. **Running lists** stay append-only. In `docs/recommended-fixes.md`, an entry whose problem has gone from the live site is marked "no longer on the live site as of <date>", never deleted; new findings are added.
7. **Modified dates** still come from content (`phases/07-seo-inventory.md`). Sitemaps and feeds are copied verbatim from the refreshed crawl, so their `lastmod` values are WordPress's own. The report's date checks go into the SEO inventory as findings, not edits.

## 7. Verifying and finishing

1. Run the verifier on the changed pages first for quick feedback (reference: `python scripts/verify_batches.py --paths-from .crawl-cache/changed-paths.txt`). A shared change puts every page on that list.
2. Then run all of Stage 4 on the whole site, as for any build: the verifier against the **refreshed** cache under `docs/baseline.md`, the SEO check and the asset check. A refresh changes the reference pages, not the comparison contract. If a refreshed page shows a new per-request token, that is a contract question for a gate, not a mask to add quietly.
3. Finish with Stage 5. The new index gets a **Changes since previous index** section: the refresh dates, pages added, removed and changed, shared changes, SEO facts changed, holds still in place, locally edited files kept, and fixes-list entries added or marked gone. On success the refresh's status becomes `applied` (the reference `stamp.py complete` does this once no phase is stale).

## 8. With `--auto`

Apply all, hold nothing. Removed pages are removed and get their Review entry; new templates that cannot be built are recorded as open decisions and left out of the build, and the index lists them first. The refresh itself is a hard stop only in the usual cases (no disk, the crawler is blocked).

## 9. Never

- Never apply source changes without a change report and the user's go-ahead (given in advance with `--auto`).
- Never refresh after cutover.
- Never mix a skill update and a source refresh in one rebuild.
- Never delete the previous snapshot until the refresh is applied or declined and the user agrees; it is the only copy of what the build was made from. Deleting old snapshots afterwards is fine, with the user's yes.
- Never add masks or change the comparison contract to make refreshed pages pass.
