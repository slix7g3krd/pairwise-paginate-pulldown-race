"""六项修复的仓库内行为测试（在 15 个契约用例之外补充真实断言）。

运行：python -m pytest -q

这些用例既验证 ``fn(1)`` 确定性演示证据，也直接驱动核心引擎场景，
对应题目给出的六条修复要求：
请求按刷新世代隔离 / 页码按游标推进 / 占位按实际条数 /
结束按总量判定 / 失败按快照还原 / 响应按序号丢弃。
"""

import json

import pytest

import mobile.pagination as mod


ENTRIES = [
    "pag_generation", "pag_cursor", "pag_placeholder_count",
    "pag_end_by_total", "pag_snapshot_restore", "pag_drop_stale",
    "load_pagination", "build_pagination", "render_pagination",
    "validate_pagination", "metrics_pagination", "audit_pagination",
    "fallback_pagination", "determinism_pagination", "replay_pagination",
]


# ---------------------------------------------------------------- 契约健壮性

@pytest.mark.parametrize("name", ENTRIES)
def test_all_entries_demo_return_ok_dict(name):
    result = getattr(mod, name)(1)
    assert isinstance(result, dict)
    assert result.get("ok") is True


@pytest.mark.parametrize("name", ENTRIES)
def test_all_entries_tolerate_empty_none_and_garbage(name):
    fn = getattr(mod, name)
    assert isinstance(fn(), dict)
    assert isinstance(fn(None), dict)
    assert isinstance(fn({"tracks": [None, 123, {"cues": "bad"}],
                         "value": object()}), dict)


# ---------------------------------------------------------------- 1. 刷新世代隔离

def test_generation_reproduces_legacy_race_numbers():
    r = mod.pag_generation(1)
    assert r["ok"] is True and r["fix_verified"] is True
    leg = r["legacy"]
    # 首入：refresh@1 + loadmore@2；刷新回调重置页码后再次 loadmore 仍是 @2
    assert leg["request_pages"] == [1, 2, 2]
    assert leg["page_request_counts"] == {"1": 1, "2": 2}
    assert leg["page2_request_count"] == 2
    assert leg["page3_request_count"] == 0
    assert leg["first_missing_page"] == 3
    assert 3 in leg["missing_pages"] and 4 in leg["missing_pages"] and 5 in leg["missing_pages"]
    # 第二页响应被应用两次 -> 5 条重复行，唯一条目只有 10 条
    assert leg["duplicate_rows"] == 5
    assert leg["unique_item_count"] == 10


def test_generation_fixed_coalesces_and_covers_every_cursor():
    r = mod.pag_generation(1)
    fx = r["entry_race"]["fixed"]
    # 首页刷新 cursor=0，之后游标 5/10/15/20 逐批推进
    assert fx["cursor_path"] == [0, 5, 10, 15, 20]
    assert fx["load_cursors"] == [5, 10, 15, 20]
    assert fx["entry_load_coalesced"] is True
    assert fx["entry_load_reason"] == "coalesced-with-refresh"
    assert fx["missing_cursors"] == []
    assert fx["final_item_count"] == 23
    assert fx["unique_item_count"] == 23
    assert fx["ended"] is True


def test_generation_refresh_race_discards_old_generation_response():
    r = mod.pag_generation(1)
    race = r["refresh_generation_race"]
    assert race["stale_response_dropped"] is True
    assert race["drop_reason"] == "stale-generation"
    assert race["stale_payload_committed"] is False
    assert race["new_generation"] == 2
    assert all(d["reason"] == "stale-generation" for d in race["drop_log"])


def test_generation_custom_config():
    r = mod.pag_generation({"total": 10, "page_size": 2})
    assert r["ok"] and r["fix_verified"] is True
    fx = r["entry_race"]["fixed"]
    assert fx["cursor_path"] == [0, 2, 4, 6, 8]
    assert fx["unique_item_count"] == 10
    assert r["legacy"]["first_missing_page"] == 3


