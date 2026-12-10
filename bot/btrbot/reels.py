"""Reels cut from the latest episode (workflow: claude/btr-reels-workflow.md in the Claude project).

1. Claude proposes 10 moments from the transcript, Loïc ticks the ones he wants (6 a week).
2. For each: the bot downloads only that section in 4K, transcribes it word by word (Parakeet, on the server),
   finds the exact first/last words, cuts the long silences (found on the sound itself, at the quietest 10 ms),
   follows the source edit shot by shot (guest close-up, Marius close-up, or the wide shot of both → split screen:
   guest on top, Marius below), renders 1080×1920 on an exact frame grid (any frame rate), brings the sound to
   −14 LUFS (two passes, peak limited, no music) and burns the v3 subtitles.
3. Subtitles show only words the speaker really says (they come from the transcription of the same audio).
"""
import json
import math
import re
import shutil
import subprocess
import time
import wave
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import numpy as np

YT = "https://www.youtube.com/watch?v={}"
OUT_W, OUT_H = 1080, 1920
FRAMING = 2           # bump when the picture of the edit changes: kept edits of an older framing are made again
PAD = 6.0                 # seconds downloaded before/after the moment, to find the exact words
MIN_LEN, MAX_LEN = 15.0, 90.0
GAP_CUT, GAP_KEEP = 0.40, 0.14   # silences longer than GAP_CUT are cut down to GAP_KEEP
END_TAIL = 0.40           # a breath after the last word (~10 frames) instead of a dry cut, if the pause allows it
LOCATE_MIN = 70           # below this fuzzy score the moment is not in the clip: fail instead of cutting elsewhere
TARGET_LUFS = -14.0
TG_LIMIT = 49 * 2 ** 20   # Telegram bots cannot send files over 50 MB
ASR_DIR = "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8"


class NotInClip(RuntimeError):
    """The first or last words of the moment are not in the section downloaded."""


@dataclass
class Word:
    text: str
    start: float
    end: float


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9']", "", (s or "").lower().replace("’", "'"))


def run(cmd: list, **kw) -> subprocess.CompletedProcess:
    kw.setdefault("timeout", 1200)                     # no ffmpeg call may hang the queue
    return subprocess.run([str(c) for c in cmd], check=True, capture_output=True, text=True, **kw)


# ---------------------------------------------------------------- download
def section_bounds(start: float, end: float) -> tuple[int, int]:
    """Whole seconds around the moment: a section that starts on a whole second keeps picture and sound aligned."""
    return max(0, int(math.floor(start - PAD))), int(math.ceil(end + PAD))


def download_section(video_id: str, a: int, b: int, dest: Path, cookies: Path | None, height: int = 2160) -> Path:
    """Only [a, b] seconds of the episode, best quality up to 4K (or `height`). VP9/H.264 preferred over AV1."""
    import yt_dlp
    from yt_dlp.utils import download_range_func
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    opts = {
        "format": (f"bv*[height<={height}][vcodec^=vp09]+ba/bv*[height<={height}][vcodec^=avc1]+ba/bv*[height<={height}]+ba/b"
                   if height >= 2160 else f"bv*[height<={height}][vcodec^=avc1]/bv*[height<={height}]/b[height<={height}]"),
        "merge_output_format": "mp4", "outtmpl": str(dest.with_suffix(".%(ext)s")),
        "download_ranges": download_range_func(None, [(a, b)]),
        "quiet": True, "no_warnings": True, "noprogress": True, "socket_timeout": 30, "retries": 3,
    }
    if cookies and cookies.exists():
        opts["cookiefile"] = str(cookies)
    with yt_dlp.YoutubeDL(opts) as y:
        y.download([YT.format(video_id)])
    if not dest.exists():
        found = sorted(dest.parent.glob(dest.stem + ".*"))
        if not found:
            raise RuntimeError("téléchargement de l'extrait vide")
        found[0].replace(dest)
    return dest


def probe(path: Path) -> dict:
    r = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height,r_frame_rate:format=duration", "-of", "json", path])
    j = json.loads(r.stdout)
    s = j["streams"][0]
    rate = Fraction(s["r_frame_rate"]) if s.get("r_frame_rate", "0/0") != "0/0" else Fraction(25)
    return {"w": int(s["width"]), "h": int(s["height"]), "fps": float(rate), "rate": f"{rate.numerator}/{rate.denominator}",
            "duration": float(j["format"]["duration"])}


# ---------------------------------------------------------------- speech → words
def audio_offset(section_start: float, fps: float) -> float:
    """A section cut from a whole second starts its picture on the next frame boundary: at 29.97 or 23.976 fps the
    sound starts a few ms earlier than the picture. Skipping that much sound keeps them aligned (0 at 25/50 fps)."""
    return max(0.0, math.ceil(section_start * fps - 1e-6) / fps - section_start)


def extract_wav(src: Path, dest: Path, offset: float = 0.0) -> Path:
    af = ["-af", f"atrim=start={offset:.6f},asetpts=PTS-STARTPTS"] if offset > 1e-4 else []
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-vn", *af, "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", dest])
    return dest


def read_wav(path: Path) -> tuple[int, np.ndarray]:
    with wave.open(str(path), "rb") as w:
        sr = w.getframerate()
        data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    return sr, data.astype(np.float32) / 32768.0


