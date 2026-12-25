import math

import numpy as np

from openpilot.cereal import car, log
from openpilot.common.constants import CV
from openpilot.common.params import Params
from openpilot.common.realtime import DT_CTRL

MIN_SPEED_ON = 1.0 * CV.KPH_TO_MS
MAX_SPEED_ON = 25.0 * CV.KPH_TO_MS
MAX_SPEED_OFF = 30.0 * CV.KPH_TO_MS
PAUSE_SPEED = 0.5 * CV.KPH_TO_MS
PAUSE_RESET_T = 20.0

K_PER_METER = 0.035
HANDOFF_FADE_RATE = 0.30
ABORT_FADE_RATE = 0.50

MIN_HANDOFF_DEG = 20.0
MODEL_CONFIRM_K = 0.05
MODEL_CONFIRM_T = 0.3
MODEL_STABLE_YSTD = 0.35
MODEL_STRAIGHT_MIN_DEG = 35.0
MODEL_STRAIGHT_TARGET_RATIO = 0.45
MODEL_STRAIGHT_K = 0.02
MODEL_STRAIGHT_YSTD = 0.40
MODEL_STRAIGHT_T = 0.25
MODEL_COUNTER_K = -0.015
MODEL_COUNTER_T = 0.15
STEER_UNWIND_MIN_TURN_DEG = 25.0
STEER_UNWIND_PEAK_DEG = 80.0
STEER_UNWIND_MAX_DEG = 50.0
STEER_UNWIND_MIN_DEG = 30.0
STEER_UNWIND_RATIO = 0.40
ABORT_ANGLE_DEG = 85.0
TIMEOUT_T = 8.0

TORQUE_ENGAGE = 150.0
TORQUE_ABORT = 150.0

NAV_TURN_INFO_LEFT = 1
NAV_TURN_INFO_RIGHT = 2
NAV_DIST_MIN = -15.0
NAV_DIST_MAX = 35.0
NAV_EXIT_MIN = -20.0
NAV_EXIT_MAX = 40.0
NAV_GEOM_DIST_MAX = 45.0

BASE_CURVATURE_MIN = 0.08
BASE_CURVATURE_MAX = 0.22
DEFAULT_BASE_CURVATURE = 0.15
DEFAULT_MAX_ASSIST_DEG = 60.0
DEFAULT_TARGET_DEG = 90.0
TURN_DESIRE_HOLD_T = 0.15

_NON_DRIVING_GEARS = (
  car.CarState.GearShifter.neutral,
  car.CarState.GearShifter.park,
  car.CarState.GearShifter.reverse,
  car.CarState.GearShifter.unknown,
)


def _wrap_deg(angle_deg: float) -> float:
  return (angle_deg + 180.0) % 360.0 - 180.0


def parse_navi_paths(navi_paths: str | None) -> list[tuple[float, float, float]]:
  if not navi_paths or not isinstance(navi_paths, str):
    return []
  points: list[tuple[float, float, float]] = []
  for item in navi_paths.split(";"):
    item = item.strip()
    if not item:
      continue
    parts = item.split(",")
    if len(parts) < 2:
      continue
    try:
      fwd = float(parts[0])
      right = float(parts[1])
      dist = float(parts[2]) if len(parts) >= 3 else 0.0
    except ValueError:
      continue
    if math.isfinite(fwd) and math.isfinite(right) and math.isfinite(dist):
      points.append((fwd, right, dist))
  return points


