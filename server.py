"""vectozero: HTTP wrapper around the Vecto CLI (raster logo -> clean SVG) with automatic tuning.

POST /trace   body: the image (raw bytes, or multipart with one file part). PNG, JPEG or WEBP.
  query (all optional):
    colors      auto | 2..16           palette size (default auto)
    max_colors  2..16                  cap for the automatic palette (default 12)
    detail      auto | low | medium | high   auto = try all three, keep the best (default auto)
    style       auto | crisp | blended       auto = try Vecto's auto and crisp, keep the best (default auto)
    background  outer | all | keep     outer: drop the background area that touches the edge;
                                       all: also drop enclosed areas of that colour (letter counters);
                                       keep: leave it (default outer)
    palette     #RRGGBB,#RRGGBB,...    snap every fill to the nearest of these colours (brand colours)
    layers      1 | 0                  group paths into one layer per colour (default 1)
  answer: image/svg+xml. Headers: X-Palette, X-Settings, X-Score, X-Nodes, X-Candidates.
GET /health   {"ok": true, "vecto": "<version>"}

The tuner scores each candidate by rendering it back with `vecto render` and comparing it with the
input (mean CIE76 colour error), plus a small penalty per doubling of the node count.
"""
import io
import json
import math
import os
import re
import subprocess
import tempfile
import threading
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import numpy as np
from PIL import Image

VECTO = os.environ.get("VECTO_BIN", "/usr/local/bin/vecto")
PORT = int(os.environ.get("PORT", "8080"))
MAX_UPLOAD = int(float(os.environ.get("MAX_UPLOAD_MB") or 20) * 1024 * 1024)
MAX_JOBS = int(os.environ.get("MAX_JOBS") or 2)
MAX_SIDE = int(os.environ.get("MAX_SIDE") or 2400)          # longer images are scaled down first
RUN_TIMEOUT = int(os.environ.get("RUN_TIMEOUT_SEC") or 120)  # per Vecto run
NODE_PENALTY = float(os.environ.get("NODE_PENALTY") or 0.15)  # score units per doubling of nodes

SLOTS = threading.BoundedSemaphore(MAX_JOBS)
HEX = re.compile(r"^#?([0-9a-fA-F]{6})$")


class BadRequest(Exception):
    pass


def vecto_version():
    try:
        return subprocess.run([VECTO, "--version"], capture_output=True, text=True, timeout=20).stdout.strip().split()[-1]
    except Exception:
        return "unknown"


VERSION = vecto_version()


# ---------- colour helpers ----------
def srgb_to_lab(rgb):
    c = rgb.astype(np.float32) / 255.0
    c = np.where(c > 0.04045, ((c + 0.055) / 1.055) ** 2.4, c / 12.92)
    m = np.array([[0.4124, 0.3576, 0.1805], [0.2126, 0.7152, 0.0722], [0.0193, 0.1192, 0.9505]], np.float32)
    xyz = c @ m.T / np.array([0.95047, 1.0, 1.08883], np.float32)
    f = np.where(xyz > 0.008856, np.cbrt(xyz), 7.787 * xyz + 16 / 116)
    return np.stack([116 * f[..., 1] - 16, 500 * (f[..., 0] - f[..., 1]), 200 * (f[..., 1] - f[..., 2])], -1)


def hex_rgb(h):
    h = h.lstrip("#")
    return np.array([int(h[i:i + 2], 16) for i in (0, 2, 4)], np.uint8)


def nearest(hex_colour, choices):
    lab = srgb_to_lab(hex_rgb(hex_colour)[None])[0]
    labs = srgb_to_lab(np.array([hex_rgb(c) for c in choices]))
    return choices[int(np.argmin(np.linalg.norm(labs - lab, axis=1)))]


