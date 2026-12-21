# Kodi add-ons

Kodi add-ons I make alongside [Kinopilot](https://github.com/Eugeniusz-Gienek/kinopilot), my remote for Kodi.
They're published as a Kodi repository: https://eugeniusz-gienek.github.io/kodi-addons/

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

## Installing the repository

1. In Kodi: Settings → System → Add-ons → turn on *Unknown sources*.
2. Settings → File manager → Add source → `https://eugeniusz-gienek.github.io/kodi-addons/`
3. Add-ons → Install from zip file → that source → `repository.eugeniusz-gienek-….zip`
4. Add-ons → Install from repository → *Eugeniusz-Gienek's add-ons* → pick what you want.

Updates then come in like for any other add-on.

## Building

CI builds kmsvnc statically for each CPU from the commit in `KMSVNC_REF`, puts the binaries into the add-on and
publishes the repository to GitHub Pages. `tools/build_repo.py` does the zipping, `addons.xml` and checksums;
`python3 -m unittest discover -s tests` runs the tests.

## License

The add-ons: Apache License 2.0. kmsvnc: MIT (`service.kmsvnc/bin/LICENSE.kmsvnc`).