def estimate_nav_turn_geometry(
  navi_paths: str | None,
  direction: float,
  x_dist_to_turn: float,
  road_limit_kph: float,
  base_k: float,
) -> tuple[float, float, float | None]:
  """Estimate target curvature and safe max assist angle from Carrot Navi relative polyline.

  naviPaths points are encoded in vehicle-relative meters as (forward, right, dist)
  where right > 0 is RIGHT (+1 direction) and right < 0 is LEFT (-1 direction).
  """
  base_k = max(BASE_CURVATURE_MIN, min(BASE_CURVATURE_MAX, float(base_k)))
  fallback = (base_k, DEFAULT_MAX_ASSIST_DEG, None)

  if direction not in (-1.0, 1.0):
    return fallback
  if not math.isfinite(x_dist_to_turn) or not (NAV_DIST_MIN <= x_dist_to_turn <= NAV_GEOM_DIST_MAX):
    return fallback

  raw_points = parse_navi_paths(navi_paths)
  if len(raw_points) < 3:
    return fallback

  horizon_m = max(60.0, min(80.0, max(0.0, x_dist_to_turn) + 40.0))
  points: list[tuple[float, float, float]] = []
  cum_dist = 0.0
  for idx, (fwd, right, dist) in enumerate(raw_points):
    if idx > 0:
      pf, pr, _ = raw_points[idx - 1]
      cum_dist += math.hypot(fwd - pf, right - pr)
    eff_dist = dist if dist > 0.0 or idx == 0 else cum_dist
    if eff_dist <= horizon_m + 1e-3:
      points.append((fwd, right, eff_dist))

  if len(points) < 3:
    return fallback

  seg_angles: list[float] = []
  seg_start_dists: list[float] = []
  for i in range(len(points) - 1):
    df = points[i + 1][0] - points[i][0]
    dr = points[i + 1][1] - points[i][1]
    if math.hypot(df, dr) < 2.0:
      continue
    seg_angles.append(math.degrees(math.atan2(dr, df)))
    seg_start_dists.append(points[i][2])

  if len(seg_angles) < 2:
    return fallback

  # If the first segment already cuts across the corner in the turn direction,
  # the car is right at the vertex so the car's forward axis (0 deg) is the entry heading.
  if abs(seg_angles[0]) <= 20.0:
    entry_ang = seg_angles[0]
  elif direction * seg_angles[0] > 20.0:
    entry_ang = 0.0
  else:
    entry_ang = seg_angles[0]

  bend_start_limit = max(45.0, max(0.0, x_dist_to_turn) + 15.0)
  start_idx = None
  for i, ang in enumerate(seg_angles):
    if seg_start_dists[i] > bend_start_limit:
      break
    if direction * _wrap_deg(ang - entry_ang) >= 25.0:
      start_idx = i
      break

  if start_idx is None:
    return fallback

  peak_turn = direction * _wrap_deg(seg_angles[start_idx] - entry_ang)
  exit_indices = [start_idx]
  max_scan = min(len(seg_angles), start_idx + 5)
  for j in range(start_idx + 1, max_scan):
    signed_turn = direction * _wrap_deg(seg_angles[j] - entry_ang)
    if signed_turn > peak_turn + 8.0:
      peak_turn = signed_turn
      exit_indices = [j]
    elif abs(signed_turn - peak_turn) <= 15.0:
      if len(exit_indices) < 2:
        exit_indices.append(j)
    elif peak_turn - signed_turn > 20.0 or abs(_wrap_deg(seg_angles[j] - seg_angles[j - 1])) > 25.0:
      break

  sx = sum(math.cos(math.radians(seg_angles[idx])) for idx in exit_indices)
  sy = sum(math.sin(math.radians(seg_angles[idx])) for idx in exit_indices)
  if math.hypot(sx, sy) < 1e-6:
    return fallback

  exit_ang = math.degrees(math.atan2(sy, sx))
  delta_deg = _wrap_deg(exit_ang - entry_ang)
  signed_delta = direction * delta_deg
  if not (35.0 <= signed_delta <= 135.0):
    return fallback

  abs_deg = abs(delta_deg)
  angle_scale = float(np.interp(abs_deg, [35.0, 60.0, 90.0, 115.0, 135.0], [0.72, 0.82, 1.0, 1.15, 1.25]))
  road_scale = float(np.interp(road_limit_kph, [30.0, 50.0, 70.0], [1.12, 1.0, 0.85])) if road_limit_kph > 0.0 else 1.0
  k_min = min(0.11, base_k)
  k_target = max(k_min, min(BASE_CURVATURE_MAX, base_k * angle_scale * road_scale))
  max_assist_deg = max(35.0, min(70.0, 0.72 * abs_deg))
  return k_target, max_assist_deg, delta_deg


