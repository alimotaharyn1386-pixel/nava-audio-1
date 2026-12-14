"""Build one NAVA audio shard for GitHub Pages.

Global ordered list = (1) NAVA catalogue files already mirrored to nava-music's GitHub Releases, in catalogue
order, only from sources whose policy mode is "mirror" or "mirror-frozen"; then (2) tracks added by ingest.yml
(records in nava-audio-1 data/ingest.json, files in nava-audio-1 Releases ingest-N), in ingest order.
The list is cut into shards of at most SHARD_BUDGET_MB (nava-audio-1, nava-audio-2, ...). This script downloads
the files of THIS shard, checks size + sha256, and writes them to ./site with manifest.json, .nojekyll, index.html.
Nothing is committed to git.

Env: SHARD (default: number at the end of the repo name), SHARD_BUDGET_MB (default 950), GH_TOKEN (optional,
only to raise the API rate limit; every source here is public), POLICY_REPO (default nava-audio-1).
"""
import datetime, hashlib, json, os, re, sys, time, urllib.request

OWNER = "alimotaharyn1386-pixel"
SRC_REPO = os.environ.get("SRC_REPO", f"{OWNER}/nava-music")
POLICY_REPO = os.environ.get("POLICY_REPO", f"{OWNER}/nava-audio-1")
RAW = f"https://raw.githubusercontent.com/{SRC_REPO}/main/"
PRAW = f"https://raw.githubusercontent.com/{POLICY_REPO}/main/"
REPO = os.environ.get("GITHUB_REPOSITORY", f"{OWNER}/nava-audio-1")
SHARD = int(os.environ.get("SHARD") or re.search(r"(\d+)$", REPO).group(1))
BUDGET = int(float(os.environ.get("SHARD_BUDGET_MB", "950")) * 1024 * 1024)
OUT = os.environ.get("OUT", "site")
TOKEN = os.environ.get("GH_TOKEN", "")
HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


def fetch(url, api=False, timeout=120):
    h = {"User-Agent": f"nava-audio-shard/1.2 (+https://github.com/{REPO})"}
    if api:
        h["Accept"] = "application/vnd.github+json"
        if TOKEN: h["Authorization"] = "Bearer " + TOKEN
    for i in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
                return r.read()
        except Exception as e:
            if i == 3: raise
            print("retry", url, e, file=sys.stderr); time.sleep(5 * (i + 1))


def policy_file(name):
    """data/<name> from this repo when it has one (nava-audio-1), else from POLICY_REPO main."""
    p = os.path.join(HERE, "data", name)
    if os.path.exists(p):
        return json.load(open(p, encoding="utf-8"))
    try:
        return json.loads(fetch(PRAW + "data/" + name))
    except Exception as e:
        print("::warning::no", name, e, file=sys.stderr)
        return None


def release_assets(repo, pattern):
    out, page = {}, 1
    while True:
        rels = json.loads(fetch(f"https://api.github.com/repos/{repo}/releases?per_page=100&page={page}", api=True))
        for r in rels:
            if not re.fullmatch(pattern, r["tag_name"]): continue
            for a in r["assets"]:
                out[(r["tag_name"], a["name"])] = (a["size"], a["browser_download_url"])
        if len(rels) < 100: break
        page += 1
    return out


def source_key(name):
    return re.sub(r"[^a-z]", "", (name or "").lower())


