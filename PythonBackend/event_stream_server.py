import argparse
import heapq
import os
import socket
import struct
import sys
import time
import traceback
import cv2
import numpy as np
from metavision_core.event_io import EventsIterator
import metavision_sdk_cv as mv_cv

MAGIC = b"EVS2"
GRID_W = 32
GRID_H = 24

_WOOD_BG_CACHE = {}


def get_light_wood_bg(height, width):
    """
    Generates and caches a warm light-wood plank background (RGB24) of shape (height, width, 3)
    so the event camera feed appears on a light wooden board instead of a flat grey background.
    """
    key = (height, width)
    if key in _WOOD_BG_CACHE:
        return _WOOD_BG_CACHE[key]

    y = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None]
    x = np.linspace(0.0, 1.0, width, dtype=np.float32)[None, :]

    plank_pos = x * 8.0
    plank_idx = np.floor(plank_pos)
    plank_frac = plank_pos - plank_idx

    grain1 = np.sin(y * 38.0 + plank_idx * 1.9 + np.sin(x * 45.0 + plank_idx * 3.1) * 1.6) * 0.5 + 0.5
    grain2 = np.cos(y * 110.0 + x * 24.0 + plank_idx * 2.7) * 0.5 + 0.5
    knot_wave = np.sin(y * 14.0 + plank_idx * 4.2) * 0.5 + 0.5

    plank_tone = 0.94 + 0.10 * np.sin(plank_idx * 2.3 + 0.5)
    tone = (0.86 + 0.10 * grain1 + 0.05 * grain2 + 0.04 * knot_wave) * plank_tone

    seam_dist = np.minimum(plank_frac, 1.0 - plank_frac)
    seam_factor = np.clip(seam_dist / 0.022, 0.68, 1.0)
    tone = tone * seam_factor

    r = np.clip(218.0 * tone, 0, 255).astype(np.uint8)
    g = np.clip(178.0 * tone, 0, 255).astype(np.uint8)
    b = np.clip(124.0 * tone, 0, 255).astype(np.uint8)

    wood_bg = np.stack([r, g, b], axis=-1)
    _WOOD_BG_CACHE[key] = wood_bg
    return wood_bg


class DuelHandTrack:
    """
    Persistent kinematic hand track for 1v1 mode.
    Coordinates are in mirrored screen pixels (mx in [0, width], py in [0, height],
    where mx=0 is screen-left under Player 1 and mx=width is screen-right under Player 2).
    """

    def __init__(self, track_id, player_id, mx, py, vx, vy, intensity, score, lock_strength=1.0, outside_torso=True):
        self.track_id = track_id
        self.player_id = player_id  # 1 = Player 1 (Left/Cyan), 2 = Player 2 (Right/Red-Gold)
        self.mx = float(mx)
        self.py = float(py)
        self.vx = float(vx)
        self.vy = float(vy)
        self.intensity = float(intensity)
        self.score = float(score)
        self.lock_strength = float(lock_strength)
        # Signed topological ownership log-likelihood: < 0 => Player 1, > 0 => Player 2
        self.llr = (-1.0 if player_id == 1 else 1.0) * float(np.clip(lock_strength, 1.0, 8.0))
        self.age = 1
        self.missed = 0
        self.outside_frames = 1 if outside_torso else 0

    def predict(self, dt):
        if self.missed >= 4:
            # Parked / paused hand stays anchored where it stopped until it moves again
            return self.mx, self.py
        damp = 0.85 ** self.missed
        eff_dt = dt * (1 + self.missed)
        return self.mx + self.vx * damp * eff_dt, self.py + self.vy * damp * eff_dt


