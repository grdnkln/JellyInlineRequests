(Note that this whole thing was vibe coded and intended for my own personal media server stack. It may or may not be suitable for yours)

# JellyInlineRequests

JellyInlineRequests is a small HTTP service that sits in front of Jellyfin. It replaces Jellyfin's native search by intercepting search results when people search for movies or shows in the native Jellyfin UI, and injects suggestions from Seerr to request new content that isn't in the library.

This lets a person search for a movie or show that is not in the library, open it like a normal Jellyfin item, and press "Play" and it gets requested in Seerr. Since the items are injected into the Library it works in any native Jellyfin client even non-WebUI clients like Roku or Android TV. No manipulation of the front-end HTML, no need for users to remember the Seerr URL or create a login. It imports existing Jellyfin users into Seerr that aren't present in Seerr automatically.

The end result is that search results include Seerr suggestions with an offer to request the item. 


## MeiliSearch integration / search replacement

In addition to injecting Seerr requests into the results, the project also completely replaces Jellyfin's slow SQL search by querying MeiliSearch directly, replacing Jellyfin search functionality. It overrides the client's 800-item limit with much smaller 20 item search results. 

This greatly speeds up search results.

The container expects to be provided with an already populated and indexed MeiliSearch container. It doesn't populate MeiliSearch itself. YOu need to be running the [Shadowghost jellyfin-plugin-meilisearch plugin](https://github.com/Shadowghost/jellyfin-plugin-meilisearch) which handles the indexing, and then this container intercepts and replaces the search functionality.

