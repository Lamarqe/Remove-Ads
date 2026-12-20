# Development notes

## Packaging

`debian/` contains the packaging, including the systemd service. [Lamarqe/apt](https://github.com/Lamarqe/apt) builds the
latest commit of `main` every night and publishes it in the apt repository. Build it locally with

    sudo apt install dpkg-dev debhelper dh-python
    dpkg-buildpackage -us -uc -b
    sudo apt install ../remove-ads_*_all.deb

## Ad detection (`detect.py`)

Picture and sound only: no subtitles, no EPG, no per-station settings.

1. One picture every 10 s (HD: 20 s) is read directly from the file. The station logo is learned from the recording:
   its edges are the only ones in a corner which stay the same most of the time (long lines = cinema bars are ignored).
   Long periods without it are ad blocks; pictures too bright to show the logo are not counted.
2. Around each border every frame is analysed. Start: the cut at which the logo disappears or changes its color
   (split screen ads). End: the cut after which the normal logo is back; promos with a logo in between are bridged.
3. The pictures before the ads are searched again after them (correlation of 64x48 pictures, without the borders because of
   logo and banners). A repeat matches frame by frame for 5 s or more and ends with the picture at which the ads interrupted
   the film, so both edges are exact. `repeat` in the result is the end of the ads, `end` the end of the repeat. The UI moves
   both edges together to a keyframe within the repeat: no picture is lost or doubled.

Checked by eye on RTL II, RTL, VOX, ProSieben, SAT.1, SUPER RTL; ZDF (no ads) gives no blocks. Not used: subtitles (rare),
loudness (no difference), keyframe distances (a strong hint on RTL II, but SAT.1 has a fixed distance).

## How it works

- **Viewing**: single frames as JPEG (deinterlaced, square pixels) and a live preview transcoded on the fly
  to H.264 — both only for the browser, never for the result.
- **Keyframe scan**: on opening a file, the packet list of the video stream is read once (no decoding, ~2 min
  for 3 GB over the NAS) and cached in `projects/`. The end of an ad block (= where the film resumes) snaps to
  a keyframe, because a stream copy can only start there.
- **Cut lists** are saved automatically in `projects/<file>.cuts.json`.
- **Export**: one ffmpeg run per kept segment (`-c copy`, input seek 5 s early, exact output seek to the
  keyframe's *dts*, `-output_ts_offset` for seamless timestamps), piped into one final ffmpeg that remuxes the
  whole stream (`-c copy`). No temp files; the output is written as `.<name>.part` and renamed when done.

## ffmpeg findings (6.1, export re-verified with 9.0.2)

- The concat demuxer with `inpoint`/`outpoint` is unreliable on MPEG-TS: it lost the first GOP of a segment
  and ended segments ~1.5 s early.
- With `-c copy`, an output `-ss` starts a stream at the first keyframe whose **dts** is >= the seek point.
  The keyframe's pts is later by the B-frame reorder delay (0.12 s for DVB MPEG-2), so seeking to the pts
  silently skips a whole GOP. The audio therefore starts 0.12 s (3 frames) before the first picture.
- An input `-ss` may land on the next keyframe in MPEG-TS, so single pictures were up to 0.6 s too late. They are now
  read with an input seek 2.5 s early plus an exact output seek.
- When reading MPEG-TS, ffmpeg replaces teletext timestamps by PCR based ones. In the final remux this moved the
  teletext 0.56 s ahead of the picture, hence `-fix_teletext_pts 0` there. ffmpeg based players apply the same
  replacement and may therefore still show teletext subtitles about 0.5 s early; DVB subtitles are not affected.
- Verified by matching packet MD5 hashes of the output against the source: per segment, audio, video and
  DVB subtitles have exactly the same offset (A/V in sync), no audio gaps, at most 2-3 frames video gap at a join.
