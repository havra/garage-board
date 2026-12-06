# Garage Board

A retro airport-style departure board for an Android TV (or any Leanback
device). A small LAN server renders a JSON feed and a WebView APK shows it
fullscreen. The APK does not need to be rebuilt when the feed changes.

This is **version 1**, written for Ricardo Havranek's garage TV. It is
original work. A later WebGL "v2" experiment that followed a third-party
demo is **not** included here.

## Built with Grok / Grok Bot

Grok Bot designed the board, the JSON feed, the Android Leanback wrapper,
the Home Assistant helper automation, and the latency checks, then installed
it on the TV and NVIDIA Shield in the lab. This repository is a sanitized
snapshot: example hosts and package id `us.example.garageboard` only.

## Layout

- `server/garage_board.py` — feed + static board assets
- `board/` — HTML/CSS/JS split-flap style front end
- `android/` — Leanback WebView wrapper (package `us.example.garageboard`)
- `systemd/garage-board.service` — example unit
- `ha/garage_board_tv.yaml` — optional Home Assistant automation (off by default)
- `tools/build-apk.sh` / `tools/latency_test.py`

The Terminus font under `board/fonts/` is licensed under the SIL Open Font
License (see `board/fonts/OFL-TerminusTTF.txt`). The rest of the project is MIT.

## Quick start

```bash
python3 server/garage_board.py
# browse http://127.0.0.1:8878/
# JSON feed: http://127.0.0.1:8878/api/board.json
```

Point the Android WebView at your LAN URL, or set it in
`android/res/xml/network_security_config.xml` and `android/src/.../MainActivity.java`.
Home Assistant tokens, if you use the optional light/wake helpers, come from
the environment (`hass_token`); they are not stored in this repo.

## License

MIT, except the bundled Terminus font (OFL).
