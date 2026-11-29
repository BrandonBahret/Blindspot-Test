#!/usr/bin/env python3
"""
Visual Field Mapper
===================
A fullscreen app that maps the good and weak areas of your vision.

Just run it (double-click, or `python visual_field_mapper.py`). Everything
else happens on screen. Missing libraries (pygame, numpy) are installed
automatically the first time.

Everything is saved in a  VisualFieldResults  folder right next to this script.
Each time you launch the app it gets its own session folder inside it, holding
the heat maps, the blind-spot dots, black/white mask images (for image editors)
and the raw data for each eye you test. Settings live in the same folder.

Afterwards, the "Vision demo" puts your learned map to work: moving objects that
vanish in your weak areas, and everyday scenes shown the way your eye is predicted
to see them (staring at the centre, or following your mouse).

NOT A MEDICAL DEVICE. If you notice unexpected gaps in your vision, see an
optometrist or ophthalmologist.
"""
import itertools
import json
import math
import os
import random
import subprocess
import sys
from collections import deque
from datetime import datetime


def _ensure(pkg):
    try:
        __import__(pkg)
    except ImportError:
        print(f"First run: installing {pkg} ...")
        try:
            subprocess.check_call([sys.executable, "-m", "pip", "install", pkg])
        except Exception:
            print(f"\nCouldn't install {pkg} automatically.\nPlease run:  pip install {pkg}")
            input("Press Enter to close...")
            sys.exit(1)


for _p in ("numpy", "pygame"):
    _ensure(_p)

import numpy as np  # noqa: E402
import pygame  # noqa: E402

# ----------------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------------
PRESETS = [("Quick", 60, "about 4 min"), ("Standard", 120, "about 8 min"), ("Thorough", 200, "about 12 min")]
BREAK_EVERY = 30
DOT_COLORS = [("White", (255, 255, 255)), ("Yellow", (255, 230, 60)), ("Red", (255, 60, 60)),
              ("Green", (70, 255, 90)), ("Blue", (70, 120, 255)), ("Cyan", (60, 230, 240))]
DEFAULT_SCALE, DEFAULT_FLASH_MS = 100, 200
MIN_DOTS, MAX_DOTS_LIMIT, DEFAULT_MAX_DOTS = 2, 8, 6   # dots per flash is picked evenly from 2..max
MAX_FOLLOWUPS = 2          # after a wrong (too low) answer, at most this many follow-up flashes in a row
PRACTICE_TRIALS = 3
NATURAL_BLIND_SPOT = (15.5, 1.5)   # degrees: temporal side, slightly below fixation
WEAK_P = 0.55              # a spot counts as "weak" when its estimated chance of being seen is below this
MIN_BLOB_CELLS = 20        # ignore weak specks smaller than this many cells of the 128-wide map
REFINE_STAGES = [(1.00, 20), (0.70, 20), (0.50, 20)]   # (dot size vs. normal, trials): coarse -> fine passes
REFINE_TOTAL = sum(n for _, n in REFINE_STAGES)
REFINE_MAX_DOTS = 4        # refinement flashes use fewer dots so the counts stay easy

# --- statistics / smoothing: these knobs control how cautious the map is about any single answer ---------------
MODEL_WIDE_MULT = 2.0      # the wide, gentle estimate uses a kernel this many times wider than the local one
MODEL_PRIOR_NARROW = 1.25  # local estimate = nearby answers + this many "pseudo-answers" taken from the wide estimate
MODEL_PRIOR_WIDE = 1.5     # wide estimate = nearby answers + this many pseudo-answers at the eye's usual level
MODEL_LAPSE = 0.10         # chance that an answer is simply off (blink, miscount)
MIN_EVIDENCE = 1.5         # how much nearby evidence a spot needs before it may be called weak
WEAK_REL = 0.20            # ...and it must also be this far below the eye's own usual level at that distance
REFINE_PRIOR = 1.0         # a refinement answer is blended with the coarse map as if the coarse map were worth this many answers


def _pick_out_dir():
    """VisualFieldResults next to the script (or the .exe); falls back to the home folder if that isn't writable."""
    here = sys.executable if getattr(sys, "frozen", False) else __file__
    base = os.path.dirname(os.path.abspath(here))
    for root in (base, os.path.expanduser("~")):
        d = os.path.join(root, "VisualFieldResults")
        try:
            os.makedirs(d, exist_ok=True)
            probe = os.path.join(d, ".write_test")
            open(probe, "w").close()
            os.remove(probe)
            return d
        except OSError:
            continue
    return os.path.join(base, "VisualFieldResults")


OUT_DIR = _pick_out_dir()
LEGACY_DIR = os.path.join(os.path.expanduser("~"), "VisualFieldResults")   # where older versions saved settings

BG = (0, 0, 0)
WHITE = (255, 255, 255)
DIM = (150, 155, 165)
ACCENT = (255, 214, 110)

# ----------------------------------------------------------------------------
# Monitor size detection (reads the size your monitor reports to the OS)
# ----------------------------------------------------------------------------
def _parse_edid(b):
    """EDID block -> (width_cm, height_cm) or None."""
    b = bytes(b)
    if len(b) < 128 or b[:8] != bytes([0, 255, 255, 255, 255, 255, 255, 0]):
        return None
    if b[54] | b[55]:                                   # detailed timing: mm precision
        w = b[66] | ((b[68] & 0xF0) << 4)
        h = b[67] | ((b[68] & 0x0F) << 8)
        if w and h:
            return w / 10.0, h / 10.0
    if b[21] and b[22]:                                 # fallback: whole cm
        return float(b[21]), float(b[22])
    return None


def _run(cmd, timeout=5):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout


def _candidate_sizes():
    """All physical monitor sizes (w_cm, h_cm) we can find on this system."""
    out = []
    try:
        if sys.platform == "win32":
            import ctypes
            hdc = ctypes.windll.user32.GetDC(0)
            try:
                w = ctypes.windll.gdi32.GetDeviceCaps(hdc, 4)    # HORZSIZE (mm)
                h = ctypes.windll.gdi32.GetDeviceCaps(hdc, 6)    # VERTSIZE (mm)
            finally:
                ctypes.windll.user32.ReleaseDC(0, hdc)
            if w and h:
                out.append((w / 10.0, h / 10.0))
            txt = _run(["powershell", "-NoProfile", "-Command",
                        "Get-CimInstance -Namespace root/wmi -ClassName WmiMonitorBasicDisplayParams | "
                        "ForEach-Object { \"$($_.MaxHorizontalImageSize),$($_.MaxVerticalImageSize)\" }"], 8)
            for line in txt.split():
                a, _, b = line.partition(",")
                if a.isdigit() and b.isdigit() and int(a) and int(b):
                    out.append((float(a), float(b)))
        elif sys.platform == "darwin":
            import re
            for m in re.finditer(r'"IODisplayEDID"\s*=\s*<([0-9a-fA-F]+)>', _run(["ioreg", "-lw0", "-r", "-c", "IODisplayConnect"])):
                r = _parse_edid(bytes.fromhex(m.group(1)))
                if r:
                    out.append(r)
        else:
            import glob
            import re
            for f in glob.glob("/sys/class/drm/*/edid"):
                try:
                    with open(f, "rb") as fh:
                        r = _parse_edid(fh.read())
                    if r:
                        out.append(r)
                except Exception:
                    pass
            for m in re.finditer(r"(\d+)mm x (\d+)mm", _run(["xrandr"])):
                if int(m.group(1)) and int(m.group(2)):
                    out.append((int(m.group(1)) / 10.0, int(m.group(2)) / 10.0))
    except Exception:
        pass
    return out


def detect_screen_size_cm(pixel_aspect):
    """Best-matching physical size (w_cm, h_cm) for the screen we're on, or None."""
    best = None
    for w, h in _candidate_sizes():
        diag_in = math.hypot(w, h) / 2.54
        err = abs(w / h - pixel_aspect) / pixel_aspect
        if 10 <= diag_in <= 70 and err < 0.06 and (best is None or err < best[0]):
            best = (err, (w, h))
    return best[1] if best else None


# ----------------------------------------------------------------------------
# Statistical model
# ----------------------------------------------------------------------------
SUBSETS = {}
for _n in range(1, 9):
    _m = np.array(list(itertools.product([False, True], repeat=_n)), dtype=bool)
    SUBSETS[_n] = (_m, _m.sum(1))


def _sigmoid(z):
    return 1.0 / (1.0 + np.exp(-z))


def visibility(p, base):
    """0..1 'how much of this spot do you see, compared with your usual vision at that distance from the cross'."""
    q = np.asarray(p, float) / np.maximum(np.asarray(base, float), 0.3)
    v = np.clip((q - 0.35) / 0.5, 0.0, 1.0)
    return v * v * (3 - 2 * v)


class VisionModel:
    """Estimates P(dot clearly seen) across the screen from 'how many CLEAR dots?' answers.

    Built so that no single answer can paint a spot on the map by itself:

    1. Which dots were the clear ones is worked out by EM (every subset that could explain the
       count is weighed), but each dot's chance is predicted from its neighbours in OTHER
       trials only (leave-one-out) - an answer can never vouch for itself.
    2. The map is hierarchical: a wide, gentle estimate (shrunk toward how well this eye usually
       does at that distance from the cross) and, on top of it, a narrower local estimate that is
       shrunk toward the wide one. One miss nudges the map; several nearby misses move it a lot.
    3. 'Usual' is not a fixed number: it is learned from your answers as a smooth fall-off with
       distance from the cross, so normal peripheral weakness isn't mistaken for a blind spot.
    """

    def __init__(self, sigma, ecc_fn=None, wide_mult=MODEL_WIDE_MULT, a_narrow=MODEL_PRIOR_NARROW,
                 a_wide=MODEL_PRIOR_WIDE, lapse=MODEL_LAPSE, prior_mean=0.85):
        self.sigma, self.sigma_w = sigma, sigma * wide_mult
        self.ecc_fn, self.prior_mean = ecc_fn, prior_mean
        self.a_n, self.a_w, self.lapse = a_narrow, a_wide, lapse
        self.beta = np.array([math.log(prior_mean / (1 - prior_mean)), 0.0])   # logistic fall-off with eccentricity
        self.trials = []
        self.pts = np.zeros((0, 2))
        self.r = np.zeros(0)

    def add_trial(self, positions, answer):
        self.trials.append((np.asarray(positions, float), int(answer)))

    # -- the eye's usual level
    def _base_from_ecc(self, ecc):
        return np.clip(_sigmoid(self.beta[0] + self.beta[1] * np.asarray(ecc, float) / 30.0), 0.4, 0.97)

    def base(self, q):
        q = np.asarray(q, float).reshape(-1, 2)
        if self.ecc_fn is None:
            return np.full(len(q), self.prior_mean)
        return self._base_from_ecc(self.ecc_fn(q))

    def _fit_radial(self, ecc, r, wts):
        """Logistic fall-off with distance from the cross, fitted mostly to the healthy majority of the field.

        The test deliberately concentrates dots in and around weak areas, so a plain fit would mistake those
        misses for 'your usual vision is poor'. `wts` down-weights dots whose neighbourhood is far below usual."""
        x = np.stack([np.ones_like(ecc), ecc / 30.0], 1)
        prior = np.array([math.log(self.prior_mean / (1 - self.prior_mean)), 0.0])
        lam = np.array([0.5, 3.0])
        b = self.beta.copy()
        for _ in range(3):
            p = _sigmoid(x @ b)
            g = x.T @ (wts * (r - p)) - lam * (b - prior)
            Hm = (x * (wts * p * (1 - p))[:, None]).T @ x + np.diag(lam)
            b = b + np.linalg.solve(Hm, g)
        b[1] = min(b[1], 0.0)                      # vision never gets better farther from the cross
        self.beta = b

    @staticmethod
    def _kern(a, b, sig):
        dx = a[:, 0:1] - b[None, :, 0]
        dy = a[:, 1:2] - b[None, :, 1]
        return np.exp(-(dx * dx + dy * dy) / (2 * sig * sig))

    def fit(self, iters=15):
        if not self.trials:
            self.pts, self.r = np.zeros((0, 2)), np.zeros(0)
            return
        pts = np.vstack([t[0] for t in self.trials])
        slices, s = [], 0
        for pos, ans in self.trials:
            slices.append((s, s + len(pos), ans))
            s += len(pos)
        Kn, Kw = self._kern(pts, pts, self.sigma), self._kern(pts, pts, self.sigma_w)
        for a, b, _ in slices:                      # leave-one-out: ignore the dot itself and its trial-mates
            Kn[a:b, a:b] = 0.0
            Kw[a:b, a:b] = 0.0
        sn, sw = Kn.sum(1), Kw.sum(1)
        ecc = self.ecc_fn(pts) if self.ecc_fn else None
        base = self.base(pts)
        r = base.copy()
        for _ in range(iters):
            pw = (Kw @ r + self.a_w * base) / (sw + self.a_w)
            p = np.clip((Kn @ r + self.a_n * pw) / (sn + self.a_n), 0.03, 0.97)
            new = np.empty_like(r)
            for a, b, ans in slices:
                n = b - a
                mask, sizes = SUBSETS[n]
                pi = p[a:b]
                lik = np.where(sizes == ans, 1 - self.lapse, self.lapse / (n + 1))
                w = np.prod(np.where(mask, pi, 1 - pi), axis=1) * lik
                new[a:b] = (w[:, None] * mask).sum(0) / w.sum()
            r = np.clip(new, 0.02, 0.98)
            if ecc is not None:
                self._fit_radial(ecc, r, np.clip((p / base - 0.6) / 0.25, 0.0, 1.0))
                base = self._base_from_ecc(ecc)
        self.pts, self.r = pts, r

    def query(self, q):
        """(probability a dot there is clearly seen, how much evidence backs it) for each point in q."""
        q = np.asarray(q, float).reshape(-1, 2)
        n = len(q)
        bq = self.base(q)
        if len(self.pts) == 0:
            return bq.copy(), np.zeros(n)
        P, Wt = np.empty(n), np.empty(n)
        for i in range(0, n, 1024):
            c = q[i:i + 1024]
            Kn, Kw = self._kern(c, self.pts, self.sigma), self._kern(c, self.pts, self.sigma_w)
            sn, sw = Kn.sum(1), Kw.sum(1)
            pw = (Kw @ self.r + self.a_w * bq[i:i + 1024]) / (sw + self.a_w)
            P[i:i + 1024] = (Kn @ self.r + self.a_n * pw) / (sn + self.a_n)
            Wt[i:i + 1024] = sn + 0.3 * sw
        return P, Wt


def colorize(p, wt, conf_scale=1.5):
    t = np.clip((p - 0.35) / 0.55, 0, 1)
    red = np.where(t < 0.5, 255.0, 255.0 * (2 - 2 * t))
    green = np.where(t < 0.5, 510.0 * t, 255.0)
    rgb = np.stack([red, green, np.zeros_like(t)], -1)
    conf = (1 - np.exp(-wt / conf_scale))[..., None]
    grey = np.array([55.0, 55.0, 60.0])
    return (rgb * conf + grey * (1 - conf)).astype(np.uint8)


# ----------------------------------------------------------------------------
# Refinement: overlapping dots of shrinking size build up the exact shape
# ----------------------------------------------------------------------------
def box_blur(a, k, mode="edge"):
    """Mean over a k x k window (k is forced odd). mode='constant' pads with zeros: use '> 0' to dilate."""
    k = max(1, int(k)) | 1
    r = k // 2
    h, w = a.shape
    p = np.pad(np.asarray(a, float), r, mode=mode)
    c = np.pad(p.cumsum(0).cumsum(1), ((1, 0), (1, 0)))
    t = c[k:k + h, k:k + w] - c[:h, k:k + w] - c[k:k + h, :w] + c[:h, :w]
    return t / (k * k)


