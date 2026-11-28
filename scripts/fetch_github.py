#!/usr/bin/env python3
"""Fetch GitHub repository metadata into data/repos.json.

Reads the repository entries written by build_graphs.py, selects GitHub repos
that have never been fetched or whose data is older than --max-age days, and
fills in activity and popularity fields using the GitHub GraphQL API, about
25 repos per query.

Rate limits (per GitHub's GraphQL docs) are handled conservatively:
  * a free dryRun query measures the real cost of a batch before any spending,
    and the run aborts if the cost exceeds --max-cost;
  * requests are strictly sequential with >= --delay seconds between them;
  * x-ratelimit-* headers (and rateLimit in the body) are read on every
    response; we never dip below --reserve remaining points (we sleep until
    the reset instead, or exit with --no-wait), and a run never spends more
    than --max-points;
  * secondary limits honor retry-after, else wait >= 60 s with exponential
    backoff, and abort after 5 consecutive hits; timeouts (502/504) halve the
    batch size and abort after 3 consecutive;
  * slow responses halve the batch size and double the request gap; once
    responses are fast again both recover gradually to --batch / --delay.
Progress is saved after every batch, so the script can be interrupted and rerun.

Only read-only GraphQL queries are sent. The token comes from $GITHUB_TOKEN or
`gh auth token` and is never printed.

Usage: python3 fetch_github.py [-v] [--dry-run] [--limit N] [--force] ...
"""
import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

API = "https://api.github.com/graphql"
USER_AGENT = "rust-dependency-vis-fetcher"

REPO_FIELDS = """
  nameWithOwner url isArchived isFork isDisabled
  stargazerCount forkCount createdAt pushedAt description
  primaryLanguage { name }
  licenseInfo { spdxId }
  issues(states: OPEN) { totalCount }
  pullRequests(states: OPEN) { totalCount }
  defaultBranchRef { name target { ... on Commit { committedDate } } }
  latestRelease { tagName publishedAt }
"""


class Abort(Exception):
    """Stop the run cleanly (progress already saved)."""


