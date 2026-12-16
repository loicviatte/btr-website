"""The heavy, blocking steps. The Telegram bot calls these in a worker thread."""
import json
import logging
import re
from pathlib import Path

from . import design, frames, imaging, render, srt
from .config import Settings
from .faces import Faces
from .llm import LLM
from .state import Episode, Reels
from .youtube import YouTube

log = logging.getLogger(__name__)


def _clean(s: str) -> str:
    return re.sub(r"^[\s“”\"']+|[\s“”\"']+$", "", s or "")


def clean_quote(a: dict) -> dict:
    return {"top": _clean(a.get("top")), "key": _clean(a.get("key")).upper(), "bottom": _clean(a.get("bottom"))}


CAPTIONS_V = 2          # bump when the caption format changes: filed reels get theirs written again


def said_exactly(text: str, said: str) -> bool:
    """These words are consecutive words of what is said (punctuation and case aside)."""
    def key(w):
        return re.sub(r"[^a-z0-9]", "", w.lower().replace("’", "'"))
    want = [key(w) for w in (text or "").split() if key(w)]
    words = [key(w) for w in (said or "").split() if key(w)]
    n = len(want)
    return bool(n) and any(words[i:i + n] == want for i in range(len(words) - n + 1))


def apply_all(words: list, fixes: list[dict]) -> tuple[list, list[str]]:
    """Each fix applied wherever it occurs (a name can come back several times in a reel)."""
    from . import reels as R
    missing = []
    for fx in fixes or ():
        a = "".join(R.norm(t) for t in str(fx.get("from", "")).split())
        b = "".join(R.norm(t) for t in str(fx.get("to", "")).split())
        for k in range(8 if a not in b else 1):              # « Mac » → « Danny Mac » must not loop
            words, miss = R.apply_fixes(words, [fx])
            if miss:
                if k == 0:
                    missing += miss
                break
    return words, missing


def cover_hook(c, said: str, fallback: bool = False) -> dict | None:
    """The cover words, only if they are words really said, consecutively (« They just / DON'T / CARE. »)."""
    def key(w):
        return re.sub(r"[^a-z0-9']", "", w.lower().replace("’", "'")).replace("'", "")
    spoken = [key(w) for w in (said or "").split()]
    spoken = [w for w in spoken if w]
    if c and isinstance(c, dict):
        parts = {k: re.sub(r"\s+", " ", str(c.get(k) or "")).strip() for k in ("small", "big", "gold")}
        words = [key(w) for k in ("small", "big", "gold") for w in parts[k].split()]
        words = [w for w in words if w]
        n = len(words)
        if 1 <= n <= 7 and any(spoken[i:i + n] == words for i in range(len(spoken) - n + 1)):
            parts["big"], parts["gold"] = parts["big"].upper(), parts["gold"].upper()
            return parts
    if fallback and spoken:
        raw = [w for w in (said or "").split() if key(w)][:4]
        return {"small": " ".join(raw[:-2]), "big": raw[-2].upper() if len(raw) > 1 else "", "gold": raw[-1].upper()}
    return None


TEASER_N = 1000      # reel numbers from here are teaser moments (Pipeline.reel_work)


def mmss(t) -> float:
    if isinstance(t, (int, float)):
        return float(t)
    parts = [int(p) for p in re.findall(r"\d+", str(t or "0"))] or [0]
    sec = 0
    for p in parts:
        sec = sec * 60 + p
    return float(sec)


def part_number(ep) -> str | None:
    """'PART 2' badge for multi-part episodes: set by Loïc (ep["part"], "" = none) or read from the titles."""
    import re
    if ep.get("part") is not None:
        return str(ep["part"]) or None
    for t in ((ep.get("final") or {}).get("title", ""), ep.get("title", "")):
        m = re.search(r"\bpart(?:ie)?\s*_?(\d)\b", t or "", re.I)
        if m:
            return m.group(1)
    return None


def render_thumbs(ep: Episode, models_dir: Path, only: str | None = None, skip=()) -> dict[str, Path]:
    try:
        return _render_thumbs(ep, models_dir, only, skip)
    finally:
        imaging.release()      # 2-3 GB of models: never kept on the 4 GB server once the thumbnails are made


def _render_thumbs(ep: Episode, models_dir: Path, only: str | None = None, skip=()) -> dict[str, Path]:
    """Render the 3 thumbnails from the picked frames, or just one ("youtube" | "instagram" | "square").
    Designs in `skip` (validated by Loïc) are left untouched."""
    g, m = ep["pick_guest"], ep["pick_marius"]
    q = clean_quote(ep["final"])
    name = ep.get("guest_name", "")
    work = ep.dir / "render"
    root = ep.dir.parent.parent                    # data dir: layout settings are read now, at every render
    part = part_number(ep)

    def lay(fmt):
        d = design.load(root, fmt)
        d["part"] = part
        return d
    want = [d for d in ("youtube", "square", "instagram") if only in (None, d) and d not in skip]
    out: dict[str, Path] = {}
    for fmt in [f for f in want if lay(f).get("new_design")]:      # Loïc 16.12: the Flavia / BGT design
        out[fmt] = render.v2(work, fmt, Path(g["hires"]), g, q, name, lay(fmt))
    want = [f for f in want if f not in out]
    # the square reuses the frames/cut-outs made by the YouTube render
    if "youtube" in want or ("square" in want and not (work / "yt_marius_cut.png").exists()):
        yt = render.youtube(work, Path(g["hires"]), g["cx"], Path(m["hires"]), m["cx"], q, name, lay("youtube"))
        if "youtube" in want:
            out["youtube"] = yt
    if "square" in want:
        out["square"] = render.square(work, g["cx"], m["cx"], q, name, lay("square"))
    if "instagram" in want:
        out["instagram"] = render.instagram(work, models_dir, Path(g["hires"]), g, q, name, lay("instagram"))
    return out


def cover_name_default(data_dir: Path) -> bool:
    """Reel covers: the guest's first name + surname under the hook, unless Loïc turned it off for every episode
    (data/covers.json {"name": false})."""
    try:
        return bool(json.loads((Path(data_dir) / "covers.json").read_text()).get("name", True))
    except (OSError, ValueError):
        return True


class DryRun(Exception):
    """Raised instead of writing to a video that is already public."""


def _sig(path) -> str:
    """A cover file and its version: a cover made again (same path) is attached to ClickUp again."""
    try:
        st = Path(path).stat()
        return f"{path}:{st.st_size}:{int(st.st_mtime)}"
    except OSError:
        return str(path)