# ---------- input ----------
def read_image(body, ctype):
    data = body
    if ctype.startswith("multipart/"):
        msg = BytesParser(policy=email_policy).parsebytes(b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + body)
        parts = [p for p in msg.iter_parts() if p.get_filename() or p.get_content_type().startswith("image/")]
        if not parts:
            raise BadRequest("no file in the form")
        data = parts[0].get_payload(decode=True)
    if not data:
        raise BadRequest("empty body")
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
    except Exception:
        raise BadRequest("not a readable image (send PNG, JPEG or WEBP)")
    # transparent logos are flattened on white; the white outer area is removed again afterwards
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
        bg.alpha_composite(im)
        im = bg
    im = im.convert("RGB")
    if max(im.size) > MAX_SIDE:
        f = MAX_SIDE / max(im.size)
        im = im.resize((max(1, round(im.width * f)), max(1, round(im.height * f))), Image.LANCZOS)
    if min(im.size) < 8:
        raise BadRequest("image is too small")
    return im


def params(q):
    g = lambda k, d="": (q.get(k) or [d])[0].strip().lower()
    p = {}
    colors = g("colors", "auto")
    if colors != "auto":
        if not colors.isdigit() or not 2 <= int(colors) <= 16:
            raise BadRequest("colors must be auto or 2..16")
    p["colors"] = colors
    mc = g("max_colors", "12")
    if not mc.isdigit() or not 2 <= int(mc) <= 16:
        raise BadRequest("max_colors must be 2..16")
    p["max_colors"] = mc
    p["detail"] = g("detail", "auto")
    if p["detail"] not in ("auto", "low", "medium", "high"):
        raise BadRequest("detail must be auto, low, medium or high")
    p["style"] = g("style", "auto")
    if p["style"] not in ("auto", "crisp", "blended"):
        raise BadRequest("style must be auto, crisp or blended")
    p["background"] = g("background", "outer")
    if p["background"] not in ("outer", "all", "keep"):
        raise BadRequest("background must be outer, all or keep")
    pal = [c for c in re.split(r"[\s,;]+", (q.get("palette") or [""])[0].strip()) if c]
    bad = [c for c in pal if not HEX.match(c)]
    if bad:
        raise BadRequest(f"palette colours must be #RRGGBB (got {bad[0]})")
    p["palette"] = ["#" + HEX.match(c).group(1).upper() for c in pal][:16]
    p["layers"] = g("layers", "1") != "0"
    return p


# ---------- tracing and scoring ----------
def run(args, cwd):
    r = subprocess.run([VECTO] + args, cwd=cwd, capture_output=True, text=True, timeout=RUN_TIMEOUT)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or "vecto failed").strip()[-300:])
    return r.stdout


def score(svg_path, png_path, src_lab, cwd):
    run(["render", svg_path, "-o", png_path, "--scale", "1"], cwd)
    im = Image.open(png_path).convert("RGBA")
    bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
    bg.alpha_composite(im)
    out = np.asarray(bg.convert("RGB"))
    if out.shape[:2] != src_lab.shape[:2]:
        out = np.asarray(bg.convert("RGB").resize((src_lab.shape[1], src_lab.shape[0]), Image.LANCZOS))
    err = float(np.linalg.norm(srgb_to_lab(out) - src_lab, axis=2).mean())
    nodes = len(re.findall(r"[MLCZ]", open(svg_path).read()))
    return err + NODE_PENALTY * math.log2(max(nodes, 2)), err, nodes


def trace(im, p):
    details = ["low", "medium", "high"] if p["detail"] == "auto" else [p["detail"]]
    styles = ["auto", "crisp"] if p["style"] == "auto" else [p["style"]]
    with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR", "/tmp")) as tmp:
        src = os.path.join(tmp, "in.png")
        im.save(src)
        src_lab = srgb_to_lab(np.asarray(im))
        best, tried = None, []
        for d in details:
            for s in styles:
                out = os.path.join(tmp, f"{d}-{s}.svg")
                args = ["trace", src, "-o", out, "--detail", d, "--style", s, "--max-colors", p["max_colors"]]
                if p["colors"] != "auto":
                    args += ["--colors", p["colors"]]
                run(args, tmp)
                total, err, nodes = score(out, os.path.join(tmp, f"{d}-{s}.png"), src_lab, tmp)
                tried.append(f"{d}/{s}:{err:.2f}/{nodes}")
                if best is None or total < best[0]:
                    best = (total, err, nodes, d, s, open(out).read())
        return best, tried


