#!/usr/bin/env python3
"""Build dependency graph JSON files from the crates.io Postgres dump.

For each of the top-N crates by all-time downloads, starting from its default
version (as chosen by crates.io), walk dependencies and resolve every version
requirement to the highest non-yanked version that satisfies it (Cargo semver
rules). Each node ("name@version") is stored once, shared by all roots:

  <out>/nodes/<crate>.json    {name, crate: {...}, versions: {num: node}}; a
                              node's "deps"/"features" are null if it was not
                              expanded
  <out>/roots/<crate>.json    {root, generated, closure: [ids], enabled}
  <out>/index.json            list of available roots
  <out>/repos.json            repository entries keyed by "host:path"; existing
                              fetched data (e.g. from GitHub) is preserved

Trees: each root's features are resolved the way Cargo does it (default
features, plus every feature parents turn on for their dependencies, unified
per crate version). The resulting tree is the root's "closure"; the root file
also lists, per node, which optional dependencies are turned on ("enabled").
Every version reachable through any non-dev edge is also expanded and written
with its feature table ("features"), so a viewer can resolve any other choice
of root features itself. Dev-dependency targets are written as nodes with
deps/features null unless reachable otherwise.

Standard library only; talks to Postgres through `psql`.

Usage: python3 build_graphs.py [--top N] [--crates NAME ...] [--out DIR]
                               [--db NAME] [--pretty]
"""
import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from urllib.parse import urlsplit

# --------------------------------------------------------------------------
# Database access


def query(db, sql):
    """Run SQL whose single output column is JSON; return parsed rows."""
    out = subprocess.run(
        ["psql", "-d", db, "-X", "-At", "-v", "ON_ERROR_STOP=1", "-c", sql],
        capture_output=True, text=True,
    )
    if out.returncode != 0:
        sys.exit(f"psql failed: {out.stderr.strip()}\nquery: {sql[:300]}")
    return [json.loads(line) for line in out.stdout.splitlines() if line]


def int_array(ids):
    return "'{" + ",".join(str(int(i)) for i in ids) + "}'::int[]"


# --------------------------------------------------------------------------
# Cargo semver

VERSION_RE = re.compile(
    r"^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")


def parse_version(s):
    """Return a comparable key tuple: (major, minor, patch, pre) or None."""
    m = VERSION_RE.match(s.strip())
    if not m:
        return None
    pre = m.group(4)
    if pre is None:
        pre_key = (1,)  # releases sort above all pre-releases
    else:
        pre_key = (0, tuple((0, int(p), "") if p.isdigit() else (1, 0, p)
                            for p in pre.split(".")))
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), pre_key)


COMPARATOR_RE = re.compile(
    r"^(=|>=|<=|>|<|~|\^)?\s*v?"
    r"(\d+|\*|x|X)(?:\.(\d+|\*|x|X))?(?:\.(\d+|\*|x|X))?"
    r"(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")

LOWEST = (0, (0, ()))  # pre-release sorting below everything: "x.y.z-0"