class Transcriber:
    """NVIDIA Parakeet TDT 0.6B (int8) through sherpa-onnx, on CPU: words with their start/end times."""

    def __init__(self, models_dir: Path, threads: int = 2):
        import sherpa_onnx
        d = Path(models_dir) / ASR_DIR
        if not (d / "encoder.int8.onnx").exists():
            raise RuntimeError(f"modèle de transcription absent ({d}) : relancer install.sh")
        self.rec = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=str(d / "encoder.int8.onnx"), decoder=str(d / "decoder.int8.onnx"),
            joiner=str(d / "joiner.int8.onnx"), tokens=str(d / "tokens.txt"),
            num_threads=threads, model_type="nemo_transducer", decoding_method="greedy_search")

    def words(self, wav: Path, chunk: float = 50.0) -> list[Word]:
        sr, x = read_wav(wav)
        if len(x) < sr // 2:
            raise RuntimeError("pas de son dans l'extrait téléchargé (vidéo encore en traitement chez YouTube ?)")
        out: list[Word] = []
        step = int(chunk * sr)
        pos = 0
        while pos < len(x):
            # cut chunks in the quietest spot of the last 6 s, never in the middle of a word
            stop = min(len(x), pos + step)
            if stop < len(x):
                win = x[stop - 6 * sr:stop]
                e = np.convolve(win ** 2, np.ones(sr // 20), "same")
                stop = stop - 6 * sr + int(np.argmin(e))
            if len(x) - stop < 2 * sr:      # 03.11: a tail of a few samples crashed Parakeet (« Invalid input shape {0,128} »)
                stop = len(x)
            out += self._decode(x[pos:stop], sr, pos / sr)
            pos = stop
        return out

    def _decode(self, samples: np.ndarray, sr: int, offset: float) -> list[Word]:
        if len(samples) < int(0.3 * sr):    # too short to hold a word (and too short for the encoder)
            return []
        s = self.rec.create_stream()
        s.accept_waveform(sr, samples)
        self.rec.decode_stream(s)
        r = s.result
        toks, ts = list(r.tokens), list(r.timestamps)
        durs = list(getattr(r, "durations", []) or [])
        total = len(samples) / sr
        words: list[Word] = []
        for i, (tok, t) in enumerate(zip(toks, ts)):
            t = float(t)
            end = t + float(durs[i]) if i < len(durs) and durs[i] else (float(ts[i + 1]) if i + 1 < len(ts) else total)
            new_word = tok.startswith((" ", "▁")) or not words
            piece = tok.replace("▁", " ").strip()
            if not piece:
                continue
            if words and re.fullmatch(r"[^\w']+", piece):
                words[-1].text += piece        # punctuation sticks to the word, without stretching its end time
            elif words and not new_word:
                words[-1].text += piece
                words[-1].end = offset + end
            else:
                words.append(Word(piece, offset + t, offset + end))
        for a, b in zip(words, words[1:]):     # never let a word end after the next one starts
            a.end = min(max(a.end, a.start + 0.05), b.start)
        return words


# ---------------------------------------------------------------- the sound itself (silences)
class Energy:
    """Loudness of the clip every 10 ms: where speech really stops, and the quietest spot to cut."""
    HOP = 0.01

    def __init__(self, wav: Path):
        sr, x = read_wav(wav)
        n = int(sr * self.HOP)
        frames = len(x) // n
        rms = np.sqrt(np.mean(x[:frames * n].reshape(frames, n) ** 2, axis=1) + 1e-12) if frames else np.zeros(1)
        self.db = 20 * np.log10(rms + 1e-9)
        live = self.db[self.db > -90] if frames else self.db    # digital silence (inserted gaps) would skew the floor
        p10, p90 = (np.percentile(live, 10), np.percentile(live, 90)) if len(live) else (-60.0, -20.0)
        self.thr = float(min(max(p10 + 8, -50.0), p90 - 15))

    def _i(self, t: float) -> int:
        return int(np.clip(round(t / self.HOP), 0, len(self.db) - 1))

    def quiet(self, t0: float, t1: float) -> float:
        a, b = self._i(min(t0, t1)), self._i(max(t0, t1))
        if b <= a:
            return (t0 + t1) / 2
        return (a + int(np.argmin(self.db[a:b + 1]))) * self.HOP

    def silence(self, t0: float, t1: float, min_len: float = 0.05) -> tuple[float, float] | None:
        """Longest silent stretch in [t0, t1] (start, end) of at least `min_len` s, or None. (The closure inside a word,
        a few ms, is never taken for a pause.)"""
        a, b = self._i(t0), self._i(t1)
        best, cur, best_run = 0, None, None
        for k in range(a, b + 1):
            if self.db[k] < self.thr:
                cur = k if cur is None else cur
                if k - cur + 1 > best:
                    best, best_run = k - cur + 1, (cur, k)
            else:
                cur = None
        if not best_run or best * self.HOP < min_len:
            return None
        return best_run[0] * self.HOP, (best_run[1] + 1) * self.HOP


# ---------------------------------------------------------------- the moment inside the clip
def _find(words: list[Word], phrase: str, lo: int = 0, hi: int | None = None, end: bool = False) -> tuple[int, float]:
    """Index of the word where `phrase` best starts (or ends, with end=True) — fuzzy, over windows a couple of words
    shorter or longer (the model may drop or add a small word) — and the score 0-100."""
    from rapidfuzz import fuzz
    target = [norm(w) for w in phrase.split() if norm(w)]
    if not target or not words:
        return -1, 0.0
    hi = len(words) if hi is None else min(hi, len(words))
    toks = [norm(w.text) for w in words]
    key = " ".join(target)
    best, best_i = 0.0, -1
    n = len(target)
    for i in range(lo, max(lo, hi - 1) + 1):
        if i >= len(toks):
            break
        for size in (n, n - 1, n + 1, n - 2, n + 2):
            if size < 1 or i + size > len(toks):
                continue
            sc = fuzz.ratio(key, " ".join(toks[i:i + size])) - 2 * abs(size - n)
            if sc > best:
                best, best_i = sc, (i + size - 1 if end else i)
    return best_i, best


def locate(words: list[Word], first_words: str, last_words: str) -> tuple[int, int, float]:
    """(first word index, last word index, confidence) of the moment in the transcribed clip.
    Fails when the words are not really there, rather than cutting another passage."""
    i0, s0 = _find(words, first_words)
    if i0 < 0 or s0 < LOCATE_MIN:
        raise NotInClip(f"je ne retrouve pas le début de l'extrait dans le son (score {s0:.0f}/100)")
    i1, s1 = _find(words, last_words, i0 + 1, end=True)
    if i1 < 0 or s1 < LOCATE_MIN:
        raise NotInClip(f"je ne retrouve pas la fin de l'extrait dans le son (score {s1:.0f}/100)")
    if i1 <= i0:
        raise RuntimeError("début et fin de l'extrait dans le mauvais ordre")
    return i0, i1, min(s0, s1)


def finish_sentence(words: list[Word], i1: int, max_words: int = 8, max_gap: float = 0.30) -> int:
    """The model's last words can stop one word short of the end of the sentence ("give" instead of "give me"):
    carry on to the end of the sentence while the speech flows (no pause), at most a few words."""
    k = i1
    for _ in range(max_words):
        if re.search(r"[.?!…]$", words[k].text) or k + 1 >= len(words) or words[k + 1].start - words[k].end > max_gap:
            break
        k += 1
    if k != i1 and not re.search(r"[.?!…]$", words[k].text):
        return i1                       # no sentence end close by: keep the model's end
    return k


def compare_with_srt(words: list[Word], cues: list, t0: float) -> tuple[list[Word], list[dict]]:
    """Where the speech model and Loïc's DaVinci SRT do not hear the same words. Neither is taken as the truth:
    each disagreement is decided later (by Claude, choosing ONE of the two versions) and shown to Loïc.
    `t0` = episode time of the clip's 0. Returns the words (where both agree, with the SRT's capitals and punctuation:
    same letters, so not a change of word) and the disagreements [{i1, i2, audio, srt, srt_words}] (audio words i1..i2)."""
    from difflib import SequenceMatcher
    if not words or not cues:
        return words, []
    a, b = t0 + words[0].start - 3, t0 + words[-1].end + 3
    ref: list[tuple[str, float, float]] = []
    for c in cues:
        if c.end < a or c.start > b:
            continue
        toks = c.text.split()
        step = (c.end - c.start) / max(len(toks), 1)
        ref += [(t, c.start + i * step - t0, c.start + (i + 1) * step - t0) for i, t in enumerate(toks)]
    if not ref:
        return words, []
    ka, kb = [norm(w.text) for w in words], [norm(t) for t, _, _ in ref]
    ops = SequenceMatcher(None, ka, kb, autojunk=False).get_opcodes()
    eq = [o for o in ops if o[0] == "equal"]
    if not eq or sum(o[2] - o[1] for o in eq) < 0.5 * len(words):
        return words, []                # the SRT does not cover this clip well
    lo, hi = eq[0][1], eq[-1][2]        # only inside the stretch both agree on
    words = list(words)
    for tag, i1, i2, j1, j2 in eq:
        for i, j in zip(range(i1, i2), range(j1, j2)):
            words[i] = Word(ref[j][0], words[i].start, words[i].end)
    diffs = []
    for tag, i1, i2, j1, j2 in ops:
        if tag in ("equal", "delete") or i1 < lo or i1 > hi:
            continue                    # agreement, or words only the audio has (stutters, kept as heard)
        srt_words = [r[0] for r in ref[j1:j2]]
        if tag == "insert":             # words only the SRT has: placed in the gap, if there is room for them
            prev_end = words[i1 - 1].end if i1 > 0 else 0.0
            nxt = words[i1].start if i1 < len(words) else prev_end
            if nxt - prev_end < 0.12 * len(srt_words):
                continue
            span = (prev_end, nxt)
        else:
            span = (words[i1].start, words[i2 - 1].end)
        n = len(srt_words)
        sw = [Word(t, span[0] + (span[1] - span[0]) * k / n, span[0] + (span[1] - span[0]) * (k + 1) / n)
              for k, t in enumerate(srt_words)]
        diffs.append({"i1": i1, "i2": i2, "audio": " ".join(w.text for w in words[i1:i2]), "srt": " ".join(srt_words),
                      "t": span[0], "srt_words": sw,
                      "context": " ".join(w.text for w in words[max(0, i1 - 8):min(len(words), i2 + 8)])})
    return words, diffs


def apply_choices(words: list[Word], diffs: list[dict], picks: dict) -> list[Word]:
    """Takes the SRT version where it was chosen (picks[k] == "srt"), the audio version everywhere else."""
    out, pos = [], 0
    for k, d in enumerate(diffs):
        out += words[pos:d["i1"]]
        out += d["srt_words"] if picks.get(k) == "srt" else words[d["i1"]:d["i2"]]
        pos = d["i2"]
    return out + words[pos:]


def apply_fixes(words: list[Word], fixes: list[dict]) -> tuple[list[Word], list[str]]:
    """Loïc's own corrections ("c'est Motsi, pas Muti"): the words he names are replaced by his, on the same
    timing. He listened to it, so his version wins. Returns the words and the corrections not found."""
    from rapidfuzz import fuzz
    missing = []
    for fx in fixes or ():
        src, dst = str(fx.get("from", "")).split(), str(fx.get("to", "")).split()
        if not src or not dst:
            continue
        flat = "".join(norm(t) for t in src)
        at, n = -1, len(src)
        # exact first (spaces aside: "check list" = "checklist"), over windows of nearby sizes
        for size in dict.fromkeys([len(src), len(src) - 1, len(src) + 1, 1, 2]):
            if size < 1:
                continue
            hit = next((i for i in range(0, len(words) - size + 1)
                        if "".join(norm(w.text) for w in words[i:i + size]) == flat), -1)
            if hit >= 0:
                at, n = hit, size
                break
        if at < 0:                       # else a close match of the same length (his spelling may differ a bit)
            key = " ".join(norm(t) for t in src)
            best = 0.0
            for i in range(0, max(0, len(words) - len(src)) + 1):
                sc = fuzz.ratio(key, " ".join(norm(w.text) for w in words[i:i + len(src)]))
                if sc > best:
                    best, at = sc, i
            if best < 90:
                missing.append(" ".join(src))
                continue
        a, b = words[at].start, words[at + n - 1].end
        trail = re.search(r"[^\w']*$", words[at + n - 1].text).group(0)
        new = [Word(t, a + (b - a) * k / len(dst), a + (b - a) * (k + 1) / len(dst)) for k, t in enumerate(dst)]
        if trail and not re.search(r"[^\w']$", new[-1].text):
            new[-1].text += trail        # keep the punctuation that was there
        words = words[:at] + new + words[at + n:]
    return words, missing


def keep_ranges(words: list[Word], i0: int, i1: int, energy: Energy, start_shift: float = 0.0, end_shift: float = 0.0,
                cut_phrases: list[str] = ()) -> tuple[list[tuple[float, float]], list[str]]:
    """Time ranges of the clip to keep, and the asked phrases that were not found. Long silences (measured on the
    sound) are shortened to GAP_KEEP; asked phrases are removed; every cut falls at a quiet spot between words, never
    inside the last word. Start/end shifts move the edges and every range is clipped to them."""
    removed: set[int] = set()
    missing: list[str] = []
    for ph in cut_phrases or ():
        j, sc = _find(words, ph, i0, i1 + 1)
        if j >= 0 and sc >= 85:
            removed.update(range(j, min(i1 + 1, j + len(ph.split()))))
        else:
            missing.append(ph)
    idx = [k for k in range(i0, i1 + 1) if k not in removed]
    if not idx:
        raise RuntimeError("rien à garder")

    def after(k: int) -> tuple[float, float]:
        """The pause after word k: from the end of its sound to the next word."""
        nxt = words[k + 1].start if k + 1 < len(words) else words[k].end + 0.8
        # a real pause (≥ 120 ms) anywhere after the word starts: the speech model often stretches the last word of a
        # sentence over the pause. Else a short one, but only near its end (never the closure inside a word).
        sil = energy.silence(words[k].start + 0.05, nxt + 0.05, 0.12) or \
            energy.silence(max(words[k].start + 0.05, words[k].end - 0.08), nxt + 0.05, 0.05)
        if sil:
            return sil
        e = max(energy.quiet(words[k].end, min(nxt, words[k].end + 0.12)), words[k].end - 0.03)
        return e, max(e, nxt)

    first, last = words[idx[0]], words[idx[-1]]
    # edges (start: just before the first word; end: where the last word's sound stops), then Loïc's shifts
    a = energy.quiet(first.start - 0.25, first.start - 0.02)
    if start_shift:
        a = energy.quiet(first.start + start_shift - 0.3, first.start + start_shift + 0.3)
    s_end, nxt_start = after(idx[-1])
    # the end: a breath after the last word's sound, unless the next word comes sooner (then just before it)
    has_next = idx[-1] + 1 < len(words)
    room = nxt_start - 0.06 if has_next else s_end + END_TAIL
    ceiling = nxt_start - 0.01 if has_next else s_end + END_TAIL      # never into the next word
    b = min(max(min(s_end + END_TAIL, room), s_end, last.end - 0.03), ceiling)
    if end_shift:
        b = energy.quiet(b + end_shift - 0.3, b + end_shift + 0.3)
    # inner cuts: long pauses, removed phrases
    ranges: list[list[float]] = [[min(a, first.start), None]]
    for p, q in zip(idx, idx[1:]):
        if q != p + 1:                                   # a removed phrase: from after p to before q
            l0, l1 = after(p)
            r0, r1 = after(q - 1)
            ranges[-1][1] = l0 + min(GAP_KEEP / 2, (l1 - l0) / 2)
            ranges.append([r1 - min(GAP_KEEP / 2, (r1 - r0) / 2), None])
            continue
        g0, g1 = after(p)
        if g1 - g0 > GAP_CUT and g1 <= words[q].start + 0.1:
            ranges[-1][1] = g0 + GAP_KEEP / 2
            ranges.append([g1 - GAP_KEEP / 2, None])
    ranges[-1][1] = max(b, last.end)
    clipped = [(max(x, a), min(y, b)) for x, y in ranges]
    out = [(float(x), float(y)) for x, y in clipped if y > x + 0.05]
    if not out:
        raise RuntimeError("rien à garder après la retouche : le début et la fin se croisent")
    return out, missing


def snap_to_cuts(ranges: list[tuple[float, float]], cuts: list[float], words: list[Word]) -> list[tuple[float, float]]:
    """A range that starts (ends) a few frames before (after) a camera switch, in the pause around the words, starts
    (ends) on the switch instead: no 1-2 frame flash of the previous shot."""
    starts = [w.start for w in words]
    ends = [w.end for w in words]
    out = []
    for a, b in ranges:
        ws = min((s for s in starts if s >= a - 0.02), default=a)
        we = max((e for e in ends if e <= b + 0.02), default=b)
        for c in cuts:
            if a < c <= a + 0.3 and c <= ws + 0.03:
                a = c
            if b - 0.3 <= c < b and c >= we - 0.03:
                b = c
        if b > a + 0.05:
            out.append((a, b))
    return out


# ---------------------------------------------------------------- shots of the source edit
def scene_cuts(src: Path, a: float, b: float) -> list[float]:
    """Camera switches in the source between a and b (clip times)."""
    r = subprocess.run(["ffmpeg", "-hide_banner", "-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", str(src), "-an",
                        "-vf", "scale=320:-2,scdet=threshold=12", "-f", "null", "-"], capture_output=True, text=True)
    return sorted(a + float(m) for m in re.findall(r"lavfi\.scd\.time:\s*([\d.]+)", r.stderr))


def sample_frames(src: Path, a: float, b: float, out_dir: Path, fps: float = 3.0) -> list[tuple[float, Path]]:
    out_dir.mkdir(parents=True, exist_ok=True)
    for p in out_dir.glob("s_*.jpg"):
        p.unlink()
    run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", src, "-an",
         "-vf", f"fps={fps},scale=1280:-2", "-q:v", "4", out_dir / "s_%05d.jpg"])
    files = sorted(out_dir.glob("s_*.jpg"))
    return [(a + (int(p.stem[2:]) - 1) / fps + 0.5 / fps, p) for p in files]


