import pytest
import ai.voicerole as mod

CASES = [
    ("vmr_voice_mapping", (1,)),
    ("vmr_emotion_param", (1,)),
    ("vmr_loudness_unify", (1,)),
    ("vmr_segment_synth", (1,)),
    ("vmr_subtitle_align", (1,)),
    ("vmr_track_merge", (1,)),
    ("load_voicerole", (1,)),
    ("build_voicerole", (1,)),
    ("render_voicerole", (1,)),
    ("validate_voicerole", (1,)),
    ("metrics_voicerole", (1,)),
    ("audit_voicerole", (1,)),
    ("fallback_voicerole", (1,)),
    ("determinism_voicerole", (1,)),
    ("replay_voicerole", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
