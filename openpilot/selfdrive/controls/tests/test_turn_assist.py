import math
from types import SimpleNamespace

import pytest

from openpilot.cereal import car, log
from openpilot.common.constants import CV
from openpilot.selfdrive.controls.lib.desire_helper import DesireHelper
from openpilot.selfdrive.controls.lib.drive_helpers import LOW_SPEED_TURN_MAX_CURVATURE, MAX_CURVATURE, clip_curvature
from openpilot.selfdrive.controls.lib.turn_assist import (
  ABORT_FADE_RATE,
  DEFAULT_MAX_ASSIST_DEG,
  HANDOFF_FADE_RATE,
  K_PER_METER,
  TurnAssist,
  estimate_nav_turn_geometry,
  parse_navi_paths,
)


class FakeParams:
  def __init__(self, mode: int = 2, base_curvature: int = 15):
    self._vals = {
      "TurnAssistMode": mode,
      "TurnAssistBaseCurvature": base_curvature,
    }

  def get_int(self, key: str) -> int:
    return int(self._vals.get(key, 0))

  def set_int(self, key: str, value: int) -> None:
    self._vals[key] = int(value)


def make_cs(
  *,
  v_kph: float = 12.0,
  torque: float = 0.0,
  left_blinker: bool = False,
  right_blinker: bool = False,
  brake_pressed: bool = False,
  gear=car.CarState.GearShifter.drive,
  steer_angle_deg: float = 0.0,
):
  return SimpleNamespace(
    canValid=True,
    vEgo=v_kph * CV.KPH_TO_MS,
    aEgo=0.0,
    steeringTorque=float(torque),
    steeringPressed=abs(torque) >= 150.0,
    steeringAngleDeg=float(steer_angle_deg),
    leftBlinker=left_blinker,
    rightBlinker=right_blinker,
    brakePressed=brake_pressed,
    gearShifter=gear,
    trailerConnected=False,
  )


def make_model(*, desired_curvature: float = 0.0, y_std_10: float = 1.0, desire=log.Desire.none, orient_now: float = 0.5, orient_future: float = 0.1):
  orient = [0.0] * 20
  orient[5] = orient_now
  orient[15] = orient_future
  return SimpleNamespace(
    action=SimpleNamespace(desiredCurvature=float(desired_curvature)),
    position=SimpleNamespace(yStd=[float(y_std_10)] * 16),
    meta=SimpleNamespace(desire=desire, desireState=[0.0] * 8),
    orientationRate=SimpleNamespace(z=orient),
  )


def make_carrot_man(
  *,
  x_turn_info: int = -1,
  x_dist: float = 100.0,
  road_limit_kph: float = 50.0,
  navi_paths: str = "",
  atc_type: str = "none",
):
  return SimpleNamespace(
    xTurnInfo=x_turn_info,
    xDistToTurn=float(x_dist),
    nRoadLimitSpeed=float(road_limit_kph),
    naviPaths=navi_paths,
    atcType=atc_type,
    carrotCmdIndex=0,
    carrotCmd="",
    carrotArg="",
  )


def build_corner_polyline(turn_deg: float, corner_dist_m: float = 20.0, total_dist_m: float = 70.0, step_m: float = 10.0, heading_bias_deg: float = 0.0) -> str:
  """Generate a 10 m-resampled vehicle-relative (fwd, right, dist) polyline with a corner at corner_dist_m."""
  ang_in = math.radians(heading_bias_deg)
  ang_out = math.radians(heading_bias_deg + turn_deg)
  points = []
  s = 0.0
  while s <= total_dist_m + 1e-6:
    if s <= corner_dist_m:
      fwd = s * math.cos(ang_in)
      right = s * math.sin(ang_in)
    else:
      rem = s - corner_dist_m
      fwd = corner_dist_m * math.cos(ang_in) + rem * math.cos(ang_out)
      right = corner_dist_m * math.sin(ang_in) + rem * math.sin(ang_out)
    points.append(f"{fwd:.2f},{right:.2f},{s:.2f}")
    s += step_m
  return ";".join(points)


# ─────────────────────────────────────────────────────────────────────────────
# 1. Carrot Navi polyline geometry analysis
# ─────────────────────────────────────────────────────────────────────────────