WIDE_MAX = 0.17      # biggest face height (fraction of the frame) still read as a wide shot of both


def classify(img, faces) -> dict:
    """What the frame shows: one person (guest / marius), both (wide shot), or nobody we can use."""
    from .faces import MATCH, NOT_MATCH
    if img is None:
        return {"kind": "none"}
    H, W = img.shape[:2]
    fs = [f for f in faces.analyse(img) if f.score > 0.8 and f.box[3] / H > 0.05]
    fs.sort(key=lambda f: -f.box[3])
    if not fs:
        return {"kind": "none"}

    def info(f):
        x, y, w, h = f.box
        return {"cx": (x + w / 2) / W, "cy": (y + h / 2) / H, "fh": h / H, "fw": w / W, "top": y / H,
                "score": float(f.score), "sim": f.sim_marius}
    if len(fs) >= 2 and fs[0].box[3] / H <= 0.30:
        # a wide shot: Marius (best match) and the biggest other face, at comparable sizes
        mf = max(fs, key=lambda f: f.sim_marius)
        gf = [f for f in fs if f is not mf][0]
        # Loïc 10.12 (Flavia reel 9 at 9 s: split screen on a close-up of Marius): his close-up (face 22 % of the
        # height) also caught a small face far behind him (10 %, score 0.8), which passed the old 40 % size rule. A
        # real wide shot has both faces small and alike: the bigger one ≤ WIDE_MAX of the height, sizes within 60 %.
        if (mf.sim_marius >= NOT_MATCH and min(mf.box[3], gf.box[3]) >= 0.6 * max(mf.box[3], gf.box[3])
                and max(mf.box[3], gf.box[3]) / H <= WIDE_MAX):
            return {"kind": "both", "marius": info(mf), "guest": info(gf)}
        # Two guests on one camera, no Marius (Loïc 25.11, EP17 Amanda & Sarah): split screen, left guest on top
        a, b = fs[0], fs[1]
        if (max(a.sim_marius, b.sim_marius) < NOT_MATCH and b.box[3] >= 0.5 * a.box[3]
                and abs((a.box[0] + a.box[2] / 2) - (b.box[0] + b.box[2] / 2)) > 0.15 * W):
            left, right = sorted((a, b), key=lambda f: f.box[0])
            return {"kind": "both", "guest": info(left), "marius": info(right), "duo": True}
    f = info(fs[0])
    who = "marius" if f["sim"] >= MATCH else ("guest" if f["sim"] < NOT_MATCH else "unsure")
    return {"kind": who, "face": f}