# ---------------------------------------------------------------- 2. 游标推进

def test_cursor_advances_only_after_commit_by_actual_count():
    r = mod.pag_cursor(1)
    assert r["fix_verified"] is True
    assert r["variable_batch_counts"] == [5, 3, 7, 4]
    assert r["cursor_path_committed"] == [0, 5, 8, 15, 19]
    for step in r["steps"]:
        assert step["cursor_after_issue"] == step["cursor_before"]
        assert step["cursor_after_commit"] == step["cursor_before"] + step["actual_count"]
        assert step["advanced_on_commit_only"] is True


def test_cursor_failed_response_keeps_position_and_retry_succeeds():
    r = mod.pag_cursor(1)
    fp = r["failure_probe"]
    assert fp["failure_did_not_advance_cursor"] is True
    assert fp["cursor_after_failed_response"] == 0
    assert fp["retry_target_cursor"] == 0
    assert fp["retry_succeeded"] is True
    assert fp["cursor_after_retry"] == 3


def test_cursor_legacy_shared_page_skips_failed_page():
    r = mod.pag_cursor(1)
    gap = r["legacy_page_gap"]
    assert gap["first_request_page"] == 2
    assert gap["page_after_failed_response"] == 2
    assert gap["next_request_page"] == 3
    assert gap["gap_page"] == 2 and gap["skipped_page"] is True


def test_cursor_custom_variable_batches():
    r = mod.pag_cursor({"batches": [2, 2, 3]})
    assert r["ok"] and r["fix_verified"] is True
    assert r["cursor_path_committed"] == [0, 2, 4, 7]


# ---------------------------------------------------------------- 3. 占位按实际条数

def test_placeholder_counts_and_heights_match():
    r = mod.pag_placeholder_count(1)
    assert r["fix_verified"] is True
    batches = r["batches"]
    assert [b["actual_count"] for b in batches] == [4, 7, 5, 3]
    for b in batches:
        assert b["fixed_skeleton_count"] == b["actual_count"]
        assert b["count_matches_actual"] is True
        assert b["height_matches_content"] is True
        assert b["fixed_height_jump_px"] == 0.0
        assert b["fixed_scroll_drift_px"] == 0.0
    # 旧固定 5 条骨架在四类变长批次上的跳动（行高 72/112/168 + 间距 12）
    assert r["legacy_max_abs_jump_px"] == 264.0
    assert r["legacy_total_scroll_drift_px"] == 540.0
    assert r["fixed_max_abs_jump_px"] == 0.0
    assert r["fixed_total_scroll_drift_px"] == 0.0
    assert r["scroll_position_stable"] is True


def test_placeholder_uniform_count_probe_exact_jumps():
    r = mod.pag_placeholder_count(1)
    jumps = [p["legacy_jump_px"] for p in r["uniform_count_probe"]]
    # 固定骨架 5 行 *88 + 4*12 = 488；实际 n 行高度 = 88n + 12(n-1)
    assert jumps == [-100.0, 200.0, 0.0, -200.0]
    assert all(p["fixed_jump_px"] == 0.0 for p in r["uniform_count_probe"])


def test_placeholder_custom_batch():
    r = mod.pag_placeholder_count(
        {"batches": [{"count": 2, "kinds": ["text", "card"]}]})
    assert r["ok"] and r["fix_verified"] is True
    b = r["batches"][0]
    assert b["actual_count"] == 2 and b["fixed_height_jump_px"] == 0.0


# ---------------------------------------------------------------- 4. 结束按总量

def test_end_by_total_stops_at_total_and_blocks_extra_pulls():
    r = mod.pag_end_by_total(1)
    assert r["fix_verified"] is True
    fx = r["fixed"]
    assert fx["batch_counts"] == [5, 5, 5, 5, 3]
    assert fx["cumulative_cursor"] == [5, 10, 15, 20, 23]
    assert fx["ended"] is True
    assert fx["end_reason"] == "loaded>=total"
    assert fx["extra_load_attempts"] == 3
    assert fx["extra_blocked"] == 3
    assert fx["block_reasons"] == ["ended-by-total"] * 3
    assert fx["empty_page_requests"] == 0
    assert fx["requests_after_end"] == 0