def parse_req(req):
    """Parse a Cargo version requirement into a list of comparators.

    Each comparator is (bounds, exact_pre) where bounds is a list of
    (op, key) with op in {">=", "<", "=="} and exact_pre is (maj, min, pat)
    when the comparator itself names a pre-release (needed for Cargo's rule
    that pre-releases only match comparators naming the same x.y.z).
    Returns None if unparseable.
    """
    req = req.strip()
    if req in ("", "*"):
        return []
    comps = []
    for part in req.split(","):
        m = COMPARATOR_RE.match(part.strip())
        if not m:
            return None
        op = m.group(1) or "^"
        raw = [m.group(2), m.group(3), m.group(4)]
        nums = []
        for r in raw:
            if r is None or r in "*xX":
                break
            nums.append(int(r))
        pre = m.group(5)
        if raw[0] in ("*", "x", "X"):
            continue  # "*" matches everything
        if any(r in ("*", "x", "X") for r in raw if r):
            op = "=" if op == "^" else op  # 1.* behaves like =1
        major = nums[0]
        minor = nums[1] if len(nums) > 1 else None
        patch = nums[2] if len(nums) > 2 else None

        def v(a, b, c, pre_s=None):
            key = parse_version(f"{a}.{b}.{c}" + (f"-{pre_s}" if pre_s else ""))
            return key

        lo_pre = pre if (patch is not None) else None
        base = v(major, minor or 0, patch or 0, lo_pre)
        floor = (major, minor or 0, patch or 0, LOWEST[1])  # x.y.z-0
        bounds = []
        if op == "^":
            if major > 0 or minor is None:
                upper = (major + 1, 0, 0)
            elif minor > 0 or patch is None:
                upper = (0, minor + 1, 0)
            else:
                upper = (0, 0, patch + 1)
            bounds = [(">=", base), ("<", (*upper, LOWEST[1]))]
        elif op == "~":
            upper = (major + 1, 0, 0) if minor is None else (major, minor + 1, 0)
            bounds = [(">=", base), ("<", (*upper, LOWEST[1]))]
        elif op == "=":
            if patch is not None:
                bounds = [("==", base)]
            else:
                upper = (major + 1, 0, 0) if minor is None else (major, minor + 1, 0)
                bounds = [(">=", floor), ("<", (*upper, LOWEST[1]))]
        elif op == ">":
            if patch is not None:
                bounds = [(">", base)]
            else:
                nxt = (major + 1, 0, 0) if minor is None else (major, minor + 1, 0)
                bounds = [(">=", (*nxt, LOWEST[1]))]
        elif op == ">=":
            bounds = [(">=", base if patch is not None else floor)]
        elif op == "<":
            bounds = [("<", base if patch is not None else floor)]
        elif op == "<=":
            if patch is not None:
                bounds = [("<=", base)]
            else:
                nxt = (major + 1, 0, 0) if minor is None else (major, minor + 1, 0)
                bounds = [("<", (*nxt, LOWEST[1]))]
        exact_pre = (major, minor or 0, patch or 0) if (pre and patch is not None) else None
        comps.append((bounds, exact_pre))
    return comps


def req_matches(comps, key):
    for bounds, _ in comps:
        for op, b in bounds:
            if op == ">=" and not key >= b: return False
            if op == ">" and not key > b: return False
            if op == "<" and not key < b: return False
            if op == "<=" and not key <= b: return False
            if op == "==" and not key == b: return False
    if key[3] != (1,):  # pre-release: needs a comparator naming same x.y.z
        if not any(ep == key[:3] for _, ep in comps):
            return False
    return True


# --------------------------------------------------------------------------
# Repository URL normalisation

FORGES_TWO_SEGMENT = {"github.com": "github", "codeberg.org": "codeberg",
                      "bitbucket.org": "bitbucket", "sr.ht": "sourcehut",
                      "git.sr.ht": "sourcehut"}


def normalize_repo(url):
    """Return {"host", "key", "url"} for a repository URL, or None."""
    if not url or not re.match(r"^https?://", url, re.I):
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return None
    segs = [s for s in parts.path.split("/") if s]
    if segs:
        segs[-1] = re.sub(r"\.git$", "", segs[-1])
    if host in FORGES_TWO_SEGMENT and len(segs) >= 2:
        name = FORGES_TWO_SEGMENT[host]
        owner_repo = f"{segs[0]}/{segs[1]}"
        return {"host": name, "key": f"{name}:{owner_repo.lower()}",
                "url": f"https://{host}/{owner_repo}"}
    if host == "gitlab.com" and len(segs) >= 2:
        if "-" in segs:  # gitlab puts /-/tree/... after the project path
            segs = segs[:segs.index("-")]
        path = "/".join(segs)
        return {"host": "gitlab", "key": f"gitlab:{path.lower()}",
                "url": f"https://gitlab.com/{path}"}
    # Unknown host: keep a cleaned URL so it is still clickable, no key.
    path = "/" + "/".join(segs) if segs else ""
    return {"host": host, "key": None, "url": f"https://{host}{path}"}


# --------------------------------------------------------------------------
# Feature analysis: which optional deps are on by default, and what enables them


