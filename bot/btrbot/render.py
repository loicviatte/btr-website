"""Build the three thumbnails (YouTube, Instagram vertical, square) from chosen 4K frames, with the validated BTR templates."""
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
import numpy as np
from PIL import Image

from . import design, imaging
from .config import ASSETS, TEMPLATES

env = Environment(loader=FileSystemLoader(str(TEMPLATES)), autoescape=select_autoescape(["html"]))


def _shot(html: Path, out_png: Path, w: int, h: int) -> dict:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(timeout=60000)
        pg = b.new_page(viewport={"width": w, "height": h})
        pg.set_default_timeout(60000)
        pg.goto(html.as_uri())
        pg.evaluate("document.fonts.ready")
        pg.wait_for_load_state("networkidle")
        info = pg.evaluate("window.fit()")
        pg.screenshot(path=str(out_png))
        b.close()
    return info


def _names(full: str) -> tuple[str, str]:
    parts = full.strip().split()
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], " ".join(parts[1:])


def youtube(work: Path, guest_4k: Path, guest_cx: float, marius_4k: Path, marius_cx: float,
            quote: dict, guest_name: str, d: dict | None = None) -> Path:
    """guest_cx / marius_cx: face centre x as a fraction of frame width. d: layout settings (design.load)."""
    d = d or design.load(Path("/nonexistent"), "youtube")
    work.mkdir(parents=True, exist_ok=True)
    g = Image.open(guest_4k).convert("RGB").resize((1920, 1080), Image.LANCZOS)
    m = Image.open(marius_4k).convert("RGB").resize((1920, 1080), Image.LANCZOS)
    g.save(work / "yt_guest_bg.jpg", quality=92)
    m.save(work / "yt_marius_bg.jpg", quality=92)
    imaging.cutout(g).save(work / "yt_guest_cut.png")
    imaging.cutout(m).save(work / "yt_marius_cut.png")
    # faces land where they sit in the validated template: guest ~x 400, Marius ~x 1560
    gl = int(max(-1100, min(0, 400 - guest_cx * 1920)))
    ml = int(max(450, min(1000, 1560 - marius_cx * 1920)))
    n1, n2 = _names(guest_name)
    html = env.get_template("youtube.html").render(
        assets=ASSETS.as_uri(), guest_bg="yt_guest_bg.jpg", marius_bg="yt_marius_bg.jpg",
        guest_cut="yt_guest_cut.png", marius_cut="yt_marius_cut.png", guest_left=gl, marius_left=ml,
        top=quote["top"], key=quote["key"], bottom=quote["bottom"], name1=n1, name2=n2,
        max_w=900, center=int((400 + 1560) / 2), d=d)
    page = work / "youtube.html"
    page.write_text(html)
    png = work / "thumb_youtube.png"
    _shot(page, png, 1920, 1080)
    jpg = work / "thumb_youtube.jpg"
    Image.open(png).convert("RGB").save(jpg, quality=90, optimize=True)  # YouTube limit: 2 MB
    return jpg


def instagram(work: Path, models_dir: Path, guest_4k: Path, face: dict, quote: dict, guest_name: str,
              d: dict | None = None) -> Path:
    """face: {cx, top, fh} from the scan (fractions of the frame). d: layout settings (design.load)."""
    d = d or design.load(Path("/nonexistent"), "instagram")
    work.mkdir(parents=True, exist_ok=True)
    src = Image.open(guest_4k).convert("RGB")
    W, H = src.size                       # usually 3840x2160
    k = W / 3840
    sw = int(1216 * k)                    # 9:16 strip width at source scale
    x0 = int(max(0, min(W - sw, face["cx"] * W - 0.46 * sw)))
    head_top = (face["top"] - 0.28 * face["fh"]) * H          # hair above the face box
    ext = int(max(0, min(900 * k, 585 * k - head_top)))      # head top lands ~y 520 of 1920
    full_h = int(sw * 16 / 9)
    crop = src.crop((x0, 0, x0 + sw, min(H, full_h - ext)))
    extended = imaging.extend_top(models_dir, crop, ext)
    s = 1080 / sw
    extended.resize((1080, 1920), Image.LANCZOS).save(work / "ig_bg.jpg", quality=92)
    cut = imaging.cutout(crop)
    cut_h = round(crop.size[1] * s)
    cut_r = cut.resize((1080, cut_h), Image.LANCZOS)
    cut_r.save(work / "ig_cut.png")
    alpha = np.asarray(cut_r.getchannel("A"))
    profile = []                          # head outline [canvas y, left x, right x]: the quote wraps around it
    for y in range(0, cut_h, 3):
        xs = np.where(alpha[y] > 128)[0]
        if len(xs):
            profile.append([y + round(ext * s), int(xs.min()), int(xs.max())])
    words = quote["bottom"].split()
    bl, br = (words[0], " ".join(words[1:])) if len(words) > 1 else ("", quote["bottom"])
    n1, n2 = _names(guest_name)
    html = env.get_template("instagram.html").render(
        assets=ASSETS.as_uri(), bg="ig_bg.jpg", cut="ig_cut.png", cut_top=round(ext * s), cut_h=cut_h,
        top=quote["top"], key=quote["key"], bottom_left=bl, bottom_right=br, name1=n1, name2=n2,
        profile=profile, max_w=860, d=d)
    page = work / "instagram.html"
    page.write_text(html)
    png = work / "thumb_instagram.png"
    _shot(page, png, 1080, 1920)
    jpg = work / "thumb_instagram.jpg"
    Image.open(png).convert("RGB").save(jpg, quality=92)
    return jpg