The container implements this search replacement in a similar way to the legacy [Dominik's JellySearch](https://gitlab.com/DomiStyle/jellysearch).

This is a stop-gap measure because currently Jellyfin has a bug where the slow native SQL searches still run even when you're using a third party Search Provider, which makes the jellyfin-plugin-meilisearch plugin too slow. See [Jellyfin issue 18669](https://github.com/jellyfin/jellyfin/issues/18669). One day when this is fixed, this meilisearch interception can be removed and the container can just send search requests directly to Jellyfin upstream and insert the Seer results into it. 

For now, the container handles all search functionality and completely replaces Jellyfin, but you still need the jellyfin-plugin-meilisearch plugin installed to maintain and updated the Meilisearch index on this container's behalf.

## Similar alternatives

Other alternative and adjacent projects that are similar or related to this one:

  - [Dominik's JellySearch](https://gitlab.com/DomiStyle/jellysearch)
  - [Shadowghost's jellyfin-plugin-meilisearch plugin](https://github.com/Shadowghost/jellyfin-plugin-meilisearch)
  - [arnesacnussem's jellyfin-plugin-meilisearch](https://github.com/arnesacnussem/jellyfin-plugin-meilisearch)
  - [kinggeroges12's JellyBridge](https://github.com/kinggeorges12/JellyBridge)


## Why it exists

Jellyfin search only returns titles that are already in the library. Seerr can request the missing title, but that happens in a different site. TV clients such as Roku, webOS, Android TV, and Fire TV have no practical way to leave playback, open Seerr, and come back.

This service closes that gap inside the clients people already use. A missing movie or show appears in the same search results as the library. Opening it shows a details page. Play sends the Seerr request and plays a short status video that says what happened.

It was built for a Jellyfin library that already uses Seerr for requests, and a disk gate that closes new requests when free space is low. The same rules Seerr and that gate already enforce still apply.

## What it does

Traefik sends this container two kinds of traffic:

- Searches, identified by a `searchTerm` query parameter.
- Any request whose path or item id contains a stub id. Stub ids start with `a11e5ee7`.

Every other Jellyfin request goes straight to Jellyfin.

For a search, the service returns library hits and then adds a few missing movies and shows from Seerr. Those extra results are stubs: Jellyfin-shaped items that do not exist in the library. The client can open them, show posters, and offer Play.

Play is what creates the request. Opening the details page leaves Seerr unchanged. The client asks for the video, the service submits the Seerr request if one is needed, and the response is a 30-second 1080p status clip.

- A movie Play requests that movie.
- A series Play requests every season that is not already requested or available.
- A season Play, or Play on that season's single item, requests only that season.

A title that is already requested stays visible. Its poster says `Coming soon!`, and Play shows the request date and the current Seerr download status. If the disk gate is closed, Play sends nothing and the status video says the server is full.

## How a request moves through the system

```text
Jellyfin client
    |
    v
Traefik  -- search or stub id -->  JellyInlineRequests
    |                                      |
    |                                      +--> Meilisearch or Jellyfin, for library hits
    |                                      +--> Seerr, for missing titles and request status
    |                                      +--> Jellyfin, to hydrate ids and check the user
    |
    +-- everything else ---------------->  Jellyfin
```

Library search has two modes:

- With `MEILI_SEARCH=1`, the service queries Meilisearch itself, then asks Jellyfin for those item ids. The search term is not sent to Jellyfin. This is the fast path, and it matches the index maintained by the Jellyfin Meilisearch plugin.
- With `MEILI_SEARCH` unset, the service forwards the search to Jellyfin and adds Seerr stubs to Jellyfin's response.

If a direct Meilisearch search fails, the service falls back to the Jellyfin search proxy.

## Deployment requirements

A proficient operator needs these pieces in place. The exact compose file is an environment choice; the requirements are not.

- Jellyfin 12 or another Jellyfin that speaks the same item, image, playback, and search APIs the clients already use. The service copies the caller's Jellyfin token on proxied and hydration requests, so Jellyfin remains the permission check.
- Seerr, reachable from the container, with an API key. Seerr must be connected to the same Jellyfin server whose user ids the clients present. A request is made as the Seerr account linked to that Jellyfin user id. If Seerr has no account for the id, the service can import that user on the first Play. An id from a different Jellyfin server will not link, and the request fails without creating a usable Seerr account.
- Traefik, or an equivalent reverse proxy, in front of Jellyfin. The JellyInlineRequests router must have a higher priority than the Jellyfin router. It must match search requests and every stub-id request the clients send, including the several query-key spellings Jellyfin clients use (`Ids`, `SeriesId`, `SeasonId`, `ParentId`, and the rest). Traefik's `QueryRegexp` matches a parameter name, not a regular expression, so each spelling is listed separately. Traffic that matches neither rule must continue to Jellyfin.
- The container and Jellyfin, Seerr, and optionally Meilisearch, on a network where the configured URLs resolve. The process listens on port 8080 and runs as uid 1000.
- The Seerr disk-gate file mounted read-only. Requests are allowed only when the first line is `# seerr-disk-gate state=open`. A missing or unreadable file is treated as closed.
- Outbound HTTPS from the container to `image.tmdb.org`, for posters and backdrops. The image includes ffmpeg and DejaVu fonts, which are used to draw posters and encode the status video.
- For the Meilisearch path: a Meilisearch index written by the Jellyfin Meilisearch plugin, with the same index name, matching strategy, and minimum score the plugin uses. The service reads that index. It does not build or update it. The plugin's optional semantic search does not affect this path: the plugin embeds queries inside Jellyfin, and this service sends keyword searches only.

The image is built from this repository. A release tag is the usual deploy pin. `GET /health` returns `ok`.

## Search

A search is eligible for Seerr stubs only when all of these are true:

- The path is `/Items` or `/Users/{id}/Items`.
- The request is the first page.
- There is no `parentId`.
- The requested types include Movie or Series.

People, episode-only, and Videos-row searches do not get stubs. The Videos row is a separate client request that excludes movies; treating a missing include list as movies and shows duplicated every suggestion there.

Seerr is asked once, for page 1. That page is 20 mixed movie, show, and person results. The page size is fixed by Seerr. From that page the service keeps a result when it is a movie or show, the client asked for that type, it is not adult, Seerr does not already mark it partially available or available, and it is not on the Seerr blocklist. At most 5 movies and 5 shows are kept, in Seerr's order. A stub whose TMDB id is already on a hydrated library item is dropped.

The kept cards are inserted after the first 10 library movies, or the first 10 library shows. If that kind has fewer than 10 library hits, its stubs are appended. Movies and shows are inserted separately because the web client splits one result list into those two rows.

Seerr's first page is a mixed ranking. A query whose first page is mostly shows can therefore add show stubs and no movie stubs, even when a later Seerr page has a missing movie. The reverse happens for a movie-heavy page. The service does not walk further Seerr pages.

On the Meilisearch path, each search row is capped. The browser asks for as many as 800 items in the main search and 100 in the People, Videos, and Studios rows. Hydrating that many ids made search slow, so each requested type is limited, 20 by default. A mixed search issues one Meilisearch query per requested type, because a single mixed query can fill its limit with episodes before the later movies and shows appear. Hits are then merged by ranking score. The index stores only ids and item types, so every hit is hydrated from Jellyfin. Hydration is split into chunks of 100 ids, because Jellyfin rejects one ids URL once it gets too long. Results the user is not allowed to see drop out during that Jellyfin lookup.

## Stub items

A stub id is the only state the service keeps for a title. It is 32 hex characters: the prefix `a11e5ee7`, a kind, a season, the TMDB id, and 12 zero digits. The kinds are movie, series, season, and episode. The service can rebuild the item from the id by asking Seerr for that TMDB title. There is no local database of requests.

The details page is filled from Seerr: overview, year, tagline, parental rating, community rating, Rotten Tomatoes critic score, release date, genres, tags, and links to IMDb, TMDB, TVDB, Rotten Tomatoes, and the title homepage when Seerr has them. The overview starts with a short request notice. Posters are the TMDB image, dimmed, with `Request me!` or `Coming soon!` in the center.

A stub show lists its real seasons and skips specials. Each season contains one item, named `Request Season N`. The episode list returns only that one item. A full episode list would let autoplay walk into the next season and request it. Next Up and Upcoming for a stub series return an empty list. Jellyfin would otherwise ignore the unknown series id and return the user's real Next Up row, and Android TV asks for Upcoming with the stub series as the parent. Genre and studio entries include an id, because the Android TV SDK rejects a name-only GenreItems or Studios object and the details page then fails to load. Stub JSON follows the same item shape Jellyfin returns: unset fields are omitted, list responses include `StartIndex`, and a playable movie or episode includes the media-source fields clients read before playback.

Some clients open a details page only if the extra Jellyfin routes succeed. Ancestors, special features, local trailers, and similar routes therefore return the empty shape that client expects. The web client throws if one of those routes returns an object where it expects an array.

## Play and the status video

The request is sent when the client fetches `/Videos/{stub id}/stream`. Range requests, seeks, and a second Play do not submit the same request again. The in-memory submitted set covers repeats inside this process. Seerr's own status covers repeats after a restart.

Before submitting, the service checks, in order: whether the title or season is already available or already requested, whether this is a dry run, whether the disk gate is open, whether the Jellyfin token identifies a user, and whether that user has a Seerr account. A failed request returns the status video with a short error. It does not fall back to the Seerr admin account.

The web client puts the access token on the stream URL. Android TV does not. Its player requests `/Videos/{id}/stream` with no `Authorization` header and no `api_key`, because Jellyfin itself serves library streams without checking either. PlaybackInfo therefore returns a short-lived ticket as the media source `ETag`. Android TV copies that value into the stream URL as `tag`, and Play uses the ticket when the stream request has no token. The ticket is bound to that stub id and expires after ten minutes.

The status video is a still 1080p card with the title and the result. Clients that can play H.264 get an MP4. Clients whose playback profile cannot play H.264 get a VP9 WebM. The Android Jellyfin app also requires a complete PlaybackInfo document; missing stream fields make that app wait forever without starting playback. When the gate is closed or a dry run is on, the details page starts encoding the video early, so Play does not wait on the first encode. A successful new request cannot be pre-encoded, because the wording depends on the Seerr response.

Coming-soon text uses the Seerr request date and the current download state. The details page uses one line. The video uses the same facts on two lines. Season status is tracked separately from the show, because Seerr can mark a show as processing after only one season was requested.

## Environment

| Variable | Meaning |
| --- | --- |
| `JELLYFIN_URL` | Jellyfin base URL on the container network. Defaults to `http://jellyfin:8096`. |
| `SEERR_URL` | Seerr base URL. Defaults to `http://seerr:5055`. |
| `SEERR_API_KEY` | Seerr API key. Required. |
| `GATE_FILE` | Path to the disk-gate file. Defaults to `/gate/seerr-gate.yml`. |
| `REQUEST_DRY_RUN` | `1` draws the status video and sends no Seerr request. |
| `SEERR_IMPORT_USERS` | `0` skips importing a Jellyfin user into Seerr. The default imports on the first Play. |
| `CACHE_DIR` | Directory for encoded status videos. Defaults to `/tmp/jellyinlinerequests`. |
| `JELLYFIN_SERVER_ID` | Optional Jellyfin server id for stub items. Looked up from Jellyfin when unset. |
| `PORT` | Listen port. Defaults to 8080. |
| `MEILI_SEARCH` | `1` searches Meilisearch directly. Any other value keeps the Jellyfin search proxy. |
| `MEILI_URL` | Meilisearch base URL. Defaults to `http://meilisearch2:7700`. Set this to the index that belongs to the Jellyfin server in `JELLYFIN_URL`. |
| `MEILI_API_KEY` | Meilisearch key. `MEILI_MASTER_KEY` is used when this is unset. Direct search stays off unless a key is present. |
| `MEILI_INDEX` | Index name. Defaults to `jellyfin`. |
| `MEILI_SEARCH_LIMIT` | Upper bound taken from the client's search limit. Defaults to 800. |
| `MEILI_TYPE_LIMIT` | Maximum hits returned for each search row or item type. Defaults to 20. |
| `MEILI_MATCHING_STRATEGY` | Meilisearch matching strategy. Defaults to `frequency`, matching the plugin default. |
| `MEILI_MIN_SCORE` | Minimum ranking score, 0-100. Defaults to 50, matching the plugin default. |

Seerr search and blocklist calls time out after 1.5 seconds. A slow or failed Seerr search leaves the library results in place and adds no stubs. Search results and Seerr details are cached in memory for 20 seconds, because one client search sends many requests for the same term.

## Source layout

- `jellyinlinerequests/app.py` is the HTTP service: routing, search, stub responses, and Play.
- `jellyinlinerequests/meili.py` turns a Jellyfin search request into Meilisearch filters and limits.
- `jellyinlinerequests/ids.py` builds and parses stub ids.
- `jellyinlinerequests/render.py` draws posters and encodes the status video.
- `jellyinlinerequests/gate.py` reads the disk-gate file.

## Tests

```
python -m pytest
```

The tests use a fake Jellyfin, Seerr, and Meilisearch. They cover search merging, stub ids, Play rules, client-specific response shapes, and the closed gate.