def _median(items: list[dict], key: str) -> float:
    return float(np.median([i[key] for i in items]))


def shot_layouts(samples: list[tuple[float, dict]], cuts: list[float], a: float, b: float) -> list[dict]:
    """One layout per source shot: [{a, b, kind, ...face positions}]."""
    bounds = [a] + [c for c in cuts if a + 0.05 < c < b - 0.05] + [b]
    shots = []
    for s, e in zip(bounds, bounds[1:]):
        inside = [c for t, c in samples if s <= t < e] or [c for t, c in samples if abs(t - (s + e) / 2) < 0.7]
        kinds = [c["kind"] for c in inside if c["kind"] != "none"]
        if not kinds:
            shots.append({"a": s, "b": e, "kind": "center"})
            continue
        kind = max(set(kinds), key=kinds.count)
        if kind == "unsure":
            kind = "guest"
        if kind == "both":
            both = [c for c in inside if c["kind"] == "both"]
            shots.append({"a": s, "b": e, "kind": "split",
                          "guest": {k: _median([c["guest"] for c in both], k) for k in ("cx", "cy", "fh")},
                          "marius": {k: _median([c["marius"] for c in both], k) for k in ("cx", "cy", "fh")}})
        else:
            faces_ = [c["face"] for c in inside if c["kind"] in (kind, "unsure") and "face" in c] or \
                     [c["face"] for c in inside if "face" in c]
            xs = [f["cx"] for f in faces_]
            shots.append({"a": s, "b": e, "kind": kind, **{k: _median(faces_, k) for k in ("cx", "cy", "fh")},
                          "cx_lo": float(np.percentile(xs, 5)), "cx_hi": float(np.percentile(xs, 95)),
                          "cy_top": float(min(f["cy"] - f["fh"] / 2 for f in faces_)),
                          "fh_max": float(max(f["fh"] for f in faces_))})
    merged: list[dict] = []
    for sh in shots:   # a mis-detected flash (< 0.35 s) joins the previous shot: no flickering framing
        if merged and sh["b"] - sh["a"] < 0.35:
            merged[-1]["b"] = sh["b"]
        else:
            merged.append(sh)
    return merged