# New design (Loïc 16.12: « comme le nouveau design, épisodes Flavia et Ballroom Girl Talk »), from the Affinity
# boards BTR_MINIA (Flavia 16:9 = page 7): the guest alone, big, cut out on the blurred set; per format: where the face
# centre lands (x, y), face-box height (px), text block left / top, small / key font sizes, widths, lowest text line.
V2 = {
    "youtube": dict(W=1920, H=1080, fx=1340, fy=500, fpx=400, fx_min=1180, text_left=100, text_top=None, fs=96,
                    ks=176, max_w=960, max_bottom=1040, logo=(22.6, 11.6, 281), part=(63, 34, 30), name_at=None),
    "instagram": dict(W=1080, H=1920, fx=540, fy=1130, fpx=400, fx_min=420, text_left=78, text_top=250, fs=90, ks=164,
                      max_w=924, max_bottom=760, logo=(0, 0, 0), part=(63, 34, 30), name_at=1660),  # no BTR logo on the vertical (Loïc 16.12)
    "square": dict(W=1080, H=1080, fx=790, fy=560, fpx=300, fx_min=700, text_left=60, text_top=None, fs=64, ks=116,
                   max_w=600, max_bottom=1040, logo=(18, 9, 220), part=(48, 26, 24), name_at=None),
}


V2_VERTICAL = {   # 3 proposals for the vertical (Loïc 16.12), picked with design.json instagram.layout
    "a": dict(fx=540, fy=1150, fpx=430, fx_min=420, text_top=250, fs=100, ks=190, max_bottom=780, name_at=1690,
              text_anchor=None, shade_top=1150),
    "b": dict(fx=540, fy=660, fpx=470, fx_min=420, text_top=None, fs=96, ks=180, max_bottom=1700, name_at=None,
              text_anchor=1700, shade_top=820),
    "c": dict(fx=600, fy=1300, fpx=600, fx_min=480, text_top=230, fs=92, ks=176, max_bottom=760, name_at=1700,
              text_anchor=None, shade_top=1250),
}


