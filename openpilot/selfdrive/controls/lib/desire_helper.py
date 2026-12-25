from openpilot.cereal import log
from openpilot.common.constants import CV
from openpilot.common.realtime import DT_MDL
from openpilot.common.params import Params
from openpilot.selfdrive.carrot.bluetooth.model import CommandReader

from openpilot.selfdrive.controls.lib.desire_lib.constants import (
  LaneChangeState, LaneChangeDirection, TurnDirection,
  LANE_CHANGE_SPEED_MIN, LANE_CHANGE_TIME_MAX,
  BLINKER_NONE, BLINKER_LEFT, BLINKER_RIGHT,
  DESIRES, TURN_DESIRES
)
from openpilot.selfdrive.controls.lib.desire_lib.side_state import SideState
from openpilot.selfdrive.controls.lib.desire_lib.maneuver_classifier import classify_maneuver_type

NAV_TURN_INFO_LEFT = 1
NAV_TURN_INFO_RIGHT = 2
NAV_TURN_DIST_MIN_M = -15.0
NAV_TURN_DIST_MAX_M = 35.0
NAV_TURN_EXIT_DIST_MIN_M = -20.0
NAV_TURN_EXIT_DIST_MAX_M = 40.0
TURN_ASSIST_MIN_ENGAGE_SPEED = 1.0 * CV.KPH_TO_MS
TURN_ASSIST_MAX_ENGAGE_SPEED = 25.0 * CV.KPH_TO_MS
TURN_ASSIST_PAUSE_SPEED = 0.5 * CV.KPH_TO_MS
TURN_ASSIST_TORQUE_THRESHOLD = 150.0
TURN_DESIRE_REPULSE_SEC = 1.0
FORCE_TURN_PEAK_COMMIT_DEG = 65.0
FORCE_TURN_COMPLETE_PEAK_DEG = 70.0
FORCE_TURN_UNWIND_MAX_DEG = 50.0
FORCE_TURN_UNWIND_MIN_DEG = 30.0
FORCE_TURN_UNWIND_RATIO = 0.40
FORCE_TURN_COMPLETE_DISABLE_SEC = 4.0
FORCE_TURN_MAX_SEC = 6.0
FORCE_TURN_MAX_REPULSES = 2


