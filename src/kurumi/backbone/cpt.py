"""G0 文本分支：严格加载原权重，独立文档做因果语言建模。"""

import json

import torch
import torch.nn.functional as F
from safetensors import safe_open
from transformers import AutoTokenizer, Gemma4ForCausalLM, Gemma4TextConfig

G0 = "2dded11e340c27fd9b43454209c170a133e3bed1"


def windows(tokens, length):
    if not tokens:
        return
    ids = [2, *tokens, 1]
    for start in range(0, len(ids) - 1, length):
        yield ids[start : start + length + 1]


def load_g0(root, device):
    config = Gemma4TextConfig(**json.loads((root / "config.json").read_text())["text_config"])
    config.use_cache = False
    tokenizer = AutoTokenizer.from_pretrained(root, local_files_only=True)
    if (len(tokenizer), tokenizer.bos_token_id, tokenizer.eos_token_id, tokenizer.pad_token_id) != (
        config.vocab_size,
        2,
        1,
        0,
    ) or not config.tie_word_embeddings:
        raise ValueError("G0 词表或绑定配置不符")
    with torch.device("meta"):
        lm = Gemma4ForCausalLM(config)
    text = lm.model
    text.rotary_emb = type(text.rotary_emb)(config)
    text.embed_tokens.embed_scale = torch.tensor(text.embed_tokens.scalar_embed_scale)
    index = json.loads((root / "model.safetensors.index.json").read_text())["weight_map"]
    if any("lm_head" in k for k in index):
        raise ValueError("发现独立输出权重，请核对基座")
    state = {}
    for shard in sorted(set(index.values())):
        with safe_open(root / shard, framework="pt") as f:
            for key in f.keys():
                if key.startswith("language_model."):
                    if index[key] != shard:
                        raise ValueError("分片索引错误")
                    state[key.removeprefix("language_model.")] = f.get_tensor(key).to(device)
    text.load_state_dict(state, strict=True, assign=True)
    text.to(device)
    lm.lm_head.weight = text.embed_tokens.weight
    lm.requires_grad_(False).eval()
    if not all(layer.self_attn.is_causal for layer in text.layers):
        raise ValueError("文本注意力并非因果模式")
    return lm, tokenizer


@torch.no_grad()
def check_lm(lm, ids):
    if lm.lm_head.weight is not lm.model.embed_tokens.weight:
        raise ValueError("LM head 未绑定")
    other = ids.clone()
    other[:, -1] = (ids[:, -1] + 1) % lm.config.vocab_size
    pair = torch.cat((ids, other))
    out = lm(pair, labels=pair, use_cache=False)
    original, changed = out.logits.chunk(2)
    torch.testing.assert_close(changed[:, :-1], original[:, :-1])
    ce = F.cross_entropy(out.logits[:, :-1].float().flatten(0, 1), pair[:, 1:].flatten())
    torch.testing.assert_close(out.loss, ce)
    if not torch.isfinite(ce):
        raise ValueError("非有限损失")
    return ce.item()
