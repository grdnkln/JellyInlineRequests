# JellyInlineRequests

Puts titles that are not in the Jellyfin library into search results, and turns Play into a Seerr request.

The service sits behind Traefik. Search requests, and any request whose path or item id contains a stub id, go here. Everything else goes straight to Jellyfin.

When `MEILI_SEARCH=1`, a search asks Meilisearch and Seerr at the same time. Meilisearch returns library ids for movies, shows, episodes, people, and the other search rows. The shim then asks Jellyfin for those ids only, so the search term is not sent to Jellyfin. Each row is capped, and missing movies and shows from Seerr are inserted after the first library hits of that same kind.

A stub id starts with `a11e5ee7`. The rest of the id is the kind, the season, and the TMDB id, so the shim does not keep a database.

The details page carries Seerr metadata: tagline, parental rating, community rating, Rotten Tomatoes critic score, release date, tags, and links to IMDb, TMDB, TVDB, and the title homepage when those are available.

## Play

Opening a stub does not create a request. The request is sent when the client fetches the video. The response is a 30-second 1080p status video with the title and the Seerr status. Clients that can play H.264 get an MP4. Clients whose playback profile cannot play H.264 get a VP9 WebM. During a dry run the video is prepared when the details page opens, so Play does not wait on the first encode.

- Movies: Play requests the movie.
- Shows: Play on the series requests every season that is not already requested or available. Each season contains one item, `Request Season N`. Play on that season, or on that item, requests only that season.
- A user with no Seerr account is imported on that first Play, when `SEERR_IMPORT_USERS` is not `0`.
- If Seerr has no account for the Jellyfin user id, a new request is not sent and the status video says the request didn't go through. jellyfin2 uses this path, because its user ids are not the ids Seerr stores.
- A successful request thanks the viewer, says the download will start soon, and asks them to check back later for status updates.
- Play on a title or season that is already requested shows a Coming soon card with the request date, then the current Seerr status on the next line. The details blurb is one line with the same date and status. That lookup does not need a linked Seerr account.
- If the disk gate is closed, Play sends nothing. The status video shows the stuffed-server graphic and says requests are closed until a little room opens up.

## Environment

| Variable | Meaning |
| --- | --- |
| `JELLYFIN_URL` | Jellyfin base URL on the Docker network |
| `SEERR_URL` | Seerr base URL |
| `SEERR_API_KEY` | Seerr API key |
| `GATE_FILE` | Path to `seerr-gate.yml` |
| `REQUEST_DRY_RUN` | `1` shows the status video and sends nothing |
| `SEERR_IMPORT_USERS` | `0` skips creating a Seerr account when the Jellyfin user id is unknown |
| `CACHE_DIR` | Where generated videos are stored |
| `MEILI_SEARCH` | `1` searches Meilisearch directly and joins those library hits with Seerr results. Off by default, which keeps the Jellyfin search proxy |
| `MEILI_URL` | Meilisearch base URL. Used when `MEILI_SEARCH=1` |
| `MEILI_API_KEY` | Meilisearch key. `MEILI_MASTER_KEY` is accepted when this is unset |
| `MEILI_INDEX` | Index name. Defaults to `jellyfin` |
| `MEILI_SEARCH_LIMIT` | Largest result count requested from Meilisearch. Defaults to 800 |
| `MEILI_TYPE_LIMIT` | Largest number of hits returned for each search row or item type. Defaults to 20 |
| `MEILI_MATCHING_STRATEGY` | Meilisearch matching strategy. Defaults to `frequency` |
| `MEILI_MIN_SCORE` | Minimum ranking score, 0-100. Defaults to 50 |

## Tests

```
python -m pytest
```
