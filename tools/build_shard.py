"""Build one NAVA audio shard for GitHub Pages, and (in nava-audio-1) allocate tracks to shards.

Global ordered list = (1) NAVA catalogue files already mirrored to nava-music's GitHub Releases, in catalogue
order, only from sources whose policy mode is "mirror" or "mirror-frozen"; then (2) tracks added by ingest.yml
(records in nava-audio-1 data/ingest.json, files in nava-audio-1 Releases ingest-N), in ingest order.
Allocation (v2, sticky): data/allocation.json in nava-audio-1 maps every track id to exactly one shard. A track
keeps its shard forever; new tracks go to the active shard until its SHARD_BUDGET_MB is reached, then to the next
one (which becomes active; earlier shards are closed, no backfill). Exactly one empty spare shard (active + 1) is
kept ready; when the spare starts being used, --ensure-spare creates nava-audio-<active+1>, copies deploy.yml +
this script into it and enables Pages (needs secret NAVA_SHARD_TOKEN), or asks for it in a nava-music issue.
Without data/allocation.json the old positional split is used (bootstrap gives the same result).

Modes:
  build_shard.py                 download THIS shard's files, check size + sha256, write ./site (manifest.json,
                                 .nojekyll, index.html; in shard 1 also shards.json = track id -> shard base URL).
  build_shard.py --allocate      (nava-audio-1) update data/allocation.json from the global list; no downloads.
  build_shard.py --ensure-spare  (nava-audio-1) make sure repo nava-audio-<active+1> exists with Pages; DRY_RUN=1
                                 only prints what it would do.
Nothing audio is committed to git.

Env: SHARD (default: number at the end of the repo name), SHARD_BUDGET_MB (default 950), GH_TOKEN (optional,
only to raise the API rate limit; every source here is public), POLICY_REPO (default nava-audio-1),
SHARD_GROWTH=on (default off since 2026-12-27: --ensure-spare requests no new shard repo),
NAVA_SHARD_TOKEN (optional PAT for --ensure-spare: Administration + Contents + Workflows + Pages + Actions write
on the shard repos, Issues write on nava-music), DRY_RUN=1.
"""
import base64, datetime, hashlib, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request

OWNER = "alimotaharyn1386-pixel"
SRC_REPO = os.environ.get("SRC_REPO", f"{OWNER}/nava-music")
POLICY_REPO = os.environ.get("POLICY_REPO", f"{OWNER}/nava-audio-1")
RAW = f"https://raw.githubusercontent.com/{SRC_REPO}/main/"
PRAW = f"https://raw.githubusercontent.com/{POLICY_REPO}/main/"
REPO = os.environ.get("GITHUB_REPOSITORY", f"{OWNER}/nava-audio-1")
SHARD = int(os.environ.get("SHARD") or re.search(r"(\d+)$", REPO).group(1))
BUDGET = int(float(os.environ.get("SHARD_BUDGET_MB", "950")) * 1024 * 1024)
OUT = os.environ.get("OUT", "site")
OWNER_PAGES = f"https://{OWNER}.github.io/"
PREFIX = re.sub(r"\d+$", "", REPO.split("/")[1]) or "nava-audio-"
TOKEN = os.environ.get("GH_TOKEN", "")
HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


def fetch(url, api=False, timeout=120):
    h = {"User-Agent": f"nava-audio-shard/2.0 (+https://github.com/{REPO})"}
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


def policy_file(name, quiet=False):
    """data/<name> from this repo when it has one (nava-audio-1), else from POLICY_REPO main."""
    p = os.path.join(HERE, "data", name)
    if os.path.exists(p):
        return json.load(open(p, encoding="utf-8"))
    if os.path.exists(os.path.join(HERE, "data", "sources.json")):
        return None  # this IS the policy repo and it has no such file yet
    try:
        return json.loads(fetch(PRAW + "data/" + name))
    except Exception as e:
        if not quiet: print("::warning::no", name, e, file=sys.stderr)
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


def global_order():
    """The global ordered list: [(file, size, release_url, manifest_record, ingest_record_or_None)], plus
    (policy, missing ids, skipped ids)."""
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
    return order, pol, missing, skipped


# ---------------------------------------------------------------- allocation (pure, no network)
def shard_repo(n): return f"{OWNER}/{PREFIX}{n}"
def shard_base(n): return f"{OWNER_PAGES}{PREFIX}{n}/"


