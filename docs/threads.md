# Threads videos from script.json

In Studio, choose **Threads → script.json**, load the JSON returned by your AI,
review/edit each scene, and select **Render this script**. This skips AI writing
and review. The preview uses the same font, layout and icon renderer as the video;
use the arrows to inspect every card, including continuation pages.

Use `"style": "threads"`. Each scene is one part of the post or one comment,
in reading order. Keep post sections separate from comments. Each scene needs
`narration` (spoken text) and optionally `search_query` for background footage.
The optional `thread` object accepts:

| Field | Meaning |
| --- | --- |
| `kind` | `post` or `comment`; defaults to post for the first scene, comment afterwards |
| `author` | Username; repeated post sections should use the same author |
| `text` | Exact visible text; defaults to narration |
| `timestamp` | Visible age, e.g. `20 giờ` |
| `likes`, `replies`, `reposts`, `shares` | Visible counts, e.g. `1.4K`; omitted counts stay blank |
| `verified` | Boolean; optional verified badge |

Classic cards use dark styling with a masked avatar and username, age, overflow
menu and outline heart/reply/repost/share icons. Long text is paginated at a fixed
readable font size. Each scene starts with its voice line; continuation pages
divide that line's duration by their text length. If `thread.text` differs from
narration, keep both in the same reading order. Hook, captions, emoji and end CTA
are replaced by cards so they do not overlap. SRT subtitles are still exported.

An existing background video works as usual. No scraping, AI writing, publishing
or remote avatar download is part of this format.

Example: [threads-example.json](../purffle_shorts/web/threads-example.json).

CLI:

```powershell
.\.venv\Scripts\python.exe -m purffle_shorts make --script purffle_shorts/web/threads-example.json
```

## Light cards and timed reactions

Select **White · show usernames** in the Studio script editor or set
`"threads_layout": "light"` next to `"style": "threads"` in the JSON.
The white card occupies 80% of the frame width. Its top stays at 27% of the
frame height when the text wraps. The header shows the provided username and
a colored initial. Older scripts default to the anonymous classic layout.

Add optional `reactions` to any scene's `thread` object. Times are seconds
from the start of that scene's narration. For example:

```json
"reactions": [
  {"kind": "image", "src": "media/surprised.png", "start": 0.3, "duration": 2.1},
  {"kind": "video", "src": "media/laugh.gif", "start": 3.2, "duration": 1.0}
]
```

Each cue appears below the card and ends by the next scene. Short video and
GIF reactions loop silently for the specified duration. PNG transparency is
preserved. Omit the list for a clean reading beat. Existing `thread.media`
attachments still play after a card and can carry their own audio.

The CLI resolves local paths relative to the script file. Studio accepts media
URLs or paths accessible to its server. Its card preview shows the typography
and layout. Render to see reaction timing against the gameplay. For the sample
look, select a continuous full-frame background and turn off the progress bar.

## Pinned post and reply

Choose **White · pinned post and reply** in Studio, or set `"threads_layout": "stacked"`.
The latest post stays on top while each spoken comment replaces the lower card.
To show a question above its answer, place them consecutively and set
`"reply_to_previous": true` in the answer's `thread` object. For a paginated parent,
the last page stays visible. Scene-level `speaker` values A and B select the
two configured voices. The preset uses a plum grid when no background video
is selected, leaves the progress bar off, and supports the existing media and reaction cues.

One or two untimed images in a narrated scene's `thread.media` appear inside the
card. Post photos stay pinned with their post. A photo reply occupies the stage
by itself. The Studio preview reserves the photo slots and the render fills them
with the supplied images. Videos, timed or narrated images, larger galleries and
media-only scenes use the separate attachment timeline.
