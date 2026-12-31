#!/usr/bin/env python3
"""Find Mojo packages on Mojo Forge, and print the command that installs them.

    forge.py search "http client" [--limit 8]
    forge.py add parquet threads

`search` asks Mojourney (https://mojourney.dev), a census of public Mojo
repositories, for the ones that publish on Forge, by keyword and by meaning.
`add` reads the packages' metadata on prefix.dev, Forge's host, follows their
dependencies, and prints the pixi commands. It installs nothing.

Python's standard library only; both services are public and need no key.
"""

import argparse
import concurrent.futures
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

CENSUS = "https://mojourney.dev"
FORGE = "https://forge.mojolang.org"
GRAPHQL = "https://prefix.dev/api/graphql"
QUERY = """query($n: String!) { package(channelName: "mojo-forge", name: $n) {
  name latestVersion { version }
  variants(limit: 50) { page { version platform yankedReason rawIndex } } } }"""


def fetch(url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Accept": "application/json", "User-Agent": "mojo-forge-skill"}
    if data:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def clean(text, most):
    """`text` on one line, without control characters: it is other people's."""
    text = re.sub(r"[\x00-\x1f\x7f-\x9f]+", " ", str(text or ""))
    return text if len(text) <= most else text[: most - 3] + "..."


def search(args):
    query = urllib.parse.urlencode({"q": args.query, "forge": 1})
    hits = fetch(f"{CENSUS}/api/search?{query}")[: args.limit]
    if not hits:
        print(f"Nothing on Mojo Forge matches {args.query!r}.")
        print(f"Repositories not on Forge: {CENSUS}/search?" + urllib.parse.urlencode({"q": args.query}))
        return 0

    def detail(hit):
        try:
            return fetch(f"{CENSUS}/api/repos/{urllib.parse.quote(hit['repo'])}")
        except (urllib.error.URLError, TimeoutError, ValueError):
            return {}

    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        details = list(pool.map(detail, hits))
    for hit, more in zip(hits, details):
        packages = ", ".join(
            f"{clean(p['name'], 60)} {clean(p['version'], 30)}" for p in more.get("forge_packages") or []
        )
        last = max((str(c.get("at") or "") for c in more.get("commits") or []), default="")[:10]
        print(f"{packages or '(package name not found: see its page)'}")
        print(f"    {clean(hit.get('description'), 160)}")
        facts = [
            f"Mojo {clean(hit.get('mojo_version'), 30) or 'unknown'}",
            clean(hit.get("license"), 30) or "no license found",
            f"{hit.get('stars', 0)} stars",
            f"used by {len(hit.get('used_by') or [])} repos",
        ]
        if last:
            facts.append(f"last commit {last}")
        if hit.get("archived"):
            facts.append("ARCHIVED")
        if hit.get("match") == "meaning":
            facts.append("related by meaning")
        print("    " + " · ".join(facts))
        print(f"    {CENSUS}/repos/{clean(hit['repo'], 100)}")
    return 0


def package(name):
    """The latest version of `name` on Forge: (version, depends, platforms,
    license), or None if Forge doesn't have it."""
    found = fetch(GRAPHQL, {"query": QUERY, "variables": {"n": name}})
    if found.get("errors") and not (found.get("data") or {}).get("package"):
        message = found["errors"][0].get("message", "")
        if "not found" not in message.lower():
            raise RuntimeError(f"prefix.dev: {message}")
    found = (found.get("data") or {}).get("package")
    if not found:
        return None
    version = found["latestVersion"]["version"]
    files = [f for f in found["variants"]["page"] if f["version"] == version and not f["yankedReason"]]
    if not files:
        return None
    depends = []
    for f in files:
        for spec in f["rawIndex"].get("depends") or []:
            if spec not in depends:
                depends.append(spec)
    return version, depends, sorted({f["platform"] for f in files}), files[0]["rawIndex"].get("license") or ""


def on_conda_forge(name):
    """Whether conda-forge has a package of this name; True if unsure."""
    request = urllib.request.Request(
        f"https://api.anaconda.org/package/conda-forge/{name}", method="HEAD", headers={"User-Agent": "mojo-forge-skill"}
    )
    try:
        with urllib.request.urlopen(request, timeout=30):
            return True
    except urllib.error.HTTPError as e:
        return e.code != 404
    except (urllib.error.URLError, TimeoutError):
        return True


def add(args):
    for name in args.packages:
        if not re.fullmatch(r"[A-Za-z0-9_.\-]+", name):
            print(f"not a package name: {name!r}", file=sys.stderr)
            return 2
    forge, compiler, missing, elsewhere = {}, {}, [], set()
    wanted, queue = [n.lower() for n in args.packages], [n.lower() for n in args.packages]
    while queue:
        name = queue.pop(0)
        if name in forge or name in elsewhere:
            continue
        found = package(name)
        if not found:
            (missing.append if name in wanted else elsewhere.add)(name)
            continue
        forge[name] = found
        for spec in found[1]:
            parts = spec.split()
            if parts[0] in ("mojo-compiler", "mojo", "max", "max-core", "mojo-python"):
                if parts[0] == "mojo-compiler":
                    compiler.setdefault(parts[1] if len(parts) > 1 else "", []).append(name)
            elif not parts[0].startswith("__"):
                queue.append(parts[0].lower())
    if missing:
        print("Not on Mojo Forge: " + ", ".join(missing), file=sys.stderr)
        return 1
    for name in wanted:
        version, _, platforms, license = forge[name]
        print(f"# {name} {version} · {license or 'no license given'} · {', '.join(platforms)}")
    exact = sorted(p for p in compiler if p.startswith("=="))
    ranges = sorted(p for p in compiler if p and not p.startswith("=="))
    if len(exact) > 1:
        print("# These need different Mojo compilers, so they can't be installed together:")
        for pin in exact:
            print(f"#   mojo-compiler {pin}: {', '.join(dict.fromkeys(compiler[pin]))}")
        return 1
    # A package's own dependency can't choose Forge over a conda-forge package
    # of the same name (conda/rattler#3458), so the project has to.
    clashes = [n for n in sorted(forge) if n not in wanted and on_conda_forge(n)]
    print("# A new project (in an existing one, add the channels it lacks, in this order):")
    print(f"pixi init app -c conda-forge -c https://conda.modular.com/max -c {FORGE} && cd app")
    pin = exact[0] if exact else ",".join(ranges)
    specs = [f'"mojo-compiler{pin}"'] if pin else []
    specs += [f'"{FORGE}::{name}"' for name in dict.fromkeys(wanted + clashes)]
    print("pixi add " + " \\\n    ".join(specs))
    if clashes:
        print("# Listed because conda-forge has other packages of these names: " + ", ".join(clashes))
    others = sorted((set(forge) - set(wanted) - set(clashes)) | elsewhere)
    if others:
        print("# pixi adds these itself: " + ", ".join(others))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    s = commands.add_parser("search", help="find packages by keyword or by what they do")
    s.add_argument("query")
    s.add_argument("--limit", type=int, default=8)
    s.set_defaults(run=search)
    a = commands.add_parser("add", help="print the pixi command that installs packages")
    a.add_argument("packages", nargs="+")
    a.set_defaults(run=add)
    args = parser.parse_args()
    try:
        return args.run(args)
    except (urllib.error.URLError, TimeoutError, RuntimeError, ValueError) as e:
        print(f"forge.py: {e}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
