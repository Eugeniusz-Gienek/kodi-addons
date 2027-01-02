# Kodi add-ons

Kodi add-ons I make alongside [Kinopilot](https://github.com/Eugeniusz-Gienek/kinopilot), my remote for Kodi.
They're published as a Kodi repository: https://eugeniusz-gienek.github.io/kodi-addons/

## Installing the repository

1. In Kodi: Settings → System → Add-ons → turn on *Unknown sources*.
2. Settings → File manager → Add source → `https://eugeniusz-gienek.github.io/kodi-addons/`
3. Add-ons → Install from zip file → that source → `repository.eugeniusz-gienek-….zip`
4. Add-ons → Install from repository → *Eugeniusz-Gienek's add-ons* → pick what you want.

Updates then come in like for any other add-on. Kodi looks for them once a day; `kodi-send --action="UpdateAddonRepos"` on
the box makes it look now.

An add-on that was installed from a zip gets no updates, also once the repository is there: Kodi only looks where an add-on
came from. Open it under *Add-ons → My add-ons*, choose *Versions* and pick the one from *Eugeniusz-Gienek's add-ons*;
from then on it's updated.

## VNC Server (kmsvnc)

Shows Kodi's screen to VNC apps on your network, and takes their mouse and keyboard. It runs
[kmsvnc](https://github.com/Eugeniusz-Gienek/kmsvnc) (my fork of [signal-slot/kmsvnc](https://github.com/signal-slot/kmsvnc))
which reads the picture straight from the graphics card, below Kodi, so menus, videos and everything else show up
just like on the TV.

It needs Kodi running with full rights, so it's for LibreELEC, CoreELEC and the like. Builds for x86_64, aarch64
and 32-bit ARM are in the add-on, and it picks the right one itself.

What it does:

- starts with Kodi and keeps kmsvnc running (if it stops, it's started again, with longer pauses if it keeps
  failing, and a note on the TV saying why)
- makes a random password on the box the first time; you can change it in the add-on settings
- can let apps that are allowed to control Kodi pick up that password, so for example Kinopilot connects without
  typing anything. Anything allowed to control Kodi can already do as much, so that's on by default, and it can be
  switched off
- settings: on/off, port (5900), password, mouse or touch pointer, frames per second

kmsvnc's own output goes to `kmsvnc.log` in the add-on's data folder
(`/storage/.kodi/userdata/addon_data/service.kmsvnc/` on LibreELEC).

### For app developers

While it runs, what's needed to connect is on Kodi's home window, readable with `XBMC.GetInfoLabels`:

| Info label | |
|---|---|
| `Window(Home).Property(kmsvnc.running)` | `true` while kmsvnc runs |
| `Window(Home).Property(kmsvnc.port)` | the port |
| `Window(Home).Property(kmsvnc.auth)` | `password` or `none` |
| `Window(Home).Property(kmsvnc.password)` | the password, when sharing it is on |
| `Window(Home).Property(kmsvnc.pointer)` | `mouse` or `touch` |
| `Window(Home).Property(kmsvnc.error)` | why it isn't running, when it isn't |

## Music Videos by File Name

Kodi adds a music video to its library only when an information provider knows it, or when there's an `.nfo` file next to
it. Your own songs, live recordings and rare clips are left out, however well the file is named. This add-on is an
information provider that reads just that name: `Band - Song.mp4` is *Song* by *Band*, and that's enough. Nothing is
looked up on the internet, and files with an `.nfo` keep what it says.

Install it, and it asks once on the TV whether to use it for the music video folders that so far take only "Local
information only". Say yes, and Kodi goes through them right away. From then on it also has Kodi look for new files every
hour (or as often as the settings say, or never), when nothing plays, so they show up in the library by themselves.

- `Band feat. Guest - Song` is by both; "(Official Video)", "[4K]", a YouTube id and a leading track number are left out;
  "(Live)", "(Acoustic)" and the like stay
- `Band/Song.mp4` is by Band (can be switched off), and a year in brackets at the end is the year
- names Kodi cuts are put right: it takes "AC-DC - Thunderstruck" for the director's cut ("DC") of "AC"
- what's in the library already isn't touched, and neither is what you edited
- the same folder can go back to "Local information only" in the add-on's settings, which is to be done **before removing
  the add-on**: Kodi doesn't look into folders whose information provider is gone

To set it up by hand (for a new folder, one with another provider, or when Kodi's library is on a MySQL server): Videos >
Files, hold the folder, *Set content* / *Change content*, *Music videos*, and pick it as the information provider. If Kodi
then asks whether to refresh the folder, say **No**: *Yes* first takes everything in that folder out of the library, with
play counts and tags.

How the switch works, for the curious: Kodi has no way for add-ons to set a folder's information provider, so the add-on
changes that one field in Kodi's video database itself, and has Kodi forget which files of the folder it has already
seen, as it doesn't look at those twice.

### For app developers (Music Videos by File Name)

A remote app can ask about a folder and have the add-on used for it, which spares people the way through Kodi's menus
([Kinopilot](https://github.com/Eugeniusz-Gienek/kinopilot) does that when Kodi leaves a video out). Both go through
`JSONRPC.NotifyAll`, with any `sender` and `data` of `{"id": "<anything>", "folder": "<the folder, as Kodi writes it>"}`:

| `message` | |
|---|---|
| `filenames.about` | what Kodi has the folder as |
| `filenames.use` | goes by file names there from now on. Ask the person first |

The answer is in the info label `Window(Home).Property(filenames.answer)`, within a second or so: the same `id`, the
`folder` that decides (this one or one it's in), and `state`:

| `state` | |
|---|---|
| `ours` | goes by file names |
| `local` | music videos, "Local information only" |
| `other` | music videos, another information provider |
| `films` | films or TV shows; `filenames.use` leaves these alone |
| `none` | Kodi doesn't look into it; `filenames.use` makes it a music video folder |
| `unavailable` | Kodi's library is on a MySQL server, so it has to be set by hand |

Then update the library from that folder (`VideoLibrary.Scan`). `Window(Home).Property(filenames.version)` is set while the
add-on runs.

## YouTube Cast Receiver

Kodi shows up in the cast list of the YouTube and YouTube Music apps on phones and tablets in your network, like a
TV does. Pick it, and what you play is played on Kodi; the app stays the remote: pause, seeking, volume, next and
previous in the queue. Kodi plays it with the [YouTube add-on](https://github.com/anxdpanic/plugin.video.youtube) or
[Tubed](https://github.com/anxdpanic/plugin.video.tubed), whichever is installed, or with
[yt-dlp](https://github.com/yt-dlp/yt-dlp) when *yt-dlp for YouTube Cast Receiver* (below) is installed too (or the one
picked in the settings).

How it works: Kodi answers the app's search on the network (SSDP and DIAL), takes the pairing code the app sends
and registers with YouTube's lounge servers as a screen, the way smart TVs do. It's based on
[TubeCast](https://github.com/enen92/script.tubecast) by enen92 for the network and Kodi parts, and follows
[yt-cast-receiver](https://github.com/patrickkfkan/yt-cast-receiver) by Patrick Kan for talking to YouTube (both
MIT licensed, as is this add-on).

- a note on the TV when a phone connects or disconnects (can be switched off)
- the name the apps show is Kodi's device name, or one set in the add-on settings
- "Stop casting" in the app stops the video, 10 seconds later: the app says the same goodbye for a moment when its
  player is swiped down to the small one; a phone that only went to sleep leaves it playing
- casts play YouTube's original audio, even where the YouTube add-on would start a translated (dubbed) track;
  a setting leaves that to the add-on instead, and a track picked in the phone's app is followed
- a cast that doesn't start, or that YouTube stops sending partway (it refuses the rest; the picture freezes or
  breaks up, the sound stutters), is asked for again, once; if that fails too it's stopped, and the TV says so in
  place of Kodi's "Playback failed" box, with Try again (YouTube may send it the next time, for a while at least),
  and the YouTube add-on's sign-in when it isn't signed in (only a slight chance that it helps: YouTube judges the
  connection more than the account). Nothing tells other add-ons about it, so while its own video plays the
  receiver reads Kodi's log: for the address Kodi couldn't open, the YouTube add-on not running at all, and
  InputStream Adaptive giving up on a piece of the stream, usually seconds before it shows; with the YouTube add-on
  and Tubed alike
- while a cast takes longer than a few seconds to start, or is asked for again, a small progress bar says so and
  counts down to the minute after which the receiver gives up: Kodi's own spinner alone looks as if it hung
- YouTube's own autoplay of related videos isn't there; the queue is

Settings → *Detailed log* writes every step to Kodi's log, for when something doesn't work.

### yt-dlp for YouTube Cast Receiver

An add-on of its own (`script.module.ytcast.ytdlp`), for when the YouTube add-on can't get the whole video: YouTube
refuses it more than a minute in for clients that aren't signed in its own way. With it installed, the receiver
looks the cast video up with yt-dlp, which keeps up with YouTube's changes, and plays it from a DASH manifest through
InputStream Adaptive. Choosing *yt-dlp* under *Play with* without it installed offers to install it; *Automatic* uses
it first once it's there.

- on first use it fetches yt-dlp and Deno, the JavaScript runtime yt-dlp needs for YouTube's player script (about
  100 MB), from their GitHub releases, checks them against the checksums published beside them, and keeps both up to
  date by itself (yt-dlp is looked at every 6 hours, Deno monthly): no release of this add-on is needed when YouTube
  changes something
- where Deno has no build (32-bit ARM, for one) it takes QuickJS ([quickjs-ng](https://github.com/quickjs-ng/quickjs)),
  which works but takes several times longer; Android isn't possible, as it doesn't let add-ons run downloaded programs
- the video in up to the quality picked in the receiver's settings (1080p unless changed), VP9 or H.264, which most
  devices decode in hardware; AV1 only where allowed there; the sound in the video's original language
- a cast takes some seconds to look up (on a Chromebox with a Celeron, about 7); while one plays, the next in the
  queue is looked up, so it starts right away
- yt-dlp only looks the video up and gets nothing to YouTube's history; no account is used
- *Automatic* uses it only when InputStream Adaptive is installed too, which it plays through

### Saving casts to the library

While a cast plays, it can be saved into your music video library: from *YouTube Cast Receiver* under *Programs*
(its small menu has *Save "…" to the library* while a cast plays, and the settings), or from a remote app. Kodi asks
first, and the first time also for the library folder. A remote app, a browser extension or a script can also have a
video saved from its link alone, without casting it: [Save to Kodi](https://github.com/Eugeniusz-Gienek/save-to-kodi)
does that from Firefox. A small progress bar shows how far it is, and the TV says
where it went. Saves wait their turn in a queue: the menu under *Programs* lists them, and one picked there can be
stopped or taken off. The same video isn't queued twice, and one saved before is only saved again when you say so.

**On this box** (the default; it needs the yt-dlp add-on above, and ffmpeg: on LibreELEC its *ffmpeg tools*, which
the receiver offers to install):

- yt-dlp gets the best video up to the quality chosen under *Saving to the library* (4K unless changed): SDR first,
  VP9 before AV1, which few boxes decode; and the best sound in the original language (not a dubbed track, not
  YouTube's "stable volume" version)
- video above 1080p, or AV1, becomes HEVC on the graphics chip (VAAPI), which plays smoothly on boxes that stutter on
  4K VP9: on a Chromebox (Celeron 3865U), 30 seconds of 4K take about a minute; HEVC and up to 1080p VP9 or H.264 are
  only repacked. The sound is never converted. Without a graphics chip for it, the video stays as YouTube sent it
- it's then tagged by **mvtag** (included in the yt-dlp add-on): MusicBrainz is asked about the video's own address
  first (it links many official videos to their recording), then by artist and title, which come from YouTube's
  details (YouTube Music's artist and track where there are some); the result is named and filed like the rest of the
  collection (`ARTIST - Title.mkv`, the collection's spellings of artists, guests as "feat."), with a Kodi `.nfo`,
  YouTube's thumbnail (or a frame, when it's plain) and the cover from the Cover Art Archive
- it goes into Kodi's library straight away (the progress bar waits until Kodi has it), and cached pictures that
  changed are dropped. When Kodi's scan doesn't take it, the TV says so: the folder then isn't in Kodi's videos
  with its content set to music videos
- a cover goes under whoever plays it: `KISS - Title (cover by BAND)` becomes `BAND - Title (KISS Cover)`. The band's
  name is the channel's (what it's called today), unless the channel is a label's or a guest's. When only the
  description speaks of a cover, the TV asks to have a look at the video's details
- when MusicBrainz doesn't answer, mvtag tries once more a little later; if it still can't, the clip gets a plain
  `.nfo` with what YouTube says, so Kodi takes it, and the TV says so (an mvtag run on it later does it properly)
- the downloads go to a hidden folder in the library folder (the same disk, so nothing is copied twice and the box's
  own disk isn't filled), and are gone afterwards, also when saving fails or is stopped

mvtag keeps its settings and cache in the yt-dlp add-on's folder:
`userdata/addon_data/script.module.ytcast.ytdlp/mvtag/`. Its `config.toml` is written on the first save, with
comments; your own mvtag config (and `files.d/`) can go there as they are. AcoustID needs `fpcalc`, which LibreELEC
doesn't have, so there the lookups are MusicBrainz's. The first save reads every clip of the folder once (mvtag
compares the new one with the collection); after that only what changed.

mvtag also runs on its own (`python3 …/lib/ytcast_ytdlp/mvtag.py --help`), on the box or on a computer with the
folder over sshfs. It then tells Kodi what it changed through Kodi's port 9090 on the folder's machine (on by
default for programs on the box itself; from elsewhere, Kodi's *Allow remote control from applications on other
systems*), or with a `kodi.conf`, as the top of the script describes.

**Links for the videos you have already:** the yt-dlp add-on can find a collection's videos on YouTube and store their
links, over SSH on the box (here LibreELEC's paths):

```
cd /storage/.kodi/addons/script.module.ytcast.ytdlp/lib
python3 -m ytcast_ytdlp.sound /path/to/the/videos                      # only looks
python3 -m ytcast_ytdlp.sound /path/to/the/videos --apply --links
```

- a video is found by the address in its tags, or by a search for its artist and title. Then the two sounds are compared
  in five places: only the same recording, in step from beginning to end, counts. So a live or karaoke version isn't
  taken for the studio one, and a cover gets the link of that very cover, not of the original
- before a sound is replaced, the whole song is compared, too: a version with a word bleeped, muted or sung differently
  isn't taken. `--check` listens through the videos that got another sound before 0.3.3 and names those where that
  happened; `--check --apply` puts the old sound back there
- where the end of a video was cut off, the new sound ends there, too. Before 0.3.3 it went on: `--ends` names those
  videos, `--ends --apply` ends their sound with the picture
- the link becomes the clip's `<uniqueid type="youtube">` in its `.nfo` and in Kodi's library (for apps:
  `VideoLibrary.GetMusicVideos` with the property `uniqueid` gives `{"youtube": "…"}`, the part after
  `https://www.youtube.com/watch?v=`). Nothing else about the clip changes. Videos saved by the receiver have it anyway
- stereo AAC or Opus below 90k, which some apps save, is replaced by YouTube's best sound of that very video when that
  has a good deal more. The picture stays as it is to the byte, the old sound is kept in `.originals/sound` in that
  folder, and `--undo` puts it back. (For YouTube Premium's sound, see below.) YouTube's usual AAC (about 128k) isn't replaced by its Opus of about as much: it
  has more highs, but long pure tones can sound worse in it
- folders inside only with `--subfolders`. A big collection takes hours. It goes on when the terminal is closed, and
  started again it goes on where it stopped (`--stop` stops it). When the connection is gone, it waits and goes on by
  itself once that's back. When YouTube wants a break, it says so. An update of the add-on meanwhile doesn't disturb it
  (from 0.3.2 on); what's new in it takes `--stop` and the same command again
- a video once looked at isn't looked at again. `--again` does, with `--match TEXT` only for those with that in their name

**YouTube Premium's sound and picture:** YouTube gives its Premium members a better sound (about 256k instead of 128k),
and of videos that aren't there in more than 1080p sometimes a better 1080p picture. Saved videos can have both, with your
own login. On a computer with Firefox, this signs you in and puts the login on the box:

```
curl -LO https://raw.githubusercontent.com/Eugeniusz-Gienek/kodi-addons/main/tools/youtube_login.py
python3 youtube_login.py root@KODI
```

It opens a Firefox of its own, with an empty profile. Sign in there, wait for YouTube, and close it. Only YouTube's cookies
go to the box (`userdata/addon_data/script.module.ytcast.ytdlp/youtube-cookies.txt`, readable for its owner only), and
nothing stays on the computer. Without a box it writes that file, to be copied by hand.

- that file is as good as a password. *Settings → Saving to the library → YouTube Premium's sound* shows how it is, and
  removes it; your Google account can end that login, too (*Security → Your devices*)
- **YouTube may block accounts that are used outside its own apps.** So the login is used for these two only, once per
  video; looking videos up, searching and everything else goes without it. Only when the one that's looked for may be
  age-restricted, `--premium` looks at that one with it, too. The risk stays yours
- when YouTube wants to check that you're not a robot, or the login has run out, it isn't used any more until you sign in
  again. The TV says so, and videos are saved with the usual sound meanwhile

The videos you have already get that sound with `--premium` (the picture stays the one you have):

```
cd /storage/.kodi/addons/script.module.ytcast.ytdlp/lib
python3 -m ytcast_ytdlp.sound /path/to/the/videos --premium                      # only looks
python3 -m ytcast_ytdlp.sound /path/to/the/videos --apply --premium --limit 3
python3 -m ytcast_ytdlp.sound /path/to/the/videos --apply --premium
```

That's stereo AAC below 140k and Opus below 200k. It asks for one song every three minutes and at most a hundred in 24
hours, so some hundred videos take days; it waits by itself. As above, only the same recording is taken, and `--undo` puts
the old sound back.

**With mvget**: *Save with: An mvget server* hands the link to an mvget server instead (its address, user and
password in the settings): a small service that does the same on a stronger machine (converting with NVENC there),
with mvtag. The receiver uses its API (`POST /api/add`, then `GET /api/jobs`, Basic auth and an `X-Mvget: 1`
header), and the TV shows its steps.

**Skipping what isn't music:** many music videos begin with talk or end with credits. Kinopilot (from 1.8.0 on) knows
where the music begins and ends in yours, from [SponsorBlock](https://sponsor.ajay.app) or because you've set it. With
*Save on Kodi* under *Skipped in music videos* it hands that over (from 0.15.0 on), and Kodi skips by itself from then
on, with any remote and with the phone switched off. For that, a small text file goes next to each video with something
to skip: an [edit list](https://kodi.wiki/view/Edit_decision_list), with the video's name and `.edl` at the end. Kodi
reads it whenever it starts the video. The videos themselves stay as they are.

- changes in Kinopilot go there by themselves. With several phones the newer one counts, and what somebody has set by
  hand counts for more than what SponsorBlock says. You can also edit the files: that counts as set by hand
- edit lists from elsewhere stay as they are. Ours begin with `## Kinopilot`
- *Remove from Kodi* in Kinopilot deletes them again. Without the app:
  `grep -l --include='*.edl' -r '^## Kinopilot' /path/to/the/videos | while read -r f; do rm "$f"; done`

**For remote apps:** the saves wait in a queue, one at a time, and can be followed, reordered and taken back. The
playing cast is in `Window(Home).Property(ytcast.video_id)` and `Window(Home).Property(ytcast.title)` (empty when no
cast plays); `Window(Home).Property(ytcast.saved)` has its file name when it was saved before (and is still there).
`XBMC.GetInfoLabels` reads them. Commands go through `JSONRPC.NotifyAll`:

| Message | Data | What it does |
|---|---|---|
| `ytcast.save` | `{"url": "…", "title": "…", "confirmed": true, "again": true, "ask": "…"}` | saves a video. All of it is optional. `url`: a link to a YouTube video, or its id (from 0.13.0 on); without it, it's the playing cast. `title`: what to call it meanwhile, else YouTube is asked. `confirmed`: the TV doesn't ask again, `again`: nor about one saved before; `ask`: any word of yours, to find the answer |
| `ytcast.save_cancel` | `{"id": 3}` | takes a waiting save off the queue, or stops the running one |
| `ytcast.save_move` | `{"id": 3, "position": 0}` | puts a waiting save at that place among the waiting ones (0: next) |

```json
{"jsonrpc": "2.0", "id": 1, "method": "JSONRPC.NotifyAll",
 "params": {"sender": "kinopilot", "message": "ytcast.save", "data": {"confirmed": true, "ask": "k7"}}}
```

Before sending a `url`, check that `Window(Home).Property(ytcast.version)` has something in it: it's there from 0.13.0
on, while the add-on runs. An older one doesn't know links and saves the playing cast instead. From a script:

```sh
curl -u user:password -H 'Content-Type: application/json' http://kodi:8080/jsonrpc -d '{"jsonrpc": "2.0", "id": 1,
  "method": "JSONRPC.NotifyAll", "params": {"sender": "script", "message": "ytcast.save",
  "data": {"url": "https://www.youtube.com/watch?v=…", "confirmed": true}}}'
```

`Window(Home).Property(ytcast.save.answer)` then says what became of it, as JSON: `{"ask": "k7", "answer": "queued",
"id": 3, "ahead": 1}`. The answer is `queued`, `duplicate` (that video is in the queue already, `id` is its save),
`saved` (a `url` that was saved before, as `file`; ask the person and send it again with `again`), `nothing` (no cast
plays), `link` (that isn't a YouTube video), `cancelled` (no on the TV), `folder` (the TV asks for the library folder first) or `engine`
(the yt-dlp add-on is missing; Kodi offers it).

`Window(Home).Property(ytcast.save.queue)` has the queue as JSON: `{"jobs": [...], "done": [...]}`, the running save
first and then the waiting ones, and the last ten finished, newest first. Each has `id`, `video_id`, `title`, `state`
(`saving`, `waiting`, `done`, `failed`, `cancelled`) and `where` (`box` or `mvget`); a running one `step` (`looking`,
`video`, `audio`, `convert`, `repack`, `tagging`, `library`; with mvget, mvget's own words) and `percent` (-1 when
that can't be told); a saved one `file`, `sure` (mvtag found it in MusicBrainz or AcoustID) and `in_library` (`false`
when Kodi's scan didn't take it); a failed one `kind`; finished ones the TV's `message` and `at` (Unix time). While the
login for YouTube Premium's sound doesn't work, there's also `login`: `{"trouble": "check", "since": …, "message": "…"}`
(`check`: YouTube wants to see that you're not a robot, `expired`, `signedout`, `premium`: the account doesn't have it).

What isn't music goes over the same way:

| Message | Data | What it does |
|---|---|---|
| `ytcast.skips` | `{"ask": "k8", "clips": [{"file": "/videos/a.mkv", "length": 215000, "own": "0-14200", "found": "0-13900 200000-215000", "video": "…", "by": 1, "hand": 1767312000000, "at": 1767310000000}], "all": true}` | tells what's known about some videos (fifty at a time, say) and gets back what's newer here. Times are in milliseconds. `own`: set by hand (`""`: play all of it), left out if nobody has; `found`: from SponsorBlock for the YouTube video `video`; `hand` and `at`: when somebody last decided something by hand, and when `found` last changed. `all`: with the last ones of the whole library, edit lists of videos that are gone are deleted |
| `ytcast.skips_clear` | `{"ask": "k9"}` | deletes all edit lists from here |

`Window(Home).Property(ytcast.skips)` is there while the add-on can do that: `{"files": 57}` is how many videos have an
edit list from here. `Window(Home).Property(ytcast.skips.answer)` has the answer: `{"ask": "k8", "written": 3, "removed":
0, "same": 46, "here": [...], "theirs": [...], "failed": [...]}`, where `here` are the videos about which something newer
is known here, in the same form, `theirs` have an edit list from elsewhere, and `failed` couldn't be written.

## Building

CI builds kmsvnc statically for each CPU from the commit in `KMSVNC_REF`, puts the binaries into the add-on and
publishes the repository to GitHub Pages. `tools/build_repo.py` does the zipping, `addons.xml` and checksums;
`python3 -m unittest discover -s tests` runs the tests. yt-dlp, Deno and QuickJS aren't in the repository or the
zips: yt-dlp for YouTube Cast Receiver fetches them on the device.

## License

The add-ons: Apache License 2.0; YouTube Cast Receiver, yt-dlp for YouTube Cast Receiver and Music Videos by File Name:
MIT. kmsvnc: MIT
(`service.kmsvnc/bin/LICENSE.kmsvnc`). Fetched on the device, not part of this repository: yt-dlp (Unlicense), Deno
(MIT), QuickJS (MIT).