def analyze_features(features, optional_dep_names):
    """Return (default_on: set of dep names, enabled_by: dep -> sorted features).

    Follows the crate's own "default" feature transitively. Handles "dep:x",
    "x/feat" (enables x), "x?/feat" (does not enable x) and implicit features
    for optional deps (which "dep:x" anywhere suppresses).
    """
    dep_syntax = {s[4:] for vals in features.values() for s in vals
                  if s.startswith("dep:")}
    implicit = {d for d in optional_dep_names
                if d not in dep_syntax and d not in features}

    def direct_deps(entry):
        if entry.startswith("dep:"):
            return {entry[4:]}
        if "/" in entry:
            x = entry.split("/", 1)[0]
            return set() if x.endswith("?") else {x}
        if entry in implicit:
            return {entry}
        return set()

    enabled_by = {}
    for feat, entries in features.items():
        for e in entries:
            for d in direct_deps(e):
                enabled_by.setdefault(d, set()).add(feat)
    for d in implicit:
        enabled_by.setdefault(d, set()).add(d)

    default_on, seen, stack = set(), set(), ["default"]
    while stack:
        f = stack.pop()
        if f in seen:
            continue
        seen.add(f)
        for e in features.get(f, ()):
            default_on |= direct_deps(e)
            if not e.startswith("dep:") and "/" not in e and e in features:
                stack.append(e)
    return default_on & set(optional_dep_names), \
        {d: sorted(fs) for d, fs in enabled_by.items() if d in optional_dep_names}


# --------------------------------------------------------------------------
# Data loading with caches

KIND_NAMES = {0: "normal", 1: "build", 2: "dev"}
CHUNK = 5000  # ids per query (keeps psql command lines small)


class Store:
    def __init__(self, db):
        self.db = db
        self.crates = {}        # crate_id -> crate info + versions list
        self.version_info = {}  # version_id -> full version row
        self.version_deps = {}  # version_id -> dep rows
        self.resolved = {}      # (crate_id, req) -> version_id

    def load_crates(self, crate_ids):
        need = [c for c in set(crate_ids) if c not in self.crates]
        for i in range(0, len(need), CHUNK):
            self._load_crates(need[i:i + CHUNK])

    def _load_crates(self, need):
        for (cid, name, created, downloads, repo, homepage, docs,
             default_vid, num_versions) in query(self.db, f"""
            SELECT json_build_array(c.id, c.name, c.created_at, cd.downloads,
                   c.repository, c.homepage, c.documentation,
                   dv.version_id, dv.num_versions)
            FROM crates c
            JOIN crate_downloads cd ON cd.crate_id = c.id
            LEFT JOIN default_versions dv ON dv.crate_id = c.id
            WHERE c.id = ANY({int_array(need)})"""):
            self.crates[cid] = {
                "id": cid, "name": name, "created_at": created,
                "downloads": downloads, "repository": repo,
                "homepage": homepage, "documentation": docs,
                "default_version_id": default_vid,
                "num_versions": num_versions, "versions": [],
            }
        for cid, vid, num, yanked, created in query(self.db, f"""
            SELECT json_build_array(crate_id, id, num, yanked, created_at)
            FROM versions WHERE crate_id = ANY({int_array(need)})"""):
            key = parse_version(num)
            if key is not None:
                self.crates[cid]["versions"].append((key, vid, num, yanked, created))
        for cid in need:
            c = self.crates[cid]
            c["versions"].sort(reverse=True)
            live = [v for v in c["versions"] if not v[3]]
            c["last_release"] = max((v[4] for v in live), default=None)

    def load_versions(self, version_ids):
        need = [v for v in set(version_ids) if v not in self.version_info]
        for i in range(0, len(need), CHUNK):
            self._load_versions(need[i:i + CHUNK])

    def _load_versions(self, need):
        for row in query(self.db, f"""
            SELECT json_build_object(
              'id', id, 'crate_id', crate_id, 'num', num, 'yanked', yanked,
              'created_at', created_at, 'downloads', downloads,
              'license', license, 'description', description,
              'repository', repository, 'homepage', homepage,
              'documentation', documentation, 'edition', edition,
              'rust_version', rust_version, 'features', features)
            FROM versions WHERE id = ANY({int_array(need)})"""):
            self.version_info[row["id"]] = row
        for vid in need:
            self.version_deps[vid] = []
        for row in query(self.db, f"""
            SELECT json_build_object(
              'version_id', d.version_id, 'crate_id', d.crate_id,
              'name', c.name, 'rename', d.explicit_name, 'req', d.req,
              'kind', d.kind, 'optional', d.optional,
              'default_features', d.default_features,
              'features', d.features, 'target', d.target)
            FROM dependencies d JOIN crates c ON c.id = d.crate_id
            WHERE d.version_id = ANY({int_array(need)})
            ORDER BY d.id"""):
            self.version_deps[row["version_id"]].append(row)

    def resolve(self, crate_id, req):
        """Highest non-yanked version matching req; fall back to yanked."""
        k = (crate_id, req)
        if k not in self.resolved:
            self.resolved[k] = self._resolve(crate_id, req)
        return self.resolved[k]

    def _resolve(self, crate_id, req):
        comps = parse_req(req)
        if comps is None:
            return None
        versions = self.crates[crate_id]["versions"]
        for want_yanked in (False, True):
            for key, vid, num, yanked, _ in versions:
                if yanked == want_yanked and req_matches(comps, key):
                    return vid
        return None


