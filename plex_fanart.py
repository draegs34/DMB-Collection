#!/usr/bin/env python3
"""
DMB Plex Fan Art — use the community cover art from dmbcoverart.weebly.com as
Plex album covers, in place of the generated sunburst covers.

Only Plex changes: images are uploaded to Plex; nothing is written into the
recording folders, so your files and checksums are untouched.

Only albums that currently have a generated sunburst cover (from plex_covers.py)
are changed. Real artwork (nugs etc.) is never touched. Shows the site has no
art for keep their sunburst cover. The fan art is used as-is, with no badge
(--badge adds the gold "I WAS THERE" badge to shows you attended).

Polite to the site: one request every 15 seconds, an identifiable User-Agent,
and everything downloaded is cached in fanart_cache/ so nothing is fetched twice.
If the site ever answers 403/429/503 the script stops immediately.

Usage (on the iMac, in the Dashboard Page folder):
  python3 plex_fanart.py --index
        Read the site's year pages (≈36 pages, ~9 min) and report how many of
        your shows have art. Nothing changes in Plex.
  python3 plex_fanart.py --limit 25
        PILOT DRY RUN: pick 25 shows (incl. some you attended), download their
        art, and save previews to fanart_samples/. Nothing changes in Plex.
  python3 plex_fanart.py --limit 25 --apply
        Upload those 25 to Plex (+ undo file).
  python3 plex_fanart.py --apply
        Every show with art (slow on purpose: ~15 s per show; safe to stop
        with Ctrl-C and rerun — it picks up where it left off).
  python3 plex_fanart.py --undo plex_fanart_undo_YYYYmmdd-HHMMSS.json
        Put the sunburst covers back.
  python3 plex_fanart.py --fix-covers [--apply]
        Redo only shows where the site has a file named as the front cover but
        a different image was used. Without --apply it saves old | new
        comparisons to fanart_fix_samples/.
  --dates 2003-12-22,1996-07-04   only these show dates
  --badge                          add the "I WAS THERE" badge to attended shows
  --refresh                        re-read the site's year pages

Deps: pip3 install requests pillow
"""

import argparse, io, json, math, re, sys, time
from collections import defaultdict
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import plex_titles as pt
import plex_covers as pc

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps

SITE    = "https://dmbcoverart.weebly.com/"
UA      = "DMB-Collection/3.0 (+mailto:JamesDraeger@gmail.com)"
DELAY   = 15                                  # seconds between requests to the site
CACHE   = HERE / "fanart_cache"
PAGES   = CACHE / "pages"
IMAGES  = CACHE / "images"
INDEX   = HERE / "fanart_index.json"
SAMPLES = HERE / "fanart_samples"
W       = pc.W
DATE_RE = re.compile(r"((?:19|20)\d{2})[-./](\d{1,2})[-./](\d{1,2})")


# ── Polite fetching ──────────────────────────────────────────────────────────
_last = [0.0]
def polite_get(url):
    wait = DELAY - (time.time() - _last[0])
    if wait > 0:
        time.sleep(wait)
    _last[0] = time.time()
    r = pt.requests.get(url, headers={"User-Agent": UA}, timeout=60)
    if r.status_code in (403, 429, 503):
        sys.exit(f"\n⛔ The site answered {r.status_code} for {url} — stopping so we don't get blocked.\n"
                 f"   Everything so far is cached. Wait a day before running again.")
    return r