def _v2_images(work: Path, fmt: str, guest_4k: Path, face: dict, L: dict | None = None) -> dict:
    """Blurred set (whole frame, cover, centred on the guest) + the guest cut out at the format's scale."""
    L = L or V2[fmt]
    W, H = L["W"], L["H"]
    src = Image.open(guest_4k).convert("RGB")
    SW, SH = src.size
    fh = float(face.get("fh") or 0.2)
    cx = float(face.get("cx") or 0.5)
    cy = float(face.get("top", 0.3)) + fh / 2
    # background: always the same blurred library of the set (Loïc 16.12: « c'est toujours le même »),
    # assets/bg_library_wide.jpg (1920×1080: books, gold line, slats) for horizontal + square, assets/bg_library.jpg
    # (1080×1920 bookshelf column, same scale) for the vertical; both from set photos, never zoomed (Loïc 16.12)
    lib = Image.open(ASSETS / ("bg_library_wide.jpg" if W >= H else "bg_library.jpg")).convert("RGB")  # wide (horizontal + square, no zoom): books left, gold line, slats; vertical: bookshelf column, same scale
    k = max(W / lib.size[0], H / lib.size[1])
    bw, bh = round(lib.size[0] * k), round(lib.size[1] * k)
    bx, by = (bw - W) // 2, (bh - H) // 2
    lib.resize((bw, bh), Image.BICUBIC).crop((bx, by, bx + W, by + H)).save(work / f"v2_{fmt}_bg.jpg", quality=90)
    # guest: face box fpx tall, centre at (fx, fy); never leave the bottom of the canvas uncovered
    s = L["fpx"] / (fh * SH)
    # the right edge of the photo must reach the canvas edge (else the guest ends in a hard vertical cut, Kristina
    # 16.12): move the guest left, down to fx_min, then make her bigger
    fx = L["fx"]
    if fx + (1 - cx) * SW * s < W:
        fx = max(L["fx_min"], W - (1 - cx) * SW * s)
        if fx + (1 - cx) * SW * s < W:
            s = (W - fx) / ((1 - cx) * SW)
    ox, oy = fx - cx * SW * s, L["fy"] - cy * SH * s
    if oy + SH * s < H:
        oy = H - SH * s
    x0, y0 = max(0.0, -ox / s), max(0.0, -oy / s)
    x1, y1 = min(SW, (W - ox) / s), min(SH, (H - oy) / s)
    crop = src.crop((int(x0), int(y0), int(x1), int(y1)))
    cw, ch = max(1, round((x1 - x0) * s)), max(1, round((y1 - y0) * s))
    crop = crop.resize((cw, ch), Image.LANCZOS)
    cut = imaging.refine_edges(crop, imaging.cutout(crop))   # cleaner edge: hair, no orange chair rim (Loïc 16.12)
    cut.save(work / f"v2_{fmt}_cut.png")
    return {"bg": f"v2_{fmt}_bg.jpg", "cut": f"v2_{fmt}_cut.png", "cut_left": round(ox + x0 * s),
            "cut_top": round(oy + y0 * s), "cut_w": cw}


def v2(work: Path, fmt: str, guest_4k: Path, face: dict, quote: dict, guest_name: str, d: dict | None = None) -> Path:
    """One thumbnail in the new design (« youtube » | « instagram » | « square »)."""
    d = d or design.load(Path("/nonexistent"), fmt)
    work.mkdir(parents=True, exist_ok=True)
    L = dict(V2[fmt])
    if fmt == "instagram":
        L.update(V2_VERTICAL.get(str(d.get("layout") or "b"), V2_VERTICAL["b"]))
    img = _v2_images(work, fmt, guest_4k, face, L)
    shade = []
    if L["name_at"] or L.get("text_anchor"):   # long, eased dark ramp so the text reads on the clothes (no visible line)
        for i in range(11):
            t = i / 10
            shade.append((round(0.88 * t * t * (3 - 2 * t), 3), round(t * 72)))
        shade.append((0.88, 100))
    html = env.get_template("v2.html").render(
        assets=ASSETS.as_uri(), W=L["W"], H=L["H"], **img, text_left=L["text_left"], text_top=L["text_top"] or 0,
        fs=L["fs"], ks=L["ks"], max_w=L["max_w"], max_bottom=L["max_bottom"], key_gap=round(L["fs"] * 0.35),
        pad_x=round(L["ks"] * 0.15), pad_y=round(L["ks"] * 0.13), name_ratio=0.6, name_gap=round(L["fs"] * 0.42),
        name_at=L["name_at"], name_shade=bool(shade), shade_top=L.get("shade_top", 1100), shade=shade,
        text_anchor=L.get("text_anchor"),
        center_y=round(L["H"] * 0.53), text_top_fixed=L["text_top"],
        logo_x=L["logo"][0], logo_y=L["logo"][1], logo_w=L["logo"][2],
        part_size=L["part"][0], part_right=L["part"][1], part_top=L["part"][2],
        top=quote.get("top", ""), key=quote["key"], bottom=quote.get("bottom", ""), name=guest_name, d=d)
    page = work / f"{fmt}.html"
    page.write_text(html)
    png = work / f"thumb_{fmt}.png"
    _shot(page, png, L["W"], L["H"])
    jpg = work / f"thumb_{fmt}.jpg"
    Image.open(png).convert("RGB").save(jpg, quality=90 if fmt == "youtube" else 92, optimize=fmt == "youtube")
    return jpg


