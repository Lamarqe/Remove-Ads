#!/usr/bin/env python3
"""remove_ads: cut ads out of TV recordings without re-encoding.

Small HTTP server (stdlib only) with a vanilla JS web UI. ffmpeg / ffprobe do the work:
  - frame images and a transcoded live preview, for viewing only
  - a background keyframe scan (cached), so that cut points can snap to keyframes
  - the export: one ffmpeg run per kept segment (-c copy), piped into a final remux (-c copy)
"""

import argparse
import bisect
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

APP_DIR = Path(__file__).resolve().parent
# systemd sets STATE_DIRECTORY (/var/lib/remove-ads), as the installed program directory is read-only
DATA_DIR = Path(os.environ.get('STATE_DIRECTORY') or APP_DIR / 'projects')
VIDEO_EXT = {'.ts', '.m2ts', '.mts', '.mpg', '.mpeg', '.mkv', '.mp4'}

MEDIA_DIR: Path = Path('.')


def media_path(name: str) -> Path:
  """Resolves a file name from the UI, which must stay inside MEDIA_DIR."""
  path = (MEDIA_DIR / name).resolve()
  if MEDIA_DIR not in path.parents:
    raise ValueError('path outside of media directory')
  return path


def project_file(path: Path, suffix: str) -> Path:
  rel = path.relative_to(MEDIA_DIR).as_posix().replace('/', '__')
  return DATA_DIR / (rel + suffix)


def file_stamp(path: Path) -> list:
  st = path.stat()
  return [st.st_size, int(st.st_mtime)]


def load_cuts(path: Path) -> list:
  """The saved cut list, unless the file was replaced by another one with the same name."""
  try:
    data = json.loads(project_file(path, '.cuts.json').read_text())
    return data['cuts'] if data['stamp'] == file_stamp(path) else []
  except (OSError, ValueError, KeyError):
    return []


# ---------------------------------------------------------------- probing

_probe_cache: dict = {}


def probe(path: Path) -> dict:
  stamp = file_stamp(path)
  cached = _probe_cache.get(path)
  if cached and cached['stamp'] == stamp:
    return cached
  out = subprocess.run(['ffprobe', '-v', 'quiet', '-of', 'json', '-show_format', '-show_streams', str(path)],
                       capture_output=True, check=True).stdout
  data = json.loads(out)
  fmt = data['format']
  streams = []
  for s in data['streams']:
    desc = s.get('codec_name', '?')
    if s.get('codec_type') == 'video':
      desc += f" {s.get('width')}x{s.get('height')} {s.get('display_aspect_ratio', '')}".rstrip()
    elif s.get('codec_type') == 'audio':
      desc += f" {s.get('channel_layout', '')} {int(s.get('bit_rate', 0)) // 1000}k"
    lang = s.get('tags', {}).get('language')
    streams.append({'type': s.get('codec_type'), 'desc': desc + (f' [{lang}]' if lang else '')})
  video = next((s for s in data['streams'] if s.get('codec_type') == 'video'), {})
  rate = video.get('avg_frame_rate', '25/1')
  num, _, den = rate.partition('/')
  fps = float(num) / float(den or 1) if float(num or 0) else 25.0
  info = {
    'stamp': stamp,
    'start': float(fmt.get('start_time', 0)),
    'duration': float(fmt.get('duration', 0)),
    'size': int(fmt.get('size', 0)),
    'bitrate': int(fmt.get('bit_rate', 0)),
    'fps': fps,
    'streams': streams,
  }
  _probe_cache[path] = info
  return info


# ---------------------------------------------------------------- keyframe scan