def resize_bilinear(a, h, w):
    """Smoothly resample a 2-D array to (h, w)."""
    a = np.asarray(a, float)
    gh, gw = a.shape
    ys = np.clip((np.arange(h) + 0.5) * gh / h - 0.5, 0, gh - 1)
    xs = np.clip((np.arange(w) + 0.5) * gw / w - 0.5, 0, gw - 1)
    y0 = np.floor(ys).astype(int)
    y1 = np.minimum(y0 + 1, gh - 1)
    fy = (ys - y0)[:, None]
    x0 = np.floor(xs).astype(int)
    x1 = np.minimum(x0 + 1, gw - 1)
    fx = (xs - x0)[None, :]
    top = a[y0][:, x0] * (1 - fx) + a[y0][:, x1] * fx
    bot = a[y1][:, x0] * (1 - fx) + a[y1][:, x1] * fx
    return top * (1 - fy) + bot * fy


def wrap_text(font, text, width):
    """Split text into lines that fit `width` pixels in `font`."""
    lines, cur = [], ""
    for word in text.split():
        trial = (cur + " " + word).strip()
        if cur and font.size(trial)[0] > width:
            lines.append(cur)
            cur = word
        else:
            cur = trial
    return lines + ([cur] if cur else [])


def find_blobs(mask, min_cells):
    """Connected True regions of `mask` with at least `min_cells` cells, biggest first."""
    gh, gw = mask.shape
    seen = np.zeros(mask.shape, bool)
    blobs = []
    for i, j in np.argwhere(mask):
        i, j = int(i), int(j)
        if seen[i, j]:
            continue
        cells, q = [], deque([(i, j)])
        seen[i, j] = True
        while q:
            a, b = q.popleft()
            cells.append((a, b))
            for da, db in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                na, nb = a + da, b + db
                if 0 <= na < gh and 0 <= nb < gw and mask[na, nb] and not seen[na, nb]:
                    seen[na, nb] = True
                    q.append((na, nb))
        if len(cells) >= min_cells:
            blobs.append(cells)
    blobs.sort(key=len, reverse=True)
    return blobs


