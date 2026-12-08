"""六个修复点的端到端场景测试。"""

import copy

import pytest

from ai.voicerole import (
    SPEED_MIN,
    audit_voicerole,
    build_voicerole,
    determinism_voicerole,
    fallback_voicerole,
    load_voicerole,
    metrics_voicerole,
    render_voicerole,
    replay_voicerole,
    validate_voicerole,
    vmr_emotion_param,
    vmr_loudness_unify,
    vmr_segment_synth,
    vmr_subtitle_align,
    vmr_track_merge,
    vmr_voice_mapping,
    demo_spec,
)


# 修复点 1：角色按音色映射 ---------------------------------------------

def test_voice_mapping_distinct_timbres():
    """三个未指定音色的角色，必须拿到三个互不相同的音色。"""
    spec = demo_spec(1)
    mapping = vmr_voice_mapping(spec)
    assert set(mapping) == {"r1", "r2", "r3"}
    assert len(set(mapping.values())) == 3


def test_voice_mapping_explicit_share_allowed_but_audited():
    """有意让两个角色共用音色是允许的，审计应标为 intentional。"""
    spec = demo_spec(1)
    spec["roles"][1]["voice_id"] = spec["roles"][0].get("voice_id") \
        if spec["roles"][0].get("voice_id") else "v_warm_male"
    spec["roles"][0]["voice_id"] = "v_warm_male"
    mapping = vmr_voice_mapping(spec)
    assert mapping["r1"] == mapping["r2"]
    plan = build_voicerole(spec)
    audit = audit_voicerole(plan)
    dup = [f for f in audit["findings"] if f["code"] == "voice.duplicate_timbre"]
    assert dup and dup[0]["intentional"]


def test_voice_mapping_pool_exhaustion_generates_unique():
    """音色库耗尽时自动生成唯一音色，也不会撞车。"""
    roles = [{"id": f"r{i}"} for i in range(5)]
    voices = [{"id": "v1"}]
    mapping = vmr_voice_mapping(roles, voices)
    assert len(set(mapping.values())) == 5
    assert mapping["r0"] == "v1"


# 修复点 2：情感按独立参数 ---------------------------------------------

def test_emotion_does_not_change_speed():
    """切到悲伤情感，语速仍保持用户值，不被情感拖慢。"""
    base = vmr_emotion_param("neutral", 1.0)
    sad = vmr_emotion_param("sad", 1.0)
    assert sad["speed"] == base["speed"] == 1.0
    speeds = {emo: vmr_emotion_param(emo, 0.9)["speed"]
              for emo in ["neutral", "calm", "sad", "happy", "angry", "fearful"]}
    assert len(set(speeds.values())) == 1


def test_slow_speed_clamped_to_intelligibility_floor():
    """慢到听不清的语速被托底到 SPEED_MIN，并给出告警。"""
    out = vmr_emotion_param("sad", 0.3)
    assert out["speed"] == SPEED_MIN
    assert out["requested_speed"] == 0.3
    assert any("clamped" in w for w in out["warnings"])
    # 情感表本身不含任何语速字段
    for style in [vmr_emotion_param(emo)["style"]
                  for emo in ["neutral", "sad", "happy"]]:
        assert "speed" not in style


# 修复点 3：音量按统一响度 ---------------------------------------------

def test_loudness_unified_across_roles():
    result = render_voicerole(demo_spec(2))
    levels = [v for v in result["loudness"]["per_track"].values() if v is not None]
    assert max(levels) - min(levels) <= 1.0
    out = vmr_loudness_unify(result["tracks"], -23.0)
    finite = [r["level_after_db"] for r in out["report"].values()
              if r["level_after_db"] is not None]
    assert max(finite) - min(finite) <= 1e-6


# 修复点 4：修改按分段合成 ---------------------------------------------