def test_end_legacy_repeats_empty_page_forever():
    r = mod.pag_end_by_total(1)
    leg = r["legacy"]
    assert leg["request_pages"] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert leg["empty_pages_requested"] == [6, 7, 8]
    assert leg["repeated_empty_requests"] == 3
    assert leg["ended"] is False
    assert leg["total_marker"] == 23


def test_end_custom_total_and_page_size():
    r = mod.pag_end_by_total({"total": 12, "page_size": 4})
    assert r["ok"] and r["fix_verified"] is True
    assert r["fixed"]["batch_counts"] == [4, 4, 4]
    assert r["fixed"]["cumulative_cursor"] == [4, 8, 12]
    assert r["fixed"]["extra_blocked"] == 3
    assert r["legacy"]["empty_pages_requested"] == [4, 5, 6]


# ---------------------------------------------------------------- 5. 快照还原

def test_snapshot_restore_after_refresh_failure():
    r = mod.pag_snapshot_restore(1)
    assert r["fix_verified"] is True
    ev = r["snapshot"]
    assert ev["exact_restore"] is True
    assert ev["deep_copy_isolation"] is True
    assert ev["scroll_preserved"] is True
    assert ev["retry_recovers"] is True

    ff = ev["fixed_after_fail"]
    assert ff["item_count"] == 10
    assert ff["item_ids"] == [f"item-{i:03d}" for i in range(1, 11)]
    assert ff["cursor"] == 10
    assert ff["scroll_top_px"] == 1200.0
    assert ff["blank"] is False and ff["list_kept_visible"] is True
    assert ff["retry_available"] is True
    assert ff["footer_state"] == "error-retry"
    assert ff["retry_button"] is not None
    assert ff["retry_button"]["label"] == "重新加载"

    fr = ev["fixed_after_retry"]
    assert fr["retry_applied"] is True
    assert fr["item_ids"] == [f"item-{i:03d}" for i in range(1, 6)]
    assert fr["cursor"] == 5
    assert fr["error"] is None

    leg = r["legacy_after_fail"]
    assert leg["blank"] is True
    assert leg["item_count"] == 0
    assert leg["retry_entry"] is False
    assert leg["retry_button"] is None


def test_snapshot_custom_loaded_batches_and_scroll():
    r = mod.pag_snapshot_restore({"loaded_batches": 3, "scroll_top_px": 800})
    assert r["ok"] and r["fix_verified"] is True
    snap = r["snapshot"]["snapshot"]
    assert snap["cursor"] == 15 and len(snap["item_ids"]) == 15
    assert snap["scroll_top_px"] == 800.0
    assert r["snapshot"]["exact_restore"] is True


# ---------------------------------------------------------------- 6. 序号丢弃

def test_drop_stale_reverse_arrival_keeps_newest():
    r = mod.pag_drop_stale(1)
    assert r["fix_verified"] is True
    assert r["arrival_order"] == [3, 2, 1]
    guard = r["sequence_guard"]
    assert guard["applied_order"] == [3]
    assert guard["final_revision"] == 3
    assert guard["dropped_count"] == 2
    assert [d["seq"] for d in guard["dropped"]] == [2, 1]
    assert all(d["reason"] == "seq<=applied" for d in guard["dropped"])

    legacy = r["legacy_unchecked"]
    assert legacy["applied_order"] == [3, 2, 1]
    assert legacy["final_revision"] == 1
    assert legacy["stale_overwrite"] is True

    triple = r["triple_queue_dedupe"]
    assert triple["triggers"] == 3
    assert triple["issued"] == 1
    assert triple["blocked"] == 2

    ctrl = r["controller_out_of_order"]
    assert ctrl["final_revision"] == 3
    stale_res = [x for x in ctrl["resolutions"] if x["seq"] != 3]
    assert all(x["dropped"] is True for x in stale_res)