def now():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def get_token():
    tok = os.environ.get("GITHUB_TOKEN")
    if tok:
        return tok
    try:
        out = subprocess.run(["gh", "auth", "token"], capture_output=True,
                             text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        sys.exit("No GitHub token: set GITHUB_TOKEN or run `gh auth login`.")
    return out.stdout.strip()


def build_query(n, dry_run=False):
    """Query for n repos using variables $o0/$n0 ... (no string interpolation)."""
    params = ", ".join(f"$o{i}: String!, $n{i}: String!" for i in range(n))
    repos = "\n".join(f"r{i}: repository(owner: $o{i}, name: $n{i}) {{ {REPO_FIELDS} }}"
                      for i in range(n))
    rl = "rateLimit(dryRun: true)" if dry_run else "rateLimit"
    return (f"query({params}) {{\n{rl} {{ limit cost remaining used resetAt }}\n"
            f"{repos}\n}}")


def owner_name(entry):
    segs = [s for s in urlsplit(entry["url"]).path.split("/") if s]
    return segs[0], segs[1]


# --------------------------------------------------------------------------


class RateLimiter:
    """Tracks GitHub's primary rate limit and decides when we may send."""

    def __init__(self, args):
        self.reserve = args.reserve
        self.max_points = args.max_points
        self.max_cost = args.max_cost
        self.delay = args.delay
        self.no_wait = args.no_wait
        self.verbose = args.verbose
        self.limit = self.remaining = self.used = None
        self.reset = None           # datetime
        self.windows = {}           # reset epoch -> (limit, remaining, used, reset)
        self.spent = 0              # points this run (sum of reported costs)
        self.est_cost = 1
        self.last_request = 0.0

    def vlog(self, msg):
        if self.verbose:
            log(f"    [rate] {msg}")

    def update(self, headers, body_rl=None):
        h = {k.lower(): v for k, v in (headers or {}).items()}
        if "x-ratelimit-remaining" in h:
            limit = int(h["x-ratelimit-limit"])
            remaining = int(h["x-ratelimit-remaining"])
            used = int(h.get("x-ratelimit-used", 0))
            reset = datetime.fromtimestamp(int(h["x-ratelimit-reset"]), timezone.utc)
            src = "headers"
        elif body_rl:
            limit, remaining = body_rl["limit"], body_rl["remaining"]
            used = body_rl.get("used")
            reset = parse_time(body_rl["resetAt"])
            src = "body (no headers)"
        else:
            self.vlog("response carried no rate-limit info")
            return
        mins = (reset - now()).total_seconds() / 60
        self.vlog(f"from {src}: limit={limit} used={used} remaining={remaining} "
                  f"reset={iso(reset)} (in {mins:.1f} min)")
        if body_rl and src == "headers":
            self.vlog(f"body rateLimit: cost={body_rl.get('cost')} "
                      f"remaining={body_rl.get('remaining')} used={body_rl.get('used')}")

        # Observed: GitHub's responses alternate between two windows (different
        # reset times and used counts) for the same token. Track each window by
        # its reset time and act on the most restrictive one still active.
        key = int(reset.timestamp())
        prev = self.windows.get(key)
        self.windows[key] = (limit, min(remaining, prev[1]) if prev else remaining,
                             max(used or 0, prev[2]) if prev else used, reset)
        t = now()
        self.windows = {k: w for k, w in self.windows.items() if w[3] > t}
        self.limit, self.remaining, self.used, self.reset = min(
            self.windows.values(), key=lambda w: w[1])
        if len(self.windows) > 1:
            self.vlog("windows seen: " + "; ".join(
                f"reset {iso(w[3])}: remaining {w[1]}" for w in
                sorted(self.windows.values(), key=lambda w: w[3]))
                + f" -> using most restrictive: remaining={self.remaining}")

    def record_cost(self, cost):
        self.spent += cost
        self.est_cost = max(self.est_cost, cost)
        self.vlog(f"batch cost={cost}; spent this run={self.spent}/{self.max_points}; "
                  f"cost estimate now {self.est_cost}")

    def sleep_until_reset(self, why):
        wake = (self.reset or now() + timedelta(minutes=1)) + timedelta(seconds=5)
        secs = max(0.0, (wake - now()).total_seconds())
        if self.no_wait:
            raise Abort(f"{why}; --no-wait set, exiting (reset at {iso(wake)})")
        log(f"  {why}: sleeping {secs/60:.1f} min until {iso(wake)}")
        time.sleep(secs)
        self.windows = {k: w for k, w in self.windows.items() if w[3] > now()}
        self.remaining = self.limit  # assume the window reset; next response confirms

    def before_request(self):
        """Block until a request is allowed, or raise Abort."""
        cost = self.est_cost
        if self.spent + cost > self.max_points:
            raise Abort(f"run budget reached: spent {self.spent} + next {cost} "
                        f"> --max-points {self.max_points}")
        if self.remaining is not None:
            after = self.remaining - cost
            ok = after >= self.reserve
            self.vlog(f"check: remaining {self.remaining} - est cost {cost} = {after} "
                      f"{'>=' if ok else '<'} reserve {self.reserve} -> "
                      f"{'send' if ok else 'wait'}; run spent {self.spent}"
                      f" + {cost} <= {self.max_points}")
            if not ok:
                self.sleep_until_reset(f"remaining {self.remaining} would drop below "
                                       f"reserve {self.reserve}")
        gap = time.monotonic() - self.last_request
        if gap < self.delay:
            self.vlog(f"spacing: {gap:.2f}s since last request, sleeping "
                      f"{self.delay - gap:.2f}s (min gap {self.delay}s)")
            time.sleep(self.delay - gap)
        self.last_request = time.monotonic()


# --------------------------------------------------------------------------


def post(token, query, variables, timeout=30):
    """Return (kind, status, headers, body). kind: ok|timeout|http."""
    req = urllib.request.Request(
        API, data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={"Authorization": f"bearer {token}", "User-Agent": USER_AGENT,
                 "Content-Type": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return "ok", r.status, dict(r.headers), json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read() or b"{}")
        except ValueError:
            body = {}
        kind = "timeout" if e.code in (502, 504) else "http"
        return kind, e.code, dict(e.headers or {}), body
    except (socket.timeout, TimeoutError, urllib.error.URLError) as e:
        return "timeout", None, {}, {"message": str(e)}


def classify(status, headers, body):
    """Detect primary/secondary rate limiting in a response."""
    h = {k.lower(): v for k, v in (headers or {}).items()}
    errors = body.get("errors") or []
    text = (body.get("message") or "") + " ".join(e.get("message", "") for e in errors)
    if any(e.get("type") == "RATE_LIMITED" for e in errors) or \
            (status in (200, 403, 429) and h.get("x-ratelimit-remaining") == "0"):
        return "primary"
    if status in (403, 429) or "secondary rate limit" in text.lower():
        return "secondary"
    return None


def to_entry(repo):
    commit = ((repo.get("defaultBranchRef") or {}).get("target") or {})
    rel = repo.get("latestRelease")
    return {
        "status": "ok",
        "canonical": repo["nameWithOwner"],
        "archived": repo["isArchived"],
        "fork": repo["isFork"],
        "disabled": repo["isDisabled"],
        "last_commit": commit.get("committedDate"),
        "default_branch": (repo.get("defaultBranchRef") or {}).get("name"),
        "last_push": repo["pushedAt"],
        "latest_release": {"tag": rel["tagName"], "date": rel["publishedAt"]} if rel else None,
        "stars": repo["stargazerCount"],
        "forks": repo["forkCount"],
        "open_issues": repo["issues"]["totalCount"],
        "open_prs": repo["pullRequests"]["totalCount"],
        "license": (repo.get("licenseInfo") or {}).get("spdxId"),
        "language": (repo.get("primaryLanguage") or {}).get("name"),
        "created_at": repo["createdAt"],
        "description": repo["description"],
    }


FETCHED_FIELDS = ("status", "error", "canonical", "archived", "fork", "disabled",
                  "last_commit", "default_branch", "last_push", "latest_release",
                  "stars", "forks", "open_issues", "open_prs", "license",
                  "language", "created_at", "description")


def store(entry, result, fetched_at):
    for k in FETCHED_FIELDS:
        entry.pop(k, None)
    entry.update(result)
    entry["fetched_at"] = fetched_at


def save(path, repos):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(dict(sorted(repos.items())), f, indent=1)
    os.replace(tmp, path)


# --------------------------------------------------------------------------


class Pacer:
    """Adapts batch size and request gap to GitHub's response times.

    Shrinks fast (halve batch, double gap) when the last 3 responses average
    over SLOW seconds, or on a timeout; recovers gradually (batch x1.5, gap
    halved, never past the configured --batch / --delay) after the last 10
    responses average under FAST seconds.
    """
    SLOW, FAST = 5.0, 3.0
    SLOW_N, FAST_N = 3, 10
    MAX_DELAY = 8.0

    def __init__(self, max_batch, rl):
        self.max_batch = self.batch_size = max_batch
        self.base_delay = rl.delay
        self.rl = rl
        self.times = []

    def _set(self, batch_size, delay, why):
        old = (self.batch_size, self.rl.delay)
        self.batch_size, self.rl.delay = batch_size, delay
        self.times = []
        if (batch_size, delay) != old:
            log(f"  {why}: batch {old[0]} -> {batch_size}, delay {old[1]:g}s -> {delay:g}s")

    def slow_down(self, why):
        self._set(max(1, self.batch_size // 2),
                  min(self.MAX_DELAY, self.rl.delay * 2), why)

    def observe(self, elapsed):
        self.times = (self.times + [elapsed])[-self.FAST_N:]
        recent = self.times[-self.SLOW_N:]
        if len(recent) == self.SLOW_N and sum(recent) / self.SLOW_N > self.SLOW:
            self.slow_down(f"slow responses (avg {sum(recent)/self.SLOW_N:.1f}s)")
        elif (len(self.times) == self.FAST_N
              and sum(self.times) / self.FAST_N < self.FAST
              and (self.batch_size < self.max_batch or self.rl.delay > self.base_delay)):
            avg = sum(self.times) / self.FAST_N
            self._set(min(self.max_batch, -(-self.batch_size * 3 // 2)),
                      max(self.base_delay, self.rl.delay / 2),
                      f"fast responses (avg {avg:.1f}s), recovering")


def run(args, repos, selected, token, rl):
    queue = list(selected)
    pacer = Pacer(args.batch, rl)
    timeouts = secondary = primary = 0
    n_batches = 0

    while queue:
        batch = queue[:pacer.batch_size]
        rl.before_request()
        variables = {}
        for i, key in enumerate(batch):
            variables[f"o{i}"], variables[f"n{i}"] = owner_name(repos[key])
        t0 = time.monotonic()
        kind, status, headers, body = post(token, build_query(len(batch)), variables)
        elapsed = time.monotonic() - t0
        rl.vlog(f"response: kind={kind} http={status} elapsed={elapsed:.2f}s "
                f"batch_size={len(batch)}")
        body_rl = (body.get("data") or {}).get("rateLimit") if isinstance(body, dict) else None
        rl.update(headers, body_rl)

        limited = classify(status, headers, body) if kind != "timeout" else None
        if limited == "primary":
            primary += 1
            if primary > 2:
                raise Abort("primary rate limit hit repeatedly; stopping")
            rl.sleep_until_reset("primary rate limit hit")
            continue
        if limited == "secondary":
            secondary += 1
            if secondary >= 5:
                raise Abort("secondary rate limit hit 5 times in a row; stopping")
            h = {k.lower(): v for k, v in headers.items()}
            if "retry-after" in h:
                wait, why = int(h["retry-after"]), "retry-after header"
            elif rl.remaining == 0:
                wait, why = max(60, (rl.reset - now()).total_seconds() + 5), "remaining=0"
            else:
                wait, why = 60 * 2 ** (secondary - 1), "exponential backoff"
            log(f"  secondary rate limit ({secondary}/5): waiting {wait:.0f}s ({why})")
            time.sleep(wait)
            continue
        if kind == "timeout":
            timeouts += 1
            if timeouts >= 3:
                raise Abort("3 consecutive timeouts; stopping")
            pacer.slow_down(f"timeout/{status}")
            wait = 10 * 2 ** (timeouts - 1)
            log(f"  waiting {wait}s after timeout")
            time.sleep(wait)
            continue
        if kind == "http" or "data" not in body:
            raise Abort(f"HTTP {status}: {json.dumps(body)[:300]}")

        timeouts = secondary = primary = 0
        if body_rl and body_rl.get("cost") is not None:
            rl.record_cost(body_rl["cost"])

        # Per-repo results
        errors_by_alias = {}
        for e in body.get("errors") or []:
            if e.get("path"):
                errors_by_alias[e["path"][0]] = e
        fetched_at = iso(now())
        counts = {"ok": 0, "not_found": 0, "error": 0}
        for i, key in enumerate(batch):
            repo = body["data"].get(f"r{i}")
            if repo:
                result = to_entry(repo)
            else:
                err = errors_by_alias.get(f"r{i}", {})
                if err.get("type") == "NOT_FOUND":
                    result = {"status": "not_found"}
                else:
                    result = {"status": "error",
                              "error": err.get("message", "no data returned")}
            store(repos[key], result, fetched_at)
            counts[result["status"]] += 1
        save(args.repos, repos)
        queue = queue[len(batch):]
        n_batches += 1
        log(f"batch {n_batches}: {len(batch)} repos -> {counts['ok']} ok, "
            f"{counts['not_found']} not_found, {counts['error']} error; "
            f"remaining={rl.remaining} spent={rl.spent}; {len(queue)} left")

        # Back off when GitHub is working hard on our queries (CPU-time
        # limit, 10 s timeout); recover once responses are fast again.
        pacer.observe(elapsed)


def summarize(repos, keys):
    by_status = {}
    for k in keys:
        s = repos[k].get("status", "unfetched")
        by_status[s] = by_status.get(s, 0) + 1
    log(f"\nsummary for {len(keys)} GitHub repos: {by_status}")
    buckets = {"<3 months": 0, "3-12 months": 0, "1-2 years": 0,
               ">2 years": 0, "unknown": 0}
    t = now()
    for k in keys:
        lc = parse_time(repos[k].get("last_commit"))
        if repos[k].get("status") != "ok":
            continue
        if not lc:
            buckets["unknown"] += 1
            continue
        days = (t - lc).days
        b = ("<3 months" if days < 91 else "3-12 months" if days < 365
             else "1-2 years" if days < 730 else ">2 years")
        buckets[b] += 1
    log(f"last commit on default branch: {buckets}")
    archived = sorted(k for k in keys if repos[k].get("archived"))
    if archived:
        log(f"archived ({len(archived)}): {', '.join(archived)}")
    renamed = sorted(f"{k} -> {repos[k]['canonical']}" for k in keys
                     if repos[k].get("canonical")
                     and "github:" + repos[k]["canonical"].lower() != k)
    if renamed:
        log(f"renamed/transferred ({len(renamed)}): {'; '.join(renamed)}")
    missing = sorted(k for k in keys if repos[k].get("status") in ("not_found", "error"))
    if missing:
        log(f"not found / error: {', '.join(missing)}")


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repos", default=os.path.join(here, "..", "data", "repos.json"))
    ap.add_argument("--max-age", type=float, default=7, help="refetch after N days")
    ap.add_argument("--force", action="store_true", help="refetch everything")
    ap.add_argument("--limit", type=int, help="fetch at most N repos")
    ap.add_argument("--batch", type=int, default=25,
                    help="repos per query (max 100); 50 took 6-9 s, near the 10 s timeout")
    ap.add_argument("--reserve", type=int, default=1000,
                    help="never let remaining points drop below this")
    ap.add_argument("--max-points", type=int, default=1500,
                    help="max points this run may spend")
    ap.add_argument("--max-cost", type=int, default=2,
                    help="abort if a batch query costs more than this")
    ap.add_argument("--delay", type=float, default=1.0,
                    help="min seconds between requests")
    ap.add_argument("--no-wait", action="store_true",
                    help="exit instead of sleeping until the rate-limit reset")
    ap.add_argument("--dry-run", action="store_true",
                    help="only measure query cost (free); fetch nothing")
    ap.add_argument("-v", "--verbose", action="store_true",
                    help="log rate-limit checks and responses")
    args = ap.parse_args()
    args.repos = os.path.abspath(args.repos)
    args.batch = max(1, min(100, args.batch))

    with open(args.repos) as f:
        repos = json.load(f)
    gh_keys = [k for k, v in repos.items() if v.get("host") == "github"]
    cutoff = now() - timedelta(days=args.max_age)

    def stale(e):
        if args.force or e.get("status") in (None, "error"):
            return True
        fa = parse_time(e.get("fetched_at"))
        return fa is None or fa < cutoff

    selected = [k for k in sorted(gh_keys) if stale(repos[k])]
    if args.limit is not None:
        selected = selected[:args.limit]
    log(f"{len(gh_keys)} GitHub repos in {os.path.relpath(args.repos)}; "
        f"{len(selected)} to fetch (max age {args.max_age} days)")
    if not selected:
        summarize(repos, gh_keys)
        return

    token = get_token()
    rl = RateLimiter(args)

    # Measure the real cost of a full batch for free with dryRun.
    n = min(args.batch, len(selected))
    variables = {}
    for i, key in enumerate(selected[:n]):
        variables[f"o{i}"], variables[f"n{i}"] = owner_name(repos[key])
    kind, status, headers, body = post(token, build_query(n, dry_run=True), variables)
    if kind != "ok" or "data" not in body or not (body["data"] or {}).get("rateLimit"):
        sys.exit(f"dryRun failed (HTTP {status}): {json.dumps(body)[:300]}")
    dry = body["data"]["rateLimit"]
    rl.vlog(f"dryRun for a {n}-repo batch: cost={dry['cost']} (not charged)")
    # Observed: dryRun responses sometimes report a fresh window (used=0) even
    # when points were used. Treat these as advisory; the first real response
    # replaces them, so at most one request (cost <= --max-cost) relies on them.
    rl.vlog("dryRun rate-limit numbers below are advisory until the first real response")
    rl.update(headers, dry)
    if dry["cost"] > args.max_cost:
        sys.exit(f"batch cost {dry['cost']} exceeds --max-cost {args.max_cost}; aborting")
    rl.est_cost = max(1, dry["cost"])
    batches = -(-len(selected) // args.batch)
    log(f"plan: {batches} batches x ~{rl.est_cost} point(s) = ~{batches * rl.est_cost} "
        f"points; remaining {rl.remaining}/{rl.limit}, reserve {args.reserve}, "
        f"run cap {args.max_points}")
    if args.dry_run:
        return

    try:
        run(args, repos, selected, token, rl)
    except Abort as e:
        log(f"stopped: {e}")
    except KeyboardInterrupt:
        log("interrupted; progress up to the last completed batch is saved")
    summarize(repos, gh_keys)


if __name__ == "__main__":
    main()
