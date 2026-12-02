// Cargo-style feature resolution over the data in data/ (see DATA_FORMAT.md).
//
// Given a root node ID and a choice of root features, this computes the tree
// Cargo would compile (on any platform): which nodes are included, which
// optional dependencies are turned on for each node, and which features are on
// for each node. With the root's default features it reproduces the root
// file's `closure` and `enabled` exactly.
//
// Plain ES module, no dependencies. Works in browsers and in Node.

const CFG_NEVER = "cfg(any())";

function isLive(edge) {
  // cfg(any()) is never true; an edge listed only under it never applies.
  return Boolean(edge.to) &&
    !(edge.targets && edge.targets.every(t => t.replace(/\s/g, "") === CFG_NEVER));
}

function depName(edge) {
  return edge.rename ?? edge.name;
}

/**
 * Resolve features synchronously over the nodes already loaded.
 *
 * @param {string} rootId   node ID, e.g. "tokio@1.54.1"
 * @param {(id: string) => object|undefined} getNode
 *        returns a version node (with `deps` and `features`), or undefined
 *        if its crate file isn't loaded yet
 * @param {{features?: string[], defaultFeatures?: boolean}} [options]
 *        root features, like `cargo build --features a,b [--no-default-features]`
 * @returns {{closure: string[], enabled: Object<string,string[]>,
 *            features: Object<string,string[]>, missing: string[]}}
 *        `missing` lists node IDs that are needed but not loaded. If it is
 *        non-empty the result is incomplete: load those crates and call again.
 */
export function resolveFeatures(rootId, getNode, { features = [], defaultFeatures = true } = {}) {
  const included = new Set();
  const missing = new Set();
  const featsOn = new Map();     // id -> Set of features on
  const depsOn = new Map();      // id -> Set of optional dep names turned on
  const weakPending = new Map(); // `${id}\0${dep}` -> Set of features
  const work = [["crate", rootId, defaultFeatures, features]];

  const setOf = (map, key) => {
    let s = map.get(key);
    if (!s) map.set(key, (s = new Set()));
    return s;
  };
  const liveEdges = node => node.deps.filter(e => e.kind !== "dev" && isLive(e));
  const featureOnDep = (node, dep, feat) => {
    for (const e of liveEdges(node)) if (depName(e) === dep) work.push(["feat", e.to, feat]);
  };

  while (work.length) {
    const task = work.pop();
    const [kind, id] = task;
    const node = getNode(id);
    if (!node || node.deps === null) {
      // Not loaded (or, unexpectedly, not expanded): can't go further here.
      included.add(id);
      if (!node) missing.add(id);
      continue;
    }

    if (kind === "crate") {
      const [, , useDefault, feats] = task;
      if (!included.has(id)) {
        included.add(id);
        for (const e of liveEdges(node)) {
          if (!e.optional) work.push(["crate", e.to, e.default_features !== false, e.features ?? []]);
        }
      }
      if (useDefault) work.push(["feat", id, "default"]);
      for (const f of feats) work.push(["feat", id, f]);

    } else if (kind === "feat") {
      const f = task[2];
      const on = setOf(featsOn, id);
      if (on.has(f)) continue;
      on.add(f);
      const table = node.features ?? {};
      if (Object.hasOwn(table, f)) {
        for (const entry of table[f]) {
          if (entry.startsWith("dep:")) {
            work.push(["dep", id, entry.slice(4)]);
          } else if (entry.includes("/")) {
            let [dep, feat] = [entry.slice(0, entry.indexOf("/")), entry.slice(entry.indexOf("/") + 1)];
            if (dep.endsWith("?")) {
              // Weak: "dep?/feat" only applies if dep is turned on anyway.
              dep = dep.slice(0, -1);
              const active = (depsOn.get(id)?.has(dep)) ||
                liveEdges(node).some(e => depName(e) === dep && !e.optional);
              if (active) featureOnDep(node, dep, feat);
              else setOf(weakPending, `${id}\0${dep}`).add(feat);
            } else {
              work.push(["dep", id, dep]);
              featureOnDep(node, dep, feat);
            }
          } else {
            work.push(["feat", id, entry]);
          }
        }
      } else {
        // Implicit feature named after an optional dependency, unless the
        // crate refers to that dependency with "dep:" anywhere.
        const usesDepSyntax = Object.values(table).some(vals => vals.includes(`dep:${f}`));
        if (!usesDepSyntax && node.deps.some(e => e.kind !== "dev" && e.optional && depName(e) === f)) {
          work.push(["dep", id, f]);
        }
      }

    } else if (kind === "dep") {
      const dep = task[2];
      const on = setOf(depsOn, id);
      if (on.has(dep)) continue;
      on.add(dep);
      for (const e of liveEdges(node)) {
        if (e.optional && depName(e) === dep) {
          work.push(["crate", e.to, e.default_features !== false, e.features ?? []]);
        }
      }
      const key = `${id}\0${dep}`;
      for (const feat of weakPending.get(key) ?? []) featureOnDep(node, dep, feat);
      weakPending.delete(key);
    }
  }

  // Report enabled optional deps (only names that are optional deps) and
  // features, for included nodes, plus the closure in BFS order.
  const enabled = {};
  for (const [id, names] of depsOn) {
    const node = getNode(id);
    if (!node || !included.has(id)) continue;
    const optional = new Set(node.deps.filter(e => e.kind !== "dev" && e.optional).map(depName));
    const list = [...names].filter(n => optional.has(n)).sort();
    if (list.length) enabled[id] = list;
  }
  const featureLists = {};
  for (const [id, feats] of featsOn) {
    if (included.has(id) && feats.size) featureLists[id] = [...feats].sort();
  }
  const closure = [rootId];
  const seen = new Set(closure);
  for (let i = 0; i < closure.length; i++) {
    const node = getNode(closure[i]);
    if (!node || node.deps === null) continue;
    const on = new Set(enabled[closure[i]] ?? []);
    for (const e of node.deps) {
      if (isActive(e, on) && !seen.has(e.to)) {
        seen.add(e.to);
        closure.push(e.to);
      }
    }
  }
  return { closure, enabled, features: featureLists, missing: [...missing] };
}

