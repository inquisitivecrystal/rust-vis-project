# Data format

All data is in `data/` as JSON files encoded in UTF-8.

## Contents and sources

- **Roots:** the 100,000 most-downloaded crates on crates.io, by all-time downloads. Each one is shown at its default version (the version crates.io shows on the crate's page).
- **Nodes:** 179,601 crate versions in 109,613 crates. These are the roots, every version that any choice of features could pull into their trees (see [Trees](#trees)), and their dev-dependency targets.
- **crates.io data:** taken from the database dump of 2026-11-16 02:00 UTC.
- **GitHub data:** fetched between 2026-11-25 and 2026-11-28. Each entry's `fetched_at` gives the exact time. Only GitHub repositories have this extra data.

```
data/
  index.json                  list of all roots
  roots/<crate>.json          one file per root: the nodes in its tree
  nodes/<crate>.json          one file per crate: crate info and the versions used
  repos/<host>/<owner>.json   repository entries, grouped by owner
  repos.json                  all repository entries in one file (used by the scripts)
```

## Conventions

- **Node IDs** are `name@version`, for example `serde@1.0.229`. Crate names never contain `@`, so split on the **last** `@`. The node is in `nodes/<name>.json` under `versions["<version>"]`.
- **Repo keys** are `<host>:<path>`, all lowercase, for example `github:rust-random/rand`. The entry is in `repos/<host>/<owner>.json`, where `<owner>` is the part of `<path>` before the first `/`. It's stored under the full key.
- **Dates** are ISO 8601 strings with a timezone. Dates from crates.io have a local offset (for example `2026-10-21T17:05:43.950213-04:00`), while dates from GitHub are in UTC (`2026-11-16T20:25:41Z`). Both parse with `new Date(s)`.
- **`null`** means the value is unknown or doesn't exist. An optional field that's left out entirely means the same thing as noted for that field. A missing number never means 0.

## Trees

A root's tree is what Cargo would compile for that crate with its default features, on any platform. Features are resolved the way Cargo does it: starting from the root's default features, and adding every feature a parent turns on for a dependency (`features`, `default_features`). Every crate version in the tree uses the combined set of features turned on for it anywhere in the tree.

An edge is **active** in a root's tree when all of these hold:
- its `kind` is `normal` or `build` (not `dev`);
- it isn't `optional`, or its dependency name is listed for its parent node in the root file's `enabled` (the dependency name is `rename` if present, otherwise `name`);
- its `targets` isn't just `cfg(any())`. That condition is never true; crates use it to keep related crates' versions in step without actually depending on them.

The nodes reached from the root through active edges form the root's **closure**, listed in the root file. Every node in a closure has its edge list (`deps` is not `null`). All other platform conditions count as true, so the tree covers every platform. Use `targets` to filter by platform.

Inactive edges (dev-dependencies, and optional dependencies that aren't turned on) point to nodes that are in the node store but aren't part of this tree. These are **stubs**: show them as leaves, or hide them.

### Other feature selections

The root files describe the default build. To show the tree for a different choice of root features (for example tokio with `full`), resolve it in the viewer with [`js/resolve.js`](js/resolve.js):

```js
import { resolveTree } from "./js/resolve.js";
const loadCrate = name => fetch(`data/nodes/${name}.json`).then(r => r.json());
const tree = await resolveTree("tokio@1.54.1", loadCrate, { features: ["full"] });
// tree.closure, tree.enabled: same shapes as in a root file
// tree.features: {nodeId: [features on]};  tree.getNode(id): the node object
```

It takes `features` and `defaultFeatures` (like `cargo build --features ... --no-default-features`) and loads any crate files it needs. With the defaults, it returns exactly the root file's `closure` and `enabled`. Pass the same `Map` as the fourth argument on every call to reuse loaded files between calls.

This works for any feature selection because every version reachable through a non-dev edge, under any combination of features, is in the node store with `deps` and `features` filled in. Only versions reached solely through dev-dependencies have `deps: null` and `features: null`.

**Version resolution:** each edge's `to` is the highest version of the dependency that satisfies the edge's `req` under Cargo's semver rules. Yanked versions are skipped unless only yanked versions match. Pre-releases match only when the requirement names a pre-release. If nothing satisfies `req`, `to` is `null`; this is rare.

**Shared nodes:** the same node can appear under many parents, for example `syn@2.0.119`. Cycles are possible through `dev` edges. Expand each node in a drawn tree only once.

## `index.json`

```json
{
  "generated": "2026-11-28T07:17:57+00:00",
  "roots": [
    {"rank": 60, "name": "tokio", "root": "tokio@1.54.1", "downloads": 1197988520,
     "file": "roots/tokio.json", "num_closure": 2, "num_stubs": 29}
  ]
}
```

| Field | Meaning |
|---|---|
| `generated` | When the graph files were built. |
| `rank` | Position by all-time downloads (1 = most downloaded). Ordered by rank. |
| `name` | Crate name. |
| `root` | Node ID of the root. |
| `downloads` | All-time downloads of the crate, across all versions. |
| `file` | Path of the root file, relative to `data/`. |
| `num_closure` | Number of nodes in the tree, including the root. |
| `num_stubs` | Number of distinct targets of inactive edges from tree nodes that aren't in the tree themselves. |

## `roots/<crate>.json`

```json
{"root": "rand@0.10.4", "generated": "2026-11-30T22:28:06+00:00", "closure": ["rand@0.10.4", "chacha20@0.10.2", "getrandom@0.4.3", "rand_core@0.10.1", "cfg-if@1.0.5", "cpufeatures@0.3.1", "libc@0.2.191", "r-efi@6.0.0"], "enabled": {"rand@0.10.4": ["chacha20", "getrandom"], "chacha20@0.10.2": ["rand_core"], "getrandom@0.4.3": ["rand_core"]}}
```

| Field | Meaning |
|---|---|
| `root` | Node ID of the root. |
| `generated` | When the file was built. |
| `closure` | Node IDs in the tree in breadth-first order, starting with the root. To draw the tree, load the node files for the crates listed here. |
| `enabled` | For each tree node that has optional dependencies turned on in this tree, the names of those dependencies. Nodes with none turned on are left out. See [Trees](#trees). |

## `nodes/<crate>.json`

```json
{
  "name": "tokio",
  "crate": {"downloads": 1197988520, "created_at": "2016-07-01T16:39:07.497766-04:00",
            "num_versions": 201, "latest_version": "1.54.1",
            "last_release": "2026-10-21T17:05:43.950213-04:00"},
  "versions": {
    "1.54.1": { "version": "1.54.1", "...": "..." }
  }
}
```

### `crate`: shared by all versions

| Field | Meaning |
|---|---|
| `downloads` | All-time downloads, across all versions. |
| `created_at` | When the crate was first published. |
| `num_versions` | Number of versions ever published, including yanked ones. |
| `latest_version` | The crate's current default version on crates.io. Compare it with a node's `version` to spot outdated dependencies. |
| `last_release` | Publish date of the newest non-yanked version. This is a maintenance signal that exists for every crate, whatever its repo host. `null` if every version is yanked. |

### Version node

`versions` maps a version number to its node. It contains only the versions that appear somewhere in the dataset.

| Field | Meaning |
|---|---|
| `version` | Version number. |
| `description` | Description from that version's `Cargo.toml`. |
| `license` | License as published, usually an SPDX expression (`MIT OR Apache-2.0`). It may use the older slash form (`MIT/Apache-2.0`), or be `non-standard` (the crate ships its own license file). `null` if none. |
| `edition` | Rust edition (`2015`, `2018`, `2021`, `2024`), or `null` if not recorded. |
| `rust_version` | Minimum supported Rust version (MSRV), or `null` if not declared. |
| `released` | When this version was published. |
| `yanked` | `true` if this version has been yanked. |
| `version_downloads` | Downloads of this version. |
| `links` | See below. |
| `repo` | See below. |
| `features` | Feature definitions, as in the `[features]` table of `Cargo.toml`: feature name → list of entries (`other-feature`, `dep:name`, `name/feature`, `name?/feature`). `null` if `deps` is `null`. |
| `deps` | List of edges (see below), or `null` if this version is only reached through dev-dependencies. |

`links` contains URLs ready to use as link targets:

| Field | Meaning |
|---|---|
| `repository` | Repository URL exactly as published, which may point to a subfolder. `null` if none. Almost always `http(s)`, but a few old versions have values like `git@github.com:owner/repo` or `git://...`. Only make links from `http(s)` values, or use `repo.url`. |
| `homepage` | Homepage URL, or `null`. |
| `documentation` | Documentation URL. Falls back to `https://docs.rs/<name>/<version>`. |
| `crates_io` | `https://crates.io/crates/<name>/<version>`. |

`repo` is the cleaned-up repository, or `null` if there is no repository URL:

| Field | Meaning |
|---|---|
| `host` | `github`, `gitlab` (gitlab.com), `codeberg`, `bitbucket`, `sourcehut`, or the bare hostname for any other site (for example `gitlab.gnome.org`). |
| `key` | Repo key for looking up `repos/`, or `null` when the host isn't one of the five named above. |
| `url` | Repository root URL, for example `https://github.com/rust-random/rand`. |

### Edge (`deps[]`)

```json
{"to": "tokio-macros@2.6.0", "name": "tokio-macros", "req": "~2.6.0",
 "category": "optional", "kind": "normal", "optional": true, "enabled_by": ["macros"]}
```

| Field | Present | Meaning |
|---|---|---|
| `to` | always | Node ID of the resolved dependency, or `null` if no version satisfies `req`. |
| `name` | always | Crate name of the dependency. |
| `req` | always | Version requirement as declared, for example `^1.0`. |
| `category` | always | See [Edge categories](#edge-categories). |
| `kind` | always | `normal`, `build` or `dev`, as declared in `Cargo.toml`. |
| `optional` | always | `true` if the dependency is optional, meaning a feature has to turn it on. |
| `enabled_by` | if `optional` | Features of *this* crate that directly turn the dependency on. |
| `rename` | if renamed | Name the dependency goes by in `Cargo.toml` (`package = "..."` renames). |
| `default_features` | if `false` | The dependency's default features are turned off. |
| `features` | if any | Features turned on for the dependency. |
| `targets` | if platform-specific | Platform conditions, for example `cfg(unix)` or `cfg(target_os = "linux")`. When this field is absent, the dependency applies on all platforms. |

### Edge categories

`category` describes the dependency from the dependent crate's own point of view. It's useful for coloring and labels. Whether an edge is part of a particular root's tree is decided by the root file's `enabled` (see [Trees](#trees)).

| `category` | Meaning |
|---|---|
| `required` | Normal dependency, always compiled. |
| `default` | Optional dependency turned on by the dependent crate's default features. |
| `build` | Required dependency of the build script. |
| `optional` | Optional dependency not turned on by default features. |
| `dev` | Dev-dependency, used only for tests, examples and benchmarks. Never in a tree. |

Optional build dependencies are `default` or `optional` with `kind: "build"`. A `default` edge is usually active, but not when a parent turns off the dependent crate's default features. An `optional` edge is active when a parent turns on a feature that needs it.

## `repos/<host>/<owner>.json`

```json
{
  "github:rust-random/rand": {
    "host": "github",
    "url": "https://github.com/rust-random/rand",
    "crates": [
      "rand",
      "rand_pcg",
      "rand_chacha"
    ],
    "status": "ok",
    "canonical": "rust-random/rand",
    "archived": false,
    "fork": false,
    "disabled": false,
    "last_commit": "2026-11-15T13:51:51Z",
    "default_branch": "master",
    "last_push": "2026-11-15T13:53:31Z",
    "latest_release": {
      "tag": "0.10.4",
      "date": "2026-11-15T14:01:17Z"
    },
    "stars": 2121,
    "forks": 510,
    "open_issues": 16,
    "open_prs": 3,
    "license": "NOASSERTION",
    "language": "Rust",
    "created_at": "2015-02-03T05:59:32Z",
    "description": "A Rust library for random number generation.",
    "fetched_at": "2026-11-25T08:43:36Z"
  }
}
```

Every entry has `host`, `url` and `crates`. GitHub entries also have the fields fetched from GitHub. Entries for other hosts (gitlab, codeberg, bitbucket, sourcehut) have only the first three.

| Field | Meaning |
|---|---|
| `host` | Same as the node's `repo.host`. |
| `url` | Repository root URL. |
| `crates` | Crates in the dataset whose versions point to this repository. (The example above is shortened.) |
| `status` | `ok`, or `not_found` (the repository was deleted, made private, or the URL is wrong). Absent if the repository wasn't fetched. |
| `fetched_at` | When GitHub was queried. |
| `canonical` | `owner/name` as GitHub reports it now. When it differs from the key (ignoring case), the repository was renamed or moved. |
| `archived` | `true` if the repository is archived (read-only). |
| `fork` | `true` if the repository is a fork. |
| `disabled` | `true` if GitHub has disabled the repository. |
| `last_commit` | Date of the latest commit on the default branch. **This is the main maintenance signal.** `null` if the repository is empty. |
| `default_branch` | Name of the default branch, or `null` if the repository is empty. |
| `last_push` | Last push to any branch. Bots and other branches make this noisier than `last_commit`. |
| `latest_release` | `{tag, date}` of the latest GitHub release, or `null`. Many crates publish to crates.io without making GitHub releases, so prefer `crate.last_release`. |
| `stars` | Star count. |
| `forks` | Fork count. |
| `open_issues` | Open issues. |
| `open_prs` | Open pull requests. |
| `license` | License GitHub detected in the repository. This is often wrong for dual-licensed crates (`NOASSERTION`, or only one of the licenses), so prefer the node's `license`. `null` if none was detected. |
| `language` | Primary language, or `null`. |
| `created_at` | When the repository was created. |
| `description` | Repository description, or `null`. |

`repos.json` holds all of these entries in one object keyed by repo key.