# --------------------------------------------------------------------------
# Graph building


def node_id(store, vid):
    v = store.version_info[vid]
    return f"{store.crates[v['crate_id']]['name']}@{v['num']}"


def crate_meta(store, crate_id):
    """Crate-level fields shared by all versions (stored once per node file)."""
    c = store.crates[crate_id]
    default_v = next((x for x in c["versions"] if x[1] == c["default_version_id"]), None)
    return {
        "downloads": c["downloads"],
        "created_at": c["created_at"],
        "num_versions": c["num_versions"],
        "latest_version": default_v[2] if default_v else None,
        "last_release": c["last_release"],
    }


def build_node(store, vid, repos):
    """Version-level node. "deps" stays None until the node is expanded."""
    v = store.version_info[vid]
    c = store.crates[v["crate_id"]]
    repo_url = v["repository"] or c["repository"]
    repo = normalize_repo(repo_url)
    if repo and repo["key"]:
        entry = repos.setdefault(repo["key"], {"host": repo["host"], "url": repo["url"]})
        entry.setdefault("crates", [])
        if c["name"] not in entry["crates"]:
            entry["crates"].append(c["name"])
    return {
        "version": v["num"],
        "description": v["description"],
        "license": v["license"],
        "edition": v["edition"],
        "rust_version": v["rust_version"],
        "released": v["created_at"],
        "yanked": v["yanked"],
        "version_downloads": v["downloads"],
        "links": {
            "repository": repo_url,
            "homepage": v["homepage"] or c["homepage"],
            "documentation": v["documentation"] or c["documentation"]
                             or f"https://docs.rs/{c['name']}/{v['num']}",
            "crates_io": f"https://crates.io/crates/{c['name']}/{v['num']}",
        },
        "repo": repo,
        "features": None,  # feature table ([features] in Cargo.toml) once expanded
        "deps": None,
        "_targets": [],   # internal: [(target vid, category)], not written
        "_rows": [],      # internal: raw dep rows for feature resolution
        "_features": {},  # internal: this version's feature table
    }


