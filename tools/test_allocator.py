"""Dry run of the shard allocator with simulated sizes (no repo is created, nothing is written to GitHub).
Starts from the live shard-1 manifest (real ids and sizes), adds simulated 64 kbps tracks until shard 1 spills into
shard 2, and runs --ensure-spare in DRY_RUN mode, with and without a NAVA_SHARD_TOKEN.
usage: python3 tools/test_allocator.py   (needs network only for the live manifest and the repo-exists checks)"""
import json, os, sys, urllib.request
os.environ.setdefault("GITHUB_REPOSITORY", "alimotaharyn1386-pixel/nava-audio-1")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_shard as B
os.environ["SHARD_GROWTH"] = "on"   # sections A-D2 test the old growth path

budget = B.BUDGET
man = json.loads(urllib.request.urlopen(B.shard_base(1) + "manifest.json", timeout=60).read())
items = [(e["id"], f, e["size"]) for f, e in man["files"].items()]
print(f"== A. bootstrap from live shard 1: {len(items)} tracks, {sum(i[2] for i in items):,} B, budget {budget:,} B")
a1, log = B.allocate(items, None, budget)
print("   shards:", [(s["n"], s["count"], s["bytes"], s["state"]) for s in a1["shards"]], "| active", a1["active"], "spare", a1["spare"])
assert all(v["shard"] == 1 for v in a1["tracks"].values())
a1b, _ = B.allocate(items, a1, budget)
print("   re-run with same input -> changed shards:", B.changed_shards(a1, a1b) or "none")
os.environ.pop("NAVA_SHARD_TOKEN", None); os.environ["DRY_RUN"] = "1"
print("   ensure-spare:", json.dumps(B.cmd_ensure_spare(a1)))

sim = [(f"sim-{k:03d}", f"sim-{k:03d}.mp3", 2_600_000) for k in range(120)]
print(f"\n== B. add {len(sim)} simulated ingest tracks of 2,600,000 B each")
a2, log = B.allocate(items + sim, a1, budget)
for line in log:
    if "spill" in line or line.startswith(("sim-000 ", "sim-119 ")) : print("  ", line)
first2 = next(k for k, v in a2["tracks"].items() if v["shard"] == 2)
print("   first track in shard 2:", first2)
print("   shards:", [(s["n"], s["count"], s["bytes"], s["state"]) for s in a2["shards"]], "| active", a2["active"], "spare", a2["spare"])
assert all(a2["tracks"][i[0]]["shard"] == 1 for i in items)          # sticky: nothing old moved
assert all(s["bytes"] <= budget for s in a2["shards"])
assert len(a2["tracks"]) == len(items) + len(sim)                     # each id exactly once (dict keys)
print("   changed shards (to redeploy):", B.changed_shards(a1, a2))
idx = B.shards_index(a2, None)
print("   shards.json sample:", {k: idx["tracks"][k] for k in [items[0][0], "sim-000", first2]})

print("\n== C. spare shard 2 is now in use -> ensure-spare for shard 3 (DRY_RUN, with a token)")
os.environ["NAVA_SHARD_TOKEN"] = "dummy-not-used-in-dry-run"
print("   result:", json.dumps(B.cmd_ensure_spare(a2)))
print("\n== D. same, but no NAVA_SHARD_TOKEN secret (real workflow behaviour today)")
os.environ.pop("NAVA_SHARD_TOKEN"); os.environ.pop("DRY_RUN")
print("   result:", json.dumps(B.cmd_ensure_spare(a2)))

print("\n== D2. token that can create repos but lacks Pages write (like the vault token github-nava today)")
os.environ["NAVA_SHARD_TOKEN"] = "dummy-not-used-in-dry-run"; os.environ["DRY_RUN"] = "1"
_w = B.GH.write
def fake(self, method, path, body=None):
    if path.endswith("/pages"):
        print(f"SIMULATED {method} {path} -> 403 Resource not accessible by personal access token (accepted: pages=write,administration=write)")
        return 403, {"message": "Resource not accessible by personal access token", "_accepted": "pages=write,administration=write"}
    return _w(self, method, path, body)
B.GH.write = fake
r = B.cmd_ensure_spare(a2)
B.GH.write = _w
os.environ.pop("NAVA_SHARD_TOKEN"); os.environ.pop("DRY_RUN")
print("   result:", json.dumps(r))

print("\n== E. stickiness: blocklist one shard-1 track, add 3 more; no track moves, no backfill into shard 1")
gone = items[5][0]
a3, log = B.allocate([i for i in items if i[0] != gone] + sim + [(f"sim-x{k}", f"sim-x{k}.mp3", 1_000_000) for k in range(3)], a2, budget)
moved = [k for k in a2["tracks"] if k in a3["tracks"] and a3["tracks"][k]["shard"] != a2["tracks"][k]["shard"]]
print(f"   retired: {gone} (kept in 'retired', shard {a3['retired'][gone]['shard']}); moved: {moved or 'none'}; new:",
      {k: a3['tracks'][k]['shard'] for k in a3['tracks'] if k.startswith('sim-x')})
assert not moved
a4, _ = B.allocate(items + sim, a3, budget)
print(f"   blocklist lifted -> {gone} back in shard {a4['tracks'][gone]['shard']}")
print("\nall assertions passed")

print("\n== F. (2026-12-27) only shards 1..2 exist: nothing is placed above max_shard; extras are unplaced")
big = items + [(f"cap-{k:04d}", f"cap-{k:04d}.mp3", 3_000_000) for k in range(800)]
a5, log = B.allocate(big, a1, budget, max_shard=2)
assert max(v["shard"] for v in a5["tracks"].values()) <= 2
assert a5["active"] <= 2 and len(a5["tracks"]) + len(a5["unplaced"]) == len(big)
assert all(a5["tracks"][i[0]]["shard"] == 1 for i in items)            # sticky still holds
spilled, _ = B.allocate(big, None, budget)                              # old behaviour (no cap) for comparison
a6, _ = B.allocate(big, spilled, budget, max_shard=2)                   # an allocation that already spilled is pulled back
assert max(v["shard"] for v in a6["tracks"].values()) <= 2
print("   capped:", [(s["n"], s["count"], s["state"]) for s in a5["shards"]], "| unplaced", len(a5["unplaced"]))
idx = B.shards_index(a5, None, {1: {i[0] for i in items}})              # shard 2 serves nothing yet
assert all(v == B.shard_base(1) for v in idx["tracks"].values())
print("   shards.json publishes only served tracks:", len(idx["tracks"]))
print("\nall allocator checks passed")

print("\n== G. (2026-12-27) default SHARD_GROWTH off: ensure-spare requests no repo and no issue")
os.environ.pop("SHARD_GROWTH"); os.environ.pop("NAVA_SHARD_TOKEN", None)
r = B.cmd_ensure_spare(a5)
assert r["action"] == "growth-off" and r["needsRepo"] is None and "issue" not in r, r
print("   result:", json.dumps(r))
print("\nall growth-off checks passed")