class RefineModel:
    """Fine-grid estimate of how visible every spot is, s(x, y) in 0..1.

    A flashed dot covers an area, so the chance of seeing it is the *average*
    visibility under the dot. Big dots only tell us about that average; but
    dots that overlap earlier ones at slightly shifted positions - and get
    smaller each pass - disagree in exactly the right way to pin the edge
    down, a bit like stacking translucent layers to draw a precise outline.
    The map starts from the coarse result, so only the places we actually
    re-test change.
    """

    def __init__(self, W, H, cell, s0, w0, lapse=MODEL_LAPSE, smooth=0.4, a0=REFINE_PRIOR):
        self.W, self.H, self.cell = W, H, cell
        self.lapse, self.smooth, self.a0 = lapse, smooth, a0
        self.fh, self.fw = s0.shape
        self.s = np.array(np.clip(np.asarray(s0, float), 0.02, 0.98), order="C")   # C order: reshape(-1) below must be a view
        self.s0 = self.s.copy()                              # the coarse map: every refinement answer is blended with it
        self.w0 = np.asarray(w0, float)                      # confidence carried over from the coarse map
        self.cover = np.zeros(self.s.shape)                  # how often each cell has been under a refine dot
        self.stage_cover = np.zeros(self.s.shape)            # same, but only for the current pass
        self.trials = []                                     # (list of cell-index arrays, reported count)

    def cells(self, x, y, rad):
        """Flat indices of the grid cells under a dot at (x, y) with radius rad (px)."""
        c = self.cell
        j0, j1 = max(0, int((x - rad) // c)), min(self.fw - 1, int((x + rad) // c))
        i0, i1 = max(0, int((y - rad) // c)), min(self.fh - 1, int((y + rad) // c))
        jj, ii = np.arange(j0, j1 + 1), np.arange(i0, i1 + 1)
        d2 = ((ii + 0.5) * c - y)[:, None] ** 2 + ((jj + 0.5) * c - x)[None, :] ** 2
        a, b = np.nonzero(d2 <= rad * rad)
        if len(a) == 0:                                      # tiny dot between cell centres
            i, j = min(self.fh - 1, max(0, int(y // c))), min(self.fw - 1, max(0, int(x // c)))
            return np.array([i * self.fw + j])
        return ii[a] * self.fw + jj[b]

    def add_trial(self, dots, rad, answer):
        idx = [self.cells(x, y, rad) for x, y in dots]
        self.trials.append((idx, int(answer)))
        for ix in idx:
            self.cover.reshape(-1)[ix] += 1
            self.stage_cover.reshape(-1)[ix] += 1

    def new_pass(self):
        self.stage_cover[:] = 0

    def fit(self, iters=3, sweeps=2, lam=0.4):
        if not self.trials:
            return
        s = self.s.reshape(-1)                               # a view: edits go straight into self.s
        s0, cov = self.s0.reshape(-1), self.cover.reshape(-1)
        for _ in range(iters):
            targets = []                                     # E-step: which dots were probably seen?
            for idx, ans in self.trials:
                n = len(idx)
                p = np.clip([s[ix].mean() for ix in idx], 0.02, 0.98)
                mask, sizes = SUBSETS[n]
                lik = np.where(sizes == ans, 1 - self.lapse, self.lapse / (n + 1))
                w = np.prod(np.where(mask, p, 1 - p), axis=1) * lik
                targets.append((w[:, None] * mask).sum(0) / w.sum())
            order = list(range(len(self.trials)))
            for _ in range(sweeps):                          # M-step: nudge the map toward each dot's target
                random.shuffle(order)
                for t in order:
                    for ix, tgt in zip(self.trials[t][0], targets[t]):
                        n_eff = float(cov[ix].mean())        # how much data has touched this area (a first look counts little)
                        tgt = (n_eff * tgt + self.a0 * float(s0[ix].mean())) / (n_eff + self.a0)
                        s[ix] += lam * (tgt - s[ix].mean())
                np.clip(s, 0.0, 1.0, out=s)
            self.s[:] = (1 - self.smooth) * self.s + self.smooth * box_blur(self.s, 3)


# ----------------------------------------------------------------------------
# Application
# ----------------------------------------------------------------------------
class App:
    def __init__(self, windowed=False):
        if sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass
        pygame.init()
        info = pygame.display.Info()
        if windowed:
            size, flags = (1280, 720), 0
        else:
            size, flags = (info.current_w, info.current_h), pygame.FULLSCREEN
        try:
            self.screen = pygame.display.set_mode(size, flags | pygame.SCALED, vsync=1)
        except pygame.error:
            self.screen = pygame.display.set_mode(size, flags)
        pygame.display.set_caption("Visual Field Mapper")

        self.W, self.H = self.screen.get_size()
        self.u = self.H / 1080.0
        self.fx, self.fy = self.W / 2, self.H / 2
        mk = lambda f: pygame.font.Font(None, int(self.H * f))
        self.f_title, self.f_head, self.f_body, self.f_small = mk(0.085), mk(0.052), mk(0.036), mk(0.027)
        self.f_huge = mk(0.30)

        # user settings (remembered between runs)
        self.eye, self.preset, self.diag, self.dist = "RIGHT", 1, 24, 60
        self.diag_manual, self.diag_source = False, "default"
        self.dot_scale, self.flash_ms, self.color_idx = DEFAULT_SCALE, DEFAULT_FLASH_MS, 0
        self.max_dots = DEFAULT_MAX_DOTS
        self.run_name = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")   # this launch's folder inside OUT_DIR
        self.tag_counts = {}
        self.load_settings()
        if self.diag_manual:
            self.diag_source = "manual"
        else:
            det = detect_screen_size_cm(self.W / self.H)
            if det:
                self.diag = round(math.hypot(*det) / 2.54 * 2) / 2
                self.diag_source = "detected"
        self.apply_setup()

        self.state = "welcome"
        self.buttons = []
        self.mouse_shown = None
        self.t_state = 0
        self.fix_dur = 1000
        self.cur_dots = []
        self.practice = False
        self.practice_done = 0
        self.flash_radius = self.dot_radius
        self.feedback = None
        self.selected = 3          # number chosen with the mouse wheel
        self.wheel_acc = 0.0
        self.preview_dots, self.preview_key = [], None
        self.demo, self.demo_return, self.saved_fields = None, "result", []
        self.demo_kind, self.demo_sim, self.demo_style, self.demo_tint = "motion", False, 0, False
        self.demo_pattern, self.demo_speed, self.demo_t, self.demo_last = 0, 1.0, 0.0, 0
        self.scene_idx, self.drift, self.demo_cache, self.panel_top = 0, None, None, self.H
        self.gaze, self.demo_blobs, self.scene_cache = (self.fx, self.fy), [], {}
        self.reset_session()

    # ------------------------------------------------------------ persistence
    def load_settings(self):
        try:
            d = None
            for folder in (OUT_DIR, LEGACY_DIR):
                try:
                    with open(os.path.join(folder, "settings.json")) as f:
                        d = json.load(f)
                    break
                except Exception:
                    continue
            if d is None:
                return
            self.preset = int(d.get("preset", self.preset)) % len(PRESETS)
            self.diag = float(d.get("diag", self.diag))
            self.dist = float(d.get("dist", self.dist))
            self.diag_manual = bool(d.get("diag_manual", False))
            self.dot_scale = int(d.get("dot_scale", self.dot_scale))
            self.flash_ms = int(d.get("flash_ms", self.flash_ms))
            self.color_idx = int(d.get("color_idx", self.color_idx)) % len(DOT_COLORS)
            self.max_dots = min(MAX_DOTS_LIMIT, max(MIN_DOTS, int(d.get("max_dots", self.max_dots))))
        except Exception:
            pass

    def save_settings(self):
        try:
            os.makedirs(OUT_DIR, exist_ok=True)
            with open(os.path.join(OUT_DIR, "settings.json"), "w") as f:
                json.dump({"preset": self.preset, "diag": self.diag, "dist": self.dist,
                           "diag_manual": self.diag_manual, "dot_scale": self.dot_scale,
                           "flash_ms": self.flash_ms, "color_idx": self.color_idx,
                           "max_dots": self.max_dots}, f)
        except Exception:
            pass

    # ---------------------------------------------------------------- geometry
    def apply_setup(self):
        width_cm = self.diag * self.W / math.hypot(self.W, self.H) * 2.54
        self.px_per_cm = self.W / width_cm
        self.dot_radius = max(3, int(self.deg2px(0.4 * self.dot_scale / 100.0)))   # 0.8 degrees at 100%
        self.sigma = self.deg2px(1.5)
        self.min_sep = self.deg2px(3.0)
        self.excl = self.deg2px(1.5)
        self.margin = self.dot_radius * 2 + 20

    def deg2px(self, d):
        return math.tan(math.radians(d)) * self.dist * self.px_per_cm

    def to_deg(self, x, y):
        return (math.degrees(math.atan((x - self.fx) / self.px_per_cm / self.dist)),
                math.degrees(math.atan((y - self.fy) / self.px_per_cm / self.dist)))

    def ecc_deg(self, pts):
        """Distance from the cross, in degrees, for an (n, 2) array of screen points."""
        pts = np.asarray(pts, float).reshape(-1, 2)
        d = np.hypot(pts[:, 0] - self.fx, pts[:, 1] - self.fy) / self.px_per_cm
        return np.degrees(np.arctan(d / self.dist))

    # ------------------------------------------------------------- UI helpers
    def text(self, s, font, y, color=WHITE, x=None, surf=None, left=False):
        surf = surf or self.screen
        img = font.render(s, True, color)
        pos = (self.W // 2 if x is None else x, y)
        surf.blit(img, img.get_rect(midleft=pos) if left else img.get_rect(center=pos))

    def button(self, rect, label, action, toggled=False, primary=False, font=None):
        rect = pygame.Rect(rect)
        hover = rect.collidepoint(pygame.mouse.get_pos())
        if toggled:
            col = (60, 130, 225) if not hover else (80, 150, 240)
        elif primary:
            col = (40, 150, 95) if not hover else (55, 175, 112)
        else:
            col = (44, 48, 60) if not hover else (66, 72, 90)
        pygame.draw.rect(self.screen, col, rect, border_radius=int(14 * self.u))
        pygame.draw.rect(self.screen, (95, 100, 115), rect, 1, border_radius=int(14 * self.u))
        self.text(label, font or self.f_body, rect.centery, WHITE, rect.centerx)
        self.buttons.append((rect, action))

    def button_row(self, y, items, w=None, h=None, gap=None):
        """items: list of (label, action, dict(toggled/primary)). Centered row."""
        u = self.u
        w = w or int(300 * u)
        h = h or int(78 * u)
        gap = gap or int(28 * u)
        total = len(items) * w + (len(items) - 1) * gap
        x = (self.W - total) // 2
        for label, action, kw in items:
            self.button((x, y - h // 2, w, h), label, action, **kw)
            x += w + gap

    def stepper(self, y, value_text, dec, inc):
        u = self.u
        bw = int(76 * u)
        cx = self.W // 2
        self.button((cx - int(250 * u) - bw // 2, y - bw // 2, bw, bw), "-", dec, font=self.f_head)
        self.button((cx + int(250 * u) - bw // 2, y - bw // 2, bw, bw), "+", inc, font=self.f_head)
        self.text(value_text, self.f_head, y, WHITE, cx)

    def draw_fixation(self, surf, color=WHITE, halo=False, at=None):
        s = int(14 * max(self.u, 0.6))
        x, y = (int(self.fx), int(self.fy)) if at is None else (int(at[0]), int(at[1]))
        if halo:                                           # dark outline so the cross stays visible on bright scenes
            pygame.draw.line(surf, (0, 0, 0), (x - s - 2, y), (x + s + 2, y), 6)
            pygame.draw.line(surf, (0, 0, 0), (x, y - s - 2), (x, y + s + 2), 6)
            pygame.draw.circle(surf, (0, 0, 0), (x, y), 5)
        pygame.draw.line(surf, color, (x - s, y), (x + s, y), 2)
        pygame.draw.line(surf, color, (x, y - s), (x, y + s), 2)
        pygame.draw.circle(surf, color, (x, y), 3)

    def progress_bar(self, y, frac, w=0.4):
        bw = int(self.W * w)
        bx = (self.W - bw) // 2
        pygame.draw.rect(self.screen, (60, 62, 70), (bx, y, bw, 10), border_radius=5)
        pygame.draw.rect(self.screen, (110, 200, 130), (bx, y, int(bw * frac), 10), border_radius=5)

    def go(self, state):
        self.state = state
        self.t_state = pygame.time.get_ticks()

    # ----------------------------------------------------------- session flow
    def reset_session(self):
        self.model = VisionModel(self.sigma, self.ecc_deg)
        self.log, self.done = [], 0
        self.target = PRESETS[self.preset][1]
        self.session_id = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.heat_surf, self.summary, self.saved_path = None, [], ""
        self.show_points, self.show_panel = False, True
        self.pending_followup, self.trial_kind, self.followup_streak = None, "normal", 0
        self.blind_dots, self.ref_dots, self.blind_note, self.show_ref = [], [], "", False
        self.test_tag = None                              # file-name prefix, picked on first save
        self.heat_coarse, self.blob_mask, self.summary_coarse = None, None, []
        self.grid_base = self.grid_thr = self.fine_base = self.fine_thr = None
        self.refining, self.refined, self.refiner = False, False, None
        self.fine_p = self.fine_w = self.mask_fine = None
        self.blobs_fine, self.log_refine = [], []
        self.refine_stage = self.refine_in_stage = self.refine_done = 0
        self.refine_target, self.refine_ok = REFINE_TOTAL, False
        self.refine_cells = np.zeros((0, 2), int)

    def confirm_setup(self):
        self.save_settings()
        self.apply_setup()
        self.go("howto")

    def start_practice(self):
        self.practice, self.practice_done = True, 0
        self.model = VisionModel(self.sigma, self.ecc_deg)   # empty -> random dot placement
        self.pending_followup, self.trial_kind, self.followup_streak = None, "normal", 0
        self.start_trial(first=True)

    def begin_test(self):
        self.practice = False
        self.reset_session()
        self.start_trial(first=True)

    def choose_dots(self, n, chosen=None):
        chosen = list(chosen or [])
        for _ in range(n - len(chosen)):
            cands, tries = [], 0
            while len(cands) < 30 and tries < 500:
                tries += 1
                x = random.uniform(self.margin, self.W - self.margin)
                y = random.uniform(self.margin, self.H - self.margin)
                if math.hypot(x - self.fx, y - self.fy) < self.excl:
                    continue
                if any(math.hypot(x - cx, y - cy) < self.min_sep for cx, cy in chosen):
                    continue
                cands.append((x, y))
            if not cands:
                break
            p, wt = self.model.query(cands)
            # test under-sampled and ambiguous places first
            score = np.exp(-wt / 2.0) + 0.8 * 4 * p * (1 - p) + np.random.uniform(0, 0.1, len(cands))
            chosen.append(cands[int(np.argmax(score))])
        return chosen

    def start_trial(self, first=False):
        follow = None if (self.practice or self.refining) else self.pending_followup
        self.pending_followup = None
        self.flash_radius = self.dot_radius
        if follow:
            self.cur_dots, self.trial_kind = follow, "followup"
        elif self.refining:
            self.cur_dots, self.flash_radius = self.plan_refine_trial()
            self.trial_kind = "refine"
        else:
            # number of dots is drawn evenly from 2..max (practice included, so it matches the real test)
            self.cur_dots = self.choose_dots(random.randint(MIN_DOTS, self.max_dots))
            self.trial_kind = "normal"
        self.fix_dur = 1500 if first else random.randint(700, 1300)
        self.wheel_acc = 0.0
        self.selected = min(self.selected, self.answer_cap)
        self.go("fixate")

    def plan_followup(self, value):
        """After an answer lower than the number shown, re-flash the dots we now
        suspect were missed (least likely seen first), at the same spots. The new
        count tells us which half of the previous dots the miss came from."""
        n = len(self.cur_dots)
        r = np.asarray(self.model.r[-n:], float) + np.random.uniform(0, 1e-3, n)
        keep = np.argsort(r)[:max(1, math.ceil(n / 2))]
        return [self.cur_dots[i] for i in sorted(keep)]

    def answer(self, value, discard=False):
        if not discard:
            self.selected = value
        if self.practice:
            if discard:
                return self.start_trial()
            self.feedback = (value, len(self.cur_dots))
            return self.go("feedback")
        if self.refining:
            return self.answer_refine(value, discard)
        self.log.append({
            "positions_px": [[round(x, 1), round(y, 1)] for x, y in self.cur_dots],
            "positions_deg": [[round(v, 2) for v in self.to_deg(x, y)] for x, y in self.cur_dots],
            "shown": len(self.cur_dots),
            "answer": None if discard else value,
            "discarded": discard,
            "kind": self.trial_kind,
        })
        if not discard:
            self.model.add_trial(self.cur_dots, value)
            self.model.fit(iters=12)
            self.done += 1
            self.followup_streak = self.followup_streak + 1 if self.trial_kind == "followup" else 0
            if value < len(self.cur_dots) and self.followup_streak < MAX_FOLLOWUPS:
                self.pending_followup = self.plan_followup(value)
        if self.done >= self.target:
            self.finish()
        elif not discard and self.done % BREAK_EVERY == 0:
            self.go("rest")
        else:
            self.start_trial()

    def resume(self):
        self.start_trial(first=True)

    # --------------------------------------------------------------- results
    def finish(self):
        self.model.fit(iters=40)
        self.build_heat()
        self.analyze()
        self.save()
        self.go("result")

    def field_surface(self, p, w):
        """Colour map of a probability field, resampled smoothly (bilinear) so single cells never show as blocks."""
        h2, w2 = max(2, self.H // 2), max(2, self.W // 2)
        rgb = colorize(resize_bilinear(p, h2, w2), resize_bilinear(w, h2, w2))
        small = pygame.surfarray.make_surface(rgb.swapaxes(0, 1))
        return pygame.transform.smoothscale(small, (self.W, self.H))

    def build_heat(self):
        gw = 128
        gh = max(2, round(gw * self.H / self.W))
        xs = (np.arange(gw) + 0.5) * self.W / gw
        ys = (np.arange(gh) + 0.5) * self.H / gh
        gx, gy = np.meshgrid(xs, ys)
        q = np.stack([gx.ravel(), gy.ravel()], 1)
        p, wt = self.model.query(q)
        self.gw, self.gh = gw, gh
        self.grid_p, self.grid_w = p.reshape(gh, gw), wt.reshape(gh, gw)
        self.grid_base = self.model.base(q).reshape(gh, gw)
        self.grid_thr = np.minimum(WEAK_P, self.grid_base - WEAK_REL)      # "weak" = clearly below this eye's own usual level
        self.heat_surf = self.field_surface(self.grid_p, self.grid_w)
        self.heat_coarse = self.heat_surf
        self.make_blind_dots()

    def analyze(self):
        gw, gh = self.gw, self.gh
        weak = (self.grid_p < self.grid_thr) & (self.grid_w > MIN_EVIDENCE)
        coverage = float((self.grid_w > MIN_EVIDENCE).mean())
        blobs = find_blobs(weak, MIN_BLOB_CELLS)
        self.blob_mask = np.zeros(weak.shape, bool)           # the weak areas that count (specks removed)
        for cells in blobs:
            self.blob_mask[tuple(np.array(cells).T)] = True

        exp_h = NATURAL_BLIND_SPOT[0] * (1 if self.eye == "RIGHT" else -1)
        exp_v = NATURAL_BLIND_SPOT[1]
        side = "right" if self.eye == "RIGHT" else "left"
        lines = [(f"{self.eye.title()} eye  -  {self.done} trials", ACCENT)]
        matched = False
        if not blobs:
            lines.append(("No clearly weak areas found.", WHITE))
        else:
            lines.append((f"{len(blobs)} possible weak area{'s' if len(blobs) > 1 else ''} found:", WHITE))
        for cells in blobs[:3]:
            cy = (np.mean([c[0] for c in cells]) + 0.5) * self.H / gh
            cx = (np.mean([c[1] for c in cells]) + 0.5) * self.W / gw
            h, v = self.to_deg(cx, cy)
            frac = len(cells) / (gw * gh)
            size = "Large" if frac > 0.05 else "Medium" if frac > 0.015 else "Small"
            where = (f"about {abs(h):.0f} deg {'right' if h > 0 else 'left'}, "
                     f"{abs(v):.0f} deg {'below' if v > 0 else 'above'} the cross")
            tag = ""
            if math.hypot(h - exp_h, v - exp_v) < 6:
                tag, matched = "   (this is your normal blind spot)", True
            lines.append((f"   - {size} area, {where}{tag}", WHITE))
        if not matched:
            lines.append((f"Note: everyone has a normal blind spot about 15 deg to the {side} of the cross. "
                          f"It wasn't clearly found - more trials or checking your setup may help.", DIM))
        if coverage < 0.6 or self.done < 40:
            lines.append(("The map is still sketchy (grey = not enough data). 'More trials' will sharpen it.", DIM))
        lines.append(("Not a medical test. If you see unexpected gaps, show these results to an eye doctor.", DIM))
        self.summary = lines
        self.summary_coarse = list(lines)

    # ------------------------------------------------------- blind-spot view
    def scatter(self, mask, spacing, cap, attempts=6000):
        """Evenly spread random points (min distance `spacing`) inside True cells of `mask`."""
        cells = np.argwhere(mask)
        if len(cells) == 0:
            return []
        gh, gw = mask.shape
        cw, ch = self.W / gw, self.H / gh
        arr, k = np.empty((cap, 2)), 0
        for _ in range(attempts):
            i, j = cells[random.randrange(len(cells))]
            x, y = (j + random.random()) * cw, (i + random.random()) * ch
            if not (self.margin <= x <= self.W - self.margin and self.margin <= y <= self.H - self.margin):
                continue
            if math.hypot(x - self.fx, y - self.fy) < self.excl:
                continue
            if k and np.hypot(arr[:k, 0] - x, arr[:k, 1] - y).min() < spacing:
                continue
            arr[k] = (x, y)
            k += 1
            if k >= cap:
                break
        return [tuple(a) for a in arr[:k]]

    def make_blind_dots(self):
        """A spread of dots placed where this eye probably can't see them."""
        p, w = self.best_field()
        base = self.fine_base if self.refined else self.grid_base
        if self.refined and self.mask_fine is not None:
            weak = self.mask_fine.copy()
        else:
            weak = (p < np.minimum(WEAK_P, base - WEAK_REL)) & (w > 0.7)
        self.blind_note = ""
        if weak.sum() < max(4, weak.size // 2500):
            ok = w > 0.7
            rel = p / np.maximum(base, 0.3)
            weak = ok & (rel <= np.quantile(rel[ok], 0.10)) if ok.any() else np.zeros_like(ok)
            self.blind_note = "No clearly weak areas were found, so these are the least-visible spots."
        r = self.dot_radius
        self.blind_dots = self.scatter(weak, max(self.deg2px(1.5), 2.6 * r), 300)
        self.ref_dots = self.scatter((p > base - 0.07) & (w > MIN_EVIDENCE), max(self.deg2px(4.0), 3.0 * r), 30)

    def render_blind(self, surf):
        surf.fill(BG)
        for x, y in self.blind_dots:
            pygame.draw.circle(surf, self.dot_color, (int(x), int(y)), self.dot_radius)
        if self.show_ref:
            for x, y in self.ref_dots:
                pygame.draw.circle(surf, self.dot_color, (int(x), int(y)), self.dot_radius)
        self.draw_fixation(surf)

    def new_spread(self):
        self.make_blind_dots()

    def toggle_ref(self):
        self.show_ref = not self.show_ref

    def draw_blind(self):
        scr, u, H, W = self.screen, self.u, self.H, self.W
        self.render_blind(scr)
        if not self.show_panel:
            self.text("Press H to show the panel", self.f_small, H - int(24 * u), DIM)
            return
        other = "right" if self.eye == "LEFT" else "left"
        lines = [(f"Blind-spot view  -  {self.eye.title()} eye", ACCENT),
                 (f"1. Cover your {other} eye and stare at the cross. Dots in your weak areas should vanish or turn faint.", WHITE),
                 ("2. Uncover it (or open both eyes): every dot pops into view. Blink to refresh if dots fade.", WHITE)]
        if self.blind_note:
            lines.append((self.blind_note, DIM))
        line_h, btn_h, pad = int(H * 0.034), int(70 * u), int(22 * u)
        ph = pad * 3 + line_h * len(lines) + btn_h
        panel = pygame.Surface((W, ph), pygame.SRCALPHA)
        panel.fill((8, 10, 16, 215))
        scr.blit(panel, (0, H - ph))
        y = H - ph + pad + line_h // 2
        for i, (t, col) in enumerate(lines):
            self.text(t, self.f_head if i == 0 else self.f_small, y, col, int(W * 0.05), left=True)
            y += line_h + (int(10 * u) if i == 0 else 0)
        self.button_row(H - pad - btn_h // 2, [
            ("Back to results", lambda: self.go("result"), dict(primary=True)),
            ("New spread", self.new_spread, {}),
            ("Reference dots: " + ("on" if self.show_ref else "off"), self.toggle_ref, {}),
            ("Hide panel", lambda: setattr(self, "show_panel", False), {}),
        ], w=int(W * 0.2), h=btn_h, gap=int(18 * u))

    def blind_view(self):
        self.go("blindview")

    def render_map(self, show_points, refined_view=None):
        if refined_view is None:
            refined_view = self.refined
        surf = (self.heat_surf if refined_view else self.heat_coarse).copy()
        fx, fy, u = int(self.fx), int(self.fy), self.u
        deg = 5
        while deg < 80:
            rad = self.deg2px(deg)
            if rad > math.hypot(self.W, self.H):
                break
            pygame.draw.circle(surf, WHITE, (fx, fy), int(rad), 1)
            self.text(f"{deg} deg", self.f_small, fy - 12, WHITE, fx + int(rad) + 28, surf)
            deg += 5
        if show_points:
            for (x, y), r in zip(self.model.pts, self.model.r):
                g = int(255 * r)
                pygame.draw.circle(surf, (g, g, g), (int(x), int(y)), 5)
                pygame.draw.circle(surf, BG, (int(x), int(y)), 5, 1)
            if refined_view:                      # outlines of the overlapping refinement dots
                for e in self.log_refine:
                    if not e["discarded"]:
                        for x, y in e["positions_px"]:
                            pygame.draw.circle(surf, WHITE, (int(x), int(y)), max(2, int(e["radius_px"])), 1)
        self.draw_fixation(surf)
        lx, ly, lw, lh = int(40 * u), int(70 * u), int(300 * u), int(16 * u)
        for i in range(lw):
            c = colorize(np.array([i / lw]), np.array([99.0]))[0]
            pygame.draw.line(surf, tuple(int(v) for v in c), (lx + i, ly), (lx + i, ly + lh))
        self.text("not clear", self.f_small, ly + lh + 16, WHITE, lx + 34, surf)
        self.text("clear", self.f_small, ly + lh + 16, WHITE, lx + lw - 18, surf)
        self.text("grey = not enough data", self.f_small, ly - 16, WHITE, lx + 100, surf)
        return surf

    # ------------------------------------------------------------ saving
    def session_path(self):
        d = os.path.join(OUT_DIR, self.run_name)
        os.makedirs(d, exist_ok=True)
        return d

    def base_path(self):
        """File-name prefix inside this launch's folder, e.g. .../right_eye (right_eye_2 for a repeat test)."""
        if not self.test_tag:
            n = self.tag_counts.get(self.eye, 0) + 1
            self.tag_counts[self.eye] = n
            self.test_tag = f"{self.eye.lower()}_eye" + (f"_{n}" if n > 1 else "")
        return os.path.join(self.session_path(), self.test_tag)

    def make_masks(self, p, w, blobs, base):
        """Full-screen masks from a visibility field: (hard, soft) uint8 images.
        hard: 255 = weak / blind area, 0 = fine.  soft: 0-255 = how sure we are it is not seen clearly."""
        H, W = self.H, self.W
        pf = resize_bilinear(p, H, W).astype(np.float32)
        wf = resize_bilinear(w, H, W).astype(np.float32)
        bf = resize_bilinear(base, H, W).astype(np.float32)
        near = resize_bilinear(blobs.astype(float), H, W) > 0.02
        hard = ((pf < np.minimum(WEAK_P, bf - WEAK_REL)) & (wf > MIN_EVIDENCE) & near).astype(np.uint8) * 255
        soft = ((1 - visibility(pf, bf)) * (1 - np.exp(-wf / 1.5)) * 255).astype(np.uint8)
        return hard, soft

    @staticmethod
    def save_gray(path, arr):
        rgb = np.ascontiguousarray(np.repeat(arr[:, :, None], 3, axis=2).swapaxes(0, 1))
        pygame.image.save(pygame.surfarray.make_surface(rgb), path)

    def common_info(self):
        return {
            "eye_tested": self.eye,
            "screen_px": [self.W, self.H],
            "screen_diagonal_in": self.diag,
            "viewing_distance_cm": self.dist,
            "fixation_px": [self.fx, self.fy],
            "pixels_per_degree_at_fixation": round(self.deg2px(1.0), 2),
            "dot_radius_px": self.dot_radius,
            "flash_ms": self.flash_ms,
            "dot_scale_percent": self.dot_scale,
            "dot_color": DOT_COLORS[self.color_idx][0],
            "max_dots": self.max_dots,
            "instruction": "report only dots seen CLEARLY (faint glimmers do not count)",
        }

    def field_payload(self, p, w, base, refined, n_text, stamp):
        return dict(p=p, w=w, base=base, eye=np.array(self.eye), refined=np.array(refined),
                    trials=np.array(n_text), stamp=np.array(stamp), screen=np.array([self.W, self.H]))

    def save(self):
        base = self.base_path()
        stamp = f"{datetime.now():%Y-%m-%d %H:%M}"
        for with_points, suffix in ((False, "_map.png"), (True, "_map_points.png")):    # clean map + one showing raw answers
            surf = self.render_map(with_points, refined_view=False)
            self.text(f"{self.eye.title()} eye  -  {self.done} trials  -  {stamp}", self.f_body, int(30 * self.u), WHITE, surf=surf)
            pygame.image.save(surf, base + suffix)
        bsurf = pygame.Surface((self.W, self.H))
        was, self.show_ref = self.show_ref, False
        self.render_blind(bsurf)                 # uses the refined spots when a refinement exists
        self.show_ref = was
        pygame.image.save(bsurf, base + "_blindspot_dots.png")
        hard, soft = self.make_masks(self.grid_p, self.grid_w, self.blob_mask, self.grid_base)
        np.savez_compressed(base + "_field.npz", **self.field_payload(self.grid_p, self.grid_w, self.grid_base, False,
                                                                       str(self.done), stamp))
        self.save_gray(base + "_mask.png", hard)
        self.save_gray(base + "_mask_soft.png", soft)
        info = self.common_info()
        info.update({
            "summary": [t for t, _ in self.summary_coarse],
            "mask_note": "mask.png: white = weak/blind area, black = fine; same pixel size as the screen. "
                         "mask_soft.png: brightness = how sure we are the area is not seen clearly. "
                         "field.npz holds the map itself (used by the Vision demo).",
            "blindspot_dots_from": "refined map" if self.refined else "coarse map",
            "trials": self.log,
        })
        with open(base + "_data.json", "w") as f:
            json.dump(info, f, indent=1)
        if self.refined:
            self.save_refined(base)
        self.saved_path = base + "_map.png"

    def save_refined(self, base):
        rb = base + "_refined"
        stamp = f"{datetime.now():%Y-%m-%d %H:%M}"
        for with_points, suffix in ((False, "_map.png"), (True, "_map_points.png")):
            surf = self.render_map(with_points, refined_view=True)
            self.text(f"{self.eye.title()} eye  -  refined  -  {self.done}+{self.refine_done} trials  -  {stamp}",
                      self.f_body, int(30 * self.u), WHITE, surf=surf)
            pygame.image.save(surf, rb + suffix)
        np.savez_compressed(rb + "_field.npz", **self.field_payload(self.fine_p, self.fine_w, self.fine_base, True,
                                                                     f"{self.done}+{self.refine_done}", stamp))
        hard, soft = self.make_masks(self.fine_p, self.fine_w, self.mask_fine, self.fine_base)
        self.save_gray(rb + "_mask.png", hard)
        self.save_gray(rb + "_mask_soft.png", soft)
        info = self.common_info()
        info.update({
            "refine_cell_px": self.refiner.cell,
            "passes": [{"dot_size_percent": round(self.dot_scale * sc), "trials": n} for sc, n in REFINE_STAGES],
            "summary": [t for t, _ in self.summary],
            "trials": self.log_refine,
        })
        with open(rb + "_data.json", "w") as f:
            json.dump(info, f, indent=1)

    # ------------------------------------------------------------ refinement
    def best_field(self):
        """(probability seen, confidence) grids for the best map we have: refined if available."""
        return (self.fine_p, self.fine_w) if self.refined else (self.grid_p, self.grid_w)

    @property
    def answer_cap(self):
        """Highest number that can possibly be the right answer for this kind of flash."""
        if self.refining:
            return min(REFINE_MAX_DOTS, self.max_dots)
        return self.max_dots

    @property
    def progress(self):
        return (self.refine_done, self.refine_target) if self.refining else (self.done, self.target)

    def refine_intro(self):
        self.refine_ok = self.blob_mask is not None and bool(self.blob_mask.any())
        self.go("refine_intro")

    def start_refine(self):
        gh, gw = self.grid_p.shape
        if self.refiner is None:
            cell = max(3, int(self.dot_radius * 0.35))
            fh, fw = math.ceil(self.H / cell), math.ceil(self.W / cell)
            yi = np.minimum(((np.arange(fh) + 0.5) * cell / self.H * gh).astype(int), gh - 1)
            xi = np.minimum(((np.arange(fw) + 0.5) * cell / self.W * gw).astype(int), gw - 1)
            self.refiner = RefineModel(self.W, self.H, cell, resize_bilinear(self.grid_p, fh, fw),
                                       self.grid_w[yi][:, xi])
        rf = self.refiner
        # where we may place refinement dots: the weak areas found so far plus a ring around them
        yi = np.minimum(((np.arange(rf.fh) + 0.5) * rf.cell / self.H * gh).astype(int), gh - 1)
        xi = np.minimum(((np.arange(rf.fw) + 0.5) * rf.cell / self.W * gw).astype(int), gw - 1)
        up = self.blob_mask[yi][:, xi].astype(float)
        k = int(2 * self.deg2px(2.0) / rf.cell) + 1
        self.refine_cells = np.argwhere(box_blur(up, k, "constant") > 1e-9)
        self.refine_stage = self.refine_in_stage = self.refine_done = 0
        rf.new_pass()
        self.practice, self.refining = False, True
        self.pending_followup, self.followup_streak = None, 0
        self.start_trial(first=True)

    def plan_refine_trial(self):
        """Dots for one refinement flash.

        One or two *probes* sit where the edge is still uncertain: their disc straddles the current edge
        estimate and is not yet well covered by dots of this pass, so it overlaps older dots at a new offset.
        The other dots are *anchors* in clearly healthy areas. A count then says which probe was missed
        (a flash of several 'maybe' dots could not tell them apart)."""
        rf = self.refiner
        rad = int(round(max(3.0, self.dot_radius * REFINE_STAGES[self.refine_stage][0])))
        n = random.randint(MIN_DOTS, max(MIN_DOTS, min(REFINE_MAX_DOTS, self.max_dots)))
        n_probes = 1 if n <= 2 else 2
        flat_s, flat_c = rf.s.reshape(-1), rf.stage_cover.reshape(-1)
        cells, c = self.refine_cells, rf.cell
        chosen, first_m = [], None
        for _ in range(n_probes):
            best, best_score, tried = None, -1.0, 0
            for _ in range(150):
                if tried >= 30 or len(cells) == 0:
                    break
                i, j = cells[random.randrange(len(cells))]
                x, y = (j + random.random()) * c, (i + random.random()) * c
                if not (self.margin <= x <= self.W - self.margin and self.margin <= y <= self.H - self.margin):
                    continue
                if math.hypot(x - self.fx, y - self.fy) < self.excl:
                    continue
                if any(math.hypot(x - a, y - b) < self.min_sep for a, b in chosen):
                    continue
                tried += 1
                idx = rf.cells(x, y, rad)
                v = flat_s[idx]
                m = float(v.mean())
                score = (2 * float(v.std()) + 4 * m * (1 - m)) * math.exp(-float(flat_c[idx].mean()))
                if first_m is not None and (m > 0.5) != (first_m > 0.5):
                    score += 0.4                         # second probe on the other side of the edge: easy to tell apart
                score += random.uniform(0, 0.05)
                if score > best_score:
                    best, best_score, best_m = (x, y), score, m
            if best is None:
                break
            chosen.append(best)
            first_m = best_m if first_m is None else first_m
        while len(chosen) < n:
            a = self.pick_anchor(chosen)
            if a is None:
                break
            chosen.append(a)
        if len(chosen) < n:                              # no clearly healthy spot found: pad with ordinary dots
            chosen = self.choose_dots(n, chosen)
        return chosen, rad

    def pick_anchor(self, chosen):
        """A random spot the coarse map is confident you see well."""
        gh, gw = self.grid_p.shape
        for _ in range(300):
            x = random.uniform(self.margin, self.W - self.margin)
            y = random.uniform(self.margin, self.H - self.margin)
            if math.hypot(x - self.fx, y - self.fy) < self.excl:
                continue
            if any(math.hypot(x - a, y - b) < self.min_sep for a, b in chosen):
                continue
            i, j = min(gh - 1, int(y / self.H * gh)), min(gw - 1, int(x / self.W * gw))
            if self.grid_p[i, j] > self.grid_base[i, j] - 0.07 and self.grid_w[i, j] > MIN_EVIDENCE:
                return (x, y)
        return None

    def answer_refine(self, value, discard):
        rf, rad = self.refiner, self.flash_radius
        self.log_refine.append({
            "pass": self.refine_stage + 1,
            "radius_px": rad,
            "radius_deg": round(self.to_deg(self.fx + rad, self.fy)[0], 3),
            "positions_px": [[round(x, 1), round(y, 1)] for x, y in self.cur_dots],
            "positions_deg": [[round(v, 2) for v in self.to_deg(x, y)] for x, y in self.cur_dots],
            "shown": len(self.cur_dots),
            "answer": None if discard else value,
            "discarded": discard,
        })
        if not discard:
            rf.add_trial(self.cur_dots, rad, value)
            rf.fit(iters=3)
            self.refine_done += 1
            self.refine_in_stage += 1
            if self.refine_in_stage >= REFINE_STAGES[self.refine_stage][1]:
                self.refine_stage += 1
                self.refine_in_stage = 0
                rf.new_pass()
        if self.refine_stage >= len(REFINE_STAGES):
            return self.finish_refine()
        if not discard and self.refine_done % BREAK_EVERY == 0:
            self.go("rest")
        else:
            self.start_trial()

    def finish_refine(self):
        self.refiner.fit(iters=40)
        self.refining = False
        self.build_refined()
        self.save()
        self.go("result")

    def stop_refine(self):
        if self.refine_done > 0:
            self.finish_refine()
        else:
            self.refining = False
            self.go("result")

    def build_refined(self):
        rf = self.refiner
        W, H, c = self.W, self.H, rf.cell
        k = int(self.deg2px(1.0) / c) | 1                      # smoothing (~1 deg, applied twice) so edges aren't speckled
        self.fine_p = box_blur(box_blur(rf.s, k), k)
        self.fine_w = rf.w0 + 2.0 * rf.cover
        self.heat_surf = self.field_surface(self.fine_p, self.fine_w)
        gh, gw = self.grid_p.shape
        self.fine_base = resize_bilinear(self.grid_base, *self.fine_p.shape)
        self.fine_thr = np.minimum(WEAK_P, self.fine_base - WEAK_REL)
        min_cells = max(8, int(MIN_BLOB_CELLS * (W / gw) * (H / gh) / (c * c)))     # same physical size as on the coarse map
        weak = (self.fine_p < self.fine_thr) & (self.fine_w > MIN_EVIDENCE)
        self.blobs_fine = find_blobs(weak, min_cells)
        self.mask_fine = np.zeros(weak.shape, bool)
        for cells in self.blobs_fine:
            self.mask_fine[tuple(np.array(cells).T)] = True
        self.refined = True
        self.make_blind_dots()
        self.analyze_refined()

    def analyze_refined(self):
        c = self.refiner.cell
        exp_h = NATURAL_BLIND_SPOT[0] * (1 if self.eye == "RIGHT" else -1)
        exp_v = NATURAL_BLIND_SPOT[1]
        n = len(self.blobs_fine)
        lines = [(f"{self.eye.title()} eye  -  {self.done} trials + {self.refine_done} refinement trials", ACCENT)]
        lines.append(("After refinement no clearly weak area remains." if not n else
                      f"{n} refined weak area{'s' if n > 1 else ''}:", WHITE))
        for cells in self.blobs_fine[:3]:
            a = np.array(cells)
            i0, i1 = a[:, 0].min(), a[:, 0].max() + 1
            j0, j1 = a[:, 1].min(), a[:, 1].max() + 1
            cy, cx = (a[:, 0].mean() + 0.5) * c, (a[:, 1].mean() + 0.5) * c
            h, v = self.to_deg(cx, cy)
            wd = self.to_deg(j1 * c, cy)[0] - self.to_deg(j0 * c, cy)[0]
            ht = self.to_deg(cx, i1 * c)[1] - self.to_deg(cx, i0 * c)[1]
            tag = "   (your normal blind spot)" if math.hypot(h - exp_h, v - exp_v) < 6 else ""
            lines.append((f"   - about {wd:.1f} x {ht:.1f} deg across, centred {abs(h):.0f} deg "
                          f"{'right' if h > 0 else 'left'} and {abs(v):.0f} deg {'below' if v > 0 else 'above'} the cross{tag}", WHITE))
        lines.append(("Mask images (white = weak area) are saved with the results, ready for an image editor.", DIM))
        lines.append(("Not a medical test. If you see unexpected gaps, show these results to an eye doctor.", DIM))
        self.summary = lines

    # ------------------------------------------------------------------ vision demo
    SCENES = ("Newspaper", "Street", "Faces")
    STYLES = ("Fill-in", "Fade", "Blur")
    PATTERNS = ("Sweep", "Orbit", "Drift")

    def demo_from_session(self):
        p, _ = self.best_field()
        base = self.fine_base if self.refined else self.grid_base
        n = f"{self.done}+{self.refine_done}" if self.refined else f"{self.done}"
        self.demo = dict(eye=self.eye, v=visibility(p, base),
                         label=f"{self.eye.title()} eye  -  {'refined  -  ' if self.refined else ''}{n} trials  -  just tested")
        self.demo_return = "result"
        self.demo_prepare()
        self.go("demo_menu")

    def open_demo_pick(self):
        self.saved_fields = self.list_saved_fields()
        self.go("demo_pick")

    def list_saved_fields(self):
        import glob
        files = glob.glob(os.path.join(OUT_DIR, "*", "*_field.npz"))
        files.sort(key=os.path.getmtime, reverse=True)
        out = []
        for f in files:
            try:
                with np.load(f) as z:
                    eye, refined, stamp, n = str(z["eye"]), bool(z["refined"]), str(z["stamp"]), str(z["trials"])
                    scr = tuple(int(v) for v in z["screen"])
            except Exception:
                continue
            note = "" if scr == (self.W, self.H) else "   (other screen size)"
            out.append(dict(path=f, label=f"{eye.title()} eye  -  {'refined' if refined else 'standard'}  -  "
                                          f"{n} trials  -  {stamp}{note}"))
            if len(out) >= 7:
                break
        return out

    def load_field(self, entry):
        try:
            with np.load(entry["path"]) as z:
                p, base, eye = np.array(z["p"]), np.array(z["base"]), str(z["eye"])
        except Exception:
            return
        self.demo = dict(eye=eye, v=visibility(p, base), label=entry["label"].strip())
        self.demo_return = "demo_pick"
        self.demo_prepare()
        self.go("demo_menu")

    def demo_prepare(self):
        """Resample the visibility map to the sizes the demos need, and find the weak areas worth aiming moving objects at."""
        v = np.asarray(self.demo["v"], float)
        H, W = self.H, self.W
        self.dv4 = resize_bilinear(v, max(2, H // 4), max(2, W // 4)).astype(np.float32)
        self.dv8 = resize_bilinear(v, max(2, H // 8), max(2, W // 8)).astype(np.float32)
        pad = lambda a: np.pad(a, ((a.shape[0],) * 2, (a.shape[1],) * 2), mode="edge")   # room to slide the map around
        self.dv4_pad, self.dv8_pad = pad(self.dv4), pad(self.dv8)
        gh, gw = v.shape
        blobs = find_blobs(v < 0.5, max(6, int(0.0022 * v.size)))
        self.demo_blobs = [((np.mean([c[1] for c in b]) + 0.5) * W / gw, (np.mean([c[0] for c in b]) + 0.5) * H / gh)
                           for b in blobs[:2]]
        self.scene_cache.pop("__tint__", None)
        self.demo_cache = None

    def start_demo(self, kind):
        self.demo_kind = kind
        self.show_panel = True
        self.demo_t, self.demo_last = 0.0, pygame.time.get_ticks()
        self.drift, self.demo_cache = None, None
        self.gaze = (self.fx, self.fy)
        self.demo_sim = kind != "motion"          # motion starts as a reality check on your own eye
        self.go("demo_motion" if kind == "motion" else "demo_scene")

    def demo_window(self, pad, gx, gy):
        """The visibility map as seen when looking at (gx, gy) instead of the cross (the map slides with the gaze)."""
        h, w = pad.shape[0] // 3, pad.shape[1] // 3
        sx = max(-w, min(w, int(round((self.fx - gx) * w / self.W))))
        sy = max(-h, min(h, int(round((self.fy - gy) * h / self.H))))
        return pad[h + sy:2 * h + sy, w + sx:2 * w + sx]

    def vis_at(self, xs, ys):
        """Visibility (0..1) at screen points while looking at the cross."""
        a = self.dv4
        h, w = a.shape
        fx_ = np.clip(np.asarray(xs, float) / self.W * w - 0.5, 0, w - 1.001)
        fy_ = np.clip(np.asarray(ys, float) / self.H * h - 0.5, 0, h - 1.001)
        x0, y0 = fx_.astype(int), fy_.astype(int)
        tx, ty = fx_ - x0, fy_ - y0
        top = a[y0, x0] * (1 - tx) + a[y0, x0 + 1] * tx
        bot = a[y0 + 1, x0] * (1 - tx) + a[y0 + 1, x0 + 1] * tx
        return top * (1 - ty) + bot * ty

    def set_alpha(self, layer, a01, max_a=255):
        """Give a per-pixel-alpha surface the (smoothly enlarged) alpha channel a01 (a small 2-D array, 0..1)."""
        a = (np.clip(a01, 0.0, 1.0) * max_a).astype(np.uint8)
        small = pygame.surfarray.make_surface(np.repeat(a.T[:, :, None], 3, axis=2))
        big = pygame.transform.smoothscale(small, (self.W, self.H))
        red, al = pygame.surfarray.pixels_red(big), pygame.surfarray.pixels_alpha(layer)
        al[:] = red
        del red, al

    # -- scenes (drawn in code so nothing has to be downloaded)
    def scene_names(self):
        return list(self.SCENES) + (["My picture"] if self.picture_path() else [])

    def picture_path(self):
        for folder in (OUT_DIR, os.path.dirname(OUT_DIR)):
            for ext in ("png", "jpg", "jpeg", "bmp"):
                f = os.path.join(folder, f"my_picture.{ext}")
                if os.path.isfile(f):
                    return f
        return None

    def get_scene(self, name):
        c = self.scene_cache
        if name not in c:
            c[name] = {"Newspaper": self.make_newspaper, "Street": self.make_street,
                       "Faces": self.make_faces, "My picture": self.make_picture}[name]()
        return c[name]

    def scene_extra(self, name, kind):
        c, key = self.scene_cache, (name, kind)
        if key not in c:
            sc = self.get_scene(name)
            if kind == "layer":
                c[key] = sc.convert_alpha()
            elif kind == "mean":
                c[key] = tuple(pygame.transform.average_color(sc))[:3]
            elif kind == "blur":
                tiny = pygame.transform.smoothscale(sc, (max(2, self.W // 28), max(2, self.H // 28)))
                c[key] = pygame.transform.smoothscale(tiny, (self.W, self.H))
            elif kind == "small8":
                sm = pygame.transform.smoothscale(sc, (self.dv8.shape[1], self.dv8.shape[0]))
                c[key] = pygame.surfarray.array3d(sm).astype(float).swapaxes(0, 1)
            elif kind == "tint":
                t = pygame.Surface((self.W, self.H), pygame.SRCALPHA)
                t.fill((40, 190, 255, 255))
                c[key] = t
        return c[key]

    def fill_in(self, name, v8):
        """What the brain does at a blind spot: paint the gap with the colours of its surroundings."""
        sm = self.scene_extra(name, "small8")
        v = np.clip(v8, 0.0, 1.0).astype(float)
        mean = sm.reshape(-1, 3).mean(0)
        d1, d2 = box_blur(v, 9)[..., None], box_blur(v, 41)[..., None]
        f1 = np.stack([box_blur(sm[..., c] * v, 9) for c in range(3)], -1) / (d1 + 1e-3)
        f2 = (np.stack([box_blur(sm[..., c] * v, 41) for c in range(3)], -1) + 1e-3 * mean) / (d2 + 1e-3)
        wgt = np.clip(d1 / 0.35, 0.0, 1.0)
        fill = f1 * wgt + f2 * (1 - wgt)
        small = pygame.surfarray.make_surface(np.clip(fill, 0, 255).astype(np.uint8).swapaxes(0, 1))
        return pygame.transform.smoothscale(small, (self.W, self.H))

    def scene_compose(self, name, gx, gy):
        """The scene as the tested eye is predicted to see it while looking at (gx, gy)."""
        out = pygame.Surface((self.W, self.H))
        v4 = self.demo_window(self.dv4_pad, gx, gy)
        if self.demo_style == 0:
            out.blit(self.fill_in(name, self.demo_window(self.dv8_pad, gx, gy)), (0, 0))
        elif self.demo_style == 1:
            out.fill(self.scene_extra(name, "mean"))
        else:
            out.blit(self.scene_extra(name, "blur"), (0, 0))
        layer = self.scene_extra(name, "layer")
        self.set_alpha(layer, v4)
        out.blit(layer, (0, 0))
        if self.demo_tint:
            tint = self.scene_extra(name, "tint")
            self.set_alpha(tint, 1 - v4, 120)
            out.blit(tint, (0, 0))
        return out

    def make_newspaper(self):
        W, H = self.W, self.H
        s = pygame.Surface((W, H))
        s.fill((238, 233, 222))
        ink = (30, 30, 34)

        def font(f, bold=False):
            fo = pygame.font.Font(None, int(H * f))
            fo.set_bold(bold)
            return fo
        f_mast, f_head, f_body = font(0.115, True), font(0.05, True), font(0.034)
        t = f_mast.render("THE DAILY FIELD", True, ink)
        s.blit(t, t.get_rect(midtop=(W // 2, int(H * 0.012))))
        pygame.draw.line(s, ink, (int(W * .03), int(H * .135)), (int(W * .97), int(H * .135)), 3)
        pygame.draw.line(s, ink, (int(W * .03), int(H * .145)), (int(W * .97), int(H * .145)), 1)
        paras = [
            "The human eye does not see the world evenly. Fine detail is gathered by a tiny patch at the centre of the "
            "retina, while everything around it is sampled far more coarsely. That is why you must look straight at a "
            "word to read it.",
            "Where the optic nerve leaves the eye there are no light sensing cells at all. Every healthy eye has a gap "
            "there, about fifteen degrees to the outer side of where you are looking, and yet nobody sees a hole.",
            "The brain quietly fills the gap with whatever surrounds it. A patterned wall is painted over the gap with "
            "more pattern, and a plain wall with plain colour. The gap is only exposed when a small object crosses it.",
            "Doctors map weak and blind areas with careful tests so that small changes can be spotted early. Patients "
            "stare at a fixed point while lights flash around it, and the results are drawn as a chart of the field.",
            "Larger gaps can be caused by many things, from migraine to glaucoma to a stroke. Most are slow and painless, "
            "which is why regular check ups matter far more than any test you can run at home on a screen.",
        ]
        heads = ["Why we never notice our blind spots", "Sharp in the middle, soft at the edges", "Mapping the gaps in sight"]
        cols, gut, mar = 3, int(W * .025), int(W * .03)
        cw = (W - 2 * mar - (cols - 1) * gut) // cols
        lh = int(H * 0.0385)
        for c in range(cols):
            x, y = mar + c * (cw + gut), int(H * .17)
            if c:
                pygame.draw.line(s, (150, 146, 138), (x - gut // 2, int(H * .16)), (x - gut // 2, H - int(H * .03)), 1)
            for ln in wrap_text(f_head, heads[c], cw):
                s.blit(f_head.render(ln, True, ink), (x, y))
                y += int(H * .05)
            y += int(H * .012)
            if c == 1:                                           # a "photograph"
                ph = int(H * .2)
                pygame.draw.rect(s, (156, 190, 220), (x, y, cw, ph))
                pygame.draw.circle(s, (252, 214, 110), (x + int(cw * .75), y + int(ph * .3)), int(ph * .16))
                pygame.draw.polygon(s, (86, 124, 92), [(x, y + ph), (x + int(cw * .3), y + int(ph * .45)), (x + int(cw * .6), y + ph)])
                pygame.draw.polygon(s, (66, 100, 80), [(x + int(cw * .35), y + ph), (x + int(cw * .7), y + int(ph * .55)), (x + cw, y + ph)])
                pygame.draw.rect(s, ink, (x, y, cw, ph), 2)
                y += ph + int(H * .02)
            i = c
            while y < H - lh * 2:
                for ln in wrap_text(f_body, paras[i % len(paras)], cw):
                    if y > H - lh * 1.5:
                        break
                    s.blit(f_body.render(ln, True, ink), (x, y))
                    y += lh
                y += lh // 2
                i += 1
        return s

    def make_street(self):
        W, H = self.W, self.H
        rng = random.Random(11)
        s = pygame.Surface((W, H))
        hor = int(H * 0.60)
        for y in range(hor):
            t = y / hor
            pygame.draw.line(s, (int(95 + 120 * t), int(160 + 70 * t), int(235 + 10 * t)), (0, y), (W, y))
        x = -int(W * 0.02)
        while x < W:
            bw, bh = rng.randint(int(W * .07), int(W * .13)), rng.randint(int(H * .2), int(H * .5))
            col = rng.choice([(150, 112, 100), (118, 128, 150), (176, 150, 112), (104, 118, 112), (160, 100, 96), (200, 190, 170)])
            pygame.draw.rect(s, col, (x, hor - bh, bw, bh))
            ww, wh = int(W * .012), int(H * .026)
            wy = hor - bh + int(H * .025)
            while wy + wh < hor - int(H * .02):
                wx = x + int(bw * .09)
                while wx + ww < x + bw - int(bw * .06):
                    pygame.draw.rect(s, (255, 226, 130) if rng.random() < .35 else (60, 78, 100), (wx, wy, ww, wh))
                    wx += int(ww * 1.9)
                wy += int(wh * 1.8)
            x += bw + rng.randint(0, int(W * .012))
        side = int(H * .07)
        pygame.draw.rect(s, (184, 182, 174), (0, hor, W, side))
        pygame.draw.rect(s, (62, 64, 70), (0, hor + side, W, H - hor - side))
        road_h = H - hor - side
        for x in range(0, W, int(W * .09)):
            pygame.draw.rect(s, (245, 205, 60), (x, hor + side + road_h // 2 - 4, int(W * .05), 8))
        base = hor + int(side * .55)
        for tx in (0.06, 0.2, 0.37, 0.55, 0.7, 0.9):                      # trees
            x = int(W * tx)
            pygame.draw.rect(s, (92, 64, 44), (x - 6, base - int(H * .12), 12, int(H * .12)))
            pygame.draw.circle(s, (52, 130, 64), (x, base - int(H * .15)), int(H * .075))
            pygame.draw.circle(s, (78, 160, 84), (x - int(H * .02), base - int(H * .17)), int(H * .04))
        sx = int(W * 0.28)                                                 # stop sign
        pygame.draw.rect(s, (110, 110, 116), (sx - 5, base - int(H * .2), 10, int(H * .2)))
        R, cy = int(H * .055), base - int(H * .25)
        pygame.draw.polygon(s, (205, 30, 36), [(sx + R * math.cos(math.radians(22.5 + 45 * k)), cy + R * math.sin(math.radians(22.5 + 45 * k))) for k in range(8)])
        t = pygame.font.Font(None, int(R * .8)).render("STOP", True, (255, 255, 255))
        s.blit(t, t.get_rect(center=(sx, cy)))
        lx = int(W * 0.8)                                                  # traffic light
        pygame.draw.rect(s, (60, 60, 66), (lx - 5, base - int(H * .26), 10, int(H * .26)))
        pygame.draw.rect(s, (30, 30, 34), (lx - int(H * .02), base - int(H * .36), int(H * .04), int(H * .11)), border_radius=6)
        for k, c in enumerate(((255, 60, 50), (70, 60, 30), (30, 70, 40))):
            pygame.draw.circle(s, c, (lx, base - int(H * .345) + int(H * .035) * k), int(H * .011))
        for px in (0.12, 0.31, 0.44, 0.62, 0.76, 0.88):                    # people
            x = int(W * px)
            jacket = rng.choice([(235, 70, 60), (60, 140, 230), (250, 200, 50), (90, 200, 120), (200, 90, 220)])
            pygame.draw.rect(s, (40, 44, 60), (x - int(H * .008), base - int(H * .035), int(H * .016), int(H * .04)))
            pygame.draw.rect(s, jacket, (x - int(H * .013), base - int(H * .085), int(H * .026), int(H * .055)), border_radius=4)
            pygame.draw.circle(s, (232, 190, 150), (x, base - int(H * .095)), int(H * .014))
        for lane, n in ((0.22, 3), (0.64, 3)):                             # cars
            y = hor + side + int(road_h * lane)
            for k in range(n):
                x = int(W * (0.06 + 0.31 * k + rng.uniform(0, .08)))
                cw_, ch_ = int(W * .1), int(H * .05)
                col = rng.choice([(200, 40, 40), (40, 90, 200), (235, 235, 240), (240, 190, 40), (40, 150, 90)])
                pygame.draw.polygon(s, col, [(x + cw_ * .2, y), (x + cw_ * .35, y - ch_ * .8), (x + cw_ * .75, y - ch_ * .8), (x + cw_ * .9, y)])
                pygame.draw.polygon(s, (170, 210, 235), [(x + cw_ * .3, y - ch_ * .05), (x + cw_ * .4, y - ch_ * .7), (x + cw_ * .72, y - ch_ * .7), (x + cw_ * .8, y - ch_ * .05)])
                pygame.draw.rect(s, col, (x, y, cw_, ch_ * .7), border_radius=8)
                for wx in (.22, .78):
                    pygame.draw.circle(s, (20, 20, 22), (int(x + cw_ * wx), int(y + ch_ * .7)), int(ch_ * .32))
                    pygame.draw.circle(s, (150, 150, 156), (int(x + cw_ * wx), int(y + ch_ * .7)), int(ch_ * .14))
        return s

    def make_faces(self):
        W, H = self.W, self.H
        rng = random.Random(5)
        s = pygame.Surface((W, H))
        s.fill((34, 38, 54))
        cols, rows = 9, 5
        cw, ch = W / cols, H / rows
        skins = [(255, 224, 189), (241, 194, 125), (224, 172, 105), (198, 134, 66), (141, 85, 36), (92, 58, 30)]
        hairs = [(40, 28, 20), (90, 60, 30), (200, 160, 80), (150, 60, 40), (30, 30, 30), (220, 220, 225)]
        shirts = [(220, 70, 70), (70, 130, 220), (80, 190, 120), (240, 190, 60), (170, 100, 210), (60, 190, 200)]
        for i in range(rows):
            for j in range(cols):
                cx = int((j + 0.5) * cw + rng.uniform(-0.1, 0.1) * cw)
                cy = int((i + 0.46) * ch + rng.uniform(-0.06, 0.06) * ch)
                R = int(min(cw, ch) * rng.uniform(0.26, 0.33))
                sk, hr, sh = rng.choice(skins), rng.choice(hairs), rng.choice(shirts)
                pygame.draw.ellipse(s, sh, (cx - int(R * 1.3), cy + int(R * .85), int(R * 2.6), int(R * 1.7)))
                pygame.draw.circle(s, hr, (cx, cy - int(R * .12)), int(R * 1.08))
                pygame.draw.circle(s, sk, (cx, cy), R)
                for sgn in (-1, 1):
                    ex, ey = cx + int(sgn * R * .38), cy - int(R * .15)
                    pygame.draw.circle(s, (255, 255, 255), (ex, ey), max(2, int(R * .19)))
                    pygame.draw.circle(s, (30, 30, 40), (ex + int(R * .03), ey), max(1, int(R * .09)))
                    pygame.draw.line(s, hr, (ex - int(R * .18), ey - int(R * .26)), (ex + int(R * .18), ey - int(R * .26 + rng.uniform(-.06, .06) * R)), 3)
                mood = rng.random()
                mr = (cx - int(R * .4), cy + int(R * .02), int(R * .8), int(R * .6))
                if mood < .55:
                    pygame.draw.arc(s, (130, 40, 50), mr, math.pi * 1.1, math.pi * 1.9, 3)
                elif mood < .8:
                    pygame.draw.line(s, (130, 40, 50), (cx - int(R * .3), cy + int(R * .5)), (cx + int(R * .3), cy + int(R * .5)), 3)
                else:
                    pygame.draw.ellipse(s, (110, 30, 40), (cx - int(R * .2), cy + int(R * .38), int(R * .4), int(R * .3)))
        return s

    def make_picture(self):
        img = pygame.image.load(self.picture_path()).convert()
        iw, ih = img.get_size()
        k = max(self.W / iw, self.H / ih)
        img = pygame.transform.smoothscale(img, (int(iw * k) + 1, int(ih * k) + 1))
        out = pygame.Surface((self.W, self.H))
        out.blit(img, ((self.W - img.get_width()) // 2, (self.H - img.get_height()) // 2))
        return out

    # -- demo screens
    def demo_panel(self, lines, items):
        """Bottom control panel (or a small hint when hidden). Records where it starts so the gaze can ignore it."""
        scr, u, H, W = self.screen, self.u, self.H, self.W
        if not self.show_panel:
            pill = pygame.Surface((int(W * 0.26), int(38 * u)), pygame.SRCALPHA)
            pill.fill((8, 10, 16, 200))
            scr.blit(pill, pill.get_rect(midbottom=(W // 2, H - int(8 * u))))
            self.text("Press H for controls", self.f_small, H - int(27 * u), DIM)
            self.panel_top = H
            return
        line_h, btn_h, pad, gap = int(H * 0.034), int(66 * u), int(18 * u), int(14 * u)
        ph = pad * 3 + line_h * len(lines) + btn_h
        panel = pygame.Surface((W, ph), pygame.SRCALPHA)
        panel.fill((8, 10, 16, 228))
        scr.blit(panel, (0, H - ph))
        y = H - ph + pad + line_h // 2
        for i, (t, col) in enumerate(lines):
            self.text(t, self.f_head if i == 0 else self.f_small, y, col, int(W * 0.05), left=True)
            y += line_h + (int(10 * u) if i == 0 else 0)
        w = min(int(W * 0.19), int((W * 0.92 - (len(items) - 1) * gap) / len(items)))
        self.button_row(H - pad - btn_h // 2, items, w=w, h=btn_h, gap=gap)
        self.panel_top = H - ph

    def draw_demo(self):
        st = self.state
        if st == "demo_pick":
            return self.draw_demo_pick()
        if st == "demo_menu":
            return self.draw_demo_menu()
        if st == "demo_motion":
            return self.draw_demo_motion()
        return self.draw_demo_scene()

    def draw_demo_pick(self):
        scr, u, H, W = self.screen, self.u, self.H, self.W
        scr.fill(BG)
        self.text("Vision demo", self.f_title, int(H * 0.10))
        self.text("Pick one of your saved results", self.f_head, int(H * 0.18), ACCENT)
        if not self.saved_fields:
            self.text("No saved results found yet - run a test first.", self.f_body, int(H * 0.40), WHITE)
            self.text(f"Looked in  {OUT_DIR}", self.f_small, int(H * 0.46), DIM)
        for i, e in enumerate(self.saved_fields):
            self.button((int(W * 0.15), int(H * (0.25 + i * 0.085)), int(W * 0.7), int(H * 0.07)), e["label"],
                        (lambda e=e: self.load_field(e)), font=self.f_small)
        self.button_row(int(H * 0.93), [("Back", lambda: self.go("welcome"), {})], w=int(300 * u), h=int(68 * u))

    def draw_demo_menu(self):
        scr, u, H, W = self.screen, self.u, self.H, self.W
        scr.fill(BG)
        self.text("Vision demo", self.f_title, int(H * 0.09))
        self.text(self.demo["label"], self.f_body, int(H * 0.165), ACCENT)
        self.text("Your learned map put to work. Weak areas are judged against your own usual vision at each distance from the cross.",
                  self.f_small, int(H * 0.21), DIM)
        cards = [
            ("Moving objects", "look at the center",
             "Cover your other eye and stare at the cross. Bars, orbiting dots and drifting dots glide across the screen - "
             "watch them vanish or flicker in your weak areas. Switch to simulation to see the same thing with both eyes open.",
             lambda: self.start_demo("motion")),
            ("A scene", "look at the center",
             "Both eyes open, stare at the cross. A newspaper, a street or a crowd of faces is shown the way the tested eye "
             "is predicted to see it: gaps filled in, faded or blurred. Hold SPACE to compare with the original.",
             lambda: self.start_demo("center")),
            ("A scene", "follows your mouse",
             "Both eyes open. Your mouse is where you look, and your weak areas travel with it, so you can explore how "
             "everyday sights look to you - or show someone else what your vision is like.",
             lambda: self.start_demo("mouse")),
        ]
        cw, gap = int(W * 0.28), int(W * 0.03)
        x0, top, ch = (W - 3 * cw - 2 * gap) // 2, int(H * 0.28), int(H * 0.47)
        for i, (head, sub, desc, act) in enumerate(cards):
            r = pygame.Rect(x0 + i * (cw + gap), top, cw, ch)
            pygame.draw.rect(scr, (24, 27, 36), r, border_radius=int(18 * u))
            pygame.draw.rect(scr, (70, 75, 90), r, 1, border_radius=int(18 * u))
            self.text(head, self.f_head, r.top + int(ch * 0.09), ACCENT, r.centerx)
            self.text(sub, self.f_body, r.top + int(ch * 0.19), WHITE, r.centerx)
            for j, ln in enumerate(wrap_text(self.f_small, desc, cw - int(48 * u))):
                self.text(ln, self.f_small, r.top + int(ch * 0.30) + j * int(H * 0.032), DIM, r.left + int(24 * u), left=True)
            self.button((r.left + int(cw * .15), r.bottom - int(78 * u), int(cw * .7), int(58 * u)), "Start", act, primary=True)
        self.text("Tip: put a picture called my_picture.jpg (or .png) in the VisualFieldResults folder to use it as a scene.",
                  self.f_small, int(H * 0.82), DIM)
        self.button_row(int(H * 0.92), [("Back", lambda: self.go(self.demo_return), {})], w=int(300 * u), h=int(68 * u))

    def toggle(self, attr):
        setattr(self, attr, not getattr(self, attr))
        self.demo_cache = None

    def cycle(self, attr, n):
        setattr(self, attr, (getattr(self, attr) + 1) % n)
        self.demo_cache, self.drift = None, None

    def draw_demo_motion(self):
        scr, u, H, W = self.screen, self.u, self.H, self.W
        now = pygame.time.get_ticks()
        dt = min(0.1, (now - self.demo_last) / 1000.0) * self.demo_speed
        self.demo_last = now
        self.demo_t += dt
        t, r, col, sim = self.demo_t, int(self.dot_radius * 1.4), self.dot_color, self.demo_sim
        fx, fy = self.fx, self.fy
        scr.fill(BG)
        if self.demo_tint:
            scr.blit(self.motion_tint(), (0, 0))

        def shade(c, v):
            return tuple(int(x * max(0.0, min(1.0, v))) for x in c)

        pat = self.demo_pattern
        if pat == 0:                                                      # a bar sweeping across, then down
            P = 7.0
            k, ph = int(t // P), (t % P) / P
            vertical, fwd = (k // 2) % 2 == 0, k % 2 == 0
            ph = ph if fwd else 1 - ph
            seg, m = max(8, int(10 * u)), self.margin
            if vertical:
                ys = np.arange(0, H, seg) + seg / 2
                xs = np.full_like(ys, m + ph * (W - 2 * m))
            else:
                xs = np.arange(0, W, seg) + seg / 2
                ys = np.full_like(xs, m + ph * (H - 2 * m))
            vs = self.vis_at(xs, ys) if sim else np.ones(len(xs))
            for x, y, v in zip(xs, ys, vs):
                if v < 0.02 or math.hypot(x - fx, y - fy) < self.excl * 0.7:
                    continue
                if vertical:
                    pygame.draw.rect(scr, shade(col, v), (int(x - r), int(y - seg / 2), 2 * r, seg + 1))
                else:
                    pygame.draw.rect(scr, shade(col, v), (int(x - seg / 2), int(y - r), seg + 1, 2 * r))
        elif pat == 1:                                                    # dots circling through the weak areas
            orbits = [(math.hypot(bx - fx, by - fy), math.atan2(by - fy, bx - fx)) for bx, by in self.demo_blobs]
            if not orbits:
                orbits = [(self.deg2px(15.5), 0.0 if self.demo["eye"] == "RIGHT" else math.pi)]
            runs = [(R, th + math.pi, 1) for R, th in orbits[:2]]
            runs.append((max(orbits[0][0] * 0.55, self.excl * 1.6), orbits[0][1], -1))          # a control dot in healthier territory
            for i, (R, th0, sgn) in enumerate(runs):
                pygame.draw.circle(scr, (34, 36, 44), (int(fx), int(fy)), int(R), 1)
                th = th0 + sgn * 2 * math.pi * t / 12.0
                x, y = fx + R * math.cos(th), fy + R * math.sin(th)
                if not (0 <= x < W and 0 <= y < H):
                    continue
                v = float(self.vis_at(x, y)) if sim else 1.0
                if v > 0.02:
                    pygame.draw.circle(scr, shade(col if i < len(runs) - 1 else (120, 255, 160), v), (int(x), int(y)), r)
        else:                                                             # snow of drifting dots
            if self.drift is None:
                rg = random.Random(3)
                self.drift = [[rg.uniform(0, W), rg.uniform(0, H), rg.uniform(-1, 1), rg.uniform(-1, 1)] for _ in range(40)]
                for d in self.drift:
                    n = math.hypot(d[2], d[3]) or 1
                    sp = rg.uniform(70, 170) * u
                    d[2], d[3] = d[2] / n * sp, d[3] / n * sp
            xs = np.array([d[0] for d in self.drift])
            ys = np.array([d[1] for d in self.drift])
            vs = self.vis_at(xs, ys) if sim else np.ones(len(xs))
            for d, v in zip(self.drift, vs):
                d[0], d[1] = (d[0] + d[2] * dt) % W, (d[1] + d[3] * dt) % H
                if v > 0.02 and math.hypot(d[0] - fx, d[1] - fy) > self.excl * 0.7:
                    pygame.draw.circle(scr, shade(col, v), (int(d[0]), int(d[1])), max(3, int(r * 0.85)))
        self.draw_fixation(scr)
        other = "right" if self.demo["eye"] == "LEFT" else "left"
        eye = self.demo["eye"].title()
        lines = [(f"Vision demo  -  Moving objects  -  {eye} eye  -  {self.PATTERNS[pat]}", ACCENT)]
        if sim:
            lines.append((f"SIMULATION: objects are dimmed by your map - what the {eye.lower()} eye is predicted to see. Use both eyes and stare at the cross.", WHITE))
        else:
            lines.append((f"REALITY CHECK: cover your {other} eye and stare at the cross. Objects should vanish or flicker where your map says you are weak.", WHITE))
        lines.append(("Keys:  S reality / simulation    N pattern    O weak-area tint    Up / Down speed    H hide panel    Esc back", DIM))
        self.demo_panel(lines, [
            ("Back", lambda: self.go("demo_menu"), {}),
            ("Simulation" if sim else "Reality check", lambda: self.toggle("demo_sim"), dict(toggled=sim)),
            (f"Pattern: {self.PATTERNS[pat]}", lambda: self.cycle("demo_pattern", 3), {}),
            ("Weak area: " + ("shown" if self.demo_tint else "hidden"), lambda: self.toggle("demo_tint"), dict(toggled=self.demo_tint)),
            ("Hide panel", lambda: setattr(self, "show_panel", False), {}),
        ])

    def motion_tint(self):
        t = self.scene_cache.get("__tint__")
        if t is None:
            t = pygame.Surface((self.W, self.H), pygame.SRCALPHA)
            t.fill((40, 190, 255, 255))
            self.set_alpha(t, 1 - self.dv4, 90)
            self.scene_cache["__tint__"] = t
        return t

    def draw_demo_scene(self):
        scr, u, H, W = self.screen, self.u, self.H, self.W
        names = self.scene_names()
        self.scene_idx %= len(names)
        name = names[self.scene_idx]
        mouse = self.demo_kind == "mouse"
        if mouse:
            mx, my = pygame.mouse.get_pos()
            if not (self.show_panel and my >= self.panel_top):
                self.gaze = (mx, my)
        gx, gy = self.gaze if mouse else (self.fx, self.fy)
        peek = pygame.key.get_pressed()[pygame.K_SPACE] or not self.demo_sim
        if peek:
            frame = self.get_scene(name)
        else:
            key = (id(self.demo), name, self.demo_style, self.demo_tint, int(gx) // 6, int(gy) // 6)
            if self.demo_cache is None or self.demo_cache[0] != key:
                self.demo_cache = (key, self.scene_compose(name, gx, gy))
            frame = self.demo_cache[1]
        scr.blit(frame, (0, 0))
        if mouse:
            pygame.draw.circle(scr, (0, 0, 0), (int(gx), int(gy)), int(17 * u), 5)
            pygame.draw.circle(scr, (255, 255, 255), (int(gx), int(gy)), int(17 * u), 2)
            self.draw_fixation(scr, halo=True, at=(gx, gy))
        else:
            self.draw_fixation(scr, halo=True)
        if peek:
            pill = pygame.Surface((int(W * 0.3), int(52 * u)), pygame.SRCALPHA)
            pill.fill((0, 0, 0, 190))
            scr.blit(pill, pill.get_rect(midtop=(W // 2, int(14 * u))))
            self.text("ORIGINAL - no simulation", self.f_body, int(40 * u), WHITE)
        eye = self.demo["eye"].title()
        how = "follows your mouse" if mouse else "look at the center"
        lines = [(f"Vision demo  -  {name}  -  {eye} eye  -  {how}", ACCENT)]
        if mouse:
            lines.append(("Move the mouse to where you would look: your weak areas move with it. Hold SPACE for the original. "
                          "Press H to hide this panel first.", WHITE))
        else:
            lines.append((f"Keep both eyes open and stare at the cross: this is what the {eye.lower()} eye is predicted to see. "
                          "Hold SPACE to compare with the original.", WHITE))
        lines.append(("Keys:  S simulation on / off    N scene    T style (fill-in / fade / blur)    O weak-area tint    H hide panel    Esc back", DIM))
        self.demo_panel(lines, [
            ("Back", lambda: self.go("demo_menu"), {}),
            (f"Scene: {name}", lambda: self.cycle("scene_idx", len(self.scene_names())), {}),
            (f"Style: {self.STYLES[self.demo_style]}", lambda: self.cycle("demo_style", 3), {}),
            ("Weak area: " + ("shown" if self.demo_tint else "hidden"), lambda: self.toggle("demo_tint"), dict(toggled=self.demo_tint)),
            ("Simulation: " + ("on" if self.demo_sim else "off"), lambda: self.toggle("demo_sim"), dict(toggled=self.demo_sim)),
            ("Hide panel", lambda: setattr(self, "show_panel", False), {}),
        ])

    def open_folder(self):
        try:
            target = os.path.join(OUT_DIR, self.run_name)
            if not os.path.isdir(target):
                os.makedirs(OUT_DIR, exist_ok=True)
                target = OUT_DIR
            pygame.display.iconify()
            if sys.platform == "win32":
                os.startfile(target)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", target])
            else:
                subprocess.Popen(["xdg-open", target])
        except Exception:
            pass

    def test_other_eye(self):
        self.eye = "LEFT" if self.eye == "RIGHT" else "RIGHT"
        self.reset_session()
        self.go("setup")

    def more_trials(self):
        self.target = self.done + 40
        self.show_panel = True
        self.pending_followup, self.followup_streak = None, 0
        self.refined, self.refiner, self.mask_fine = False, None, None     # new data -> redo the refinement afterwards
        self.blobs_fine, self.log_refine = [], []
        self.start_trial(first=True)

    def quit(self):
        if self.done > 0 and not self.practice:
            try:
                if self.heat_coarse is None:                 # never reached the results screen
                    self.model.fit(iters=40)
                    self.build_heat()
                    self.analyze()
                if self.refining and self.refine_done > 0:   # quit in the middle of a refinement: keep what we have
                    self.refiner.fit(iters=40)
                    self.refining = False
                    self.build_refined()
                self.save()
            except Exception:
                pass
        pygame.quit()
        sys.exit()

    # ------------------------------------------------------------------ input
    def on_key(self, ev):
        k, st = ev.key, self.state
        ch = ev.unicode.lower() if ev.unicode else ""
        go_key = k in (pygame.K_SPACE, pygame.K_RETURN, pygame.K_KP_ENTER)
        esc = k == pygame.K_ESCAPE
        if st == "welcome":
            if go_key:
                self.go("setup")
            elif ch == "v":
                self.open_demo_pick()
            elif esc:
                self.quit()
        elif st == "demo_pick":
            if esc:
                self.go("welcome")
        elif st == "demo_menu":
            if esc:
                self.go(self.demo_return)
            elif ch in ("1", "2", "3"):
                self.start_demo(("motion", "center", "mouse")[int(ch) - 1])
        elif st == "demo_motion":
            if esc:
                self.go("demo_menu")
            elif ch == "h":
                self.show_panel = not self.show_panel
            elif ch == "s":
                self.toggle("demo_sim")
            elif ch == "n":
                self.cycle("demo_pattern", 3)
            elif ch == "o":
                self.toggle("demo_tint")
            elif k == pygame.K_UP:
                self.demo_speed = min(3.0, self.demo_speed * 1.25)
            elif k == pygame.K_DOWN:
                self.demo_speed = max(0.3, self.demo_speed / 1.25)
        elif st == "demo_scene":
            if esc:
                self.go("demo_menu")
            elif ch == "h":
                self.show_panel = not self.show_panel
            elif ch == "s":
                self.toggle("demo_sim")
            elif ch == "n":
                self.cycle("scene_idx", len(self.scene_names()))
            elif ch == "t":
                self.cycle("demo_style", 3)
            elif ch == "o":
                self.toggle("demo_tint")
        elif st == "setup":
            if ch == "l":
                self.eye = "LEFT"
            elif ch == "r":
                self.eye = "RIGHT"
            elif go_key:
                self.confirm_setup()
            elif esc:
                self.go("welcome")
        elif st == "dots":
            if go_key or esc:
                self.go("setup")
        elif st in ("pv_fix", "pv_flash"):
            self.go("dots")
        elif st == "howto":
            if go_key:
                self.start_practice()
            elif ch == "s":
                self.begin_test()
            elif esc:
                self.go("setup")
        elif st in ("fixate", "flash"):
            if esc:
                self.go("menu")
        elif st == "respond":
            if ch and ch in "0123456789":
                if int(ch) <= self.answer_cap:
                    self.answer(int(ch))
            elif go_key:
                self.answer(self.selected)
            elif k == pygame.K_UP:
                self.selected = min(self.answer_cap, self.selected + 1)
            elif k == pygame.K_DOWN:
                self.selected = max(0, self.selected - 1)
            elif ch == "x":
                self.answer(0, discard=True)
            elif ch == "p" or esc:
                self.go("menu")
        elif st == "rest":
            if go_key:
                self.resume()
            elif esc:
                self.go("menu")
        elif st == "ready":
            if go_key:
                self.begin_test()
            elif ch == "a":
                self.start_practice()
            elif esc:
                self.go("howto")
        elif st == "menu":
            if go_key or esc:
                self.resume()
        elif st == "result":
            if esc:
                self.quit()
            elif ch == "d":
                self.show_points = not self.show_points
            elif ch == "h":
                self.show_panel = not self.show_panel
            elif ch == "t":
                self.test_other_eye()
            elif ch == "m":
                self.more_trials()
            elif ch == "o":
                self.open_folder()
            elif ch == "b":
                self.blind_view()
            elif ch == "v":
                self.demo_from_session()
            elif ch == "f":
                self.refine_intro()
        elif st == "refine_intro":
            if go_key and self.refine_ok:
                self.start_refine()
            elif esc:
                self.go("result")
        elif st == "blindview":
            if esc or ch == "b":
                self.go("result")
            elif ch == "n" or go_key:
                self.new_spread()
            elif ch == "r":
                self.toggle_ref()
            elif ch == "h":
                self.show_panel = not self.show_panel

    # ---------------------------------------------------------------- screens
    def draw(self):
        scr, st, u = self.screen, self.state, self.u
        now = pygame.time.get_ticks()
        if st == "fixate" and now - self.t_state >= self.fix_dur:
            self.go("flash")
            st = "flash"
        if st == "flash" and now - self.t_state >= self.flash_ms:
            self.go("respond")
            st = "respond"
        if st == "pv_fix" and now - self.t_state >= 1000:
            self.go("pv_flash")
            st = "pv_flash"
        if st == "pv_flash" and now - self.t_state >= self.flash_ms:
            self.go("dots")
            st = "dots"
        if st == "feedback" and now - self.t_state >= 2400:
            self.practice_done += 1
            if self.practice_done >= PRACTICE_TRIALS:
                self.go("ready")
                st = "ready"
            else:
                self.start_trial()
                st = "fixate"

        want_mouse = st not in ("fixate", "flash", "respond", "feedback", "pv_fix", "pv_flash")
        if st in ("demo_motion", "demo_scene"):
            want_mouse = self.show_panel              # hide the cursor while watching, unless the controls are open
        if want_mouse != self.mouse_shown:
            pygame.mouse.set_visible(want_mouse)
            pygame.event.set_grab(not want_mouse)     # keep the cursor on this screen during trials
            self.mouse_shown = want_mouse

        self.buttons = []
        H, W = self.H, self.W
        if st == "result":
            return self.draw_result()
        if st == "blindview":
            return self.draw_blind()
        if st.startswith("demo_"):
            return self.draw_demo()
        scr.fill(BG)

        if st == "welcome":
            self.text("Visual Field Mapper", self.f_title, int(H * 0.22))
            self.text("Find the blind spots and weak areas in your vision", self.f_head, int(H * 0.31), ACCENT)
            for i, ln in enumerate([
                "You'll stare at a cross while dots flash around it,",
                "then tell the app how many you saw CLEARLY.",
                "From your answers it draws a map of where your vision is strong and weak.",
                "",
                "Takes about 5-10 minutes per eye.",
            ]):
                self.text(ln, self.f_body, int(H * 0.43 + i * H * 0.05), WHITE if i < 3 else DIM)
            self.button_row(int(H * 0.76), [("Get started", self.go_setup, dict(primary=True)),
                                            ("Vision demo", self.open_demo_pick, {}),
                                            ("Quit", self.quit, {})], w=int(280 * u))
            self.text("A hobby tool, not a medical test.", self.f_small, int(H * 0.93), DIM)

        elif st == "setup":
            self.text("Quick setup", self.f_title, int(H * 0.09))
            self.text("Which eye are you testing?", self.f_head, int(H * 0.2))
            self.button_row(int(H * 0.28), [
                ("Left eye", lambda: setattr(self, "eye", "LEFT"), dict(toggled=self.eye == "LEFT")),
                ("Right eye", lambda: setattr(self, "eye", "RIGHT"), dict(toggled=self.eye == "RIGHT")),
            ], w=int(260 * u))
            other = "right" if self.eye == "LEFT" else "left"
            self.text(f"Cover your {other} eye (a hand or eye patch works).", self.f_small, int(H * 0.345), DIM)

            self.text("How long a test?", self.f_head, int(H * 0.43))
            self.button_row(int(H * 0.51), [
                (f"{n}  ({t})", (lambda i=i: setattr(self, "preset", i)), dict(toggled=self.preset == i))
                for i, (n, _, t) in enumerate(PRESETS)
            ], w=int(370 * u))

            self.text("Screen size (diagonal)", self.f_head, int(H * 0.60))
            self.stepper(int(H * 0.67), f'{self.diag:g}"',
                         lambda: self.adjust_diag(-0.5), lambda: self.adjust_diag(0.5))
            note, col = {
                "detected": ("Detected automatically from your monitor", (120, 220, 140)),
                "manual": ("Set by you", DIM),
            }.get(self.diag_source, ("Couldn't detect this automatically - please check your monitor's size", ACCENT))
            self.text(note, self.f_small, int(H * 0.708), col)
            self.text("Distance from your eyes to the screen", self.f_head, int(H * 0.762))
            self.stepper(int(H * 0.828), f"{self.dist:g} cm",
                         lambda: setattr(self, "dist", max(30, self.dist - 5)),
                         lambda: setattr(self, "dist", min(120, self.dist + 5)))
            self.text("Roughly an arm's length is about 60 cm. Used to measure the map in degrees.",
                      self.f_small, int(H * 0.875), DIM)
            self.button_row(int(H * 0.94), [("Back", lambda: self.go("welcome"), {}),
                                            ("Dot appearance", lambda: self.go("dots"), {}),
                                            ("Continue", self.confirm_setup, dict(primary=True))],
                            w=int(270 * u), h=int(68 * u))

        elif st == "howto":
            self.text("How it works", self.f_title, int(H * 0.11))
            cw, ch_ = int(W * 0.26), int(H * 0.38)
            gap = int(W * 0.03)
            x0 = (W - 3 * cw - 2 * gap) // 2
            top = int(H * 0.22)
            cards = [("1", "Stare at the cross", "and keep your eyes there the whole time."),
                     ("2", "Dots flash briefly", "Don't look at them.|Notice how many you see clearly."),
                     ("3", "Scroll, then click", "Wheel picks the number, left-click confirms.|Right-click if you blinked or looked away.")]
            for i, (num, head, sub) in enumerate(cards):
                r = pygame.Rect(x0 + i * (cw + gap), top, cw, ch_)
                pygame.draw.rect(scr, (24, 27, 36), r, border_radius=int(18 * u))
                pygame.draw.rect(scr, (70, 75, 90), r, 1, border_radius=int(18 * u))
                cx, cy = r.centerx, r.top + int(ch_ * 0.30)
                s = int(18 * u)
                if i < 2:
                    pygame.draw.line(scr, WHITE, (cx - s, cy), (cx + s, cy), 2)
                    pygame.draw.line(scr, WHITE, (cx, cy - s), (cx, cy + s), 2)
                if i == 1:
                    for dx, dy in ((-90, -45), (70, -30), (-50, 55), (100, 50)):
                        pygame.draw.circle(scr, WHITE, (cx + int(dx * u), cy + int(dy * u)), max(5, int(8 * u)))
                if i == 2:
                    mw, mh = int(54 * u), int(84 * u)
                    mr = pygame.Rect(0, 0, mw, mh)
                    mr.center = (cx - int(50 * u), cy)
                    pygame.draw.rect(scr, WHITE, mr, 2, border_radius=int(24 * u))
                    pygame.draw.line(scr, WHITE, (mr.left, mr.top + mh // 2.6), (mr.right - 1, mr.top + mh // 2.6), 2)
                    pygame.draw.rect(scr, (60, 130, 225), (mr.centerx - 4, mr.top + int(mh * 0.12), 8, int(mh * 0.2)),
                                     border_radius=4)
                    self.text("3", self.f_title, cy, ACCENT, cx + int(50 * u))
                self.text(f"{num}.  {head}", self.f_body, r.top + int(ch_ * 0.64), ACCENT, cx)
                for j, ln in enumerate(sub.split("|")):
                    self.text(ln, self.f_small, r.top + int(ch_ * (0.78 + 0.09 * j)), WHITE, cx)
            other = "right" if self.eye == "LEFT" else "left"
            self.text("Count only CLEAR dots: ones you could tell were dots. A faint glimmer, flicker or hunch doesn't count.",
                      self.f_body, int(H * 0.645), ACCENT)
            self.text(f"Cover your {other} eye now and sit about {self.dist:g} cm from the screen.",
                      self.f_head, int(H * 0.71))
            self.text("You'll start with a short practice round so you know what to expect.",
                      self.f_body, int(H * 0.77), DIM)
            self.button_row(int(H * 0.88), [("Back", lambda: self.go("setup"), {}),
                                            ("Skip practice", self.begin_test, {}),
                                            ("Try a practice round", self.start_practice, dict(primary=True))],
                            w=int(320 * u))

        elif st == "refine_intro":
            self.text("Refine the blind spots", self.f_title, int(H * 0.10))
            for cx, cy, r, col in ((110, 75, 62, (60, 230, 240)), (190, 75, 46, (255, 70, 210)),
                                   (255, 75, 32, (255, 230, 60)), (305, 75, 20, (255, 255, 255))):
                R = int(r * u)
                layer = pygame.Surface((2 * R, 2 * R), pygame.SRCALPHA)
                pygame.draw.circle(layer, (*col, 150), (R, R), R)
                scr.blit(layer, (W // 2 - int(210 * u) + int(cx * u) - R, int(H * 0.25) + int((cy - 75) * u) - R))
            if not self.refine_ok:
                self.text("No clear weak areas were found, so there is nothing to refine yet.", self.f_head, int(H * 0.50))
                self.text("Try 'More trials' on the results screen first.", self.f_body, int(H * 0.57), DIM)
                self.button_row(int(H * 0.80), [("Back", lambda: self.go("result"), dict(primary=True))], w=int(300 * u))
            else:
                other = "right" if self.eye == "LEFT" else "left"
                plan = "  >  ".join(f"{round(sc * 100)}% dots x {n}" for sc, n in REFINE_STAGES)
                for i, (ln, col) in enumerate([
                    ("Now we zoom in on the edges of your weak areas.", WHITE),
                    ("Dots shrink over three passes, and new dots overlap earlier ones at slightly shifted spots.", WHITE),
                    ("Each answer narrows down where the edge runs - like building a drawing from stacked layers.", WHITE),
                    ("Same as before: stare at the cross, scroll to the number of CLEAR dots, click.", WHITE),
                    ("", WHITE),
                    (f"{self.refine_target} trials  ({plan})  -  about {max(1, round(self.refine_target * 4 / 60))} min", ACCENT),
                    (f"Keep your {other} eye covered and sit at the same distance as before.", DIM),
                ]):
                    self.text(ln, self.f_body, int(H * 0.40 + i * H * 0.056), col)
                self.button_row(int(H * 0.86), [("Back", lambda: self.go("result"), {}),
                                                ("Start refining", self.start_refine, dict(primary=True))], w=int(320 * u))

        elif st == "dots":
            self.text("Dot appearance", self.f_title, int(H * 0.07))
            box = pygame.Rect(0, 0, int(W * 0.5), int(H * 0.2))
            box.center = (W // 2, int(H * 0.22))
            pygame.draw.rect(scr, (0, 0, 0), box)
            pygame.draw.rect(scr, (80, 85, 100), box, 1)
            c = (box.centerx, box.centery)
            pygame.draw.line(scr, WHITE, (c[0] - 14, c[1]), (c[0] + 14, c[1]), 2)
            pygame.draw.line(scr, WHITE, (c[0], c[1] - 14), (c[0], c[1] + 14), 2)
            key = (self.dot_scale, self.max_dots)
            if self.preview_key != key:
                self.new_preview_dots(box)
                self.preview_key = key
            for x, y in self.preview_dots:
                pygame.draw.circle(scr, self.dot_color, (int(x), int(y)), self.dot_radius)
            self.buttons.append((box, lambda b=box: self.new_preview_dots(b)))
            self.text(f"Preview with {self.max_dots} dots - click to reshuffle (in the real test they flash briefly)",
                      self.f_small, box.bottom + int(18 * u), DIM)

            self.text("Dot size", self.f_head, int(H * 0.395))
            self.stepper(int(H * 0.45), f"{self.dot_scale}%", lambda: self.adj_scale(-25), lambda: self.adj_scale(25))
            self.text("Flash duration", self.f_head, int(H * 0.52))
            self.stepper(int(H * 0.575), f"{self.flash_ms} ms", lambda: self.adj_flash(-50), lambda: self.adj_flash(50))
            self.text("Max dots per flash", self.f_head, int(H * 0.645))
            self.stepper(int(H * 0.70), f"{self.max_dots}", lambda: self.adj_max(-1), lambda: self.adj_max(1))
            self.text(f"Dot color: {DOT_COLORS[self.color_idx][0]}", self.f_head, int(H * 0.765))
            sw, gap = int(64 * u), int(22 * u)
            x0 = (W - (len(DOT_COLORS) * sw + (len(DOT_COLORS) - 1) * gap)) // 2
            for i, (_, col) in enumerate(DOT_COLORS):
                r = pygame.Rect(x0 + i * (sw + gap), int(H * 0.82) - sw // 2, sw, sw)
                pygame.draw.rect(scr, col, r, border_radius=int(14 * u))
                if i == self.color_idx:
                    pygame.draw.rect(scr, WHITE, r.inflate(int(12 * u), int(12 * u)), 3, border_radius=int(18 * u))
                self.buttons.append((r, (lambda i=i: self.set_color(i))))
            deg = 0.8 * self.dot_scale / 100.0
            self.text(f"Dots are {deg:.1f} degrees across; each flash shows 2 to {self.max_dots} dots (evenly random). "
                      f"More dots are harder to count - keep settings the same when comparing tests.",
                      self.f_small, int(H * 0.885), DIM)
            self.button_row(int(H * 0.945), [("Flash preview", self.start_preview, {}),
                                             ("Reset", self.reset_dots, {}),
                                             ("Done", lambda: self.go("setup"), dict(primary=True))],
                            w=int(270 * u), h=int(68 * u))

        elif st in ("fixate", "pv_fix"):
            self.draw_fixation(scr)

        elif st in ("pv_flash", "flash"):
            self.draw_fixation(scr)
            for x, y in self.cur_dots:
                pygame.draw.circle(scr, self.dot_color, (int(x), int(y)), self.flash_radius)

        elif st == "respond":
            cap = self.answer_cap
            self.text("How many CLEAR dots did you see?", self.f_head, int(H * 0.15))
            self.text("Count only dots you could clearly make out - faint glimmers don't count.",
                      self.f_small, int(H * 0.205), DIM)
            self.text(str(self.selected), self.f_huge, int(H * 0.46), ACCENT)
            ax, aw = W // 2, int(34 * u)
            for sign, y in ((-1, int(H * 0.27)), (1, int(H * 0.65))):
                pygame.draw.polygon(scr, (90, 95, 110), [(ax - aw, y - sign * aw // 2), (ax + aw, y - sign * aw // 2),
                                                         (ax, y + sign * aw // 2)] if sign > 0 else
                                    [(ax - aw, y + aw // 2), (ax + aw, y + aw // 2), (ax, y - aw // 2)])
            gap = int(52 * u)
            sx = W // 2 - int(cap * gap / 2)                  # only 0 .. highest possible answer
            for d in range(cap + 1):
                on = d == self.selected
                self.text(str(d), self.f_head if on else self.f_body, int(H * 0.73), ACCENT if on else (90, 95, 110),
                          sx + d * gap)
            if self.practice:
                self.text(f"Practice {self.practice_done + 1} of {PRACTICE_TRIALS}", self.f_body, int(H * 0.81), DIM)
            else:
                done, target = self.progress
                label = f"{done + 1} of {target}"
                if self.refining:
                    label = f"Refining, pass {self.refine_stage + 1} of {len(REFINE_STAGES)}   -   {label}"
                self.text(label, self.f_body, int(H * 0.81), DIM)
                self.progress_bar(int(H * 0.85), done / target)
            self.text("Scroll wheel = choose      Left-click = confirm      Right-click = discard (blinked / looked away)",
                      self.f_small, int(H * 0.94), DIM)

        elif st == "feedback":
            val, n = self.feedback
            ok = val == n
            self.text("Correct!" if ok else "Not quite", self.f_title, int(H * 0.40), (120, 220, 140) if ok else ACCENT)
            self.text(f"You said {val}. There were {n} dots.", self.f_head, int(H * 0.50))
            self.text("In the real test you won't get feedback.", self.f_body, int(H * 0.60), DIM)
            self.text("Remember: only count dots you saw clearly. A faint glimmer is not a clear dot.",
                      self.f_body, int(H * 0.67), ACCENT if val != n else DIM)

        elif st == "ready":
            self.text("Practice complete", self.f_title, int(H * 0.25))
            for i, ln in enumerate([
                "In the real test, some dots may simply be invisible to you - that's expected,",
                "and it's exactly what the map is looking for.",
                "Just report the dots you saw CLEARLY - a faint glimmer doesn't count. Keep your eyes on the cross.",
                "",
                f"{PRESETS[self.preset][0]} test: {self.target} rounds, with a short break every {BREAK_EVERY}.",
            ]):
                self.text(ln, self.f_body, int(H * 0.40 + i * H * 0.055), WHITE if i < 3 else DIM)
            self.button_row(int(H * 0.78), [("Practice again", self.start_practice, {}),
                                            ("Start the test", self.begin_test, dict(primary=True))],
                            w=int(320 * u))

        elif st == "rest":
            self.text("Nice work!", self.f_title, int(H * 0.30))
            done, target = self.progress
            self.text(f"{done} of {target} done", self.f_head, int(H * 0.41), ACCENT)
            self.progress_bar(int(H * 0.47), done / target)
            self.text("Rest your eyes for a moment. Blink a few times.", self.f_body, int(H * 0.56), WHITE)
            self.button_row(int(H * 0.72), [("Continue", self.resume, dict(primary=True))], w=int(300 * u))
            self.text("or press SPACE", self.f_small, int(H * 0.78), DIM)

        elif st == "menu":
            self.text("Paused", self.f_title, int(H * 0.28))
            items = [("Resume", self.resume, dict(primary=True))]
            if self.practice:
                items.append(("Skip practice", lambda: self.go("ready"), {}))
            elif self.refining:
                items.append(("Finish refining now", self.stop_refine, {}))
            elif self.done > 0:
                items.append(("Show my results now", self.finish, {}))
            items.append(("Quit", self.quit, {}))
            for i, (lbl, act, kw) in enumerate(items):
                self.button((W // 2 - int(200 * u), int(H * 0.42 + i * 110 * u), int(400 * u), int(80 * u)), lbl, act, **kw)

    @property
    def dot_color(self):
        return DOT_COLORS[self.color_idx][1]

    def adj_scale(self, d):
        self.dot_scale = min(400, max(50, self.dot_scale + d))
        self.apply_setup()
        self.save_settings()

    def adj_flash(self, d):
        self.flash_ms = min(1000, max(50, self.flash_ms + d))
        self.save_settings()

    def random_dots(self, n, rect, center, sep=None):
        """n random dots inside rect=(x0, y0, x1, y1), clear of the cross at `center`.
        Spacing shrinks a little if they won't all fit."""
        x0, y0, x1, y1 = rect
        sep = sep or max(2.6 * self.dot_radius, self.deg2px(2.0))
        clear = max(self.excl, 2 * self.dot_radius + 20)
        dots = []
        for _ in range(8):
            dots = []
            for _ in range(n):
                for _ in range(300):
                    x, y = random.uniform(x0, x1), random.uniform(y0, y1)
                    if math.hypot(x - center[0], y - center[1]) < clear:
                        continue
                    if any(math.hypot(x - a, y - b) < sep for a, b in dots):
                        continue
                    dots.append((x, y))
                    break
            if len(dots) == n:
                break
            sep *= 0.8
        return dots

    def new_preview_dots(self, box):
        pad = self.dot_radius + 4
        self.preview_dots = self.random_dots(self.max_dots, (box.left + pad, box.top + pad,
                                                             box.right - pad, box.bottom - pad), box.center)

    def adj_max(self, d):
        self.max_dots = min(MAX_DOTS_LIMIT, max(MIN_DOTS, self.max_dots + d))
        self.save_settings()

    def set_color(self, i):
        self.color_idx = i
        self.save_settings()

    def reset_dots(self):
        self.dot_scale, self.flash_ms, self.color_idx = DEFAULT_SCALE, DEFAULT_FLASH_MS, 0
        self.max_dots = DEFAULT_MAX_DOTS
        self.apply_setup()
        self.save_settings()

    def start_preview(self):
        self.apply_setup()
        m = self.margin
        self.cur_dots = self.random_dots(self.max_dots, (m, m, self.W - m, self.H - m),
                                         (self.fx, self.fy), self.min_sep)
        self.preview_key = None                      # reshuffle the static preview too
        self.flash_radius = self.dot_radius
        self.go("pv_fix")

    def adjust_diag(self, delta):
        self.diag = min(60, max(10, self.diag + delta))
        self.diag_manual, self.diag_source = True, "manual"

    def go_setup(self):
        self.go("setup")

    def draw_result(self):
        scr, u, H, W = self.screen, self.u, self.H, self.W
        scr.blit(self.render_map(self.show_points), (0, 0))
        if not self.show_panel:
            self.text("Press H to show the panel", self.f_small, H - int(24 * u), WHITE)
            return
        lines = list(self.summary)
        if self.saved_path:
            where = os.path.relpath(os.path.dirname(self.saved_path), os.path.dirname(OUT_DIR))
            lines.append((f"Saved in  {where}  (maps, masks, data)", DIM))
        line_h = int(self.H * 0.034)
        btn_h = int(64 * u)
        pad = int(20 * u)
        gap = int(14 * u)
        ph = pad * 3 + line_h * len(lines) + 2 * btn_h + gap
        panel = pygame.Surface((W, ph), pygame.SRCALPHA)
        panel.fill((8, 10, 16, 215))
        scr.blit(panel, (0, H - ph))
        y = H - ph + pad + line_h // 2
        for i, (s, col) in enumerate(lines):
            self.text(s, self.f_head if i == 0 else self.f_small, y, col, int(W * 0.05), left=True)
            y += line_h + (int(10 * u) if i == 0 else 0)
        row2 = H - pad - btn_h // 2
        row1 = row2 - btn_h - gap
        bw = int(W * 0.2)
        self.button_row(row1, [
            ("Test other eye", self.test_other_eye, dict(primary=True)),
            ("Refine again" if self.refined else "Refine blind spots", self.refine_intro, {}),
            ("Blind-spot dots", self.blind_view, {}),
            ("Hide points" if self.show_points else "Show points",
             lambda: setattr(self, "show_points", not self.show_points), {}),
        ], w=bw, h=btn_h, gap=gap)
        self.button_row(row2, [
            ("More trials", self.more_trials, {}),
            ("Vision demo", self.demo_from_session, {}),
            ("Results folder", self.open_folder, {}),
            ("Quit", self.quit, {}),
        ], w=bw, h=btn_h, gap=gap)

    def handle_event(self, ev):
        if ev.type == pygame.QUIT:
            self.quit()
        elif ev.type == pygame.KEYDOWN:
            self.on_key(ev)
        elif ev.type == pygame.MOUSEWHEEL and self.state == "respond":
            self.wheel_acc += getattr(ev, "precise_y", ev.y)      # smooth touchpads send fractions
            steps = int(self.wheel_acc)
            if steps:
                self.wheel_acc -= steps
                self.selected = max(0, min(self.answer_cap, self.selected + steps))
        elif ev.type == pygame.MOUSEBUTTONDOWN:
            if self.state in ("pv_fix", "pv_flash"):
                self.go("dots")
            elif self.state == "respond":
                if pygame.time.get_ticks() - self.t_state < 300:
                    return                                         # ignore accidental double-clicks
                if ev.button == 1:
                    self.answer(self.selected)
                elif ev.button == 3:
                    self.answer(0, discard=True)
            elif ev.button == 1:
                for rect, action in self.buttons:
                    if rect.collidepoint(ev.pos):
                        action()
                        break

    def run(self):
        clock = pygame.time.Clock()
        while True:
            for ev in pygame.event.get():
                self.handle_event(ev)
            self.draw()
            pygame.display.flip()
            clock.tick(120)


if __name__ == "__main__":
    App(windowed="--windowed" in sys.argv).run()