def badge(work: Path, bg: Path, part: str) -> Path:
    """An existing YouTube thumbnail (any size, 16:9) + the PART badge, as a 1920x1080 JPEG."""
    work.mkdir(parents=True, exist_ok=True)
    Image.open(bg).convert("RGB").resize((1920, 1080), Image.LANCZOS).save(work / "badge_bg.jpg", quality=95)
    page = work / "badge.html"
    page.write_text(env.get_template("badge.html").render(assets=ASSETS.as_uri(), bg="badge_bg.jpg", d={"part": part}))
    png = work / f"thumb_part{part}.png"
    _shot(page, png, 1920, 1080)
    jpg = work / f"thumb_part{part}.jpg"
    Image.open(png).convert("RGB").save(jpg, quality=90, optimize=True)
    return jpg


def square(work: Path, guest_cx: float, marius_cx: float, quote: dict, guest_name: str, d: dict | None = None) -> Path:
    """1080x1080 post, guest left / Marius right. Reuses the 1920x1080 frames and cutouts made by youtube()."""
    d = d or design.load(Path("/nonexistent"), "square")
    k = 1.1                                   # frames shown at 2112x1188, as in the validated canvas board
    w, h = round(1920 * k), round(1080 * k)
    gl = int(max(1080 - w, min(0, 300 - guest_cx * w)))     # guest face ~x 300
    ml = int(max(1080 - w, min(400, 790 - marius_cx * w)))  # Marius face ~x 790
    n1, n2 = _names(guest_name)
    html = env.get_template("square.html").render(
        assets=ASSETS.as_uri(), guest_bg="yt_guest_bg.jpg", marius_bg="yt_marius_bg.jpg",
        guest_cut="yt_guest_cut.png", marius_cut="yt_marius_cut.png", guest_left=gl, marius_left=ml,
        img_w=w, img_h=h, img_top=-10, marius_front=d["marius_front"], d=d, fade_a=max(0, 438 - ml), fade_b=max(1, 658 - ml),
        top=quote["top"], key=quote["key"], bottom=quote["bottom"], name1=n1, name2=n2, max_w=960)
    page = work / "square.html"
    page.write_text(html)
    png = work / "thumb_square.png"
    _shot(page, png, 1080, 1080)
    jpg = work / "thumb_square.jpg"
    Image.open(png).convert("RGB").save(jpg, quality=92)
    return jpg


GRID = {"centre": (240, 1680), "haut": (0, 1440)}   # Instagram profile grid (3:4) out of the 9:16 cover
HAIR = 0.85     # top of the hair above the face-box centre, in face heights (measured on the Oti covers, 30.10)
CHIN = 0.5      # chin below the face-box centre, in face heights
AIR = 40        # px of air above the head in the grid tile (Loïc: the whole head and a little air, like « They just DON'T CARE »)
TEXT_GAP = 24   # the hook starts just under the chin (Loïc: under the face, never over it)


FILL = 820      # head height (hair → chin) on the 1920 px cover: close (Loïc 30.10: « 2x plus zoomé »), the hook under the chin


def cover_box(W: int, H: int, face: dict, air: bool = True) -> tuple[float, float, float, float]:
    """(x0, y0, width, height) of the cover's 9:16 window in a W×H still: close on the guest like the validated
    « They just DON'T CARE. » cover (head = FILL px of the 1920 cover, so the chin lands just above the hook), the top
    of the hair a little under the top of Instagram's 3:4 grid tile (AIR). Never closer than 28 % of a 4K frame. face["zoom"] (Loïc's « zoom x1.25 ») tightens that window around the face."""
    c, fh = face.get("cy", 0.35) * H, face.get("fh", 0.2) * H
    head = (HAIR + CHIN) * fh
    h = min(float(H), max(head * 1920 / FILL, (0.28 if H >= 2000 else 0.5) * H))
    sw = h * 9 / 16
    if sw > W:
        sw, h = float(W), W * 16 / 9
    z = min(1.5, max(0.6, float(face.get("zoom") or 1)))
    sw, h = sw / z, h / z
    if h > H or sw > W:                                     # « zoom 0.8 » = wider, up to the whole frame
        h = min(float(H), W * 16 / 9)
        sw = h * 9 / 16
    y0 = c - HAIR * fh - (GRID["centre"][0] + AIR) * h / 1920 if air else c - 0.32 * h
    y0 = max(0.0, min(H - h, y0))
    x0 = max(0.0, min(W - sw, face.get("cx", 0.5) * W - sw / 2))
    return x0, y0, sw, h