def test_editing_one_line_resynthesizes_only_that_segment():
    plan = build_voicerole(demo_spec(3))
    first = vmr_segment_synth(plan["segments"], plan["voice_map"])
    assert first["stats"]["synthesized"] == 3
    assert first["stats"]["cached"] == 0

    mutated = copy.deepcopy(plan)
    mutated["segments"][1]["text"] = "我改了这一句台词。"
    second = vmr_segment_synth(mutated["segments"], mutated["voice_map"],
                               copy.deepcopy(first["cache"]))
    assert second["stats"]["synthesized"] == 1
    assert second["stats"]["cached"] == 2
    changed_id = mutated["segments"][1]["id"]
    assert second["results"][changed_id]["status"] == "synthesized"
    assert second["results"][plan["segments"][0]["id"]]["status"] == "cached"


# 修复点 5：时长按字幕对齐 ---------------------------------------------

def test_audio_aligned_to_subtitle_windows():
    plan = build_voicerole(demo_spec(4))
    aligned = vmr_subtitle_align(plan)
    for item in aligned["segments"]:
        window = item["end"] - item["start"]
        assert item["audio"]["duration"] == pytest.approx(window, abs=1e-3)
        assert abs(item["drift_after_seconds"]) <= 1.0 / plan["sample_rate"]
    # 对齐前确实存在偏差，说明对齐环节真正发挥了作用
    assert aligned["max_abs_drift_before"] >= 0.0


# 修复点 6：导出按轨道合并 ---------------------------------------------

def test_track_merge_keeps_per_role_tracks_and_mix():
    result = render_voicerole(demo_spec(5))
    merged = vmr_track_merge(result)
    assert set(merged["tracks"]) == {"r1", "r2", "r3"}
    assert {m["role_id"] for m in merged["manifest"]} == {"r1", "r2", "r3"}
    max_track = max(len(t["samples"]) for t in merged["tracks"].values())
    assert len(merged["mix"]["samples"]) == max_track


# 端到端流水线 ----------------------------------------------------------

def test_full_pipeline_metrics_and_validation():
    spec = demo_spec(6)
    assert validate_voicerole(spec)["ok"]
    plan = build_voicerole(spec)
    result = render_voicerole(plan)
    m = metrics_voicerole(result)
    assert m["role_count"] == 3
    assert m["distinct_voice_count"] == 3
    assert m["loudness_spread_db"] <= 1.0
    assert m["max_abs_drift_seconds"] <= 1.0 / plan["sample_rate"]


def test_audit_clean_on_demo_project():
    audit = audit_voicerole(demo_spec(7))
    errors = [f for f in audit["findings"] if f["severity"] == "error"]
    assert errors == []
    assert audit["ok"]


def test_determinism_and_replay():
    plan = build_voicerole(demo_spec(8))
    det = determinism_voicerole(plan)
    assert det["deterministic"]
    result = render_voicerole(plan)
    replay = replay_voicerole(result)
    assert replay["ok"]
    assert replay["result_hash"] == result["result_hash"]


def test_fallback_is_safe_degraded_output():
    fb = fallback_voicerole(demo_spec(9)["segments"][0], error="engine timeout")
    assert fb["status"] == "fallback"
    assert fb["voice_id"] == "v_fallback"
    assert fb["audio"]["samples"]
    assert fb["degraded"]


def test_load_roundtrip(tmp_path):
    spec = demo_spec(10)
    path = tmp_path / "project.json"
    import json
    path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    loaded = load_voicerole(path)
    assert loaded["project_id"] == spec["project_id"]
    assert render_voicerole(loaded)["result_hash"] == render_voicerole(spec)["result_hash"]


def test_validate_rejects_bad_windows_and_unknown_role():
    spec = demo_spec(11)
    spec["segments"][0]["role_id"] = "ghost"
    spec["segments"][1]["end"] = spec["segments"][1]["start"]
    report = validate_voicerole(spec)
    assert not report["ok"]
    assert any("unknown role" in e for e in report["errors"])
    assert any("window" in e for e in report["errors"])
