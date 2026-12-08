# pairwise-voice-multirole-emotion

## 领域

应用开发

## 主题

多角色配音与情感

## 说明

角色按音色、情感按独立参数、导出按轨道。六个修复点与入口的对应关系：

| 缺陷现象 | 修复策略 | 入口 |
| --- | --- | --- |
| 两个角色音色相同 | 角色按音色映射，未显式指定时分配互不占用的音色 | `vmr_voice_mapping` |
| 调悲伤情感后语速慢到听不清 | 情感只含风格参数，语速独立并夹紧到可懂度区间 [0.75, 1.5] | `vmr_emotion_param` |
| 导出后各角色音量不一致 | 各角色轨道按统一目标响度归一（增益限幅） | `vmr_loudness_unify` |
| 改一句台词其余角色被重新合成 | 分段指纹驱动缓存，只重合成失效分段 | `vmr_segment_synth` |
| 音频时长与字幕对不上 | 每段重采样到字幕窗口，残余偏差为零 | `vmr_subtitle_align` |
| 导出缺少分轨结构 | 保留每角色独立轨道再合并总混音与清单 | `vmr_track_merge` |

流水线入口：`load_voicerole` → `build_voicerole` → `render_voicerole`，
配套 `validate_voicerole` / `metrics_voicerole` / `audit_voicerole` /
`fallback_voicerole` / `determinism_voicerole` / `replay_voicerole`。
模块仅依赖标准库，音频为确定性波形，支持缓存重放与哈希校验。

## 目录

- `ai/__init__.py`
- `ai/voicerole.py`：15 个入口函数
- `tests/test_voicerole.py`：15 个参数化契约用例
- `tests/test_scenarios.py`：六个修复点的端到端场景用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

当前状态：30 个用例全部通过。
