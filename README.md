# Rust Visualization Project
Authors: Aris and Frank

A visualization of Rust crate dependencies. Pick a crate and see its dependencies as a tree: the crate is the root, and each layer below it holds the dependencies of its parent. Each node shows its license and how actively it is maintained (crates.io releases, and the latest commit for GitHub repositories).

## Data

`data/` covers the 100,000 most-downloaded crates on crates.io, with GitHub metadata for their repositories. **[DATA_FORMAT.md](DATA_FORMAT.md)** documents every file and field. **[CHANGES.md](CHANGES.md)** lists format changes for code written against earlier versions.

To draw the tree for a crate:
1. Find it in `data/index.json`, or go straight to `data/roots/<crate>.json`.
2. Load `nodes/<name>.json` for each node ID in the root file's `closure`.
3. Build the tree by following each node's active `deps` edges. Those are non-dev edges that are either not optional, or listed for that node in the root file's `enabled` (see [Trees](DATA_FORMAT.md#trees)). The tree covers all platforms, and each edge's `targets` says which platforms it applies to.
4. For each node's `repo.key`, load `repos/<host>/<owner>.json` to get stars, last commit and archived status.

The root files describe each crate built with its default features. To show a tree with other features, `js/resolve.js` resolves any feature selection in the browser (see [Other feature selections](DATA_FORMAT.md#other-feature-selections)).

## Viewing and hosting

The viewer is `index.html`, a static page. It loads `data/` with relative paths, so it needs a web server rather than `file://`. Locally:

```
python3 -m http.server
```

then open <http://localhost:8000/>.

The site is published with GitHub Pages by `.github/workflows/pages.yml`, which runs on each push to `main` (except changes to Markdown files or `scripts/`) and can be started by hand from the Actions tab. `data/` is too large for git, so it lives in `data.zip` on the GitHub Release named by `DATA_RELEASE` in the workflow (currently `data-v2`). The workflow copies the page, `video.html` (the project video, from `media/`; nothing links to it yet), `js/` and `licenses/`, unzips the data next to them and deploys. Pages must be set to deploy from "GitHub Actions".

To publish new data, zip it without `data/repos.json` (the viewer doesn't load it):

```
zip -rqX -9 data.zip data -x 'data/repos.json' '*.DS_Store'
```

then attach it to a new release and update `DATA_RELEASE`, or replace the asset on the current release and re-run the workflow.

## Scripts

The scripts in `scripts/` produce `data/`. They use only the Python standard library. They need:
- the crates.io database dump loaded into a local Postgres database, reached through `psql`;
- for GitHub, a token from `gh auth login` or `GITHUB_TOKEN`.

Run them in this order:

### 1. `build_graphs.py`: crates.io → roots, nodes, index

```
python3 scripts/build_graphs.py --top 100000
```

Reads crates, versions and dependencies from Postgres. It resolves each dependency requirement to a version and works out edge categories from each crate's features. It writes `data/roots/`, `data/nodes/` and `data/index.json`, and adds every repository it sees to `data/repos.json`, keeping any GitHub data already there. `roots/` and `nodes/` are fully regenerated on each run. It takes about 2 minutes and about 5 GB of RAM for 100,000 roots.

| Option | Default | Meaning |
|---|---|---|
| `--top N` | 10 | Use the N most-downloaded crates as roots. |
| `--crates NAME ...` | none | Additional root crates, by name. |
| `--out DIR` | `data` | Output directory. |
| `--db NAME` | `$PGDATABASE` or `$USER` | Postgres database. |
| `--pretty` | off | Indent the JSON in roots, nodes and `index.json` (larger files). |

To check `js/resolve.js` against the data (Node 18+), run `node js/check_resolver.mjs`. It resolves every root with default features and compares the result with the root files. With `--root NAME --features a,b [--no-default-features]`, it prints that tree's crates instead, for comparing with `cargo tree -e normal,build --target all`.

### 2. `fetch_github.py`: GitHub → `repos.json`

```
python3 scripts/fetch_github.py -v --reserve 200 --max-points 2500
```

Fills in GitHub metadata for GitHub entries in `data/repos.json`, 25 repositories per GraphQL query. It sends only read-only queries. Progress is saved after every batch, so it can be stopped and rerun. Repositories fetched within `--max-age` days are skipped. About 55,000 repositories take about 2–3 hours.

Rate limits: GitHub allows 5,000 points per hour, and each query costs about 1 point.
- Before spending anything, the script measures the real cost of a query with a free `dryRun` request.
- Requests go one at a time.
- Each response's rate-limit headers are checked. GitHub can report more than one rate-limit window; the script tracks each and follows whichever has the fewest points left.
- Before letting `remaining` drop below `--reserve`, it waits for the reset.
- If GitHub signals a secondary limit, it backs off: `retry-after` if given, otherwise 60 s and up, doubling each time. It stops after repeated hits.
- When responses get slow or time out, it shrinks batches and adds delay, and recovers when they're fast again.

| Option | Default | Meaning |
|---|---|---|
| `-v`, `--verbose` | off | Log every rate-limit check, header and cost. |
| `--dry-run` | off | Report what would be fetched and its cost, then exit. Spends no points. |
| `--limit N` | all | Fetch at most N repositories. |
| `--force` | off | Refetch everything, however recent. |
| `--max-age DAYS` | 7 | Refetch entries older than this. Entries with `status: error` are always retried. |
| `--batch N` | 25 | Repositories per query (largest; max 100). |
| `--delay S` | 1.0 | Minimum seconds between requests. |
| `--reserve N` | 1000 | Never let remaining points drop below N. |
| `--max-points N` | 1500 | Most points a single run may spend. |
| `--max-cost N` | 2 | Abort if one query would cost more than N. |
| `--no-wait` | off | Exit instead of sleeping until the rate limit resets. |
| `--repos PATH` | `data/repos.json` | Repository file to update. |

### 3. `split_repos.py`: `repos.json` → `repos/`

```
python3 scripts/split_repos.py
```

Splits `data/repos.json` into `data/repos/<host>/<owner>.json`, the per-owner files the front end loads. The directory is fully regenerated.

| Option | Default | Meaning |
|---|---|---|
| `--repos PATH` | `data/repos.json` | Input file. |
| `--out DIR` | `data` | Output directory (writes `<DIR>/repos/`). |

### License categories: ScanCode → `licenses/`

```
python3 scripts/fetch_scancode_licenses.py [INDEX_JSON]
```

Downloads the [ScanCode LicenseDB](https://scancode-licensedb.aboutcode.org) index (or reads a local copy) and writes `licenses/scancode-categories.json`: lowercased SPDX identifier → ScanCode license key and category (Permissive, Copyleft, Non-Commercial, …). The viewer colors points by these categories. `js/licenses.js` splits each version's `license` expression into its licenses and looks each one up. Unlike `data/`, this file is checked in, since it's small and doesn't depend on the crates.io dump.

## Credits

License categories come from the [ScanCode LicenseDB](https://scancode-licensedb.aboutcode.org/), © nexB Inc. and others, licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). `licenses/scancode-categories.json` is an adapted subset: it maps lowercased SPDX identifiers to ScanCode license keys and categories and drops `LicenseRef-scancode-*` entries. The same attribution is stored in that file's `attribution` field and shown in the viewer's "Key & sources" popover. ScanCode is a trademark of nexB Inc. This project is not affiliated with or endorsed by nexB, and nothing in it is legal advice.