def self_served_index():
    """Tracks nava-music serves itself (no file in this store): the Wikimedia classics in js/data.js (played from
    upload.wikimedia.org, being copied here by ingest.yml with catalogueId) and the NAVA generative sketches
    (synthesised in the browser, no audio file). Listed so the manifest indexes every stored/served source."""
    try:
        js = fetch(RAW + "js/data.js").decode()
    except Exception as e:
        print("::warning::cannot read js/data.js", e, file=sys.stderr)
        return {}
    classics = []
    for m in re.finditer(r'C\("(c\d+)",(.*?)\),\s*$', js, re.M):
        strs = re.findall(r'"((?:[^"\\]|\\.)*)"', m.group(2))
        lic = "Public domain" if re.search(r',\s*PD\s*,', m.group(2)) else next((x for x in strs if x.startswith(("CC ", "Public domain"))), None)
        path = next((x for x in strs if re.match(r"(transcoded/)?[0-9a-f]/[0-9a-f]{2}/", x)), None)
        page = strs[strs.index(path) + 1] if path and strs.index(path) + 1 < len(strs) else None
        classics.append({"id": m.group(1), "title": strs[0] if strs else None, "performer": strs[3] if len(strs) > 3 else None,
                         "licence": lic, "src": "https://upload.wikimedia.org/wikipedia/commons/" + path if path else None,
                         "page": "https://commons.wikimedia.org/wiki/File:" + page if page else None, "servedBy": "upload.wikimedia.org"})
    gen = re.search(r"const GEN = \[(.*?)\n  \];", js, re.S)
    albums = re.findall(r'id: "([a-z-]+)", title: "([^"]+)".*?\n\s*t: \[([^\]]*)\]', gen.group(1), re.S) if gen else []
    sketches = [{"album": a, "title": t, "tracks": len(re.findall(r'"[^"]*"', ts))} for a, t, ts in albums]
    return {"classics": classics,
            "sketches": {"source": "nava", "licence": "Original - NAVA generative sketch", "servedBy": "synthesised in the browser (no audio file)",
                         "albums": sketches, "count": sum(x["tracks"] for x in sketches)}}