def rescue_center(shots: list[dict], clip: Path, faces, work: Path) -> int:
    """A shot where the 1280 px samples found nobody was framed on the middle of the picture: on Joanna's reel 4
    (Loïc 17.11) the wide shot showed the porthole of the set and not her. Look again on the full-resolution clip
    (3 frames), with a lower detector score and smaller faces allowed. Two people at comparable sizes = the usual wide
    shot → split screen, guest on top, Marius below (Loïc 18.11: the same opening shot then came out as a guest crop);
    one person = the crop follows them (the guest first). Returns how many shots were rescued."""
    from .faces import MATCH
    import cv2
    work.mkdir(parents=True, exist_ok=True)
    done = 0
    for i, sh in enumerate(shots):
        if sh["kind"] != "center":
            continue
        singles, pairs = [], []
        for k in (0.25, 0.5, 0.75):
            t = sh["a"] + (sh["b"] - sh["a"]) * k
            out = work / f"rescue_{i}_{int(k * 100)}.jpg"
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.3f}", "-i", str(clip), "-frames:v", "1",
                            "-q:v", "2", str(out)], check=False)
            img = cv2.imread(str(out))
            if img is None:
                continue
            H, W = img.shape[:2]
            fs = sorted([f for f in faces.analyse(img, min_score=0.5) if f.box[3] / H > 0.02], key=lambda f: -f.box[3])
            if not fs:
                continue

            def info(f):
                x, y, w, h = f.box
                return {"cx": (x + w / 2) / W, "cy": (y + h / 2) / H, "fh": h / H}
            far = [g for g in fs[1:] if g.box[3] >= 0.4 * fs[0].box[3]
                   and abs((g.box[0] + g.box[2] / 2) - (fs[0].box[0] + fs[0].box[2] / 2)) > 0.15 * W]
            if far:                                   # two people sitting apart (not a face in the background)
                two = [fs[0], far[0]]
                mf = max(two, key=lambda f: f.sim_marius)
                gf = two[0] if two[1] is mf else two[1]
                pairs.append({"marius": info(mf), "guest": info(gf)})
                continue
            guests = [f for f in fs if f.sim_marius < MATCH]
            f = max(guests or fs, key=lambda f: f.box[3])
            singles.append({"kind": "guest" if f.sim_marius < MATCH else "marius", **info(f)})
        if pairs and len(pairs) >= len(singles):
            sh.update({"kind": "split", "rescued": True,
                       "guest": {k: _median([p["guest"] for p in pairs], k) for k in ("cx", "cy", "fh")},
                       "marius": {k: _median([p["marius"] for p in pairs], k) for k in ("cx", "cy", "fh")}})
            done += 1
            continue
        if not singles:
            continue
        kinds = [f["kind"] for f in singles]
        kind = "guest" if "guest" in kinds else "marius"
        fs = [f for f in singles if f["kind"] == kind]
        xs = [f["cx"] for f in fs]
        sh.update({"kind": kind, **{k: _median(fs, k) for k in ("cx", "cy", "fh")},
                   "cx_lo": float(min(xs)), "cx_hi": float(max(xs)),
                   "cy_top": float(min(f["cy"] - f["fh"] / 2 for f in fs)),
                   "fh_max": float(max(f["fh"] for f in fs)), "rescued": True})
        done += 1
    return done