# ---------- SVG clean-up ----------
PATH_RE = re.compile(r'<path\s+fill="(#[0-9a-fA-F]{6})"[^>]*?\sd="([^"]*)"\s*/>')


def touches_edge(d, w, h):
    nums = [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", d)]
    xs, ys = nums[0::2], nums[1::2]
    return bool(xs) and (min(xs) <= 0.5 or min(ys) <= 0.5 or max(xs) >= w - 0.5 or max(ys) >= h - 0.5)


def border_colour(im):
    a = np.asarray(im)
    edge = np.concatenate([a[0], a[-1], a[:, 0], a[:, -1]])
    vals, counts = np.unique(edge // 8, axis=0, return_counts=True)
    c = vals[counts.argmax()] * 8 + 4
    return "#%02X%02X%02X" % tuple(int(x) for x in c)


def finish(svg, im, p):
    w, h = im.size
    paths = [(m.group(1).upper(), m.group(2).strip()) for m in PATH_RE.finditer(svg)]
    if not paths:
        raise RuntimeError("vecto returned no paths")
    fills = sorted({f for f, _ in paths})
    removed = ""
    if p["background"] != "keep":
        bgc = nearest(border_colour(im), fills)
        removed = bgc
        keep = []
        for f, d in paths:
            if f == bgc and (p["background"] == "all" or touches_edge(d, w, h)):
                continue
            keep.append((f, d))
        paths = keep
    if p["palette"]:
        paths = [(nearest(f, p["palette"]), d) for f, d in paths]
    used = []
    for f, _ in paths:
        if f not in used:
            used.append(f)
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">']
    if p["layers"]:
        for i, f in enumerate(used, 1):
            out.append(f'<g id="colour-{i}-{f[1:]}" fill="{f}">')
            out += [f'<path d="{d}"/>' for g, d in paths if g == f]
            out.append("</g>")
    else:
        out += [f'<path fill="{f}" d="{d}"/>' for f, d in paths]
    out.append("</svg>")
    return "\n".join(out) + "\n", used, removed


# ---------- HTTP ----------
class Handler(BaseHTTPRequestHandler):
    server_version = "vectozero/1.0"

    def log_message(self, fmt, *args):
        print("%s %s" % (self.address_string(), fmt % args), flush=True)

    def send_json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if urlparse(self.path).path == "/health":
            return self.send_json(200, {"ok": True, "vecto": VERSION})
        self.send_json(404, {"error": "not found"})

    def do_POST(self):
        url = urlparse(self.path)
        if url.path != "/trace":
            return self.send_json(404, {"error": "not found"})
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_UPLOAD:
            return self.send_json(413, {"error": f"image larger than {MAX_UPLOAD // 1048576} MB"})
        body = self.rfile.read(n) if n else b""
        if not SLOTS.acquire(blocking=True, timeout=300):
            return self.send_json(503, {"error": "busy, try again"})
        try:
            p = params(parse_qs(url.query))
            im = read_image(body, self.headers.get("Content-Type", ""))
            (total, err, nodes, d, s, svg), tried = trace(im, p)
            svg, used, removed = finish(svg, im, p)
        except BadRequest as e:
            return self.send_json(400, {"error": str(e)})
        except subprocess.TimeoutExpired:
            return self.send_json(504, {"error": "tracing took too long"})
        except Exception as e:  # noqa: BLE001
            return self.send_json(500, {"error": f"trace failed: {e}"[:300]})
        finally:
            SLOTS.release()
        data = svg.encode()
        self.send_response(200)
        self.send_header("Content-Type", "image/svg+xml")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition", 'attachment; filename="logo.svg"')
        self.send_header("X-Palette", ",".join(used))
        self.send_header("X-Background-Removed", removed)
        self.send_header("X-Settings", f"detail={d};style={s};colors={p['colors']};size={im.width}x{im.height}")
        self.send_header("X-Score", f"{err:.3f}")
        self.send_header("X-Nodes", str(nodes))
        self.send_header("X-Candidates", ",".join(tried))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    print(f"vectozero on :{PORT}, vecto {VERSION}, max {MAX_JOBS} jobs", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
