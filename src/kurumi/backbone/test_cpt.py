import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import MagicMock, patch

import torch
import torch.distributed as dist
import torch.multiprocessing as mp
from safetensors.torch import save_file
from transformers import Gemma4ForCausalLM, Gemma4TextConfig

from kurumi.backbone.cpt import check_lm, load_g0, partition, pipeline
from kurumi.backbone.optim import optimize, update
from kurumi.backbone.storage import restore, save


def test_residual():
    p = torch.ones(4, 3, dtype=torch.bfloat16)
    state = {}
    for i in range(1, 11):
        p.grad = torch.ones_like(p)
        update(p, state, i, 0.0005, 1.0)
    torch.testing.assert_close(p.float() + state["error"], torch.full((4, 3), 0.995), atol=2e-5, rtol=0)


def worker(rank, url):
    torch.set_num_threads(1)
    torch.manual_seed(8)
    dist.init_process_group("gloo", init_method=url, world_size=2, rank=rank)
    config = Gemma4TextConfig(
        vocab_size=64,
        hidden_size=32,
        intermediate_size=64,
        num_hidden_layers=2,
        num_attention_heads=2,
        num_key_value_heads=1,
        head_dim=16,
        global_head_dim=16,
        num_global_key_value_heads=1,
        hidden_size_per_layer_input=0,
        layer_types=["sliding_attention", "full_attention"],
        attention_k_eq_v=True,
        final_logit_softcapping=30.0,
    )
    model = Gemma4ForCausalLM(config).bfloat16().eval()
    text = partition(deepcopy(model.model), rank, 1)
    batch = [torch.tensor([[~2, 7, ~9, 8, 1]]), torch.tensor([[~2, 5, 1]])]
    check_lm(model, batch[0].abs())
    expected = 0
    for row in batch:
        ids = torch.where(row < 0, ~row, row)
        expected += model(ids, labels=row.masked_fill(row < 0, -100), use_cache=False).loss * (row >= 0).sum()
    (expected / 5).backward()
    loss = pipeline(text, rank, batch, {"chunk": 2, "recompute": 1}, 5)
    if rank == 0:
        torch.testing.assert_close(loss, expected, atol=0.03, rtol=0.002)
    for name, p in text.named_parameters():
        ref = model.model.get_parameter(name).grad
        torch.testing.assert_close(p.grad, ref, atol=0.02, rtol=0.05)
    states = {}
    optimize(text, states, 1, 0.001)
    root = Path(url.removeprefix("file://")).parent
    info = {"step": 1, "validation_index": 0, "history": [], "milestone": "before_decay"}
    # 模拟另一节点在首次写入时尚未看到刚创建的 NFS 目录。
    def delayed_write(tensors, path):
        nonlocal delayed
        if delayed:
            delayed = False
            return save_file(tensors, path.parent / "not-visible" / path.name)
        return save_file(tensors, path)

    delayed = rank == 1
    with patch("kurumi.backbone.storage.save_file", side_effect=delayed_write):
        save(root, text, states, info)
    if not rank:
        (root / "config.json").write_text(json.dumps({"text_config": config.to_dict()}))
        (root / "model.safetensors.index.json").write_text('{"weight_map":{}}')
    dist.barrier()
    tok = MagicMock(bos_token_id=2, eos_token_id=1, pad_token_id=0)
    tok.__len__.return_value = 64
    with patch("kurumi.backbone.cpt.AutoTokenizer.from_pretrained", return_value=tok):
        clone = load_g0(root, "cpu", rank, 1, root / "step-1-0")
    restored = {}
    assert restore(root / "step-1-0", clone, restored, optimizer_only=True) == info
    for name, p in text.named_parameters():
        assert torch.equal(p, clone.get_parameter(name))
        for key, v in states[name].items():
            assert torch.equal(v, restored[name][key])
    save(root, clone, restored, dict(step=2, validation_index=0, history=[]))
    assert (root / "step-1-0/progress.json").exists()
    dist.destroy_process_group()


def test_pipeline_matches_native(tmp_path):
    mp.spawn(worker, args=((tmp_path / "init").as_uri(),), nprocs=2)
