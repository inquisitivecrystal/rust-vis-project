// License expressions from crates.io, split into the license terms they name,
// each looked up in the ScanCode LicenseDB categories
// (licenses/scancode-categories.json, built by scripts/fetch_scancode_licenses.py).
//
// Plain ES module, no dependencies. Works in browsers and in Node.

// Labels for values that aren't ScanCode categories.
export const OWN_LICENSE = "Own license file";
export const UNRECOGNIZED = "Unrecognized";

/**
 * Split a license expression into its terms, in order, without duplicates.
 * Accepts SPDX expressions and the older slash form ("MIT/Apache-2.0", which
 * means OR). Operators are matched in any case; parentheses are ignored.
 *
 * @param {string|null} text  a version's `license` field
 * @returns {{id: string, exception: string|null}[]}  empty if there is no license
 */
export function licenseTerms(text) {
  if (!text) return [];
  const tokens = text
    .replace(/[()]/g, " ")
    .replace(/\s*\/\s*/g, " OR ")
    .split(/\s+/)
    .filter(Boolean);
  const terms = [];
  for (let i = 0; i < tokens.length; i++) {
    const word = tokens[i].toUpperCase();
    if (word === "AND" || word === "OR") continue;
    if (word === "WITH") {
      if (terms.length && tokens[i + 1]) terms.at(-1).exception = tokens[++i];
      continue;
    }
    terms.push({ id: tokens[i], exception: null });
  }
  const seen = new Set();
  return terms.filter(term => {
    const key = `${term.id}\0${term.exception}`.toLowerCase();
    return !seen.has(key) && seen.add(key);
  });
}

/** The operators joining the terms: "AND", "OR", "AND/OR", or null for one term. */
export function licenseJoiner(text) {
  if (!text) return null;
  const normalized = text.replace(/\s*\/\s*/g, " OR ");
  const and = /\sAND\s/i.test(normalized);
  const or = /\sOR\s/i.test(normalized);
  return and && or ? "AND/OR" : and ? "AND" : or ? "OR" : null;
}

/**
 * The ScanCode category of one SPDX identifier. An exception (WITH) doesn't
 * change the category: the base license's category is used.
 *
 * @param {string} id
 * @param {Object<string, {category: string}>} table  `licenses` from the lookup file
 * @returns {string}  a ScanCode category, OWN_LICENSE, or UNRECOGNIZED
 */
export function licenseCategory(id, table) {
  const key = id.toLowerCase();
  if (key === "non-standard") return OWN_LICENSE;
  const candidates = [key];
  if (key.endsWith("+")) candidates.push(key.slice(0, -1) + "-or-later", key.slice(0, -1));
  else if (!/-(only|or-later)$/.test(key)) candidates.push(key + "-only");
  for (const candidate of candidates) {
    if (table[candidate]) return table[candidate].category;
  }
  return UNRECOGNIZED;
}