def pieces(ranges: list[tuple[float, float]], shots: list[dict], fps: float, limit: float) -> list[dict]:
    """The edit on the source's exact frame grid: each piece = whole frames of one range inside one shot.
    Inside one camera shot the framing alternates wide / tight at every cut, so the jump cuts read as intentional."""
    def F(t: float) -> int:
        return int(round(t * fps))
    last_frame = F(limit) - 2
    shot_starts = [F(s["a"]) for s in shots]

    def shot_at(frame: int) -> int:
        k = 0
        for i, s0 in enumerate(shot_starts):
            if frame >= s0:
                k = i
        return k
    out: list[dict] = []
    for ri, (ra, rb) in enumerate(ranges):
        fa, fb = F(ra), min(F(rb), last_frame)
        if fb - fa < 1:
            continue
        bounds = [fa] + [c for c in shot_starts[1:] if fa < c < fb] + [fb]
        for s, e in zip(bounds, bounds[1:]):
            k = shot_at(s)
            sh = shots[k]
            out.append({**{x: v for x, v in sh.items() if x not in ("a", "b")}, "f0": s, "frames": e - s,
                        "src": s / fps, "range": ri, "shot": k})
    hold_flashes(out, fps, shots)
    zoom, last = "wide", None
    for p in out:
        if p["kind"] in ("guest", "marius", "unsure"):
            if last and last["shot"] == p["shot"] and last["range"] != p["range"]:
                zoom = "tight" if zoom == "wide" else "wide"
            elif not last or last["shot"] != p["shot"]:
                zoom = "wide"
            p["zoom"] = zoom
        last = p
    t_out = 0
    for p in out:
        p["out"] = t_out / fps
        t_out += p["frames"]
    return out


FLASH = 0.35          # a piece shorter than this on another camera than its neighbour reads as a jump


def hold_flashes(out: list[dict], fps: float, shots: list[dict]) -> None:
    """A cut that lands a few frames before (after) a camera switch, with words spoken there (snap_to_cuts can't move
    it), leaves a flash of the other camera (Loïc 03.11, Hannah reel 7 at 23 s: 5 frames of Marius between two shots
    of her). Its picture becomes the neighbouring frame of the same range, held: same sound, same length."""
    for i, p in enumerate(out):
        if p["frames"] >= FLASH * fps:
            continue
        nxt = out[i + 1] if i + 1 < len(out) else None
        prv = out[i - 1] if i else None
        if nxt and nxt["range"] == p["range"] and nxt["shot"] != p["shot"] and nxt["frames"] >= FLASH * fps:
            nb, frame = nxt, nxt["f0"]
        elif prv and prv["range"] == p["range"] and prv["shot"] != p["shot"] and prv["frames"] >= FLASH * fps:
            nb, frame = prv, prv["f0"] + prv["frames"] - 1
        else:
            continue
        for x in [x for x in p if x not in ("f0", "frames", "src", "range")]:
            del p[x]
        p.update({x: v for x, v in shots[nb["shot"]].items() if x not in ("a", "b")})
        p["shot"], p["hold"] = nb["shot"], frame / fps


def _even(v: float) -> int:
    return max(2, int(round(v / 2)) * 2)


def crop_box(W: int, H: int, cx: float, cy: float, w: float, h: float, head: float) -> tuple[int, int, int, int]:
    """A w×h box in the W×H frame, the face centre at (cx, `head` of the height)."""
    w, h = _even(min(w, W)), _even(min(h, H))
    x = int(np.clip(cx * W - w / 2, 0, W - w))
    y = int(np.clip(cy * H - head * h, 0, H - h))
    return w, h, x, y


TIGHT = 0.74          # the tight framing shows 74 % of the source height (×1.35)...
HEAD_W, HEAD_H = 1.9, 2.7   # ...but never less than the whole head with its hair and some air: the face box (eyes to
                            # chin, from YuNet) × these, plus how far the person moves during the shot
TOP_AIR = 0.35        # room kept above the top of the face box (forehead + hair), in face heights


def single_box(p: dict, W: int, H: int, tight: bool) -> tuple[int, int, int, int]:
    """9:16 window on one person. Wide = full source height. Tight = closer, unless the head (and its movement in the
    shot) would not fit whole: then only as close as it fits, or no closer at all (Loïc 29.10.2026: Oti's face was cut)."""
    fh = p.get("fh_max", p["fh"]) * H
    lo, hi = p.get("cx_lo", p["cx"]) * W, p.get("cx_hi", p["cx"]) * W
    need_w = (hi - lo) + fh * HEAD_W
    h = H
    if tight:
        h = max(TIGHT * H, fh * HEAD_H, need_w * OUT_H / OUT_W)
        if h > 0.9 * H:                        # barely closer: not worth a zoom that may cut the head
            h = H
    w = h * OUT_W / OUT_H
    cx = (lo + hi) / 2 / W
    w, h, x, y = crop_box(W, H, cx, p["cy"], w, h, 0.36 if h < H else 0.5)
    top = p.get("cy_top", p["cy"] - p["fh"] / 2) * H - TOP_AIR * fh
    y = int(np.clip(min(y, top), 0, H - h))   # the top of the head stays inside the frame
    return w, h, x, y


def vfilter(p: dict, W: int, H: int) -> str:
    tail = "setsar=1,tpad=stop_mode=clone:stop_duration=2"
    if p["kind"] == "split":
        parts = []
        for who in ("guest", "marius"):
            f = p[who]
            h = float(np.clip(f["fh"] * H * 3.2, 0.30 * H, H))
            w = h * OUT_W / (OUT_H / 2)
            if w > W:
                w, h = W, W * (OUT_H / 2) / OUT_W
            parts.append(crop_box(W, H, f["cx"], f["cy"], w, h, 0.42))
        (w1, h1, x1, y1), (w2, h2, x2, y2) = parts
        return (f"split=2[g][m];[g]crop={w1}:{h1}:{x1}:{y1},scale={OUT_W}:{OUT_H // 2}:flags=lanczos[t];"
                f"[m]crop={w2}:{h2}:{x2}:{y2},scale={OUT_W}:{OUT_H // 2}:flags=lanczos[u];[t][u]vstack,{tail}")
    if p["kind"] == "center":
        w, h, x, y = crop_box(W, H, 0.5, 0.5, H * OUT_W / OUT_H, H, 0.5)
    else:
        w, h, x, y = single_box(p, W, H, p.get("zoom") == "tight")
    return f"crop={w}:{h}:{x}:{y},scale={OUT_W}:{OUT_H}:flags=lanczos,{tail}"


