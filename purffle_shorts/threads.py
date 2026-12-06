"""Threads post/comment cards, shared by the video renderer and Studio preview.

Author names and avatars use fixed flat shapes in rendered cards. Long text
continues on another card without shrinking the type.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps

from . import ffmpeg
from .overlays import Reaction, _wrap, load_font
from .render import MediaInsert
from .timing import caption_chunks
from .utils import download


def prepare_attachments(scenes, starts, total, fps, work, screen, speak):
    """Resolve each scene's attachments in the order they will play."""
    inserts = []
    for index, scene in enumerate(scenes):
        attachments = scene.thread.get("media")
        if attachments is None:
            continue
        if not isinstance(attachments, list):
            raise ValueError(f"Scene {index + 1}: thread.media must be a list")
        # Cut on a video frame just before the next line of speech.
        at = math.floor(starts[index+1] * fps) / fps if index+1 < len(starts) else total
        inline = bool(scene.narration) and isinstance(screen, StackedThreadsScreen) and screen.photo_count(scene.thread) > 0
        for number, attachment in enumerate(attachments, 1):
            label = f"Scene {index + 1}, attachment {number}"
            kind = attachment.get("kind") if isinstance(attachment, dict) else None
            src = attachment.get("src") if isinstance(attachment, dict) else None
            if kind not in ("image", "video") or not isinstance(src, str) or not src.strip():
                raise ValueError(f"{label}: expected kind (image or video) and src")
            dest = work / f"attachment-{index+1}-{number}"
            work.mkdir(parents=True, exist_ok=True)
            if src.startswith(("http://", "https://")):
                path = download(src, dest)
            else:
                path = Path(src).expanduser().resolve()
                if not path.is_file():
                    raise ValueError(f"{label}: media file does not exist: {path}")
            if kind == "image":
                with Image.open(path) as image:
                    rgba = ImageOps.exif_transpose(image).convert("RGBA")
                    if inline:
                        # Give the page renderer a bounded copy; never crop a source photo.
                        rgba.thumbnail((screen.width, screen.photo_height), Image.Resampling.LANCZOS)
                        screen.photos.setdefault(index, []).append(rgba)
                        continue
                    rgb = Image.new("RGB", rgba.size)
                    rgb.paste(rgba, mask=rgba.getchannel("A"))
                    path = dest.with_suffix(".png")
                    rgb.save(path)
                    width, height = rgb.size
                duration, has_audio = 3.0, False
            else:
                info = ffmpeg.probe(path)
                duration, has_audio = info["duration"], info["has_audio"]
                width, height = info["width"], info["height"]
                if not (width and height) or not math.isfinite(duration) or duration <= 0:
                    raise ValueError(f"{label}: expected a video with a known duration")
            requested = attachment.get("duration")
            if requested is not None:
                if (not isinstance(requested, (float, int)) or isinstance(requested, bool)
                        or not math.isfinite(requested) or requested <= 0):
                    raise ValueError(f"{label}: duration must be a positive number of seconds")
                duration = min(duration, requested) if kind == "video" else requested
            narration = None
            text = attachment.get("narration", "")
            if not isinstance(text, str) or (kind != "image" and text.strip()):
                raise ValueError(f"{label}: narration must be text and is supported only for images")
            frames = max(1, round(duration * fps))
            if text.strip():
                narration = speak(text.strip(), scene, dest.with_name(dest.name + "-voice"))
                frames = max(frames, math.ceil(narration.duration * fps))
            duration = frames / fps
            frame_path = dest.with_name(dest.name + "-card.png")
            fit_size = screen.media_card(width, height, frame_path)
            inserts.append(MediaInsert(at, duration, path, kind, frame_path, fit_size, screen.center_y, has_audio, narration))
    return inserts


