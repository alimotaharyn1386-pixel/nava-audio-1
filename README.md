# nava-audio-1

Audio shard 1 for [NAVA](https://alimotaharyn1386-pixel.github.io/nava-music/) ([source](https://github.com/alimotaharyn1386-pixel/nava-music)).

**What it is.** A same-origin copy of the open-licence (Creative Commons) tracks that NAVA already mirrors to
[nava-music's GitHub Releases](https://github.com/alimotaharyn1386-pixel/nava-music/releases). Served from
`https://alimotaharyn1386-pixel.github.io/nava-audio-1/<file>.mp3`, the same origin as the player, so the
equaliser and visualiser work (and offline save, where the source allows it). If a file is missing here, the player
falls back to the Releases copy.

**Jamendo files (pending permission).** The 211 Jamendo tracks copied before 2026-12-14 are served unchanged and
flagged `pending-jamendo-permission` in `manifest.json`: no offline save and no new Jamendo copies until Jamendo
gives written permission (its API terms rule out apps designed for caching or offline access).

**New open tracks (`ingest.yml`).** Once a day `tools/ingest.py` takes up to 25 new tracks (first batch capped at
200) from the public APIs of Wikimedia Commons, the Internet Archive (netlabels, the Live Music Archive and opensource_audio,
only items whose metadata carries a Creative Commons or public-domain licence), Incompetech (CC BY 4.0) and ccMixter
(only remixes whose every source is a Creative Commons upload on ccMixter). NonCommercial tracks are marked `nc` and used
only while NAVA stays non-commercial. Sources and licences are
gated by [`data/sources.json`](data/sources.json) and [`data/blocklist.json`](data/blocklist.json); Audius and
new Jamendo tracks are stream-only (played through their official APIs, never copied); SoundCloud, Pixabay, Udio,
bulk Freesound and FMA scraping are never used. Each track gets a licence and
attribution record in [`data/ingest.json`](data/ingest.json); the files are stored in this repo's Releases
(`ingest-N`), not in git. See [`INGEST-DESIGN.md`](INGEST-DESIGN.md).

**How it updates.** `.github/workflows/deploy.yml` runs every 6 hours (`47 */6 * * *`, after the NAVA catalogue bot)
and on demand. `tools/build_shard.py` reads NAVA's catalogue, takes the mirrored files in catalogue order up to
950 MB, downloads them from the Releases, verifies size and SHA-256, and deploys them to GitHub Pages together with
`manifest.json` (file → id, size, sha256, Releases URL). No audio is committed to git. Which shard serves a track is decided once, in nava-audio-1, by `tools/build_shard.py --allocate` and kept in
[`data/allocation.json`](data/allocation.json) (sticky: a track never moves; new tracks fill the active shard up
to 950 MB, then spill into the next). One empty spare shard is always kept ready; when the spare starts being used,
the workflow creates `nava-audio-<N+1>` with Pages (needs the `NAVA_SHARD_TOKEN` secret, see below) or opens
"Audio shard N+1 needed" on nava-music. The combined index **https://alimotaharyn1386-pixel.github.io/nava-audio-1/shards.json**
(track id → shard base URL and file name) is regenerated on every deploy of this repo.

**`NAVA_SHARD_TOKEN` (optional secret, this repo).** A fine-grained token with, on all repositories: Administration,
Contents, Workflows, Pages and Actions read/write, plus Issues write on nava-music. Without it the allocator still
works; only the creation of the next spare repo falls back to an issue (opened by nava-music's
`audio-shard-watch.yml` from `shards.json` `needsRepo`).

**Licences and attribution.** Every file keeps the licence it was published under. Title, artist, licence and a
link to the original page are shown in NAVA (About → Credits) and stored in
[`data/catalog.js`](https://github.com/alimotaharyn1386-pixel/nava-music/blob/main/data/catalog.js). Tracks whose
licence allows changes were re-encoded to 64 kbps MP3 (a technical change, noted in the credit line);
NoDerivatives tracks are byte-for-byte copies. Only sources whose NAVA policy is `mirror` are copied
(Audius, for example, is stream-only and never mirrored).

**Takedown / copyright.** Rights holders: please open an issue on
[nava-music](https://github.com/alimotaharyn1386-pixel/nava-music/issues/new) with the track, its URL and your
contact details. The track is hidden from NAVA (blocklist) and drops out of this shard on the next run.
