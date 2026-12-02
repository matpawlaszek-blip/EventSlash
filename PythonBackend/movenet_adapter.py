import cv2
import numpy as np
import torch
from numba import njit
from pycore.moveenet import init, MoveNet, Task
from pycore.moveenet.config import cfg as base_cfg
from pycore.moveenet.visualization.visualization import add_skeleton


@njit
def update_eros_inplace(surface, xs, ys, kernel_rad, decay):
    h, w = surface.shape
    for i in range(xs.shape[0]):
        x = int(xs[i])
        y = int(ys[i])
        if x < 0 or x >= w or y < 0 or y >= h:
            continue
        x0 = x - kernel_rad if x > kernel_rad else 0
        x1 = x + kernel_rad + 1 if x + kernel_rad + 1 < w else w
        y0 = y - kernel_rad if y > kernel_rad else 0
        y1 = y + kernel_rad + 1 if y + kernel_rad + 1 < h else h
        for yy in range(y0, y1):
            for xx in range(x0, x1):
                surface[yy, xx] *= decay
        surface[y, x] = 255.0


class ErosSurface:
    def __init__(self, width, height, kernel_size=7, decay=0.3):
        self.width = int(width)
        self.height = int(height)
        self.kernel_rad = int(kernel_size) // 2
        self.decay = np.float32(decay)
        self.surface = np.zeros((self.height, self.width), dtype=np.float32)

    def update(self, events):
        if events.size > 0:
            update_eros_inplace(
                self.surface,
                events["x"],
                events["y"],
                self.kernel_rad,
                self.decay,
            )
        return self.surface.astype(np.uint8)


class MoveEnetAdapter:
    def __init__(
        self,
        width,
        height,
        ckpt_path,
        min_speed=155.0,
        min_conf=0.25,
        duel_mode=False,
        wrist_indices=(7, 8),
        eros_kernel=7,
        gauss_kernel=7,
    ):
        self.width = int(width)
        self.height = int(height)
        self.min_speed = float(min_speed)
        self.min_conf = float(min_conf)
        self.duel_mode = bool(duel_mode)
        self.wrist_indices = tuple(wrist_indices)
        self.gauss_kernel = int(gauss_kernel) | 1

        self.cfg = dict(base_cfg)
        self.cfg["gpu"] = torch.cuda.is_available()
        self.cfg["GPU_ID"] = "0"
        self.cfg["cfg_verbose"] = False
        self.cfg["ckpt"] = ckpt_path

        init(self.cfg)
        self.model = MoveNet(
            num_classes=self.cfg["num_classes"],
            width_mult=self.cfg["width_mult"],
            mode="train",
        )
        self.run_task = Task(self.cfg, self.model)
        self.run_task.modelLoad(ckpt_path)

        self.eros = ErosSurface(self.width, self.height, kernel_size=eros_kernel, decay=0.3)
        self.prev_wrists = {}
        self.frame_idx = 0
        self.last_skeletons = []

    def _infer_roi(self, eros_img, roi_x0, roi_x1, player_id, dt):
        crop = eros_img[:, roi_x0:roi_x1]
        with torch.no_grad():
            pre = self.run_task.predict_online(crop)

        joints = np.asarray(pre["joints"], dtype=np.float32).reshape(-1, 2)
        confs = np.asarray(pre["confidence"], dtype=np.float32).reshape(-1)
        joints[:, 0] += float(roi_x0)
        self.last_skeletons.append((player_id, joints, confs))

        clusters = []
        w_f = float(self.width)
        h_f = float(self.height)

        for joint_idx in self.wrist_indices:
            if joint_idx >= joints.shape[0]:
                continue
            conf = float(confs[joint_idx])
            key = (player_id, joint_idx)
            if conf < self.min_conf:
                self.prev_wrists.pop(key, None)
                continue

            px = float(joints[joint_idx, 0])
            py = float(joints[joint_idx, 1])

            prev = self.prev_wrists.get(key)
            if prev is not None and (self.frame_idx - prev[4]) <= 2:
                eff_dt = max(dt * (self.frame_idx - prev[4]), 1e-4)
                raw_vx = (px - prev[0]) / eff_dt
                raw_vy = (py - prev[1]) / eff_dt
                vx = 0.35 * prev[2] + 0.65 * raw_vx
                vy = 0.35 * prev[3] + 0.65 * raw_vy
            else:
                vx = 0.0
                vy = 0.0

            self.prev_wrists[key] = (px, py, vx, vy, self.frame_idx)
            speed = float(np.hypot(vx, vy))
            if speed < self.min_speed:
                continue

            u = float(np.clip(1.0 - (px / w_f), 0.0, 1.0))
            v = float(np.clip(1.0 - (py / h_f), 0.0, 1.0))
            vu = float(-vx / w_f)
            vv = float(-vy / h_f)
            intensity = float(np.clip(conf * (speed / 260.0), 0.25, 1.0))
            clusters.append((u, v, vu, vv, intensity, int(player_id)))

        return clusters

    def detect(self, events, dt):
        self.frame_idx += 1
        self.last_skeletons = []
        eros_u8 = self.eros.update(events)
        blurred = cv2.GaussianBlur(eros_u8, (self.gauss_kernel, self.gauss_kernel), 0)

        if not self.duel_mode:
            return self._infer_roi(blurred, 0, self.width, 0, dt)

        half = self.width // 2
        pad = int(self.width * 0.14)
        p1_x0, p1_x1 = max(0, half - pad), self.width
        p2_x0, p2_x1 = 0, min(self.width, half + pad)

        clusters = self._infer_roi(blurred, p1_x0, p1_x1, 1, dt)
        clusters.extend(self._infer_roi(blurred, p2_x0, p2_x1, 2, dt))
        clusters.sort(key=lambda item: (item[5], item[0]))
        return clusters

    def draw_debug(self, mirrored_frame):
        for player_id, joints, confs in self.last_skeletons:
            mir_joints = joints.copy()
            mir_joints[:, 0] = self.width - mir_joints[:, 0]
            output = np.concatenate((mir_joints, confs.reshape(-1, 1)), axis=1)
            line_color = (0, 210, 255) if player_id == 1 else (255, 80, 60)
            try:
                res = add_skeleton(mirrored_frame, output, line_color, True, normalised=False)
                if res is not None and res is not mirrored_frame:
                    mirrored_frame[:] = res
            except Exception:
                pass

            for j_idx in range(mir_joints.shape[0]):
                if float(confs[j_idx]) < self.min_conf:
                    continue
                mx = int(np.clip(mir_joints[j_idx, 0], 0, self.width - 1))
                py = int(np.clip(mir_joints[j_idx, 1], 0, self.height - 1))
                is_wrist = j_idx in self.wrist_indices
                color = (0, 230, 60) if is_wrist else (40, 120, 255)
                cv2.circle(mirrored_frame, (mx, py), 7 if is_wrist else 4, color, -1)
                cv2.putText(
                    mirrored_frame,
                    str(j_idx),
                    (mx + 6, py - 4),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.45,
                    color,
                    1,
                    cv2.LINE_AA,
                )