/** True if `edge` is part of the tree, given the parent's enabled dep names. */
export function isActive(edge, enabledNames) {
  if (edge.kind === "dev" || !isLive(edge)) return false;
  return !edge.optional || enabledNames.has(depName(edge));
}

/**
 * Resolve features, loading crate files as needed.
 *
 * @param {string} rootId
 * @param {(crateName: string) => Promise<object>} loadCrate
 *        returns the parsed data/nodes/<crateName>.json; called once per crate
 * @param {{features?: string[], defaultFeatures?: boolean}} [options]
 * @param {Map<string, object>} [cache] crate name -> node file, reused across calls
 * @returns {Promise<{closure, enabled, features, getNode}>}
 */
export async function resolveTree(rootId, loadCrate, options = {}, cache = new Map()) {
  const crateOf = id => id.slice(0, id.lastIndexOf("@"));
  const versionOf = id => id.slice(id.lastIndexOf("@") + 1);
  const getNode = id => cache.get(crateOf(id))?.versions[versionOf(id)];
  let needed = [crateOf(rootId)];
  for (;;) {
    const fresh = [...new Set(needed)].filter(c => !cache.has(c));
    await Promise.all(fresh.map(async c => cache.set(c, await loadCrate(c))));
    const result = resolveFeatures(rootId, getNode, options);
    if (!result.missing.length) return { ...result, getNode };
    needed = result.missing.map(crateOf);
    if (needed.every(c => cache.has(c))) {
      throw new Error(`node(s) not found in loaded crate files: ${result.missing.slice(0, 5)}`);
    }
  }
}