def main():
    pol = policy_file("sources.json") or {"sources": {}}
    srcs = pol["sources"]
    by_prefix = {v.get("prefix"): k for k, v in srcs.items() if v.get("prefix")}
    block = policy_file("blocklist.json") or {}
    nm_block = json.loads(fetch(RAW + "data/blocklist.json"))
    blocked_ids = set(block.get("tracks", [])) | set(nm_block.get("tracks", []))
    blocked_files = set(block.get("files", []))

    raw = fetch(RAW + "data/catalog.js").decode()
    cat = json.loads(raw[raw.index("{"):raw.rstrip().rstrip(";").rindex("}") + 1])
    mirror = json.loads(fetch(RAW + "data/mirror.json"))
    assets = release_assets(SRC_REPO, r"audio-\d+")

    order, seen, missing, skipped = [], set(), [], []
    # (1) catalogue files; tracks blocklisted/removed upstream are not in catalog.js, so never deployed
    for t in cat["tracks"]:
        tid = t["id"]
        m = mirror.get(tid)
        if not m or tid in seen: continue
        seen.add(tid)
        skey = by_prefix.get(tid.split("-")[0]) or source_key(t.get("source"))
        sp = srcs.get(skey, {})
        if sp.get("mode") not in ("mirror", "mirror-frozen") or tid in blocked_ids:
            skipped.append(tid); continue
        mm = re.search(r"/releases/download/([^/]+)/([^/?#]+)$", m.get("audio", ""))
        if not mm: continue
        key = (mm.group(1), mm.group(2))
        if key not in assets: missing.append(tid); continue
        if key[1] in blocked_files: skipped.append(tid); continue
        size, url = assets[key]
        rec = {"id": tid, "source": skey, "policy": sp.get("mode"), "offline": bool(sp.get("offline")),
               "licence": t.get("licence"), "release": url}
        if sp.get("flag"): rec["flag"] = sp["flag"]
        order.append((key[1], size, url, rec, None))
    # (2) ingested tracks
    ing = policy_file("ingest.json") or {"tracks": []}
    iassets = release_assets(POLICY_REPO, r"ingest-\d+") if ing.get("tracks") else {}
    for r in ing.get("tracks", []):
        sp = srcs.get(r.get("source"), {})
        if r["id"] in blocked_ids or r["file"] in blocked_files or sp.get("mode") not in ("mirror", "mirror-frozen"):
            skipped.append(r["id"]); continue
        key = (r["releaseTag"], r["file"])
        if key not in iassets: missing.append(r["id"]); continue
        size, url = iassets[key]
        rec = {"id": r["id"], "source": r["source"], "policy": sp.get("mode"), "offline": bool(sp.get("offline")),
               "licence": r.get("licence"), "release": url}
        order.append((r["file"], size, url, rec, r))

    # split into shards by budget (deterministic for every shard repo)
    shards, used = [[]], 0
    for item in order:
        if used + item[1] > BUDGET and shards[-1]:
            shards.append([]); used = 0
        shards[-1].append(item); used += item[1]
    mine = shards[SHARD - 1] if SHARD <= len(shards) else []
    later = [i for s in shards[SHARD:] for i in s]
    os.makedirs(OUT, exist_ok=True)
    files, total = {}, 0
    for name, size, url, rec, track in mine:
        data = fetch(url, timeout=300)
        if len(data) != size: raise RuntimeError(f"{name}: size {len(data)} != {size}")
        sha = hashlib.sha256(data).hexdigest()
        if track and track.get("sha256") and track["sha256"] != sha:
            raise RuntimeError(f"{name}: sha256 differs from data/ingest.json")
        with open(os.path.join(OUT, name), "wb") as f: f.write(data)
        e = dict(rec, size=size, sha256=sha)
        if track: e["track"] = {k: v for k, v in track.items() if k not in ("releaseTag",)}
        files[name] = e
        total += size
    owner, rname = REPO.split("/")
    manifest = {
        "shard": SHARD, "repo": REPO, "base": f"https://{owner}.github.io/{rname}/",
        "source": f"https://github.com/{SRC_REPO}/releases",
        "generated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "policyVersion": pol.get("version"), "budgetBytes": BUDGET, "totalBytes": total, "count": len(files),
        "shardsNeeded": len(shards) if order else 0,
        "flags": {"pending-jamendo-permission": "Copied before 2026-12-14 and served unchanged; no offline save and no new copies until Jamendo gives permission."},
        "files": files,
        "overflow": [{"id": i[3]["id"], "file": i[0], "size": i[1], "shard": next(n + 1 for n, s in enumerate(shards) if i in s)} for i in later],
        "missingInReleases": missing, "skippedByPolicy": len(skipped),
        "sources": {k: {"name": v.get("name"), "mode": v.get("mode"), "offline": v.get("offline"), **({"newTracks": v["newTracks"]} if v.get("newTracks") else {})}
                    for k, v in srcs.items()},
        "storedBySource": {},
        "selfServed": self_served_index(),
    }
    for e in files.values():
        manifest["storedBySource"][e["source"]] = manifest["storedBySource"].get(e["source"], 0) + 1
    for cl in manifest["selfServed"].get("classics", []):
        cl["mirroredAs"] = next((n for n, e in files.items() if (e.get("track") or {}).get("catalogueId") == cl["id"]), None)
    with open(os.path.join(OUT, "manifest.json"), "w") as f: json.dump(manifest, f, indent=1, ensure_ascii=False)
    open(os.path.join(OUT, ".nojekyll"), "w").close()
    with open(os.path.join(OUT, "index.html"), "w") as f:
        f.write('<!doctype html><meta charset="utf-8"><title>NAVA audio %d</title><meta name="robots" content="noindex">'
                '<p>Open-licence audio files for <a href="https://%s.github.io/nava-music/">NAVA</a> (shard %d, %d files). '
                'Credits and licences: NAVA &rarr; About &rarr; Credits, and <a href="manifest.json">manifest.json</a>. '
                'Takedown requests: <a href="https://github.com/%s/issues/new">open an issue on nava-music</a>.</p>'
                % (SHARD, owner, SHARD, len(files), SRC_REPO))
    ning = sum(1 for i in mine if i[4])
    print(f"shard {SHARD}: {len(files)} files ({ning} ingested), {total/1048576:.1f} MB of {BUDGET/1048576:.0f} MB; "
          f"{len(order)} in global list; shards needed {len(shards) if order else 0}; {len(later)} for later shards; "
          f"{len(missing)} missing in releases; {len(skipped)} skipped by policy")
    if later:
        print("::warning::%d files (%.1f MB) belong to later shards (nava-audio-%d..%d); create those repos if missing"
              % (len(later), sum(i[1] for i in later) / 1048576, SHARD + 1, len(shards)))
    with open(os.environ.get("GITHUB_STEP_SUMMARY", os.devnull), "a") as f:
        f.write(f"### NAVA audio shard {SHARD}\n\n{len(files)} files ({ning} ingested), {total/1048576:.1f} MB / "
                f"{BUDGET/1048576:.0f} MB. Later shards: {len(later)} files. Missing in releases: {len(missing)}. "
                f"Skipped by policy: {len(skipped)}.\n")


if __name__ == "__main__":
    main()