# ── Reading the year pages ───────────────────────────────────────────────────
class YearPage(HTMLParser):
    """Each show is a heading starting with its date, followed by its images."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cur, self.href, self.shows = None, None, []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "a":
            self.href = a.get("href")
        elif tag == "img" and self.cur is not None:
            src = a.get("src") or a.get("data-src") or ""
            if "/uploads/" not in src or "na.png" in src:
                return
            cands = []
            if self.href and "/uploads/" in self.href and re.search(r"\.(jpe?g|png|gif)(\?|$)", self.href, re.I):
                cands.append(urljoin(SITE, self.href))          # full-size original, if linked
            cands.append(urljoin(SITE, src))
            self.cur["images"].append(cands)

    def handle_endtag(self, tag):
        if tag == "a":
            self.href = None

    def handle_data(self, data):
        t = data.strip()
        m = DATE_RE.match(t)
        if m and len(t) < 200:
            y, mo, d = m.groups()
            self.cur = {"date": f"{y}-{int(mo):02d}-{int(d):02d}", "title": t, "images": []}
            self.shows.append(self.cur)

def build_index(refresh=False):
    PAGES.mkdir(parents=True, exist_ok=True)
    index = {}
    years = range(1991, datetime.now().year + 1)
    for y in years:
        f = PAGES / f"{y}.html"
        if refresh or not f.exists():
            print(f"  reading {y} page…", flush=True)
            r = polite_get(f"{SITE}{y}.html")
            if r.status_code == 404:
                continue
            r.raise_for_status()
            f.write_text(r.text)
        p = YearPage()
        p.feed(f.read_text(errors="replace"))
        for s in p.shows:
            if s["images"]:
                index.setdefault(s["date"], {"title": s["title"], "images": []})["images"] += s["images"]
    INDEX.write_text(json.dumps(index, indent=1))
    return index

def load_index(refresh=False):
    if INDEX.exists() and not refresh:
        return json.loads(INDEX.read_text())
    print(f"🌐 Reading dmbcoverart.weebly.com year pages (one every {DELAY} s)…")
    return build_index(refresh)


# ── Images ───────────────────────────────────────────────────────────────────
def best_image(entry):
    """Position of the front cover: a file named as one, else the first image."""
    for i, cands in enumerate(entry["images"]):
        name = cands[0].rsplit("/", 1)[-1]
        if re.search(r"cover|front", name, re.I) and not re.search(r"back|rear|inlay|inside|tray", name, re.I):
            return i
    return 0

def image_file(date, entry):
    return IMAGES / (f"{date}_cover.jpg" if best_image(entry) else f"{date}.jpg")

def get_image(date, entry):
    """The show's front cover, cached."""
    IMAGES.mkdir(parents=True, exist_ok=True)
    f = image_file(date, entry)
    if f.exists():
        return f.read_bytes()
    for url in entry["images"][best_image(entry)]:
        r = polite_get(url)
        if r.ok and r.headers.get("content-type", "").startswith("image"):
            f.write_bytes(r.content)
            return r.content
    return None

def draw_badge(im):
    d = ImageDraw.Draw(im)
    bw, bh = 330, 64
    x0, y0 = W - bw - 30, W - bh - 30
    d.rounded_rectangle([x0 + 4, y0 + 5, x0 + bw + 4, y0 + bh + 5], radius=32, fill=(0, 0, 0))   # shadow
    d.rounded_rectangle([x0, y0, x0 + bw, y0 + bh], radius=32, fill=(242, 193, 46))
    sx, sy, r1, r2 = x0 + 44, y0 + bh / 2, 20, 8.5
    pts = [(sx + (r1 if k % 2 == 0 else r2) * math.cos(-math.pi / 2 + k * math.pi / 5),
            sy + (r1 if k % 2 == 0 else r2) * math.sin(-math.pi / 2 + k * math.pi / 5)) for k in range(10)]
    d.polygon(pts, fill=(40, 28, 0))
    d.text((x0 + 78, y0 + 13), "I WAS THERE", font=pc.F(pc.SERIFB, 32), fill=(40, 28, 0))

