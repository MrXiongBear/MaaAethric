"""注册自定义组件，并保留旧导入入口。"""
from __future__ import annotations

from maa.custom_action import CustomAction
from maa.custom_recognition import CustomRecognition
from maa.resource import Resource
from custom.rules import ROOM_WORD, COMPLETE_WORD
from custom.floor_explore import ResultTitleReco
from custom.combat import (
    CombatCastFortressAct,
    CombatDefeatSkipAct,
    CombatRerollEscapeAct,
    CombatVictoryContinueAct,
    DefeatScreenReco,
    PressToFightConfirmAct,
    PressToFightReco,
    SummonCountReco,
    VictoryScreenReco,
    wait_for_combat_panel,
)
from custom.floor_explore import (
    BossFloorStepAct,
    ChestPriorityReco,
    ChooseUniquePathAct,
    DpadPassableReco,
    ExploreNormalFloorAct,
    LeaveCompletedMonumentAct,
    MinimapMonsterReco,
    MonsterTagReco,
    ROOM_COMPLETE_CONTINUE_ROI,
    ROOM_COMPLETE_TITLE_ROI,
    ROOM_SETTLED_HINTS,
    RoomCompleteContinueAct,
    SelectAndOpenChestAct,
    find_bottom_continue_point,
    is_monster_tag_text,
    monster_targets_within_one_hop,
    texts_hint_room_settled,
)
from custom.monument_entry import (
    CARD_SELECT_RETRY_OFFSET_PX,
    ENTER_BTN_ROI,
    LOWER_CARD_ABOVE_ENTER_BTN_PX,
    LOWER_CARD_CLICK_X,
    LOWER_CARD_TEXT_KEYWORDS,
    LOWER_CARD_TEXT_ROI,
    LOWER_CARD_Y_MAX,
    LOWER_CARD_Y_MIN,
    MODAL_READY_POLL_S,
    MODAL_READY_SETTLE_S,
    MODAL_READY_TIMEOUT_S,
    RecordTimerAndLeaveAct,
    SelectEventCardAndOpenAct,
    apply_card_select_offset,
    find_enter_button_point,
    find_lower_card_text_point,
    is_resume_button_text,
    texts_hint_modal_ready,
)
from custom.overworld import (
    DRAWER_CLOSE_PT,
    DRAWER_LIST_ROI,
    DRAWER_READY_MAX_CD_MIN,
    DRAWER_TOGGLE_PT,
    DailyBadgeOnOverworldReco,
    EnterDailySlotAct,
    MAP_MATCH_SCALES,
    MAP_MATCH_THRESHOLD,
    MONUMENT_MAP_META,
    PIN_BOTTOM_BUTTONS,
    PIN_CLICK_Y_MAX,
    PIN_LEFT_ZONE_X_MAX,
    PIN_LEFT_ZONE_Y_MAX,
    TravelToMonumentAct,
    collect_drawer_cd,
    ctrl_drag_no_inertia,
    daily_slot_remaining,
    drawer_row_is_ready,
    match_map_template,
    parse_drawer_cd_minutes,
    pick_floating_tag_center,
    pick_grass_point_near,
    pin_hits_bottom_button,
    resume_journey_point,
    scale_click_offset,
)
from custom.rules import (
    EVENT_MONUMENT_FLOORS,
    PRESS_TO_FIGHT_MAX_NOT_READY,
    PRESS_TO_FIGHT_SUPPRESS_SEC,
)
from custom.runtime import (
    BOTTOM_BUTTON_AVOID,
    RuntimeHub,
    avoid_bottom_buttons,
    configure_interaction_jitter,
    ctrl_long_press,
    install_click_jitter,
    jitter_offset,
    parse_json_param,
    run_ocr_items,
    wait_scene_steady,
    wait_until,
)
from custom.screen_state import (
    FLOOR1_PATH_KEYWORDS,
    FLOOR_JUMP_CONFIRM_FRAMES,
    FLOOR_JUMP_CONFIRM_SEC,
    FLOOR_JUMP_DEBOUNCE_STEP,
    FLOOR_REVERT_CONFIRM_FRAMES,
    FLOOR_REVERT_CONFIRM_SEC,
    LEAVE_CONFIRM_NO_HINTS,
    LEAVE_CONFIRM_OCR_Y_MIN,
    LEAVE_CONFIRM_TITLE_HINTS,
    LEAVE_CONFIRM_YES_HINTS,
    LEAVE_ROOM_BUTTON_PT,
    NORMAL_FLOOR_MARKERS,
    PRESS_TO_FIGHT_HINT,
    RoomFloorReco,
    WORLD_MAP_KEYWORDS,
    apply_monotonic_floor_guard,
    apply_total_floors_lock,
    classify_screen_state,
    correct_room1_misread,
    detect_world_map_ui,
    exit_monument_room,
    exit_monument_room_or_abort,
    find_close_x_button,
    find_leave_confirm_click_point,
    find_map_locate_button,
    find_press_to_fight_button,
    floor1_evidence,
    has_leave_room_button,
    is_active_combat_command_panel,
    is_clean_overworld_image,
    is_wrong_monument_mode,
    leave_confirm_point,
    texts_hint_leave_confirm,
    texts_hint_press_to_fight,
)