class DuelArenaTracker:
    """
    Two-player body, geodesic sleeve-bridge, shoulder-activity & 4-hand identity tracker for 1v1 Duel Mode:
      1. Peak-separated 2-player torso/hip tracking (min_body_sep >= 32% width) that never collapses both
         player anchors onto a single person when only one player is in frame or moving.
      2. Per-player shoulder/upper-body motion energy (excluding visiting opponent hands) so when only ONE
         player is moving their hands, both of their hands are guaranteed to belong to that single player.
      3. Motion-weighted 2D Geodesic Arm-Bridge Distance Transform from each player's shoulder along the
         continuous event sleeve/arm contour (plus moving-forearm vector), tracing cross-screen reaches all
         the way back to the true owner's shoulder even right in front of the opponent.
      4. Persistent identity locking + 0.9s parked-hand memory so pausing/reversing a hand on the opponent's
         side of the screen never flips hand ownership to the opponent.
    """

    _NEIGHBORS_8 = (
        (-1, 0, 1.0),
        (1, 0, 1.0),
        (0, -1, 1.0),
        (0, 1, 1.0),
        (-1, -1, 1.4142),
        (-1, 1, 1.4142),
        (1, -1, 1.4142),
        (1, 1, 1.4142),
    )

    def __init__(self, width, height):
        self.width = float(width)
        self.height = float(height)
        self.scale = max(0.75, float(width) / 640.0)
        self.gw = int(width) // 8
        self.gh = int(height) // 8
        self.gw2 = max(1, self.gw // 2)
        self.gh2 = max(1, self.gh // 2)

        # Player 1 starts on screen-left (~26% width), Player 2 on screen-right (~76% width)
        self.p1_x = self.width * 0.26
        self.p2_x = self.width * 0.76
        self.p1_vx = 0.0
        self.p2_vx = 0.0
        self.shoulder_y = self.height * 0.44

        # Slow-decaying lower-body silhouette EMA + 1.1s body presence EMA + short-term sleeve persistence (gh, gw)
        self.torso_ema = np.zeros((self.gh, self.gw), dtype=np.float32)
        self.body_presence_ema = np.zeros((self.gh, self.gw), dtype=np.float32)
        self.sleeve_fill_ema = np.zeros((self.gh, self.gw), dtype=np.float32)
        self.sleeve_fast_ema = np.zeros((self.gh, self.gw), dtype=np.float32)
        self.p1_shoulder_act = 0.0
        self.p2_shoulder_act = 0.0
        self.p1_has_body = False
        self.p2_has_body = False
        self.two_players_timer = 0
        self.dist_p1 = np.full((self.gh2, self.gw2), 200.0, dtype=np.float32)
        self.dist_p2 = np.full((self.gh2, self.gw2), 200.0, dtype=np.float32)
        self._geodesics_dirty = True

        self.tracks = []
        self._next_track_id = 1

        # Vertical row weights favoring lower chest, waist, and hips (planted under each player)
        row_idx = np.arange(self.gh, dtype=np.float32)
        norm_y = row_idx / max(1.0, float(self.gh - 1))
        self.body_row_weights = np.clip((norm_y - 0.34) / 0.55, 0.0, 1.0) ** 1.35

    def _run_shoulder_geodesic_fast(self, step_cost, blk_torso, blk_fill, blk_fast, anchor_mx, is_left_player):
        """
        Pure-NumPy vectorized 8-neighbor Bellman-Ford geodesic distance transform on the 30x40 grid (~0.12ms!).
        Seeds ONLY on persistent torso silhouette (blk_torso, which excludes fast visiting opponent hands!)
        across the full inner reaching shoulder socket so a cross-screen opponent hand NEVER seeds dist=0 on top of itself!
        """
        s = self.scale
        gh2, gw2 = self.gh2, self.gw2
        padded = np.full((gh2 + 2, gw2 + 2), 1e5, dtype=np.float32)
        dist = padded[1:-1, 1:-1]

        # Cover both outer shoulder and wide reaching inner shoulder toward the center of the arena
        if is_left_player:
            sx0 = max(0, int((anchor_mx - 42.0 * s) // 16))
            sx1 = min(gw2, int((anchor_mx + 96.0 * s) // 16) + 1)
        else:
            sx0 = max(0, int((anchor_mx - 96.0 * s) // 16))
            sx1 = min(gw2, int((anchor_mx + 42.0 * s) // 16) + 1)

        sy0 = max(0, int((self.height * 0.22) // 16))
        sy1 = min(gh2, int((self.height * 0.66) // 16) + 1)

        sub_t = blk_torso[sy0:sy1, sx0:sx1]
        sub_f = blk_fill[sy0:sy1, sx0:sx1]
        sub_fa = blk_fast[sy0:sy1, sx0:sx1]

        # Require persistent non-slash torso presence (sub_t >= 1.2) so a fast opponent hand flying through
        # this player's chest (where sub_t is masked to ~0) NEVER seeds this player's shoulder!
        seed_mask = sub_t >= 1.2
        if seed_mask.any():
            seed_vals = np.where(
                (sub_t >= 3.0) & ((sub_fa >= 1.5) | (sub_f >= 6.0)),
                0.0,
                np.where(sub_t >= 2.2, 4.0, 9.0),
            ).astype(np.float32)
            dist[sy0:sy1, sx0:sx1] = np.where(seed_mask, seed_vals, 1e5)
        else:
            cy = min(gh2 - 1, max(0, int((self.height * 0.46) // 16)))
            cx = min(gw2 - 1, max(0, int(anchor_mx // 16)))
            dist[cy, cx] = 52.0

        c_orth = step_cost
        c_diag = step_cost * np.float32(1.4142)
        n_iters = max(28, int(gw2 * 0.78))
        for _ in range(n_iters):
            best_orth = np.minimum(
                np.minimum(padded[:-2, 1:-1], padded[2:, 1:-1]),
                np.minimum(padded[1:-1, :-2], padded[1:-1, 2:]),
            ) + c_orth
            best_diag = np.minimum(
                np.minimum(padded[:-2, :-2], padded[:-2, 2:]),
                np.minimum(padded[2:, :-2], padded[2:, 2:]),
            ) + c_diag
            np.minimum(dist, np.minimum(best_orth, best_diag), out=dist)

        return dist.copy()

    def _ensure_geodesics_computed(self):
        if not self._geodesics_dirty:
            return
        h_even, w_even = self.gh2 * 2, self.gw2 * 2
        blk_torso = self.torso_ema[:h_even, :w_even].reshape(self.gh2, 2, self.gw2, 2).max(axis=(1, 3))
        blk_fill = self.sleeve_fill_ema[:h_even, :w_even].reshape(self.gh2, 2, self.gw2, 2).max(axis=(1, 3))
        blk_fast = self.sleeve_fast_ema[:h_even, :w_even].reshape(self.gh2, 2, self.gw2, 2).sum(axis=(1, 3))
        blk_fill_dil = cv2.dilate(blk_fill, np.ones((3, 3), dtype=np.uint8))

        step_cost = np.where(
            (blk_fast >= 2.2) | ((blk_fill >= 7.0) & (blk_fast >= 0.6)),
            1.0,
            np.where(
                blk_fill >= 2.8,
                2.4,
                np.where(blk_fill_dil >= 2.2, 5.2, 18.0),
            ),
        ).astype(np.float32)

        p1_left = self.p1_x <= self.p2_x
        self.dist_p1 = self._run_shoulder_geodesic_fast(step_cost, blk_torso, blk_fill, blk_fast, self.p1_x, p1_left)
        self.dist_p2 = self._run_shoulder_geodesic_fast(step_cost, blk_torso, blk_fill, blk_fast, self.p2_x, not p1_left)
        self._geodesics_dirty = False

    def update_players(
        self,
        cell_fill_mirrored,
        cell_thick_mirrored,
        cell_fast_mirrored,
        fast5_mirrored,
        req_fast,
        dt,
        body_centers_mirrored=None,
    ):
        s = self.scale
        # 1. Update lower-body EMA & non-ghosting player presence EMA (masking out fast slashing hands!)
        body_obs = np.where(fast5_mirrored >= req_fast * 1.35, 0.0, np.minimum(cell_fill_mirrored, 24.0))
        self.torso_ema = 0.91 * self.torso_ema + 0.09 * body_obs
        self.body_presence_ema = 0.94 * self.body_presence_ema + 0.06 * (body_obs >= 2.5).astype(np.float32)

        # Short-term (~66ms) full-silhouette & motion corridor persistence for continuous sleeve-bridge tracing
        self.sleeve_fill_ema = np.maximum(cell_fill_mirrored, 0.72 * self.sleeve_fill_ema)
        self.sleeve_fast_ema = np.maximum(cell_fast_mirrored, 0.68 * self.sleeve_fast_ema)

        col_mass = (self.torso_ema * self.body_row_weights[:, None]).sum(axis=0)
        if body_centers_mirrored:
            col_coords = (np.arange(self.gw, dtype=np.float32) + 0.5) * 8.0
            for bc_mx in body_centers_mirrored:
                col_mass = col_mass + 5.0 * np.exp(-0.5 * ((col_coords - bc_mx) / (26.0 * s)) ** 2)

        # Smooth with a torso-width (~104px) kernel so peaks sit dead-center on each player's spine (never outer sleeve!)
        k_smooth = max(9, int(round(13.0 * s)) | 1)
        col_mass = cv2.boxFilter(col_mass[None, :], ddepth=-1, ksize=(1, k_smooth), normalize=True)[0]
        col_x = (np.arange(self.gw, dtype=np.float32) + 0.5) * 8.0

        min_body_sep = 215.0 * s
        min_sep_cols = max(20, int(round(min_body_sep / 8.0)))

        p1_pred = float(np.clip(self.p1_x + self.p1_vx * dt * 0.5, self.width * 0.16, self.width * 0.81))
        p2_pred = float(np.clip(self.p2_x + self.p2_vx * dt * 0.5, self.width * 0.19, self.width * 0.82))

        idx_a = int(np.argmax(col_mass))
        val_a = float(col_mass[idx_a])

        def local_centroid(pk_idx):
            r_cols = max(6, int(round(9.0 * s)))
            i0 = max(0, pk_idx - r_cols)
            i1 = min(self.gw, pk_idx + r_cols + 1)
            w_slice = np.maximum(0.0, col_mass[i0:i1] - 0.6)
            w_tot = float(w_slice.sum())
            if w_tot > 1e-3:
                return float((col_x[i0:i1] * w_slice).sum() / w_tot), w_tot
            return float(col_x[pk_idx]), 0.0

        two_bodies_now = False
        if val_a >= 2.0:
            cx_a, wa = local_centroid(idx_a)
            suppressed = col_mass.copy()
            suppressed[max(0, idx_a - min_sep_cols) : min(self.gw, idx_a + min_sep_cols + 1)] = 0.0
            idx_b = int(np.argmax(suppressed))
            val_b = float(suppressed[idx_b])

            if val_b >= 2.2 and val_b >= 0.18 * val_a:
                two_bodies_now = True
                cx_b, wb = local_centroid(idx_b)
                cost_dir = abs(cx_a - p1_pred) + abs(cx_b - p2_pred)
                cost_swp = abs(cx_b - p1_pred) + abs(cx_a - p2_pred)
                order_pen_dir = 0.0 if cx_a <= cx_b else 32.0 * s
                order_pen_swp = 0.0 if cx_b <= cx_a else 32.0 * s
                if (cost_swp + order_pen_swp) < (cost_dir + order_pen_dir):
                    c1, w1_s, c2, w2_s = cx_b, wb, cx_a, wa
                else:
                    c1, w1_s, c2, w2_s = cx_a, wa, cx_b, wb

                a1 = 0.22 if w1_s >= 10.0 else 0.08
                a2 = 0.22 if w2_s >= 10.0 else 0.08
                new_p1 = float(np.clip((1.0 - a1) * self.p1_x + a1 * c1, self.width * 0.16, self.width * 0.81))
                new_p2 = float(np.clip((1.0 - a2) * self.p2_x + a2 * c2, self.width * 0.19, self.width * 0.82))
                self.p1_vx = 0.75 * self.p1_vx + 0.25 * ((new_p1 - self.p1_x) / max(dt, 1e-3))
                self.p2_vx = 0.75 * self.p2_vx + 0.25 * ((new_p2 - self.p2_x) / max(dt, 1e-3))
                self.p1_x = new_p1
                self.p2_x = new_p2
            else:
                if abs(cx_a - p1_pred) <= abs(cx_a - p2_pred):
                    new_p1 = float(np.clip(0.80 * self.p1_x + 0.20 * cx_a, self.width * 0.16, self.width * 0.81))
                    self.p1_vx = 0.75 * self.p1_vx + 0.25 * ((new_p1 - self.p1_x) / max(dt, 1e-3))
                    self.p1_x = new_p1
                    self.p2_vx *= 0.80
                    if abs(self.p2_x - self.p1_x) < min_body_sep:
                        self.p2_x = float(np.clip(self.p1_x + min_body_sep, self.width * 0.56, self.width * 0.82))
                else:
                    new_p2 = float(np.clip(0.80 * self.p2_x + 0.20 * cx_a, self.width * 0.19, self.width * 0.82))
                    self.p2_vx = 0.75 * self.p2_vx + 0.25 * ((new_p2 - self.p2_x) / max(dt, 1e-3))
                    self.p2_x = new_p2
                    self.p1_vx *= 0.80
                    if abs(self.p2_x - self.p1_x) < min_body_sep:
                        self.p1_x = float(np.clip(self.p2_x - min_body_sep, self.width * 0.16, self.width * 0.44))
        else:
            self.p1_vx *= 0.85
            self.p2_vx *= 0.85

        # 2. Confirm 2-player vs 1-player mode using SIMULTANEOUS 66ms torso silhouettes (immune to 1-player walking trails!)
        p1_c = int(self.p1_x // 8)
        p2_c = int(self.p2_x // 8)
        pres_hw = max(7, int(round((64.0 * s) / 8.0)))
        c1_0, c1_1 = max(0, p1_c - pres_hw), min(self.gw, p1_c + pres_hw + 1)
        c2_0, c2_1 = max(0, p2_c - pres_hw), min(self.gw, p2_c + pres_hw + 1)

        upper_r1 = int(self.gh * 0.38)
        torso_r0 = int(self.gh * 0.36)
        hip_r0 = int(self.gh * 0.54)
        live_u1 = int((self.sleeve_fill_ema[0:upper_r1, c1_0:c1_1] >= 3.0).sum())
        live_u2 = int((self.sleeve_fill_ema[0:upper_r1, c2_0:c2_1] >= 3.0).sum())
        live_t1 = int((self.sleeve_fill_ema[torso_r0 : self.gh, c1_0:c1_1] >= 3.0).sum())
        live_t2 = int((self.sleeve_fill_ema[torso_r0 : self.gh, c2_0:c2_1] >= 3.0).sum())
        live_h1 = int((self.sleeve_fill_ema[hip_r0 : self.gh, c1_0:c1_1] >= 3.0).sum())
        live_h2 = int((self.sleeve_fill_ema[hip_r0 : self.gh, c2_0:c2_1] >= 3.0).sum())

        # Both players must simultaneously exhibit upper-body/head + chest + hip silhouette at >= 205px separation
        # (prevents close-up 1-player two-hand waves from bottom edge from ever mimicking 2 separate bodies!)
        if (
            abs(self.p2_x - self.p1_x) >= 205.0 * s
            and live_u1 >= 14
            and live_u2 >= 14
            and live_t1 >= 34
            and live_t2 >= 34
            and live_h1 >= 12
            and live_h2 >= 12
        ):
            self.two_players_timer = 420  # Confirmed 2 players present (~7s latch across quiet moments!)
        elif self.two_players_timer > 0:
            self.two_players_timer -= 1

        if self.two_players_timer > 0:
            self.p1_has_body = True
            self.p2_has_body = True
        else:
            # Single-player in arena: lock all hands to whichever anchor holds the active body!
            pres1 = float(self.body_presence_ema[hip_r0 : self.gh, c1_0:c1_1].sum()) + 0.1 * live_t1
            pres2 = float(self.body_presence_ema[hip_r0 : self.gh, c2_0:c2_1].sum()) + 0.1 * live_t2
            if pres1 >= pres2:
                self.p1_has_body = True
                self.p2_has_body = False
            else:
                self.p1_has_body = False
                self.p2_has_body = True

        # Postural upper-torso/shoulder activity from body_obs (where fast visiting opponent hands are ALREADY masked out!)
        post_r0, post_r1 = int(self.gh * 0.26), int(self.gh * 0.82)
        inst_p1 = float(body_obs[post_r0:post_r1, c1_0:c1_1].sum())
        inst_p2 = float(body_obs[post_r0:post_r1, c2_0:c2_1].sum())

        self.p1_shoulder_act = max(inst_p1, 0.86 * self.p1_shoulder_act) if inst_p1 > self.p1_shoulder_act else (0.86 * self.p1_shoulder_act + 0.14 * inst_p1)
        self.p2_shoulder_act = max(inst_p2, 0.86 * self.p2_shoulder_act) if inst_p2 > self.p2_shoulder_act else (0.86 * self.p2_shoulder_act + 0.14 * inst_p2)

        self._geodesics_dirty = True

    def get_candidate_arm_features(self, mx_hand, py_hand):
        """
        Queries the motion-weighted shoulder geodesic distances (g1, g2) and proximal moving-forearm
        root coordinate (arm_root_mx, has_arm) on the un-cut mirrored sleeve persistence grid.
        """
        self._ensure_geodesics_computed()
        s = self.scale
        gx2 = int(np.clip(mx_hand // 16, 0, self.gw2 - 1))
        gy2 = int(np.clip(py_hand // 16, 0, self.gh2 - 1))
        g1 = float(self.dist_p1[gy2, gx2])
        g2 = float(self.dist_p2[gy2, gx2])

        # Compute proximal moving-forearm root in the 28..145 px annulus behind the hand
        hx = int(np.clip(mx_hand // 8, 0, self.gw - 1))
        hy = int(np.clip(py_hand // 8, 0, self.gh - 1))
        r_in = max(3, int(round((28.0 * s) / 8.0)))
        r_out = max(12, int(round((145.0 * s) / 8.0)))
        y0, y1 = max(0, hy - r_out), min(self.gh, hy + r_out + 1)
        x0, x1 = max(0, hx - r_out), min(self.gw, hx + r_out + 1)

        yy, xx = np.ogrid[y0:y1, x0:x1]
        d2 = (yy - hy) ** 2 + (xx - hx) ** 2
        annulus = (d2 >= r_in ** 2) & (d2 <= r_out ** 2)

        # Weight heavily by fast motion so a moving forearm crossing in front of a static body points along the moving arm!
        w_map = np.where(
            annulus,
            self.sleeve_fast_ema[y0:y1, x0:x1] * 3.5 + np.maximum(0.0, self.sleeve_fill_ema[y0:y1, x0:x1] - 2.0) * 0.35,
            0.0,
        )
        w_sum = float(w_map.sum())
        if w_sum >= 8.0:
            col_grid = (np.arange(x0, x1, dtype=np.float32) + 0.5) * 8.0
            forearm_cx = float((w_map.sum(axis=0) * col_grid).sum() / w_sum)
            forearm_dx = forearm_cx - mx_hand
            arm_root_mx = float(np.clip(mx_hand + 2.1 * forearm_dx, 0.0, self.width))
            return g1, g2, arm_root_mx, forearm_dx, True
        return g1, g2, mx_hand, 0.0, False

    def _corridor_sleeve_coverage(self, mx_hand, py_hand, shoulder_mx):
        """
        Samples a tight +-28px diagonal tube from (mx_hand, py_hand) to (shoulder_mx, sh_y)
        to measure unbroken sleeve continuity [0..1] without swallowing unrelated arms higher/lower in the frame!
        """
        s = self.scale
        c_hand = int(np.clip(mx_hand // 8, 0, self.gw - 1))
        c_sh = int(np.clip(shoulder_mx // 8, 0, self.gw - 1))
        span = abs(c_sh - c_hand)
        if span <= 3:
            return 1.0

        sh_y = min(self.height * 0.48, max(self.height * 0.20, py_hand * 0.45 + self.shoulder_y * 0.55))
        r_hand = float(py_hand) / 8.0
        r_sh = float(sh_y) / 8.0
        tube_r = max(3, int(round((28.0 * s) / 8.0)))

        cols = np.arange(min(c_hand, c_sh), max(c_hand, c_sh) + 1)
        denom = float(c_sh - c_hand) if c_sh != c_hand else 1.0
        hit = 0
        for cx in cols:
            t = (cx - c_hand) / denom
            ry = int(round(r_hand + t * (r_sh - r_hand)))
            y0 = max(0, ry - tube_r)
            y1 = min(self.gh, ry + tube_r + 1)
            if float(self.sleeve_fill_ema[y0:y1, cx].max(initial=0.0)) >= 2.2:
                hit += 1
        return float(hit) / float(len(cols))

    def _compute_owner_scores(self, cand):
        """
        Computes lower-is-better ownership cost (cost1, cost2) for Player 1 vs Player 2 using:
          1. Gap-Excess Shoulder Geodesic Resistance + Direct Horizontal Sleeve Corridor Coverage,
          2. Strict Inner-Corridor Distal-Tip Sleeve Law (never misfires on outer flanks!),
          3. Simultaneous 2-Player vs 1-Player physical presence & postural torso activity.
        """
        s = self.scale
        mx = cand["mx"]
        py = cand["py"]
        vx = cand["vx"]
        g1 = cand["g1"]
        g2 = cand["g2"]
        arm_mx = cand["arm_mx"]
        forearm_dx = cand.get("forearm_dx", 0.0)
        has_arm = cand["has_arm"]

        p1_left = self.p1_x <= self.p2_x
        sh1_x = self.p1_x + (34.0 * s if p1_left else -34.0 * s)
        sh2_x = self.p2_x + (-34.0 * s if p1_left else 34.0 * s)

        sl_blk_1 = max(0.0, float(np.hypot(mx - sh1_x, py - self.shoulder_y)) / 16.0 - 2.0)
        sl_blk_2 = max(0.0, float(np.hypot(mx - sh2_x, py - self.shoulder_y)) / 16.0 - 2.0)

        excess_g1 = max(0.0, g1 - 1.08 * sl_blk_1)
        excess_g2 = max(0.0, g2 - 1.08 * sl_blk_2)

        cov1 = self._corridor_sleeve_coverage(mx, py, sh1_x)
        cov2 = self._corridor_sleeve_coverage(mx, py, sh2_x)
        cand["cov1"] = cov1
        cand["cov2"] = cov2

        # Empty-wood gap penalty combines 2D geodesic excess + diagonal-tube continuity
        gap_c1 = excess_g1 * 18.0 * s + (1.0 - cov1) * 160.0 * s + g1 * 2.0 * s
        gap_c2 = excess_g2 * 18.0 * s + (1.0 - cov2) * 160.0 * s + g2 * 2.0 * s

        d1_arm = abs(arm_mx - self.p1_x)
        d2_arm = abs(arm_mx - self.p2_x)

        origin_mx = float(np.clip(mx - vx * 0.12, 0.0, self.width))
        d1_orig = abs(origin_mx - self.p1_x)
        d2_orig = abs(origin_mx - self.p2_x)

        if has_arm:
            cost1 = 0.58 * gap_c1 + 0.28 * d1_arm + 0.14 * d1_orig
            cost2 = 0.58 * gap_c2 + 0.28 * d2_arm + 0.14 * d2_orig
        else:
            cost1 = 0.68 * gap_c1 + 0.32 * d1_orig
            cost2 = 0.68 * gap_c2 + 0.32 * d2_orig

        # Strict Inner-Arena Cross-Corridor Sleeve Law:
        mid_x = 0.5 * (self.p1_x + self.p2_x)
        cand["cross_bridge_to_2"] = False
        cand["cross_bridge_to_1"] = False

        if has_arm:
            if p1_left:
                if (
                    self.p1_x - 38.0 * s <= mx <= mid_x + 30.0 * s
                    and forearm_dx >= 13.0 * s
                    and cov2 >= 0.76
                    and excess_g2 <= 15.0
                ):
                    cost2 -= 250.0 * s
                    cand["cross_bridge_to_2"] = True
                elif (
                    mid_x - 30.0 * s <= mx <= self.p2_x + 18.0 * s
                    and forearm_dx <= -13.0 * s
                    and cov1 >= 0.76
                    and excess_g1 <= 15.0
                ):
                    cost1 -= 250.0 * s
                    cand["cross_bridge_to_1"] = True
            else:
                if (
                    mid_x - 30.0 * s <= mx <= self.p1_x + 38.0 * s
                    and forearm_dx <= -13.0 * s
                    and cov2 >= 0.76
                    and excess_g2 <= 15.0
                ):
                    cost2 -= 250.0 * s
                    cand["cross_bridge_to_2"] = True
                elif (
                    self.p2_x - 18.0 * s <= mx <= mid_x + 30.0 * s
                    and forearm_dx >= 13.0 * s
                    and cov1 >= 0.76
                    and excess_g1 <= 15.0
                ):
                    cost1 -= 250.0 * s
                    cand["cross_bridge_to_1"] = True

        cand["excess_g1"] = excess_g1
        cand["excess_g2"] = excess_g2

        # Physical Player Presence & Postural Activity Gates:
        if self.p2_has_body and not self.p1_has_body:
            cost1 += 900.0 * s
        elif self.p1_has_body and not self.p2_has_body:
            cost2 += 900.0 * s
        else:
            act1, act2 = self.p1_shoulder_act, self.p2_shoulder_act
            if act1 < max(28.0, 0.08 * act2):
                cost1 += 320.0 * s
            elif act1 < 0.20 * act2:
                cost1 += 85.0 * s

            if act2 < max(28.0, 0.08 * act1):
                cost2 += 320.0 * s
            elif act2 < 0.20 * act1:
                cost2 += 85.0 * s

        return cost1, cost2

    @staticmethod
    def _are_opposing_slashes(vx1, vy1, vx2, vy2):
        spd1 = float(np.hypot(vx1, vy1))
        spd2 = float(np.hypot(vx2, vy2))
        if spd1 < 180.0 or spd2 < 180.0:
            return False
        return (vx1 * vx2 + vy1 * vy2) < (-0.25 * spd1 * spd2)

    def _solve_bipartite(self, sub_tracks, filtered, used_cnd_mask, s):
        n_sub = len(sub_tracks)
        n_cnd = len(filtered)
        if n_sub == 0 or n_cnd == 0:
            return []

        INF = 1e6
        cost_mat = np.full((n_sub, n_cnd), INF, dtype=np.float32)

        for si, (ti, trk) in enumerate(sub_tracks):
            pred_x, pred_y = trk.predict(1.0 / 60.0)
            gate = ((135.0 + trk.missed * 24.0) if trk.missed <= 3 else 110.0) * s
            for ci, c in enumerate(filtered):
                if used_cnd_mask & (1 << ci):
                    continue
                pos_d = float(np.hypot(c["mx"] - pred_x, c["py"] - pred_y))
                if pos_d > gate:
                    continue

                vel_d = (
                    float(np.hypot(c["vx"] - trk.vx, c["vy"] - trk.vy)) * 0.042 * s
                    if trk.missed <= 2
                    else 16.0 * s
                )
                own_cost = c["cost1"] if trk.player_id == 1 else c["cost2"]
                opp_cost = c["cost2"] if trk.player_id == 1 else c["cost1"]

                # Dormant cross-screen tracks cannot steal a candidate that is strongly arm-bridged to the opponent!
                if trk.missed >= 4 and (opp_cost + 50.0 * s < own_cost):
                    continue

                arm_pen = 0.0
                if opp_cost + 55.0 * s < own_cost:
                    arm_pen = (14.0 if abs(trk.llr) >= 4.0 else 48.0) * s
                elif own_cost + 40.0 * s < opp_cost:
                    arm_pen = -14.0 * s

                age_bonus = -min(12.0, trk.age * 1.6) * s
                cost_mat[si, ci] = pos_d + vel_d + arm_pen + age_bonus

        best_pairs = []
        best_score = [0.0]
        match_reward = 240.0 * s

        def solve(si, used_m, cur_pairs, cur_val):
            if si == n_sub:
                if cur_val < best_score[0]:
                    best_score[0] = cur_val
                    best_pairs[:] = cur_pairs[:]
                return
            solve(si + 1, used_m, cur_pairs, cur_val)
            for ci in range(n_cnd):
                if not (used_m & (1 << ci)):
                    c_val = float(cost_mat[si, ci])
                    if c_val < INF * 0.5:
                        cur_pairs.append((sub_tracks[si][0], ci))
                        solve(si + 1, used_m | (1 << ci), cur_pairs, cur_val + (c_val - match_reward))
                        cur_pairs.pop()

        solve(0, used_cnd_mask, [], 0.0)
        return best_pairs

    def match_and_update(self, duel_candidates, dt):
        """
        Two-stage matching:
          Stage 1: Match LIVE / active tracks (missed <= 3) first so dormant tracks NEVER hijack a moving hand!
          Stage 2: Match parked extended cross-screen tracks (missed >= 4) ONLY to remaining unmatched candidates!
        """
        s = self.scale
        elbow_sep = 130.0 * s
        clash_sep = 20.0 * s

        duel_candidates.sort(key=lambda c: c["score"], reverse=True)
        filtered = []
        for c in duel_candidates:
            too_close = False
            for f in filtered:
                spatial_d = float(np.hypot(c["mx"] - f["mx"], c["py"] - f["py"]))
                opposing = self._are_opposing_slashes(c["vx"], c["vy"], f["vx"], f["vy"])
                min_sep = clash_sep if opposing else elbow_sep
                if spatial_d < min_sep:
                    too_close = True
                    break
            if too_close:
                continue
            c1_own, c2_own = self._compute_owner_scores(c)
            c["cost1"] = c1_own
            c["cost2"] = c2_own
            filtered.append(c)
            if len(filtered) >= 6:
                break

        active_sub = [(ti, t) for ti, t in enumerate(self.tracks) if t.missed <= 3]
        dormant_sub = [(ti, t) for ti, t in enumerate(self.tracks) if t.missed >= 4]

        # Stage 1: Active hands ALWAYS get priority!
        pairs_stage1 = self._solve_bipartite(active_sub, filtered, 0, s)
        used_mask = 0
        for _, ci in pairs_stage1:
            used_mask |= 1 << ci

        # Stage 2: Parked cross-screen hands wake up ONLY on remaining unmatched candidates
        pairs_stage2 = self._solve_bipartite(dormant_sub, filtered, used_mask, s)
        best_pairs = pairs_stage1 + pairs_stage2

        matched_trk = set()
        matched_cnd = set()
        mid_x = 0.5 * (self.p1_x + self.p2_x)
        p1_left = self.p1_x <= self.p2_x

        for ti, ci in best_pairs:
            matched_trk.add(ti)
            matched_cnd.add(ci)
            trk = self.tracks[ti]
            c = filtered[ci]

            was_dormant = trk.missed >= 4
            trk.mx = float(c["mx"])
            trk.py = float(c["py"])
            trk.vx = float(c["vx"]) if was_dormant else (0.30 * trk.vx + 0.70 * c["vx"])
            trk.vy = float(c["vy"]) if was_dormant else (0.30 * trk.vy + 0.70 * c["vy"])
            trk.intensity = c["intensity"]
            trk.score = c["score"]
            trk.age += 1
            trk.missed = 0
            if c.get("outside_torso", True):
                trk.outside_frames = min(30, trk.outside_frames + 1)

            # Update topological ownership log-likelihood (llr < 0 => P1, llr > 0 => P2):
            # - Mere Euclidean position on the opponent's half NEVER flips an established cross-screen hand!
            # - ONLY real topological arm-bridge evidence (cross_bridge or empty-wood gap disconnection) updates llr!
            if self.p2_has_body and not self.p1_has_body:
                trk.llr = 10.0
            elif self.p1_has_body and not self.p2_has_body:
                trk.llr = -10.0
            else:
                eg1, eg2 = c["excess_g1"], c["excess_g2"]
                cov1, cov2 = c["cov1"], c["cov2"]
                if c["cross_bridge_to_2"] or (cov2 >= 0.80 and cov1 <= 0.48 and eg1 >= 10.0):
                    # Unmistakable sleeve tube to Player 2 (or clear empty-wood break to P1 + solid arm to P2!)
                    trk.llr = float(np.clip(max(trk.llr + 7.5, 2.5), -10.0, 10.0))
                elif c["cross_bridge_to_1"] or (cov1 >= 0.80 and cov2 <= 0.48 and eg2 >= 10.0):
                    # Unmistakable sleeve tube to Player 1 (or clear empty-wood break to P2 + solid arm to P1!)
                    trk.llr = float(np.clip(min(trk.llr - 7.5, -2.5), -10.0, 10.0))
                else:
                    # Incremental home-side isolation (requires BOTH broken straight-line tube cov < 0.45 AND broken 2D geodesic eg >= 15!)
                    on_p1_home = (trk.mx < mid_x - 15.0 * s) if p1_left else (trk.mx > mid_x + 15.0 * s)
                    on_p2_home = (trk.mx > mid_x + 15.0 * s) if p1_left else (trk.mx < mid_x - 15.0 * s)
                    if on_p1_home and cov2 < 0.45 and eg2 >= 15.0:
                        trk.llr = float(np.clip(trk.llr - 5.5, -10.0, 10.0))
                    elif on_p2_home and cov1 < 0.45 and eg1 >= 15.0:
                        trk.llr = float(np.clip(trk.llr + 5.5, -10.0, 10.0))
                    elif trk.player_id == 1 and on_p1_home and eg1 <= 10.0:
                        trk.llr = float(np.clip(trk.llr - 1.5, -10.0, 10.0))
                    elif trk.player_id == 2 and on_p2_home and eg2 <= 10.0:
                        trk.llr = float(np.clip(trk.llr + 1.5, -10.0, 10.0))

            trk.player_id = 1 if trk.llr <= 0.0 else 2
            trk.lock_strength = max(1.2, abs(trk.llr))

        # Count live hands per player right now
        live_counts = {1: 0, 2: 0}
        for ti in matched_trk:
            live_counts[self.tracks[ti].player_id] += 1

        # Age unmatched tracks:
        # CRITICAL: NEVER keep long-dormant tracks on a player's OWN home side (where they would act as landmines
        # hijacking the opponent's cross-screen slashes!). ONLY keep extended cross-screen hands parked up to 42 frames!
        surviving_tracks = []
        for ti, trk in enumerate(self.tracks):
            if ti in matched_trk:
                surviving_tracks.append(trk)
            else:
                trk.missed += 1
                is_extended_on_opp_side = (
                    (trk.mx >= mid_x - 20.0 * s) if (trk.player_id == 1 and p1_left) else
                    (trk.mx <= mid_x + 20.0 * s) if (trk.player_id == 2 and p1_left) else
                    (trk.mx <= mid_x + 20.0 * s) if (trk.player_id == 1 and not p1_left) else
                    (trk.mx >= mid_x - 20.0 * s)
                )
                max_keep = 42 if (is_extended_on_opp_side and abs(trk.llr) >= 3.0 and trk.age >= 3) else 4
                if live_counts[trk.player_id] >= 2 and trk.missed >= 2:
                    continue
                if trk.missed <= max_keep:
                    if trk.missed <= 3:
                        trk.mx = float(np.clip(trk.mx + trk.vx * dt * 0.75, 0.0, self.width))
                        trk.py = float(np.clip(trk.py + trk.vy * dt * 0.75, 0.0, self.height))
                        trk.vx *= 0.75
                        trk.vy *= 0.75
                    else:
                        trk.vx = 0.0
                        trk.vy = 0.0
                    surviving_tracks.append(trk)

        self.tracks = surviving_tracks

        # Spawn new tracks for unmatched candidates using Geodesic + Forearm + Body-Presence ownership!
        p1_is_active = (self.p1_has_body or not self.p2_has_body) and (
            self.p1_shoulder_act >= max(24.0, 0.08 * self.p2_shoulder_act) or not self.p2_has_body
        )
        p2_is_active = (self.p2_has_body or not self.p1_has_body) and (
            self.p2_shoulder_act >= max(24.0, 0.08 * self.p1_shoulder_act) or not self.p1_has_body
        )
        if not p1_is_active and not p2_is_active:
            p1_is_active = self.p1_has_body or (not self.p2_has_body)
            p2_is_active = self.p2_has_body or (not self.p1_has_body)

        for ci, c in enumerate(filtered):
            if ci in matched_cnd:
                continue
            if len(self.tracks) >= 8:
                break

            cost1, cost2 = c["cost1"], c["cost2"]
            pid = 1 if cost1 <= cost2 else 2

            # Never assign a new hand to a motionless/absent player!
            if pid == 1 and not p1_is_active and p2_is_active:
                pid = 2
            elif pid == 2 and not p2_is_active and p1_is_active:
                pid = 1

            # Anatomical 2-LIVE-hands-per-player cap:
            if live_counts[pid] >= 2:
                other_pid = 2 if pid == 1 else 1
                other_active = p2_is_active if other_pid == 2 else p1_is_active
                other_cost = cost2 if other_pid == 2 else cost1
                own_cost = cost1 if pid == 1 else cost2
                # Only assign to the other player if the other player is ACTUALLY moving AND plausible;
                # otherwise discard this excess 3rd peak on the active player!
                if other_active and live_counts[other_pid] < 2 and (other_cost < own_cost + 95.0 * s):
                    pid = other_pid
                else:
                    continue

            margin = abs(cost2 - cost1)
            conf = float(np.clip(1.2 + margin / (55.0 * s), 1.2, 4.2))
            new_trk = DuelHandTrack(
                self._next_track_id,
                pid,
                c["mx"],
                c["py"],
                c["vx"],
                c["vy"],
                c["intensity"],
                c["score"],
                lock_strength=conf,
                outside_torso=c.get("outside_torso", True),
            )
            self._next_track_id += 1
            self.tracks.append(new_trk)
            live_counts[pid] += 1

        # Emit live (missed == 0) tracks, plus 1-2 frame crossover coasting ONLY when an established fast hand
        # is directly crossing over another currently live opposing hand.
        live_tracks = [t for t in self.tracks if t.missed == 0]
        active_now = list(live_tracks)
        for t in self.tracks:
            if 1 <= t.missed <= 2 and t.age >= 3 and np.hypot(t.vx, t.vy) >= 220.0:
                is_crossing_live_hand = any(
                    np.hypot(t.mx - lt.mx, t.py - lt.py) <= 55.0 * s
                    and self._are_opposing_slashes(t.vx, t.vy, lt.vx, lt.vy)
                    for lt in live_tracks
                )
                if is_crossing_live_hand:
                    active_now.append(t)

        active_now.sort(key=lambda t: (t.missed == 0, t.age >= 2, t.score), reverse=True)

        per_player_emitted = {1: 0, 2: 0}
        emitted = []
        for trk in active_now:
            if per_player_emitted[trk.player_id] >= 2:
                continue

            per_player_emitted[trk.player_id] += 1
            u = float(np.clip(trk.mx / self.width, 0.0, 1.0))
            v = float(np.clip(1.0 - (trk.py / self.height), 0.0, 1.0))
            vu = float(trk.vx / self.width)
            vv = float(-trk.vy / self.height)
            eff_int = float(trk.intensity * (0.85 ** trk.missed))
            emitted.append((u, v, vu, vv, eff_int, int(trk.player_id)))
            if len(emitted) >= 4:
                break

        emitted.sort(key=lambda item: (item[5], item[0]))
        return emitted


class MetavisionHandTracker:
    """
    Hand-only tracker built on Prophesee Metavision SDK CV algorithms (metavision_sdk_cv).
    Supports both Solo mode (1, 2, or unlimited hands) and 1v1 Duel Mode (4 hands across 2 tracked players).
    """

    def __init__(
        self,
        width,
        height,
        denoise=True,
        min_speed=155.0,
        min_thickness=260.0,
        max_hands=2,
        sway_filter=True,
        duel_mode=False,
    ):
        self.width = width
        self.height = height
        self.denoise = bool(denoise)
        self.min_speed = float(np.clip(min_speed, 50.0, 800.0))
        self.min_thickness = float(np.clip(min_thickness, 100.0, 600.0))
        self.duel_mode = bool(duel_mode)
        # In 1v1 duel mode, ignore user hand limit and track 4 hands (2 per player)
        if self.duel_mode:
            self.max_hands = 4
        else:
            self.max_hands = 0 if int(max_hands) <= 0 else int(max_hands)
        self.sway_filter = bool(sway_filter)

        self.gh = height // 8
        self.gw = width // 8

        # Native Metavision spatiotemporal noise filter (8ms window)
        self.activity_filter = mv_cv.ActivityNoiseFilterAlgorithm(width, height, 8000)
        self.filtered_buf = self.activity_filter.get_empty_output_buffer()

        # Native Metavision Sparse Optical Flow tuned for fast moving objects (hands/blades)
        self.flow_algo = mv_cv.SparseOpticalFlowAlgorithm(
            width, height, mv_cv.SparseOpticalFlowConfigPreset.FastObjects
        )
        self.flow_buf = self.flow_algo.get_empty_output_buffer()

        # Full-body sway suppression state (Solo mode)
        self.body_sway_cooldown = 0
        self.torso_x_center = width * 0.5
        self.torso_half_w = 130.0
        self.cell_ema = np.zeros((self.gh, self.gw), dtype=np.float32)

        # Dedicated 2-player body & 4-hand tracker (1v1 Duel mode)
        self.duel_tracker = DuelArenaTracker(width, height) if self.duel_mode else None
        self.duel_sway_cooldown_cols = np.zeros(self.gw, dtype=np.int32)
        self.duel_body_centers_ema = []

    def process_slice(self, events, dt=0.016666):
        frame = get_light_wood_bg(self.height, self.width).copy()
        motion_grid = np.zeros((GRID_H, GRID_W), dtype=np.uint8)

        if events.size == 0:
            self.cell_ema *= 0.88
            if self.body_sway_cooldown > 0:
                self.body_sway_cooldown -= 1
            if self.duel_mode and self.duel_tracker is not None:
                self.duel_sway_cooldown_cols = np.maximum(0, self.duel_sway_cooldown_cols - 1)
                zeros = np.zeros((self.gh, self.gw), dtype=np.float32)
                self.duel_tracker.update_players(zeros, zeros, zeros, zeros, 65.0, dt)
                self.duel_tracker.match_and_update([], dt)
            frame_BottomUp = np.ascontiguousarray(np.flipud(frame))
            return frame_BottomUp, motion_grid, []

        # 1. Run Metavision ActivityNoiseFilterAlgorithm on raw event buffer
        self.activity_filter.process_events(events, self.filtered_buf)
        clean_evs = self.filtered_buf.numpy()
        render_evs = clean_evs if self.denoise else events

        h, w, gh, gw = self.height, self.width, self.gh, self.gw
        act = np.zeros((h, w), dtype=np.uint8)
        if clean_evs.size > 0:
            act[clean_evs["y"], clean_evs["x"]] = 1

        n3 = cv2.boxFilter(act, ddepth=cv2.CV_16U, ksize=(3, 3), normalize=False)

        # 2. Render visual frame on the light wooden background (horizontally mirrored for natural selfie view)
        if render_evs.size > 0:
            if self.denoise:
                x = clean_evs["x"]
                y = clean_evs["y"]
                p = clean_evs["p"].astype(bool)
                pol = np.zeros((h, w), dtype=np.uint8)
                pol[y[~p], x[~p]] = 1
                pol[y[p], x[p]] = 2

                n5 = cv2.boxFilter(act, ddepth=cv2.CV_16U, ksize=(5, 5), normalize=False)
                vis_mask = (act > 0) & (n3 >= 2) & (n5 >= 5)

                vis_mask_mirrored = np.fliplr(vis_mask)
                pol_mirrored = np.fliplr(pol)

                frame[vis_mask_mirrored & (pol_mirrored == 2)] = (255, 252, 240)
                frame[vis_mask_mirrored & (pol_mirrored == 1)] = (26, 14, 5)
            else:
                rx = (w - 1) - render_evs["x"]
                ry = render_evs["y"]
                rp = render_evs["p"].astype(bool)
                frame[ry[rp], rx[rp]] = (255, 252, 240)
                frame[ry[~rp], rx[~rp]] = (26, 14, 5)

        frame_BottomUp = np.ascontiguousarray(np.flipud(frame))

        # 3. Run Metavision SparseOpticalFlowAlgorithm on denoised events
        self.flow_algo.process_events(self.filtered_buf, self.flow_buf)
        fl = self.flow_buf.numpy()

        # 4. Compute 8x8 cell fill and 2D interior thickness (thick_px: >= 5 neighbors in 3x3)
        thick_px = ((act > 0) & (n3 >= 5)).astype(np.uint8)
        cell_fill = act[: gh * 8, : gw * 8].reshape(gh, 8, gw, 8).sum(axis=(1, 3)).astype(np.float32)
        cell_thick = thick_px[: gh * 8, : gw * 8].reshape(gh, 8, gw, 8).sum(axis=(1, 3)).astype(np.float32)

        sil_mask = cell_fill >= 4.0
        dense_mask = cell_fill >= 15.0
        tot_sil = int(sil_mask.sum())
        tot_dense = int(dense_mask.sum())

        # Thresholds scaled from user settings
        thick_ratio = self.min_thickness / 260.0
        speed_ratio = self.min_speed / 155.0
        req_dense = float(np.clip(12.0 * thick_ratio, 6.0, 22.0))
        req_thick = self.min_thickness
        req_fast = float(np.clip(65.0 * (0.65 * thick_ratio + 0.35 * speed_ratio), 25.0, 140.0))

        # 5. Bin fast optical flow events into the 8x8 cell grid
        event_speed_cutoff = max(55.0, self.min_speed * (135.0 / 155.0))
        cell_fast = np.zeros((gh, gw), dtype=np.float32)
        cell_vx = np.zeros((gh, gw), dtype=np.float32)
        cell_vy = np.zeros((gh, gw), dtype=np.float32)
        if fl.size > 0:
            sp = np.hypot(fl["vx"], fl["vy"])
            ok = (
                (sp >= event_speed_cutoff)
                & (fl["x"] >= 0)
                & (fl["x"] < gw * 8)
                & (fl["y"] >= 0)
                & (fl["y"] < gh * 8)
            )
            fx = fl["x"][ok] // 8
            fy = fl["y"][ok] // 8
            np.add.at(cell_fast, (fy, fx), 1.0)
            np.add.at(cell_vx, (fy, fx), fl["vx"][ok])
            np.add.at(cell_vy, (fy, fx), fl["vy"][ok])

        dense5 = cv2.boxFilter(dense_mask.astype(np.float32), ddepth=-1, ksize=(5, 5), normalize=False)
        thick5 = cv2.boxFilter(cell_thick, ddepth=-1, ksize=(5, 5), normalize=False)
        fast5 = cv2.boxFilter(cell_fast, ddepth=-1, ksize=(5, 5), normalize=False)
        vx5 = cv2.boxFilter(cell_vx, ddepth=-1, ksize=(5, 5), normalize=False)
        vy5 = cv2.boxFilter(cell_vy, ddepth=-1, ksize=(5, 5), normalize=False)

        self.cell_ema = 0.85 * self.cell_ema + 0.15 * cell_fill

        # ==================== PATH A: 1v1 DUEL MODE (2 PLAYERS, 4 HANDS, SOLO-PARITY HAND-ONLY FILTER) ====================
        if self.duel_mode and self.duel_tracker is not None:
            s_px = max(0.75, float(w) / 640.0)
            duel_torso_mask = np.zeros((gh, gw), dtype=bool)
            body_centers_raw = []
            body_centers_mir = []

            if self.sway_filter:
                # 1. Decay per-column sway cooldowns
                self.duel_sway_cooldown_cols = np.maximum(0, self.duel_sway_cooldown_cols - 1)

                # 2. Detect 1 or 2 upright bodies using the EXACT Solo-mode hip/chest/upper column criteria
                r_hip0, r_hip1 = int(gh * 0.76), gh
                r_chst0, r_chst1 = int(gh * 0.33), int(gh * 0.76)
                r_up0, r_up1 = 0, int(gh * 0.50)

                col_hip = sil_mask[r_hip0:r_hip1, :].sum(axis=0) >= 4
                col_chest = sil_mask[r_chst0:r_chst1, :].sum(axis=0) >= 6
                col_upper = sil_mask[r_up0:r_up1, :].sum(axis=0) >= 4

                k5 = np.ones((1, 5), dtype=np.uint8)
                hip_d = cv2.dilate(col_hip.astype(np.uint8)[None, :], k5)[0] > 0
                chest_d = cv2.dilate(col_chest.astype(np.uint8)[None, :], k5)[0] > 0
                upper_d = cv2.dilate(col_upper.astype(np.uint8)[None, :], np.ones((1, 9), dtype=np.uint8))[0] > 0

                # Bridge hollow-shirt ribcage contours (up to ~64px interior gap) so each player's torso forms one solid run
                k_bridge = np.ones((1, max(7, int(round(9.0 * s_px)))), dtype=np.uint8)
                both_hc = cv2.morphologyEx((hip_d & chest_d).astype(np.uint8)[None, :], cv2.MORPH_CLOSE, k_bridge)[0] > 0
                runs = []
                in_run = False
                r_start = 0
                for col_i in range(gw):
                    if both_hc[col_i] and not in_run:
                        in_run = True
                        r_start = col_i
                    elif not both_hc[col_i] and in_run:
                        in_run = False
                        runs.append((r_start, col_i - 1))
                if in_run:
                    runs.append((r_start, gw - 1))

                # Split extra-wide merged 2-player runs at the torso valley between the two players
                split_runs = []
                max_single_cols = max(34, int(round(40.0 * s_px)))
                for c0, c1 in runs:
                    if (c1 - c0 + 1) >= max_single_cols and (c1 - c0) >= 18:
                        col_load = sil_mask[r_chst0:gh, c0 + 7 : c1 - 6].sum(axis=0)
                        if col_load.size > 0:
                            valley = c0 + 7 + int(np.argmin(col_load))
                            split_runs.append((c0, valley - 1))
                            split_runs.append((valley + 1, c1))
                        else:
                            split_runs.append((c0, c1))
                    else:
                        split_runs.append((c0, c1))

                for tx0, tx1 in split_runs:
                    tw_cols = tx1 - tx0 + 1
                    z0 = max(0, tx0 - int(round(10.0 * s_px)))
                    z1 = min(gw, tx1 + int(round(10.0 * s_px)) + 1)
                    up_cols_cnt = int((both_hc[tx0 : tx1 + 1] & upper_d[tx0 : tx1 + 1]).sum())
                    up_sil_b = int(sil_mask[r_up0:r_up1, z0:z1].sum())
                    bot_sil_b = int(sil_mask[r_hip0:r_hip1, z0:z1].sum())
                    tot_sil_b = int(sil_mask[:, z0:z1].sum())
                    tot_dense_b = int(dense_mask[:, z0:z1].sum())

                    if tw_cols >= 15 and up_cols_cnt >= 8 and up_sil_b >= 75 and bot_sil_b >= 85:
                        cx_px = 0.5 * (tx0 + tx1 + 1) * 8.0
                        body_centers_raw.append(cx_px)
                        body_centers_mir.append(w - cx_px)

                # Update persistent body center memory (analogous to Solo mode's persistent self.torso_x_center)
                if body_centers_raw:
                    updated_ema = []
                    used_prev = set()
                    for bc in body_centers_raw:
                        best_pi = -1
                        best_d = 110.0 * s_px
                        for pi, prev_bc in enumerate(self.duel_body_centers_ema):
                            if pi not in used_prev and abs(bc - prev_bc) < best_d:
                                best_d = abs(bc - prev_bc)
                                best_pi = pi
                        if best_pi >= 0:
                            used_prev.add(best_pi)
                            updated_ema.append(0.6 * self.duel_body_centers_ema[best_pi] + 0.4 * bc)
                        else:
                            updated_ema.append(bc)
                    for pi, prev_bc in enumerate(self.duel_body_centers_ema):
                        if pi not in used_prev and len(updated_ema) < 2:
                            if all(abs(prev_bc - u_bc) >= 135.0 * s_px for u_bc in updated_ema):
                                updated_ema.append(prev_bc)
                    self.duel_body_centers_ema = updated_ema[:2]
                elif not self.duel_body_centers_ema:
                    self.duel_body_centers_ema = [w * 0.5]

                # Populate torso/head masks & per-player sway cooldowns for detected upright bodies
                for tx0, tx1 in split_runs:
                    tw_cols = tx1 - tx0 + 1
                    z0 = max(0, tx0 - int(round(10.0 * s_px)))
                    z1 = min(gw, tx1 + int(round(10.0 * s_px)) + 1)
                    up_cols_cnt = int((both_hc[tx0 : tx1 + 1] & upper_d[tx0 : tx1 + 1]).sum())
                    up_sil_b = int(sil_mask[r_up0:r_up1, z0:z1].sum())
                    bot_sil_b = int(sil_mask[r_hip0:r_hip1, z0:z1].sum())
                    tot_sil_b = int(sil_mask[:, z0:z1].sum())
                    tot_dense_b = int(dense_mask[:, z0:z1].sum())

                    if tw_cols >= 15 and up_cols_cnt >= 8 and up_sil_b >= 75 and bot_sil_b >= 85:
                        cx_px = 0.5 * (tx0 + tx1 + 1) * 8.0

                        pad_c = max(3, int(round(3.0 * s_px)))
                        b_mask = np.zeros((gh, gw), dtype=bool)
                        b_mask[int(gh * 0.26) : gh, max(0, tx0 - pad_c) : min(gw, tx1 + pad_c + 1)] = True
                        head_hw = 90.0 * s_px
                        hx0 = max(0, int((cx_px - head_hw) // 8))
                        hx1 = min(gw, int((cx_px + head_hw) // 8) + 1)
                        b_mask[0 : int(gh * 0.37), hx0:hx1] = True
                        duel_torso_mask |= b_mask

                        # Per-body heavy sway suppression scoped ONLY to torso/head columns (never muting extended arms!)
                        torso_sil_b = int(sil_mask[b_mask].sum())
                        outside_sil_b = tot_sil_b - torso_sil_b
                        is_heavy_sway_b = (
                            bot_sil_b >= 105
                            and ((tot_sil_b >= 650) or (tot_dense_b >= 335))
                            and outside_sil_b < max(145, torso_sil_b * 0.55)
                        )
                        sw_c0 = max(0, tx0 - pad_c)
                        sw_c1 = min(gw, tx1 + pad_c + 1)
                        if is_heavy_sway_b:
                            self.duel_sway_cooldown_cols[sw_c0:sw_c1] = 16
                        elif int(self.duel_sway_cooldown_cols[sw_c0:sw_c1].max(initial=0)) > 0:
                            if (
                                tw_cols >= 11
                                and tot_sil_b >= 220
                                and bot_sil_b >= 60
                                and outside_sil_b < max(120, torso_sil_b * 0.45)
                            ):
                                self.duel_sway_cooldown_cols[sw_c0:sw_c1] = np.maximum(
                                    self.duel_sway_cooldown_cols[sw_c0:sw_c1], 9
                                )
                            elif tot_sil_b >= 350 and bot_sil_b >= 85 and outside_sil_b < max(130, torso_sil_b * 0.45):
                                self.duel_sway_cooldown_cols[sw_c0:sw_c1] = np.maximum(
                                    self.duel_sway_cooldown_cols[sw_c0:sw_c1], 7
                                )
                    elif int(self.duel_sway_cooldown_cols[z0:z1].max(initial=0)) > 0 and tw_cols >= 11:
                        if tot_sil_b >= 220 and bot_sil_b >= 60:
                            self.duel_sway_cooldown_cols[tx0 : tx1 + 1] = np.maximum(
                                self.duel_sway_cooldown_cols[tx0 : tx1 + 1], 7
                            )
            else:
                self.duel_sway_cooldown_cols.fill(0)

            cell_fill_mir = np.fliplr(cell_fill)
            cell_thick_mir = np.fliplr(cell_thick)
            cell_fast_mir = np.fliplr(cell_fast)
            fast5_mir = np.fliplr(fast5)
            self.duel_tracker.update_players(
                cell_fill_mir, cell_thick_mir, cell_fast_mir, fast5_mir, req_fast, dt, body_centers_mir
            )

            # Build protective tracking halo around established moving hand tracks so hands crossing right in front
            # of the opponent's chest are NEVER erased by the opponent's torso/sway mask!
            yy_grid, xx_grid = np.ogrid[:gh, :gw]
            protected_halo = np.zeros((gh, gw), dtype=bool)
            halo_r = max(6, int(round((54.0 * s_px) / 8.0)))
            for trk in self.duel_tracker.tracks:
                if trk.missed <= 3 and trk.age >= 2 and trk.lock_strength >= 1.6 and trk.outside_frames >= 1:
                    pred_mx, pred_py = trk.predict(dt)
                    pred_raw_x = w - pred_mx
                    hx_c = int(pred_raw_x // 8)
                    hy_c = int(pred_py // 8)
                    protected_halo |= (yy_grid - hy_c) ** 2 + (xx_grid - hx_c) ** 2 <= halo_r ** 2

            valid_cell = cell_fill >= 6.0
            if self.sway_filter:
                if duel_torso_mask.any():
                    weak_torso = duel_torso_mask & (~protected_halo) & ((thick5 < 560.0) | (fast5 < 190.0) | (dense5 < 17.0))
                    valid_cell[weak_torso] = False

                sway_cols = self.duel_sway_cooldown_cols > 0
                if sway_cols.any():
                    sway_suppress = duel_torso_mask & sway_cols[None, :] & (~protected_halo)
                    valid_cell[sway_suppress] = False

            limb_mask = cv2.morphologyEx(valid_cell.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
            n_comp, labels, stats, _ = cv2.connectedComponentsWithStats(limb_mask, connectivity=8)

            duel_candidates = []
            split_w_px = int(round(300.0 * s_px))
            elbow_cells = max(15, int(round((128.0 * s_px) / 8.0)))

            for c in range(1, n_comp):
                area = int(stats[c, cv2.CC_STAT_AREA])
                if area < 10:
                    continue
                x0, _, cw, _, _ = stats[c]
                cmask = labels == c

                sub_masks = []
                if cw * 8 >= split_w_px:
                    mid_x = x0 + cw // 2
                    left_m = cmask.copy()
                    left_m[:, max(x0, mid_x - 4) :] = False
                    right_m = cmask.copy()
                    right_m[:, : min(x0 + cw, mid_x + 4)] = False
                    sub_masks.extend([left_m, right_m])
                else:
                    sub_masks.append(cmask)

                for sm in sub_masks:
                    if int(sm.sum()) < 8:
                        continue

                    score_map = np.where(sm, thick5 * np.sqrt(fast5 + 1.0), 0.0)
                    max_peaks = 2 if (cw * 8 >= int(round(180.0 * s_px))) else 1
                    first_peak_flow = None

                    for pk_idx in range(max_peaks):
                        if pk_idx > 0 and first_peak_flow is None:
                            break

                        by, bx = np.unravel_index(np.argmax(score_map), score_map.shape)
                        if score_map[by, bx] <= 0.0:
                            break

                        sup_r = max(8, int(round(8.0 * s_px))) if pk_idx == 0 else elbow_cells
                        score_map[(yy_grid - by) ** 2 + (xx_grid - bx) ** 2 <= sup_r ** 2] = 0.0

                        d_val = float(dense5[by, bx])
                        th_val = float(thick5[by, bx])
                        f_val = float(fast5[by, bx])

                        if d_val < req_dense or th_val < req_thick or f_val < req_fast:
                            continue

                        mvx = float(vx5[by, bx]) / max(f_val, 1.0)
                        mvy = float(vy5[by, bx]) / max(f_val, 1.0)
                        mspd = float(np.hypot(mvx, mvy))
                        if mspd < self.min_speed:
                            continue

                        px = (bx + 0.5) * 8.0
                        py = (by + 0.5) * 8.0

                        if first_peak_flow is not None:
                            px0, py0, mvx0, mvy0 = first_peak_flow
                            if np.hypot(px - px0, py - py0) < 130.0 * s_px:
                                if not DuelArenaTracker._are_opposing_slashes(-mvx, mvy, -mvx0, mvy0):
                                    continue

                        in_torso_zone = bool(duel_torso_mask[by, bx])
                        in_halo = bool(protected_halo[by, bx])
                        if self.sway_filter:
                            # 1. Strict Solo-mode torso/head gate for new detections; established cross-body hands in halo keep tracking!
                            if in_torso_zone:
                                if in_halo:
                                    if th_val < max(req_thick, 310.0) or f_val < max(req_fast, 90.0):
                                        continue
                                else:
                                    if th_val < 650.0 or f_val < 240.0 or d_val < 19.0:
                                        continue

                            # 2. Exact Solo-mode lower-hip / low-elbow rejection
                            if py >= h * 0.885 and (th_val < 600.0 or f_val < 220.0):
                                continue

                            # 3. Exact Solo-mode Nose / Face / Head rejection (unless an external hand halo is crossing overhead)
                            if py <= h * 0.36 and not in_halo:
                                by0, by1 = min(gh - 1, by + 4), min(gh, by + 22)
                                bx0, bx1 = max(0, bx - 6), min(gw, bx + 7)
                                below_sil = int(sil_mask[by0:by1, bx0:bx1].sum())
                                below_ema = float((self.cell_ema[by0:by1, bx0:bx1] >= 2.8).sum())
                                near_head = any(abs(px - bc) <= 100.0 * s_px for bc in self.duel_body_centers_ema)
                                if (below_sil >= 18 or (near_head and (below_sil >= 14 or below_ema >= 15.0))) and (
                                    th_val < 900.0 or f_val < 500.0
                                ):
                                    continue

                        if first_peak_flow is None:
                            first_peak_flow = (px, py, mvx, mvy)

                        mx_hand = w - px
                        g1, g2, arm_mx, forearm_dx, has_arm = self.duel_tracker.get_candidate_arm_features(mx_hand, py)

                        intensity = float(min(1.0, (th_val / 600.0) * (mspd / 200.0)))
                        score = th_val * np.sqrt(f_val) * (mspd / 200.0)
                        duel_candidates.append(
                            {
                                "score": score,
                                "mx": mx_hand,
                                "py": py,
                                "vx": -mvx,
                                "vy": mvy,
                                "g1": g1,
                                "g2": g2,
                                "arm_mx": arm_mx,
                                "forearm_dx": forearm_dx,
                                "has_arm": has_arm,
                                "intensity": intensity,
                                "outside_torso": (not in_torso_zone),
                            }
                        )

            clusters = self.duel_tracker.match_and_update(duel_candidates, dt)

            for u, v, _, _, intensity, _ in clusters:
                gx = int(np.clip(u * GRID_W, 0, GRID_W - 1))
                gy = int(np.clip(v * GRID_H, 0, GRID_H - 1))
                val = int(np.clip(intensity * 255.0, 110.0, 255.0))
                motion_grid[max(0, gy - 1) : min(GRID_H, gy + 2), max(0, gx - 1) : min(GRID_W, gx + 2)] = np.maximum(
                    motion_grid[max(0, gy - 1) : min(GRID_H, gy + 2), max(0, gx - 1) : min(GRID_W, gx + 2)], val
                )

            return frame_BottomUp, motion_grid, clusters

        # ==================== PATH B: SOLO MODE (1, 2, OR UNLIMITED HANDS) ====================
        torso_col_mask = np.zeros((gh, gw), dtype=bool)
        has_upright_torso = False

        if self.sway_filter:
            r_hip0, r_hip1 = int(gh * 0.76), gh
            r_chst0, r_chst1 = int(gh * 0.33), int(gh * 0.76)
            r_up0, r_up1 = 0, int(gh * 0.50)

            col_hip = sil_mask[r_hip0:r_hip1, :].sum(axis=0) >= 4
            col_chest = sil_mask[r_chst0:r_chst1, :].sum(axis=0) >= 6
            col_upper = sil_mask[r_up0:r_up1, :].sum(axis=0) >= 4

            k5 = np.ones((1, 5), dtype=np.uint8)
            hip_d = cv2.dilate(col_hip.astype(np.uint8)[None, :], k5)[0] > 0
            chest_d = cv2.dilate(col_chest.astype(np.uint8)[None, :], k5)[0] > 0
            upper_d = cv2.dilate(col_upper.astype(np.uint8)[None, :], np.ones((1, 9), dtype=np.uint8))[0] > 0

            torso_cols = np.where(hip_d & chest_d)[0]
            upright_cols = np.where(hip_d & chest_d & upper_d)[0]
            upper_sil = int(sil_mask[r_up0:r_up1, :].sum())
            bottom_base_sil = int(sil_mask[r_hip0:r_hip1, :].sum())

            if torso_cols.size >= 14 and upright_cols.size >= 8 and upper_sil >= 75 and bottom_base_sil >= 85:
                tx0, tx1 = int(torso_cols[0]), int(torso_cols[-1])
                tw_cols = tx1 - tx0 + 1
                if tw_cols >= 15:
                    has_upright_torso = True
                    cx_px = 0.5 * (tx0 + tx1 + 1) * 8.0
                    self.torso_x_center = 0.6 * self.torso_x_center + 0.4 * cx_px
                    self.torso_half_w = float(np.clip(tw_cols * 4.0 + 16.0, 110.0, 165.0))
                    torso_col_mask[int(gh * 0.26) : gh, max(0, tx0 - 3) : min(gw, tx1 + 4)] = True
                    hx0 = max(0, int((self.torso_x_center - 90.0) // 8))
                    hx1 = min(gw, int((self.torso_x_center + 90.0) // 8) + 1)
                    torso_col_mask[0 : int(gh * 0.37), hx0:hx1] = True

            torso_sil = int(sil_mask[torso_col_mask].sum()) if has_upright_torso else 0
            outside_sil = tot_sil - torso_sil

            is_heavy_body_sway = has_upright_torso and bottom_base_sil >= 105 and (
                (tot_sil >= 650) or (tot_dense >= 335)
            )

            if is_heavy_body_sway:
                self.body_sway_cooldown = 18
            elif self.body_sway_cooldown > 0:
                if (
                    torso_cols.size >= 11
                    and tot_sil >= 240
                    and bottom_base_sil >= 65
                    and outside_sil < max(130, torso_sil * 0.45)
                ):
                    self.body_sway_cooldown = max(self.body_sway_cooldown - 1, 10)
                elif tot_sil >= 380 and bottom_base_sil >= 95:
                    self.body_sway_cooldown = max(self.body_sway_cooldown - 1, 8)
                else:
                    self.body_sway_cooldown -= 1
        else:
            self.body_sway_cooldown = 0

        if self.body_sway_cooldown > 0:
            return frame_BottomUp, motion_grid, []

        valid_cell = cell_fill >= 6.0
        if has_upright_torso:
            weak_torso = torso_col_mask & ((thick5 < 560.0) | (fast5 < 190.0) | (dense5 < 17.0))
            valid_cell[weak_torso] = False

        limb_mask = valid_cell.astype(np.uint8)
        limb_mask = cv2.morphologyEx(limb_mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))

        n_comp, labels, stats, _ = cv2.connectedComponentsWithStats(limb_mask, connectivity=8)

        candidates = []
        for c in range(1, n_comp):
            area = int(stats[c, cv2.CC_STAT_AREA])
            if area < 10:
                continue
            x0, y0, cw, ch, _ = stats[c]
            cmask = labels == c

            sub_masks = []
            if cw * 8 >= 300:
                mid_x = x0 + cw // 2
                left_m = cmask.copy()
                left_m[:, max(x0, mid_x - 4) :] = False
                right_m = cmask.copy()
                right_m[:, : min(x0 + cw, mid_x + 4)] = False
                sub_masks.extend([left_m, right_m])
            else:
                sub_masks.append(cmask)

            for sm in sub_masks:
                if int(sm.sum()) < 8:
                    continue

                score_map = np.where(sm, thick5 * np.sqrt(fast5 + 1.0), 0.0)
                max_peaks = 1 if self.max_hands in (1, 2) else max(1, (cw * 8) // 130)

                for _ in range(max_peaks):
                    by, bx = np.unravel_index(np.argmax(score_map), score_map.shape)
                    if score_map[by, bx] <= 0.0:
                        break

                    if max_peaks > 1:
                        yy, xx = np.ogrid[:gh, :gw]
                        score_map[(yy - by) ** 2 + (xx - bx) ** 2 <= 16 ** 2] = 0.0

                    d_val = float(dense5[by, bx])
                    th_val = float(thick5[by, bx])
                    f_val = float(fast5[by, bx])

                    if d_val < req_dense or th_val < req_thick or f_val < req_fast:
                        continue

                    mvx = float(vx5[by, bx]) / max(f_val, 1.0)
                    mvy = float(vy5[by, bx]) / max(f_val, 1.0)
                    mspd = float(np.hypot(mvx, mvy))
                    if mspd < self.min_speed:
                        continue

                    px = (bx + 0.5) * 8.0
                    py = (by + 0.5) * 8.0

                    if self.sway_filter:
                        if has_upright_torso and torso_col_mask[by, bx]:
                            if th_val < 650.0 or f_val < 240.0 or d_val < 19.0:
                                continue

                        if py >= h * 0.885 and (th_val < 600.0 or f_val < 220.0):
                            continue

                        if py <= h * 0.325 and abs(px - self.torso_x_center) <= 95.0:
                            below_sil = int(
                                sil_mask[
                                    min(gh - 1, by + 4) : min(gh, by + 22),
                                    max(0, bx - 6) : min(gw, bx + 7),
                                ].sum()
                            )
                            if below_sil >= 18 and (th_val < 900.0 or f_val < 500.0):
                                continue

                    u = float(np.clip(1.0 - (px / w), 0.0, 1.0))
                    v = float(np.clip(1.0 - (py / h), 0.0, 1.0))
                    vu = float(-mvx / w)
                    vv = float(-mvy / h)
                    intensity = float(min(1.0, (th_val / 600.0) * (mspd / 200.0)))
                    score = th_val * np.sqrt(f_val) * (mspd / 200.0)
                    candidates.append((score, px, py, u, v, vu, vv, intensity))

        candidates.sort(key=lambda item: item[0], reverse=True)
        selected = []
        for cand in candidates:
            _, px, py, u, v, vu, vv, intensity = cand
            if any(np.hypot(px - sx, py - sy) < 130.0 for sx, sy, *_ in selected):
                continue
            selected.append((px, py, u, v, vu, vv, intensity))
            if self.max_hands > 0 and len(selected) >= self.max_hands:
                break

        selected.sort(key=lambda item: item[2])
        clusters = [(u, v, vu, vv, intensity, 0) for _, _, u, v, vu, vv, intensity in selected]

        for u, v, _, _, intensity, _ in clusters:
            gx = int(np.clip(u * GRID_W, 0, GRID_W - 1))
            gy = int(np.clip(v * GRID_H, 0, GRID_H - 1))
            val = int(np.clip(intensity * 255.0, 110.0, 255.0))
            y0 = max(0, gy - 1)
            y1 = min(GRID_H, gy + 2)
            x0 = max(0, gx - 1)
            x1 = min(GRID_W, gx + 2)
            motion_grid[y0:y1, x0:x1] = np.maximum(motion_grid[y0:y1, x0:x1], val)

        return frame_BottomUp, motion_grid, clusters


def send_all(sock, data):
    view = memoryview(data)
    total = 0
    while total < len(data):
        sent = sock.send(view[total:])
        if sent == 0:
            raise ConnectionError("Socket connection broken")
        total += sent


def open_events_iterator_with_fallback(mode, raw_file, delta_t):
    """
    Opens EventsIterator for 'live', 'raw', or 'duel' (1v1).
    In 'duel' mode, prefers the Live Event Camera if attached, and seamlessly falls back
    to the configured .raw recording if no physical camera is plugged in.
    """
    if mode in ("live", "duel"):
        try:
            it = EventsIterator(input_path="", delta_t=delta_t)
            h, w = it.get_size()
            return it, w, h, True
        except Exception as live_exc:
            if mode == "live":
                raise
            print(
                f"[EventSlash Server] No live camera detected for 1v1 duel ({live_exc}); "
                f"falling back to RAW file '{raw_file}'.",
                flush=True,
            )

    it = EventsIterator(input_path=raw_file, delta_t=delta_t)
    h, w = it.get_size()
    return it, w, h, False


def stream_to_client(conn, mode, raw_file, delta_t, denoise, min_speed, min_thickness, max_hands, sway_filter, duel_mode):
    dt_sec = delta_t / 1_000_000.0
    tracker = None

    while True:
        try:
            iterator, width, height, is_live_source = open_events_iterator_with_fallback(mode, raw_file, delta_t)
        except Exception as exc:
            print(f"[EventSlash Server] Error opening EventsIterator (mode={mode}, file='{raw_file}'): {exc}", flush=True)
            time.sleep(0.5)
            break

        if tracker is None or tracker.width != width or tracker.height != height:
            tracker = MetavisionHandTracker(
                width,
                height,
                denoise=denoise,
                min_speed=min_speed,
                min_thickness=min_thickness,
                max_hands=4 if duel_mode else max_hands,
                sway_filter=sway_filter,
                duel_mode=duel_mode,
            )

        print(
            f"[EventSlash Server] Streaming mode={mode} (live_hw={is_live_source}, {width}x{height}) | "
            f"duel_1v1={duel_mode}, max_hands={tracker.max_hands}, "
            f"min_speed={min_speed:.0f}px/s, min_thickness={min_thickness:.0f}",
            flush=True,
        )

        frame_interval = dt_sec
        next_frame_time = time.perf_counter()

        for events in iterator:
            frame_rgb, motion_grid, clusters = tracker.process_slice(events, dt=dt_sec)

            frame_bytes = frame_rgb.tobytes()
            grid_bytes = motion_grid.tobytes()

            cluster_count = len(clusters)
            header = struct.pack(
                "<4sHHHHHi",
                MAGIC,
                width,
                height,
                GRID_W,
                GRID_H,
                cluster_count,
                len(frame_bytes),
            )

            cluster_buf = bytearray()
            for u, v, vu, vv, intensity, player_id in clusters:
                cluster_buf += struct.pack("<5fi", u, v, vu, vv, intensity, int(player_id))

            packet = header + bytes(cluster_buf) + grid_bytes + frame_bytes
            send_all(conn, packet)

            if not is_live_source:
                next_frame_time += frame_interval
                sleep_dur = next_frame_time - time.perf_counter()
                if sleep_dur > 0:
                    time.sleep(sleep_dur)
                else:
                    next_frame_time = time.perf_counter()

        if is_live_source:
            break
        print("[EventSlash Server] RAW file finished, looping from start...", flush=True)


def main():
    parser = argparse.ArgumentParser(description="EventSlash Metavision TCP Stream Server")
    parser.add_argument("--mode", choices=["live", "raw", "duel"], default="raw")
    parser.add_argument("--file", default="raw_recordings/recording_2026-10-14_11-42-46.raw")
    parser.add_argument("--port", type=int, default=5055)
    parser.add_argument("--delta-t", type=int, default=16666)
    parser.add_argument("--denoise", type=int, default=1, help="1 to filter isolated noise pixels from frame, 0 for raw")
    parser.add_argument("--min-speed", type=float, default=155.0, help="Minimum hand speed in px/s required to register")
    parser.add_argument("--min-thickness", type=float, default=260.0, help="Minimum 2D hand thickness score required")
    parser.add_argument("--max-hands", type=int, default=2, help="Maximum simultaneous hands tracked (1, 2, 4, or 0 for unlimited)")
    parser.add_argument("--sway-filter", type=int, default=1, help="1 to suppress full-body sway & torso/head, 0 to disable")
    parser.add_argument("--duel-mode", type=int, default=0, help="1 to enable 1v1 2-player 4-hand identity tracking")
    parser.add_argument("--once", action="store_true", help="Exit after first client disconnects")
    args = parser.parse_args()

    script_dir = os.path.dirname(os.path.abspath(__file__))
    os.chdir(script_dir)

    is_duel = bool(args.duel_mode) or (args.mode == "duel")

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", args.port))
    server.listen(2)
    print(
        f"[EventSlash Server] Listening on 127.0.0.1:{args.port} "
        f"(mode={args.mode}, duel_1v1={is_duel}, denoise={bool(args.denoise)})",
        flush=True,
    )

    try:
        while True:
            conn, addr = server.accept()
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            print(f"[EventSlash Server] Client connected from {addr}", flush=True)
            try:
                stream_to_client(
                    conn,
                    args.mode,
                    args.file,
                    args.delta_t,
                    bool(args.denoise),
                    args.min_speed,
                    args.min_thickness,
                    args.max_hands,
                    bool(args.sway_filter),
                    is_duel,
                )
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, ConnectionError):
                print("[EventSlash Server] Client disconnected.", flush=True)
            except Exception:
                traceback.print_exc()
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
            if args.once:
                break
    finally:
        server.close()


if __name__ == "__main__":
    main()
