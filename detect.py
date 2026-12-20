"""Finds ad blocks in TV recordings. Needs numpy; works on the picture and sound only (no subtitles, no EPG).

1. Coarse: one picture every 10 s, read directly from the file (the NAS is the bottleneck, not the CPU).
   The station logo is learned from the recording itself: its edges are the only ones in a corner which stay
   the same during most of the recording. Ad blocks are the long periods without it.
2. Fine: around each block border every frame is analysed, to find the picture cut where the film stops / resumes.
3. Repeat: some stations show the last part of the film again after the ads. It is removed together with the ads.
"""

import json
import os
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

W, H = 720, 576          # all pictures are scaled to this size
CW, CH = 224, 144        # size of the corners which are searched for the logo
SW, SH = 64, 48          # small pictures for the detection of picture cuts
STEP = 10.0              # s between two coarse samples
WINDOW = 80.0            # s before and after a coarse border which are analysed frame by frame
BRIDGE = 75.0            # s of promos with a normal logo between the ads and the film
PTS_WRAP = 2 ** 33 / 90000    # s after which the MPEG-TS timestamps start again at 0 (26.5 h)
CORNERS = [(0, 0), (W - CW, 0), (0, H - CH), (W - CW, H - CH)]


class Cancelled(Exception):
  pass


def file_info(path: Path) -> tuple:
  out = subprocess.run(['ffprobe', '-v', 'quiet', '-show_entries', 'format=duration,start_time,size', '-of', 'json',
                        str(path)], capture_output=True, check=True).stdout
  fmt = json.loads(out)['format']
  return float(fmt['duration']), float(fmt.get('start_time', 0)), int(fmt['size'])


# ---------------------------------------------------------------- coarse samples