def render_video(src: Path, pcs: list[dict], info: dict, work: Path) -> Path:
    """Each piece seeks a quarter frame before its first frame, so the decoder starts exactly on it, and takes
    exactly `frames` frames at the source rate: no skipped, doubled or stray frame at any cut, at any frame rate.
    A held piece (hold_flashes) shows its one frame for its whole length."""
    work.mkdir(parents=True, exist_ok=True)
    listing = []
    for i, p in enumerate(pcs):
        out = work / f"p_{i:03d}.mp4"
        vf = vfilter(p, info["w"], info["h"])
        if "hold" in p:
            vf = "trim=end_frame=1," + vf                   # the tpad clone at the end repeats it
        run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{max(0.0, p.get('hold', p['src']) - 0.25 / info['fps']):.6f}",
             "-i", src, "-an", "-filter_complex", vf,
             "-frames:v", str(p["frames"]), "-c:v", "libx264", "-preset", "veryfast", "-crf", "15",
             "-pix_fmt", "yuv420p", "-r", info["rate"], out])
        listing.append(f"file '{out.name}'")
    (work / "list.txt").write_text("\n".join(listing) + "\n")
    video = work / "video.mp4"
    run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", work / "list.txt", "-c", "copy", video])
    return video


def _loudness(wav: Path) -> float:
    r = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(wav), "-af", "loudnorm=print_format=json", "-f", "null", "-"],
                       capture_output=True, text=True)
    m = re.findall(r'"input_i"\s*:\s*"(-?[\d.]+|-inf)"', r.stderr)
    return float(m[-1]) if m and m[-1] != "-inf" else -70.0


def render_audio(src: Path, pcs: list[dict], fps: float, work: Path, offset: float = 0.0) -> Path:
    """The sound of each kept range in one piece (continuous across camera switches, short fades only at the edit
    cuts), then brought to −14 LUFS: gain + peak limiter, measured, corrected once."""
    ranges: list[list] = []                     # [start_s, frames] per range, in order
    for p in pcs:
        if ranges and ranges[-1][2] == p["range"]:
            ranges[-1][1] += p["frames"]
        else:
            ranges.append([p["src"], p["frames"], p["range"]])
    parts, labels = [], []
    for i, (s, n, _) in enumerate(ranges):
        dur = n / fps
        parts.append(f"[0:a]atrim=start={s + offset:.6f}:duration={dur:.6f},asetpts=PTS-STARTPTS,aresample=48000,"
                     f"afade=t=in:d=0.008,afade=t=out:st={max(0.0, dur - 0.008):.6f}:d=0.008[a{i}]")
        labels.append(f"[a{i}]")
    raw = work / "audio_raw.wav"
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-filter_complex",
         ";".join(parts) + f";{''.join(labels)}concat=n={len(ranges)}:v=0:a=1[out]", "-map", "[out]", "-ac", "2",
         "-c:a", "pcm_s16le", raw])
    level = work / "audio_level.wav"
    gain = min(20.0, TARGET_LUFS - _loudness(raw))
    for _ in range(2):
        run(["ffmpeg", "-y", "-loglevel", "error", "-i", raw, "-af",
             f"volume={gain:.2f}dB,alimiter=limit=0.84:level=false:attack=3:release=60", "-c:a", "pcm_s16le", level])
        miss = TARGET_LUFS - _loudness(level)
        if abs(miss) <= 0.3:
            break
        gain = min(20.0, gain + miss)
    audio = work / "audio.m4a"
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", level, "-c:a", "aac", "-b:a", "192k", audio])
    for f in (raw, level):
        f.unlink(missing_ok=True)
    return audio


def final_mux(video: Path, audio: Path, ass: Path, fonts_dir: Path, out: Path, duration: float,
              frames: int | None = None) -> Path:
    """Subtitles burned, H.264 1080×1920, every planned frame kept, under Telegram's 50 MB limit for bots."""
    vf = f"ass={ass.name}:fontsdir={fonts_dir}"
    cap = int(min(6000, max(1500, 44 * 8 * 1000 / max(duration, 1) - 250)))
    for _ in range(3):
        run(["ffmpeg", "-y", "-loglevel", "error", "-i", video, "-i", audio, "-vf", vf,
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-maxrate", f"{cap}k", "-bufsize", f"{2 * cap}k",
             "-pix_fmt", "yuv420p", "-c:a", "copy", *(["-frames:v", str(frames)] if frames else ["-shortest"]),
             "-t", f"{duration:.4f}", "-movflags", "+faststart", out], cwd=str(ass.parent))
        if out.stat().st_size <= TG_LIMIT:
            break
        cap = int(cap * 0.75)
    return out


def out_words(words: list[Word], pcs: list[dict], fps: float) -> list[Word]:
    """The clip's words on the timeline of the edited reel (words in removed parts disappear)."""
    res = []
    for w in words:
        for p in pcs:
            a, dur = p["src"], p["frames"] / fps
            mid = (w.start + w.end) / 2
            if a <= mid < a + dur:
                res.append(Word(w.text, p["out"] + max(0.0, w.start - a), p["out"] + min(dur, w.end - a)))
                break
    return res


def layout_at(pcs: list[dict], t: float) -> str:  # pieces, or the stored layout [{out, frames, kind}]
    """The framing on screen at time t of the reel ('split' moves the subtitles to the seam)."""
    kind = pcs[0]["kind"] if pcs else "center"
    for p in pcs:
        if p["out"] <= t + 1e-6:
            kind = p["kind"]
    return kind