class TurnAssist:
  """Layer 2 low-speed intersection/alley turn assist with nav geometry and model handoff.

  Sign conventions (verified against openpilot controlsd & Hyundai Tucson):
    - CS.steeringTorque: LEFT +, RIGHT -
    - curvature / desired_curvature / calibrated yaw rate / naviPaths right: LEFT -, RIGHT +
  """

  def __init__(self, params: Params | None = None):
    self.params = params if params is not None else Params()
    self.frame = 0
    self.mode = 0
    self.base_curvature = DEFAULT_BASE_CURVATURE
    self._refresh_params()

    self.state = "idle"  # "idle" / "ramp" / "fade"
    self.direction = 0.0  # -1.0 left, +1.0 right, 0.0 none
    self.source = "none"  # "none" / "driver" / "nav"
    self.armed = True
    self._armed_lock_source = "none"
    self._locked_nav_dir = 0.0
    self._driver_rearm_pending = False
    self._prev_driver_dir = 0.0
    self._turn_desire_hold_t = 0.0

    self.assist_k = 0.0
    self.k_target = self.base_curvature
    self.max_assist_deg = DEFAULT_MAX_ASSIST_DEG
    self.target_deg = DEFAULT_TARGET_DEG
    self.nav_deg: float | None = None

    self.turned_deg = 0.0
    self.peak_steer_deg = 0.0
    self.elapsed_t = 0.0
    self.pause_t = 0.0
    self.model_confirm_t = 0.0
    self.model_straight_t = 0.0
    self.model_counter_t = 0.0
    self.fade_rate = HANDOFF_FADE_RATE

  def _refresh_params(self) -> None:
    self.mode = self.params.get_int("TurnAssistMode")
    base_int = self.params.get_int("TurnAssistBaseCurvature")
    if base_int <= 0:
      self.base_curvature = DEFAULT_BASE_CURVATURE
    else:
      self.base_curvature = max(BASE_CURVATURE_MIN, min(BASE_CURVATURE_MAX, base_int * 0.01))

  @property
  def active(self) -> bool:
    return self.state != "idle" and self.assist_k > 0.0

  def reset(self, *, rearm: bool = False) -> None:
    self.state = "idle"
    self.direction = 0.0
    self.source = "none"
    self.assist_k = 0.0
    self.k_target = self.base_curvature
    self.max_assist_deg = DEFAULT_MAX_ASSIST_DEG
    self.target_deg = DEFAULT_TARGET_DEG
    self.nav_deg = None
    self.turned_deg = 0.0
    self.peak_steer_deg = 0.0
    self.elapsed_t = 0.0
    self.pause_t = 0.0
    self.model_confirm_t = 0.0
    self.model_straight_t = 0.0
    self.model_counter_t = 0.0
    self.fade_rate = HANDOFF_FADE_RATE
    if rearm:
      self.armed = True
      self._armed_lock_source = "none"
      self._locked_nav_dir = 0.0
      self._driver_rearm_pending = False

  @staticmethod
  def _driver_direction(CS) -> float:
    left = bool(getattr(CS, "leftBlinker", False))
    right = bool(getattr(CS, "rightBlinker", False))
    if left and not right:
      return -1.0
    if right and not left:
      return 1.0
    return 0.0

  @staticmethod
  def _nav_hint(carrot_man) -> tuple[float, float, float, str]:
    if carrot_man is None:
      return 0.0, 0.0, 0.0, ""
    x_turn_info = int(getattr(carrot_man, "xTurnInfo", -1))
    if x_turn_info == NAV_TURN_INFO_LEFT:
      nav_dir = -1.0
    elif x_turn_info == NAV_TURN_INFO_RIGHT:
      nav_dir = 1.0
    else:
      nav_dir = 0.0
    nav_dist = float(getattr(carrot_man, "xDistToTurn", 0.0))
    road_limit = float(getattr(carrot_man, "nRoadLimitSpeed", 0.0))
    navi_paths = getattr(carrot_man, "naviPaths", "") or ""
    return nav_dir, nav_dist, road_limit, navi_paths

  @staticmethod
  def _model_ystd_10(model_v2) -> float | None:
    if model_v2 is None:
      return None
    pos = getattr(model_v2, "position", None)
    y_stds = getattr(pos, "yStd", None) if pos is not None else None
    if y_stds is None or len(y_stds) <= 10:
      return None
    val = float(y_stds[10])
    return val if math.isfinite(val) else None

  @staticmethod
  def _model_desired_curvature(model_v2, fallback: float) -> float:
    if model_v2 is not None:
      action = getattr(model_v2, "action", None)
      curv = getattr(action, "desiredCurvature", None) if action is not None else None
      if curv is not None:
        val = float(curv)
        if math.isfinite(val):
          return val
    return float(fallback)

  @staticmethod
  def _is_turn_desire(model_v2) -> bool:
    if model_v2 is None:
      return False
    meta = getattr(model_v2, "meta", None)
    desire = getattr(meta, "desire", None) if meta is not None else None
    return desire in (log.Desire.turnLeft, log.Desire.turnRight)

  def _log_event(self, event: str, reason: str = "", v_ego: float = 0.0) -> None:
    dir_str = "L" if self.direction < 0 else "R" if self.direction > 0 else "-"
    nav_str = f"{self.nav_deg:+.0f}deg" if self.nav_deg is not None else "none"
    extra = f" reason={reason}" if reason else ""
    parts = [
      f"[turn_assist] {event}{extra}",
      f"dir={dir_str}",
      f"src={self.source}",
      f"v={v_ego * CV.MS_TO_KPH:.1f}kph",
      f"k={self.assist_k:.3f}/{self.k_target:.3f}",
      f"turned={self.turned_deg:.1f}/{self.max_assist_deg:.0f}deg",
      f"nav={nav_str}",
      f"t={self.elapsed_t:.2f}s",
    ]
    print(" ".join(parts))

  def _enter_fade(self, rate: float, reason: str, v_ego: float, *, is_handoff: bool = False) -> None:
    if self.state != "fade":
      self.state = "fade"
      self.fade_rate = rate
      if reason == "timeout":
        event = "timeout"
      elif is_handoff or rate == HANDOFF_FADE_RATE:
        event = "handoff"
      else:
        event = "abort"
      self._log_event(event, reason=reason, v_ego=v_ego)
    else:
      self.fade_rate = max(self.fade_rate, rate)

  def relax_curvature_limit(self, CS, model_v2) -> bool:
    if self.mode < 1:
      self._turn_desire_hold_t = 0.0
      return False
    if self._is_turn_desire(model_v2):
      self._turn_desire_hold_t = TURN_DESIRE_HOLD_T
    else:
      self._turn_desire_hold_t = max(0.0, self._turn_desire_hold_t - DT_CTRL)
    v_ego = float(getattr(CS, "vEgo", 0.0))
    return v_ego < MAX_SPEED_OFF and (self.active or self._turn_desire_hold_t > 0.0)

  def update(
    self,
    CS,
    lat_active: bool,
    measured_curvature: float,
    desired_curvature: float,
    model_v2,
    carrot_man,
    yaw_rate_rad: float | None = None,
    standstill_pause: bool = False,
  ) -> tuple[float, bool]:
    if self.frame % 100 == 0:
      self._refresh_params()
    self.frame += 1

    driver_dir = self._driver_direction(CS)
    nav_dir, nav_dist, road_limit_kph, navi_paths = self._nav_hint(carrot_man)
    nav_in_window = nav_dir != 0.0 and NAV_DIST_MIN <= nav_dist <= NAV_DIST_MAX
    nav_in_exit_window = nav_dir != 0.0 and NAV_EXIT_MIN <= nav_dist <= NAV_EXIT_MAX

    if driver_dir != self._prev_driver_dir and driver_dir != 0.0:
      self._driver_rearm_pending = True
    self._prev_driver_dir = driver_dir

    # Re-arm only when driver cycles blinker or exits the current intersection window.
    if self.state == "idle" and not self.armed:
      if self._driver_rearm_pending and driver_dir != 0.0:
        self.armed = True
        self._armed_lock_source = "none"
        self._locked_nav_dir = 0.0
        self._driver_rearm_pending = False
      elif driver_dir == 0.0 and (not nav_in_exit_window or (self._armed_lock_source == "nav" and nav_dir != self._locked_nav_dir)):
        self.armed = True
        self._armed_lock_source = "none"
        self._locked_nav_dir = 0.0
        self._driver_rearm_pending = False

    if self.mode < 2:
      if self.state != "idle":
        self.reset(rearm=True)
      return float(desired_curvature), False

    v_ego = float(getattr(CS, "vEgo", 0.0))
    steering_torque = float(getattr(CS, "steeringTorque", 0.0))
    gear_shifter = getattr(CS, "gearShifter", car.CarState.GearShifter.drive)
    driving_gear = gear_shifter not in _NON_DRIVING_GEARS

    # Opposing driver torque cancels assist immediately within 1 frame.
    if self.state != "idle":
      signed_torque = -self.direction * steering_torque
      if signed_torque <= -TORQUE_ABORT:
        self._log_event("abort", reason="opposing_torque", v_ego=v_ego)
        self._armed_lock_source = self.source
        self.armed = False
        self.reset(rearm=False)
        return float(desired_curvature), False

    if not driving_gear:
      if self.state != "idle":
        self._log_event("abort", reason="gear", v_ego=v_ego)
        self.reset(rearm=False)
      return float(desired_curvature), False

    # Handle temporary standstill pause while openpilot drops latActive below minSteerSpeed.
    if not lat_active:
      if self.state != "idle" and standstill_pause:
        source_valid = True
        if self.source == "driver":
          source_valid = driver_dir == self.direction
        elif self.source == "nav":
          if driver_dir != 0.0:
            if driver_dir != self.direction:
              source_valid = False
            else:
              self.source = "driver"
          else:
            source_valid = nav_dir == self.direction and nav_in_exit_window

        self.pause_t += DT_CTRL
        if not source_valid or self.pause_t >= PAUSE_RESET_T:
          reason = "pause_timeout" if source_valid else "source_cancelled"
          self._log_event("abort", reason=reason, v_ego=v_ego)
          self._armed_lock_source = self.source
          self.armed = False
          self.reset(rearm=False)
        return float(desired_curvature), False

      if self.state != "idle":
        self._log_event("abort", reason="lat_inactive", v_ego=v_ego)
        self.reset(rearm=False)
      return float(desired_curvature), False

    # ── IDLE: check intentional driver nudge engagement ──
    if self.state == "idle":
      if driver_dir != 0.0:
        cand_dir, cand_source = driver_dir, "driver"
      elif nav_in_window:
        cand_dir, cand_source = nav_dir, "nav"
      else:
        return float(desired_curvature), False

      if not self.armed or not (MIN_SPEED_ON <= v_ego <= MAX_SPEED_ON):
        return float(desired_curvature), False

      signed_torque = -cand_dir * steering_torque
      if signed_torque < TORQUE_ENGAGE:
        return float(desired_curvature), False

      # Engage TurnAssist
      self.state = "ramp"
      self.direction = cand_dir
      self.source = cand_source
      self.armed = False
      self._armed_lock_source = cand_source
      self._locked_nav_dir = nav_dir
      self._driver_rearm_pending = False
      self.turned_deg = 0.0
      self.peak_steer_deg = max(0.0, -cand_dir * float(getattr(CS, "steeringAngleDeg", 0.0)))
      self.elapsed_t = 0.0
      self.pause_t = 0.0
      self.model_confirm_t = 0.0
      self.model_straight_t = 0.0
      self.model_counter_t = 0.0
      self.fade_rate = HANDOFF_FADE_RATE

      # Only trust nav polyline geometry when near an active route turn.
      use_nav_geom = nav_in_exit_window and (nav_dir == cand_dir or cand_source == "nav")
      if use_nav_geom:
        k_target, max_assist_deg, nav_deg = estimate_nav_turn_geometry(
          navi_paths, cand_dir, nav_dist, road_limit_kph, self.base_curvature,
        )
      else:
        k_target, max_assist_deg, nav_deg = self.base_curvature, DEFAULT_MAX_ASSIST_DEG, None

      self.k_target = k_target
      self.max_assist_deg = max_assist_deg
      self.nav_deg = nav_deg
      self.target_deg = abs(nav_deg) if nav_deg is not None else DEFAULT_TARGET_DEG
      self.assist_k = min(K_PER_METER * max(0.0, v_ego) * DT_CTRL, self.k_target)
      self._log_event("engage", v_ego=v_ego)

    # ── RAMP: distance-proportional curvature build & gyro angle integration ──
    elif self.state == "ramp":
      if self.source == "driver":
        if driver_dir != self.direction:
          self._enter_fade(ABORT_FADE_RATE, "blinker_off", v_ego)
      elif self.source == "nav":
        if driver_dir != 0.0:
          if driver_dir != self.direction:
            self._enter_fade(ABORT_FADE_RATE, "driver_blinker_override", v_ego)
          else:
            self.source = "driver"
        elif nav_dir != self.direction or not nav_in_exit_window:
          self._enter_fade(ABORT_FADE_RATE, "nav_exit", v_ego)

      if self.state == "ramp":
        if v_ego > MAX_SPEED_OFF:
          self._enter_fade(ABORT_FADE_RATE, "overspeed", v_ego)
        elif v_ego < PAUSE_SPEED:
          self.pause_t += DT_CTRL
          if self.pause_t >= PAUSE_RESET_T:
            self._log_event("timeout", reason="pause_timeout", v_ego=v_ego)
            self._armed_lock_source = self.source
            self.armed = False
            self.reset(rearm=False)
            return float(desired_curvature), False
        else:
          self.pause_t = 0.0
          self.elapsed_t += DT_CTRL
          ds = max(0.0, v_ego) * DT_CTRL
          self.assist_k = min(self.assist_k + K_PER_METER * ds, self.k_target)

          signed_steer = -self.direction * float(getattr(CS, "steeringAngleDeg", 0.0))
          if signed_steer > self.peak_steer_deg:
            self.peak_steer_deg = signed_steer

          if yaw_rate_rad is not None and math.isfinite(yaw_rate_rad):
            signed_yaw_rate = max(0.0, self.direction * float(yaw_rate_rad))
          else:
            signed_yaw_rate = max(0.0, self.direction * v_ego * float(measured_curvature))
          self.turned_deg += math.degrees(signed_yaw_rate) * DT_CTRL

          if self.turned_deg >= ABORT_ANGLE_DEG:
            self._enter_fade(ABORT_FADE_RATE, "abort_angle", v_ego)
          elif self.elapsed_t >= TIMEOUT_T:
            self._enter_fade(ABORT_FADE_RATE, "timeout", v_ego)
          elif self.turned_deg >= MIN_HANDOFF_DEG:
            model_k = self.direction * self._model_desired_curvature(model_v2, desired_curvature)
            if model_k >= MODEL_CONFIRM_K:
              self.model_confirm_t += DT_CTRL
            else:
              self.model_confirm_t = 0.0

            y_std = self._model_ystd_10(model_v2)
            straight_min_deg = max(MODEL_STRAIGHT_MIN_DEG, MODEL_STRAIGHT_TARGET_RATIO * self.target_deg)
            if self.turned_deg >= straight_min_deg and model_k <= MODEL_COUNTER_K:
              self.model_counter_t += DT_CTRL
            else:
              self.model_counter_t = 0.0

            if (self.turned_deg >= straight_min_deg and model_k <= MODEL_STRAIGHT_K and
                y_std is not None and y_std < MODEL_STRAIGHT_YSTD):
              self.model_straight_t += DT_CTRL
            else:
              self.model_straight_t = 0.0

            unwind_thresh = min(STEER_UNWIND_MAX_DEG, max(STEER_UNWIND_MIN_DEG, STEER_UNWIND_RATIO * self.peak_steer_deg))
            steer_unwound = (
              self.turned_deg >= STEER_UNWIND_MIN_TURN_DEG and
              self.peak_steer_deg >= STEER_UNWIND_PEAK_DEG and
              signed_steer <= unwind_thresh
            )

            if self.model_counter_t >= MODEL_COUNTER_T - 1e-6:
              self._enter_fade(ABORT_FADE_RATE, "model_counter", v_ego, is_handoff=True)
            elif self.model_straight_t >= MODEL_STRAIGHT_T - 1e-6:
              self._enter_fade(ABORT_FADE_RATE, "model_straight", v_ego, is_handoff=True)
            elif steer_unwound:
              self._enter_fade(ABORT_FADE_RATE, "steer_unwound", v_ego, is_handoff=True)
            elif self.model_confirm_t >= MODEL_CONFIRM_T - 1e-6:
              self._enter_fade(HANDOFF_FADE_RATE, "model_confirmed", v_ego, is_handoff=True)
            elif self.turned_deg >= 0.55 * self.target_deg and y_std is not None and y_std < MODEL_STABLE_YSTD:
              self._enter_fade(HANDOFF_FADE_RATE, "model_stable", v_ego, is_handoff=True)
            elif self.turned_deg >= self.max_assist_deg:
              self._enter_fade(HANDOFF_FADE_RATE, "max_assist_deg", v_ego, is_handoff=True)

    # ── FADE: smooth handoff or rapid abort decay ──
    if self.state == "fade":
      model_k = self.direction * self._model_desired_curvature(model_v2, desired_curvature)
      if (self.source == "driver" and driver_dir != self.direction) or v_ego > MAX_SPEED_OFF or model_k <= MODEL_STRAIGHT_K:
        self.fade_rate = max(self.fade_rate, ABORT_FADE_RATE)
      self.assist_k = max(0.0, self.assist_k - self.fade_rate * DT_CTRL)
      if self.assist_k <= 0.0:
        self.reset(rearm=False)
        return float(desired_curvature), False

    blended = self.direction * max(self.direction * float(desired_curvature), self.assist_k)
    return float(blended), True
