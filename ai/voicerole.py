"""多角色旁白配音核心模块。

对应六个缺陷修复点：

1. 角色按音色映射 ``vmr_voice_mapping``
   —— 角色与音色 (voice_id) 显式映射，默认分配保证不同角色不会撞音色；
2. 情感按独立参数 ``vmr_emotion_param``
   —— 情感只影响风格参数，语速是独立参数且有可懂度托底，二者不耦合；
3. 音量按统一响度 ``vmr_loudness_unify``
   —— 各角色轨道按目标响度 (LUFS 风格的 dB 指标) 归一，导出响度一致；
4. 修改按分段合成 ``vmr_segment_synth``
   —— 以分段指纹驱动缓存，改一句台词只重新合成对应分段；
5. 时长按字幕对齐 ``vmr_subtitle_align``
   —— 每段音频重采样到字幕窗口长度，时间轴与字幕严格对齐；
6. 导出按轨道合并 ``vmr_track_merge``
   —— 保留每个角色的独立轨道，再合并出总混音与导出清单。

模块只依赖标准库，音频用确定性的浮点波形表示，便于缓存、对齐与重放校验。
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from pathlib import Path

# ---------------------------------------------------------------------------
# 常量与情感表
# ---------------------------------------------------------------------------

SAMPLE_RATE = 16000
CHAR_SECONDS = 0.12          # 每个字的基准时长
SPEED_MIN = 0.75             # 语速托底：低于该值会慢到听不清
SPEED_MAX = 1.5
DEFAULT_TARGET_LOUDNESS = -23.0   # 统一目标响度 (dBFS/RMS 口径)
GAIN_LIMIT_DB = 12.0         # 单轨增益限制，避免静音段被暴力放大
EPS = 1e-9
FALLBACK_VOICE = "v_fallback"

# 情感风格表：只有音高/能量等风格参数，**没有语速**。
# 情感永远不驱动语速，语速由用户独立设置。
EMOTION_STYLES = {
    "neutral": {"pitch": 0.0, "energy": 1.0},
    "calm":    {"pitch": -0.5, "energy": 0.9},
    "sad":     {"pitch": -2.0, "energy": 0.85},
    "happy":   {"pitch": 2.0, "energy": 1.1},
    "angry":   {"pitch": 1.5, "energy": 1.25},
    "fearful": {"pitch": 1.0, "energy": 0.8},
}


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------

def _rng(seed):
    """由整数种子构造确定性伪随机数生成器 (LCG)。"""
    state = seed & 0xFFFFFFFF

    def nxt():
        nonlocal state
        state = (state * 1664525 + 1013904223) & 0xFFFFFFFF
        return state / 0xFFFFFFFF

    return nxt


def _hash_json(obj):
    payload = json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _hash_samples(samples, ndigits=5):
    """对波形做稳定哈希，分块处理避免大列表一次性序列化。"""
    h = hashlib.sha256()
    buf = []
    for x in samples:
        buf.append(f"{round(x, ndigits):.5f}")
        if len(buf) >= 4096:
            h.update((",".join(buf) + ",").encode("utf-8"))
            buf.clear()
    if buf:
        h.update(",".join(buf).encode("utf-8"))
    return h.hexdigest()


def _rms(samples):
    if not samples:
        return 0.0
    return math.sqrt(sum(x * x for x in samples) / len(samples))


def _level_db(samples):
    rms = _rms(samples)
    if rms <= EPS:
        return -math.inf
    return 20.0 * math.log10(rms)


def _resample(samples, target_n):
    """线性插值重采样到目标采样点数（纯 Python，确定性）。"""
    n = len(samples)
    target_n = max(1, int(target_n))
    if target_n == n:
        return samples[:]
    if n == 1:
        return samples * target_n
    out = [0.0] * target_n
    denom = max(1, target_n - 1)
    for j in range(target_n):
        x = j * (n - 1) / denom
        i0 = int(x)
        i1 = min(n - 1, i0 + 1)
        frac = x - i0
        out[j] = samples[i0] * (1.0 - frac) + samples[i1] * frac
    return out


def _place(track, offset, samples):
    """把一段波形放到轨道的 offset 位置，重叠处相加。"""
    offset = max(0, int(offset))
    end = offset + len(samples)
    if end > len(track):
        track.extend([0.0] * (end - len(track)))
    for i, x in enumerate(samples):
        track[offset + i] += x


# ---------------------------------------------------------------------------
# 内置演示工程（也用于整数入参的契约调用，如 fn(1)）
# ---------------------------------------------------------------------------

def demo_spec(seed=1):
    """构造三角色旁白演示工程。

    角色均未显式指定音色，由 ``vmr_voice_mapping`` 分配互不相同的音色；
    悲伤情感段语速仍为 1.0（情感与语速解耦）；字幕窗口与原始音频时长
    故意存在偏差，由字幕对齐环节消除。
    """
    return {
        "project_id": f"demo-{seed}",
        "narration": {"id": "n1", "title": "示例旁白"},
        "voices": [
            {"id": "v_warm_male", "timbre": "warm_male"},
            {"id": "v_clear_female", "timbre": "clear_female"},
            {"id": "v_mature_narrator", "timbre": "mature_narrator"},
        ],
        "roles": [
            {"id": "r1", "name": "角色甲"},
            {"id": "r2", "name": "角色乙"},
            {"id": "r3", "name": "角色丙"},
        ],
        "segments": [
            {"id": "s1", "role_id": "r1",
             "text": "夜色沉沉，路灯把影子拉得很长。",
             "emotion": "neutral", "speed": 1.0,
             "start": 0.0, "end": 3.0},
            {"id": "s2", "role_id": "r2",
             "text": "我真的舍不得离开。",
             "emotion": "sad", "speed": 1.0,
             "start": 3.0, "end": 4.6},
            {"id": "s3", "role_id": "r3",
             "text": "别难过，我们还会再见的。",
             "emotion": "calm", "speed": 1.0,
             "start": 4.6, "end": 6.8},
        ],
        "sample_rate": SAMPLE_RATE,
        "target_loudness": DEFAULT_TARGET_LOUDNESS,
    }


def _coerce_spec(obj):
    """把多种入参形态归一为 spec 字典。"""
    if isinstance(obj, bool):
        raise TypeError("unsupported spec type: bool")
    if isinstance(obj, int):
        return demo_spec(obj)
    if isinstance(obj, (str, Path)):
        return load_voicerole(obj)
    if isinstance(obj, dict):
        if "spec" in obj and "roles" not in obj and "segments" not in obj:
            return obj["spec"]
        return copy.deepcopy(obj)
    if isinstance(obj, list):
        return {"roles": list(obj), "segments": []}
    raise TypeError(f"unsupported spec type: {type(obj)!r}")


def _normalize_spec(spec):
    spec = copy.deepcopy(spec)
    spec.setdefault("project_id", "project")
    spec.setdefault("roles", [])
    spec.setdefault("segments", [])
    spec.setdefault("sample_rate", SAMPLE_RATE)
    spec.setdefault("target_loudness", DEFAULT_TARGET_LOUDNESS)
    for i, role in enumerate(spec["roles"]):
        role.setdefault("id", f"r{i + 1}")
    for i, seg in enumerate(spec["segments"]):
        seg.setdefault("id", f"s{i + 1}")
        seg.setdefault("emotion", "neutral")
        seg.setdefault("speed", 1.0)
    if not spec.get("subtitles"):
        spec["subtitles"] = [
            {"id": s["id"], "start": s.get("start", 0.0),
             "end": s.get("end", 0.0), "text": s.get("text", "")}
            for s in spec["segments"]
        ]
    return spec


def _is_plan(obj):
    return isinstance(obj, dict) and "voice_map" in obj and "segments" in obj


def _is_result(obj):
    return isinstance(obj, dict) and "mix" in obj and "tracks" in obj and "plan" in obj


# ---------------------------------------------------------------------------
# 修复点 1：角色按音色映射
# ---------------------------------------------------------------------------

def vmr_voice_mapping(roles, voices=None):
    """返回 ``{role_id: voice_id}`` 映射。

    - 角色显式声明的 ``voice_id`` 优先（有意共享音色是允许的）；
    - 未声明的角色从音色库按序取**尚未被占用**的音色，保证默认不撞音色；
    - 音色库耗尽时生成唯一的自动音色 id，也绝不复用别人的音色。

    入参可以是角色列表、包含 ``roles`` 的 spec/plan 字典、工程文件路径或整数。
    """
    if isinstance(roles, int):
        return vmr_voice_mapping(demo_spec(roles))
    if isinstance(roles, (str, Path)):
        return vmr_voice_mapping(load_voicerole(roles))
    if isinstance(roles, dict):
        if "voice_map" in roles and "roles" not in roles:
            return dict(roles["voice_map"])
        if "roles" in roles:
            voices = roles.get("voices", voices)
            roles = roles["roles"]
        else:
            roles = []
    roles = list(roles or [])
    pool = []
    for v in voices or []:
        pool.append(v["id"] if isinstance(v, dict) else v)

    explicit = {r["id"]: r["voice_id"] for r in roles if r.get("voice_id")}
    used = set(explicit.values())
    mapping = {}
    pool_idx = 0
    for role in roles:
        rid = role["id"]
        if rid in explicit:
            mapping[rid] = explicit[rid]
            continue
        while pool_idx < len(pool) and pool[pool_idx] in used:
            pool_idx += 1
        if pool_idx < len(pool):
            vid = pool[pool_idx]
            pool_idx += 1
        else:
            vid = f"v_auto_{len(mapping) + 1:02d}"
        used.add(vid)
        mapping[rid] = vid
    return mapping


# ---------------------------------------------------------------------------
# 修复点 2：情感按独立参数
# ---------------------------------------------------------------------------

def vmr_emotion_param(emotion=None, speed=None, intensity=None):
    """把情感与语速解析为彼此独立的合成参数。

    返回 ``emotion / speed / style / warnings``：情感表中不存在语速字段，
    切换情感不会改动语速；语速只受用户值影响，并夹紧到可懂度区间
    ``[SPEED_MIN, SPEED_MAX]``，避免“悲伤 -> 语速慢到听不清”的耦合缺陷。
    """
    if isinstance(emotion, dict):
        seg = emotion
        if speed is None:
            speed = seg.get("speed", 1.0)
        if intensity is None:
            intensity = seg.get("intensity", 1.0)
        emotion = seg.get("emotion", "neutral")
    if isinstance(emotion, int) and not isinstance(emotion, bool):
        # 契约调用 vmr_emotion_param(1)：给一组默认独立参数
        emotion = "neutral"
    warnings = []
    emotion = emotion or "neutral"
    style = EMOTION_STYLES.get(emotion)
    if style is None:
        warnings.append(f"unknown emotion {emotion!r}, fallback to neutral")
        emotion = "neutral"
        style = EMOTION_STYLES["neutral"]
    try:
        requested = float(1.0 if speed is None else speed)
    except (TypeError, ValueError):
        warnings.append(f"invalid speed {speed!r}, fallback to 1.0")
        requested = 1.0
    if requested < SPEED_MIN:
        warnings.append(
            f"speed {requested:.2f} below intelligibility floor {SPEED_MIN}, clamped")
        speed = SPEED_MIN
    elif requested > SPEED_MAX:
        warnings.append(f"speed {requested:.2f} above limit {SPEED_MAX}, clamped")
        speed = SPEED_MAX
    else:
        speed = requested
    if intensity is None:
        intensity = 1.0
    return {
        "emotion": emotion,
        "speed": speed,
        "requested_speed": requested,
        "intensity": float(intensity),
        "style": dict(style),
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# 合成原语：确定性波形 + 分段指纹
# ---------------------------------------------------------------------------

def _fingerprint(seg, voice_id):
    payload = {
        "text": seg.get("text", ""),
        "voice": voice_id,
        "emotion": seg.get("emotion", "neutral"),
        "speed": round(float(seg.get("speed", 1.0)), 4),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]


def _synth_audio(text, fingerprint, speed, sample_rate):
    """确定性假合成器：时长只取决于文本长度与语速，与情感无关。"""
    seed = int(fingerprint[:8], 16)
    rnd = _rng(seed)
    freq = 110.0 + (seed % 130)
    duration = max(1, len(text or "")) * CHAR_SECONDS / max(SPEED_MIN, float(speed))
    n = max(1, int(round(duration * sample_rate)))
    step = 2.0 * math.pi * freq / sample_rate
    samples = [
        0.35 * math.sin(step * i) + 0.05 * (rnd() - 0.5)
        for i in range(n)
    ]
    return {"sample_rate": sample_rate, "samples": samples, "duration": n / sample_rate}


# ---------------------------------------------------------------------------
# 修复点 4：修改按分段合成（指纹缓存，只重合成变化段）
# ---------------------------------------------------------------------------

def vmr_segment_synth(segments, voice_map=None, cache=None):
    """按分段指纹合成，未变化的分段直接复用缓存。

    返回 ``results / cache / stats``：``stats.synthesized`` 是本次真正
    重新合成的数量，``stats.cached`` 是命中缓存的数量。修改某一段台词
    只会改变该段指纹，因此只有该段被重新合成。
    """
    if isinstance(segments, int):
        plan = build_voicerole(demo_spec(segments))
        return vmr_segment_synth(plan["segments"], plan["voice_map"], cache)
    if isinstance(segments, (str, Path)):
        return vmr_segment_synth(load_voicerole(segments), None, cache)
    if isinstance(segments, dict):
        if "results" in segments and "cache" in segments:
            return segments
        if _is_plan(segments):
            voice_map = segments["voice_map"]
            segments = segments["segments"]
        elif "segments" in segments:
            voice_map = segments.get("voice_map", voice_map)
            segments = segments["segments"]
        else:
            segments = []
    segments = list(segments or [])
    voice_map = voice_map or {}
    cache = copy.deepcopy(cache or {})
    results = {}
    synthesized = 0
    cached_hit = 0
    for seg in segments:
        sid = seg["id"]
        vid = voice_map.get(seg.get("role_id"), FALLBACK_VOICE)
        fp = _fingerprint(seg, vid)
        prior = cache.get(sid)
        if isinstance(prior, dict) and prior.get("fingerprint") == fp:
            entry = copy.deepcopy(prior)
            entry["status"] = "cached"
            cached_hit += 1
        else:
            sr = seg.get("sample_rate", SAMPLE_RATE)
            audio = _synth_audio(seg.get("text", ""), fp, seg.get("speed", 1.0), sr)
            entry = {
                "segment_id": sid,
                "role_id": seg.get("role_id"),
                "voice_id": vid,
                "fingerprint": fp,
                "audio": audio,
                "status": "synthesized",
            }
            cache[sid] = copy.deepcopy(entry)
            synthesized += 1
        results[sid] = entry
    return {
        "results": results,
        "cache": cache,
        "stats": {
            "total": len(segments),
            "synthesized": synthesized,
            "cached": cached_hit,
        },
    }


# ---------------------------------------------------------------------------
# 修复点 3：音量按统一响度
# ---------------------------------------------------------------------------

def _unify_one(samples, target_db):
    before = _level_db(samples)
    if math.isinf(before):
        return samples[:], before, before, 0.0, True
    gain_db = target_db - before
    gain_db = max(-GAIN_LIMIT_DB, min(GAIN_LIMIT_DB, gain_db))
    gain = 10.0 ** (gain_db / 20.0)
    out = [x * gain for x in samples]
    after = _level_db(out)
    return out, before, after, gain_db, False


def _extract_tracks(tracks):
    """归一为 [(track_id, samples, sample_rate), ...]。"""
    out = []
    if isinstance(tracks, dict):
        if "tracks" in tracks and isinstance(tracks["tracks"], dict):
            src = tracks["tracks"]
        else:
            src = tracks
        for tid, audio in src.items():
            if isinstance(audio, dict) and "samples" in audio:
                out.append((tid, audio["samples"], audio.get("sample_rate", SAMPLE_RATE)))
            elif isinstance(audio, list):
                out.append((tid, audio, SAMPLE_RATE))
    else:
        for item in tracks or []:
            if isinstance(item, dict):
                tid = item.get("track_id") or item.get("role_id") or f"t{len(out)+1}"
                audio = item.get("audio", item)
                sr = audio.get("sample_rate", SAMPLE_RATE) if isinstance(audio, dict) else SAMPLE_RATE
                samples = audio["samples"] if isinstance(audio, dict) else audio
                out.append((tid, samples, sr))
            else:
                out.append((f"t{len(out)+1}", list(item), SAMPLE_RATE))
    return out


def vmr_loudness_unify(tracks, target_loudness=None):
    """把各角色轨道归一到同一目标响度。

    接受 ``{track_id: audio}``、``[{track_id, audio}]`` 或渲染结果；
    返回归一后的轨道、每轨增益与响度差 (spread)。静音轨不放大并给警告。
    """
    if isinstance(tracks, int):
        result = render_voicerole(demo_spec(tracks))
        return vmr_loudness_unify(result["tracks"], result["plan"]["target_loudness"])
    if isinstance(tracks, (str, Path)):
        tracks = render_voicerole(load_voicerole(tracks))
    if _is_result(tracks):
        target_loudness = target_loudness or tracks["plan"]["target_loudness"]
        tracks = tracks["tracks"]
    target = float(DEFAULT_TARGET_LOUDNESS if target_loudness is None else target_loudness)

    normalized = {}
    report = {}
    for tid, samples, sr in _extract_tracks(tracks):
        out, before, after, gain_db, silent = _unify_one(samples, target)
        normalized[tid] = {"sample_rate": sr, "samples": out,
                           "duration": len(out) / sr if sr else 0.0}
        report[tid] = {
            "level_before_db": None if math.isinf(before) else before,
            "level_after_db": None if math.isinf(after) else after,
            "gain_db": gain_db,
            "silent": silent,
        }
    finite = [r["level_after_db"] for r in report.values()
              if r["level_after_db"] is not None]
    spread = (max(finite) - min(finite)) if finite else 0.0
    return {
        "target_loudness": target,
        "tracks": normalized,
        "report": report,
        "spread_db": spread,
    }


# ---------------------------------------------------------------------------
# 修复点 5：时长按字幕对齐
# ---------------------------------------------------------------------------

def _windows_from(plan_or_subtitles):
    windows = {}
    if isinstance(plan_or_subtitles, dict) and "subtitles" in plan_or_subtitles:
        source = plan_or_subtitles["subtitles"]
    elif isinstance(plan_or_subtitles, dict) and "segments" in plan_or_subtitles:
        source = plan_or_subtitles["segments"]
    else:
        source = plan_or_subtitles or []
    for item in source:
        windows[item["id"]] = (float(item["start"]), float(item["end"]))
    return windows


def vmr_subtitle_align(segments, subtitles=None, sample_rate=None):
    """把每段音频时长对齐到字幕窗口 ``[start, end]``。

    接受合成计划/工程（内部先做分段合成），或 ``vmr_segment_synth`` 的结果
    加字幕表。对齐后每段采样点数恰好等于窗口长度 * 采样率，
    ``drift_after_seconds`` 为 0，时间轴与字幕一一对应。
    """
    if isinstance(segments, int):
        return vmr_subtitle_align(build_voicerole(demo_spec(segments)))
    if isinstance(segments, (str, Path)):
        return vmr_subtitle_align(build_voicerole(load_voicerole(segments)))
    if _is_result(segments):
        plan = segments["plan"]
        synth = {"results": {s["id"]: s for s in segments["segments"]}}
        windows = _windows_from(plan)
        sr = segments["mix"]["sample_rate"]
        role_lookup = {s["id"]: s["role_id"] for s in plan["segments"]}
        text_lookup = {s["id"]: s.get("text", "") for s in plan["segments"]}
    elif _is_plan(segments):
        plan = segments
        synth = vmr_segment_synth(plan["segments"], plan["voice_map"])
        windows = _windows_from(plan)
        sr = sample_rate or plan.get("sample_rate", SAMPLE_RATE)
        role_lookup = {s["id"]: s["role_id"] for s in plan["segments"]}
        text_lookup = {s["id"]: s.get("text", "") for s in plan["segments"]}
    elif isinstance(segments, dict) and "results" in segments:
        synth = segments
        windows = _windows_from(subtitles or {})
        sr = sample_rate or SAMPLE_RATE
        role_lookup = {}
        text_lookup = {}
    else:
        raise TypeError("vmr_subtitle_align expects a plan/spec or synth results")

    aligned = []
    max_before = 0.0
    for sid, entry in synth["results"].items():
        if sid not in windows:
            continue
        start, end = windows[sid]
        audio = entry["audio"]
        sr = audio.get("sample_rate", sr)
        target_n = max(1, int(round((end - start) * sr)))
        before_drift = audio["duration"] - (end - start)
        samples = _resample(audio["samples"], target_n)
        max_before = max(max_before, abs(before_drift))
        aligned.append({
            "segment_id": sid,
            "role_id": role_lookup.get(sid, entry.get("role_id")),
            "text": text_lookup.get(sid, ""),
            "start": start,
            "end": end,
            "sample_rate": sr,
            "fingerprint": entry.get("fingerprint"),
            "status": entry.get("status"),
            "drift_before_seconds": before_drift,
            "drift_after_seconds": len(samples) / sr - (end - start),
            "audio": {"sample_rate": sr, "samples": samples,
                      "duration": len(samples) / sr},
        })
    aligned.sort(key=lambda a: a["start"])
    return {
        "sample_rate": sr,
        "segments": aligned,
        "max_abs_drift_before": max_before,
        "max_abs_drift_after": max(abs(a["drift_after_seconds"]) for a in aligned)
        if aligned else 0.0,
    }


# ---------------------------------------------------------------------------
# 修复点 6：导出按轨道合并
# ---------------------------------------------------------------------------

def vmr_track_merge(tracks, sample_rate=None):
    """按角色轨道导出：保留独立轨道，并合并出总混音。

    入参可以是字幕对齐结果、渲染结果或计划/工程（内部走完整流水线）。
    返回每角色独立轨道、总混音、时长与导出清单 manifest。
    """
    if isinstance(tracks, int):
        return vmr_track_merge(render_voicerole(demo_spec(tracks)))
    if isinstance(tracks, (str, Path)):
        return vmr_track_merge(render_voicerole(load_voicerole(tracks)))
    if _is_result(tracks):
        result = tracks
        return {
            "sample_rate": result["mix"]["sample_rate"],
            "tracks": copy.deepcopy(result["tracks"]),
            "mix": copy.deepcopy(result["mix"]),
            "duration": result["mix"]["duration"],
            "manifest": result["manifest"],
        }
    if _is_plan(tracks) or (isinstance(tracks, dict) and "segments" in tracks
                            and "results" not in tracks):
        return vmr_track_merge(render_voicerole(tracks))

    if isinstance(tracks, dict) and "segments" in tracks and "sample_rate" in tracks:
        aligned = tracks["segments"]
        sr = tracks["sample_rate"]
        role_ids = sorted({a["role_id"] for a in aligned if a.get("role_id")})
    else:
        raise TypeError("vmr_track_merge expects aligned segments or a render result")

    sr = sample_rate or sr
    timeline = {rid: [] for rid in role_ids}
    for item in aligned:
        rid = item["role_id"]
        offset = int(round(item["start"] * sr))
        _place(timeline[rid], offset, item["audio"]["samples"])
    total_n = max((len(t) for t in timeline.values()), default=0)
    for rid in timeline:
        if len(timeline[rid]) < total_n:
            timeline[rid].extend([0.0] * (total_n - len(timeline[rid])))

    unified = vmr_loudness_unify(
        {rid: {"sample_rate": sr, "samples": timeline[rid]} for rid in role_ids}
    )
    norm = {rid: unified["tracks"][rid]["samples"] for rid in role_ids}
    mix = [0.0] * total_n
    for rid in role_ids:
        samples = norm[rid]
        for i in range(total_n):
            mix[i] += samples[i]
    peak = max((abs(x) for x in mix), default=0.0)
    clipped = False
    if peak > 1.0:
        mix = [x / peak for x in mix]
        clipped = True

    track_objs = {
        rid: {"sample_rate": sr, "samples": norm[rid],
              "duration": len(norm[rid]) / sr}
        for rid in role_ids
    }
    manifest = [
        {"track_id": rid, "role_id": rid, "start": 0.0,
         "duration": len(norm[rid]) / sr}
        for rid in role_ids
    ]
    return {
        "sample_rate": sr,
        "tracks": track_objs,
        "mix": {"sample_rate": sr, "samples": mix,
                "duration": len(mix) / sr},
        "duration": total_n / sr,
        "peak_clipped": clipped,
        "manifest": manifest,
    }


# ---------------------------------------------------------------------------
# 工程装载与计划构建
# ---------------------------------------------------------------------------

def load_voicerole(source):
    """从 JSON 文件路径或字典装载工程，并补齐默认字段。"""
    if isinstance(source, int):
        return _normalize_spec(demo_spec(source))
    if isinstance(source, (str, Path)):
        data = json.loads(Path(source).read_text(encoding="utf-8"))
    elif isinstance(source, dict):
        data = copy.deepcopy(source)
    else:
        raise TypeError(f"unsupported source: {type(source)!r}")
    return _normalize_spec(data)


def build_voicerole(spec):
    """构建合成计划：音色映射 + 独立情感/语速参数 + 分段指纹。"""
    if _is_plan(spec):
        return copy.deepcopy(spec)
    spec = _normalize_spec(_coerce_spec(spec))
    voice_map = vmr_voice_mapping(spec)
    enriched = []
    for seg in spec["segments"]:
        params = vmr_emotion_param(seg)
        item = copy.deepcopy(seg)
        item["emotion"] = params["emotion"]
        item["speed"] = params["speed"]
        item["param_warnings"] = params["warnings"]
        item["fingerprint"] = _fingerprint(
            item, voice_map.get(seg["role_id"], FALLBACK_VOICE))
        enriched.append(item)
    plan = {
        "spec": spec,
        "voice_map": voice_map,
        "segments": enriched,
        "subtitles": spec["subtitles"],
        "sample_rate": spec["sample_rate"],
        "target_loudness": spec["target_loudness"],
    }
    plan["plan_hash"] = _hash_json(
        {k: v for k, v in plan.items() if k != "plan_hash"})
    return plan


# ---------------------------------------------------------------------------
# 端到端渲染
# ---------------------------------------------------------------------------

def render_voicerole(plan, cache=None):
    """完整流水线：分段合成 -> 字幕对齐 -> 轨道组装 -> 响度统一 -> 轨道合并。"""
    if not _is_plan(plan):
        plan = build_voicerole(plan)
    sr = plan["sample_rate"]
    target = plan["target_loudness"]
    synth = vmr_segment_synth(plan["segments"], plan["voice_map"], cache)
    aligned = vmr_subtitle_align(
        {"results": synth["results"]}, plan["subtitles"], sr)

    role_ids = [r["id"] for r in plan["spec"]["roles"]]
    timeline = {rid: [] for rid in role_ids}
    for item in aligned["segments"]:
        rid = item["role_id"]
        if rid not in timeline:
            timeline[rid] = []
            role_ids.append(rid)
        _place(timeline[rid], int(round(item["start"] * sr)),
               item["audio"]["samples"])
    total_n = max((len(t) for t in timeline.values()), default=0)
    for rid in timeline:
        if len(timeline[rid]) < total_n:
            timeline[rid].extend([0.0] * (total_n - len(timeline[rid])))

    unified = vmr_loudness_unify(
        {rid: {"sample_rate": sr, "samples": timeline[rid]} for rid in role_ids},
        target)
    norm = {rid: unified["tracks"][rid]["samples"] for rid in role_ids}

    mix = [0.0] * total_n
    for rid in role_ids:
        samples = norm[rid]
        for i in range(total_n):
            mix[i] += samples[i]
    peak = max((abs(x) for x in mix), default=0.0)
    peak_clipped = False
    if peak > 1.0:
        mix = [x / peak for x in mix]
        peak_clipped = True

    tracks = {
        rid: {"sample_rate": sr, "samples": norm[rid],
              "duration": len(norm[rid]) / sr,
              "level_db": unified["report"][rid]["level_after_db"]}
        for rid in role_ids
    }
    mix_obj = {"sample_rate": sr, "samples": mix,
               "duration": len(mix) / sr}
    manifest = [
        {"track_id": rid, "role_id": rid, "start": 0.0,
         "duration": len(norm[rid]) / sr}
        for rid in role_ids
    ]
    result = {
        "plan": plan,
        "voice_map": dict(plan["voice_map"]),
        "segments": aligned["segments"],
        "tracks": tracks,
        "mix": mix_obj,
        "manifest": manifest,
        "loudness": {
            "target_loudness": target,
            "spread_db": unified["spread_db"],
            "per_track": {rid: tracks[rid]["level_db"] for rid in role_ids},
            "report": unified["report"],
        },
        "stats": synth["stats"],
        "cache": synth["cache"],
        "peak_clipped": peak_clipped,
    }
    result["metrics"] = metrics_voicerole(result)
    result["result_hash"] = _hash_result(result)
    return result


def _hash_result(result):
    payload = {
        "voice_map": result["voice_map"],
        "fingerprints": [s["fingerprint"] for s in result["segments"]],
        "tracks": {rid: _hash_samples(t["samples"])
                   for rid, t in result["tracks"].items()},
        "mix": _hash_samples(result["mix"]["samples"]),
    }
    return _hash_json(payload)


# ---------------------------------------------------------------------------
# 校验 / 指标 / 审计
# ---------------------------------------------------------------------------

def validate_voicerole(spec):
    """结构与参数校验，返回 ``ok / errors / warnings``。"""
    if _is_plan(spec):
        spec = spec["spec"]
    elif _is_result(spec):
        spec = spec["plan"]["spec"]
    else:
        spec = _normalize_spec(_coerce_spec(spec))
    errors, warnings = [], []

    role_ids = [r.get("id") for r in spec["roles"]]
    if not role_ids:
        errors.append("roles must not be empty")
    if len(set(role_ids)) != len(role_ids):
        errors.append("role ids must be unique")

    seg_ids = [s.get("id") for s in spec["segments"]]
    if not seg_ids:
        errors.append("segments must not be empty")
    if len(set(seg_ids)) != len(seg_ids):
        errors.append("segment ids must be unique")

    for seg in spec["segments"]:
        sid = seg.get("id", "?")
        if seg.get("role_id") not in role_ids:
            errors.append(f"segment {sid} references unknown role {seg.get('role_id')!r}")
        if not seg.get("text"):
            errors.append(f"segment {sid} text must not be empty")
        if seg.get("emotion") not in EMOTION_STYLES:
            warnings.append(f"segment {sid} uses unknown emotion {seg.get('emotion')!r}")
        speed = seg.get("speed", 1.0)
        if not isinstance(speed, (int, float)):
            errors.append(f"segment {sid} speed must be numeric")
        elif not (SPEED_MIN <= float(speed) <= SPEED_MAX):
            warnings.append(
                f"segment {sid} speed {speed} outside [{SPEED_MIN}, {SPEED_MAX}], will clamp")
        if not (0.0 <= float(seg.get("start", 0.0)) < float(seg.get("end", 0.0))):
            errors.append(f"segment {sid} subtitle window invalid: start < end required")

    prev_end = -math.inf
    for sub in sorted(spec["subtitles"], key=lambda x: x["start"]):
        if sub["end"] <= sub["start"]:
            errors.append(f"subtitle {sub.get('id')} window invalid")
        if sub["start"] < prev_end:
            errors.append(f"subtitle {sub.get('id')} overlaps previous window")
        prev_end = sub["end"]

    if not isinstance(spec.get("target_loudness"), (int, float)):
        errors.append("target_loudness must be numeric")
    return {"ok": not errors, "errors": errors, "warnings": warnings}


def metrics_voicerole(obj):
    """计算工程/渲染结果的关键质量指标。"""
    if not _is_result(obj):
        obj = render_voicerole(obj)
    levels = [v for v in obj["loudness"]["per_track"].values()
              if v is not None and not math.isinf(v)]
    spread = (max(levels) - min(levels)) if levels else 0.0
    stats = obj["stats"]
    total = max(1, stats["total"])
    return {
        "role_count": len(obj["tracks"]),
        "segment_count": len(obj["segments"]),
        "distinct_voice_count": len(set(obj["voice_map"].values())),
        "duration_total": obj["mix"]["duration"],
        "loudness_spread_db": spread,
        "max_abs_drift_seconds": max(
            (abs(s["drift_after_seconds"]) for s in obj["segments"]), default=0.0),
        "cache_hit_ratio": stats["cached"] / total,
        "resynthesized": stats["synthesized"],
    }


def audit_voicerole(obj):
    """针对六个历史缺陷做专项审计，返回 findings 清单。"""
    if _is_result(obj):
        result = obj
        plan = result["plan"]
    else:
        plan = build_voicerole(obj)
        result = render_voicerole(plan)
    spec = plan["spec"]
    findings = []

    # 1) 音色映射：不同角色是否意外共享音色
    explicit = {r["id"] for r in spec["roles"] if r.get("voice_id")}
    reverse = {}
    for rid, vid in plan["voice_map"].items():
        reverse.setdefault(vid, []).append(rid)
    for vid, rids in reverse.items():
        if len(rids) > 1:
            intentional = all(rid in explicit for rid in rids)
            findings.append({
                "code": "voice.duplicate_timbre",
                "severity": "info" if intentional else "warning",
                "message": f"roles {rids} share voice {vid}",
                "intentional": intentional,
            })

    # 2) 情感/语速耦合：同语速下切换情感，语速必须保持不变
    speeds = {emo: vmr_emotion_param(emo, 1.0)["speed"] for emo in EMOTION_STYLES}
    if len(set(speeds.values())) != 1:
        findings.append({
            "code": "emotion.speed_coupled",
            "severity": "error",
            "message": "emotion changes alter speech speed",
            "speeds": speeds,
        })

    # 3) 响度一致性
    spread = result["loudness"]["spread_db"]
    if spread > 1.0:
        findings.append({
            "code": "loudness.spread",
            "severity": "warning",
            "message": f"track loudness spread {spread:.2f} dB exceeds 1 dB",
            "spread_db": spread,
        })

    # 4) 分段合成爆炸半径：改动任意一段，只应失效该段
    baseline = {s["id"]: s["fingerprint"] for s in plan["segments"]}
    worst = 0
    for target in plan["segments"]:
        mutated = copy.deepcopy(plan)
        for seg in mutated["segments"]:
            if seg["id"] == target["id"]:
                seg["text"] = seg["text"] + "（修改）"
            vid = mutated["voice_map"].get(seg["role_id"], FALLBACK_VOICE)
            seg["fingerprint"] = _fingerprint(seg, vid)
        new_fps = {s["id"]: s["fingerprint"] for s in mutated["segments"]}
        changed = sum(1 for sid in baseline if new_fps[sid] != baseline[sid])
        worst = max(worst, changed)
    if worst > 1:
        findings.append({
            "code": "synth.full_resync",
            "severity": "error",
            "message": f"editing one segment invalidates {worst} segments",
            "blast_radius": worst,
        })

    # 5) 字幕对齐残余偏差
    drift = max((abs(s["drift_after_seconds"]) for s in result["segments"]),
                default=0.0)
    if drift > 1.0 / plan["sample_rate"]:
        findings.append({
            "code": "subtitle.drift",
            "severity": "error",
            "message": f"post-align drift {drift:.4f}s exceeds one sample",
            "drift_seconds": drift,
        })

    # 6) 轨道合并结构
    role_set = {r["id"] for r in spec["roles"]}
    if set(result["tracks"]) != role_set:
        findings.append({
            "code": "track.missing",
            "severity": "error",
            "message": "per-role tracks do not cover role list",
        })
    if len(result["mix"]["samples"]) != max(
            (len(t["samples"]) for t in result["tracks"].values()), default=0):
        findings.append({
            "code": "track.merge_length",
            "severity": "error",
            "message": "mix length differs from track timeline",
        })

    severity_count = {}
    for f in findings:
        severity_count[f["severity"]] = severity_count.get(f["severity"], 0) + 1
    return {"findings": findings, "summary": severity_count,
            "ok": not any(f["severity"] == "error" for f in findings)}


# ---------------------------------------------------------------------------
# 降级 / 确定性 / 重放
# ---------------------------------------------------------------------------

def fallback_voicerole(segment=None, error=None):
    """单段合成失败时的安全降级：默认音色 + 中性情感 + 标准语速。"""
    if segment is None or isinstance(segment, int):
        segment = demo_spec(segment or 1)["segments"][0]
    if isinstance(segment, dict) and "segments" in segment:
        segment = segment["segments"][0]
    seg = {
        "id": segment.get("id", "s_fallback"),
        "role_id": segment.get("role_id"),
        "text": segment.get("text", ""),
        "emotion": "neutral",
        "speed": 1.0,
    }
    sr = segment.get("sample_rate", SAMPLE_RATE)
    fp = _fingerprint(seg, FALLBACK_VOICE)
    audio = _synth_audio(seg["text"], fp, 1.0, sr)
    return {
        "segment_id": seg["id"],
        "role_id": seg["role_id"],
        "voice_id": FALLBACK_VOICE,
        "fingerprint": fp,
        "audio": audio,
        "status": "fallback",
        "degraded": True,
        "reason": str(error) if error is not None else "synthesis_failed",
    }


def determinism_voicerole(plan, cache=None):
    """同一计划独立渲染两次，结果哈希必须一致。"""
    plan = build_voicerole(plan) if not _is_plan(plan) else copy.deepcopy(plan)
    cache_a = copy.deepcopy(cache) if cache is not None else None
    cache_b = copy.deepcopy(cache) if cache is not None else None
    r1 = render_voicerole(copy.deepcopy(plan), cache_a)
    r2 = render_voicerole(copy.deepcopy(plan), cache_b)
    h1, h2 = r1["result_hash"], r2["result_hash"]
    return {"deterministic": h1 == h2, "hash_a": h1, "hash_b": h2}


def replay_voicerole(manifest, cache=None):
    """按历史计划/清单重放，并核对指纹与结果哈希。"""
    if _is_result(manifest):
        plan = copy.deepcopy(manifest["plan"])
        expected_hash = manifest["result_hash"]
        expected_fps = {s["segment_id"]: s["fingerprint"]
                        for s in manifest["segments"]}
        replay_cache = cache if cache is not None else manifest.get("cache")
    else:
        plan = build_voicerole(manifest)
        expected_hash = None
        expected_fps = None
        replay_cache = cache
    rendered = render_voicerole(plan, copy.deepcopy(replay_cache)
                                if replay_cache is not None else None)
    mismatches = []
    if expected_fps is not None:
        actual_fps = {s["segment_id"]: s["fingerprint"]
                      for s in rendered["segments"]}
        for sid, fp in expected_fps.items():
            if actual_fps.get(sid) != fp:
                mismatches.append({"segment_id": sid, "expected": fp,
                                   "actual": actual_fps.get(sid)})
    hash_match = expected_hash is None or rendered["result_hash"] == expected_hash
    return {
        "ok": not mismatches and hash_match,
        "result": rendered,
        "expected_hash": expected_hash,
        "result_hash": rendered["result_hash"],
        "mismatches": mismatches,
    }