def prepare_reactions(scenes, starts, total, work):
    """Place reactions on the narration clock. They never extend a scene."""
    reactions = []
    for index, scene in enumerate(scenes):
        cues = scene.thread.get("reactions", [])
        if not isinstance(cues, list):
            raise ValueError(f"Scene {index + 1}: thread.reactions must be a list")
        start = starts[index] if index else 0.0
        end = starts[index + 1] if index + 1 < len(starts) else total
        for number, cue in enumerate(cues, 1):
            label = f"Scene {index + 1}, reaction {number}"
            if not isinstance(cue, dict) or cue.get("kind") not in ("image", "video"):
                raise ValueError(f"{label}: expected an image or video")
            offset, duration = cue.get("start", 0), cue.get("duration")
            if not all(type(v) in (int, float) and math.isfinite(v) for v in (offset, duration)):
                raise ValueError(f"{label}: expected finite start and duration in seconds")
            if offset < 0 or duration <= 0:
                raise ValueError(f"{label}: start must be nonnegative and duration positive")
            src = cue.get("src")
            if not isinstance(src, str) or not src.strip():
                raise ValueError(f"{label}: expected a media source")
            if start + offset >= end:
                continue
            if src.startswith(("https://", "http://")):
                work.mkdir(parents=True, exist_ok=True)
                path = download(src, work / f"reaction-{index}-{number}")
            else:
                path = Path(src).expanduser().resolve()
            if not path.is_file():
                raise ValueError(f"{label}: media file does not exist: {path}")
            reactions.append(Reaction(path, cue["kind"], start + offset, min(end, start + offset + duration)))
    return reactions


def attachment_captions(words, inserts, max_words, total):
    """Align subtitles to the post narration and any separately voiced images."""
    chunks = []
    start = offset = 0.0
    by_cut = {}
    for item in inserts:
        by_cut.setdefault(item.at, []).append(item)
    for end in sorted({*by_cut, total}):
        group = [word for word in words if start <= word.start < end]
        for chunk in caption_chunks(group, max_words, total=end):
            chunk.start += offset
            chunk.end = min(chunk.end, end) + offset
            chunks.append(chunk)
        for item in by_cut.get(end, []):
            if item.narration:
                for chunk in caption_chunks(item.narration.words, max_words, total=item.duration):
                    chunk.start += end + offset
                    chunk.end += end + offset
                    chunks.append(chunk)
            offset += item.duration
        start = end
    return chunks