class Pipeline:
    def __init__(self, cfg: Settings):
        self.cfg = cfg
        self.yt = YouTube(cfg.youtube_token, cfg.channel_id, cfg.youtube_client)
        self.llm = LLM(cfg.anthropic_key, cfg.model, cfg.data_dir)
        self._faces = None

    @property
    def faces(self) -> Faces:
        if self._faces is None:
            self._faces = Faces(self.cfg.models_dir)
        return self._faces

    # ---- 1. transcript + axes ------------------------------------------
    def fetch_transcript(self, ep: Episode) -> bool:
        text, kind = self.yt.caption_srt(ep.video_id)
        if not text:
            return False
        ep.file("captions_youtube.srt").write_text(text)
        ep["transcript_kind"] = kind
        return True

    def cues(self, ep: Episode) -> list[srt.Cue]:
        for name in ("captions_davinci.srt", "captions_youtube.srt"):
            p = ep.file(name)
            if p.exists():
                cues, _ = srt.normalise_offset(srt.parse(p.read_text()))
                if cues:
                    return cues
        return []

    def propose_axes(self, ep: Episode) -> dict:
        refs = self.yt.public_references(12)
        ep["refs"] = refs[:4]
        timed = srt.timed_text(self.cues(ep), 30)
        res = self.llm.propose_axes(ep["title"], ep.get("guest_name") or ep["title"], [r["title"] for r in refs], timed)
        ep["guest_name"] = res.get("guest_name") or ep.get("guest_name")
        ep["axes"] = self._verify(ep, res.get("axes", []))
        return res

    def _verify(self, ep: Episode, axes: list[dict]) -> list[dict]:
        """Keep only quotes really said, and pin their timestamp from the captions."""
        cues = self.cues(ep)
        out = []
        for a in axes:
            t = srt.find_quote(cues, a.get("quote", ""))
            a["verified"] = t is not None
            if t is not None:
                a["timestamp"] = srt.fmt(t)
            out.append(a)
        return out

    def refine(self, ep: Episode, message: str) -> dict:
        timed = srt.timed_text(self.cues(ep), 30)
        history = ep.get("chat") or []
        res = self.llm.refine(ep["title"], ep.get("guest_name", ""), ep.get("axes", []), timed, message, history)
        ep["chat"] = (history + [{"who": "Loïc", "text": message},
                                 {"who": "Bot", "text": str(res.get("reply") or "")[:1500]}])[-40:]
        if res.get("axes"):
            ep["axes"] = self._verify(ep, res["axes"])
        if res.get("final"):
            ep["final"] = self._verify(ep, [res["final"]])[0]
            if res["final"].get("guest_name"):
                ep["guest_name"] = res["final"]["guest_name"]
        return res

    # ---- 2. frames --------------------------------------------------------
    def scan(self, ep: Episode) -> list[dict]:
        video = frames.download_scan_copy(ep.video_id, ep.file("scan.mp4"), self.cfg.ytdlp_cookies)
        fr = frames.sample(video, ep.dir / "frames", 2.0)
        cache, marker = ep.file("scan.json"), ep.file("scan.v2")
        had_cache = cache.exists()
        cands = frames.scan(fr, self.faces, cache)
        if had_cache and not marker.exists():
            # scans made before the timestamp fix are 1 s early: shift them (and what was already shown)
            for c in cands:
                c["t"] += 1.0
            cache.write_text(json.dumps(cands))
            for who in ("guest", "marius"):
                if ep.get(f"shown_{who}"):
                    ep[f"shown_{who}"] = [t + 1.0 for t in ep[f"shown_{who}"]]
            ep.save()
        marker.touch()
        return cands

    def propose_frames(self, ep: Episode, who: str, exclude=()) -> list[dict]:
        cands = self.scan(ep)
        near = mmss(ep["final"].get("timestamp")) if who == "guest" and ep.get("final") else None
        bad = list(ep.get(f"bad_{who}") or [])            # frames refused by the picker (overlay, wrong person)
        sl = frames.shortlist(cands, who, 24, near, tuple(exclude) + tuple(bad))
        if len(sl) < 12:                                  # few sure faces left: widen to the scan's thresholds
            sl += [c for c in frames.shortlist(cands, who, 24 - len(sl), near,
                                               tuple(exclude) + tuple(bad) + tuple(c["t"] for c in sl), loose=True)]
            sl.sort(key=lambda c: c["t"])
        if not sl:
            return []
        try:  # keep only clearly open eyes (checked on face close-ups, 12 at a time: the contact sheet is too small)
            kept = []
            for j in range(0, len(sl), 12):
                chunk = sl[j:j + 12]
                ok = set(self.llm.open_eyes(frames.face_sheet(chunk, ep.file(f"eyes_{who}.jpg"))))
                kept += [c for i, c in enumerate(chunk, 1) if i in ok]
            sl = kept
        except Exception:
            pass
        if not sl:
            return []
        sheet = frames.contact_sheet(sl, ep.file(f"sheet_{who}.jpg"))
        label = ep.get("guest_name", "the guest") if who == "guest" else f"{self.cfg.host_name} (the host)"
        try:
            pick = self.llm.pick_frames(sheet, label, ep["final"]["quote"], 4)
            reject = {i - 1 for i in pick.get("reject", []) if 1 <= i <= len(sl)}
            order = [i - 1 for i in pick.get("best", []) if 1 <= i <= len(sl) and i - 1 not in reject]
        except Exception:
            order, reject = [], set()
        if reject:
            ep[f"bad_{who}"] = bad + [sl[i]["t"] for i in reject]
            ep.save()
        order += [i for i in range(len(sl)) if i not in order and i not in reject]
        chosen = [sl[i] for i in order[:4]]
        # 4K versions of the proposals
        url = None
        for i, c in enumerate(chosen):
            out = ep.file(f"{who}_{int(c['t'])}.jpg")
            if not out.exists():
                try:
                    url = url or frames.full_res_url(ep.video_id, self.cfg.ytdlp_cookies)
                    frames.grab(url, c["t"], out)
                except Exception:
                    frames.grab(str(ep.file("scan.mp4")), c["t"], out)  # fallback: 720p copy
            c["hires"] = str(out)
        return chosen

    # ---- 3. thumbnails ------------------------------------------------------
    def thumbnails(self, ep: Episode, only: str | None = None) -> dict[str, Path]:
        # a design asked for by name is re-opened; "all" never touches the validated ones
        return render_thumbs(ep, self.cfg.models_dir, only, () if only else tuple(ep.get("validated") or ()))

    def description(self, ep: Episode) -> str:
        refs = ep.get("refs") or self.yt.public_references(4)
        text = srt.plain_text(self.cues(ep))
        return self.llm.description(ep["final"]["title"], ep.get("guest_name", ""), refs, text)

    def badge_thumbnail(self, vid: str, part: str) -> Path:
        """Current YouTube thumbnail of a video (the bot's own 1920 render if it made it) + the PART badge."""
        import urllib.request
        ep = Episode(self.cfg.data_dir, vid)
        work = ep.dir / "badge"
        work.mkdir(parents=True, exist_ok=True)
        local = ep.dir / "render" / "thumb_youtube.png"
        if local.exists():
            bg = local
        else:
            th = self.yt.video(vid)["snippet"]["thumbnails"]
            url = (th.get("maxres") or th.get("standard") or th.get("high"))["url"]
            bg = work / "current.jpg"
            urllib.request.urlretrieve(url, bg)
        return render.badge(work, bg, str(part))

    def _guard(self, ep: Episode) -> None:
        """Never touch a video that is already public: /episode on a live episode is a dry run."""
        status = self.yt.video(ep.video_id)["status"].get("privacyStatus")
        if status == "public":
            raise DryRun("Cette vidéo est déjà publique, donc c'était un test : je n'ai rien modifié sur YouTube. "
                               "Les miniatures sont dans le chat, et sur une vidéo non répertoriée je publie pour de vrai.")

    def publish(self, ep: Episode) -> None:
        self._guard(ep)
        desc = (ep.get("description") or "").replace("{CHAPTERS}", "").replace("{{CHAPTERS}}", "")
        desc = re.sub(r"\n{3,}", "\n\n", desc).strip()
        self.yt.update_metadata(ep.video_id, ep["final"]["title"], desc)
        self.yt.set_thumbnail(ep.video_id, ep.dir / "render" / "thumb_youtube.jpg")

    # ---- a re-uploaded episode (btrbot/twins.py): the V1's YouTube text and thumbnail go on the V2 ----------
    def twin_youtube_source(self, old_vid: str) -> dict:
        """What the V1 shows on YouTube now (title, description, tags… and the thumbnail URL), read before the move."""
        v = self.yt.video(old_vid)
        sn = v["snippet"]
        th = sn.get("thumbnails") or {}
        best = th.get("maxres") or th.get("standard") or th.get("high") or {}
        return {"snippet": sn, "thumb_url": best.get("url")}

    def carry_to_twin(self, ep: Episode, on_yt: dict | None, badge_jpg: str | None = None) -> list[str]:
        """Title, description, tags and thumbnail of the V1 on the V2 (ep = the moved episode, V2 id). The V2 must not
        be public. The V1's text as it is on YouTube wins (it has Loïc's last edits); the bot's own state otherwise."""
        import urllib.request
        self._guard(ep)
        done = []
        sn = (on_yt or {}).get("snippet")
        if sn:
            title, desc = sn.get("title") or "", sn.get("description") or ""
        else:
            title, desc = (ep.get("final") or {}).get("title") or "", self.description_for_youtube(ep)
        if title or desc:
            self.yt.update_metadata(ep.video_id, title or None, desc if desc else None, snippet_from=sn)
            done.append("le titre, la description et les tags")
        thumb = None
        for p in (badge_jpg, str(ep.dir / "render" / "thumb_youtube.jpg")):
            if p and Path(p).is_file():
                thumb = Path(p)
                break
        if not thumb and (on_yt or {}).get("thumb_url"):
            thumb = ep.dir / "render" / "thumb_from_v1.jpg"
            thumb.parent.mkdir(parents=True, exist_ok=True)
            urllib.request.urlretrieve(on_yt["thumb_url"], thumb)
        if thumb:
            self.yt.set_thumbnail(ep.video_id, thumb)
            done.append("la miniature")
        return done

    def update_thumb(self, ep: Episode) -> None:
        """The thumbnail made again after the publication (guest name fixed), while the video is not public yet."""
        self._guard(ep)
        self.yt.set_thumbnail(ep.video_id, ep.dir / "render" / "thumb_youtube.jpg")

    def youtube_text(self, ep: Episode) -> tuple[str, str]:
        """Title and description as they are on YouTube now."""
        sn = self.yt.video(ep.video_id)["snippet"]
        return sn.get("title", ""), sn.get("description", "")

    def description_for_youtube(self, ep: Episode) -> str:
        """The episode's description as published: the chapters in place once they are on YouTube (stage done)."""
        desc = ep.get("description") or ""
        block = "\n".join(f"{t} {title}" for t, title in ep.get("chapters") or [])
        if ep.stage == "done" and block:
            if "{CHAPTERS}" in desc or "{{CHAPTERS}}" in desc:
                desc = desc.replace("{{CHAPTERS}}", block).replace("{CHAPTERS}", block)
            elif block not in desc:
                desc = desc.rstrip() + "\n\n" + block
        desc = desc.replace("{{CHAPTERS}}", "").replace("{CHAPTERS}", "")
        return re.sub(r"\n{3,}", "\n\n", desc).strip()

    def update_meta(self, ep: Episode, title: str | None, description: str | None) -> None:
        """Title and/or description fixed after the publication, while the video is not public yet (Loïc's go)."""
        self._guard(ep)
        self.yt.update_metadata(ep.video_id, title, description)

    # ---- 4. chapters --------------------------------------------------------
    def chapters(self, ep: Episode) -> list[list[str]]:
        if ep.get("chapters_in_description") and ep.get("chapters"):   # already written into the description
            return ep["chapters"]
        ch = self.llm.chapters(srt.timed_text(self.cues(ep), 20))
        if not ch or ch[0][0] not in ("00:00", "0:00"):
            ch = [["00:00", "Intro"]] + (ch or [])
        return ch

    def retime_chapters(self, ep: Episode) -> list[list[str]]:
        """Same chapters and titles, start times re-read from the SRT (snapped to real subtitle starts)."""
        cues = self.cues(ep)
        old = ep.get("chapters") or []
        if not old:
            raise RuntimeError("Pas encore de chapitres à recaler.")
        new = self.llm.retime_chapters(srt.timed_text(cues, 6), old)
        starts = sorted(c.start for c in cues)
        out, last = [], -1.0
        for t, title in new:
            sec = mmss(t)
            snapped = min(starts, key=lambda x: abs(x - sec)) if starts and abs(min(starts, key=lambda x: abs(x - sec)) - sec) <= 4 else sec
            if snapped <= last:
                snapped = last + 10
            out.append([srt.fmt(0 if not out else snapped), title])
            last = 0 if not out else snapped
        # keep the description in sync with the chapters
        block_old = "\n".join(f"{t} {title}" for t, title in old)
        block_new = "\n".join(f"{t} {title}" for t, title in out)
        if ep.get("description") and block_old in ep["description"]:
            ep["description"] = ep["description"].replace(block_old, block_new)
        ep["chapters"] = out
        ep.save()
        return out

    def description_with_chapters(self, ep: Episode) -> str:
        """Put the chapters (timecodes) into the description now, before publishing."""
        ep["chapters_in_description"] = False
        ch = self.chapters(ep)
        block = "\n".join(f"{t} {title}" for t, title in ch)
        base = ep.get("description") or self.description(ep)        # none yet when Loïc made the thumbnail himself
        if "{CHAPTERS}" in base or "{{CHAPTERS}}" in base:
            base = base.replace("{{CHAPTERS}}", block).replace("{CHAPTERS}", block)
        elif block not in base:
            base = base.rstrip() + "\n\n" + block
        ep["chapters"], ep["description"], ep["chapters_in_description"] = ch, base, True
        ep.save()
        return base

    def publish_chapters(self, ep: Episode, chapters: list[list[str]]) -> str:
        self._guard(ep)
        block = "\n".join(f"{t} {title}" for t, title in chapters)
        cur = self.yt.video(ep.video_id)["snippet"].get("description", "")
        base = ep.get("description") or cur
        if block in base:   # timecodes were already added before publishing
            desc = base
        elif "{CHAPTERS}" in base or "{{CHAPTERS}}" in base:
            desc = base.replace("{{CHAPTERS}}", block).replace("{CHAPTERS}", block)
        else:
            desc = cur.rstrip() + "\n\n" + block
        self.yt.update_metadata(ep.video_id, None, desc)
        return desc

    # ---- 5. reels (claude/btr-reels-workflow.md) ---------------------------------
    _asr = None

    def asr(self):
        from .reels import Transcriber
        if self._asr is None:
            self._asr = Transcriber(self.cfg.models_dir)
        return self._asr

    def teaser_import(self, ep: Episode, file_id: str, n: int) -> dict:
        """Loïc's own teaser (03.11: « Teaser_Ep14_HannahTrever_SUBS » put on Drive, shared by link) → reel n, like a
        validated reel: the file as is (subtitles burned in), the words heard (Parakeet) for the captions, stills of
        the guest for the cover (edit.json of one piece)."""
        from . import drive, reels as R
        work = self.reel_work(ep, n)
        work.mkdir(parents=True, exist_ok=True)
        src = work / "base.mp4"
        if not src.exists() or src.stat().st_size < 1000:
            drive.download(file_id, src)
        info = R.probe(src)
        (work / "edit.json").write_text(json.dumps({"frames": int(info["duration"] * info["fps"]), "fps": info["fps"],
                                                    "layout": [], "external": True}))
        final = work / f"BTR_reel_{n:02d}_teaser.mp4"
        if not final.exists():
            import shutil
            shutil.copy(src, final)
        said = ""
        try:
            wav = R.extract_wav(src, work / "teaser_audio.wav")
            said = " ".join(w.text for w in self.asr().words(wav)).strip()
        except Exception:  # noqa: BLE001
            log.exception("teaser words")
        finally:
            self.asr_release()
        return {"file": str(final), "said": said, "duration": round(info["duration"], 2), "status": "ok",
                "title": "Teaser", "teaser": True, "external": True, "instagram": True}

    def asr_release(self) -> None:
        """The speech model takes ~1 GB of RAM: freed as soon as a clip is transcribed (the words are cached)."""
        self._asr = None

    def reel_episode(self, vid: str | None, active: Episode | None) -> Episode:
        """The episode to cut reels from: the one asked for, else the episode in progress if it has a transcript,
        else the latest public episode of the channel."""
        if not vid and active is not None and self.cues(active):
            return active
        if not vid:
            refs = self.yt.public_references(1)
            if not refs:
                raise RuntimeError("aucun épisode public trouvé sur la chaîne")
            vid = refs[0]["id"]
        ep = Episode(self.cfg.data_dir, vid)
        ep["public_title"] = self.yt.video(vid)["snippet"]["title"]   # the published title, not the upload name
        if not ep.get("title"):
            ep["title"] = ep["public_title"]
        self._attach_srt(ep)
        if not self.cues(ep) and not self.fetch_transcript(ep):
            raise RuntimeError("pas encore de transcript pour cette vidéo (ni SRT DaVinci, ni sous-titres YouTube)")
        ep.save()
        return ep

    def _attach_srt(self, ep: Episode) -> None:
        """Loïc's DaVinci SRT for this video, if it is still waiting in data/pending_srt (copied, not moved)."""
        import shutil

        from . import drive
        if ep.file("captions_davinci.srt").exists():
            return
        pending = sorted((self.cfg.data_dir / "pending_srt").glob("*.srt"), key=lambda p: -p.stat().st_mtime)
        for title in (ep.get("public_title"), ep.get("title")):
            hit = next((p for p in pending if title and drive.matches(p.name, title)), None)
            if hit:
                shutil.copy(hit, ep.file("captions_davinci.srt"))
                return

    @staticmethod
    def reel_title(ep: Episode) -> str:
        return ep.get("public_title") or (ep.get("final") or {}).get("title") or ep.get("title", "")

    def reel_candidates(self, ep: Episode, n: int = 10) -> dict:
        """10 moments proposed by Claude, checked against the transcript. Returns the new reels list (not saved)."""
        import shutil
        import time

        from . import reels as R
        cues = self.cues(ep)
        final = ep.get("final") or {}
        avoid = f"\"{final.get('quote')}\" at {final.get('timestamp')}" if final.get("quote") else ""
        raw = self.llm.reel_candidates(self.reel_title(ep), ep.get("guest_name", ""), avoid, srt.timed_text(cues, 15), n)
        out = []
        for c in raw:
            a, b = mmss(c.get("start")), mmss(c.get("end"))
            if b <= a or not c.get("first_words") or not c.get("last_words"):
                continue
            t = srt.find_quote(cues, c["first_words"])
            if t is not None and abs(t - a) <= 8:     # the transcript knows better than the model where it starts
                b, a = b + (t - a), t
            e = srt.find_quote_end(cues, c["last_words"], a)
            if e is not None and a + 8 < e <= a + R.MAX_LEN:   # …and where it ends
                b = e
            c.update(start_s=a, end_s=min(max(b, a + R.MIN_LEN), a + R.MAX_LEN), verified=t is not None)
            out.append(c)
        out.sort(key=lambda c: c["start_s"])
        for i, c in enumerate(out, 1):
            c["n"] = i
        R.cleanup(self.cfg.data_dir)
        shutil.rmtree(ep.dir / "reels", ignore_errors=True)       # a new list replaces the previous one
        return {"id": int(time.time()) % 1_000_000, "cands": out, "sel": [], "items": {}}

    @staticmethod
    def reel_work(ep: Episode, n: int) -> Path:
        """Work folder of reel n; n ≥ TEASER_N = a moment of the teaser (teaser/m<start second>)."""
        return ep.dir / "teaser" / f"m{n - TEASER_N:05d}" if n >= TEASER_N else ep.dir / "reels" / f"r{n:02d}"

    def teaser_moments(self, ep: Episode, feedback: str = "", n: int = 5) -> list[dict]:
        """4-5 short key lines for the teaser, chosen by Claude, each found in the transcript (start and end)."""
        cues = self.cues(ep)
        if not cues:
            raise RuntimeError("pas de transcription pour cet épisode")
        raw = self.llm.teaser_moments(self.reel_title(ep), ep.get("guest_name", ""), part_number(ep), srt.timed_text(cues, 15), n,
                                      f"Producer's feedback to apply: {feedback}\n" if feedback else "")
        out = []
        for m in raw:
            a, b = mmss(m.get("start")), mmss(m.get("end"))
            if not m.get("first_words") or not m.get("last_words"):
                continue
            t = srt.find_quote_start(cues, m["first_words"], a)
            if t is None:                                       # not found where the model says: dropped
                continue
            a = t
            e = srt.find_quote_end(cues, m["last_words"], a, within=30)
            if e is not None and a + 1.5 < e <= a + 16:
                b = e
            if not 1.5 <= b - a <= 16:
                continue
            if any(abs(a - o["start_s"]) < 3 for o in out):
                continue
            out.append({"start_s": round(a, 2), "end_s": round(b, 2), "first_words": m["first_words"],
                        "last_words": m["last_words"], "line": str(m.get("line", ""))[:300], "why": str(m.get("why", ""))[:200]})
        if len(out) < 3:
            raise RuntimeError("moins de 3 moments retrouvés dans la transcription")
        return out[:n]

    def render_teaser(self, ep: Episode, moments: list[dict], end_seconds: float = 3.5) -> dict:
        """Each moment cut, framed and subtitled like a reel (kept per moment: a moment that doesn't change is not made
        again), then put together, then the end screen « Episode out now »."""
        from . import reels as R
        from . import render
        work = ep.dir / "teaser"
        work.mkdir(parents=True, exist_ok=True)
        segs = []
        for m in moments:
            n = TEASER_N + int(m["start_s"])
            cand = {"n": n, "start_s": m["start_s"], "end_s": m["end_s"], "first_words": m["first_words"],
                    "last_words": m["last_words"]}
            wd = self.reel_work(ep, n)
            key = json.dumps(cand, sort_keys=True)
            done = wd / "seg.json"
            if done.exists() and done.read_text() == key and Path(json.loads((wd / "seg_file.json").read_text())).exists():
                f = Path(json.loads((wd / "seg_file.json").read_text()))
            else:
                res = self.render_reel(ep, cand, [0.0, 0.0], [])
                f = Path(res["file"])
                done.write_text(key)
                (wd / "seg_file.json").write_text(json.dumps(str(f)))
                R.slim(wd)
            segs.append(f)
        still = work / "end_still.jpg"
        R.run(["ffmpeg", "-y", "-loglevel", "error", "-sseof", "-0.3", "-i", self.reel_work(ep, TEASER_N + int(moments[-1]["start_s"])) / "base.mp4",
               "-frames:v", "1", "-q:v", "2", still])
        part = part_number(ep)
        end = render.teaser_end(work, still, ep.get("guest_name") or "", part, work / "end.jpg")
        info = R.probe(segs[0])
        durs = [R.probe(f)["duration"] for f in segs]
        k = len(segs)
        ins, chains = [], []
        for i, f in enumerate(segs):
            ins += ["-i", str(f)]
            d = durs[i]
            chains.append(f"[{i}:v]fps={info['rate']},scale=1080:1920,setsar=1,format=yuv420p[v{i}]")
            chains.append(f"[{i}:a]aresample=48000,aformat=channel_layouts=stereo,afade=t=in:d=0.03,"
                          f"afade=t=out:st={max(0.0, d - 0.08):.3f}:d=0.08[a{i}]")
        ins += ["-loop", "1", "-t", f"{end_seconds}", "-i", str(end),
                "-f", "lavfi", "-t", f"{end_seconds}", "-i", "anullsrc=r=48000:cl=stereo"]
        chains.append(f"[{k}:v]fps={info['rate']},scale=1080:1920,setsar=1,format=yuv420p,fade=t=in:st=0:d=0.35[v{k}]")
        chains.append(f"[{k + 1}:a]anull[a{k}]")
        chains.append("".join(f"[v{i}][a{i}]" for i in range(k + 1)) + f"concat=n={k + 1}:v=1:a=1[v][a]")
        slug = re.sub(r"[^a-z0-9]+", "-", (ep.get("guest_name") or "btr").lower()).strip("-")
        out = work / f"BTR_teaser_{slug}{'_p' + str(part) if part else ''}.mp4"
        R.run(["ffmpeg", "-y", "-loglevel", "error", *ins, "-filter_complex", ";".join(chains), "-map", "[v]", "-map", "[a]",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-maxrate", "6000k", "-bufsize", "12000k",
               "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out])
        total = sum(durs) + end_seconds
        return {"file": str(out), "duration": round(total, 1), "segments": [round(d, 1) for d in durs],
                "size_mb": round(out.stat().st_size / 2 ** 20, 1)}

    def render_reel(self, ep: Episode, cand: dict, shift: list, cuts: list, fixes: list | None = None,
                    note: str = "") -> dict:
        """Cut, frame, subtitle and render one moment. Pure: returns the reel's new fields, the caller stores them."""
        from . import reels as R
        try:
            return self._render_reel(ep, cand, shift, cuts, fixes, note, widen=0.0)
        except R.NotInClip:            # the moment runs past the section downloaded: once more, with a wider one
            return self._render_reel(ep, cand, shift, cuts, fixes, note, widen=20.0)

    def _render_reel(self, ep: Episode, cand: dict, shift: list, cuts: list, fixes, note: str, widen: float) -> dict:
        import cv2

        from . import reels as R
        n = cand["n"]
        work = self.reel_work(ep, n)
        work.mkdir(parents=True, exist_ok=True)
        s0, s1 = float(shift[0]), float(shift[1])
        cues_all = self.cues(ep)
        start_s, end_s = cand["start_s"], cand["end_s"]
        e = srt.find_quote_end(cues_all, cand.get("last_words", ""), start_s) if cues_all else None
        if e is not None and start_s + 8 < e <= start_s + R.MAX_LEN:
            end_s = max(end_s, e)       # lists made before the end was looked up in the transcript
        # the 6 s margin covers most adjustments; beyond it, the section downloaded grows
        a0 = start_s - widen + min(0.0, s0 + R.PAD - 1)
        b0 = end_s + widen + max(0.0, s1 - R.PAD + 1)
        dl_a, dl_b = R.section_bounds(a0, b0)
        tag = f"{dl_a}_{dl_b}"
        for old in list(work.glob("clip_*.mp4")) + list(work.glob("words_*.json")):
            if tag not in old.name:
                old.unlink()
        clip = R.download_section(ep.video_id, dl_a, dl_b, work / f"clip_{tag}.mp4", self.cfg.ytdlp_cookies)
        info = R.probe(clip)
        off = R.audio_offset(dl_a, info["fps"])
        wav = work / f"clip_{tag}.wav"
        if not wav.exists():
            R.extract_wav(clip, wav, off)
        wj = work / f"words_{tag}.json"
        if wj.exists():
            words = [R.Word(**w) for w in json.loads(wj.read_text())]
        else:
            try:
                words = self.asr().words(wav)
            finally:
                self.asr_release()
            wj.write_text(json.dumps([w.__dict__ for w in words]))
        # Loïc's DaVinci SRT and the speech model are compared; where they differ, Claude picks one of the two
        diffs, picks = [], {}
        if ep.file("captions_davinci.srt").exists():
            words, diffs = R.compare_with_srt(words, cues_all, dl_a + off)
            if diffs:
                try:
                    picks = self.llm.reel_arbitrate(ep.get("guest_name", ""), self.reel_title(ep), diffs)
                except Exception:  # noqa: BLE001
                    picks = {}
                words = R.apply_choices(words, diffs, picks)
        i0, i1, conf = R.locate(words, cand.get("first_words", ""), cand.get("last_words", ""))
        i1 = R.finish_sentence(words, i1)
        energy = R.Energy(wav)
        ranges, missing = R.keep_ranges(words, i0, i1, energy, s0, s1, cuts)
        a, b = ranges[0][0], ranges[-1][1]
        scene = R.scene_cuts(clip, max(0.0, a - 0.5), b + 0.5)
        ranges = R.snap_to_cuts(ranges, scene, words)
        if not ranges:
            raise RuntimeError("rien à garder après la retouche")
        a, b = ranges[0][0], ranges[-1][1]
        fr = R.sample_frames(clip, a, b, work / "frames")
        samples = [(t, R.classify(cv2.imread(str(p)), self.faces)) for t, p in fr]
        shots = R.shot_layouts(samples, scene, a, b)
        R.rescue_center(shots, clip, self.faces, work / "rescue")
        if n < TEASER_N:                                        # a teaser moment needs no cover
            try:
                R.cover_search(clip, samples, dict(fr), work / "cover", mouth=self._mouth_checker(work))  # 4K stills
            except Exception:  # noqa: BLE001
                log.exception("reel cover stills")
        pcs = R.pieces(ranges, shots, info["fps"], info["duration"])
        if not pcs:
            raise RuntimeError("extrait vide après le montage")
        video = R.render_video(clip, pcs, info, work / "pieces")
        video.replace(work / "base.mp4")                         # the picture without subtitles, kept for subtitle fixes
        R.render_audio(clip, pcs, info["fps"], work, off)
        import shutil
        shutil.rmtree(work / "pieces", ignore_errors=True)
        doubts = [f"« {d['audio'] or '—'} » (audio) / « {d['srt']} » (SRT) → {d['srt'] if picks.get(k) == 'srt' else d['audio'] or '—'}"
                  for k, d in enumerate(diffs) if a - 0.2 <= d["t"] <= b + 0.2]
        alts = [{"audio": d["audio"], "srt": d["srt"]} for d in diffs if a - 0.2 <= d["t"] <= b + 0.2]
        edit = {"framing": R.FRAMING, "fps": info["fps"], "frames": sum(p["frames"] for p in pcs), "doubts": doubts, "alts": alts,
                "confidence": round(conf),
                "missing_cuts": missing, "words": [w.__dict__ for w in R.out_words(words, pcs, info["fps"])],
                "layout": [{"out": p["out"], "frames": p["frames"], "kind": p["kind"]} for p in pcs],
                "map": [{"src": p["src"], "out": p["out"], "frames": p["frames"]} for p in pcs]}
        (work / "edit.json").write_text(json.dumps(edit))
        kinds = [p["kind"] for p in pcs]
        return {**self.reel_subtitles(ep, cand, fixes or [], note), "status": "preview", "confidence": round(conf),
                "shots": {k: kinds.count(k) for k in set(kinds)}, "missing_cuts": missing, "doubts": doubts}

    def reel_repicture(self, ep: Episode, cand: dict, shift: list, cuts: list, only_if_changed: bool = False,
                       dry: bool = False) -> dict:
        """The picture of a kept edit made again (new framing rules), the sound and the subtitles (subs.ass) as they
        are. The cut is worked out again from the kept clip, words and SRT choices, and must give exactly the stored
        pieces, else nothing changes."""
        import cv2

        from . import reels as R
        n = cand["n"]
        work = self.reel_work(ep, n)
        edit = json.loads((work / "edit.json").read_text())
        clips = sorted(work.glob("clip_*.mp4"))
        if not clips or not (work / "subs.ass").exists() or not (work / "audio.m4a").exists():
            raise RuntimeError("le montage de ce reel n'est plus sur le serveur")
        clip = clips[0]
        tag = clip.stem[5:]
        info = R.probe(clip)
        words = [R.Word(**w) for w in json.loads((work / f"words_{tag}.json").read_text())]
        cues_all = self.cues(ep)
        if ep.file("captions_davinci.srt").exists():
            dl_a = int(tag.split("_")[0])
            words, diffs = R.compare_with_srt(words, cues_all, dl_a + R.audio_offset(dl_a, info["fps"]))
            shown = set(edit.get("doubts") or [])      # the choices shown in the preview, taken again (no model call)
            picks = {k: "srt" for k, d in enumerate(diffs)
                     if f"« {d['audio'] or '—'} » (audio) / « {d['srt']} » (SRT) → {d['srt']}" in shown}
            words = R.apply_choices(words, diffs, picks)
        i0, i1, _ = R.locate(words, cand.get("first_words", ""), cand.get("last_words", ""))
        i1 = R.finish_sentence(words, i1)
        ranges, _ = R.keep_ranges(words, i0, i1, R.Energy(work / f"clip_{tag}.wav"), float(shift[0]), float(shift[1]), cuts)
        a, b = ranges[0][0], ranges[-1][1]
        scene = R.scene_cuts(clip, max(0.0, a - 0.5), b + 0.5)
        ranges = R.snap_to_cuts(ranges, scene, words)
        a, b = ranges[0][0], ranges[-1][1]
        fr = R.sample_frames(clip, a, b, work / "frames")
        samples = [(t, R.classify(cv2.imread(str(p)), self.faces)) for t, p in fr]
        shots = R.shot_layouts(samples, scene, a, b)
        rescued = R.rescue_center(shots, clip, self.faces, work / "rescue")
        pcs = R.pieces(ranges, shots, info["fps"], info["duration"])
        if [(round(p["out"], 3), p["frames"]) for p in pcs] != [(round(p["out"], 3), p["frames"]) for p in edit["layout"]]:
            raise RuntimeError("le découpage ne retombe pas exactement sur le montage gardé : rien changé")
        if only_if_changed and [p["kind"] for p in pcs] == [p.get("kind") for p in edit["layout"]]:
            return {"unchanged": True, "rescued": rescued}
        if dry:                                       # only tell whether the framing would change (no render)
            return {"changed": True, "at": [round(p["out"], 1) for p, q in zip(pcs, edit["layout"])
                                            if p["kind"] != q.get("kind")]}
        held = [round(p["out"], 2) for p in pcs if "hold" in p]
        video = R.render_video(clip, pcs, info, work / "pieces")
        video.replace(work / "base.mp4")
        import shutil
        shutil.rmtree(work / "pieces", ignore_errors=True)
        edit["layout"] = [{"out": p["out"], "frames": p["frames"], "kind": p["kind"]} for p in pcs]
        (work / "edit.json").write_text(json.dumps(edit))
        from . import subs
        from .config import ASSETS
        fonts = subs.prepare_fonts(ASSETS, self.cfg.data_dir / "fonts")
        slug = re.sub(r"[^a-z0-9]+", "-", (ep.get("guest_name") or "btr").lower()).strip("-")
        total = edit["frames"] / edit["fps"]
        out = R.final_mux(work / "base.mp4", work / "audio.m4a", work / "subs.ass", fonts,
                          work / f"BTR_reel_{n:02d}_{slug}.mp4", total, edit["frames"])
        return {"file": str(out), "held": held, "rescued": rescued, "kinds": [p["kind"] for p in pcs],
                "size_mb": round(out.stat().st_size / 2 ** 20, 1)}

    def reel_subtitles(self, ep: Episode, cand: dict, fixes: list, note: str = "") -> dict:
        """Subtitles + final file from the kept edit (base picture + sound): a few seconds, no new cut.
        Loïc's word fixes are applied here; `note` = his remark on the layout, passed to the layout model."""
        from . import reels as R
        from . import subs
        from .config import ASSETS
        n = cand["n"]
        work = self.reel_work(ep, n)
        if not self.reel_edit_kept(ep, n):
            raise RuntimeError("le montage de ce reel n'est plus sur le serveur : il faut le refaire en entier")
        edit = json.loads((work / "edit.json").read_text())
        words = [R.Word(**w) for w in edit["words"]]
        if "names" not in edit:                                   # proper nouns checked once per edit (context + web)
            names = self.reel_names(ep, words)
            if names is not None:                                 # a failed check is tried again next time
                edit["names"] = names
                (work / "edit.json").write_text(json.dumps(edit))
        words, _ = apply_all(words, edit.get("names") or [])
        ow, not_found = R.apply_fixes(words, fixes)               # Loïc's own fixes come last: his version wins
        total = edit["frames"] / edit["fps"]
        stats: dict = {}
        try:
            blocks = subs.parse_blocks(self.llm.reel_blocks([w.text for w in ow], note), ow, stats=stats)
        except Exception:  # noqa: BLE001
            blocks = []
        if not blocks or stats.get("reinserted", 0) > 0.15 * len(ow):   # the model's layout misses too much
            blocks = subs.auto_blocks(ow)
        # ≤ 4 lines a page, no expression cut in two, no sentence tail on the next sentence's page
        blocks = subs.cap_lines(subs.merge_flashes(subs.sentence_seams(subs.keep_phrases(blocks))))
        blocks = subs.keep_together(blocks, cand.get("together") or [])   # Loïc's « laisse X ensemble », always last
        subs.vary(blocks)                                         # not always centred, not always at the same height
        subs.timeline(blocks, total, lambda t: R.layout_at(edit["layout"], t))
        vis = subs.visibility(blocks)                             # every word readable ≥ 0.5 s: checked on each reel
        if vis["short"]:
            log.warning("reel %s: words shown too briefly %s", n, vis["short"])
        fonts = subs.prepare_fonts(ASSETS, self.cfg.data_dir / "fonts")
        ass = subs.write_ass(blocks, fonts, work / "subs.ass")
        slug = re.sub(r"[^a-z0-9]+", "-", (ep.get("guest_name") or "btr").lower()).strip("-")
        out = R.final_mux(work / "base.mp4", work / "audio.m4a", ass, fonts, work / f"BTR_reel_{n:02d}_{slug}.mp4",
                          total, edit["frames"])
        return {"file": str(out), "duration": round(total, 1), "said": " ".join(w.text for w in ow)[:1500],
                "shown": len(subs.shown_words(blocks)), "spoken": len(ow), "fixes_not_found": not_found,
                "on_screen": [" / ".join(" ".join(t.text for t in line) for line in b.lines) for b in blocks][:40],
                "names": [f"{x['from']} → {x['to']}" for x in edit.get("names") or []], "visibility": vis,
                "size_mb": round(out.stat().st_size / 2 ** 20, 1)}

    def reel_names(self, ep: Episode, words: list) -> list[dict] | None:
        """Spelling of the names said in the reel, checked by Claude against the episode's own texts (title, YouTube
        description, chapters) and the web. A fix is kept only for a name that sounds like what was heard."""
        from rapidfuzz import fuzz

        from . import reels as R
        text = " ".join(w.text for w in words)
        if not ep.get("names_context"):
            parts = [self.reel_title(ep), ep.get("title", "")]
            try:
                parts.append(self.yt.video(ep.video_id)["snippet"].get("description", ""))
            except Exception:  # noqa: BLE001
                pass
            for c in ep.get("chapters") or (ep.get("final") or {}).get("chapters") or []:
                parts.append(" ".join(map(str, c)) if isinstance(c, (list, tuple)) else str(c))
            ep["names_context"] = "\n".join(p for p in parts if p)[:8000]
            ep.save()
        try:
            res = self.llm.reel_names(ep.get("guest_name", ""), self.reel_title(ep), text, ep["names_context"])
        except Exception:  # noqa: BLE001
            log.exception("reel names")
            return None
        heard = {R.norm(w.text) for w in words}
        keep = []
        for f in res.get("fixes") or []:
            src, dst = str(f.get("from", "")).strip(), str(f.get("to", "")).strip()
            a, b = "".join(R.norm(t) for t in src.split()), "".join(R.norm(t) for t in dst.split())
            if not a or not b or a == b or not any(R.norm(t) in heard for t in src.split()):
                continue
            if len(b) > 1.5 * len(a) + 2 or len(a) > 1.5 * len(b) + 2 or fuzz.ratio(a, b) < 50:
                continue                                           # not the same spoken name (or words added): refused
            keep.append({"from": src, "to": dst, "source": str(f.get("source", ""))[:200]})
        return keep

    def reel_edit_kept(self, ep: Episode, n: int) -> bool:
        """The edit of reel n (picture, sound, word timings) is still here: subtitles alone can be redone."""
        from . import reels as R
        work = self.reel_work(ep, n)
        if not all((work / f).exists() for f in ("edit.json", "base.mp4", "audio.m4a")):
            return False
        try:
            return json.loads((work / "edit.json").read_text()).get("framing", 1) == R.FRAMING
        except Exception:  # noqa: BLE001
            return False

    def reel_feedback(self, ep: Episode, n: int, item: dict, feedback: str) -> dict:
        """What Loïc's remark about the subtitles means: word fixes and/or a layout note (Claude reads the reel).
        A fix is kept only if its new words come from Loïc's own message or from one of the two versions heard
        there (his SRT or the speech model): the model may never put words in the guest's mouth."""
        from . import reels as R
        res = self.llm.reel_sub_feedback(str(item.get("said", "")).split(), item.get("on_screen") or [], feedback)
        edit_p = ep.dir / "reels" / f"r{n:02d}" / "edit.json"
        alts = json.loads(edit_p.read_text()).get("alts", []) if edit_p.exists() else []
        heard = {R.norm(t) for a in alts for t in (a["audio"] + " " + a["srt"]).split()}
        said_by_him = {R.norm(t) for t in feedback.split()}
        kept, refused = [], []
        for f in res.get("fixes") or []:
            new_words = {R.norm(t) for t in str(f.get("to", "")).split()} - {""}
            if new_words and new_words <= (said_by_him | heard):
                kept.append(f)
            else:
                refused.append(f)
        res["fixes"] = kept
        if refused:
            asks = " ; ".join(f"« {f.get('from')} »" for f in refused)
            res["reply"] = (str(res.get("reply", "")) + f" Pour {asks}, je n'ai pas de version sûre de ce qui est dit : "
                            "écris-moi les mots exacts et je corrige.").strip()
        return res

    def reel_captions(self, ep: Episode, said: str) -> dict:
        """Captions in the format Loïc approved on the first Oti reel: the hook in quotes; « @guest on <topic>: “quote” »;
        a question + « Tell us in the comments. »; « Part N of Break The Routine with <guest> is out now on YouTube and
        Spotify. Link in bio. » Instagram: @handle, no hashtags; TikTok: full name, hashtags; YouTube Shorts: title
        « Guest: “hook” | Break The Routine » and a description without link (the episode goes in « Related video »).
        Quotes are kept only if they are words really said."""
        from . import share
        try:
            c = self.llm.reel_captions(ep.get("guest_name", ""), self.reel_title(ep), said)
        except Exception:  # noqa: BLE001
            log.exception("captions")
            return {}
        guest = ep.get("guest_name") or "our guest"
        handle = share.guest_handle(guest)
        part = part_number(ep)
        clean = lambda x: re.sub(r"\s+", " ", re.sub(r"^[\s“”\"']+|[\s“”\"']+$", "", str(x or ""))).strip()  # noqa: E731
        hook = clean(c.get("hook"))
        quote = clean(c.get("quote"))
        if not said_exactly(hook, said):
            hook = ""
        if not said_exactly(quote, said) or quote == hook:
            quote = ""
        cover = cover_hook(c.get("cover"), said)
        if not hook and cover:
            hook = " ".join(x for x in (cover.get("small"), cover.get("big", "").lower(), cover.get("gold", "").lower()) if x)
            hook = hook[:1].upper() + hook[1:]
        topic = re.sub(r"[.:]+$", "", clean(c.get("topic"))) or "dance"
        question = clean(c.get("question")) or "Do you agree?"
        if not question.endswith("?"):
            question += "?"

        def body(who: str) -> str:
            line = f"{who} on {topic}: “{quote}”" if quote else f"{who} on {topic}."
            return "\n\n".join(x for x in (f"“{hook}”" if hook else "", line, f"{question} Tell us in the comments.") if x)
        out_line = (f"Part {part} of Break The Routine with {guest} is out now on YouTube and Spotify." if part
                    else f"The full episode of Break The Routine with {guest} is out now on YouTube and Spotify.")
        gtag = "#" + re.sub(r"[^A-Za-z0-9]", "", guest)
        extra = [t if t.startswith("#") else "#" + t for t in (c.get("tags") or [])[:3] if re.fullmatch(r"#?\w+", str(t))]
        tags = list(dict.fromkeys(["#BreakTheRoutine", "#DanceSport", "#Ballroom", "#LatinDance", gtag, *extra,
                                   "#DancePodcast"]))
        ig = f"{body('@' + handle if handle else guest)}\n\n{out_line} Link in bio."
        tt = f"{body(guest)}\n\n{out_line}\n\n{' '.join(tags)}"
        short_hook = hook if len(hook) <= 60 else " ".join(hook.split()[:8]) + "…"
        short_title = (f"{guest}: “{short_hook.rstrip('.')}” | Break The Routine" if hook else
                       f"{guest} on {topic} | Break The Routine")[:100]
        short_desc = (f"{guest} on {topic}: “{quote}”" if quote else f"{guest} on {topic}.") + \
            f"\n\n#BreakTheRoutine #DanceSport #Ballroom {gtag} #Shorts"
        out = {"instagram": ig, "tiktok": tt, "short_title": short_title, "short_desc": short_desc,
               "v": CAPTIONS_V}
        if cover:
            out["cover"] = cover
        return share.apply_handle(out, guest, handle, share.extra_collabs(guest, ep))   # + extra collaborators

    def teaser_examples(self, k: int = 4) -> list[str]:
        """Captions of the channel's latest teaser reels on Instagram (« out now », « new episode », « teaser »)."""
        from . import instagram, share
        ig = instagram.Instagram(share.Secrets(self.cfg.data_dir))
        page = ig._get(f"{ig.uid}/media", fields="caption,media_product_type,timestamp", limit=60)
        out = []
        for m in page.get("data", []):
            cap = m.get("caption") or ""
            if m.get("media_product_type") == "REELS" and re.search(r"out now|new episode|teaser|full episode", cap, re.I):
                out.append(cap.strip())
            if len(out) >= k:
                break
        return out

    def teaser_captions(self, ep: Episode, item: dict, feedback: str = "") -> dict:
        """Loïc 03.11: the teaser's captions = a teaser (« the episode is out now »), in the style of the previous teaser
        reels and the YouTube description, not the clip format (hook / topic / question). Collab invites kept."""
        from . import share
        guest = ep.get("guest_name") or "our guest"
        part = part_number(ep)
        try:
            examples = self.teaser_examples()
        except Exception:  # noqa: BLE001
            log.exception("teaser examples")
            examples = []
        try:
            sn = self.yt.video(ep.video_id)["snippet"]
            title, desc = sn.get("title", ""), sn.get("description", "")
        except Exception:  # noqa: BLE001
            title, desc = self.reel_title(ep), ep.get("description") or ""
        handle = share.guest_handle(guest)
        c = self.llm.teaser_captions(
            guest=guest, ig_guest="@" + handle if handle else guest, part_line=f"This is Part {part}. " if part else "", title=title,
            examples="\n\n---\n\n".join(examples[:4]) or "(none found)", description=desc[:3000],
            said=(item.get("said") or "")[:3000], feedback=f"Producer's feedback to apply: {feedback}\n\n" if feedback else "")
        said = item.get("said") or ""
        for k in ("instagram", "tiktok", "short_desc"):         # quotes must be words really said in the teaser
            for q in re.findall(r"“([^”]+)”", str(c.get(k) or "")):
                if said and not said_exactly(q, said):
                    c[k] = str(c[k]).replace(f"“{q}”", "").strip()
        old = item.get("captions") or {}
        out = {"instagram": str(c.get("instagram") or old.get("instagram") or "").strip(),
               "tiktok": str(c.get("tiktok") or old.get("tiktok") or "").strip(),
               "short_title": str(c.get("short_title") or old.get("short_title") or "")[:100],
               "short_desc": str(c.get("short_desc") or old.get("short_desc") or "").strip(),
               "v": CAPTIONS_V, "teaser": True}
        return share.apply_handle(out, guest, handle, share.extra_collabs(guest, ep))

    def teaser_apply(self, ep: Episode, n: int, item: dict) -> list[str]:
        """New captions of a filed teaser carried everywhere already sent: the Short (still private → title and
        description), the ClickUp block. Instagram takes them by itself (caps_sig → new container)."""
        done = []
        caps = item.get("captions") or {}
        ys = item.get("yt_short") or {}
        if ys.get("id") and not ys.get("posted"):
            st = self.yt.statuses([ys["id"]]).get(ys["id"]) or {}
            if st and st.get("privacyStatus") != "public":            # never touch a public video
                self.yt.update_metadata(ys["id"], caps.get("short_title"), caps.get("short_desc"))
                done.append("Short YouTube")
        if item.get("clickup_task"):
            self.reel_task_text(ep, n, item)
            done.append("ClickUp")
        return done

    def reel_cover(self, ep: Episode, n: int, item: dict, text: dict | None = None, pick: int | None = None,
                   zoom: float | None = None, exact: bool = False, suffix: str = "") -> dict:
        """The cover of reel n: the best 4K still of the guest (eyes open, lively; the model looks at the faces),
        the hook in the validated template. `text` / `pick` = Loïc's choice (other words, other photo number);
        `zoom` = closer on the head (1.05-1.5), kept for this photo when the cover is made again. `exact` = Loïc
        imposes the words (not checked against what was said); `suffix` = another file name (a published reel's
        cover made again without touching the one in place)."""
        work = ep.dir / "reels" / f"r{n:02d}"
        cdir = work / "cover"
        cands = json.loads((cdir / "cands.json").read_text()) if (cdir / "cands.json").exists() else []
        cands = [c for c in cands if (cdir / c["file"]).exists()]
        if not cands and (work / "base.mp4").exists():          # reels made before the stills were kept
            cands = self._cover_from_edit(work, cdir)
        if not cands:
            raise RuntimeError("pas d'image du guest pour la cover")
        order = list(range(len(cands)))
        if pick is not None and 1 <= pick <= len(cands):
            order = [pick - 1]
        elif len(cands) > 1:
            try:
                from .config import ASSETS
                sheet = render.cover_sheet([cdir / c["file"] for c in cands], cands, cdir / "sheet.jpg")
                want = str(self.registry_pref("cover_want") or "")
                best = [i - 1 for i in self.llm.reel_cover_pick(sheet, ASSETS / "cover_ref.jpg", want)
                        if 1 <= i <= len(cands)]
                order = best + [i for i in order if i not in best]
            except Exception:  # noqa: BLE001
                log.exception("cover pick")
        if pick is None:                               # the best photo whose head stays whole in the grid crops
            from PIL import Image
            for i in order[:8]:
                W, H = Image.open(cdir / cands[i]["file"]).size
                if not [x for x in render.grid_check(W, H, cands[i])["issues"] if "tête" in x or "menton" in x]:
                    order = [i] + [j for j in order if j != i]
                    break
        if zoom is None:
            zoom = item.get("cover_zoom") if order[0] + 1 == item.get("cover_pick") else None
        zoom = round(min(1.5, max(0.6, float(zoom or 1))), 2)
        c = {**cands[order[0]], "zoom": zoom}
        still = cdir / c["file"]
        still, c = self._cover_air(cdir, still, c)      # head too close to the top: a little set generated above
        hook = cover_hook(text, item.get("said", "")) if text else None
        if text and exact and not hook:                # Loïc's own words (e.g. « dry ice » where the reel heard « eyes »)
            hook = {k: re.sub(r"\s+", " ", str(text.get(k) or "")).strip() for k in ("small", "big", "gold")}
            hook["big"], hook["gold"] = hook["big"].upper(), hook["gold"].upper()
        hook = hook or (item.get("cover_text") if suffix else None) or (item.get("captions") or {}).get("cover")
        if not hook:                                   # captions written before the cover existed: ask for the hook
            hook = self.reel_captions(ep, item.get("said", "")).get("cover")
        hook = hook or cover_hook(None, item.get("said", ""), fallback=True)
        slug = re.sub(r"[^a-z0-9]+", "-", (ep.get("guest_name") or "btr").lower()).strip("-")
        show_name = ep.get("cover_name")
        if show_name is None:                           # Loïc 03.11: name under the hook on or off (episode > default)
            show_name = cover_name_default(self.cfg.data_dir)
        out = render.reel_cover(cdir, still, c, hook, (ep.get("guest_name") or "") if show_name else "",
                                work / f"BTR_reel_{n:02d}_{slug}_cover{suffix}.jpg")
        chk_p = out.parent / (out.stem + ".check.json")
        chk = json.loads(chk_p.read_text()) if chk_p.exists() else {}
        return {"cover": str(out), "cover_text": hook, "cover_pick": order[0] + 1, "cover_count": len(cands),
                "cover_zoom": zoom,
                "cover_issues": chk.get("issues", []), "cover_grid": str(out.parent / (out.stem + "_grille.jpg"))}

    def cover_ms(self, ep: Episode, n: int, item: dict) -> int:
        """Millisecond of the reel where the cover photo was taken (TikTok video_cover_timestamp_ms: the API takes a
        frame, never an image). edit.json["map"] (source time → reel time) when the reel has one, else the words kept in
        the reel are matched with the clip's words. 0 = unknown (first frame)."""
        work = ep.dir / "reels" / f"r{n:02d}"
        try:
            cands = json.loads((work / "cover" / "cands.json").read_text())
            pick = item.get("cover_pick")
            if not pick or not 1 <= pick <= len(cands):
                return 0
            t = float(cands[pick - 1]["t"])
            edit = json.loads((work / "edit.json").read_text())
            dur = edit["frames"] / edit["fps"]
            for m in edit.get("map") or []:
                span = m["frames"] / edit["fps"]
                if m["src"] <= t < m["src"] + span:
                    return int(max(0.0, min(dur - 0.1, m["out"] + t - m["src"])) * 1000)
            src = [w for f in sorted(work.glob("words_*.json")) for w in json.loads(f.read_text())]
            out, i, pairs = edit["words"], 0, []
            for w in src:                                    # the kept words stay in order: greedy match by text
                j = next((k for k in range(i, min(i + 6, len(out))) if out[k]["text"] == w["text"]), None)
                if j is not None:
                    pairs.append((w, out[j]))
                    i = j + 1
            if not pairs:
                return 0
            w, o = min(pairs, key=lambda x: 0 if x[0]["start"] <= t <= x[0]["end"] else min(abs(x[0]["start"] - t), abs(x[0]["end"] - t)))
            return int(max(0.0, min(dur - 0.1, o["start"] + max(0.0, min(t - w["start"], o["end"] - o["start"])))) * 1000)
        except Exception:  # noqa: BLE001
            log.exception("cover_ms")
            return 0

    def cover_replace_files(self, ep: Episode, n: int, item: dict, path: Path) -> list[str]:
        """Only when Loïc asks: a published reel's new cover replaces the Drive cover (same file, same link) and is
        attached to its ClickUp task. Nothing else changes (no status, name, description, Instagram, YouTube)."""
        from . import share
        sec = share.Secrets(self.cfg.data_dir)
        done = []
        fid = (item.get("drive_ids") or {}).get("cover") or share.file_id((item.get("links") or {}).get("cover") or "")
        if fid:
            d = share.Drive(sec, self.cfg.youtube_client[:2])
            parent = (d.svc.files().get(fileId=fid, fields="parents").execute().get("parents") or [None])[0]
            name = f"{item['file_base']}_COVER.jpg" if item.get("file_base") else Path(path).name
            d.put(Path(path), parent, name, "image/jpeg", fid)
            done.append("Drive")
        if item.get("clickup_task"):
            share.ClickUp(sec.get("clickup_token")).attach(item["clickup_task"], Path(path))
            done.append("ClickUp")
        return done

    def _cover_air(self, cdir: Path, still: Path, face: dict) -> tuple[Path, dict]:
        """When the photo has no room above the head (full-height window), the window is cut out and LaMa generates
        the set above it, so the whole head plus a little air stays in Instagram's grid tile. Returns the still to
        use and its face (unchanged when there is enough room)."""
        import math
        from PIL import Image
        from . import imaging
        im = Image.open(still).convert("RGB")
        W, H = im.size
        if not [x for x in render.grid_check(W, H, face)["issues"] if "tête" in x]:
            return still, face
        x0, y0, sw, h = render.cover_box(W, H, face)
        c, fh = face["cy"] * H - y0, face["fh"] * H
        T = render.GRID["centre"][0] + render.AIR + 4
        e = int(math.ceil((T * h / 1920 - c + render.HAIR * fh) / (1 - T / 1920)))
        if e <= 0 or e > 0.6 * h:
            return still, face
        ws = (h + e) * 9 / 16
        if ws > W:
            return still, face
        cx = face.get("cx", 0.5) * W
        xn = max(0.0, min(W - ws, cx - ws / 2))
        crop = im.crop((int(xn), int(y0), int(xn + ws), int(y0 + h)))
        out = imaging.extend_top(self.cfg.models_dir, crop, e)
        path = cdir / f"{Path(still).stem}_air.jpg"
        out.save(path, quality=95)
        Hn = out.height
        nf = {**face, "cx": (cx - xn) / out.width, "cy": (c + e) / Hn, "fh": fh / Hn, "zoom": 1.0}
        log.info("cover air: +%d px above %s", e, Path(still).name)
        return path, nf

    def cover_needs_air(self, ep: Episode, n: int, item: dict) -> bool:
        """The cover in place has the head cut or stuck to the top of the grid tile (rule of 30.10.2026)."""
        from PIL import Image
        cdir = ep.dir / "reels" / f"r{n:02d}" / "cover"
        try:
            cands = json.loads((cdir / "cands.json").read_text())
            c = {**cands[int(item.get("cover_pick") or 1) - 1], "zoom": item.get("cover_zoom") or 1}
            W, H = Image.open(cdir / c["file"]).size
        except Exception:  # noqa: BLE001
            return False
        return bool([x for x in render.grid_check(W, H, c, air=False)["issues"] if "tête" in x])   # as rendered before

    def _mouth_checker(self, work: Path):
        """For the cover stills: which candidate frames show the mouth open (Haiku looks at a sheet of faces)."""
        def check(items: list) -> list[int]:
            sheet = render.mouth_sheet([p for _, _, p in items], [f for _, f, _ in items], work / "mouth_sheet.jpg")
            return [i - 1 for i in self.llm.mouth_open(sheet) if 1 <= i <= len(items)]
        return check

    def registry_pref(self, key: str):
        """A preference Loïc gave in the chat, kept in the bot's registry (data/registry.json)."""
        try:
            return json.loads((self.cfg.data_dir / "registry.json").read_text()).get(key)
        except Exception:  # noqa: BLE001
            return None

    def reel_cover_search(self, ep: Episode, n: int) -> int:
        """More and better cover stills for reel n (the 4K section of the moment downloaded again, sampled every
        0.33 s, sharp guest faces kept), then the cover is chosen again from them. Returns the number of stills."""
        import shutil

        import cv2

        from . import reels as R
        work = ep.dir / "reels" / f"r{n:02d}"
        tags = sorted(work.glob("words_*.json"))
        if not tags:
            raise RuntimeError("le moment de ce reel n'est plus sur le serveur")
        a, b = (int(float(x)) for x in tags[-1].stem.split("_")[1:3])
        # fast: the moment in 720p to look for faces, then only the chosen frames from the 4K stream
        clip = R.download_section(ep.video_id, a, b, work / f"clipcover_{a}_{b}.mp4", self.cfg.ytdlp_cookies, height=720)
        try:
            src4k = frames.full_res_url(ep.video_id, self.cfg.ytdlp_cookies)
        except Exception:  # noqa: BLE001
            src4k = None
        try:
            info = R.probe(clip)
            frames_ = dict(R.sample_frames(clip, 0.0, info["duration"], work / "frames_cover", fps=3.0))
            samples = [(t, R.classify(cv2.imread(str(p)), self.faces)) for t, p in frames_.items()]
            seen_p = work / "cover" / "seen.json"
            seen = json.loads(seen_p.read_text()) if seen_p.exists() else \
                [c["t"] for c in json.loads((work / "cover" / "cands.json").read_text())] \
                if (work / "cover" / "cands.json").exists() else []
            cands = R.cover_search(clip, samples, frames_, work / "cover", seen=seen, mouth=self._mouth_checker(work),
                                   still_src=src4k, offset=float(a))
        finally:
            clip.unlink(missing_ok=True)
            shutil.rmtree(work / "frames_cover", ignore_errors=True)
        if not cands:
            raise RuntimeError("aucune image nette du guest seul dans ce moment")
        return len(cands)

    def reel_ig_slots(self, ep: Episode, taken: set[str]) -> list[str] | None:
        """The days (« ven. 31.10 ») of this episode's Instagram reel slots still free in ClickUp (None: not connected)."""
        from . import share
        token = share.Secrets(self.cfg.data_dir).get("clickup_token")
        if not token:
            return None
        try:
            video = self.yt.video(ep.video_id)
        except Exception:  # noqa: BLE001
            video = {}
        guest, part = ep.get("guest_name") or "", part_number(ep)
        label = share.episode_label(guest, part) or self.reel_title(ep)
        free = share.free_slots(share.ClickUp(token).tasks(), label, guest, part, share.episode_date(video), taken)
        days = ["lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim."]
        out = []
        for t in free:
            d = share.post_date(t)
            out.append(f"{days[d.weekday()]} {d.strftime('%d.%m')}" if t.get("due_date") else "sans date")
        return out

    def reel_share(self, ep: Episode, n: int, item: dict, taken: set[str], instagram: bool = True) -> dict:
        """Validated reel n → its ClickUp place (Instagram: the episode's next free « Reel k/N » slot, else a new
        « Reel · … » task; TikTok + Shorts only: a « Short · … » task), then Drive (« BTR Reels / <guest> », video +
        cover named MMDD_EPn_GUEST_FEED|SHORTS_TITLE, MMDD = planned date of the ClickUp task, else today; viewable by
        link), then the task gets the links, captions and cover, status approved. Drive and ClickUp are independent:
        one failing does not block the other. Returns what was done and why not."""
        from . import share
        sec = share.Secrets(self.cfg.data_dir)
        client = self.cfg.youtube_client[:2]
        title = item.get("title") or f"Reel {n}"
        guest = ep.get("guest_name") or ""
        part = part_number(ep)
        label = share.episode_label(guest, part) or self.reel_title(ep)
        url = f"https://www.youtube.com/watch?v={ep.video_id}"
        out: dict = {"links": dict(item.get("links") or {}), "drive_ids": dict(item.get("drive_ids") or {})}
        cu = task = kind = None
        # 1. ClickUp: where the reel goes (its date names the files)
        try:
            cu = share.ClickUp(sec.get("clickup_token"))
            try:
                video = self.yt.video(ep.video_id)
            except Exception:  # noqa: BLE001
                video = {}
            ep_date = share.episode_date(video)
            tid, kind = item.get("clickup_task"), item.get("clickup_kind")
            if tid:
                try:
                    task = cu.task(tid)
                except RuntimeError:
                    task = None                                     # deleted in ClickUp meanwhile
            if task and not kind:                                   # validated before the Instagram choice existed
                kind = "slot" if re.match(r"Reel\s+\d+\s*/\s*\d+", task.get("name", "")) else "ig_new"
            if task and (kind == "short") == instagram:             # Loïc changed his mind: undo the old place
                if kind == "slot":
                    orig = item.get("clickup_orig") or {}
                    old = task.get("markdown_description") or task.get("description") or ""
                    head = (re.match(r"(Reel\s+\d+\s*/\s*\d+)", task.get("name", "")) or [None, "Reel"])[1]
                    cu.update(task["id"], name=orig.get("name") or f"{head} · {label}",
                              markdown_content=orig.get("desc") or old.split(share.MARK)[0].rstrip(),
                              status="to generate")
                else:
                    cu.delete(task["id"])                           # a task the bot made itself
                out["clickup_freed"] = task.get("name", "")
                task, kind = None, None
            if task is None and instagram:
                slot = share.pick_slot(cu.tasks(), label, guest, part, ep_date, taken)
                if slot:
                    task, kind = cu.task(slot["id"]), "slot"
                    out["clickup_orig"] = {"name": task.get("name", ""),
                                           "desc": task.get("markdown_description") or task.get("description") or ""}
            if task is None:
                kind = "ig_new" if instagram else "short"
                name = f"{'Reel' if instagram else 'Short'} · {label} · {title}"[:200]
                fields = [{"id": share.F_EPISODE, "value": label}, {"id": share.F_FORMAT, "value": share.CLIP},
                          {"id": share.F_IG, "value": share.IG_TODO if instagram else share.IG_NO},
                          {"id": share.F_TT, "value": share.TT_TODO}, {"id": share.F_YT, "value": share.YT_TODO}]
                if instagram:
                    fields.append({"id": share.F_PLACEMENT, "value": share.REELS_TAB})
                task = cu.create(name=name, markdown_content=share.WHERE_IG if instagram else share.WHERE_SHORT,
                                 status="approved", custom_fields=fields)
                task.setdefault("name", name)
                task.setdefault("markdown_description", share.WHERE_IG if instagram else share.WHERE_SHORT)
                out["clickup_new"] = True
        except share.NotConnected as e:
            out["clickup_error"] = str(e)
        except Exception as e:  # noqa: BLE001
            log.exception("clickup")
            out["clickup_error"] = str(e)[-300:]
        # 2. Drive: one folder per guest, files named for the calendar
        base = share.file_base(share.post_date(task), self.ep_number(ep), guest or self.reel_title(ep), instagram, title)
        out["file_base"] = base
        try:
            d = share.Drive(sec, client)
            root = sec.get("drive_root") or d.folder(share.FOLDER)
            sec.set(drive_root=root)
            sub = d.folder(guest or self.reel_title(ep), root)
            out["links"]["folder"] = d.folder_link(sub)
            ids = out["drive_ids"]
            for key, link in out["links"].items():                 # files uploaded before their ids were kept
                if key in ("video", "cover") and key not in ids and share.file_id(link):
                    ids[key] = share.file_id(link)
            st = Path(item["file"]).stat()
            sig = f"{st.st_size}-{int(st.st_mtime)}"
            f = d.put(Path(item["file"]), sub, f"{base}.mp4", "video/mp4", ids.get("video"),
                      same=ids.get("video_sig") == sig)           # same file: renamed / moved only, no upload
            ids["video"], ids["video_sig"], out["links"]["video"] = f["id"], sig, f["webViewLink"]
            if item.get("cover") and Path(item["cover"]).exists():
                f = d.put(Path(item["cover"]), sub, f"{base}_COVER.jpg", "image/jpeg", ids.get("cover"))
                ids["cover"], out["links"]["cover"] = f["id"], f["webViewLink"]
            d.drop_empty_folders(root, keep=sub)                    # the old per-episode folders
        except share.NotConnected as e:
            out["drive_error"] = str(e)
        except Exception as e:  # noqa: BLE001
            log.exception("drive")
            out["drive_error"] = share.drive_error(e)
        # 3. ClickUp: name, status, links, captions, cover
        if task is not None:
            try:
                old = ((share.WHERE_IG if instagram else share.WHERE_SHORT) if out.get("clickup_new")
                       else task.get("markdown_description") or task.get("description") or "")
                name = share.slot_name(task.get("name", ""), label, title) if kind == "slot" else task.get("name", "")
                cur = (task.get("status") or {}).get("status", "") if isinstance(task.get("status"), dict) else ""
                st = {} if cur.lower() in share.LATER else {"status": "approved"}    # ready / scheduled / posted stay
                cu.update(task["id"], name=name, **st,
                          markdown_content=share.description(old, out["links"], item, title, url, share.today_str(),
                                                             instagram, base))
                task["name"] = name
                if kind == "slot" and (not share._field(task, share.F_EPISODE)
                                       or "of " in str(share._field(task, share.F_EPISODE))):
                    cu.set_field(task["id"], share.F_EPISODE, label)
                if item.get("cover") and Path(item["cover"]).exists() and (
                        item.get("cover_sent") != _sig(item["cover"]) or out.get("clickup_new")
                        or item.get("clickup_task") != task["id"]):
                    try:
                        cu.attach(task["id"], Path(item["cover"]))
                        out["cover_sent"] = _sig(item["cover"])
                    except Exception:  # noqa: BLE001
                        log.exception("clickup attach")
                out.update(clickup_task=task["id"], clickup_kind=kind, clickup_name=name,
                           clickup_url=task.get("url") or f"https://app.clickup.com/t/{task['id']}")
            except Exception as e:  # noqa: BLE001
                log.exception("clickup")
                out["clickup_error"] = str(e)[-300:]
        return out

    def reel_task_text(self, ep: Episode, n: int, item: dict) -> None:
        """Only the bot's block of a filed reel's ClickUp task written again (new captions / collab invites): no
        status, date, name, Drive or cover change."""
        from . import share
        tid = item.get("clickup_task")
        if not tid:
            return
        cu = share.ClickUp(share.Secrets(self.cfg.data_dir).get("clickup_token"))
        task = cu.task(tid)
        old = task.get("markdown_description") or task.get("description") or ""
        today = (re.search(r"\*\*Reel validé le ([^*]+?)\*\*", old) or [None, share.today_str()])[1]
        cu.update(tid, markdown_content=share.description(
            old, item.get("links") or {}, item, item.get("title") or f"Reel {n}",
            f"https://www.youtube.com/watch?v={ep.video_id}", today, item.get("instagram", True),
            item.get("file_base") or ""))

    # ---- YouTube Shorts of the filed reels (btrbot/shorts.py) ------------------------------------------------
    def shorts_lookup(self, rows: list[tuple[str, dict]]) -> dict:
        """rows = [(key, item)] → key → {"task_at": ClickUp date as a publishing time or None,
        "status": YouTube status of the Short already sent (None = deleted on YouTube), "checked": bool}."""
        from datetime import datetime, timezone
        from . import share, shorts
        now = datetime.now(timezone.utc)
        out = {k: {"task_at": None, "status": None, "checked": False} for k, _ in rows}
        token = share.Secrets(self.cfg.data_dir).get("clickup_token")
        if token:
            cu = share.ClickUp(token)
            for k, it in rows:
                if it.get("clickup_task"):
                    try:
                        t = cu.task(it["clickup_task"])
                        out[k]["task_at"] = shorts.due_at(t, now)
                        out[k]["cu_status"] = ((t.get("status") or {}).get("status") or "").lower()
                    except Exception:  # noqa: BLE001
                        log.exception("clickup task")
        ids = {(it.get("yt_short") or {}).get("id"): k for k, it in rows if (it.get("yt_short") or {}).get("id")}
        if ids:
            st = self.yt.statuses(list(ids))
            for vid, k in ids.items():
                out[k].update(status=st.get(vid), checked=True)
        return out

    def short_upload(self, ep: Episode, n: int, item: dict, publish_at: str) -> dict:
        """Reel n → a private YouTube Short published by YouTube itself at publish_at (or the new time, if it was
        already sent and is still waiting). Then ClickUp: YouTube field « Scheduled »; on the bot's own « Short · … »
        task, the due date becomes the publishing time (so the Drive file is named for it)."""
        from . import share
        caps = item.get("captions") or {}
        guest = ep.get("guest_name") or self.reel_title(ep)
        title = caps.get("short_title") or f"{guest} | Break The Routine"
        desc = caps.get("short_desc") or f"{guest} on Break The Routine.\n\n#BreakTheRoutine #DanceSport #Shorts"
        ys = item.get("yt_short") or {}
        locked = False
        if ys.get("id"):
            self.yt.reschedule(ys["id"], publish_at)
            vid = ys["id"]
        else:
            try:
                cat = self.yt.video(ep.video_id)["snippet"].get("categoryId") or "22"
            except Exception:  # noqa: BLE001
                cat = "22"
            tags = [t.lstrip("#") for t in re.findall(r"#\w+", desc) if t.lower() != "#shorts"]
            r = self.yt.upload_short(Path(item["file"]), title, desc, publish_at, cat, tags)
            vid = r["id"]
            locked = not (r.get("status") or {}).get("publishAt")      # YouTube refused the schedule (app not audited?)
        out = {"id": vid, "at": publish_at, "url": f"https://youtube.com/shorts/{vid}", "locked": locked}
        token = share.Secrets(self.cfg.data_dir).get("clickup_token")
        tid = item.get("clickup_task")
        if token and tid:
            try:
                cu = share.ClickUp(token)
                cu.set_field(tid, share.F_YT, share.YT_SCHEDULED)
                self.reel_status(item, "scheduled", only_from=("to generate", "generated", "approved", "ready"), cu=cu)
                if item.get("clickup_kind") in ("short", "teaser") or item.get("short_at"):   # the date chosen is kept in ClickUp
                    from . import shorts
                    ms = int(shorts.parse(publish_at).timestamp() * 1000)
                    cu.update(tid, due_date=ms, due_date_time=True)
            except Exception as e:  # noqa: BLE001
                log.exception("clickup short")
                out["clickup_error"] = str(e)[-200:]
        return out

    def reel_status(self, item: dict, status: str, only_from: tuple = (), cu=None) -> str | None:
        """ClickUp status of the reel's task → status (only when it is now one of only_from, if given).
        Returns the status it had, None when there is no task / no ClickUp."""
        from . import share
        if not item.get("clickup_task"):
            return None
        if cu is None:
            token = share.Secrets(self.cfg.data_dir).get("clickup_token")
            if not token:
                return None
            cu = share.ClickUp(token)
        cur = ((cu.task(item["clickup_task"]).get("status") or {}).get("status") or "").lower()
        if cur != status and (not only_from or cur in only_from):
            cu.update(item["clickup_task"], status=status)
        return cur

    # ---- Instagram (btrbot/instagram.py): the bot posts the reel itself at its time --------------------------
    def guest_instagram(self, ep: Episode) -> dict:
        guest = ep.get("guest_name") or ""
        try:
            desc = self.yt.video(ep.video_id)["snippet"].get("description", "")
        except Exception:  # noqa: BLE001
            desc = ""
        return self.llm.guest_instagram(guest, f"{self.reel_title(ep)}\n\n{desc}")

    def ig_prepare(self, ep: Episode, n: int, item: dict) -> dict:
        """Upload reel n to Instagram as a container ready to publish (caption, collaborators, cover, placement from
        the ClickUp task: « Grid » = also in the profile grid, else Reels tab only). Retries without the cover if
        Instagram refuses it."""
        from datetime import datetime, timezone
        from . import instagram, share
        sec = share.Secrets(self.cfg.data_dir)
        ig = instagram.Instagram(sec)
        guest = ep.get("guest_name") or ""
        caps = share.apply_handle(item.get("captions") or {}, guest, share.guest_handle(guest),   # latest @ known
                                  share.extra_collabs(guest, ep))
        grid = self.ig_grid(item)
        cover_id = (item.get("drive_ids") or {}).get("cover")
        cover = f"https://drive.usercontent.google.com/download?id={cover_id}&export=download" if cover_id else None
        collab = caps.get("collab") or []
        tries = [(cover, collab, "")]
        if cover:
            tries.append((None, collab, "Instagram a refusé la cover : mets-la à la main dans l'app (reel → Modifier → "
                                        "Couverture)."))
        if collab:
            tries.append((None, [], "Instagram a refusé la cover et/ou les invitations collab : ajoute-les à la main "
                                    "dans l'app (reel → Modifier)."))
        video = self.ig_video(item)
        for k, (cov, col, note) in enumerate(tries):
            try:
                cid = ig.container(video, caps.get("instagram") or "", col, cov, grid)
                ig.wait(cid)
                break
            except RuntimeError:
                if k == len(tries) - 1:
                    raise
                log.exception("instagram try %s", k)
        return {"container": cid, "made": datetime.now(timezone.utc).isoformat(), "grid": grid, "note": note}

    @staticmethod
    def ig_video(item: dict) -> Path:
        """The file sent to Instagram. The bot's own reels go as they are; a file Loïc exported himself (Drive teaser,
        03.11: refused by Meta « ProcessingFailedError ») is made once in Instagram's specs: H.264 1080×1920 ≤30 fps,
        ≤12 Mb/s, AAC 48 kHz, faststart."""
        src = Path(item["file"])
        if not item.get("external"):
            return src
        out = src.with_name(src.stem + "_ig2.mp4")
        if out.exists() and out.stat().st_size > 1000 and out.stat().st_mtime >= src.stat().st_mtime:
            return out
        import subprocess
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(src),
                        "-vf", "scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2,"
                               "fps=30,format=yuv420p",
                        "-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high", "-crf", "20",
                        "-maxrate", "12M", "-bufsize", "24M", "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
                        "-map", "0:v:0", "-map", "0:a:0?", "-dn", "-map_metadata", "-1",   # no timecode/data track
                        "-movflags", "+faststart", str(out)], check=True, timeout=1800)
        return out

    def ig_grid(self, item: dict) -> bool:
        """ClickUp « Instagram placement » of the reel's task: Grid = also in the profile grid (else Reels tab only)."""
        from . import share
        token, tid = share.Secrets(self.cfg.data_dir).get("clickup_token"), item.get("clickup_task")
        if not (token and tid):
            return False
        try:
            v = share._field(share.ClickUp(token).task(tid), share.F_PLACEMENT)
        except Exception:  # noqa: BLE001
            log.exception("clickup placement")
            return False
        return v in (0, "0", share.GRID) or (isinstance(v, dict) and v.get("id") == share.GRID)

    def ig_publish(self, item: dict) -> dict:
        from . import instagram, share
        sec = share.Secrets(self.cfg.data_dir)
        ig = instagram.Instagram(sec)
        cid = item["ig_post"]["container"]
        if ig.status(cid).get("status_code") == "PUBLISHED":          # an earlier try went through
            res = {"id": "", "permalink": ""}
        else:
            res = ig.publish(cid)
        token, tid = sec.get("clickup_token"), item.get("clickup_task")
        if token and tid:
            try:
                share.ClickUp(token).set_field(tid, share.F_IG, share.IG_POSTED)
            except Exception:  # noqa: BLE001
                log.exception("clickup ig posted")
        return res

    def tt_mark(self, item: dict, value: str) -> None:
        from . import share
        token, tid = share.Secrets(self.cfg.data_dir).get("clickup_token"), item.get("clickup_task")
        if token and tid:
            cu = share.ClickUp(token)
            cu.set_field(tid, share.F_TT, value)
            share.close_if_posted(cu, tid)

    def ig_mark(self, item: dict, value: str) -> None:
        from . import share
        token, tid = share.Secrets(self.cfg.data_dir).get("clickup_token"), item.get("clickup_task")
        if token and tid:
            cu = share.ClickUp(token)
            cu.set_field(tid, share.F_IG, value)
            share.close_if_posted(cu, tid)

    def short_posted(self, item: dict) -> None:
        from . import share
        token = share.Secrets(self.cfg.data_dir).get("clickup_token")
        if token and item.get("clickup_task"):
            cu = share.ClickUp(token)
            cu.set_field(item["clickup_task"], share.F_YT, share.YT_POSTED)
            share.close_if_posted(cu, item["clickup_task"])

    def ep_number(self, ep: Episode) -> int | None:
        """BTR episode number of the guest (Kiera Brunton = 1 … Oti Mabuse = 13; both parts share it). A new guest
        gets the next number the first time a reel of theirs is filed; Loïc can correct it (ep["ep_number"])."""
        from . import share
        if ep.get("ep_number"):
            return int(ep["ep_number"])
        guest = ep.get("guest_name") or ""
        if not guest:
            return None
        path = self.cfg.data_dir / "ep_numbers.json"
        try:
            nums = json.loads(path.read_text())
        except Exception:  # noqa: BLE001
            nums = dict(share.EP_NUMBERS)
        key = share.guest_key(guest)
        if key not in nums:
            nums[key] = max(nums.values() or [0]) + 1
            path.write_text(json.dumps(nums, ensure_ascii=False, indent=1))
        return int(nums[key])

    def _cover_from_edit(self, work: Path, cdir: Path) -> list[dict]:
        """Fallback stills from the edit itself (1080×1920, no subtitles): guest frames only."""
        import cv2

        from . import reels as R
        cdir.mkdir(parents=True, exist_ok=True)
        edit = json.loads((work / "edit.json").read_text())
        dur = edit["frames"] / edit["fps"]
        out = []
        for i, t in enumerate([dur * k / 9 for k in range(1, 9)]):
            jpg = cdir / f"e_{i:02d}.jpg"
            R.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", work / "base.mp4", "-frames:v", "1",
                   "-q:v", "2", jpg])
            img = cv2.imread(str(jpg))
            k = R.classify(img, self.faces) if img is not None else {"kind": "none"}
            if k["kind"] in ("guest", "unsure") and R.layout_at(edit["layout"], t) != "split":
                out.append({"file": jpg.name, "t": round(t, 2), **k["face"]})
        return out