def expand(store, vids, nodes, repos):
    """Compute edges for the given (not yet expanded) versions, in batches."""
    if not vids:
        return
    store.load_versions(vids)
    dep_rows = [d for vid in vids for d in store.version_deps[vid]]
    store.load_crates([d["crate_id"] for d in dep_rows])
    resolved = {id(d): store.resolve(d["crate_id"], d["req"]) for d in dep_rows}
    store.load_versions([t for t in resolved.values() if t])

    for vid in vids:
        info = store.version_info[vid]
        rows = store.version_deps[vid]
        opt_names = {d["rename"] or d["name"] for d in rows if d["optional"]}
        default_on, enabled_by = analyze_features(info["features"] or {}, opt_names)
        edges, merged, targets, raw = [], {}, [], []
        for d in rows:
            dep_name = d["rename"] or d["name"]
            kind = KIND_NAMES.get(d["kind"], str(d["kind"]))
            if kind == "dev":
                category = "dev"
            elif kind == "build" and not d["optional"]:
                category = "build"
            elif not d["optional"]:
                category = "required"
            elif dep_name in default_on:
                category = "default"
            else:
                category = "optional"
            target = resolved[id(d)]
            # cfg(any()) is never true; crates use it to pin versions of
            # related crates without depending on them. Never follow it.
            live_target = None if (d["target"] or "").replace(" ", "") == "cfg(any())" else target
            raw.append((dep_name, kind, d["optional"], d["default_features"],
                        tuple(d["features"] or ()), live_target))
            edge = {
                "to": node_id(store, target) if target else None,
                "name": d["name"],
                "req": d["req"],
                "category": category,
                "kind": kind,
                "optional": d["optional"],
            }
            if d["optional"]:
                edge["enabled_by"] = enabled_by.get(dep_name, [])
            if d["rename"]:
                edge["rename"] = d["rename"]
            if not d["default_features"]:
                edge["default_features"] = False
            if d["features"]:
                edge["features"] = d["features"]
            # Merge rows that differ only by platform target into one
            # edge with a "targets" list (absent = all platforms).
            merge_key = json.dumps(edge, sort_keys=True)
            if merge_key in merged:
                prev = merged[merge_key]
                if "targets" in prev:
                    if d["target"]:
                        prev["targets"].append(d["target"])
                    else:
                        del prev["targets"]
            else:
                if d["target"]:
                    edge["targets"] = [d["target"]]
                merged[merge_key] = edge
                edges.append(edge)
            if target is None:
                continue
            if target not in nodes:
                nodes[target] = build_node(store, target, repos)
            targets.append((target, category))
        nodes[vid]["deps"] = edges
        nodes[vid]["_targets"] = targets
        nodes[vid]["_rows"] = raw
        nodes[vid]["_features"] = info["features"] or {}
        nodes[vid]["features"] = dict(sorted((info["features"] or {}).items()))


def resolve_features(root_vid, nodes, feats_out=None, root_features=(), root_default=True):
    """Cargo-style feature resolution for one root.

    Starts from the root with its default features and unifies features per
    crate version across the tree: a parent's `features` / `default-features`
    on an edge, "dep:x", "x/feat", "x?/feat" and implicit optional-dep
    features. Dev-dependencies are not followed. Platform conditions are
    ignored (all targets count), except cfg(any()), which is never true.

    root_features / root_default select the root's features (like
    `cargo build --features ... [--no-default-features]`).
    If feats_out is a dict, it is filled with {vid: set of features on}.

    Returns (included vids, {vid: set of enabled optional dep names},
    vids reached that are not expanded yet).
    """
    included, missing = set(), set()
    feats_on, deps_on, weak_pending = {}, {}, {}
    work = [("crate", root_vid, root_default, tuple(root_features))]

    def rows(vid):
        return nodes[vid]["_rows"]

    def feat_on_dep(vid, x, y):
        for name, kind, _, _, _, t in rows(vid):
            if name == x and kind != "dev" and t:
                work.append(("feat", t, y))

    while work:
        task = work.pop()
        kind, vid = task[0], task[1]
        if nodes[vid]["deps"] is None:
            included.add(vid)
            missing.add(vid)
            continue
        if kind == "crate":
            _, _, default, fs = task
            if vid not in included:
                included.add(vid)
                for _, k, opt, dflt, dfs, t in rows(vid):
                    if not opt and k != "dev" and t:
                        work.append(("crate", t, dflt, dfs))
            if default:
                work.append(("feat", vid, "default"))
            for f in fs:
                work.append(("feat", vid, f))
        elif kind == "feat":
            f = task[2]
            on = feats_on.setdefault(vid, set())
            if f in on:
                continue
            on.add(f)
            table = nodes[vid]["_features"]
            if f in table:
                for e in table[f]:
                    if e.startswith("dep:"):
                        work.append(("dep", vid, e[4:]))
                    elif "/" in e:
                        x, y = e.split("/", 1)
                        if x.endswith("?"):
                            x = x[:-1]
                            active = x in deps_on.get(vid, ()) or any(
                                n == x and not o and k != "dev"
                                for n, k, o, _, _, _ in rows(vid))
                            if active:
                                feat_on_dep(vid, x, y)
                            else:
                                weak_pending.setdefault((vid, x), set()).add(y)
                        else:
                            work.append(("dep", vid, x))
                            feat_on_dep(vid, x, y)
                    else:
                        work.append(("feat", vid, e))
            else:
                # Implicit feature of an optional dependency (unless the
                # crate uses "dep:" syntax for it anywhere).
                dep_syntax = nodes[vid].setdefault("_dep_syntax", {
                    e[4:] for vals in table.values() for e in vals if e.startswith("dep:")})
                if f not in dep_syntax and any(n == f and o and k != "dev"
                                               for n, k, o, _, _, _ in rows(vid)):
                    work.append(("dep", vid, f))
        elif kind == "dep":
            x = task[2]
            on = deps_on.setdefault(vid, set())
            if x in on:
                continue
            on.add(x)
            for n, k, o, dflt, dfs, t in rows(vid):
                if n == x and o and k != "dev" and t:
                    work.append(("crate", t, dflt, dfs))
            for y in weak_pending.pop((vid, x), ()):
                feat_on_dep(vid, x, y)

    enabled = {}
    for vid, names in deps_on.items():
        opt = {n for n, k, o, _, _, _ in rows(vid) if o and k != "dev"}
        names = names & opt
        if names and vid in included:
            enabled[vid] = names
    if feats_out is not None:
        feats_out.update({v: f for v, f in feats_on.items() if v in included})
    return included, enabled, missing