class KeyframeScan:
  """Reads the packet list of the video stream once (no decoding) and caches the keyframe times."""

  def __init__(self, path: Path):
    self.path = path
    self.stamp = file_stamp(path)
    self.cache = project_file(path, '.keyframes.json')
    self.progress = 0.0
    self.keyframes = None  # pts, relative to the start time of the file
    self.leads = None      # pts - dts of each keyframe (B-frame reorder delay)
    self.error = None
    self.thread = None
    self._load_cache()

  def _load_cache(self):
    try:
      data = json.loads(self.cache.read_text())
      if data['stamp'] == file_stamp(self.path):
        self.keyframes, self.leads = data['keyframes'], data['leads']
        self.progress = 1.0
    except (OSError, ValueError, KeyError):
      pass

  def lead_at(self, t: float) -> float:
    """pts - dts of the keyframe at t, 0 if t is no keyframe."""
    i = bisect.bisect_left(self.keyframes, t - 0.005)
    if i < len(self.keyframes) and abs(self.keyframes[i] - t) < 0.005:
      return self.leads[i]
    return 0.0

  def start(self):
    if self.keyframes is None and self.thread is None:
      self.thread = threading.Thread(target=self._run, daemon=True)
      self.thread.start()

  def _run(self):
    try:
      info = probe(self.path)
      start, duration = info['start'], info['duration'] or 1
      proc = subprocess.Popen(['ffprobe', '-v', 'quiet', '-select_streams', 'v:0', '-show_entries',
                               'packet=pts_time,dts_time,flags', '-of', 'csv=p=0', str(self.path)],
                              stdout=subprocess.PIPE, text=True)
      found = []
      for line in proc.stdout:
        pts, dts, flags = (line.split(',') + ['', ''])[:3]
        if not pts or pts == 'N/A':
          continue
        rel = float(pts) - start
        if 'K' in flags:
          lead = float(pts) - float(dts) if dts not in ('', 'N/A') else 0.0
          found.append((round(rel, 6), round(lead, 6)))
        self.progress = min(rel / duration, 0.999)
      proc.wait()
      found.sort()
      keyframes, leads = [k for k, _ in found], [l for _, l in found]
      DATA_DIR.mkdir(exist_ok=True)
      self.cache.write_text(json.dumps({'stamp': file_stamp(self.path), 'keyframes': keyframes, 'leads': leads}))
      self.keyframes, self.leads = keyframes, leads
      self.progress = 1.0
    except Exception as exc:  # pylint: disable=broad-except
      self.error = str(exc)
    finally:
      self.thread = None


_scans: dict = {}
_scans_lock = threading.Lock()


def keyframe_scan(path: Path) -> KeyframeScan:
  with _scans_lock:
    scan = _scans.get(path)
    if scan is None or scan.stamp != file_stamp(path):   # new, or the file was replaced
      scan = _scans[path] = KeyframeScan(path)
    scan.start()
    return scan


# ---------------------------------------------------------------- frame images

_thumb_cache: OrderedDict = OrderedDict()
_thumb_lock = threading.Lock()
_ffmpeg_slots = threading.Semaphore(6)


def seek_args(path: Path, t: float) -> tuple:
  """ffmpeg arguments (before and after the input) to start exactly at t.

  A plain input seek may land on the next keyframe in MPEG-TS, which shows a picture up to one GOP too late:
  seek the input some seconds early and drop the rest after decoding.
  """
  t = max(0.0, t)
  pre = max(0.0, t - 2.5)
  return ['-ss', f'{pre:.3f}', '-i', str(path)], ['-ss', f'{t - pre - .002:.3f}'] if t > pre else []


def frame_jpeg(path: Path, t: float, width: int, fast: bool = False) -> bytes:
  key = (path, *file_stamp(path), round(t, 3), width, fast)
  with _thumb_lock:
    if key in _thumb_cache:
      _thumb_cache.move_to_end(key)
      return _thumb_cache[key]
  # deinterlace, square pixels (DVB: 720x576 anamorphic), then scale to the requested width
  vf = f'yadif,scale=trunc(iw*sar/2)*2:ih,setsar=1,scale={width}:-2'
  with _ffmpeg_slots:
    seek_in, seek_out = (['-ss', f'{max(t, 0):.3f}', '-i', str(path)], []) if fast else seek_args(path, t)
    data = subprocess.run(['ffmpeg', '-v', 'quiet', '-nostdin', *seek_in, *seek_out, '-map', '0:v:0',
                           '-frames:v', '1', '-vf', vf, '-q:v', '4', '-f', 'image2pipe', '-c:v', 'mjpeg', 'pipe:1'],
                          capture_output=True, check=False).stdout
  with _thumb_lock:
    _thumb_cache[key] = data
    while len(_thumb_cache) > 3000:
      _thumb_cache.popitem(last=False)
  return data


# ---------------------------------------------------------------- export