class TestNavTurnGeometry:
  def test_angle_and_road_scale_ordering(self):
    poly_60 = build_corner_polyline(60.0, corner_dist_m=20.0)
    poly_90 = build_corner_polyline(90.0, corner_dist_m=20.0)
    poly_110 = build_corner_polyline(110.0, corner_dist_m=20.0)

    k_60, max_60, deg_60 = estimate_nav_turn_geometry(poly_60, +1.0, 20.0, 50.0, 0.15)
    k_90_wide, max_90_wide, deg_90_wide = estimate_nav_turn_geometry(poly_90, +1.0, 20.0, 60.0, 0.15)
    k_90_alley, max_90_alley, deg_90_alley = estimate_nav_turn_geometry(poly_90, +1.0, 20.0, 30.0, 0.15)
    k_110_alley, max_110_alley, deg_110_alley = estimate_nav_turn_geometry(poly_110, +1.0, 20.0, 30.0, 0.15)

    assert deg_60 == pytest.approx(60.0, abs=1.0)
    assert deg_90_wide == pytest.approx(90.0, abs=1.0)
    assert deg_90_alley == pytest.approx(90.0, abs=1.0)
    assert deg_110_alley == pytest.approx(110.0, abs=1.0)

    assert k_60 < k_90_wide < k_90_alley < k_110_alley <= 0.22
    assert max_60 == pytest.approx(43.2, abs=0.5)
    assert max_90_alley == pytest.approx(64.8, abs=0.5)
    assert max_110_alley == pytest.approx(70.0, abs=0.5)

  def test_left_right_symmetry(self):
    poly_r = build_corner_polyline(+90.0, corner_dist_m=15.0)
    poly_l = build_corner_polyline(-90.0, corner_dist_m=15.0)
    k_r, max_r, deg_r = estimate_nav_turn_geometry(poly_r, +1.0, 15.0, 30.0, 0.15)
    k_l, max_l, deg_l = estimate_nav_turn_geometry(poly_l, -1.0, 15.0, 30.0, 0.15)

    assert k_l == pytest.approx(k_r, abs=1e-6)
    assert max_l == pytest.approx(max_r, abs=1e-6)
    assert deg_l == pytest.approx(-deg_r, abs=1e-6)

  @pytest.mark.parametrize("corner_dist", [5.0, 15.0, 25.0, 35.0])
  def test_gps_longitudinal_shift_invariance(self, corner_dist):
    poly = build_corner_polyline(90.0, corner_dist_m=corner_dist)
    k, max_deg, deg = estimate_nav_turn_geometry(poly, +1.0, corner_dist, 30.0, 0.15)
    assert deg == pytest.approx(90.0, abs=1.0)
    assert k == pytest.approx(0.15 * 1.12, abs=0.005)
    assert max_deg == pytest.approx(64.8, abs=0.5)

  def test_compass_heading_bias_invariance(self):
    poly = build_corner_polyline(90.0, corner_dist_m=20.0, heading_bias_deg=12.0)
    _, _, deg = estimate_nav_turn_geometry(poly, +1.0, 20.0, 50.0, 0.15)
    assert deg == pytest.approx(90.0, abs=1.0)

  def test_opposite_direction_and_malformed_fallback(self):
    poly_left = build_corner_polyline(-90.0, corner_dist_m=20.0)
    assert estimate_nav_turn_geometry(poly_left, +1.0, 20.0, 30.0, 0.15) == (0.15, DEFAULT_MAX_ASSIST_DEG, None)
    assert estimate_nav_turn_geometry("", +1.0, 20.0, 30.0, 0.16) == (0.16, DEFAULT_MAX_ASSIST_DEG, None)
    assert estimate_nav_turn_geometry("bad;data,nan,1", +1.0, 20.0, 30.0, 0.16) == (0.16, DEFAULT_MAX_ASSIST_DEG, None)
    assert parse_navi_paths("10,2,10;bad;20,4,20") == [(10.0, 2.0, 10.0), (20.0, 4.0, 20.0)]


# ─────────────────────────────────────────────────────────────────────────────
# 2. Layer 2 TurnAssist state machine & safety invariants
# ─────────────────────────────────────────────────────────────────────────────