def allocate(items, prev, budget, max_shard=None):
    """items: [(id, file, size)] in global order. prev: previous allocation dict (or None).
    Returns (allocation, log). Sticky: an id keeps its shard (unless it no longer fits there, e.g. it grew);
    new ids go to the active shard until the next one would pass the budget, then to active + 1.
    max_shard (2026-12-27): highest shard whose repo exists. Nothing is placed above it; a track that fits nowhere
    goes to "unplaced" (it keeps playing from nava-music Releases) instead of to a shard repo that does not exist."""
    prev = prev or {}
    pt = dict(prev.get("retired", {}), **prev.get("tracks", {}))
    used, tracks, log, new, unplaced = {}, {}, [], [], {}
    for tid, fname, size in items:
        if tid in tracks: continue
        p = pt.get(tid)
        if p and max_shard and p["shard"] > max_shard:
            p = None
        if p and used.get(p["shard"], 0) + size <= budget:
            tracks[tid] = {"shard": p["shard"], "file": fname, "size": size}
            used[p["shard"]] = used.get(p["shard"], 0) + size
        else:
            if p: log.append(f"{tid}: no longer fits shard {p['shard']}, reallocated")
            new.append((tid, fname, size))
    active = max([prev.get("active", 1)] + [v["shard"] for v in tracks.values()])
    if max_shard: active = min(active, max(max_shard, max([1] + [v["shard"] for v in tracks.values()])))
    for tid, fname, size in new:
        if tid in tracks or tid in unplaced: continue
        while used.get(active, 0) and used.get(active, 0) + size > budget:
            if max_shard and active >= max_shard: break
            log.append(f"shard {active} full ({used[active]} B, next {size} B > budget {budget}); spill to shard {active + 1}")
            active += 1
        if used.get(active, 0) and used.get(active, 0) + size > budget:
            unplaced[tid] = {"file": fname, "size": size}
            continue
        tracks[tid] = {"shard": active, "file": fname, "size": size}
        used[active] = used.get(active, 0) + size
        log.append(f"{tid} -> shard {active}")
    if unplaced: log.append(f"{len(unplaced)} tracks unplaced: every existing shard (1..{max_shard}) is full; they play from nava-music Releases")
    retired = {k: v for k, v in pt.items() if k not in tracks and k not in unplaced}
    shards = []
    for n in range(1, active + 2):
        c = sum(1 for v in tracks.values() if v["shard"] == n)
        shards.append({"n": n, "repo": shard_repo(n), "base": shard_base(n), "count": c, "bytes": used.get(n, 0),
                       "state": "spare" if n == active + 1 else "active" if n == active else "closed"})
    alloc = {"version": 2, "budgetBytes": budget, "active": active, "spare": active + 1, "shards": shards,
             "note": "Sticky track -> shard allocation, written by tools/build_shard.py --allocate in deploy.yml. "
                     "Do not edit by hand; a track never moves to another shard while it fits.",
             "tracks": tracks, "retired": retired, "maxShard": max_shard, "unplaced": unplaced}
    return alloc, log


def changed_shards(prev, alloc):
    def sets(a):
        out = {}
        for k, v in (a or {}).get("tracks", {}).items(): out.setdefault(v["shard"], set()).add(k)
        return out
    a, b = sets(prev), sets(alloc)
    return sorted(n for n in set(a) | set(b) if a.get(n) != b.get(n))


def shards_index(alloc, needs=None, live=None):
    """The public combined index (nava-audio-1 Pages /shards.json): track id -> shard base URL.
    live (2026-12-27): {shard number: set of track ids that shard really serves now}. A track is published only
    when its shard serves it, so the player never switches a track to a URL that returns 404 (missing shard repo,
    or a shard that has not redeployed yet). None = no filter (offline tests)."""
    ok = (lambda k, n: True) if live is None else (lambda k, n: k in live.get(n, ()))
    return {"version": 2, "generated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "budgetBytes": alloc["budgetBytes"], "active": alloc["active"], "spare": alloc["spare"],
            "shards": [dict(s, manifest=s["base"] + "manifest.json") for s in alloc["shards"]],
            "needsRepo": needs,
            "live": sorted(live) if live is not None else None,
            "tracks": {k: shard_base(v["shard"]) for k, v in alloc["tracks"].items() if ok(k, v["shard"])},
            "files": {k: v["file"] for k, v in alloc["tracks"].items() if ok(k, v["shard"])}}


ALLOC_PATH = os.path.join(HERE, "data", "allocation.json")