class ExportJob:

  def __init__(self, src: Path, dst: Path, keep: list, subtitles: bool, scan: 'KeyframeScan'):
    self.src, self.dst, self.subtitles = src, dst, subtitles
    # With -c copy, ffmpeg (6.1 and 9.0) starts a stream at the first keyframe whose *dts* is >= the output -ss: the
    # seek must go to the dts of the keyframe (pts - reorder lead). The audio then starts these few frames
    # (0.12 s for DVB MPEG-2) before the first picture: unavoidable without re-encoding.
    self.keep = [[max(0.0, a - scan.lead_at(a) - 0.001), b] for a, b in keep]
    self.total = sum(b - a for a, b in self.keep)
    self.source_keep = keep
    self.progress = 0.0
    self.state = 'running'
    self.message = ''
    self.started = time.time()
    self.finished = None
    self.proc = None
    self.cancelled = False
    threading.Thread(target=self._run_and_stop_clock, daemon=True).start()

  def _run_and_stop_clock(self):
    try:
      self._run()
    finally:
      self.finished = time.time()

  def cut_report(self, source_duration: float) -> str:
    """Where the joins are in the new file, to check them in a player, and what was removed there."""
    lines, position = [], 0.0
    first, last = self.source_keep[0][0], self.source_keep[-1][1]
    if first > 0.5:
      lines.append(f'Anfang: {fmt_time(first)} entfernt')
    for n in range(1, len(self.keep)):
      position += self.keep[n - 1][1] - self.keep[n - 1][0]
      removed_from, removed_to = self.source_keep[n - 1][1], self.source_keep[n][0]
      # the first picture after the join follows its sound by the reorder delay
      join = position + removed_to - self.keep[n][0]
      lines.append(f'Schnitt {n} bei {fmt_time(join)} – {fmt_time(removed_to - removed_from)} entfernt '
                   f'(Original {fmt_time(removed_from)} bis {fmt_time(removed_to)})')
    if source_duration - last > 0.5:
      lines.append(f'Ende: {fmt_time(source_duration - last)} entfernt')
    return '\n'.join(['', 'Schnittstellen in der neuen Datei:'] + lines) if lines else ''

  def to_json(self) -> dict:
    return {'state': self.state, 'progress': self.progress, 'message': self.message,
            'output': self.dst.name, 'elapsed': (self.finished or time.time()) - self.started}

  # Each kept segment is stream-copied by its own ffmpeg run: input seek a few seconds early (fast), then an
  # exact output seek just before the keyframe's dts, -t for the length, and -output_ts_offset so that the timestamps
  # continue seamlessly from the previous segment. The MPEG-TS outputs are piped one after the other into a
  # final ffmpeg, which remuxes them (-c copy) into one clean stream (continuity counters, PCR).
  # -fix_teletext_pts 0: by default ffmpeg replaces teletext timestamps by PCR based ones when reading, which
  # would move the teletext 0.56 s ahead of the picture in this second pass.
  # (The concat demuxer with inpoint/outpoint was tested and is unreliable on MPEG-TS: it lost the first GOP
  # and ended segments early.)
  SEEK_MARGIN = 5.0

  def _segment_cmd(self, a: float, b: float, offset: float) -> list:
    pre = max(0.0, a - self.SEEK_MARGIN)
    cmd = ['ffmpeg', '-v', 'error', '-nostdin', '-ss', f'{pre:.6f}', '-i', str(self.src),
           '-ss', f'{a - pre:.6f}', '-t', f'{b - a:.6f}',
           '-map', '0:v:0', '-map', '0:a?']
    if self.subtitles:
      cmd += ['-map', '0:s?']
    return cmd + ['-c', 'copy', '-output_ts_offset', f'{offset:.6f}', '-f', 'mpegts', 'pipe:1']

  def _run(self):
    tmp_out = self.dst.with_name('.' + self.dst.name + '.part')
    stderr_lines: list = []
    remux_cmd = ['ffmpeg', '-v', 'error', '-nostats', '-progress', 'pipe:1', '-y',
                 '-probesize', '50M', '-analyzeduration', '20M', '-fix_teletext_pts', '0', '-f', 'mpegts', '-i', 'pipe:0',
                 '-map', '0', '-c', 'copy', '-f', 'mpegts', str(tmp_out)]
    try:
      remux = self.proc = subprocess.Popen(remux_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, text=False)
      threading.Thread(target=self._read_progress, args=(remux.stdout,), daemon=True).start()
      threading.Thread(target=lambda: stderr_lines.extend(l.decode(errors='replace') for l in remux.stderr),
                       daemon=True).start()
      offset = 0.0
      for a, b in self.keep:
        if self.cancelled:
          break
        seg = self.segment_proc = subprocess.Popen(self._segment_cmd(a, b, offset),
                                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        threading.Thread(target=lambda p=seg: stderr_lines.extend(l.decode(errors='replace') for l in p.stderr),
                         daemon=True).start()
        shutil.copyfileobj(seg.stdout, remux.stdin, 1 << 20)
        if seg.wait() and not self.cancelled:
          raise RuntimeError(f'Segment {fmt_time(a)}–{fmt_time(b)}: ffmpeg exit code {seg.returncode}')
        offset += b - a
      remux.stdin.close()
      remux.wait()
      if self.cancelled:
        self.state, self.message = 'cancelled', 'Abgebrochen'
        tmp_out.unlink(missing_ok=True)
      elif remux.returncode:
        raise RuntimeError(f'ffmpeg exit code {remux.returncode}')
      else:
        os.replace(tmp_out, self.dst)
        out_info = probe(self.dst)
        self.progress = 1.0
        self.message = (f'{self.dst.name}: {fmt_time(out_info["duration"])} '
                        f'({out_info["size"] / 1e9:.2f} GB), erwartet {fmt_time(self.total)}, '
                        f'Dauer {time.time() - self.started:.0f} s\n' + self.cut_report(probe(self.src)['duration']))
        self.state = 'done'
    except Exception as exc:  # pylint: disable=broad-except
      for proc in (self.proc, getattr(self, 'segment_proc', None)):
        if proc:
          proc.kill()
          proc.wait()
      tmp_out.unlink(missing_ok=True)
      if self.cancelled:
        self.state, self.message = 'cancelled', 'Abgebrochen'
        return
      self.state = 'error'
      details = ''.join(l for l in stderr_lines if not re.search('Invalid frame dimensions|Last message repeated', l))
      self.message = f'{exc}\n{details[-1500:]}'.strip()

  def _read_progress(self, stream):
    for line in stream:
      key, _, value = line.decode(errors='replace').strip().partition('=')
      if key == 'out_time_us' and value.lstrip('-').isdigit():
        self.progress = max(0.0, min(int(value) / 1e6 / (self.total or 1), 0.999))

  def cancel(self):
    self.cancelled = True
    for proc in (getattr(self, 'segment_proc', None), self.proc):
      if proc and proc.poll() is None:
        proc.kill()


def fmt_time(sec: float) -> str:
  sec = int(round(sec))
  return f'{sec // 3600}:{sec // 60 % 60:02d}:{sec % 60:02d}'


_job = None


# ---------------------------------------------------------------- ad detection

class DetectJob:

  def __init__(self, path: Path):
    self.path = path
    self.version = '-'.join(map(str, file_stamp(path)))
    self.state, self.progress, self.text, self.message = 'running', 0.0, '', ''
    self.blocks: list = []
    self.cancelled = False
    threading.Thread(target=self._run, daemon=True).start()

  def to_json(self) -> dict:
    return {'state': self.state, 'progress': self.progress, 'text': self.text, 'message': self.message,
            'file': self.path.relative_to(MEDIA_DIR).as_posix(), 'version': self.version, 'blocks': self.blocks}

  def _progress(self, fraction: float, text: str):
    self.progress, self.text = fraction, text

  def _run(self):
    try:
      import detect  # pylint: disable=import-outside-toplevel
    except ImportError:
      self.state = 'error'
      self.message = 'Die Werbeerkennung braucht numpy: sudo apt install python3-numpy'
      return
    try:
      result = detect.detect(self.path, self._progress, lambda: self.cancelled)
      self.blocks = result['blocks']
      if result['logo'] is None:
        self.message = 'Kein Senderlogo gefunden – ohne Logo ist keine Erkennung möglich'
      self.state, self.progress = 'done', 1.0
      DATA_DIR.mkdir(exist_ok=True)
      project_file(self.path, '.detect.json').write_text(json.dumps(self.to_json(), indent=1))
    except detect.Cancelled:
      self.state, self.message = 'cancelled', 'Abgebrochen'
    except Exception as exc:  # pylint: disable=broad-except
      self.state, self.message = 'error', f'Erkennung fehlgeschlagen: {exc}'


_detect = None


def detect_status(path: Path):
  """The running search (of any file), else the last result for this file."""
  if _detect and (_detect.state == 'running' or _detect.path == path):
    return _detect.to_json()
  try:
    return json.loads(project_file(path, '.detect.json').read_text())
  except (OSError, ValueError):
    return None


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
  protocol_version = 'HTTP/1.1'

  def log_message(self, format, *args):  # pylint: disable=redefined-builtin
    pass

  # --- helpers

  def _send(self, body: bytes, ctype: str, status=HTTPStatus.OK, cache=False):
    self.send_response(status)
    self.send_header('Content-Type', ctype)
    self.send_header('Content-Length', str(len(body)))
    self.send_header('Cache-Control', 'max-age=86400' if cache else 'no-store')
    self.end_headers()
    self.wfile.write(body)

  def _json(self, obj, status=HTTPStatus.OK):
    self._send(json.dumps(obj).encode(), 'application/json', status)

  def _error(self, msg, status=HTTPStatus.BAD_REQUEST):
    self._json({'error': msg}, status)

  def _body(self) -> dict:
    length = int(self.headers.get('Content-Length', 0))
    return json.loads(self.rfile.read(length) or b'{}')

  # --- routing

  def do_GET(self):  # pylint: disable=invalid-name
    url = urlparse(self.path)
    q = {k: v[0] for k, v in parse_qs(url.query).items()}
    try:
      if url.path in ('/', '/index.html'):
        self._send((APP_DIR / 'index.html').read_bytes(), 'text/html; charset=utf-8')
      elif url.path == '/favicon.ico':
        self._send(b'', 'image/x-icon', HTTPStatus.NO_CONTENT)
      elif url.path == '/api/files':
        self._json(list_files())
      elif url.path == '/api/info':
        path = media_path(q['file'])
        info = {k: v for k, v in probe(path).items() if k != 'stamp'}
        info['cuts'] = load_cuts(path)
        info['version'] = '-'.join(map(str, file_stamp(path)))
        keyframe_scan(path)
        self._json(info)
      elif url.path == '/api/keyframes':
        scan = keyframe_scan(media_path(q['file']))
        self._json({'progress': scan.progress, 'error': scan.error, 'keyframes': scan.keyframes})
      elif url.path == '/api/frame':
        data = frame_jpeg(media_path(q['file']), float(q['t']), min(int(q.get('w', 160)), 1280), 'fast' in q)
        self._send(data, 'image/jpeg', cache=True)
      elif url.path == '/api/preview':
        self._preview(media_path(q['file']), float(q['t']))
      elif url.path == '/api/job':
        self._json(_job.to_json() if _job else None)
      elif url.path == '/api/detect':
        self._json(detect_status(media_path(q['file'])))
      else:
        self._error('not found', HTTPStatus.NOT_FOUND)
    except (KeyError, ValueError) as exc:
      self._error(f'bad request: {exc}')
    except (BrokenPipeError, ConnectionResetError):
      pass

  def do_PUT(self):  # pylint: disable=invalid-name
    url = urlparse(self.path)
    q = {k: v[0] for k, v in parse_qs(url.query).items()}
    try:
      if url.path == '/api/cuts':
        path = media_path(q['file'])
        cuts = [[float(a), float(b)] for a, b in self._body()['cuts']]
        DATA_DIR.mkdir(exist_ok=True)
        project_file(path, '.cuts.json').write_text(json.dumps({'file': q['file'], 'stamp': file_stamp(path), 'cuts': cuts},
                                                                  indent=1))
        self._json({'ok': True})
      else:
        self._error('not found', HTTPStatus.NOT_FOUND)
    except (KeyError, ValueError, TypeError) as exc:
      self._error(f'bad request: {exc}')

  def do_POST(self):  # pylint: disable=invalid-name
    global _job, _detect  # pylint: disable=global-statement
    url = urlparse(self.path)
    try:
      if url.path == '/api/export':
        if _job and _job.state == 'running':
          return self._error('Es läuft bereits ein Export', HTTPStatus.CONFLICT)
        body = self._body()
        src = media_path(body['file'])
        name = body['output'].strip()
        if not name or '/' in name or name.startswith('.') or not name.lower().endswith('.ts'):
          return self._error('Ungültiger Dateiname (muss auf .ts enden)')
        dst = src.with_name(name)
        if dst == src:
          return self._error('Die Ausgabe darf nicht die Originaldatei überschreiben')
        if dst.exists() and not body.get('overwrite'):
          return self._json({'exists': True}, HTTPStatus.CONFLICT)
        keep = [[float(a), float(b)] for a, b in body['keep'] if float(b) - float(a) > 0.01]
        if not keep:
          return self._error('Nichts zu exportieren')
        scan = keyframe_scan(src)
        if scan.keyframes is None:
          return self._error('Der Keyframe-Scan ist noch nicht fertig')
        _job = ExportJob(src, dst, keep, bool(body.get('subtitles', True)), scan)
        self._json(_job.to_json())
      elif url.path == '/api/detect':
        if _detect and _detect.state == 'running':
          return self._error('Es läuft bereits eine Erkennung', HTTPStatus.CONFLICT)
        _detect = DetectJob(media_path(self._body()['file']))
        self._json(_detect.to_json())
      elif url.path == '/api/detect/cancel':
        if _detect:
          _detect.cancelled = True
        self._json({'ok': True})
      elif url.path == '/api/job/cancel':
        if _job:
          _job.cancel()
        self._json({'ok': True})
      else:
        self._error('not found', HTTPStatus.NOT_FOUND)
    except (KeyError, ValueError, TypeError) as exc:
      self._error(f'bad request: {exc}')

  # --- live preview: transcoded fragmented MP4, only for viewing in the browser

  def _preview(self, path: Path, t: float):
    seek_in, seek_out = seek_args(path, t)
    cmd = ['ffmpeg', '-v', 'quiet', '-nostdin', *seek_in, *seek_out, '-t', '600',
           '-map', '0:v:0', '-map', '0:a:0?',
           '-vf', 'yadif,scale=trunc(iw*sar/2)*2:ih,setsar=1,scale=-2:360',
           '-c:v', 'libx264', '-preset', 'ultrafast', '-tune', 'zerolatency', '-g', '25',
           '-c:a', 'aac', '-b:a', '128k', '-ac', '2',
           '-movflags', 'frag_keyframe+empty_moov+default_base_moof', '-f', 'mp4', 'pipe:1']
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
      self.send_response(HTTPStatus.OK)
      self.send_header('Content-Type', 'video/mp4')
      self.send_header('Cache-Control', 'no-store')
      self.send_header('Connection', 'close')
      self.end_headers()
      self.close_connection = True
      while chunk := proc.stdout.read1(65536):
        self.wfile.write(chunk)
    finally:
      proc.kill()
      proc.wait()


def list_files() -> list:
  result = []
  for root, dirs, files in os.walk(MEDIA_DIR):
    dirs[:] = sorted(d for d in dirs if not d.startswith('.'))
    for name in sorted(files):
      path = Path(root) / name
      if path.suffix.lower() in VIDEO_EXT and not name.startswith('.'):
        rel = path.relative_to(MEDIA_DIR).as_posix()
        result.append({'name': rel, 'size': path.stat().st_size,
                       'cuts': bool(load_cuts(path))})
  return result


def main():
  global MEDIA_DIR  # pylint: disable=global-statement
  parser = argparse.ArgumentParser(description='Cut ads out of TV recordings without re-encoding')
  parser.add_argument('--dir', default='/media/NAS/Public/Videos/Aufnahme', help='directory with the recordings')
  parser.add_argument('--host', default='0.0.0.0', help='listen address (127.0.0.1 for this computer only)')
  parser.add_argument('--port', type=int, default=8865)
  args = parser.parse_args()
  for tool in ('ffmpeg', 'ffprobe'):
    if not shutil.which(tool):
      sys.exit(f'{tool} not found')
  MEDIA_DIR = Path(args.dir).resolve()
  server = ThreadingHTTPServer((args.host, args.port), Handler)
  server.daemon_threads = True
  print(f'remove_ads: http://{args.host}:{args.port}/  (recordings in {MEDIA_DIR})')
  try:
    server.serve_forever()
  except KeyboardInterrupt:
    pass


if __name__ == '__main__':
  main()