def cover_crop(src: Image.Image, face: dict) -> Image.Image:
    W, H = src.size
    x0, y0, sw, h = cover_box(W, H, face)
    if (x0, y0, sw, h) == (0.0, 0.0, float(W), float(H)):
        return src
    return src.crop((int(x0), int(y0), int(x0 + sw), int(y0 + h)))




def grid_check(W: int, H: int, face: dict, text_top: float = 1200.0, air: bool = True,
               text_bottom: float = 1600.0) -> dict:
    """Where the head (hair included) and the hook land on the cover, and whether both stay whole in the 3:4 grid
    crops (centre = Instagram's default, haut = the team's rule « face and text inside the top 1080×1440 »)."""
    x0, y0, sw, h = cover_box(W, H, face, air)
    k = 1920 / h
    c, fh = face.get("cy", 0.35) * H, face.get("fh", 0.2) * H
    head_top, chin = (c - HAIR * fh - y0) * k, (c + CHIN * fh - y0) * k  # top of the hair, chin
    issues = []
    for name, (a, b) in GRID.items():
        if head_top < a + AIR - 2:
            issues.append(f"haut de la tête coupé ou collé au bord (grille {name})")
        if name == "centre" and text_bottom > b - 10:    # Instagram's grid = centre crop; the hook sits under the chin
            issues.append(f"texte coupé en bas (grille {name})")
    if chin > text_top + 40:
        issues.append("texte sur le menton")
    return {"head_top": round(head_top), "chin": round(chin), "text_top": round(text_top), "issues": issues}


def grid_preview(cover: Path, out: Path) -> Path:
    """The cover as the profile grid shows it: full 9:16, then the 3:4 crops (centre, haut), side by side."""
    from PIL import ImageDraw, ImageFont
    im = Image.open(cover).convert("RGB")
    tiles = [("reel 9:16", im)] + [(f"grille 3:4 ({n})", im.crop((0, a, 1080, b))) for n, (a, b) in GRID.items()]
    th = 640
    sizes = [(int(t.width * th / t.height), th) for _, t in tiles]
    sheet = Image.new("RGB", (sum(w for w, _ in sizes) + 20 * (len(tiles) - 1), th + 44), (20, 20, 20))
    d = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 24)
    except OSError:
        font = ImageFont.load_default()
    x = 0
    for (label, t), (w, h) in zip(tiles, sizes):
        sheet.paste(t.resize((w, h), Image.LANCZOS), (x, 44))
        d.text((x + 6, 8), label, fill=(254, 203, 122), font=font)
        x += w + 20
    sheet.save(out, quality=88)
    return out


def reel_cover(work: Path, still: Path, face: dict, text: dict, guest_name: str, out: Path) -> Path:
    """Reel cover 1080×1920 (template validated on Oti P2 « They just DON'T CARE. »): the 4K still cut to 9:16 on
    the guest's face (full height), dark + gold veils, then the hook: small line / BIG / BIG gold italic, and the name."""
    work.mkdir(parents=True, exist_ok=True)
    from PIL import ImageFilter
    src = Image.open(still).convert("RGB")
    crop = cover_crop(src, face)
    bg = crop.resize((1080, 1920), Image.LANCZOS)
    if crop.height < 1100:                                  # strong zoom on a 4K still: a touch of sharpening
        bg = bg.filter(ImageFilter.UnsharpMask(radius=2, percent=60, threshold=2))
    bg.save(work / "cover_bg.jpg", quality=94)
    W0, H0 = src.size
    x0, y0, sw, h = cover_box(W0, H0, face)
    chin = (face.get("cy", 0.35) * H0 + CHIN * face.get("fh", 0.2) * H0 - y0) * 1920 / h
    top = int(min(max(chin + TEXT_GAP, 700), 1500))
    pct = top / 19.2
    html = env.get_template("reel_cover.html").render(
        assets=ASSETS.as_uri(), bg="cover_bg.jpg", name=guest_name, top=top, limit=GRID["centre"][1] - 40,
        d0=round(pct - 8, 1), d1=round(pct + 4, 1), d2=round(pct + 16, 1), g0=round(pct + 10, 1),
        **{k: str(text.get(k) or "").replace("'", "’") for k in ("small", "big", "gold")})
    page = work / "reel_cover.html"
    page.write_text(html)
    png = work / "reel_cover.png"
    info = _shot(page, png, 1080, 1920) or {}
    Image.open(png).convert("RGB").save(out, quality=94)
    png.unlink(missing_ok=True)
    W, H = Image.open(still).size
    chk = grid_check(W, H, face, float(info.get("top") or 900), text_bottom=float(info.get("bottom") or 1400))
    (out.parent / (out.stem + ".check.json")).write_text(__import__("json").dumps(chk))
    grid_preview(out, out.parent / (out.stem + "_grille.jpg"))
    return out