def compose(raw, attended, badge=False):
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
    w, h = im.size
    if min(w, h) < 250:
        return None                                        # too small to look decent
    if 0.9 <= w / h <= 1.11:
        im = ImageOps.fit(im, (W, W), Image.LANCZOS)
    else:                                                  # not square: blurred backdrop
        bg = ImageOps.fit(im, (W, W)).filter(ImageFilter.GaussianBlur(40))
        bg = ImageEnhance.Brightness(bg).enhance(0.45)
        s = min(W / w, W / h)
        fg = im.resize((round(w * s), round(h * s)), Image.LANCZOS)
        bg.paste(fg, ((W - fg.width) // 2, (W - fg.height) // 2))
        im = bg
    if badge and attended:
        draw_badge(im)
    out = io.BytesIO()
    im.save(out, "JPEG", quality=90)
    return out.getvalue()


# ── Pilot picking ────────────────────────────────────────────────────────────
def pick_pilot(dates, attended, n):
    att = [d for d in dates if d in attended]
    rest = [d for d in dates if d not in attended]
    k = min(len(att), max(3, n // 4))
    chosen = att[:: max(1, len(att) // k)][:k] if k else []
    step = max(1, len(rest) / max(1, n - len(chosen)))
    chosen += [rest[int(i * step)] for i in range(n - len(chosen)) if int(i * step) < len(rest)]
    return sorted(set(chosen))


# ── Main ─────────────────────────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--index", action="store_true", help="only read the site and report coverage")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--dates")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--fix-covers", action="store_true")
    ap.add_argument("--badge", action="store_true")
    ap.add_argument("--undo", metavar="FILE")
    args = ap.parse_args()
    pt.TOKEN = pt.token()
    state = json.loads(pc.STATE_FILE.read_text()) if pc.STATE_FILE.exists() else {}

    if args.undo:
        recs = json.loads(Path(args.undo).read_text())
        for rec in recs:
            if rec.get("previous"):
                pt.requests.put(f"{pt.PLEX_URL}/library/metadata/{rec['album']}/poster",
                                params={"url": rec["previous"], "X-Plex-Token": pt.TOKEN}, timeout=60)
            st = state.get(str(rec["album"])) or {}
            st.pop("fanart_pick", None)
            st.pop("fanart", None)
            if rec.get("fanart_was"):                             # undoing --fix-covers: back to earlier fan art
                st["fanart"] = rec["fanart_was"]
        pc.STATE_FILE.write_text(json.dumps(state))
        print(f"Restored {len(recs)} previous cover(s).")
        return

    index = load_index(args.refresh)
    print("🎧 Reading albums from Plex…")
    albums = [a for a in pt.build_albums(pt.all_tracks(show_progress=True)) if a["date"]]
    attended = pc.attended_dates()

    # albums wearing a generated sunburst cover = in plex_covers state, not yet fan art
    by_date = defaultdict(list)
    for a in albums:
        st = state.get(str(a["key"]))
        if not isinstance(st, dict):
            continue
        if args.fix_covers:
            if a["date"] in index and best_image(index[a["date"]]) and not st.get("fanart_pick"):
                by_date[a["date"]].append(a)
        elif not st.get("fanart"):
            by_date[a["date"]].append(a)
    my_dates = {a["date"] for a in albums}
    have = sorted(d for d in by_date if d in index)
    print(f"\nThe site has art for {len(index):,} show dates.")
    print(f"   {len(my_dates & set(index)):,} of your {len(my_dates):,} show dates have art there.")
    what = "have a better front cover available" if args.fix_covers else "still wear a sunburst cover"
    print(f"   {len(have):,} of them {what} ({sum(len(by_date[d]) for d in have):,} albums).")
    if args.index:
        return

    if args.dates:
        want = {x.strip() for x in args.dates.split(",")}
        have = [d for d in have if d in want]
    if args.limit:
        have = pick_pilot(have, attended, args.limit)
    mins = len([d for d in have if not image_file(d, index[d]).exists()]) * DELAY / 60
    print(f"\n{len(have):,} show(s) to do — about {mins:.0f} min of polite downloading.\n")

    if not args.apply:
        samples = HERE / "fanart_fix_samples" if args.fix_covers else SAMPLES
        samples.mkdir(exist_ok=True)
    undo, done, skipped = [], 0, []
    undo_file = HERE / f"plex_fanart_undo_{datetime.now():%Y%m%d-%H%M%S}.json"
    try:
        for i, d in enumerate(have, 1):
            try:
                raw = get_image(d, index[d])
                img = compose(raw, d in attended, badge=args.badge) if raw else None
            except Exception as e:                                # network hiccup or unreadable image
                print(f"⚠  {d}: {e}")
                img = None
            if not img:
                skipped.append(d)
                continue
            star = "  ★" if d in attended else ""
            if not args.apply:
                old = IMAGES / f"{d}.jpg"
                if args.fix_covers and old.exists():              # old | new, side by side
                    pair = Image.new("RGB", (W * 2 + 40, W), (255, 255, 255))
                    o = ImageOps.contain(Image.open(old).convert("RGB"), (W, W))
                    pair.paste(o, ((W - o.width) // 2, (W - o.height) // 2))
                    pair.paste(Image.open(io.BytesIO(img)), (W + 40, 0))
                    pair.save(samples / f"{d}.jpg", quality=85)
                else:
                    (samples / f"{d}.jpg").write_bytes(img)
                print(f"  {i:>4}/{len(have)}  {d}  {index[d]['title'][:60]}{star}")
                continue
            for a in by_date[d]:
                try:
                    prev = pc.selected_poster(a["key"])
                    pc.upload(a["key"], img)
                except Exception as e:
                    print(f"⚠  {d} {a['folder'].name}: {e}")
                    continue
                st = state[str(a["key"])]
                undo.append({"album": a["key"], "previous": prev, "fanart_was": st.get("fanart")})
                st["fanart"] = d
                if best_image(index[d]):
                    st["fanart_pick"] = True
                done += 1
            print(f"  {i:>4}/{len(have)}  {d}  {len(by_date[d])} album(s){star}")
            if i % 25 == 0:                                       # save progress as we go
                pc.STATE_FILE.write_text(json.dumps(state))
                undo_file.write_text(json.dumps(undo, indent=1))
    except KeyboardInterrupt:
        print("\n⏸  Stopped — rerun the same command to continue.")
    finally:                                                      # also when the site refuses us
        if undo:
            pc.STATE_FILE.write_text(json.dumps(state))
            undo_file.write_text(json.dumps(undo, indent=1))

    if skipped:
        print(f"\nSkipped {len(skipped)} (image missing or too small): {', '.join(skipped[:15])}"
              + (" …" if len(skipped) > 15 else ""))
    if args.apply:
        print(f"\n✅ {done:,} album cover(s) replaced." + (f"  Undo file: {undo_file.name}" if undo else ""))
    else:
        print(f"\nDRY RUN — previews are in {samples.name}/ (★ = attended). Nothing changed in Plex.")
        print("If they look right, run the same command with --apply.")


if __name__ == "__main__":
    main()
