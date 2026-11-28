#!/usr/bin/env python3
"""Split data/repos.json into one file per repository owner.

A repo key "host:owner/rest" is stored in <out>/repos/<host>/<owner>.json,
which maps full keys to entries:

  "github:rust-random/rand"  ->  repos/github/rust-random.json  ["github:rust-random/rand"]
  "gitlab:group/sub/project" ->  repos/gitlab/group.json        ["gitlab:group/sub/project"]

Keys are already lowercase. The front end derives the path from a node's
repo.key without any lookup table.

Usage: python3 split_repos.py [--repos data/repos.json] [--out data]
"""
import argparse
import json
import os
import re
import shutil
import sys

SAFE = re.compile(r"~?[a-z0-9][a-z0-9._-]*")  # sourcehut owners start with "~"


def repo_path(key):
    host, path = key.split(":", 1)
    owner = path.split("/", 1)[0]
    if not SAFE.fullmatch(host) or not SAFE.fullmatch(owner):
        raise ValueError(f"unsafe repo key for a file name: {key!r}")
    return os.path.join("repos", host, f"{owner}.json")


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repos", default=os.path.join(here, "..", "data", "repos.json"))
    ap.add_argument("--out", default=os.path.join(here, "..", "data"))
    args = ap.parse_args()

    with open(args.repos) as f:
        repos = json.load(f)
    shards = {}
    for key, entry in repos.items():
        shards.setdefault(repo_path(key), {})[key] = entry

    out_dir = os.path.join(os.path.abspath(args.out), "repos")
    if os.path.isdir(out_dir):
        shutil.rmtree(out_dir)  # fully regenerated
    for rel, entries in shards.items():
        path = os.path.join(os.path.abspath(args.out), rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(dict(sorted(entries.items())), f, separators=(",", ":"))
    print(f"wrote {len(repos)} repos into {len(shards)} files under {out_dir}",
          file=sys.stderr)


if __name__ == "__main__":
    main()
