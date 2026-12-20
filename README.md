# Remove Ads

Cut ads out of DVB recordings (MPEG-TS) **without re-encoding**, with a small web UI.

![Web UI with three marked ad blocks, overview and detail timeline](docs/screenshot.png)

## Installation

For Debian 12 / 13, Raspberry Pi OS 12 / 13 (64-bit) and Ubuntu 24.04 / 26.04, from my
[apt repository](https://github.com/Lamarqe/apt):

    . /etc/os-release
    sudo curl -fo /etc/apt/sources.list.d/lamarqe.sources https://lamarqe.github.io/apt/$VERSION_CODENAME.sources
    sudo apt update
    sudo apt install remove-ads

The service starts automatically: open `http://<computer>:8865/`.

Set the directory with the recordings, listen address and port in `/etc/default/remove-ads`, then run
`sudo systemctl restart remove-ads`. The service runs as user `remove-ads`, group `video`, which needs write access to the
recordings. There is no login: everyone in the network can view the recordings and write new files. To
allow access from the same computer only, set `HOST="127.0.0.1"`.

## Start without installation

Needs Python 3 and ffmpeg, for the ad detection also numpy (`sudo apt install ffmpeg python3-numpy`).

    python3 remove-ads.py --dir <recordings> [--host 0.0.0.0] [--port 8865]

## Good to know

- **Ad detection** uses the station logo, without any settings per station. It takes about 1-3 minutes per recording. The
  found blocks are only suggestions; a `?` marks a border that should be checked.
- **Repeated film after the ads**: some stations show the last seconds of the film again after the ads. This is detected,
  marked in purple (*Film-Wiederholung*) and removed together with the ads.
- After the ads, SAT.1 shows up to 2 minutes of promos with the normal logo. They are not detected as ads and remain in the
  film.
- **Opening a recording** for the first time takes a while (about 2 minutes for 3 GB on a network drive), until all possible
  cut points are known. The end of an ad block snaps to the next possible cut point.
- **Cut lists** are saved automatically.
- **Export** writes a new file next to the recording; the original is not changed.
- Some players may show teletext subtitles about 0.5 s early. DVB subtitles are not affected.