def _decode_at(fd: int, info: tuple, t: float, seconds: float = 1.0):
  """Decodes the first keyframe after the file position that belongs to t."""
  duration, start, size = info
  data = os.pread(fd, int(size / duration * seconds) // 188 * 188, int(t / duration * size) // 188 * 188)
  proc = subprocess.run(['ffmpeg', '-hide_banner', '-nostats', '-threads', '1', '-probesize', '350k',
                         '-analyzeduration', '300k', '-skip_frame', 'nokey', '-copyts', '-f', 'mpegts', '-i', 'pipe:0',
                         '-map', '0:v:0', '-frames:v', '1', '-vf',
                         f'showinfo=checksum=0,scale={W}:{H},format=yuv420p', '-f', 'rawvideo', 'pipe:1'],
                        input=data, capture_output=True, check=False)
  pts = re.search(rb'pts_time: *(-?[\d.]+)', proc.stderr)
  if len(proc.stdout) != W * H * 3 // 2 or not pts:
    return _decode_at(fd, info, t, 4.0) if seconds < 4 else None
  # ffmpeg only sees this piece of the file, so it cannot know that the timestamps restarted since the beginning
  rel = (float(pts[1]) - start + 60) % PTS_WRAP - 60
  return rel, np.frombuffer(proc.stdout, np.uint8)


def _planes(yuv: np.ndarray) -> tuple:
  y = yuv[:W * H].reshape(H, W)
  uv = yuv[W * H:].reshape(2, H // 2, W // 2)
  return y, uv


def coarse_samples(path: Path, progress=lambda f: None, cancelled=lambda: False) -> dict:
  info = file_info(path)
  step = STEP if info[2] / info[0] < 900e3 else 2 * STEP    # HD: four times the data per picture
  times = np.arange(5, info[0] - 5, step)
  done = []
  fd = os.open(path, os.O_RDONLY)

  def work(t):
    if cancelled():
      return None
    result = _decode_at(fd, info, t)
    done.append(1)
    progress(len(done) / len(times))
    if result is None:
      return None
    y, uv = _planes(result[1])
    return (result[0], np.stack([y[b:b + CH, a:a + CW] for a, b in CORNERS]),
            np.stack([uv[:, b // 2:(b + CH) // 2, a // 2:(a + CW) // 2] for a, b in CORNERS]))

  try:
    with ThreadPoolExecutor(4) as pool:
      rows = [r for r in pool.map(work, times) if r]
  finally:
    os.close(fd)
  if cancelled():
    raise Cancelled()
  rows.sort(key=lambda r: r[0])
  return {'t': np.array([r[0] for r in rows]), 'y': np.stack([r[1] for r in rows]),
          'uv': np.stack([r[2] for r in rows]), 'info': info}


# ---------------------------------------------------------------- station logo

def _directions(y: np.ndarray) -> tuple:
  """Edge directions, damped for flat areas: independent of contrast, works for transparent logos."""
  y = y.astype(np.float32)
  gx, gy = np.gradient(y, axis=-1), np.gradient(y, axis=-2)
  norm = np.hypot(gx, gy) + 4
  return gx / norm, gy / norm


def _logo_mask(coherence: np.ndarray, threshold: float) -> np.ndarray:
  c = coherence.copy()
  c[:6] = c[-6:] = 0
  c[:, :6] = c[:, -6:] = 0
  lines = c > .3           # the borders of cinema bars are permanent edges as well: drop long straight lines
  for r in np.where(lines.mean(1) > .4)[0]:
    c[max(0, r - 2):r + 3] = 0
  for r in np.where(lines.mean(0) > .4)[0]:
    c[:, max(0, r - 2):r + 3] = 0
  return c >= max(threshold, np.sort(c.ravel())[-600])


class Logo:

  def __init__(self, corner: int, mx, my, mask, scale: float):
    self.corner, self.mask, self.scale = corner, mask, scale
    weight = np.hypot(mx, my)[mask].sum()
    self.wx, self.wy = mx[mask] / weight, my[mask] / weight
    rows, cols = np.where(mask)
    self.box = (cols.min(), rows.min(), cols.max() + 1, rows.max() + 1)
    self.bright = 185.0    # background on which the logo cannot be seen any more
    self.color = None      # (median, tolerance) of the chroma difference logo - surroundings in the film

  @property
  def offset(self) -> tuple:
    return CORNERS[self.corner]

  def score(self, y: np.ndarray) -> np.ndarray:
    """About 1 if the logo is visible, about 0 if not. y: pictures of the logo's corner."""
    ux, uy = _directions(y)
    return (ux[:, self.mask] @ self.wx + uy[:, self.mask] @ self.wy) / self.scale

  def unclear(self, y: np.ndarray) -> np.ndarray:
    """A white logo cannot be seen on a very bright background."""
    x0, y0, x1, y1 = self.box
    return np.median(y[:, y0:y1, x0:x1], axis=(1, 2)) > self.bright

  def chroma(self, uv: np.ndarray) -> np.ndarray:
    x0, y0, x1, y1 = [v // 2 for v in self.box]
    inner = uv[:, :, y0:y1, x0:x1].astype(np.float32)
    small = self.mask[:CH // 2 * 2, :CW // 2 * 2].reshape(CH // 2, 2, CW // 2, 2).any((1, 3))[y0:y1, x0:x1]
    ring = np.concatenate([uv[:, :, max(0, y0 - 5):max(1, y0 - 1), x0:x1].reshape(len(uv), 2, -1),
                           uv[:, :, y1 + 1:y1 + 5, x0:x1].reshape(len(uv), 2, -1)], axis=2).astype(np.float32)
    return inner[:, :, small].mean(2) - ring.mean(2)


def learn_logo(samples: dict):
  best = None
  for corner in range(4):
    ux, uy = _directions(samples['y'][:, corner])
    mx, my = ux.mean(0), uy.mean(0)
    mask = _logo_mask(np.hypot(mx, my), .35)
    if mask.sum() < 40:
      continue
    good = None
    for _ in range(2):     # refine with the pictures which contain the logo
      weight = np.hypot(mx, my)[mask].sum()
      s = (ux[:, mask] @ mx[mask] + uy[:, mask] @ my[mask]) / weight
      good = s > .5 * np.percentile(s, 90)
      mx, my = ux[good].mean(0), uy[good].mean(0)
      mask = _logo_mask(np.hypot(mx, my), .4)
      if mask.sum() < 40:
        break
    if mask.sum() < 40:
      continue
    strength = np.hypot(mx, my)[mask].sum()
    if best is None or strength > best[0]:
      weight = strength
      s = (ux[:, mask] @ mx[mask] + uy[:, mask] @ my[mask]) / weight
      best = (strength, Logo(corner, mx, my, mask, float(np.median(s[good]))), good)
  if best is None:
    return None
  _, logo, good = best
  x0, y0, x1, y1 = logo.box
  y = samples['y'][:, logo.corner]
  back = np.median(y[logo.score(y) > .6][:, y0:y1, x0:x1], axis=(1, 2))
  logo.bright = max(110.0, float(np.percentile(back, 97)))
  diff = logo.chroma(samples['uv'][good, logo.corner])
  median = np.median(diff, axis=0)
  logo.color = (median, max(10.0, 5 * float(np.median(np.abs(diff - median).max(1)))))
  return logo


# ---------------------------------------------------------------- coarse blocks

def coarse_blocks(samples: dict, logo: Logo) -> list:
  """Two state Viterbi path over the samples: film (logo nearly always) / ads (logo rarely, promos only)."""
  y = samples['y'][:, logo.corner]
  absent, unclear = logo.score(y) < .45, logo.unclear(y)
  t = samples['t']
  film = np.where(absent, np.log(.06), np.log(.94))
  ads = np.where(absent, np.log(.75), np.log(.25))
  film[unclear & absent] = ads[unclear & absent] = 0
  switch = 7.0
  score, back = [0.0, -switch], []
  for f, a in zip(film, ads):
    back.append((score[1] - switch > score[0], score[0] - switch > score[1]))
    score = [max(score[0], score[1] - switch) + f, max(score[1], score[0] - switch) + a]
  state, states = int(score[1] > score[0]), []
  for b in reversed(back):
    states.append(state)
    if b[state]:
      state = 1 - state
  states = np.array(states[::-1])
  blocks, i = [], 0
  while i < len(states):
    if states[i]:
      j = i
      while j + 1 < len(states) and states[j + 1]:
        j += 1
      hits = np.where(absent[i:j + 1])[0]
      if len(hits) and t[i + hits[-1]] - t[i + hits[0]] >= 90:
        blocks.append((float(t[i + hits[0]]), float(t[i + hits[-1]])))
      i = j
    i += 1
  return blocks


# ---------------------------------------------------------------- frame exact analysis of one border

def window_data(path: Path, logo: Logo, t0: float, length: float) -> dict:
  ox, oy = logo.offset
  with tempfile.TemporaryDirectory(prefix='remove_ads_') as tmp:
    small, corner, sound = (os.path.join(tmp, n) for n in ('small', 'corner', 'sound'))
    graph = (f'[0:v:0]scale={W}:{H},format=yuv420p,split[a][b];[a]showinfo=checksum=0,scale={SW}:{SH}:flags=area,'
             f'format=gray[s];[b]crop={CW}:{CH}:{ox}:{oy}[c]')
    proc = subprocess.run(['ffmpeg', '-hide_banner', '-nostats', '-nostdin', '-y',
                           '-ss', f'{t0:.3f}', '-t', f'{length:.3f}',
                           '-i', str(path), '-filter_complex', graph,
                           '-map', '[s]', '-fps_mode', 'passthrough', '-f', 'rawvideo', small,
                           '-map', '[c]', '-fps_mode', 'passthrough', '-f', 'rawvideo', corner,
                           '-map', '0:a:0?', '-ac', '1', '-ar', '8000', '-f', 's16le', sound],
                          capture_output=True, check=False)
    log = proc.stderr.decode(errors='replace')
    if proc.returncode:
      raise RuntimeError(f'ffmpeg exit code {proc.returncode} ({t0:.0f} s + {length:.0f} s)\n{log[-500:].strip()}')
    frames = np.fromfile(small, np.uint8).reshape(-1, SH, SW)
    crops = np.fromfile(corner, np.uint8).reshape(-1, CW * CH * 3 // 2)
    audio = np.fromfile(sound, np.int16).astype(np.float32) if os.path.exists(sound) else np.zeros(0, np.float32)
  t = t0 + np.array([float(x) for x in re.findall(r'showinfo.*? pts_time: *([\d.]+)', log)])
  n = min(len(t), len(frames), len(crops))
  t, frames, crops = t[:n], frames[:n], crops[:n]
  y = crops[:, :CW * CH].reshape(n, CH, CW)
  uv = crops[:, CW * CH:].reshape(n, 2, CH // 2, CW // 2)
  score = np.concatenate([logo.score(y[i:i + 250]) for i in range(0, n, 250)])
  off = np.abs(logo.chroma(uv) - logo.color[0]).max(1) > logo.color[1]
  f = frames.astype(np.int16)
  diff = np.zeros(n, np.float32)
  diff[1:] = np.abs(f[1:] - f[:-1]).mean((1, 2))
  level = np.full(n, -90.0, np.float32)     # loudness of the 80 ms around each frame
  for i, x in enumerate(t):
    a = audio[int(max(0, x - t0 - .04) * 8000):int((x - t0 + .04) * 8000)]
    if len(a):
      level[i] = 20 * np.log10(max(1.0, float(np.sqrt(np.mean(a * a)))) / 32768)
  return {'t': t, 'frames': frames, 'diff': diff, 'black': (f.mean((1, 2)) < 20) & (f.std((1, 2)) < 3), 'score': score, 'recolored': off & (score > .45),
          'unclear': logo.unclear(y), 'level': level}


def picture_cuts(w: dict) -> np.ndarray:
  """Indices of the first frames after a hard cut."""
  d, n = w['diff'], len(w['diff'])
  cuts = []
  for i in range(1, n):
    near = np.concatenate([d[max(1, i - 6):i], d[i + 1:i + 7]])
    if d[i] > 6 and len(near) and d[i] > 2.5 * np.median(near) + 3 and d[i] == d[max(1, i - 3):i + 4].max():
      cuts.append(i)
  return np.array(cuts, int)


def join_windows(a: dict, b: dict) -> dict:
  return {k: np.concatenate([a[k], b[k]]) for k in a}


def _runs(t: np.ndarray, flags: np.ndarray, gap: float, shortest: float) -> list:
  runs = []
  for i in np.where(flags)[0]:
    if runs and t[i] - t[runs[-1][1]] <= gap + .05:
      runs[-1][1] = i
    else:
      runs.append([i, i])
  return [r for r in runs if t[r[1]] - t[r[0]] >= shortest]


def _quiet(w: dict, i: int) -> bool:
  """Silence or a black picture at a cut: typical for the joins between ads, promos and the film."""
  return bool(w['level'][max(0, i - 8):i + 9].min() < -55 or w['black'][max(0, i - 4):i + 4].any())


def find_start(w: dict, coarse: float) -> tuple:
  """(time of the first ad frame, certain)"""
  t, cuts = w['t'], picture_cuts(w)
  runs = _runs(t, (w['score'] < .45) & ~w['unclear'] | w['recolored'], .4, 1.0)
  begin = None
  for a, b in reversed(runs):
    if t[a] > coarse + 1:
      continue
    if begin is not None and t[begin] - t[b] > 20:
      break
    begin = a
  exact = [c for c in cuts if begin is not None and abs(t[c] - t[begin]) <= .3]
  if exact:
    return float(t[min(exact, key=lambda c: abs(t[c] - t[begin]))]), True
  if begin is None:        # no clear change before the coarse border: rather start too late than cut off the film
    for a, _ in runs:
      if any(abs(t[c] - t[a]) <= .3 for c in cuts):
        return float(t[a]), False
  certain = begin is not None
  first = t[begin] if certain else coarse
  # an ad on a bright background directly before it: the logo cannot be judged there, so this is only a guess
  for a, b in _runs(t, w['unclear'], .4, 1.0):
    if t[a] < first - 1 and t[b] >= first - 1 and any(abs(t[c] - t[a]) <= .2 for c in cuts):
      begin, certain = a, False
  if begin is None:
    return coarse, False
  near = [c for c in cuts if abs(t[c] - t[begin]) <= 1.0]
  if near:
    return float(t[min(near, key=lambda c: abs(t[c] - t[begin]))]), certain
  return float(t[begin]), False


def last_evidence(w: dict, coarse: float) -> float:
  """Last time after the ads at which the logo is missing or recolored (promos with a normal logo are bridged)."""
  t, cuts = w['t'], picture_cuts(w)
  end = coarse
  for a, b in _runs(t, (w['score'] < .45) & ~w['unclear'] | w['recolored'], .4, 1.0):
    if t[b] <= end:
      continue
    gap = t[a] - end
    if gap > BRIDGE:
      break
    if gap > 20 and not any(_quiet(w, c) for c in cuts if t[a] - 1 <= t[c] <= t[b] + 1):
      continue             # a single film scene in which the logo is hard to see
    end = float(t[b])
  return end


def find_end(w: dict, evidence: float) -> tuple:
  """(time of the first film frame, certain). The film often starts some seconds before its logo appears."""
  t, cuts = w['t'], picture_cuts(w)
  other = (w['score'] < .45) & ~w['unclear'] | w['recolored']
  step = float(np.median(np.diff(t)))
  for c in cuts:
    # the normal logo appears within .6 s after a cut, although it may be animated or replaced again afterwards
    if evidence - 14 <= t[c] <= evidence + .3:
      before = other[max(0, c - int(1 / step)):c]
      after = np.where(~other[c:c + int(.6 / step)])[0]
      if len(before) and before.mean() > .8 and len(after) and not other[c + after[0]:c + after[0] + int(.17 / step)].any():
        return float(t[c]), True
  quiet = [c for c in cuts if evidence - 20 <= t[c] <= evidence + .3 and _quiet(w, c)]
  if quiet:                # rather leave a few seconds of a promo than lose a piece of the film
    return float(t[quiet[-1]]), False
  at_end = [c for c in cuts if abs(t[c] - evidence) <= .3]
  if at_end:
    return float(t[at_end[-1]]), False
  before = [c for c in cuts if evidence - 20 <= t[c] < evidence]
  return (float(t[before[-1]]) if before else evidence), False


# ---------------------------------------------------------------- film repeated after the ads

def _signature(frames: np.ndarray) -> np.ndarray:
  """Normalized pictures, their product is the correlation. Without the borders: logo and banners (with shadow) differ."""
  x = frames[:, 14:40, 4:60].astype(np.float32).reshape(len(frames), -1)
  x -= x.mean(1, keepdims=True)
  norm = np.linalg.norm(x, axis=1, keepdims=True)
  return np.where(norm > 2 * np.sqrt(x.shape[1]), x / np.maximum(norm, 1), 0)    # 0: no structure, e.g. black


def find_repeat(before: dict, after: dict, start: float):
  """Searches the film directly before the ads again after them.

  Returns None or (time at which the film was interrupted, start of the repeat, end of the repeat): the film
  continues at the end of the repeat with the picture that follows the interruption.
  """
  p, q = _signature(before['frames']), _signature(after['frames'])
  if len(p) < 125 or len(q) < 125:
    return None
  every = 5                # enough to find the distance (in frames) between both
  i, j = np.where(q[::every] @ p.T > .98)
  if not len(i):
    return None
  votes = np.bincount(j - i * every + len(q))
  best = None
  for shift in np.argsort(votes)[-10:] - len(q):     # still pictures match at several distances: compare all frames
    first, count = max(0, -shift), min(len(q), len(p) - shift) - max(0, -shift)
    if count < 125:
      continue
    same = (q[first:first + count] * p[first + shift:first + shift + count]).sum(1)
    value = np.clip(same - .97, 0, None).sum()
    if best is None or value > best[0]:
      best = (value, int(shift), first, same)
  if best is None:
    return None
  _, shift, first, same = best
  a = after['frames'][first:first + len(same), 14:40, 4:60].astype(np.int16)
  b = before['frames'][first + shift:first + shift + len(same), 14:40, 4:60].astype(np.int16)
  equal = (same > .97) | (np.abs(a - b).mean((1, 2)) < 1.5)
  runs = _runs(after['t'][first:first + len(same)], equal, 2.0, 5.0)
  if not runs:
    return None
  x, y = max(runs, key=lambda r: np.clip(same[r[0]:r[1] + 1] - .97, 0, None).sum())
  structured = same[x:y + 1] > .5
  if equal[x:y + 1].mean() < .9 or structured.sum() < 75 or np.median(same[x:y + 1][structured]) < .99:
    return None
  # a still scene is also similar to itself at other distances: the right one must be clearly better
  qa, pa = first + x, first + shift + x
  n = y - x + 1
  other = np.median((q[qa + 12:qa + n] * p[pa:pa + n - 12]).sum(1))
  if 1 - other < 3 * (1 - np.median(same[x:y + 1][structured])):
    return None
  last_p, last_q = pa + n - 1, qa + n - 1
  # it must be the film, up to the interruption, and not a spot that is shown at both ends of the ads
  if last_p + 1 >= len(p) or last_q + 1 >= len(q) or abs(before['t'][last_p] - start) > 15:
    return None
  if (before['score'][pa:last_p + 1] > .45).mean() < .6 or before['t'][pa] > start - 3:
    return None
  return float(before['t'][last_p + 1]), float(after['t'][qa]), float(after['t'][last_q + 1])


def detect(path: Path, progress=lambda fraction, text: None, cancelled=lambda: False) -> dict:
  samples = coarse_samples(path, lambda f: progress(.5 * f, 'Suche Senderlogo'), cancelled)
  logo = learn_logo(samples)
  if logo is None:
    return {'logo': None, 'blocks': []}
  duration = samples['info'][0]
  coarse = coarse_blocks(samples, logo)
  blocks = []

  def window(a, b):
    if cancelled():
      raise Cancelled()
    return window_data(path, logo, max(0.0, a), min(b, duration) - max(0.0, a))

  for n, (a, b) in enumerate(coarse):
    progress(.5 + .5 * n / len(coarse), f'Suche Kanten von Block {n + 1} von {len(coarse)}')
    before = None
    if a < 60:
      start = (0.0, True)  # the recording starts with ads
    else:
      before = window(a - 70, a + 10)
      start = find_start(before, a)
    progress(.5 + .5 * (n + .4) / len(coarse), f'Suche Kanten von Block {n + 1} von {len(coarse)}')
    w = window(b - 22, b + BRIDGE + 5)
    while True:
      evidence = last_evidence(w, b)
      last = float(w['t'][-1])
      if last - evidence >= BRIDGE or last >= duration - 2 or last - b > 480:
        break
      w = join_windows(w, window(last + .02, last + 60))
    end = (duration, True) if duration - evidence < 15 else find_end(w, evidence)
    repeat = find_repeat(before, w, start[0]) if before else None
    if repeat:             # it may start before the analysed windows (read again as a whole: no frame may be missing)
      first, earlier = float(before['t'][0]), float(w['t'][0])
      if repeat[1] - (repeat[2] - repeat[0]) < first + 1 and first > 1:
        before = window(first - 50, a + 10)
      if repeat[1] < earlier + 30:
        w = window(earlier - 50, float(w['t'][-1]))
      repeat = find_repeat(before, w, start[0]) or repeat
    if repeat:
      start, end = (repeat[0], True), (repeat[2], True)
    if blocks and start[0] <= blocks[-1]['end'] + 1:
      blocks[-1].update(end=end[0], endSure=end[1])
      blocks[-1].pop('repeat', None)
    else:
      blocks.append({'start': start[0], 'end': end[0], 'startSure': start[1], 'endSure': end[1]})
      if repeat:           # the ads end here, the rest up to 'end' is the film shown again
        blocks[-1]['repeat'] = repeat[1]
  return {'logo': {'corner': logo.corner, 'box': [int(v) for v in logo.box]}, 'blocks': blocks}