class TestTurnAssist:
  def test_mode_0_is_complete_noop(self):
    ta = TurnAssist(FakeParams(mode=0))
    cs = make_cs(v_kph=12.0, torque=-300.0, right_blinker=True)
    model = make_model(desired_curvature=0.02, desire=log.Desire.turnRight)
    cm = make_carrot_man(x_turn_info=2, x_dist=10.0)

    curv, active = ta.update(cs, True, 0.0, 0.02, model, cm, yaw_rate_rad=0.0)
    assert curv == pytest.approx(0.02)
    assert not active
    assert not ta.relax_curvature_limit(cs, model)

  def test_mode_1_only_relaxes_curvature_limit_with_repulse_hold(self):
    ta = TurnAssist(FakeParams(mode=1))
    cs = make_cs(v_kph=12.0, torque=-200.0, right_blinker=True)
    model_turn = make_model(desired_curvature=0.22, desire=log.Desire.turnRight)
    model_blank = make_model(desired_curvature=0.22, desire=log.Desire.none)

    curv, active = ta.update(cs, True, 0.0, 0.22, model_turn, make_carrot_man())
    assert curv == pytest.approx(0.22)
    assert not active
    assert ta.relax_curvature_limit(cs, model_turn)

    # Hold across a 1-frame (0.05 s = 5 controls ticks) re-pulse blank so clip_curvature does not flicker.
    for _ in range(5):
      assert ta.relax_curvature_limit(cs, model_blank)
    for _ in range(20):
      ta.relax_curvature_limit(cs, model_blank)
    assert not ta.relax_curvature_limit(cs, model_blank)

  def test_hands_off_never_intervenes_for_blinker_or_nav_only(self):
    ta = TurnAssist(FakeParams(mode=2))
    model = make_model(desired_curvature=0.01)

    # Blinker ON, hands off
    cs_blinker = make_cs(v_kph=12.0, torque=0.0, right_blinker=True)
    for _ in range(50):
      curv, active = ta.update(cs_blinker, True, 0.0, 0.01, model, make_carrot_man())
      assert curv == pytest.approx(0.01)
      assert not active

    # Nav turn active with ATC auto lane change OFF (atcType="none"), blinker OFF, hands off
    cs_nav = make_cs(v_kph=12.0, torque=0.0, left_blinker=False, right_blinker=False)
    cm_nav = make_carrot_man(x_turn_info=2, x_dist=15.0, atc_type="none", navi_paths=build_corner_polyline(90.0))
    for _ in range(50):
      curv, active = ta.update(cs_nav, True, 0.0, 0.01, model, cm_nav)
      assert curv == pytest.approx(0.01)
      assert not active

    # Neither blinker nor nav turn, strong nudge -> still blocked
    cs_straight = make_cs(v_kph=12.0, torque=-300.0)
    curv, active = ta.update(cs_straight, True, 0.0, 0.01, model, make_carrot_man(x_turn_info=-1, x_dist=0.0))
    assert curv == pytest.approx(0.01)
    assert not active

    # Hazard lights (both blinkers ON) -> blocked
    cs_hazard = make_cs(v_kph=12.0, torque=-300.0, left_blinker=True, right_blinker=True)
    curv, active = ta.update(cs_hazard, True, 0.0, 0.01, model, make_carrot_man())
    assert not active

  @pytest.mark.parametrize("side,torque_sign,curv_sign,x_turn_info", [
    ("left", +1.0, -1.0, 1),
    ("right", -1.0, +1.0, 2),
  ])
  def test_left_right_torque_threshold_and_sign_symmetry(self, side, torque_sign, curv_sign, x_turn_info):
    ta = TurnAssist(FakeParams(mode=2, base_curvature=15))
    model = make_model(desired_curvature=0.0)
    cm = make_carrot_man(x_turn_info=x_turn_info, x_dist=15.0, atc_type="none")

    # 149 torque does not engage
    cs_below = make_cs(v_kph=12.0, torque=torque_sign * 149.0, left_blinker=(side == "left"), right_blinker=(side == "right"))
    _, active = ta.update(cs_below, True, 0.0, 0.0, model, cm, yaw_rate_rad=0.0)
    assert not active

    # Wrong direction torque does not engage
    cs_wrong = make_cs(v_kph=12.0, torque=-torque_sign * 200.0, left_blinker=(side == "left"), right_blinker=(side == "right"))
    _, active = ta.update(cs_wrong, True, 0.0, 0.0, model, cm, yaw_rate_rad=0.0)
    assert not active

    # Exact 150 torque engages in the correct curvature sign
    cs_on = make_cs(v_kph=12.0, torque=torque_sign * 150.0, left_blinker=(side == "left"), right_blinker=(side == "right"))
    curv, active = ta.update(cs_on, True, 0.0, 0.0, model, cm, yaw_rate_rad=0.0)
    assert active
    assert curv * curv_sign > 0.0

    # Ramp further and verify yaw integration uses matching sign
    cs_coast = make_cs(v_kph=12.0, torque=0.0, left_blinker=(side == "left"), right_blinker=(side == "right"))
    for _ in range(50):
      curv, active = ta.update(cs_coast, True, 0.0, 0.0, model, cm, yaw_rate_rad=curv_sign * math.radians(20.0))
    assert active
    assert curv * curv_sign > 0.05
    assert ta.turned_deg == pytest.approx(10.0, abs=0.5)

  def test_nav_only_trigger_rearm_lock_and_driver_blinker_priority(self):
    ta = TurnAssist(FakeParams(mode=2))
    model = make_model(desired_curvature=0.0)
    poly_r = build_corner_polyline(90.0, corner_dist_m=20.0)

    # Outside window (+40 m): no engage even with nudge
    cm_far = make_carrot_man(x_turn_info=2, x_dist=40.0, atc_type="none", navi_paths=poly_r)
    _, active = ta.update(make_cs(v_kph=12.0, torque=-160.0), True, 0.0, 0.0, model, cm_far)
    assert not active

    # Inside window (+20 m), blinker OFF, atcType="none": engages on right nudge
    cm_near = make_carrot_man(x_turn_info=2, x_dist=20.0, atc_type="none", navi_paths=poly_r)
    curv, active = ta.update(make_cs(v_kph=12.0, torque=-160.0), True, 0.0, 0.0, model, cm_near)
    assert active
    assert ta.source == "nav"
    assert curv > 0.0
    assert ta.nav_deg == pytest.approx(90.0, abs=1.0)

    # Opposing torque immediately cancels in 1 frame and locks re-arm inside same intersection
    curv, active = ta.update(make_cs(v_kph=12.0, torque=+150.0), True, 0.0, 0.0, model, cm_near)
    assert not active
    assert curv == pytest.approx(0.0)
    assert not ta.armed

    # Another nudge in the same intersection must NOT re-trigger
    _, active = ta.update(make_cs(v_kph=12.0, torque=-200.0), True, 0.0, 0.0, model, cm_near)
    assert not active

    # Exit intersection (-25 m) -> re-arms for next intersection
    cm_exit = make_carrot_man(x_turn_info=2, x_dist=-25.0, atc_type="none")
    ta.update(make_cs(v_kph=12.0, torque=0.0), True, 0.0, 0.0, model, cm_exit)
    assert ta.armed

    # Driver blinker takes priority over opposite nav instruction
    cm_nav_left = make_carrot_man(x_turn_info=1, x_dist=15.0, atc_type="none", navi_paths=build_corner_polyline(-90.0))
    curv, active = ta.update(make_cs(v_kph=12.0, torque=-160.0, right_blinker=True), True, 0.0, 0.0, model, cm_nav_left)
    assert active
    assert ta.source == "driver"
    assert ta.direction == +1.0
    assert ta.nav_deg is None  # opposite nav polyline ignored
    assert curv > 0.0

  def test_nav_active_driver_blinker_upgrade_and_opposite_abort(self):
    ta = TurnAssist(FakeParams(mode=2))
    model = make_model(desired_curvature=0.0)
    cm_r = make_carrot_man(x_turn_info=2, x_dist=15.0, atc_type="none")

    # Engage via nav right
    _, active = ta.update(make_cs(v_kph=12.0, torque=-160.0), True, 0.0, 0.0, model, cm_r)
    assert active and ta.source == "nav"

    # Same-direction driver blinker upgrades source to driver
    _, active = ta.update(make_cs(v_kph=12.0, torque=0.0, right_blinker=True), True, 0.0, 0.0, model, cm_r)
    assert active and ta.source == "driver"

    # Reset and test opposite blinker override while source == "nav"
    ta.reset(rearm=True)
    ta.update(make_cs(v_kph=12.0, torque=0.0), True, 0.0, 0.0, model, cm_r)
    _, active = ta.update(make_cs(v_kph=12.0, torque=-160.0), True, 0.0, 0.0, model, cm_r)
    assert active and ta.source == "nav"
    ta.update(make_cs(v_kph=12.0, torque=0.0, left_blinker=True), True, 0.0, 0.0, model, cm_r)
    assert ta.state in ("fade", "idle")
    if ta.state == "fade":
      assert ta.fade_rate == pytest.approx(ABORT_FADE_RATE)

  def test_speed_bounds_distance_ramp_and_standstill_pause(self):
    ta = TurnAssist(FakeParams(mode=2))
    model = make_model(desired_curvature=0.0)
    cm = make_carrot_man()

    # v = 0 km/h and v = 26 km/h do not engage
    assert not ta.update(make_cs(v_kph=0.0, torque=-180.0, right_blinker=True), True, 0.0, 0.0, model, cm)[1]
    assert not ta.update(make_cs(v_kph=26.0, torque=-180.0, right_blinker=True), True, 0.0, 0.0, model, cm)[1]

    # v = 24 km/h engages
    _, active = ta.update(make_cs(v_kph=24.0, torque=-180.0, right_blinker=True), True, 0.0, 0.0, model, cm)
    assert active
    # Accelerate past 30 km/h -> rapid abort fade
    ta.update(make_cs(v_kph=31.0, torque=0.0, right_blinker=True), True, 0.0, 0.0, model, cm)
    assert ta.state in ("fade", "idle")

    # Distance-proportional ramp at 5 km/h & standstill pause (both lat_active=True and lat_active=False standstill_pause)
    ta.reset(rearm=True)
    _, active = ta.update(make_cs(v_kph=5.0, torque=-160.0, right_blinker=True), True, 0.0, 0.0, model, cm)
    assert active
    for _ in range(100):  # 1.0 s at 5 kph = 1.389 m -> dK = 0.035 * 1.389 = 0.0486
      ta.update(make_cs(v_kph=5.0, torque=0.0, right_blinker=True), True, 0.0, 0.0, model, cm, yaw_rate_rad=0.0)
    k_before_pause = ta.assist_k
    assert k_before_pause == pytest.approx(K_PER_METER * (5.0 * CV.KPH_TO_MS) * 1.01, abs=0.003)

    # Standstill pause with lat_active=True and v < 0.5 kph -> assist_k and elapsed_t freeze
    t_before_pause = ta.elapsed_t
    for _ in range(200):  # 2 s stopped
      ta.update(make_cs(v_kph=0.2, torque=0.0, right_blinker=True, brake_pressed=True), True, 0.0, 0.0, model, cm)
    assert ta.assist_k == pytest.approx(k_before_pause)
    assert ta.elapsed_t == pytest.approx(t_before_pause)

    # Standstill pause with lat_active=False (Tucson real standstill) -> preserves state, outputs no curvature
    for _ in range(100):
      curv, active = ta.update(
        make_cs(v_kph=0.0, torque=0.0, right_blinker=True, brake_pressed=True),
        False, 0.0, 0.0, model, cm, standstill_pause=True,
      )
      assert not active
      assert curv == pytest.approx(0.0)
    assert ta.state == "ramp"
    assert ta.assist_k == pytest.approx(k_before_pause)

    # Resumes smoothly when rolling again
    curv, active = ta.update(make_cs(v_kph=5.0, torque=0.0, right_blinker=True), True, 0.0, 0.0, model, cm)
    assert active
    assert curv > k_before_pause

  def test_brake_pressed_does_not_abort_and_opposing_torque_cancels_during_fade(self):
    ta = TurnAssist(FakeParams(mode=2))
    model = make_model(desired_curvature=0.0)
    cm = make_carrot_man()

    ta.update(make_cs(v_kph=12.0, torque=-160.0, right_blinker=True, brake_pressed=True), True, 0.0, 0.0, model, cm)
    for _ in range(100):
      _, active = ta.update(
        make_cs(v_kph=10.0, torque=0.0, right_blinker=True, brake_pressed=True),
        True, 0.0, 0.0, model, cm, yaw_rate_rad=math.radians(15.0),
      )
      assert active
    assert ta.state == "ramp"

    # Trigger fade via model confirmation after >20 deg turned
    model_confirm = make_model(desired_curvature=0.08)
    for _ in range(80):
      ta.update(
        make_cs(v_kph=10.0, torque=0.0, right_blinker=True, brake_pressed=True),
        True, 0.0, 0.08, model_confirm, cm, yaw_rate_rad=math.radians(20.0),
      )
      if ta.state == "fade":
        break
    assert ta.state == "fade"

    # Opposing torque during fade cancels immediately in 1 frame
    curv, active = ta.update(
      make_cs(v_kph=10.0, torque=+150.0, right_blinker=True),
      True, 0.0, 0.02, make_model(desired_curvature=0.02), cm,
    )
    assert not active
    assert ta.state == "idle"
    assert curv == pytest.approx(0.02)

  def test_model_handoff_ignores_self_feedback_and_respects_stronger_model_and_cap(self):
    ta = TurnAssist(FakeParams(mode=2, base_curvature=15))
    cm = make_carrot_man()
    model_zero = make_model(desired_curvature=0.0, y_std_10=0.8)

    # Engage right turn
    ta.update(make_cs(v_kph=15.0, torque=-160.0, right_blinker=True), True, 0.0, 0.0, model_zero, cm)
    # Turn 35 degrees while passing polluted smoothed desired_curvature=0.14 but raw modelV2 desiredCurvature=0.0
    for _ in range(140):
      ta.update(
        make_cs(v_kph=15.0, torque=0.0, right_blinker=True),
        True, 0.0, 0.14, model_zero, cm, yaw_rate_rad=math.radians(25.0),
      )
    assert ta.turned_deg >= 30.0
    assert ta.state == "ramp"  # must NOT prematurely hand off from self-feedback!

    # Model stronger curvature wins via max blending
    model_strong = make_model(desired_curvature=0.19, y_std_10=0.8)
    curv, active = ta.update(
      make_cs(v_kph=15.0, torque=0.0, right_blinker=True),
      True, 0.0, 0.19, model_strong, cm, yaw_rate_rad=math.radians(25.0),
    )
    assert active
    assert curv == pytest.approx(0.19)

    # Holding model >= 0.05 for 0.30 s (30 ticks) triggers smooth handoff fade
    for _ in range(30):
      ta.update(
        make_cs(v_kph=15.0, torque=0.0, right_blinker=True),
        True, 0.0, 0.08, make_model(desired_curvature=0.08, y_std_10=0.8), cm, yaw_rate_rad=math.radians(20.0),
      )
    assert ta.state == "fade"
    assert ta.fade_rate == pytest.approx(HANDOFF_FADE_RATE)

    # Safety angle cap when model never confirms (60 deg fallback)
    ta2 = TurnAssist(FakeParams(mode=2, base_curvature=15))
    ta2.update(make_cs(v_kph=12.0, torque=-160.0, right_blinker=True), True, 0.0, 0.0, model_zero, cm)
    for _ in range(280):
      ta2.update(
        make_cs(v_kph=12.0, torque=0.0, right_blinker=True),
        True, 0.12, 0.0, model_zero, cm, yaw_rate_rad=None,  # test fallback yaw = v * measured_curvature
      )
      if ta2.state == "fade":
        break
    assert ta2.state == "fade"
    assert ta2.turned_deg >= DEFAULT_MAX_ASSIST_DEG

  def test_model_stable_ystd_timeout_abort_angle_and_pause_timeout(self):
    cm = make_carrot_man()

    # 1) Model stable yStd[10] < 0.35 after 55% of target_deg (49.5 deg for 90 deg default) while still gently curving (0.04)
    ta_ystd = TurnAssist(FakeParams(mode=2))
    ta_ystd.update(make_cs(v_kph=12.0, torque=-160.0, right_blinker=True), True, 0.0, 0.0, make_model(y_std_10=0.8), cm)
    for _ in range(210):  # ~52.5 deg at 25 deg/s
      ta_ystd.update(
        make_cs(v_kph=12.0, torque=0.0, right_blinker=True),
        True, 0.0, 0.04, make_model(desired_curvature=0.04, y_std_10=0.25), cm, yaw_rate_rad=math.radians(25.0),
      )
      if ta_ystd.state == "fade":
        break
    assert ta_ystd.state == "fade"
    assert ta_ystd.fade_rate == pytest.approx(HANDOFF_FADE_RATE)
    assert ta_ystd.turned_deg < DEFAULT_MAX_ASSIST_DEG

    # Once model straightens out during fade (0.0), fade escalates to ABORT_FADE_RATE for crisp release
    ta_ystd.update(
      make_cs(v_kph=12.0, torque=0.0, right_blinker=True),
      True, 0.0, 0.0, make_model(desired_curvature=0.0, y_std_10=0.25), cm, yaw_rate_rad=0.0,
    )
    if ta_ystd.state == "fade":
      assert ta_ystd.fade_rate == pytest.approx(ABORT_FADE_RATE)

    # 2) 8.0 s timeout guard when car barely rotates
    ta_to = TurnAssist(FakeParams(mode=2))
    ta_to.update(make_cs(v_kph=5.0, torque=-160.0, right_blinker=True), True, 0.0, 0.0, make_model(), cm)
    for _ in range(810):
      ta_to.update(make_cs(v_kph=5.0, torque=0.0, right_blinker=True), True, 0.0, 0.0, make_model(), cm, yaw_rate_rad=0.0)
      if ta_to.state == "fade":
        break
    assert ta_to.state == "fade"
    assert ta_to.fade_rate == pytest.approx(ABORT_FADE_RATE)

    # 3) 85 deg abort angle guard on extreme single-step yaw jump
    ta_ang = TurnAssist(FakeParams(mode=2))
    ta_ang.update(make_cs(v_kph=12.0, torque=-160.0, right_blinker=True), True, 0.0, 0.0, make_model(), cm)
    ta_ang.turned_deg = 84.5
    ta_ang.update(make_cs(v_kph=12.0, torque=0.0, right_blinker=True), True, 0.0, 0.0, make_model(), cm, yaw_rate_rad=math.radians(60.0))
    assert ta_ang.state in ("fade", "idle")
    if ta_ang.state == "fade":
      assert ta_ang.fade_rate == pytest.approx(ABORT_FADE_RATE)

    # 4) 20 s standstill pause timeout resets cleanly
    ta_pause = TurnAssist(FakeParams(mode=2))
    ta_pause.update(make_cs(v_kph=10.0, torque=-160.0, right_blinker=True), True, 0.0, 0.0, make_model(), cm)
    for _ in range(2005):
      ta_pause.update(make_cs(v_kph=0.0, torque=0.0, right_blinker=True), True, 0.0, 0.0, make_model(), cm)
    assert ta_pause.state == "idle"
    assert not ta_pause.active

  def test_straight_exit_handoff_model_straight_counter_and_steer_unwound(self):
    cm = make_carrot_man()

    # 1) model_straight must NOT cancel early at 25 deg (blind alley entry),
    #    but DOES hand off rapidly after >= 40.5 deg when model confidently sees straight exit.
    ta_s = TurnAssist(FakeParams(mode=2))
    ta_s.update(make_cs(v_kph=18.0, torque=+160.0, left_blinker=True), True, 0.0, 0.0, make_model(y_std_10=0.25), cm)
    for _ in range(100):  # 25 deg left at 25 deg/s
      ta_s.update(
        make_cs(v_kph=18.0, torque=0.0, left_blinker=True),
        True, 0.0, 0.0, make_model(desired_curvature=0.0, y_std_10=0.25), cm, yaw_rate_rad=-math.radians(25.0),
      )
    assert ta_s.state == "ramp"  # still turning in; must not cancel early

    for _ in range(100):  # continues past 40.5 deg + 0.25 s straight hold
      ta_s.update(
        make_cs(v_kph=18.0, torque=0.0, left_blinker=True),
        True, 0.0, 0.0, make_model(desired_curvature=0.0, y_std_10=0.25), cm, yaw_rate_rad=-math.radians(25.0),
      )
      if ta_s.state == "fade":
        break
    assert ta_s.state == "fade"
    assert ta_s.fade_rate == pytest.approx(ABORT_FADE_RATE)

    # 2) model_counter (model actively counter-steering back to straight after >= 40.5 deg)
    ta_c = TurnAssist(FakeParams(mode=2))
    ta_c.update(make_cs(v_kph=20.0, torque=+160.0, left_blinker=True), True, 0.0, 0.0, make_model(y_std_10=0.8), cm)
    for _ in range(170):  # 42.5 deg left
      ta_c.update(
        make_cs(v_kph=20.0, torque=0.0, left_blinker=True),
        True, 0.0, 0.0, make_model(desired_curvature=0.0, y_std_10=0.8), cm, yaw_rate_rad=-math.radians(25.0),
      )
    assert ta_c.state == "ramp"
    for _ in range(20):  # model outputs +0.02 (right = opposite to left turn) for 0.15 s
      ta_c.update(
        make_cs(v_kph=20.0, torque=0.0, left_blinker=True),
        True, 0.0, +0.02, make_model(desired_curvature=+0.02, y_std_10=0.8), cm, yaw_rate_rad=-math.radians(10.0),
      )
      if ta_c.state == "fade":
        break
    assert ta_c.state == "fade"
    assert ta_c.fade_rate == pytest.approx(ABORT_FADE_RATE)

    # 3) steer_unwound: wheel peaks at +160 deg left (turned >= 25 deg), then unwinds to +40 deg -> immediate fast fade
    ta_u = TurnAssist(FakeParams(mode=2))
    ta_u.update(make_cs(v_kph=15.0, torque=+160.0, left_blinker=True, steer_angle_deg=20.0), True, 0.0, 0.0, make_model(), cm)
    for _ in range(120):  # 30 deg turned, wheel at +160 deg left
      ta_u.update(
        make_cs(v_kph=15.0, torque=0.0, left_blinker=True, steer_angle_deg=160.0),
        True, 0.0, 0.0, make_model(desired_curvature=0.0, y_std_10=0.8), cm, yaw_rate_rad=-math.radians(25.0),
      )
    assert ta_u.state == "ramp"
    ta_u.update(
      make_cs(v_kph=15.0, torque=0.0, left_blinker=True, steer_angle_deg=40.0),
      True, 0.0, 0.0, make_model(desired_curvature=0.0, y_std_10=0.8), cm, yaw_rate_rad=-math.radians(5.0),
    )
    assert ta_u.state == "fade"
    assert ta_u.fade_rate == pytest.approx(ABORT_FADE_RATE)