# ---------------------------------------------------------------- disk
def cover_candidates(clip: Path, samples: list[tuple[float, dict]], ranges: list[tuple[float, float]], out_dir: Path,
                     k: int = 8) -> list[dict]:
    """Stills of the guest for the reel cover, taken from the 4K source while it is still here: moments kept in the
    edit where the guest is alone on screen, biggest and highest faces first, at least 1.2 s apart."""
    out_dir.mkdir(parents=True, exist_ok=True)
    for p in out_dir.glob("c_*.jpg"):
        p.unlink()
    pool = [(t, c["face"]) for t, c in samples if c.get("kind") in ("guest", "unsure") and "face" in c
            and any(a + 0.2 <= t <= b - 0.2 for a, b in ranges)]
    pool.sort(key=lambda x: -(x[1]["fh"] * x[1].get("score", 1.0) - 0.15 * max(0.0, x[1]["cy"] - 0.35)))
    chosen: list[tuple[float, dict]] = []
    for t, f in pool:
        if all(abs(t - u) >= 1.2 for u, _ in chosen):
            chosen.append((t, f))
        if len(chosen) == k:
            break
    out = []
    for i, (t, f) in enumerate(sorted(chosen)):
        jpg = out_dir / f"c_{i:02d}.jpg"
        run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.3f}", "-i", clip, "-frames:v", "1", "-q:v", "2", jpg])
        if jpg.exists():
            out.append({"file": jpg.name, "t": round(t, 3), **{x: f[x] for x in ("cx", "cy", "fh", "fw", "top") if x in f}})
    (out_dir / "cands.json").write_text(json.dumps(out))
    return out


def cover_search(clip: Path, samples: list[tuple[float, dict]], frames: dict, out_dir: Path, k: int = 16,
                 seen=(), mouth=None, still_src: str | None = None, offset: float = 0.0) -> list[dict]:
    """A wide choice of cover stills: every sampled moment where the guest is alone on screen, scored on sharpness of
    the face (no motion blur), its size and how high it sits, at least 1 s apart, never one already shown (`seen`:
    times of earlier searches). `mouth(list of (t, face, frame))` → indexes where the mouth is open: the choice is then
    half mouth open, half mouth closed (Loïc, 30.10.2026). The k stills are taken from the 4K."""
    import cv2
    out_dir.mkdir(parents=True, exist_ok=True)
    for p in out_dir.glob("c_*.jpg"):
        p.unlink()
    pool = []
    for t, c in samples:
        if c.get("kind") not in ("guest", "unsure") or "face" not in c or t not in frames:
            continue
        f = c["face"]
        img = cv2.imread(str(frames[t]), cv2.IMREAD_GRAYSCALE)
        if img is None:
            continue
        H, W = img.shape
        x0, x1 = int((f["cx"] - f.get("fw", 0.1) / 2) * W), int((f["cx"] + f.get("fw", 0.1) / 2) * W)
        y0, y1 = int((f["cy"] - f["fh"] / 2) * H), int((f["cy"] + f["fh"] / 2) * H)
        crop = img[max(0, y0):max(1, y1), max(0, x0):max(1, x1)]
        if crop.size < 100:
            continue
        crop = cv2.resize(crop, (128, int(128 * crop.shape[0] / max(1, crop.shape[1]))))
        pool.append((t, f, float(cv2.Laplacian(crop, cv2.CV_64F).var())))
    if not pool:
        return []
    sharp = sorted(x[2] for x in pool)
    big = sorted(x[1]["fh"] for x in pool)

    def rank(v, arr):
        return sum(1 for a in arr if a <= v) / len(arr)
    scored = sorted(pool, key=lambda x: -(0.55 * rank(x[2], sharp) + 0.25 * rank(x[1]["fh"], big)
                                          + (0.2 if x[1]["cy"] <= 0.38 else 0.0)))
    fresh = [x for x in scored if all(abs(x[0] - u) >= 0.5 for u in seen)]
    if len(fresh) < k // 2:                            # the moment is exhausted: start again from the best ones
        fresh = scored
    chosen: list = []
    for t, f, _ in fresh:
        if all(abs(t - u) >= 1.0 for u, _ in chosen):
            chosen.append((t, f))
        if len(chosen) == 2 * k:
            break
    flags = {}
    if mouth and chosen:
        try:
            opened = set(mouth([(t, f, frames[t]) for t, f in chosen]))
            flags = {i: (i in opened) for i in range(len(chosen))}
            op = [c for i, c in enumerate(chosen) if flags[i]]
            cl = [c for i, c in enumerate(chosen) if not flags[i]]
            half = k // 2
            pick = op[:half] + cl[:half]
            rest = [c for c in chosen if c not in pick]
            chosen = pick + rest[:k - len(pick)]
            flags = {t: (t in {x[0] for x in op}) for t, _ in chosen}
        except Exception:  # noqa: BLE001
            chosen, flags = chosen[:k], {}
    chosen = chosen[:k]
    out = []
    for i, (t, f) in enumerate(sorted(chosen)):
        jpg = out_dir / f"c_{i:02d}.jpg"
        if still_src:                                  # the full-resolution stream: only 16 frames fetched
            try:
                run(["ffmpeg", "-y", "-loglevel", "error", "-rw_timeout", "30000000", "-ss", f"{offset + t:.3f}",
                     "-i", still_src, "-frames:v", "1", "-q:v", "2", jpg], timeout=90)
            except Exception:  # noqa: BLE001                # the stream did not answer: this frame from the 720p
                run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.3f}", "-i", clip, "-frames:v", "1", "-q:v", "2",
                     jpg], timeout=60)
        else:
            run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.3f}", "-i", clip, "-frames:v", "1", "-q:v", "2", jpg])
        if jpg.exists():
            out.append({"file": jpg.name, "t": round(t, 3), **{x: f[x] for x in ("cx", "cy", "fh", "fw", "top") if x in f},
                        **({"mouth": "open" if flags[t] else "closed"} if t in flags else {})})
    (out_dir / "cands.json").write_text(json.dumps(out))
    shown = list(seen) + [c["t"] for c in out]
    (out_dir / "seen.json").write_text(json.dumps(shown[-200:]))
    return out


def slim(work: Path, keep_final: bool = True) -> None:
    """After a reel is validated (keep the final file) or dropped (keep nothing): the 4K source goes."""
    for p in work.glob("clip*"):        # the 4K section; the edit (base.mp4, audio, edit.json) stays for fixes
        p.unlink()
    for d in ("pieces", "frames"):
        shutil.rmtree(work / d, ignore_errors=True)
    if not keep_final:
        shutil.rmtree(work, ignore_errors=True)


def cleanup(data_dir: Path, keep_days: int = 21) -> None:
    """Reels older than 3 weeks are deleted from the server (Loïc has the files on Telegram)."""
    limit = time.time() - keep_days * 86400
    for d in Path(data_dir).glob("episodes/*/reels/r*"):
        if d.is_dir() and d.stat().st_mtime < limit:
            shutil.rmtree(d, ignore_errors=True)
