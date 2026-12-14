# NAVA audio store: ingestion design (prepared 2026-12-14, not yet deployed)

Status: blocked at repo creation. The PAT `github-nava` returns 403 "Resource not accessible by personal access token"
on `POST /user/repos`. Nothing has been created on GitHub. The files here are ready to push the moment the
permission exists.

## Findings that shape the design
- The current Releases mirror (nava-music `audio-1`) has 211 files, 651 MB. **All 211 are Jamendo (`jm-*`).**
  There are no Wikimedia or NAVA-sketch files in Releases. The classics and sketches are served from the
  nava-music Pages site itself, which is already same-origin.
- Jamendo API terms (2013-09-17): an app "must not be designed for caching or offline access". So the existing 211
  files go in `sources.json` as `jamendo: mode "mirror-frozen", needsPermission "pending-email"`. No new Jamendo
  mirrors, and offline save stays off for them until Jamendo replies. They can still be served from nava-audio-1
  for EQ (same file, same distribution as Releases today); Ali can turn that off with one flag.
- Shard planning, tested locally (`tools/build_shard.py`, budget 950 MB): today's mirror fits in 1 shard
  (651 MB), so nava-audio-2 is not needed for step 1. With ~200 new 64 kbps tracks (~2 MB each, about 400 MB) the
  total is about 1.05 GB, so **the first ingest batch would spill into nava-audio-2**.

## Repos
- `nava-audio-1`, `-2`, ...: public, Pages `build_type=workflow`, each with the same `deploy.yml`. The shard
  number comes from the repo name. Each deploys the slice of the global ordered list (catalogue order, then
  ingest order) that fits its 950 MB budget.
- Ingest store: a GitHub Release `ingest-N` in **nava-audio-1** holds the transcoded new tracks (binary store,
  not git). `data/ingest.json` (git, small) holds the per-track licence/attribution record (REPORT §7.4 schema).
  This keeps nava-music's main and its catalogue workflow untouched.

## Workflow `ingest.yml` (nava-audio-1), cron `37 3 * * *` daily + workflow_dispatch
1. Load the policy (`sources.json`, same content as nava-music `data/sources.json`). Only `mode: "mirror"` sources run.
2. Adapters, public APIs, no keys:
   - **Wikimedia Commons**: API `list=categorymembers` / `generator=search` on audio files (ogg/flac/wav/mp3) in music
     categories; `prop=imageinfo&iiprop=url|size|extmetadata`; keep LicenseShortName in {CC BY, CC BY-SA, CC0, PD}.
   - **Internet Archive**: `advancedsearch.php` `collection:(netlabels OR opensource_audio) AND mediatype:audio`,
     `licenseurl` must match creativecommons.org (by, by-sa, by-nc, by-nc-sa, by-nd, by-nc-nd, zero, publicdomain);
     skip items without licenseurl and `etree`/stream-only collections; take the first VBR MP3/OGG per track via `/metadata/<id>`.
   - **Incompetech**: CC BY 4.0 catalogue (`incompetech.com/music/royalty-free/pieces.json`), attribution
     "{title} Kevin MacLeod (incompetech.com), CC BY 4.0".
   - **FMA**: only tracks with CC licence metadata on the track page; skip anything without it.
   - **ccMixter**: `ccmixter.org/api/query?f=json&lic=by,by-sa,by-nc,...`, keep only if every remix parent
     (`upload_extra.remix_parents`) is CC. Off in the first batch.
   - Never: Audius, SoundCloud, Pixabay, Udio, Freesound bulk (`mode` stream/none). New Jamendo: never.
3. Licence gate: licence code from the source metadata, normalised; reject when missing, not on the source
   whitelist, or "all rights reserved". Also apply nava-music `data/blocklist.json` and the taxonomy filters.
4. Transcode with ffmpeg in Actions: non-ND → 64 kbps stereo MP3 with title/artist/licence tags; ND → byte copy
   (the original format is kept, only if browsers can play it).
5. Write `data/ingest.json` record per track (id `wc-`, `ia-`, `im-`, `fma-`, `ccm-`; TASL credits; licence url;
   `modified: "transcoded to 64 kbps MP3"`; sha256; source page; fetchedAt; termsChecked). Upload the file to Release `ingest-N`.
6. Caps: `INGEST_MAX_PER_RUN=25`, `INGEST_MAX_TOTAL_FIRST_BATCH=200`, round-robin across sources. Then trigger `deploy.yml`.
7. The `deploy.yml` of every shard then includes ingest files after catalogue files, and writes the records into
   `manifest.json` (`files[name].track`) so the player can list them.

## Player (nava-music fix branch)
- Reads `/nava-audio-N/manifest.json` (same origin, N = 1.. until 404). Mirrored catalogue tracks: `src` = shard
  URL, fallback = Releases URL. Ingested tracks: added to the catalogue with credits, licence, `vpn:false`, and
  `offline` from the source policy.

## What needs Ali (once)
- A token that can create repos (see the report), or create `nava-audio-1` (and later `nava-audio-2`) himself as
  empty public repos. After that everything runs in Actions.
