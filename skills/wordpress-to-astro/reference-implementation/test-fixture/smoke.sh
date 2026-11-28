#!/usr/bin/env bash
# End-to-end smoke test on a synthetic stock-WordPress site: crawl -> build_source -> astro build -> verify ->
# SEO inventory/check -> assets -> audits, then the site changes (mutate.py) and the refresh is tested:
# crawl --refresh -> source_diff (expected counts) -> hold/release -> rebuild -> verify against the new crawl.
# Needs python3, node and npm (Astro is installed into a temp project).
# Usage: bash test-fixture/smoke.sh        (from reference-implementation/)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d)"; PORT="${PORT:-8765}"; SERVER=
trap 'kill $SERVER 2>/dev/null || true; rm -rf "$WORK"' EXIT
cd "$WORK" && mkdir -p fixture proj/docs
cp "$HERE"/test-fixture/{gen,serve,mutate}.py fixture/
(cd fixture && python3 gen.py "$PORT")
(cd fixture && exec python3 serve.py "$PORT") &
SERVER=$!; sleep 1
cd proj
cp -r "$HERE/scripts" . && cp -r "$HERE/astro/." .
echo "{ \"origin\": \"http://localhost:$PORT\", \"crawl\": { \"delaySeconds\": 0.01 }, \"hostingLayers\": [] }" > wordpress-to-astro.config.json
echo '{ "name": "smoke", "private": true, "type": "module", "dependencies": { "astro": "^5" } }' > package.json
npm install --silent
export CRAWLER_USER="Smoke Test <smoke@example.com>"
python3 scripts/crawl.py
python3 scripts/build_source.py
python3 scripts/seo_inventory.py
python3 scripts/assets_inventory.py && python3 scripts/download_assets.py && python3 scripts/assets_report.py
npx astro build
python3 scripts/verify.py
python3 scripts/seo_check.py
python3 scripts/errors_audit.py && python3 scripts/a11y_audit.py

# --- the live site changes; refresh from source (policies/refreshing-from-source.md)
kill $SERVER; wait $SERVER 2>/dev/null || true
(cd ../fixture && python3 mutate.py "$PORT")
(cd ../fixture && exec python3 serve.py "$PORT") &
SERVER=$!; sleep 1
python3 scripts/crawl.py --refresh
python3 scripts/source_diff.py
python3 - <<'PY'
import json
r = json.load(open('docs/source-changes.json')); c = r['counts']
want = {'added': 1, 'removed': 1, 'changed': 4, 'volatileOnly': 1, 'unchanged': 1, 'notModified304': 1}
got = {k: c[k] for k in want}
assert got == want, f'source_diff counts {got}, expected {want}'
assert [g['region'] for g in r['sharedChanges']] == ['footer'], r['sharedChanges']
assert r['newAssets'] == ['/wp-content/uploads/2026/11/new.jpg'], r['newAssets']
assert next(x for x in r['changed'] if x['path'] == '/about/')['seoAfter']['title'] == 'About us - Example Blog'
print('source_diff report as expected')
PY
python3 scripts/source_diff.py hold /about/ /second-post/
grep -q 'All about us, updated' .crawl-cache/pages/*.html && { echo "hold did not restore /about/"; exit 1; }
python3 scripts/source_diff.py release --all
python3 scripts/source_diff.py apply
python3 scripts/build_source.py
python3 scripts/seo_inventory.py
python3 scripts/assets_inventory.py && python3 scripts/download_assets.py && python3 scripts/assets_report.py
rm -rf dist && npx astro build
python3 scripts/verify.py
python3 scripts/seo_check.py
test -f dist/second-post/index.html && test ! -e dist/category/news/index.html
grep -q 'All about us, updated' dist/about/index.html
echo "smoke test passed"
