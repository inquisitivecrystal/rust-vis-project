# Data format changes

This file lists format changes relevant to code that reads `data/`. The full current format is in [DATA_FORMAT.md](DATA_FORMAT.md).

## 2026-11-30: feature definitions for custom feature selections

Fully compatible with the previous version. Everything below is an addition.

- **New node field `features`:** each version's feature definitions (the `[features]` table of its `Cargo.toml`). It's `null` exactly when `deps` is `null`.
- **More versions are expanded.** Every version that any choice of root features could pull into a tree now has `deps` and `features` filled in, so only versions reached solely through dev-dependencies still have `deps: null`. The node store also includes the extra versions that non-default features can reach.
- **New `js/resolve.js`:** resolves a tree for any choice of root features in the viewer. `resolveTree(rootId, loadCrate, {features, defaultFeatures})` returns `closure` and `enabled` in the same shapes as a root file, plus `features` (the features on for each node). See [Other feature selections](DATA_FORMAT.md#other-feature-selections).

Root files, `index.json`, edges and repo entries are unchanged in format.

## 2026-11-30: feature-resolved trees

The previous version had `index.json`, `roots/`, `nodes/` and `repos.json`. Root files had `root`, `generated` and `closure`.

### Summary

| Change | Compatible? |
|---|---|
| Root files have a new field, `enabled` | Yes (added field) |
| **The rule for which edges are in a tree is new** | **No: tree-building code must change** |
| New directory `repos/<host>/<owner>.json` | Yes (added; `repos.json` is unchanged) |

Nothing was removed or renamed. File paths, node IDs (`name@version`) and every field of `index.json`, node files, edges and repo entries keep their names, types and meanings. The data values were regenerated, so trees contain different nodes than before.

### Breaking: which edges are in a tree

**Old rule:** follow edges whose `category` is `required`, `default` or `build`.

**New rule:** follow an edge when all of these hold:
- `kind` is not `dev`;
- the edge isn't `optional`, or its dependency name (`rename`, otherwise `name`) is listed for the parent node in the root file's `enabled`;
- `targets` isn't made up entirely of `cfg(any())` (a condition that is never true).

Trees now match what Cargo actually compiles. A parent can turn on optional dependencies of a child (for example, reqwest turns on tokio's `mio`), and it can turn off a child's default dependencies. `category` still describes each edge from the dependent crate's own point of view, so it's fine for colors and labels, but it no longer decides tree membership.

**If a viewer keeps the old rule, it will:**
- miss dependencies that parents turn on;
- show default dependencies that a parent turned off, and edges that can never apply (`cfg(any())`);
- reach nodes that aren't in the root's `closure`. Their node files may not have been loaded, and their `deps` may be `null`. **Code that assumes `deps` is never `null` can crash.**

**Replacement for the old category check:**

```js
function isActive(edge, parentId, rootFile) {
  if (!edge.to || edge.kind === "dev") return false;
  if (edge.targets && edge.targets.every(t => t.replace(/\s/g, "") === "cfg(any())")) return false;
  if (!edge.optional) return true;
  const depName = edge.rename ?? edge.name;
  return (rootFile.enabled[parentId] ?? []).includes(depName);
}
```

Following active edges from `root` reaches exactly the nodes in `closure`, and every one of them has non-null `deps`. To show optional or dev dependencies as leaves, use the inactive edges. Their targets are always in the node store, but their `deps` may be `null`.

### Added: `enabled` in root files

`enabled` maps a node ID to the names of the optional dependencies turned on for that node in this tree. Nodes with none turned on are left out.

```json
{"root": "rand@0.10.4", "generated": "...", "closure": ["rand@0.10.4", "chacha20@0.10.2", "..."],
 "enabled": {"rand@0.10.4": ["chacha20", "getrandom"], "chacha20@0.10.2": ["rand_core"]}}
```

### Added: `repos/<host>/<owner>.json`

The same repository entries as `repos.json`, split into small files by owner, so a viewer loads only the repos it needs. For a node's `repo.key`, use the part before `:` as the folder and the part up to the first `/` as the filename: `github:rust-random/rand` is in `repos/github/rust-random.json` under `"github:rust-random/rand"`. `repos.json` is still there and unchanged in format.