def expand_reachable(store, root_vids, nodes, repos):
    """Expand every version reachable from a root through live non-dev edges.

    That is every version some choice of root features could pull in, so a
    viewer can resolve any feature selection from the written data. Returns
    the reachable set.
    """
    reach, frontier, rnd = set(root_vids), list(root_vids), 0
    while frontier:
        rnd += 1
        expand(store, [v for v in frontier if nodes[v]["deps"] is None], nodes, repos)
        nxt = []
        for v in frontier:
            for _, k, _, _, _, t in nodes[v]["_rows"]:
                if t and k != "dev" and t not in reach:
                    reach.add(t)
                    nxt.append(t)
        print(f"  reachable round {rnd}: {len(reach)} versions", file=sys.stderr)
        frontier = nxt
    return reach


def tree_order(root_vid, nodes, enabled):
    """Closure in BFS order over active edges (non-dev; optional if enabled)."""
    seen, order, frontier = {root_vid}, [root_vid], [root_vid]
    while frontier:
        nxt = []
        for vid in frontier:
            on = enabled.get(vid, ())
            for n, k, o, _, _, t in nodes[vid]["_rows"]:
                if t and k != "dev" and (not o or n in on) and t not in seen:
                    seen.add(t)
                    order.append(t)
                    nxt.append(t)
        frontier = nxt
    return order


def resolve_all(store, root_vids, nodes, repos):
    """Resolve every root, expanding newly reached versions in batches."""
    store.load_versions(root_vids)
    store.load_crates([store.version_info[v]["crate_id"] for v in root_vids])
    for v in root_vids:
        if v not in nodes:
            nodes[v] = build_node(store, v, repos)
    expand(store, [v for v in root_vids if nodes[v]["deps"] is None], nodes, repos)
    results, pending, rnd = {}, list(root_vids), 0
    while pending:
        rnd += 1
        need = set()
        for r in pending:
            included, enabled, missing = resolve_features(r, nodes)
            results[r] = (included, enabled)
            need |= missing
            if missing:
                results[r] = None
        print(f"  round {rnd}: resolved {len(pending)} roots, "
              f"{sum(1 for r in pending if results[r] is None)} incomplete, "
              f"expanding {len(need)} versions (store {len(nodes)} nodes)",
              file=sys.stderr)
        if not need:
            break
        expand(store, sorted(need), nodes, repos)
        pending = [r for r in pending if results[r] is None]
    return results


# --------------------------------------------------------------------------


def prune_repos(repos, used):
    """Keep only repos (and crate names) referenced by written nodes.

    used: {repo key: set of crate names}. Fetched fields are kept.
    """
    out = {}
    for key, entry in repos.items():
        if key in used:
            entry["crates"] = [c for c in entry.get("crates", []) if c in used[key]]
            out[key] = entry
    return out