def test_drop_stale_custom_order_runs_without_error():
    r = mod.pag_drop_stale({"arrival_order": [3, 1, 2]})
    assert r["ok"] is True
    assert r["sequence_guard"]["final_revision"] == 3
    assert r["sequence_guard"]["dropped_count"] == 2


# ---------------------------------------------------------------- 生命周期流水线

def test_load_demo_and_json_file(tmp_path):
    ld = mod.load_pagination(1)
    assert ld["ok"] is True
    assert ld["total"] == 23 and ld["item_count"] == 23
    assert [b["count"] for b in ld["batch_plan"]] == [5, 5, 5, 5, 3]

    feed = tmp_path / "feed.json"
    feed.write_text(json.dumps({
        "total": 4, "page_size": 2,
        "items": [{"id": "a", "kind": "text"}, {"id": "b", "kind": "card"},
                  {"id": "c", "kind": "image"}, {"id": "d", "kind": "text"}],
    }), encoding="utf-8")
    loaded = mod.load_pagination({"path": str(feed)})
    assert loaded["ok"] is True
    assert loaded["item_count"] == 4 and loaded["total"] == 4
    assert loaded["page_size"] == 2
    assert [it["id"] for it in loaded["items"]] == ["a", "b", "c", "d"]

    missing = mod.load_pagination({"path": str(tmp_path / "nope.json")})
    assert missing["ok"] is False and isinstance(missing["error"], str)


def test_build_pipeline_all_six_requirements():
    b = mod.build_pagination(1)
    assert b["ok"] is True and b["pipeline_ok"] is True
    assert b["all_requirements_met"] is True
    assert b["summary"]["requirements_met"] == 6
    assert b["summary"]["requirements_total"] == 6
    assert b["summary"]["canonical_events"] == 26
    assert b["summary"]["canonical_transitions"] == 26
    assert all(c["met"] for c in b["canonical_checks"])
    assert {r["id"] for r in b["requirements"]} == {
        "generation", "cursor", "placeholder_count", "end_by_total",
        "snapshot_restore", "drop_stale"}


def test_render_produces_frames_through_end_state():
    r = mod.render_pagination(1)
    assert r["ok"] is True
    assert r["frame_count"] == 26
    assert r["rendered_rows"] == 23
    assert "end" in r["footer_states"]
    assert r["skeleton_frames"] >= 1
    last = r["frames"][-1]["view"]
    assert last["count"] == 23 and last["footer_state"] == "end"


def test_validate_defaults_and_bad_configs():
    v = mod.validate_pagination(1)
    assert v["ok"] is True and v["valid_config"] is True
    assert v["checks_passed"] == v["checks_total"] == 7
    assert v["bad_config_rejected"] is True
    assert v["bad_probe_count"] == 10
    assert len(v["bad_config_issues"]) >= 9

    bad = mod.validate_pagination({"page_size": 0, "total": -1})
    assert bad["ok"] is False
    assert bad["valid_config"] is False
    assert bad["issues"]


def test_metrics_counters_consistent():
    m = mod.metrics_pagination(1)
    assert m["ok"] is True and m["all_requirements_met"] is True
    assert m["requirements_met"] == 6 and m["requirements_total"] == 6
    c = m["counters"]
    assert c["items_committed_final"] == 23
    assert c["cursor_final"] == 23
    assert c["stale_generation_dropped"] == 1
    assert c["end_attempts_blocked"] == 3
    assert c["snapshot_restores"] == 1
    assert c["refresh_retries"] == 1
    assert c["coalesced_with_refresh"] == 1
    assert c["duplicate_enqueues_blocked"] == 3
    assert c["empty_page_requests"] == 0
    assert c["legacy_repeated_empty_requests"] == 3
    assert c["placeholder_fixed_max_jump_px"] == 0.0
    assert c["drop_stale_guard_dropped"] == 2


