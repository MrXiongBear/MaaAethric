"""回放 12 月 15 日角色、通知、退塔和装备结算现场。"""
from unittest.mock import patch
from custom.engine import build_maa_engine, ocr_screen_items
from custom.mock_controller import MockScreenshotController
from custom.combat import gear_continue
from custom.monument_guard import MonumentGuard, banner_action, free_conversion, refresh_minutes, status_class
from custom.raid_vision import Frame
from tests.support import sample_path, read_image_unicode


def run_guard_tests(config):
    def shot(key):
        return read_image_unicode(sample_path("monument_class/"+key+".png"))

    mock = MockScreenshotController()
    _, ctrl, tasker, hub = build_maa_engine(config, mock)
    def read(im):
        return ocr_screen_items(tasker, hub, im)
    guard = MonumentGuard(ctrl, hub, read)
    def sequence(names):
        mock.clear_events()
        frames = iter(read_image_unicode(sample_path("local_raid/"+s+".png"))
                      if s in ("enabled","options") else shot(s) for s in names.split())
        mock.set_image(next(frames))
        mock.on_click_hook = lambda x,y: next(frames)
    with patch.object(hub, "sleep", return_value=True):
        sequence("banner_next banner_close mon_world mon_menu mon_beo mon_list mon_next mon_detail mon_chosen mon_next mon_status mon_menu mon_world enabled options mon_world")
        guard.ensure_summoner()
        events = [(e.x,e.y) for e in mock.events]
        assert len(events)==15 and all(x>605 and y<105 for x,y in events[:2]), events
        enabled = read_image_unicode(sample_path("local_raid/enabled.png"))
        assert events[-2]==Frame(enabled,read(enabled)).raid_label()
        assert events[5]==(665,72), events
        assert abs(events[6][0]-540)<25 and abs(events[7][1]-762)<20
        sequence("mon_world mon_menu mon_beo beo_notice mon_list mon_next mon_detail mon_detail mon_chosen mon_next mon_status mon_menu mon_world options mon_world")
        guard.ensure_summoner()
        events = [(e.x,e.y) for e in mock.events]
        assert len(events)==14 and events[3]==(656,61) and events[4]==(665,72),events
        assert events[6]==events[7] and abs(events[7][1]-762)<20
        print("[PASS] 职业页突发副本横幅安全收起，召唤师免费转换无响应复核后仅补一次")
        sequence("mon_world mon_menu mon_status mon_menu mon_world options mon_world")
        guard.ensure_summoner()
        assert len(mock.events)==6 and hub.session.summoner_verified
        assert mock.events[-2].x>600 and mock.events[-1].y>1130
        assert Frame(enabled,[]).layer() is None
        print("[PASS] 纪念碑跑图前只取消已勾选的显示副本，已关闭不反选，无标题不认")
        name=hub.monument_order[-1]
        hub.state.record_monument_opened(name)
        opened=hub.state.timers["monuments"][name]["opened_at"]
        sequence("mon_world refresh mon_world")
        assert guard.sync_door_timer(name) and len(mock.events)==2
        assert mock.events[1].y>1130 and abs(mock.events[1].x-360)<20
        hub.state.sync_remaining_from_game(name,3600)
        assert 5035 < hub.state.get_remaining_cooldown(name) <= 5040
        assert opened==hub.state.timers["monuments"][name]["opened_at"]
    detail=guard.see(shot("mon_detail"))
    detail.text+="购买"
    assert not free_conversion(detail)
    assert not status_class(detail)
    assert not refresh_minutes(guard.see(shot("refresh")),hub.monument_order[0])
    assert not banner_action(Frame(shot("mon_world"),[("移除",[608,40,70,40],1)]))
    print("[PASS] 顶部通知翻页与关闭、贝奥切回召唤师、专精核对、免切换、详情 84 分钟优先于粗略整点")
    mock.clear_events()
    mock.on_click_hook=None
    hub.state.set_current_monument(name)
    mock.set_image_sequence([shot("defeat_step_0")]*2+[shot("defeat_step_1")]+[shot("unknown_modal")]*5+[shot("mon_world")])
    assert tasker.post_task("HandleCombatDefeat",{"HandleCombatDefeat":{"timeout":2000}}).wait().succeeded
    assert len(mock.events)==2 and hub.session.defeated==name
    print("[PASS] 两页战败后连续五帧暗屏，只点击两次，回图确认后跳过")
    touch=shot("loot_touch")
    assert gear_continue(touch,"已获苦难装备！")
    for text in ("胜利","每日奖励已获苦难装备","战败已获苦难装备",""):
        assert gear_continue(touch,text) is None
    hub.begin_monument()
    sequence("loot_touch room9")
    assert tasker.post_task("HandleCombatVictory",{"HandleCombatVictory":{"next":[],"timeout":2400}}).wait().succeeded
    assert len(mock.events)==1 and abs(mock.events[0].y-1155)<25
    print("[PASS] 以斯拉第 9 层苦难装备、继续被触点遮挡、关闭后不重复点击")