# ─────────────────────────────────────────────────────────────────────────────
# 3. Layer 1 DesireHelper + drive_helpers.clip_curvature
# ─────────────────────────────────────────────────────────────────────────────

def _make_helper(mode: int) -> DesireHelper:
  helper = DesireHelper()
  helper._update_params_periodic = lambda: None
  helper._process_sides = lambda cs, model, radar: None
  helper.turnAssistMode = mode
  helper.laneChangeNeedTorque = 0
  helper.laneChangeBsd = 0
  helper.laneLineCheck = 0

  # Simulate tight alley where dist_to_edge_far <= 4.0 blocks stock classify_maneuver_type
  for side in (helper.left, helper.right):
    side.lane_available = False
    side.edge_available = False
    side.dist_to_edge_far = 1.5
    side.lane_change_available_geom = False
    side.lane_change_available = False
    side.side_object_detected = False
    side.bsd_hold_counter = 0
    side.lane_line_info_mod = 0
    side.lane_line_info_edge_detect = False
    side.lane_change_available_released = False
    side.lane_available_trigger = False
    side.lane_appeared = False
    side.lane_exist_count.counter = 0
  return helper


class TestLayer1DesireAndCurvature:
  def test_clip_curvature_default_vs_low_speed_turn(self):
    # At 3.0 m/s (~10.8 kph), lateral accel limit 4.5 / v^2 = 0.50 > 0.25, so max_curvature is active.
    curv_default, limited_default = clip_curvature(3.0, 0.20, 0.24, 0.0)
    assert curv_default == pytest.approx(MAX_CURVATURE)
    assert limited_default

    curv_turn, _ = clip_curvature(3.0, 0.248, 0.25, 0.0, max_curvature=LOW_SPEED_TURN_MAX_CURVATURE)
    assert curv_turn == pytest.approx(LOW_SPEED_TURN_MAX_CURVATURE)

  def test_mode_0_keeps_stock_alley_block_and_80deg_disable(self):
    helper = _make_helper(mode=0)
    cs = make_cs(v_kph=12.0, right_blinker=True, steer_angle_deg=-95.0)
    model = make_model(orient_now=0.6, orient_future=0.1)
    cm = make_carrot_man(x_turn_info=2, x_dist=15.0, atc_type="none")

    desire = helper.update(cs, model, True, 0.0, cm, SimpleNamespace())
    assert desire == log.Desire.none

    # Even if already in turn maneuver, >80 deg sets 10 s turn_disable_count
    helper.maneuver_type = "turn"
    helper._check_desire_state(model, cs, "turn")
    assert helper.turn_disable_count > 0

  def test_mode_1_entry_repulse_commit_stop_and_unwind_completion(self):
    helper = _make_helper(mode=1)
    model = make_model(orient_now=0.6, orient_future=0.1)
    cm = make_carrot_man(x_turn_info=-1, x_dist=100.0, atc_type="none")

    # Pre-commit corner entry (right steer -20 deg < 65 deg): bypasses alley edge and re-pulses at frame 20 (1.0 s)
    cs_entry = make_cs(v_kph=12.0, right_blinker=True, steer_angle_deg=-20.0)
    desires = [helper.update(cs_entry, model, True, 0.0, cm, SimpleNamespace()) for _ in range(21)]
    assert helper.turn_disable_count == 0
    assert all(d == log.Desire.turnRight for d in desires[:19])
    assert desires[19] == log.Desire.none
    assert desires[20] == log.Desire.turnRight

    # Once committed into the turn (-120 deg right), suppress 80 deg disable AND stop further re-pulses
    cs_mid = make_cs(v_kph=12.0, right_blinker=True, steer_angle_deg=-120.0)
    mid_desires = [helper.update(cs_mid, model, True, 0.0, cm, SimpleNamespace()) for _ in range(25)]
    assert helper.turn_disable_count == 0
    assert all(d == log.Desire.turnRight for d in mid_desires)

    # Once wheel unwinds to straight (-30 deg) with blinker still lingering, turn completes and locks out re-turn
    helper.right.dist_to_edge_far = 10.0  # even if stock classifier would say "turn"
    cs_exit = make_cs(v_kph=12.0, right_blinker=True, steer_angle_deg=-30.0)
    assert helper.update(cs_exit, model, True, 0.0, cm, SimpleNamespace()) == log.Desire.none
    assert not helper.force_turn_active
    assert helper.turn_disable_count > 0
    assert helper.update(cs_exit, model, True, 0.0, cm, SimpleNamespace()) == log.Desire.none

  def test_mode_2_nav_only_nudge_latch_repulse_and_opposing_cancel(self):
    helper = _make_helper(mode=2)
    model = make_model(orient_now=0.6, orient_future=0.1)
    cm = make_carrot_man(x_turn_info=2, x_dist=15.0, atc_type="none")

    # Hands off with AutoTurnControl=0/3 (atcType="none") -> zero desire
    assert helper.update(make_cs(v_kph=12.0, torque=0.0), model, True, 0.0, cm, SimpleNamespace()) == log.Desire.none

    # Too fast (26 kph > 25 kph engage cap) -> does not latch even with nudge
    assert helper.update(make_cs(v_kph=26.0, torque=-160.0), model, True, 0.0, cm, SimpleNamespace()) == log.Desire.none

    # Gentle right nudge (-150) at 12 kph with blinker OFF during entry (-15 deg) -> latches forced turnRight
    assert helper.update(make_cs(v_kph=12.0, torque=-150.0, steer_angle_deg=-15.0), model, True, 0.0, cm, SimpleNamespace()) == log.Desire.turnRight
    assert helper.force_turn_active
    assert helper.turn_disable_count == 0

    # Stays latched hands-free across 19 more frames at entry angle, blanks at frame 20, re-pulses at frame 21
    desires = [helper.update(make_cs(v_kph=12.0, torque=0.0, steer_angle_deg=-15.0), model, True, 0.0, cm, SimpleNamespace()) for _ in range(20)]
    assert all(d == log.Desire.turnRight for d in desires[:18])
    assert desires[18] == log.Desire.none
    assert desires[19] == log.Desire.turnRight

    # Opposing left torque (+150) cancels immediately and locks re-arm inside same intersection
    assert helper.update(make_cs(v_kph=12.0, torque=+150.0), model, True, 0.0, cm, SimpleNamespace()) == log.Desire.none
    assert not helper.force_turn_active
    assert helper.update(make_cs(v_kph=12.0, torque=-200.0), model, True, 0.0, cm, SimpleNamespace()) == log.Desire.none

    # Exiting intersection re-arms for next left turn
    cm_exit = make_carrot_man(x_turn_info=2, x_dist=-25.0, atc_type="none")
    helper.update(make_cs(v_kph=12.0, torque=0.0), model, True, 0.0, cm_exit, SimpleNamespace())
    cm_left = make_carrot_man(x_turn_info=1, x_dist=15.0, atc_type="none")
    assert helper.update(make_cs(v_kph=12.0, torque=+150.0, steer_angle_deg=15.0), model, True, 0.0, cm_left, SimpleNamespace()) == log.Desire.turnLeft

  def test_mode_2_blinker_left_turn_completes_on_unwind_and_blocks_second_turn(self):
    helper = _make_helper(mode=2)
    helper.left.dist_to_edge_far = 10.0  # open straight road after turn where stock classifier would otherwise emit turn
    model = make_model(orient_now=0.6, orient_future=0.1)
    cm = make_carrot_man(x_turn_info=-1, x_dist=0.0, atc_type="none")

    # Engage left turn with blinker + nudge
    cs_engage = make_cs(v_kph=14.0, torque=+160.0, left_blinker=True, steer_angle_deg=20.0)
    assert helper.update(cs_engage, model, True, 0.0, cm, SimpleNamespace()) == log.Desire.turnLeft
    assert helper.force_turn_active

    # Mid-turn at +150 deg left: holds turnLeft steadily without sending extra re-pulses
    cs_mid = make_cs(v_kph=14.0, torque=0.0, left_blinker=True, steer_angle_deg=150.0)
    mid = [helper.update(cs_mid, model, True, 0.0, cm, SimpleNamespace()) for _ in range(25)]
    assert all(d == log.Desire.turnLeft for d in mid)

    # Straightaway entry: wheel unwinds to +40 deg while blinker is STILL ON -> immediately returns Desire.none and blocks stock turn
    cs_exit = make_cs(v_kph=18.0, torque=0.0, left_blinker=True, steer_angle_deg=40.0)
    for _ in range(25):
      assert helper.update(cs_exit, model, True, 0.0, cm, SimpleNamespace()) == log.Desire.none
    assert not helper.force_turn_active
    assert helper.turn_disable_count > 0

    # Cycling blinker OFF then ON clears lock for the next genuine corner
    cs_off = make_cs(v_kph=15.0, torque=0.0, left_blinker=False, steer_angle_deg=5.0)
    cs_next = make_cs(v_kph=15.0, torque=+160.0, left_blinker=True, steer_angle_deg=10.0)
    helper.update(cs_off, model, True, 0.0, cm, SimpleNamespace())
    assert helper.update(cs_next, model, True, 0.0, cm, SimpleNamespace()) == log.Desire.turnLeft


class TestTurnAssistMenuSchema:
  def test_turn_assist_settings_exposed_in_lanechange_menu(self):
    from openpilot.selfdrive.carrot.server.config import DEFAULT_SETTINGS_PATH
    from openpilot.selfdrive.carrot.server.services.settings import build_menu_categories, group_index, read_settings_file

    settings = read_settings_file(DEFAULT_SETTINGS_PATH)
    _, by_name, _ = group_index(settings)
    categories = build_menu_categories(settings, by_name)
    assert categories is not None

    driving = next(cat for cat in categories if cat["id"] == "DRIVING")
    steering = next(grp for grp in driving["groups"] if grp["id"] == "STEER")
    lane_change = next(sec for sec in steering["sections"] if sec["id"] == "STEER_LANECHANGE")

    assert "TurnAssistMode" in lane_change["items"]
    assert "TurnAssistBaseCurvature" in lane_change["items"]
    assert by_name["TurnAssistMode"]["default"] == 0
    assert by_name["TurnAssistMode"]["control"] == "select"
    assert len(by_name["TurnAssistMode"]["options"]["ko"]) == 3
    assert by_name["TurnAssistBaseCurvature"]["default"] == 15