# ==================== 统一注册入口 ====================


def register_all_custom_components(resource: Resource, hub: RuntimeHub) -> None:
    """将全部自定义识别器与自定义动作注册至 MaaFramework Resource。"""
    recognitions: dict[str, CustomRecognition] = {
        "MonumentTitleReco": ResultTitleReco(hub, COMPLETE_WORD),
        "RoomTitleReco": ResultTitleReco(hub, ROOM_WORD),
        "SummonCountReco": SummonCountReco(hub),
        "ChestPriorityReco": ChestPriorityReco(hub),
        "MinimapMonsterReco": MinimapMonsterReco(hub),
        "RoomFloorReco": RoomFloorReco(hub),
        "PressToFightReco": PressToFightReco(hub),
        "DpadPassableReco": DpadPassableReco(hub),
        "MonsterTagReco": MonsterTagReco(hub),
        "DefeatScreenReco": DefeatScreenReco(hub),
        "VictoryScreenReco": VictoryScreenReco(hub),
        "DailyBadgeOnOverworldReco": DailyBadgeOnOverworldReco(hub),
    }
    actions: dict[str, CustomAction] = {
        "TravelToMonumentAct": TravelToMonumentAct(hub),
        "SelectEventCardAndOpenAct": SelectEventCardAndOpenAct(hub),
        "RecordTimerAndLeaveAct": RecordTimerAndLeaveAct(hub),
        "EnterDailySlotAct": EnterDailySlotAct(hub),
        "ChooseUniquePathAct": ChooseUniquePathAct(hub),
        "ExploreNormalFloorAct": ExploreNormalFloorAct(hub),
        "SelectAndOpenChestAct": SelectAndOpenChestAct(hub),
        "RoomCompleteContinueAct": RoomCompleteContinueAct(hub),
        "BossFloorStepAct": BossFloorStepAct(hub),
        "PressToFightConfirmAct": PressToFightConfirmAct(hub),
        "LeaveCompletedMonumentAct": LeaveCompletedMonumentAct(hub),
        "CombatRerollEscapeAct": CombatRerollEscapeAct(hub),
        "CombatCastFortressAct": CombatCastFortressAct(hub),
        "CombatVictoryContinueAct": CombatVictoryContinueAct(hub),
        "CombatDefeatSkipAct": CombatDefeatSkipAct(hub),
    }

    for name, reco in recognitions.items():
        if not resource.register_custom_recognition(name, reco):
            raise RuntimeError(f"注册自定义识别器失败: {name}")

    for name, act in actions.items():
        if not resource.register_custom_action(name, act):
            raise RuntimeError(f"注册自定义动作失败: {name}")