class DesireHelper:
  def __init__(self):
    self.params = Params()
    self.bluetooth_commands = CommandReader('lane')
    self.frame = 0

    # FSM core
    self.lane_change_state = LaneChangeState.off
    self.lane_change_direction = LaneChangeDirection.none
    self.lane_change_timer = 0.0
    self.lane_change_ll_prob = 1.0
    self.lane_change_delay = 0.0
    self.maneuver_type = "none"  # "none" / "turn" / "lane_change"

    self.desire = log.Desire.none
    self.turn_direction = TurnDirection.none
    self.enable_turn_desires = True
    self.turn_desire_state = False
    self.desire_disable_count = 0
    self.turn_disable_count = 0

    # per-side states
    self.left = SideState("left")
    self.right = SideState("right")

    # blinker/ATC state (원본 변수들 유지)
    self.blinker_ignore = False
    self.driver_blinker_state = BLINKER_NONE
    self.carrot_blinker_state = BLINKER_NONE
    self.carrot_lane_change_count = 0
    self.carrot_cmd_index_last = 0
    self.atc_type = ""
    self.atc_active = 0  # 0: 없음, 1: ATC 동작, 2: 충돌
    # carrot: ATC's final blinker request (0 none, 1 left, 2 right), published so
    # selfdrived can announce an automatic maneuver before the car starts moving.
    self.atc_blinker = 0

    # auto lane change
    self.auto_lane_change_enable = False
    self.next_lane_change = False

    # keep pulse
    self.keep_pulse_timer = 0.0

    # params
    self.laneChangeNeedTorque = 0
    self.laneChangeBsd = 0
    self.laneLineCheck = 0
    self.laneChangeDelay = 0.0
    self.turnAssistMode = self.params.get_int("TurnAssistMode")

    # turn assist / forced turn desire state (default off when TurnAssistMode == 0)
    self.force_turn_latched_dir = BLINKER_NONE
    self.force_turn_source = "none"  # "none" / "driver" / "nav"
    self.force_turn_armed = True
    self.force_turn_nav_dir_last = BLINKER_NONE
    self.force_turn_active = False
    self.force_turn_mode1_dir = BLINKER_NONE
    self.force_turn_completed_dir = BLINKER_NONE
    self.force_turn_peak_steer_deg = 0.0
    self.force_turn_elapsed_t = 0.0
    self.force_turn_repulse_count = 0
    self.turn_pulse_timer = 0.0

    # misc
    self.prev_desire_enabled = False
    self.desireLog = ""

    # externally readable flags
    self.lane_change_available_left = False
    self.lane_change_available_right = False

  # ─────────────────────────────────────────────
  # params/model
  # ─────────────────────────────────────────────
  def _update_params_periodic(self):
    if self.frame % 100 == 0:
      self.laneChangeNeedTorque = self.params.get_int("LaneChangeNeedTorque")
      self.laneChangeBsd = self.params.get_int("LaneChangeBsd")
      self.laneLineCheck = self.params.get_int("LaneLineCheck")
      self.laneChangeDelay = self.params.get_float("LaneChangeDelay") * 0.1
      self.turnAssistMode = self.params.get_int("TurnAssistMode")

  def _check_desire_state(self, modeldata, carstate, maneuver_type):
    desire_state = modeldata.meta.desireState
    orientation_rate = abs(modeldata.orientationRate.z[5])
    orientation_rate_future = abs(modeldata.orientationRate.z[15])

    self.turn_desire_state = (desire_state[1] + desire_state[2]) > 0.1

    if self.force_turn_active:
      self.turn_disable_count = 0
    elif maneuver_type == "turn" and abs(carstate.steeringAngleDeg) > 80 and orientation_rate_future < orientation_rate:
      self.turn_disable_count = int(10.0 / DT_MDL)
    else:
      self.turn_disable_count = max(0, self.turn_disable_count - 1)

  # ─────────────────────────────────────────────
  # blinkers/ATC (원본 로직 유지, side 계산은 별개)
  # ─────────────────────────────────────────────
  def _update_driver_blinker(self, carstate):
    st = carstate.leftBlinker * 1 + carstate.rightBlinker * 2
    changed = st != self.driver_blinker_state
    self.driver_blinker_state = st

    enabled = st in (BLINKER_LEFT, BLINKER_RIGHT)
    if self.laneChangeNeedTorque < 0:
      enabled = False
    return st, changed, enabled

  def _update_atc_blinker(self, carrotMan, driver_blinker_state, remote=None):
    atc_type = carrotMan.atcType
    atc_blinker_state = BLINKER_NONE

    # 유지 카운트는 DesireHelper에서 관리
    if self.carrot_lane_change_count > 0:
      atc_blinker_state = self.carrot_blinker_state
    elif remote in ('laneLeft', 'laneRight'):
      self.carrot_lane_change_count = int(0.2 / DT_MDL)
      self.carrot_blinker_state = BLINKER_LEFT if remote == 'laneLeft' else BLINKER_RIGHT
      atc_blinker_state = self.carrot_blinker_state
    elif carrotMan.carrotCmdIndex != self.carrot_cmd_index_last and carrotMan.carrotCmd == "LANECHANGE":
      self.carrot_cmd_index_last = carrotMan.carrotCmdIndex
      self.carrot_lane_change_count = int(0.2 / DT_MDL)
      self.carrot_blinker_state = BLINKER_LEFT if carrotMan.carrotArg == "LEFT" else BLINKER_RIGHT
      atc_blinker_state = self.carrot_blinker_state
    elif atc_type in ("turn left", "turn right"):
      if self.atc_active != 2:
        atc_blinker_state = BLINKER_LEFT if atc_type == "turn left" else BLINKER_RIGHT
        self.atc_active = 1
        self.blinker_ignore = False
    elif atc_type in ("fork left", "fork right", "atc left", "atc right"):
      if self.atc_active != 2:
        atc_blinker_state = BLINKER_LEFT if atc_type in ("fork left", "atc left") else BLINKER_RIGHT
        self.atc_active = 1
    else:
      self.atc_active = 0

    # 충돌 시 ATC 무효
    if driver_blinker_state != BLINKER_NONE and atc_blinker_state != BLINKER_NONE and driver_blinker_state != atc_blinker_state:
      atc_blinker_state = BLINKER_NONE
      self.atc_active = 2

    atc_desire_enabled = atc_blinker_state in (BLINKER_LEFT, BLINKER_RIGHT)

    # blinker_ignore
    if driver_blinker_state == BLINKER_NONE:
      self.blinker_ignore = False
    if self.blinker_ignore:
      atc_blinker_state = BLINKER_NONE
      atc_desire_enabled = False

    # 타입 변경 1프레임 무시
    if self.atc_type != atc_type:
      atc_desire_enabled = False
    self.atc_type = atc_type

    # carrot: what ATC actually asks for, after every suppression above. selfdrived
    # watches this for its rising edge, so the announcement lands when the blinker
    # comes on rather than when the car is already moving.
    self.atc_blinker = 1 if atc_blinker_state == BLINKER_LEFT else 2 if atc_blinker_state == BLINKER_RIGHT else 0

    return atc_blinker_state, atc_desire_enabled

  # ─────────────────────────────────────────────
  # per-side processing (핵심: 좌/우 모두 매 프레임 계산)
  # ─────────────────────────────────────────────
  def _process_sides(self, carstate, modeldata, radarState):
    # geometry (좌/우)
    # left: outer laneLines[0], current laneLines[1], edge[0], cur_prob laneLineProbs[1]
    self.left.update_lane_geometry(
      modeldata.laneLines[0], modeldata.laneLineProbs[0],
      modeldata.laneLines[1],
      modeldata.roadEdges[0],
      cur_prob=modeldata.laneLineProbs[1],
    )
    # right: outer laneLines[3], current laneLines[2], edge[1], cur_prob laneLineProbs[2]
    self.right.update_lane_geometry(
      modeldata.laneLines[3], modeldata.laneLineProbs[3],
      modeldata.laneLines[2],
      modeldata.roadEdges[1],
      cur_prob=modeldata.laneLineProbs[2],
    )

    # lane line info (HUD용 raw는 기존대로 leftLaneLine/rightLaneLine)
    self.left.update_lane_line_info(carstate.leftLaneLine)
    self.right.update_lane_line_info(carstate.rightLaneLine)

    # BSD 설정
    ignore_bsd = (self.laneChangeBsd < 0)

    # obstacles
    v_ego = carstate.vEgo
    self.left.update_obstacles(v_ego, radarState.leadLeft, carstate.leftBlindspot, ignore_bsd,
                               bsd_hold_sec=2.0, radar_objects=radarState.leadsLeft)
    self.right.update_obstacles(v_ego, radarState.leadRight, carstate.rightBlindspot, ignore_bsd,
                                bsd_hold_sec=2.0, radar_objects=radarState.leadsRight)

    # compute available (include BSD+object)
    if self.laneLineCheck >= 1:
      left_line_ok = self.left.lane_line_info_mod in (0, 5)
      right_line_ok = self.right.lane_line_info_mod in (0, 5)
    else:
      # Hyundai lane color: 0 none, 1 white, 2 yellow, 3 blue. Only yellow blocks a lane change.
      left_line_ok = self.left.lane_line_info_raw // 10 != 2
      right_line_ok = self.right.lane_line_info_raw // 10 != 2
    self.left.compute_lane_change_available(lane_line_info_lt_20=left_line_ok, ignore_bsd=ignore_bsd)
    self.right.compute_lane_change_available(lane_line_info_lt_20=right_line_ok, ignore_bsd=ignore_bsd)

    self.left.update_triggers()
    self.right.update_triggers()

    # externally readable
    self.lane_change_available_left = self.left.lane_change_available
    self.lane_change_available_right = self.right.lane_change_available

  def _get_selected_side(self, blinker_state: int) -> SideState:
    return self.left if blinker_state == BLINKER_LEFT else self.right

  @staticmethod
  def _is_last_lane(side: SideState) -> bool:
    return side.lane_exist_count.counter <= 0 and not side.lane_change_available_geom

  @staticmethod
  def _nav_turn_hint(carrotMan):
    x_turn_info = int(getattr(carrotMan, "xTurnInfo", -1))
    x_dist = float(getattr(carrotMan, "xDistToTurn", 0.0))
    if x_turn_info == NAV_TURN_INFO_LEFT:
      return BLINKER_LEFT, x_dist
    if x_turn_info == NAV_TURN_INFO_RIGHT:
      return BLINKER_RIGHT, x_dist
    return BLINKER_NONE, x_dist

  @staticmethod
  def _signed_turn_torque(blinker_dir: int, steering_torque: float) -> float:
    # Driver steeringTorque is positive for left, negative for right.
    if blinker_dir == BLINKER_LEFT:
      return float(steering_torque)
    if blinker_dir == BLINKER_RIGHT:
      return float(-steering_torque)
    return 0.0

  @staticmethod
  def _signed_steer_angle(blinker_dir: int, steering_angle_deg: float) -> float:
    # steeringAngleDeg is positive for left, negative for right.
    if blinker_dir == BLINKER_LEFT:
      return float(steering_angle_deg)
    if blinker_dir == BLINKER_RIGHT:
      return float(-steering_angle_deg)
    return 0.0

  def _clear_force_turn(self, *, rearm: bool = False):
    self.force_turn_latched_dir = BLINKER_NONE
    self.force_turn_source = "none"
    self.force_turn_active = False
    self.force_turn_mode1_dir = BLINKER_NONE
    self.force_turn_peak_steer_deg = 0.0
    self.force_turn_elapsed_t = 0.0
    self.force_turn_repulse_count = 0
    if rearm:
      self.force_turn_armed = True
      self.force_turn_completed_dir = BLINKER_NONE

  def _advance_force_turn_progress(self, turn_dir: int, carstate) -> bool:
    """Update peak steering angle and elapsed time; return True if turn has finished straightening."""
    signed_steer = self._signed_steer_angle(turn_dir, getattr(carstate, "steeringAngleDeg", 0.0))
    if signed_steer > self.force_turn_peak_steer_deg:
      self.force_turn_peak_steer_deg = signed_steer
    if float(carstate.vEgo) >= TURN_ASSIST_PAUSE_SPEED:
      self.force_turn_elapsed_t += DT_MDL

    unwind_thresh = min(
      FORCE_TURN_UNWIND_MAX_DEG,
      max(FORCE_TURN_UNWIND_MIN_DEG, FORCE_TURN_UNWIND_RATIO * self.force_turn_peak_steer_deg),
    )
    unwound = self.force_turn_peak_steer_deg >= FORCE_TURN_COMPLETE_PEAK_DEG and signed_steer <= unwind_thresh
    timed_out = self.force_turn_elapsed_t >= FORCE_TURN_MAX_SEC
    return unwound or timed_out

  def _update_force_turn(self, carstate, carrotMan, lateral_active: bool,
                         below_lane_change_speed: bool, trailer_maneuver_blocked: bool,
                         driver_st: int, driver_changed: bool, atc_st: int, atc_enabled: bool) -> int:
    driver_has_blinker = driver_st in (BLINKER_LEFT, BLINKER_RIGHT)
    nav_dir, nav_dist = self._nav_turn_hint(carrotMan)
    nav_in_window = nav_dir != BLINKER_NONE and NAV_TURN_DIST_MIN_M <= nav_dist <= NAV_TURN_DIST_MAX_M
    nav_in_exit_window = nav_dir != BLINKER_NONE and NAV_TURN_EXIT_DIST_MIN_M <= nav_dist <= NAV_TURN_EXIT_DIST_MAX_M

    if nav_dir != self.force_turn_nav_dir_last:
      if not driver_has_blinker:
        self.force_turn_armed = True
        self.force_turn_completed_dir = BLINKER_NONE
      self.force_turn_nav_dir_last = nav_dir

    # Re-arm once the driver cycles the blinker or exits the current intersection window.
    if driver_has_blinker and driver_changed:
      self.force_turn_armed = True
      self.force_turn_completed_dir = BLINKER_NONE
      self.turn_disable_count = 0
    elif not driver_has_blinker and not nav_in_exit_window:
      self.force_turn_armed = True
      self.force_turn_completed_dir = BLINKER_NONE

    if self.turnAssistMode <= 0 or not lateral_active or not below_lane_change_speed or trailer_maneuver_blocked:
      self._clear_force_turn(rearm=self.turnAssistMode <= 0)
      return BLINKER_NONE

    if self.turnAssistMode == 1:
      self.force_turn_latched_dir = BLINKER_NONE
      self.force_turn_source = "none"
      if driver_has_blinker:
        cand_dir = driver_st
      elif atc_enabled and self.atc_type in ("turn left", "turn right") and nav_in_window and atc_st in (BLINKER_LEFT, BLINKER_RIGHT):
        cand_dir = atc_st
      else:
        cand_dir = BLINKER_NONE

      if cand_dir == BLINKER_NONE or cand_dir == self.force_turn_completed_dir:
        self._clear_force_turn(rearm=False)
        return BLINKER_NONE

      if cand_dir != self.force_turn_mode1_dir:
        self.force_turn_mode1_dir = cand_dir
        self.force_turn_peak_steer_deg = max(0.0, self._signed_steer_angle(cand_dir, getattr(carstate, "steeringAngleDeg", 0.0)))
        self.force_turn_elapsed_t = 0.0
        self.force_turn_repulse_count = 0
      elif self._advance_force_turn_progress(cand_dir, carstate):
        self.force_turn_completed_dir = cand_dir
        self.turn_disable_count = int(FORCE_TURN_COMPLETE_DISABLE_SEC / DT_MDL)
        self._clear_force_turn(rearm=False)
        return BLINKER_NONE

      self.force_turn_active = True
      return cand_dir

    # TurnAssistMode >= 2: engage forced turn desire only on an intentional driver nudge
    # toward either the driver blinker (priority) or active navigation turn guidance.
    torque = float(carstate.steeringTorque)
    if self.force_turn_latched_dir == BLINKER_NONE:
      if driver_has_blinker:
        cand_dir, cand_source = driver_st, "driver"
      elif nav_in_window:
        cand_dir, cand_source = nav_dir, "nav"
      else:
        cand_dir, cand_source = BLINKER_NONE, "none"

      in_engage_speed = TURN_ASSIST_MIN_ENGAGE_SPEED <= float(carstate.vEgo) <= TURN_ASSIST_MAX_ENGAGE_SPEED
      if (self.force_turn_armed and in_engage_speed and cand_dir != BLINKER_NONE and
          cand_dir != self.force_turn_completed_dir and
          self._signed_turn_torque(cand_dir, torque) >= TURN_ASSIST_TORQUE_THRESHOLD):
        self.force_turn_latched_dir = cand_dir
        self.force_turn_source = cand_source
        self.force_turn_armed = False
        self.force_turn_active = True
        self.force_turn_peak_steer_deg = max(0.0, self._signed_steer_angle(cand_dir, getattr(carstate, "steeringAngleDeg", 0.0)))
        self.force_turn_elapsed_t = 0.0
        self.force_turn_repulse_count = 0
        return cand_dir

      self.force_turn_active = False
      return BLINKER_NONE

    # Already latched: check opposing torque, source cancellation, or turn completion.
    latched_dir = self.force_turn_latched_dir
    if self._signed_turn_torque(latched_dir, torque) <= -TURN_ASSIST_TORQUE_THRESHOLD:
      self.force_turn_completed_dir = latched_dir
      self.turn_disable_count = int(FORCE_TURN_COMPLETE_DISABLE_SEC / DT_MDL)
      self._clear_force_turn(rearm=False)
      return BLINKER_NONE

    if self.force_turn_source == "driver":
      if not driver_has_blinker or driver_st != latched_dir:
        self._clear_force_turn(rearm=not driver_has_blinker)
        return BLINKER_NONE
    elif self.force_turn_source == "nav":
      if driver_has_blinker:
        if driver_st != latched_dir:
          self._clear_force_turn(rearm=True)
          return BLINKER_NONE
        self.force_turn_source = "driver"
      elif nav_dir != latched_dir or not nav_in_exit_window:
        self._clear_force_turn(rearm=True)
        return BLINKER_NONE

    if self._advance_force_turn_progress(latched_dir, carstate):
      self.force_turn_completed_dir = latched_dir
      self.turn_disable_count = int(FORCE_TURN_COMPLETE_DISABLE_SEC / DT_MDL)
      self._clear_force_turn(rearm=False)
      return BLINKER_NONE

    self.force_turn_active = True
    return latched_dir

  # ─────────────────────────────────────────────
  # main update
  # ─────────────────────────────────────────────
  def update(self, carstate, modeldata, lateral_active, lane_change_prob, carrotMan, radarState):
    self.frame += 1
    self._update_params_periodic()

    # counts
    self.carrot_lane_change_count = max(0, self.carrot_lane_change_count - 1)
    self.lane_change_delay = max(0.0, self.lane_change_delay - DT_MDL)

    v_ego = carstate.vEgo
    below_lane_change_speed = v_ego < LANE_CHANGE_SPEED_MIN
    trailer_maneuver_blocked = carstate.trailerConnected

    # per-side compute (좌/우 모두)
    self._process_sides(carstate, modeldata, radarState)
    if trailer_maneuver_blocked:
      self.left.lane_change_available = False
      self.right.lane_change_available = False
      self.lane_change_available_left = False
      self.lane_change_available_right = False
      self.auto_lane_change_enable = False
      self.next_lane_change = False
      self.desireLog = "TRAILER:MANEUVER_BLOCKED"

    # desire state from model
    self._check_desire_state(modeldata, carstate, self.maneuver_type)

    # blinkers
    driver_st, driver_changed, driver_enabled = self._update_driver_blinker(carstate)
    remote = self.bluetooth_commands.read(allowed=(lateral_active and carstate.canValid and
      not below_lane_change_speed and not trailer_maneuver_blocked))
    atc_st, atc_enabled = self._update_atc_blinker(carrotMan, driver_st, remote)

    forced_dir = self._update_force_turn(
      carstate, carrotMan, lateral_active, below_lane_change_speed, trailer_maneuver_blocked,
      driver_st, driver_changed, atc_st, atc_enabled,
    )

    desire_enabled = driver_enabled or atc_enabled
    blinker_state = driver_st if driver_enabled else atc_st
    if self.force_turn_active and forced_dir in (BLINKER_LEFT, BLINKER_RIGHT):
      desire_enabled = True
      blinker_state = forced_dir
      self.turn_disable_count = 0

    # 선택된 side (FSM은 이 side만 참고)
    side = self._get_selected_side(blinker_state) if blinker_state in (BLINKER_LEFT, BLINKER_RIGHT) else None
    atc_lane_change_requested = (
      atc_enabled and
      self.atc_type in ("fork left", "fork right", "atc left", "atc right")
    )
    atc_lane_change_manual_only = (
      atc_enabled and
      not driver_enabled and
      self.atc_type in ("fork left", "atc left")
    )
    atc_lane_change_only = atc_lane_change_requested and not driver_enabled
    # Do not treat a blocked->available retry as permission to cross solid/unknown lines.
    # Geometry-based ATC at the last lane still works when the lane/road edge opens up.
    atc_lane_change_retry_line_blocked = (
      atc_lane_change_only and
      side is not None and
      side.lane_line_info_mod not in (0, 5)
    )

    # auto lane change trigger (기존 로직 유지하되 side 기반)
    auto_lane_change_trigger = False
    if desire_enabled and side is not None and not trailer_maneuver_blocked:
      # carrot_lane_change_count>0이면 강제 허용
      if self.carrot_lane_change_count > 0:
        auto_lane_change_trigger = side.lane_change_available
      else:
        # 기존 조건: edge_available + (trigger or appeared) + not side_object_detected
        auto_lane_change_trigger = (
          self.auto_lane_change_enable and
          (not atc_lane_change_manual_only) and
          side.edge_available and
          (side.lane_available_trigger or side.lane_appeared) and
          (not side.side_object_detected) and
          (side.bsd_hold_counter == 0)
        )
      self.desireLog = (
        f"{side.name}:ALC={self.auto_lane_change_enable}, "
        #f"L={side.lane_available},E={side.edge_available}, "
        #f"T={side.lane_available_trigger},A={side.lane_appeared}, "
        #f"OBJ={side.side_object_detected},BSD={side.bsd_hold_counter>0}"
      )
    else:
      self.auto_lane_change_enable = False
      self.next_lane_change = False

    # ───────────────────────── FSM ─────────────────────────
    if not lateral_active or self.lane_change_timer > LANE_CHANGE_TIME_MAX or trailer_maneuver_blocked:
      self.lane_change_state = LaneChangeState.off
      self.lane_change_direction = LaneChangeDirection.none
      self.turn_direction = TurnDirection.none
      self.maneuver_type = "none"

    elif self.desire_disable_count > 0:
      self.lane_change_state = LaneChangeState.off
      self.lane_change_direction = LaneChangeDirection.none
      self.turn_direction = TurnDirection.none
      self.maneuver_type = "none"

    else:
      # classify maneuver type using selected side
      if desire_enabled and side is not None:
        new_type = classify_maneuver_type(
          blinker_state=blinker_state,
          carstate=carstate,
          side=side,
          turn_desire_state=self.turn_desire_state,
          atc_type=self.atc_type,
          old_type=self.maneuver_type,
        )
      else:
        new_type = "none"

      if trailer_maneuver_blocked and new_type in ("lane_change", "turn"):
        new_type = "none"
      elif self.force_turn_active and desire_enabled:
        new_type = "turn"

      # switching rules
      if self.force_turn_active and new_type == "turn":
        self.maneuver_type = "turn"
        self.lane_change_state = LaneChangeState.off
      elif self.maneuver_type == "lane_change" and new_type == "turn" and self.lane_change_state not in (
        LaneChangeState.preLaneChange, LaneChangeState.laneChangeStarting
      ):
        self.maneuver_type = "turn"
        self.lane_change_state = LaneChangeState.off
      elif self.lane_change_state in (LaneChangeState.off, LaneChangeState.preLaneChange):
        self.maneuver_type = new_type

      # ─ TURN mode ─
      if desire_enabled and self.maneuver_type == "turn" and self.enable_turn_desires:
        self.lane_change_state = LaneChangeState.off
        if self.turn_disable_count > 0:
          self.turn_direction = TurnDirection.none
          self.lane_change_direction = LaneChangeDirection.none
        else:
          self.turn_direction = TurnDirection.turnLeft if blinker_state == BLINKER_LEFT else TurnDirection.turnRight
          self.lane_change_direction = self.turn_direction

      # ─ Lane change FSM ─
      else:
        self.turn_direction = TurnDirection.none

        if self.lane_change_state == LaneChangeState.off:
          driver_desire_started = driver_enabled and driver_changed
          if desire_enabled and (not self.prev_desire_enabled or driver_desire_started) and \
             not below_lane_change_speed and side is not None:
            self.lane_change_state = LaneChangeState.preLaneChange
            self.lane_change_ll_prob = 1.0
            self.lane_change_delay = self.laneChangeDelay

            # 맨 끝 차선이 아니면, ATC 자동 차선변경 비활성
            # (원본 유지: 차선 존재하거나 geom 가능하면 auto off, 아니면 on)
            self.auto_lane_change_enable = self._is_last_lane(side)
            self.next_lane_change = False

        elif self.lane_change_state == LaneChangeState.preLaneChange:
          if side is None:
            self.lane_change_state = LaneChangeState.off
            self.lane_change_direction = LaneChangeDirection.none
          else:
            self.lane_change_direction = LaneChangeDirection.left if blinker_state == BLINKER_LEFT else LaneChangeDirection.right

            # torque direction cond
            torque_cond = (carstate.steeringTorque > 0) if blinker_state == BLINKER_LEFT else (carstate.steeringTorque < 0)
            torque_applied = carstate.steeringPressed and torque_cond

            # BSD config
            ignore_bsd = (self.laneChangeBsd < 0)
            block_lanechange_bsd = (self.laneChangeBsd == 1)
            bsd_active = (side.bsd_hold_counter > 0) and (not ignore_bsd)
            side_clear_without_line = (side.lane_available or side.edge_available) and \
                                      (not side.side_object_detected) and (not bsd_active)
            atc_driver_confirm = atc_lane_change_requested and driver_enabled
            atc_geometry_release = atc_lane_change_only and auto_lane_change_trigger
            atc_line_release = (atc_driver_confirm or atc_geometry_release) and side_clear_without_line

            # Arm automatic ATC only after this side has actually become the last lane.
            # Keep it latched so a newly appearing lane can start the maneuver later.
            if atc_lane_change_only and self._is_last_lane(side):
              self.auto_lane_change_enable = True

            if not desire_enabled or below_lane_change_speed:
              self.lane_change_state = LaneChangeState.off
              self.lane_change_direction = LaneChangeDirection.none
            else:
              # 차선변경 시작 조건:
              # - side.lane_change_available는 BSD+object 포함(요구사항)
              # - 하지만 BSD 중에도 torque override 허용해야 하므로, BSD 분기를 별도로 둠(원본 동작 유지)
              # LaneLineCheck=2: 실선에서도 토크 override 허용
              solid_line_blocked = (self.laneLineCheck >= 2) and (not side.lane_change_available_geom) and \
                                   (side.lane_available or side.edge_available)
              block_released = side.lane_change_available_released
              # A BSD/radar release must not start pure ATC unless ATC was armed at a last lane.
              # Driver blinkers retain the existing retry behavior.
              block_released_auto = block_released and (driver_enabled or self.auto_lane_change_enable) and \
                                    not atc_lane_change_retry_line_blocked
              start_gate = (side.lane_change_available_geom and self.lane_change_delay == 0) or \
                           side.lane_line_info_edge_detect or solid_line_blocked or block_released_auto or atc_line_release
              if start_gate:
                if solid_line_blocked:
                  if atc_line_release or (torque_applied and not (bsd_active and block_lanechange_bsd)):
                    self.lane_change_state = LaneChangeState.laneChangeStarting
                elif bsd_active:
                  if torque_applied and (not block_lanechange_bsd):
                    self.lane_change_state = LaneChangeState.laneChangeStarting
                elif self.laneChangeNeedTorque > 0 or self.next_lane_change:
                  if torque_applied:
                    self.lane_change_state = LaneChangeState.laneChangeStarting
                elif driver_enabled:
                  # driver blinker면 바로 시작(원본 유지)
                  # 단, object/bzd 막힘은 side.lane_change_available에서 걸림
                  if side.lane_change_available or atc_line_release:
                    self.lane_change_state = LaneChangeState.laneChangeStarting
                else:
                  if torque_applied or ((not atc_lane_change_manual_only) and (
                    auto_lane_change_trigger or side.lane_line_info_edge_detect or block_released_auto
                  )):
                    # 여기서는 시작 직전 안전성 체크
                    if side.lane_change_available or atc_line_release:
                      self.lane_change_state = LaneChangeState.laneChangeStarting

        elif self.lane_change_state == LaneChangeState.laneChangeStarting:
          self.lane_change_ll_prob = max(self.lane_change_ll_prob - 2 * DT_MDL, 0.0)
          if lane_change_prob < 0.02 and self.lane_change_ll_prob < 0.01:
            self.lane_change_state = LaneChangeState.laneChangeFinishing

        elif self.lane_change_state == LaneChangeState.laneChangeFinishing:
          self.lane_change_ll_prob = min(self.lane_change_ll_prob + DT_MDL, 1.0)
          if self.lane_change_ll_prob > 0.99:
            self.lane_change_direction = LaneChangeDirection.none
            if desire_enabled:
              self.lane_change_state = LaneChangeState.preLaneChange
              self.next_lane_change = True
            else:
              self.lane_change_state = LaneChangeState.off

    # timer
    if self.lane_change_state in (LaneChangeState.off, LaneChangeState.preLaneChange):
      self.lane_change_timer = 0.0
    else:
      self.lane_change_timer += DT_MDL

    # commit last per-side
    self.left.commit_last()
    self.right.commit_last()

    self.prev_desire_enabled = desire_enabled

    # 반대 방향 토크로 cancel (기존 유지)
    steering_pressed_cancel = carstate.steeringPressed and (
      (carstate.steeringTorque < 0 and blinker_state == BLINKER_LEFT) or
      (carstate.steeringTorque > 0 and blinker_state == BLINKER_RIGHT)
    )
    if steering_pressed_cancel and self.lane_change_state != LaneChangeState.off:
      self.lane_change_direction = LaneChangeDirection.none
      self.lane_change_state = LaneChangeState.off
      self.blinker_ignore = True

    # final desire
    if self.turn_direction != TurnDirection.none:
      self.desire = TURN_DESIRES[self.turn_direction]
      self.lane_change_direction = self.turn_direction
      can_repulse = (
        self.force_turn_active and
        self.force_turn_peak_steer_deg < FORCE_TURN_PEAK_COMMIT_DEG and
        self.force_turn_repulse_count < FORCE_TURN_MAX_REPULSES and
        not self.turn_desire_state
      )
      if can_repulse:
        self.turn_pulse_timer += DT_MDL
        if self.turn_pulse_timer >= TURN_DESIRE_REPULSE_SEC - 1e-6:
          self.turn_pulse_timer = 0.0
          self.force_turn_repulse_count += 1
          self.desire = log.Desire.none
      else:
        self.turn_pulse_timer = 0.0
    else:
      self.desire = DESIRES[self.lane_change_direction][self.lane_change_state]
      self.turn_pulse_timer = 0.0

    # keep pulse
    if self.lane_change_state in (LaneChangeState.off, LaneChangeState.laneChangeStarting):
      self.keep_pulse_timer = 0.0
    elif self.lane_change_state == LaneChangeState.preLaneChange:
      self.keep_pulse_timer += DT_MDL
      if self.keep_pulse_timer > 1.0:
        self.keep_pulse_timer = 0.0
      elif self.desire in (log.Desire.keepLeft, log.Desire.keepRight):
        self.desire = log.Desire.none

    return self.desire
