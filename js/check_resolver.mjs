// Checks js/resolve.js against the data.
//
//   node js/check_resolver.mjs [DATA_DIR]
//       For every root, resolve with default features and compare with the
//       root file's `closure` (same nodes, same order) and `enabled`.
//
//   node js/check_resolver.mjs [DATA_DIR] --root tokio --features full [--no-default-features]
//       Print the crate names in that tree, one per line (for comparing with
//       `cargo tree -e normal,build --target all`).

import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { resolveTree } from "./resolve.js";

const args = process.argv.slice(2);
const dataDir = args[0] && !args[0].startsWith("--") ? args.shift() : "data";
const opt = name => {
  const i = args.indexOf(name);
  return i >= 0 ? args[i + 1] : undefined;
};

const cache = new Map();
const loadCrate = async name => JSON.parse(readFileSync(join(dataDir, "nodes", `${name}.json`), "utf8"));

if (opt("--root")) {
  const root = JSON.parse(readFileSync(join(dataDir, "roots", `${opt("--root")}.json`), "utf8"));
  const features = (opt("--features") ?? "").split(",").filter(Boolean);
  const result = await resolveTree(root.root, loadCrate,
    { features, defaultFeatures: !args.includes("--no-default-features") }, cache);
  for (const id of result.closure) console.log(id.slice(0, id.lastIndexOf("@")));
} else {
  const files = readdirSync(join(dataDir, "roots")).filter(f => f.endsWith(".json"));
  let bad = 0;
  for (const [i, f] of files.entries()) {
    const root = JSON.parse(readFileSync(join(dataDir, "roots", f), "utf8"));
    const r = await resolveTree(root.root, loadCrate, {}, cache);
    const sameClosure = JSON.stringify(r.closure) === JSON.stringify(root.closure);
    const sameEnabled = JSON.stringify(r.enabled, Object.keys(r.enabled).sort()) ===
                        JSON.stringify(root.enabled, Object.keys(root.enabled).sort());
    if (!sameClosure || !sameEnabled) {
      bad++;
      if (bad <= 5) console.error(`MISMATCH ${f}: closure ${sameClosure ? "ok" : "differs"}, enabled ${sameEnabled ? "ok" : "differs"}`);
    }
    if ((i + 1) % 20000 === 0) console.error(`  checked ${i + 1}/${files.length}`);
  }
  console.log(`${files.length} roots checked, ${bad} mismatches`);
  process.exitCode = bad ? 1 : 0;
}