def resolve_threads_font(settings):
    """Prefer a local UI font so opening the preview never waits for a font download."""
    candidates = [settings.caption_font, str(settings.data_path / "fonts/NotoSans-Variable.ttf"),
                  "C:/Windows/Fonts/arial.ttf", "/System/Library/Fonts/Helvetica.ttc",
                  "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    from .overlays import resolve_font
    return resolve_font(settings, "sans")[0]

ICONS = {
    "likes": "M 12 21 C 10 19 2 14 2 8 C 2 2 9 1 12 6 C 15 1 22 2 22 8 C 22 14 14 19 12 21 Z",
    "replies": "M 12 2 C 6 2 2 6 2 11 C 2 16 6 20 12 20 C 14 20 16 20 18 19 L 22 22 L 21 16 C 24 9 20 2 12 2 Z",
    "reposts": "M 2 3 L 2 9 L 8 9 M 2 9 C 5 0 17 0 21 8 M 22 21 L 22 15 L 16 15 M 22 15 C 19 24 7 24 3 16",
    "shares": "M 4 2 L 21 10 C 23 11 23 13 21 14 L 4 22 C 2 23 1 21 2 19 L 5 12 L 2 5 C 1 3 2 1 4 2 Z M 5 12 L 22 12",
}


def draw_icon(draw, path: str, x: float, y: float, size: float, fill, width: int):
    """Draw the same 24-unit outline paths used for the action row."""
    tokens = re.findall(r"[MLCZ]|-?\d+(?:\.\d+)?", path)
    points, current, origin = [], (0.0, 0.0), (0.0, 0.0)
    i = 0

    def flush():
        if len(points) > 1:
            draw.line([(x + a * size / 24, y + b * size / 24) for a, b in points],
                      fill=fill, width=width, joint="curve")

    while i < len(tokens):
        cmd = tokens[i]
        i += 1
        if cmd == "Z":
            points.append(origin)
            current = origin
        elif cmd in ("M", "L"):
            p = (float(tokens[i]), float(tokens[i + 1]))
            i += 2
            if cmd == "M":
                flush()
                points = [p]
                origin = p
            else:
                points.append(p)
            current = p
        elif cmd == "C":
            a, b, end = [(float(tokens[i + k]), float(tokens[i + k + 1])) for k in (0, 2, 4)]
            i += 6
            for step in range(1, 21):
                t = step / 20
                points.append(tuple((1-t)**3 * current[j] + 3*(1-t)**2*t*a[j]
                                    + 3*(1-t)*t*t*b[j] + t**3*end[j] for j in (0, 1)))
            current = end
    flush()


@dataclass
class ThreadPage:
    text: str
    meta: dict
    scene: int
    part: int = 1
    parts: int = 1
    parent: ThreadPage | None = None
    photo_count: int = 0


class ThreadsScreen:
    action_color = "#C7C7C7"
    ink = "#F3F5F7"
    light = False

    def __init__(self, settings, font_path: Path | None):
        self.s = settings
        self.fp = str(font_path) if font_path else None
        self.width = round(settings.width * .75 / 2) * 2
        self.center_y = round(settings.height * .35)
        self.height = 2 * self.center_y
        self.x = (settings.width - self.width) // 2
        self.y = self.center_y - self.height // 2
        self.size = max(8, round(settings.unit * 25 / 1080))
        self.pad = round(self.size * 1.6)
        self.radius = round(self.size * 1.25)
        self.font = load_font(self.fp, max(8, round(settings.unit * 30 / 1080)), 450)
        self.line_h = math.ceil(self.font.size * 1.4)
        self.avatar = round(self.size * 2.4)
        self.avatar_gap = round(self.size * .8)
        self.actions_gap = round(self.size * .85)
        self.icon_size = round(self.size * 1.13)
        self.footer_h = self.actions_gap + self.icon_size + self.pad
        self.max_lines = self._max_lines(False)

    def _body_top(self, comment):
        if comment:
            return self.pad + round(self.size * 1.45)
        return self.pad + self.avatar + round(self.size * .95)

    def _max_lines(self, comment):
        return max(1, (self.height - self._body_top(comment) - self.footer_h) // self.line_h)

    def lines(self, text, comment=False):
        width = self.width - self.pad - self._text_left(comment)
        lines = []
        for para in str(text).split("\n"):
            for line in _wrap(para, self.font, width):
                if self.font.getlength(line) > width:
                    lines.extend(_wrap(line, self.font, width, by_char=True))
                else:
                    lines.append(line)
        return lines

    def _text_left(self, comment):
        return self.pad + (self.avatar + self.avatar_gap if comment else 0)

    def pages(self, scenes, cast=()):
        pages = []
        for index, scene in enumerate(scenes):
            meta = dict(scene.thread)
            meta.setdefault("kind", "post" if index == 0 else "comment")
            meta.setdefault("author", (cast[0] if cast else "threads_user") if meta["kind"] == "post" else "reader")
            text = str(meta.get("text") or scene.narration)
            comment = meta["kind"] == "comment"
            lines = self.lines(text, comment)
            max_lines = self._max_lines(comment)
            parts = math.ceil(len(lines) / max_lines)
            for part in range(parts):
                pages.append(ThreadPage("\n".join(lines[part*max_lines:(part+1)*max_lines]),
                                        meta, index, part + 1, parts))
        return pages

    def _avatar(self, draw, x, y, follow):
        size = self.avatar
        draw.ellipse((x, y, x+size-1, y+size-1), fill="#3C4046")
        if follow:
            cx, cy = x+size*.83, y+size*.82
            r = size*.25
            draw.ellipse((cx-r, cy-r, cx+r, cy+r), fill="#FFFFFF",
                         outline="#000000", width=max(1, round(self.size*.1)))
            arm = size*.11
            stroke = max(1, round(self.size*.08))
            draw.line((cx-arm, cy, cx+arm, cy), fill="#000000", width=stroke)
            draw.line((cx, cy-arm, cx, cy+arm), fill="#000000", width=stroke)

    def _identity(self, draw, page, av_y, bottom, comment):
        self._avatar(draw, self.pad, av_y, follow=not comment)

    def _header(self, draw, page, y, muted):
        x = self.pad + self.avatar + self.avatar_gap
        right = self.width - self.pad - round(self.size * 1.7)
        label = str(page.meta.get("timestamp") or "")
        verified = page.meta.get("verified") is True
        gap = self.size * .36
        badge = self.size * .78 if verified else 0
        if self.light:
            author = self._ellipsize(str(page.meta.get("author") or ""), self.font,
                                     max(0, right-x-badge-gap-min(self.font.getlength(label), self.width*.24)))
            draw.text((x, y), author, font=self.font, anchor="lm", fill=self.ink)
            x += self.font.getlength(author)
        else:
            x += self._masked_name(draw, x, y)
        if verified:
            r = self.size*.24
            cx = x + gap + r
            draw.ellipse((cx-r, y-r, cx+r, y+r), fill="#0095F6")
            draw.line([(cx-r*.5, y), (cx-r*.1, y+r*.4), (cx+r*.55, y-r*.4)],
                      fill="white", width=max(1, self.size//16))
            x += badge
        label = self._ellipsize(label, self.font, right-x-gap)
        draw.text((x+gap, y), label, font=self.font, anchor="lm", fill=muted)
        for index in range(3):
            cx = self.width - self.pad - self.size*.44*index
            r = max(1, self.size*.1)
            draw.ellipse((cx-r, y-r, cx+r, y+r), fill=muted)

    def _masked_name(self, draw, x, y):
        width = round(self.size * 4.8)
        height = round(self.size * .76)
        top = round(y - height / 2)
        draw.rounded_rectangle((x, top, x+width-1, top+height-1),
                               radius=max(1, round(self.size * .12)), fill="#3C4046")
        return width

    @staticmethod
    def _ellipsize(text, font, width):
        if font.getlength(text) <= width:
            return text
        if font.getlength("…") > width:
            return ""
        while text and font.getlength(text+"…") > width:
            text = text[:-1]
        return text+"…"

    def _actions(self, draw, page, x, y):
        color = self.action_color
        gap = self.size * 1.25
        count_gap = self.size * .32
        available = self.width - self.pad - x
        count_budget = (available - (self.icon_size + count_gap) * len(ICONS)
                        - gap * (len(ICONS) - 1))
        counts = [page.meta.get(key) for key in ICONS]
        labels = [" " if count is None or str(count).strip() == "" else str(count) for count in counts]
        if sum(self.font.getlength(label) for label in labels) > count_budget:
            labels = [self._ellipsize(label, self.font, count_budget / len(ICONS)) for label in labels]
        for path, label in zip(ICONS.values(), labels):
            draw_icon(draw, path, x, y, self.icon_size, color, max(1, round(self.size*.105)))
            x += self.icon_size + count_gap
            draw.text((x, y+self.icon_size/2), label, font=self.font, anchor="lm", fill=color)
            x += self.font.getlength(label) + gap

    def _draw_card_background(self, draw, bounds):
        draw.rounded_rectangle(bounds, radius=self.radius, fill="#000000", outline="#262626",
                               width=max(1, round(self.size * .05)))

    def media_card(self, width: int, height: int, path: Path) -> tuple[int, int]:
        """Save the transparent shell and return the maximum dimensions of its media."""
        padding = self.pad
        content_width = max(2, int(self.width * .9) // 2 * 2)
        content_height = min(self.height - 2 * padding, math.ceil(height * content_width / width / 2) * 2)
        content_height = max(2, content_height // 2 * 2)
        card = Image.new("RGBA", (self.width, content_height + 2 * padding))
        self._draw_card_background(ImageDraw.Draw(card), (0, 0, card.width-1, card.height-1))
        card.save(path)
        return content_width, content_height

    def card_height(self, page: ThreadPage) -> int:
        comment = page.meta.get("kind") == "comment"
        line_count = page.text.count("\n") + 1 if page.text else 0
        return self._body_top(comment) + line_count * self.line_h + self.footer_h

    def render(self, page: ThreadPage):
        comment = page.meta.get("kind") == "comment"
        lines = page.text.split("\n") if page.text else []
        body_top = self._body_top(comment)
        card_h = self.card_height(page)
        img = Image.new("RGBA", (self.width, self.height))
        d = ImageDraw.Draw(img)
        top = 0 if self.light else (self.height - card_h) // 2
        bottom = top + card_h - 1
        ink, muted = self.ink, "#777777"
        bounds = (0, top, self.width-1, bottom)
        self._draw_card_background(d, bounds)
        av_y = top + self.pad
        self._identity(d, page, av_y, bottom, comment)
        header_y = av_y + (self.line_h/2 if comment else self.avatar/2)
        self._header(d, page, header_y, muted)
        x = self._text_left(comment)
        y = top + body_top
        for line in lines:
            d.text((x, y+self.line_h/2), line, font=self.font, anchor="lm", fill=ink)
            y += self.line_h
        self._actions(d, page, x, y+self.actions_gap)
        if page.parts > 1:
            d.text((self.width-self.pad, bottom-self.pad*.3), f"{page.part}/{page.parts}",
                   font=self.font, anchor="rs", fill=muted)
        return img

    def build(self, scenes, starts, total: float, work: Path, cast=()):
        work.mkdir(parents=True, exist_ok=True)
        pages = self.pages(scenes, cast)
        entries = []
        for scene_index in range(len(scenes)):
            scene_pages = [p for p in pages if p.scene == scene_index]
            start = starts[scene_index] if scene_index else 0.0
            end = starts[scene_index+1] if scene_index+1 < len(starts) else total
            weights = [max(1, len(p.text.split())) for p in scene_pages]
            for page, weight in zip(scene_pages, weights):
                name = f"threads-{len(entries):04d}.png"
                self.render(page).save(work/name)
                entries.append((name, (end-start)*weight/sum(weights)))
        lines = ["ffconcat version 1.0"]
        for name, duration in entries:
            lines += [f"file '{name}'", f"duration {duration:.6f}"]
        lines.append(f"file '{entries[-1][0]}'")
        dest = work / "threads.ffconcat"
        dest.write_text("\n".join(lines)+"\n", encoding="utf-8")
        return dest


class LightThreadsScreen(ThreadsScreen):
    light = True
    ink = "#161616"
    action_color = "#363636"

    def __init__(self, settings, font_path):
        super().__init__(settings, font_path)
        self.width = round(settings.width * .8 / 2) * 2
        self.x = (settings.width - self.width) // 2
        self.y = round(settings.height * .27)
        self.height = round(settings.height * .36)
        self.center_y = self.y + self.height // 2
        self.pad = max(4, round(self.size * .85))
        self.radius = max(3, round(self.size * .8))
        self.footer_h = self.actions_gap + self.icon_size + self.pad
        self.max_lines = self._max_lines(False)

    def _identity(self, d, page, av_y, bottom, comment):
        author = str(page.meta.get("author") or "?")
        colors = ("#275D72", "#90523B", "#566D42", "#735691", "#386D69")
        color = colors[sum(map(ord, author)) % len(colors)]
        cx = self.pad + self.avatar / 2
        d.ellipse((self.pad, av_y, self.pad+self.avatar-1, av_y+self.avatar-1), fill=color)
        d.text((cx, av_y+self.avatar/2), author[:1].upper(), font=self.font, anchor="mm", fill="white")
        if comment:
            r = max(3, self.avatar // 5)
            px, py = self.pad+self.avatar-r, av_y+self.avatar-r
            d.ellipse((px-r, py-r, px+r, py+r), fill=self.ink, outline="white")
            d.line((px-r//2, py, px+r//2, py), fill="white")
            d.line((px, py-r//2, px, py+r//2), fill="white")
            d.line((cx, av_y+self.avatar+3, cx, bottom-self.pad), fill="#DDDDDD", width=max(1, self.size//10))

    def _draw_card_background(self, draw, bounds):
        draw.rounded_rectangle(bounds, radius=self.radius, fill="white",
                               outline=self.ink, width=max(1, round(self.size * .12)))


def threads_grid(size):
    """A quiet plum grid behind the cards, shared with the Studio preview."""
    width, height = size
    bg = Image.new("RGB", size)
    draw = ImageDraw.Draw(bg)
    spacing = max(12, round(width / 3))
    for y in range(height):
        glow = (y / max(1, height - 1)) ** 2
        color = (round(22 + 22 * glow), round(16 - glow), round(25 + 28 * glow))
        draw.line((0, y, width, y), fill=color)
    line = max(1, round(min(size) / 450))
    minor = max(3, spacing // 4)
    for x in range(minor // 2, width, minor):
        draw.line((x, 0, x, height), fill="#241b2a")
    for y in range(minor // 2, height, minor):
        draw.line((0, y, width, y), fill="#291c2d")
    for x in range(minor // 2, width, spacing):
        draw.line((x, 0, x, height), fill="#302039", width=line)
    for y in range(minor // 2, height, spacing):
        draw.line((0, y, width, y), fill="#33203e", width=line)
    return bg


class StackedThreadsScreen(LightThreadsScreen):
    """Keep a parent above the active comment, with room below for timed reactions."""

    def __init__(self, settings, font_path):
        super().__init__(settings, font_path)
        self.width = round(settings.width * .77 / 2) * 2
        self.x = (settings.width - self.width) // 2
        self.y = round(settings.height * .23)
        self.gap = max(2, round(settings.height * .009))
        self.height = round(settings.height * .48)
        self.center_y = self.y + self.height // 2
        self.photos = {}
        self.photo_height = max(2, round(settings.height * .24))
        self.radius = max(2, self.size // 4)
        self.max_lines = self._max_lines(False)

    def _max_lines(self, comment):
        limit = int(self.s.height * .20)
        return max(1, (limit - self._body_top(comment) - self.footer_h) // self.line_h)

    def pages(self, scenes, cast=()):
        pages = super().pages(scenes, cast)
        latest_post = None
        previous = None
        for page in pages:
            if scenes[page.scene].narration:
                page.photo_count = self.photo_count(page.meta)
            if page.meta["kind"] == "post":
                latest_post = page
            elif page.part > 1:
                page.parent = previous.parent
            elif page.meta.get("reply_to_previous") is True:
                page.parent = previous
            else:
                page.parent = latest_post
            previous = page
        return pages

    @staticmethod
    def photo_count(meta):
        media = meta.get("media")
        if not isinstance(media, list) or len(media) not in (1, 2):
            return 0
        if all(isinstance(item, dict) and item.get("kind") == "image"
               and item.get("duration") is None and item.get("narration", "") == "" for item in media):
            return len(media)
        return 0

    def _card_with_photos(self, page, photo_height):
        count = page.photo_count
        height = self.card_height(page)
        card = super().render(page).crop((0, 0, self.width, height))
        if not count:
            return card
        # Insert the gallery between the post text and its action row.
        top = height - self.footer_h
        expanded = Image.new("RGBA", (self.width, height + photo_height))
        draw = ImageDraw.Draw(expanded)
        self._draw_card_background(draw, (0, 0, self.width - 1, expanded.height - 1))
        expanded.alpha_composite(card.crop((0, 0, self.width, top)))
        expanded.alpha_composite(card.crop((0, top, self.width, height)), (0, top + photo_height))
        left = self._text_left(page.meta["kind"] == "comment")
        cell = max(1, (self.width - left - self.pad - (count - 1) * self.gap) // count)
        for i in range(count):
            x = left + i * (cell + self.gap)
            if page.scene in self.photos:
                photo = ImageOps.contain(self.photos[page.scene][i], (cell, photo_height), Image.Resampling.LANCZOS)
                expanded.alpha_composite(photo, (x + (cell - photo.width) // 2, top + (photo_height - photo.height) // 2))
            else:
                # Studio previews geometry without fetching user-supplied media URLs.
                draw.rectangle((x, top, x + cell - 1, top + photo_height - 1), fill="#ece9ed")
                draw.text((x + cell // 2, top + photo_height // 2), "Photo", font=self.font, fill="#625d67", anchor="mm")
        return expanded

    def render(self, page):
        # Photo replies take the stage on their own. Text replies retain their parent.
        cards = [page] if page.photo_count or page.parent is None else [page.parent, page]
        stack = Image.new("RGBA", (self.width, round(self.s.height * .72)))
        available = (round(self.s.height * .64) - self.y if page.meta.get("reactions") else stack.height)
        gallery = max(1, min(self.photo_height, available - sum(self.card_height(p) for p in cards) - self.gap))
        y = 0
        for card in cards:
            image = self._card_with_photos(card, gallery)
            stack.alpha_composite(image, (0, y))
            y += image.height + self.gap
        return stack


def screen_for_layout(settings, font, layout):
    if layout == "stacked":
        return StackedThreadsScreen(settings, font)
    if layout == "light":
        return LightThreadsScreen(settings, font)
    if layout == "classic":
        return ThreadsScreen(settings, font)
    raise ValueError(f"Unknown threads_layout: {layout!r}")