def cover_sheet(stills: list[Path], faces: list[dict], out: Path, cols: int = 4) -> Path:
    """Each candidate as the cover would show it (9:16 window, the hook zone darkened), numbered from 1."""
    from PIL import ImageDraw, ImageFont
    tw, th = 270, 480
    rows = (len(stills) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * tw, rows * th), (0, 0, 0))
    d = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 34)
    except OSError:
        font = ImageFont.load_default()
    veil = Image.new("L", (tw, th))
    for y in range(th):                                # the template's dark veil from 34 % of the height
        veil.paste(int(150 * min(1, max(0, (y / th - 0.34) / 0.28))), (0, y, tw, y + 1))
    for i, (p, f) in enumerate(zip(stills, faces)):
        im = cover_crop(Image.open(p).convert("RGB"), f).resize((tw, th), Image.LANCZOS)
        im = Image.composite(Image.new("RGB", (tw, th), (8, 4, 3)), im, veil)
        x, y = (i % cols) * tw, (i // cols) * th
        sheet.paste(im, (x, y))
        d.rectangle([x, y, x + 56, y + 46], fill=(0, 0, 0))
        d.text((x + 8, y + 2), str(i + 1), fill=(254, 203, 122), font=font)
    sheet.save(out, quality=88)
    return out


def mouth_sheet(frames: list[Path], faces: list[dict], out: Path, cols: int = 8) -> Path:
    """The guest's whole face (mouth included) on each frame, numbered from 1: to tell open mouths from closed ones."""
    from PIL import ImageDraw, ImageFont
    tw, th = 160, 200
    rows = (len(frames) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * tw, rows * th), (0, 0, 0))
    d = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 22)
    except OSError:
        font = ImageFont.load_default()
    for i, (p, f) in enumerate(zip(frames, faces)):
        im = Image.open(p).convert("RGB")
        W, H = im.size
        fh, fw = f.get("fh", 0.2), f.get("fw", 0.1)
        box = ((f["cx"] - fw * 0.75) * W, (f["cy"] - fh * 0.7) * H, (f["cx"] + fw * 0.75) * W, (f["cy"] + fh * 0.75) * H)
        crop = im.crop(tuple(int(max(0, v)) for v in box))
        crop.thumbnail((tw, th))
        x, y = (i % cols) * tw, (i // cols) * th
        sheet.paste(crop, (x, y))
        d.rectangle([x, y, x + 34, y + 26], fill=(0, 0, 0))
        d.text((x + 4, y + 1), str(i + 1), fill=(254, 203, 122), font=font)
    sheet.save(out, quality=88)
    return out


def teaser_end(work: Path, still: Path, guest_name: str, part: str | None, out: Path) -> Path:
    """End screen of the teaser, 1080×1920: the guest's last frame blurred, BTR logo, PART n, the name, EPISODE OUT NOW."""
    work.mkdir(parents=True, exist_ok=True)
    bg = work / "end_bg.jpg"
    Image.open(still).convert("RGB").save(bg, quality=90)
    first, last = _names(guest_name or "Break The Routine")
    html = env.get_template("teaser_end.html").render(assets=ASSETS.as_uri(), bg=bg.name, first=first, last=last,
                                                      part=part or "")
    page = work / "teaser_end.html"
    page.write_text(html)
    png = work / "teaser_end.png"
    _shot(page, png, 1080, 1920)
    Image.open(png).convert("RGB").save(out, quality=95)
    png.unlink(missing_ok=True)
    return out
