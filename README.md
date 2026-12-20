# vectozero-docker

[Vecto](https://github.com/damt-xyz/vecto) as a small HTTP service in Docker. Vecto turns raster logos, icons and other flat-colour art (PNG, JPG) into clean SVG: exact arcs for circles, straight lines stay straight, and each border between two colours is shared, so there are no gaps or halos.

This wrapper adds:

- **Automatic tuning.** It traces with several Vecto settings, renders each result back to pixels, scores it against your image (mean colour error plus a small penalty for extra nodes) and returns the best one.
- **Background removal.** The background area touching the image edge (and, if you want, enclosed areas of the same colour such as letter counters) is dropped, so the SVG is transparent.
- **Brand colour snapping.** You can pass a palette and every fill is snapped to the nearest colour in it.
- **One layer per colour.** SVG groups open as colour layers in Affinity, Illustrator and Inkscape.
- **Clean output.** Sizes are in px. WEBP and transparent PNG are accepted (flattened on white first).

Not affiliated with Vecto or its author. Vecto is Apache-2.0. The image downloads the official Linux release at build time and checks its SHA-256. "Vecto" is the original project's name, and its licence does not cover names or logos.

## Run

```sh
docker run -d --name vectozero -p 8080:8080 --read-only --tmpfs /tmp --cap-drop ALL \
  ghcr.io/bytecode-zero/vectozero-docker:latest
curl -s localhost:8080/health
curl -s --data-binary @logo.png -H 'Content-Type: image/png' 'localhost:8080/trace' -o logo.svg
```

See [compose.yaml](compose.yaml) for a hardened Compose service. The image is amd64 only, because Vecto publishes no Linux arm64 build.

## API

`GET /health` returns `{"ok": true, "vecto": "0.4.4"}`.

`POST /trace` takes the image as the raw request body, or as a multipart form with one file. It answers with `image/svg+xml`.

| Query | Values | Default | |
|---|---|---|---|
| `colors` | `auto`, `2`..`16` | `auto` | palette size |
| `max_colors` | `2`..`16` | `12` | cap for the automatic palette |
| `detail` | `auto`, `low`, `medium`, `high` | `auto` | `auto` tries all three and keeps the best |
| `style` | `auto`, `crisp`, `blended` | `auto` | `auto` tries Vecto's `auto` and `crisp` and keeps the best |
| `background` | `outer`, `all`, `keep` | `outer` | `outer` removes the background touching the edge; `all` also removes enclosed areas of that colour (letter holes) |
| `palette` | `#RRGGBB,#RRGGBB,...` | | snap every fill to the nearest of these colours |
| `layers` | `1`, `0` | `1` | one `<g>` per colour |

Response headers:

| Header | Meaning |
|---|---|
| `X-Palette` | the fills used |
| `X-Background-Removed` | the background colour that was dropped |
| `X-Settings` | the chosen detail, style, colours and image size |
| `X-Score` | mean colour error (CIE76) of the winner against the input |
| `X-Nodes` | the winner's node count |
| `X-Candidates` | every tried setting as `detail/style:error/nodes` |

Errors come back as JSON `{"error": "..."}`: 400 for bad input, 413 when the image is too large, 503 when the service is busy, 504 when tracing times out.

## Settings (environment)

| Var | Default | |
|---|---|---|
| `MAX_UPLOAD_MB` | 20 | largest accepted upload |
| `MAX_JOBS` | 2 | traces running at once; further requests wait up to 5 minutes |
| `MAX_SIDE` | 2400 | larger images are scaled down to this long side first |
| `RUN_TIMEOUT_SEC` | 120 | limit for each Vecto run |
| `NODE_PENALTY` | 0.15 | tuner: score added per doubling of nodes (higher means simpler results) |

## Tips for best results

- Give it the largest, cleanest source you have. Vecto reads anti-aliased edges itself, so do not upscale or blur the image first: in tests both made results worse.
- Pass the brand colours as `palette` when you know them. JPEG artefacts shift colours slightly, and snapping restores the exact values.
- Gradients, photos and very small text are not what Vecto is built for.

## Image tags

`latest` is built from `main`. Version tags (`v1.0.0` gives image tag `1.0.0`) are built from git tags. Every build first runs a smoke test with a read-only root, no capabilities and a non-root user.