def write_json(path, obj, pretty):
    with open(path, "w") as f:
        if pretty:
            json.dump(obj, f, indent=1)
        else:
            json.dump(obj, f, separators=(",", ":"))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--top", type=int, default=10,
                    help="include the N most-downloaded crates as roots")
    ap.add_argument("--crates", nargs="*", default=[], metavar="NAME",
                    help="additional root crates by name")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(__file__), "..", "data"))
    ap.add_argument("--db", default=os.environ.get("PGDATABASE", os.environ.get("USER")))
    ap.add_argument("--pretty", action="store_true", help="indent JSON (larger files)")
    args = ap.parse_args()

    out = os.path.abspath(args.out)
    # roots/ and nodes/ are fully regenerated each run.
    for sub in ("roots", "nodes"):
        d = os.path.join(out, sub)
        if os.path.isdir(d):
            for fn in os.listdir(d):
                if fn.endswith(".json"):
                    os.remove(os.path.join(d, fn))
        os.makedirs(d, exist_ok=True)
    repos_path = os.path.join(out, "repos.json")
    repos = {}
    if os.path.exists(repos_path):
        with open(repos_path) as f:
            repos = json.load(f)

    store = Store(args.db)
    extra = ",".join("'" + n.replace("'", "''") + "'" for n in args.crates) or "NULL"
    roots = query(args.db, f"""
        SELECT json_build_array(rank, id, name, downloads, version_id) FROM (
          SELECT row_number() OVER (ORDER BY cd.downloads DESC, c.name) AS rank,
                 c.id, c.name, cd.downloads, dv.version_id
          FROM crate_downloads cd JOIN crates c ON c.id = cd.crate_id
          JOIN default_versions dv ON dv.crate_id = c.id) r
        WHERE rank <= {args.top} OR name IN ({extra})
        ORDER BY rank""")
    missing = set(args.crates) - {r[2] for r in roots}
    if missing:
        sys.exit(f"unknown crate(s): {', '.join(sorted(missing))}")

    generated = datetime.now(timezone.utc).isoformat(timespec="seconds")
    nodes = {}   # vid -> node, shared across all roots
    print(f"resolving {len(roots)} roots...", file=sys.stderr)
    results = resolve_all(store, [r[4] for r in roots], nodes, repos)
    print("expanding everything any feature selection can reach...", file=sys.stderr)
    reach = expand_reachable(store, [r[4] for r in roots], nodes, repos)
    keep = reach | {t for v in reach for t, _ in nodes[v]["_targets"]}  # + dev targets
    index = []
    for rank, cid, name, downloads, vid in roots:
        included, enabled = results[vid]
        closure = tree_order(vid, nodes, enabled)
        assert set(closure) == included, f"closure mismatch for {name}"
        stubs = {t for v in closure for t, _ in nodes[v]["_targets"]} - included
        assert included <= keep and stubs <= keep
        root = node_id(store, vid)
        write_json(os.path.join(out, "roots", f"{name}.json"), {
            "root": root, "generated": generated,
            "closure": [node_id(store, v) for v in closure],
            "enabled": {node_id(store, v): sorted(enabled[v])
                        for v in closure if v in enabled},
        }, args.pretty)
        index.append({"rank": rank, "name": name, "root": root,
                      "downloads": downloads, "file": f"roots/{name}.json",
                      "num_closure": len(closure), "num_stubs": len(stubs)})
        if len(roots) <= 50:
            print(f"{rank:>6} {root:<34} {len(closure):>5} closure "
                  f"{len(stubs):>5} stubs", file=sys.stderr)

    # One node file per crate, holding every version any root references.
    by_crate = {}
    for vid, node in nodes.items():
        if vid not in keep:
            continue  # not reachable from any root
        by_crate.setdefault(store.version_info[vid]["crate_id"], []).append(node)
    for crate_id, versions in by_crate.items():
        name = store.crates[crate_id]["name"]
        write_json(os.path.join(out, "nodes", f"{name}.json"), {
            "name": name,
            "crate": crate_meta(store, crate_id),
            "versions": {n["version"]: {k: v for k, v in n.items()
                                        if not k.startswith("_")}
                         for n in versions},
        }, args.pretty)

    write_json(os.path.join(out, "index.json"),
               {"generated": generated, "roots": index}, args.pretty)
    used = {}
    for vid in keep:
        k = (nodes[vid]["repo"] or {}).get("key")
        if k:
            used.setdefault(k, set()).add(
                store.crates[store.version_info[vid]["crate_id"]]["name"])
    repos = prune_repos(repos, used)
    write_json(repos_path, dict(sorted(repos.items())), True)
    print(f"wrote {len(index)} roots, {len(keep)} nodes in {len(by_crate)} crate files",
          file=sys.stderr)


if __name__ == "__main__":
    main()