def test_audit_eight_stages_all_ok():
    a = mod.audit_pagination(1)
    assert a["ok"] is True and a["passed"] is True
    assert a["all_stages_ran"] is True and a["stage_count"] == 8
    assert a["violations"] == []
    assert [e["stage"] for e in a["events"]] == [
        "load", "build", "generation_isolation", "cursor_advance",
        "placeholder_count", "end_by_total", "snapshot_restore", "sequence_drop"]
    assert all(e["status"] == "ok" for e in a["events"])


def test_fallback_garbage_battery_and_error_state():
    f = mod.fallback_pagination(1)
    assert f["ok"] is True
    assert f["all_safe"] is True
    assert f["all_errors_structured"] is True
    assert f["probes_ok"] == f["probes_total"] == 14
    assert f["raised_probes"] == []
    assert f["structured_errors"] == []

    e = mod.fallback_pagination({"error": "网络断了"})
    assert e["ok"] is True
    assert e["fallback_state"]["user_can_retry"] is True
    assert e["fallback_state"]["retry_button"] is not None
    assert e["structured_error"]["recoverable"] is True


def test_determinism_hashes_identical():
    d = mod.determinism_pagination(1)
    assert d["ok"] is True
    assert d["deterministic"] is True and d["identical"] is True
    assert d["hashes"][0] == d["hashes"][1]
    assert len(d["hash"]) == 64
    # 第三次运行仍然一致
    assert mod.determinism_pagination(1)["hash"] == d["hash"]


def test_replay_canonical_script_and_custom_script():
    r = mod.replay_pagination(1)
    assert r["ok"] is True
    assert r["events"] == 26
    assert r["transitions"] == 26
    assert r["canonical"] is True
    assert r["all_requirements_met"] is True
    assert r["final"]["counters"]["items_committed"] == 23
    assert r["final"]["ended"] is True
    # 每个事件恰好一条迁移
    assert len(r["transition_records"]) == r["events"]

    custom = [
        {"type": "entry"},
        {"type": "resolve", "seq": 1, "ok": True,
         "items": [{"id": "x1", "kind": "text"}], "total": 1, "next_offset": 1},
    ]
    cr = mod.replay_pagination(custom)
    assert cr["events"] == 2 and cr["transitions"] == 2
    assert cr["final"]["item_ids"] == ["x1"]
    assert cr["final"]["ended"] is True


# ---------------------------------------------------------------- 引擎直接不变量

def test_controller_generation_and_seq_invariants():
    ctrl = mod.PaginationController(total=6, page_size=2)
    r1 = ctrl.begin_refresh()
    assert r1["request"]["seq"] == 1 and ctrl.generation == 1
    ctrl.resolve({"seq": 1, "items": mod.slice_items(0, 2, mod.demo_catalog(6)),
                  "total": 6, "next_offset": 2})
    lm = ctrl.request_load_more()
    assert lm["issued"] is True and lm["request"]["cursor"] == 2
    # 同一游标在途再次触发被去重
    again = ctrl.request_load_more()
    assert again["issued"] is False and again["reason"] == "same-cursor-in-flight"
    ctrl.resolve({"seq": lm["request"]["seq"],
                  "items": mod.slice_items(2, 2, mod.demo_catalog(6)),
                  "total": 6, "next_offset": 4})
    # 最后一批达到总量 -> 终态拦截
    last = ctrl.request_load_more()
    ctrl.resolve({"seq": last["request"]["seq"],
                  "items": mod.slice_items(4, 2, mod.demo_catalog(6)),
                  "total": 6, "next_offset": 6})
    assert ctrl.ended is True and ctrl.end_reason == "loaded>=total"
    blocked = ctrl.request_load_more()
    assert blocked["issued"] is False and blocked["reason"] == "ended-by-total"
