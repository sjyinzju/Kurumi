import torch
from transformers import Gemma4ForCausalLM, Gemma4TextConfig

from kurumi.backbone.cpt import check_lm, windows
from kurumi.backbone.train import batches


def test_effective_tokens():
    assert list(batches([[2, 3, 4], [2, 5], [2, 7, 1]], 3)) == [(0, 2, 3), (2, 3, 2)]


def test_windows():
    # 每个文档独立，窗口交界 token 只计一次损失。
    assert list(windows([3, 4, 5, 6], 3)) == [[2, 3, 4, 5], [5, 6, 1]]
    assert list(windows([3, 4], 3)) == [[2, 3, 4, 1]]


def test_shift_and_causality():
    config = Gemma4TextConfig(
        vocab_size=64,
        hidden_size=32,
        intermediate_size=64,
        num_hidden_layers=2,
        num_attention_heads=2,
        num_key_value_heads=1,
        head_dim=16,
        hidden_size_per_layer_input=0,
        layer_types=["sliding_attention", "full_attention"],
        attention_k_eq_v=True,
        final_logit_softcapping=30.0,
    )
    model = Gemma4ForCausalLM(config).eval()
    check_lm(model, torch.tensor([[2, 7, 9, 8, 1]]))