def cmd_allocate():
    order, _, missing, _ = global_order()
    prev = policy_file("allocation.json")
    alloc, log = allocate([(i[3]["id"], i[0], i[1]) for i in order], prev, BUDGET, highest_existing_shard())
    for line in log[-60:]: print(line)
    ch = changed_shards(prev, alloc)
    os.makedirs(os.path.dirname(ALLOC_PATH), exist_ok=True)
    with open(ALLOC_PATH, "w", encoding="utf-8") as f: json.dump(alloc, f, indent=1, ensure_ascii=False); f.write("\n")
    with open(os.path.join(HERE, "changed-shards.txt"), "w") as f: f.write(" ".join(map(str, ch)))
    print(f"allocation: {len(alloc['tracks'])} tracks; active shard {alloc['active']}, spare {alloc['spare']}; "
          + "; ".join(f"{s['n']}: {s['count']} files {s['bytes'] / 1048576:.1f} MB ({s['state']})" for s in alloc["shards"])
          + f"; changed shards: {ch or 'none'}; {len(missing)} missing in releases; max shard {alloc['maxShard']}; "
          + f"{len(alloc['unplaced'])} unplaced")
    return alloc


# ---------------------------------------------------------------- spare shard (network; DRY_RUN prints only)
class GH:
    def __init__(self, token, dry):
        self.token, self.dry = token, dry

    def call(self, method, path, body=None, auth=True):
        h = {"Accept": "application/vnd.github+json", "User-Agent": "nava-audio-shard/2.0", "X-GitHub-Api-Version": "2022-11-28"}
        tok = self.token if auth else TOKEN
        if tok: h["Authorization"] = "Bearer " + tok
        req = urllib.request.Request("https://api.github.com" + path, method=method, headers=h,
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                d = r.read(); return r.status, (json.loads(d) if d else {})
        except urllib.error.HTTPError as e:
            d = e.read()
            try: j = json.loads(d)
            except Exception: j = {"message": d[:200].decode("utf-8", "replace")}
            j["_accepted"] = e.headers.get("X-Accepted-GitHub-Permissions")
            return e.code, j

    def write(self, method, path, body=None):
        if self.dry:
            print(f"DRY_RUN would {method} {path} {json.dumps(body)[:160] if body is not None else ''}")
            return 200, {"dry": True}
        return self.call(method, path, body)


def repo_exists(gh, n):
    st, _ = gh.call("GET", f"/repos/{shard_repo(n)}", auth=False)
    return st == 200


def pages_live(n):
    try:
        with urllib.request.urlopen(urllib.request.Request(shard_base(n) + "manifest.json", headers={"User-Agent": "nava-audio-shard/2.0"}), timeout=30) as r:
            return r.status == 200
    except Exception:
        return False


def served_ids(n):
    """Track ids shard n's live manifest.json lists (empty set when its Pages do not answer)."""
    try:
        with urllib.request.urlopen(urllib.request.Request(shard_base(n) + "manifest.json", headers={"User-Agent": "nava-audio-shard/2.0"}), timeout=60) as r:
            man = json.loads(r.read())
        return {e.get("id") for e in man.get("files", {}).values() if e.get("id")}
    except Exception:
        return set()


def highest_existing_shard():
    """Highest n such that shard repos 1..n all exist (2026-12-27). SHARD_MAX env overrides (tests)."""
    if os.environ.get("SHARD_MAX"): return int(os.environ["SHARD_MAX"])
    gh, n = GH("", True), 1
    while repo_exists(gh, n + 1): n += 1
    return n


def need_issue(gh, n, missing_perm, detail):
    """Open (once) 'Audio shard N needed' on nava-music. Returns a short status."""
    title = f"Audio shard {n} needed"
    body = (f"NAVA's audio allocator started using the spare shard, so it needs **{shard_repo(n)}** as the next spare "
            f"(public repo, Pages source: GitHub Actions, same `.github/workflows/deploy.yml` and `tools/build_shard.py` "
            f"as nava-audio-2).\n\nThe workflow could not do it itself: {detail}\n\nMissing permission(s): "
            f"`{missing_perm}`. Fix: add a fine-grained token as secret `NAVA_SHARD_TOKEN` in nava-audio-1 with "
            f"Administration, Contents, Workflows, Pages, Actions (read and write) on all repositories and Issues "
            f"write on nava-music, then re-run *Deploy audio shard* in nava-audio-1; or create the repo by hand.\n\n"
            f"Index: {shard_base(1)}shards.json")
    if not gh.token:
        print(f"::error::{title}: no NAVA_SHARD_TOKEN secret; nava-music's audio-shard-watch workflow opens the issue from shards.json needsRepo")
        return "needs-token"
    st, j = gh.call("GET", f"/search/issues?q={urllib.parse.quote(f'repo:{OWNER}/nava-music is:issue is:open in:title \"{title}\"')}")
    if st == 200 and any(i["title"] == title for i in j.get("items", [])):
        print(f"issue '{title}' already open"); return "issue-open"
    st, j = gh.write("POST", f"/repos/{OWNER}/nava-music/issues", {"title": title, "body": body, "labels": []})
    print(f"open issue '{title}': {st} {j.get('html_url') or j.get('message')}")
    if st not in (200, 201): print(f"::error::could not open the issue ({st}); shards.json needsRepo={n} is the signal")
    return "issue-opened" if st in (200, 201) else "issue-failed"


SPARE_FILES = [".github/workflows/deploy.yml", "tools/build_shard.py"]


def spare_readme(n):
    return (f"# {PREFIX}{n}\n\nAudio shard {n} for [NAVA](https://{OWNER}.github.io/nava-music/), created automatically by "
            f"nava-audio-1's allocator when shard {n - 1} started filling. Same job as "
            f"[nava-audio-1](https://github.com/{OWNER}/nava-audio-1): open-licence audio served from GitHub Pages "
            f"(`{shard_base(n)}<file>`), same origin as the player. Which tracks live here is decided by "
            f"[`data/allocation.json`](https://github.com/{OWNER}/nava-audio-1/blob/main/data/allocation.json); the combined "
            f"index is {shard_base(1)}shards.json. Licences and attribution: `manifest.json` on the site. No audio is committed to git.\n\n"
            f"**Takedown / copyright.** Open an issue on [nava-music](https://github.com/{OWNER}/nava-music/issues/new).\n")


def cmd_ensure_spare(alloc=None):
    alloc = alloc or policy_file("allocation.json")
    gh = GH(os.environ.get("NAVA_SHARD_TOKEN", ""), os.environ.get("DRY_RUN") == "1")
    spare = alloc["spare"]
    status = {"spare": spare, "action": None, "needsRepo": None}
    lower = [n for n in range(2, spare) if not repo_exists(gh, n)]
    if lower:  # never create more than the one spare
        status.update(action="lower-shard-missing", needsRepo=lower[0])
        print(f"::error::shard repo(s) {lower} are missing although tracks are allocated to them")
        status["issue"] = need_issue(gh, lower[0], "administration:write", f"{shard_repo(lower[0])} is missing (it already has tracks allocated).")
        return status
    if os.environ.get("SHARD_GROWTH", "off") != "on":
        # 2026-12-27 (owner decision 2026-12-18): no new Pages shard repos; growth streams from source and the
        # nava-music Releases. So no spare repo is requested and no "Audio shard N needed" issue is opened.
        # SHARD_GROWTH=on restores the old behaviour.
        print(f"spare shard {spare}: shard growth is off (SHARD_GROWTH != on); not requesting {shard_repo(spare)}")
        status["action"] = "growth-off"; return status
    exists = repo_exists(gh, spare)
    if exists and pages_live(spare):
        print(f"spare shard {spare} ready: {shard_repo(spare)} with Pages at {shard_base(spare)}")
        status["action"] = "ready"; return status
    print(f"spare shard {spare}: repo {'exists' if exists else 'missing'}, Pages {'live' if exists and pages_live(spare) else 'not live'}")
    if not gh.token and not gh.dry:
        status.update(action="needs-token", needsRepo=spare)
        status["issue"] = need_issue(gh, spare, "secret NAVA_SHARD_TOKEN (administration:write, contents:write, workflows:write, pages:write, actions:write)",
                                     "nava-audio-1 has no NAVA_SHARD_TOKEN secret; the Actions token cannot create repositories or enable Pages.")
        return status
    name = f"{PREFIX}{spare}"
    if not exists:
        st, j = gh.write("POST", "/user/repos", {"name": name, "description": f"NAVA audio shard {spare} (open-licence audio on GitHub Pages)",
                                                 "homepage": shard_base(spare), "private": False, "auto_init": True,
                                                 "has_wiki": False, "has_projects": False})
        if st == 422 and "already exists" in json.dumps(j):
            st = 201
        if st not in (200, 201):
            status.update(action="create-failed", needsRepo=spare)
            status["issue"] = need_issue(gh, spare, j.get("_accepted") or "administration:write",
                                         f"creating {shard_repo(spare)} returned {st} ({j.get('message')}).")
            return status
        print(f"created {shard_repo(spare)}" + (" (dry run)" if gh.dry else ""))
        # copy deploy.yml + build_shard.py + README in one commit (Git Data API)
        r = f"/repos/{shard_repo(spare)}"
        head = None
        for _ in range(10):
            st, j = (200, {"object": {"sha": "DRYSHA"}}) if gh.dry else gh.call("GET", f"{r}/git/ref/heads/main")
            if st == 200: head = j["object"]["sha"]; break
            time.sleep(3)
        files = {p: open(os.path.join(HERE, p), "rb").read() for p in SPARE_FILES}
        files["README.md"] = spare_readme(spare).encode()
        tree = []
        for p, data in files.items():
            st, j = gh.write("POST", f"{r}/git/blobs", {"content": base64.b64encode(data).decode()[:40] + "..." if gh.dry else base64.b64encode(data).decode(), "encoding": "base64"})
            tree.append({"path": p, "mode": "100644", "type": "blob", "sha": j.get("sha", "DRY")})
        base_tree = "DRYTREE" if gh.dry else gh.call("GET", f"{r}/git/commits/{head}")[1]["tree"]["sha"]
        st, t = gh.write("POST", f"{r}/git/trees", {"base_tree": base_tree, "tree": tree})
        st, c = gh.write("POST", f"{r}/git/commits", {"message": f"Audio shard {spare}: deploy workflow + shard builder (created by nava-audio-1 allocator)",
                                                      "tree": t.get("sha", "DRY"), "parents": [head]})
        st, j = gh.write("PATCH", f"{r}/git/refs/heads/main", {"sha": c.get("sha", "DRY")})
        if st != 200:
            status.update(action="copy-failed", needsRepo=spare)
            status["issue"] = need_issue(gh, spare, j.get("_accepted") or "contents:write, workflows:write",
                                         f"{shard_repo(spare)} was created but pushing deploy.yml/build_shard.py returned {st} ({j.get('message')}).")
            return status
    st, j = gh.write("POST", f"/repos/{shard_repo(spare)}/pages", {"build_type": "workflow"})
    if st == 409: st = 201  # already enabled
    if st not in (200, 201):
        status.update(action="pages-failed", needsRepo=spare)
        status["issue"] = need_issue(gh, spare, j.get("_accepted") or "pages:write",
                                     f"{shard_repo(spare)} exists but enabling Pages (build_type workflow) returned {st} ({j.get('message')}).")
        return status
    st, j = gh.write("POST", f"/repos/{shard_repo(spare)}/actions/workflows/deploy.yml/dispatches", {"ref": "main"})
    print(f"spare shard {spare}: Pages enabled, first deploy dispatched ({st})")
    status["action"] = "created" if not exists else "pages-enabled"
    return status


def dispatch_changed(changed):
    tok = os.environ.get("NAVA_SHARD_TOKEN", "")
    others = [n for n in changed if n != SHARD]
    if not others: return
    if not tok:
        print(f"shards {others} changed; they pick it up on their 6-hourly deploy (no NAVA_SHARD_TOKEN to dispatch now)"); return
    gh = GH(tok, os.environ.get("DRY_RUN") == "1")
    for n in others:
        st, j = gh.write("POST", f"/repos/{shard_repo(n)}/actions/workflows/deploy.yml/dispatches", {"ref": "main"})
        print(f"dispatch deploy in {shard_repo(n)}: {st} {j.get('message', '')}")


# ---------------------------------------------------------------- build this shard's site
def cmd_build():
    order, pol, missing, skipped = global_order()
    srcs = pol["sources"]
    alloc = policy_file("allocation.json", quiet=True)
    if alloc:
        where = {k: v["shard"] for k, v in alloc["tracks"].items()}
        mine = [i for i in order if where.get(i[3]["id"]) == SHARD]
        later = [i for i in order if where.get(i[3]["id"], 0) > SHARD]
        unalloc = [i[3]["id"] for i in order if i[3]["id"] not in where]
        nshards = alloc["active"]
        shard_of = lambda i: where[i[3]["id"]]
        if unalloc: print(f"::notice::{len(unalloc)} tracks not allocated yet (next nava-audio-1 deploy allocates them)")
    else:  # legacy positional split (no allocation yet)
        shards, used = [[]], 0
        for item in order:
            if used + item[1] > BUDGET and shards[-1]:
                shards.append([]); used = 0
            shards[-1].append(item); used += item[1]
        mine = shards[SHARD - 1] if SHARD <= len(shards) else []
        later = [i for s in shards[SHARD:] for i in s]
        nshards = len(shards)
        shard_of = lambda i: next(n + 1 for n, s in enumerate(shards) if i in s)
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
    if total > BUDGET: raise RuntimeError(f"shard {SHARD} over budget: {total} > {BUDGET}")
    owner, rname = REPO.split("/")
    manifest = {
        "shard": SHARD, "repo": REPO, "base": f"https://{owner}.github.io/{rname}/",
        "source": f"https://github.com/{SRC_REPO}/releases",
        "generated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "policyVersion": pol.get("version"), "budgetBytes": BUDGET, "totalBytes": total, "count": len(files),
        "shardsNeeded": nshards if order else 0, "allocation": "sticky-v2" if alloc else "positional",
        "index": shard_base(1) + "shards.json",
        "flags": {"pending-jamendo-permission": "Copied before 2026-12-14 and served unchanged; no offline save and no new copies until Jamendo gives permission."},
        "files": files,
        "overflow": [{"id": i[3]["id"], "file": i[0], "size": i[1], "shard": shard_of(i)} for i in later],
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
    if alloc and SHARD == 1:
        sp = os.path.join(HERE, "spare-status.json")
        needs = json.load(open(sp)).get("needsRepo") if os.path.exists(sp) else None
        used_shards = sorted({v["shard"] for v in alloc["tracks"].values()})
        live = {n: ({e.get("id") for e in files.values()} if n == SHARD else served_ids(n)) for n in used_shards}
        live = {n: ids for n, ids in live.items() if ids}
        idx = shards_index(alloc, needs, live)
        with open(os.path.join(OUT, "shards.json"), "w") as f: json.dump(idx, f, ensure_ascii=False)
        print(f"shards.json: {len(idx['tracks'])} of {len(alloc['tracks'])} allocated tracks published (served by shards {sorted(live)}), "
              f"spare {alloc['spare']}, needsRepo {needs}")
    open(os.path.join(OUT, ".nojekyll"), "w").close()
    with open(os.path.join(OUT, "index.html"), "w") as f:
        f.write('<!doctype html><meta charset="utf-8"><title>NAVA audio %d</title><meta name="robots" content="noindex">'
                '<p>Open-licence audio files for <a href="https://%s.github.io/nava-music/">NAVA</a> (shard %d, %d files). '
                'Credits and licences: NAVA &rarr; About &rarr; Credits, and <a href="manifest.json">manifest.json</a>. '
                'Takedown requests: <a href="https://github.com/%s/issues/new">open an issue on nava-music</a>.</p>'
                % (SHARD, owner, SHARD, len(files), SRC_REPO))
    ning = sum(1 for i in mine if i[4])
    print(f"shard {SHARD}: {len(files)} files ({ning} ingested), {total/1048576:.1f} MB of {BUDGET/1048576:.0f} MB; "
          f"{len(order)} in global list; shards in use {nshards if order else 0}; {len(later)} in later shards; "
          f"{len(missing)} missing in releases; {len(skipped)} skipped by policy")
    with open(os.environ.get("GITHUB_STEP_SUMMARY", os.devnull), "a") as f:
        f.write(f"### NAVA audio shard {SHARD}\n\n{len(files)} files ({ning} ingested), {total/1048576:.1f} MB / "
                f"{BUDGET/1048576:.0f} MB. Later shards: {len(later)} files. Missing in releases: {len(missing)}. "
                f"Skipped by policy: {len(skipped)}.\n")


def main():
    args = sys.argv[1:]
    if "--allocate" in args:
        prev = policy_file("allocation.json")
        alloc = cmd_allocate()
        if "--ensure-spare" in args:
            st = cmd_ensure_spare(alloc)
            with open(os.path.join(HERE, "spare-status.json"), "w") as f: json.dump(st, f)
            print("spare status:", json.dumps(st))
            dispatch_changed(changed_shards(prev, alloc))
    elif "--ensure-spare" in args:
        print(json.dumps(cmd_ensure_spare()))
    else:
        cmd_build()


if __name__ == "__main__":
    main()
