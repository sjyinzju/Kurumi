"""G0 文本分支：严格加载原权重，独立文档做因果语言建模。"""

import json

import torch
import torch.distributed as dist
import torch.nn.functional as F
from safetensors import safe_open
from torch.utils.checkpoint import checkpoint
from transformers import AutoTokenizer, Gemma4ForCausalLM, Gemma4TextConfig
from transformers.masking_utils import create_causal_mask, create_sliding_window_causal_mask

G0 = "2dded11e340c27fd9b43454209c170a133e3bed1"


def partition(text, rank, cut):
    if text.config.hidden_size_per_layer_input or text.config.num_kv_shared_layers:
        raise ValueError("分段要求独立 KV 和标准嵌入")
    if rank:
        del text.embed_tokens
    else:
        del text.norm
    text.layers = torch.nn.ModuleDict(
        {str(i): layer for i, layer in enumerate(text.layers) if (i >= cut) == bool(rank)}
    )
    return text


def load_g0(root, device, rank, cut, resume=None):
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
    text = partition(lm.model, rank, cut)
    text.rotary_emb = type(text.rotary_emb)(config)
    if rank == 0:
        text.embed_tokens.embed_scale = torch.tensor(text.embed_tokens.scalar_embed_scale)
    index = json.loads((root / "model.safetensors.index.json").read_text())["weight_map"]
    if any("lm_head" in k for k in index):
        raise ValueError("发现独立输出权重，请核对基座")
    wanted = text.state_dict()
    if resume is not None:
        for key in wanted:
            prefix = ".".join(key.split(".")[:2]) if key.startswith("layers.") else key.split(".")[0]
            index["language_model." + key] = prefix + ".safetensors"
        root = resume
    state = {}
    for shard in sorted({index["language_model." + key] for key in wanted}):
        with safe_open(root / shard, framework="pt") as f:
            for key in f.keys():
                if key.startswith("language_model.") and key[15:] in wanted:
                    if index[key] != shard:
                        raise ValueError("分片索引错误")
                    tensor = f.get_tensor(key)
                    if tensor.dtype != torch.bfloat16:
                        raise TypeError(key)
                    state[key.removeprefix("language_model.")] = tensor.to(device)
    text.load_state_dict(state, strict=True, assign=True)
    text.to(device)
    if not all(layer.self_attn.is_causal for layer in text.layers.values()):
        raise ValueError("文本注意力并非因果模式")
    return text.train()


def stage(text, x, group):
    if hasattr(text, "embed_tokens"):
        x = text.embed_tokens(x)
    pos = torch.arange(x.size(1), device=x.device)[None]
    args = dict(
        config=text.config, inputs_embeds=x, position_ids=pos, attention_mask=None, past_key_values=None
    )
    masks = {
        "full_attention": create_causal_mask(**args),
        "sliding_attention": create_sliding_window_causal_mask(**args),
    }
    rope = {k: text.rotary_emb(x, pos, k) for k in masks}
    layers = list(text.layers.items())

    def block(h, items):
        for name, layer in items:
            kind = text.config.layer_types[int(name)]
            h = layer(
                h,
                None,
                shared_kv_states={},
                position_embeddings=rope[kind],
                attention_mask=masks[kind],
                position_ids=pos,
                past_key_values=None,
            )
        return h

    for i in range(0, len(layers), group):
        items = layers[i : i + group]
        if torch.is_grad_enabled():
            x = checkpoint(block, x, items, use_reentrant=False, preserve_rng_state=False)
        else:
            x = block(x, items)
    return text.norm(x) if hasattr(text, "norm") else x


def head(text, hidden, labels, chunk, denominator):
    # 分离流水线边界，逐块释放词表激活。输出投影和输入共用一个 Parameter。
    h = hidden.detach().requires_grad_(torch.is_grad_enabled())
    loss = h.new_zeros((), dtype=torch.float32)
    cap = text.config.final_logit_softcapping
    for start in range(0, labels.size(1), chunk):
        sl = slice(start, start + chunk)
        logits = F.linear(h[0, sl], text.embed_tokens.weight)
        logits = (logits / cap).tanh() * cap
        ce = F.cross_entropy(logits.float(), labels[0, sl], reduction="sum")
        if torch.is_grad_enabled():
            (ce / denominator).backward()
        loss += ce.detach()
    return loss, h.grad


def exchange(x, length, width, rank, device):
    send = (
        x.detach().contiguous().view(-1)
        if x is not None
        else torch.empty(0, device=device, dtype=torch.bfloat16)
    )
    recv = send.new_empty(length * width)
    incoming, outgoing = [0, 0], [0, 0]
    incoming[1 - rank], outgoing[1 - rank] = recv.numel(), send.numel()
    dist.all_to_all_single(recv, send, incoming, outgoing)
    return recv.view(1, length, width)


def pipeline(text, rank, batch, cfg, denominator):
    """相邻窗口并行：正向 0→1→0，反向 0→1→0，尾部空槽排空。"""
    device = next(text.parameters()).device
    width = text.config.hidden_size
    loss = torch.zeros((), device=device)
    graphs, grads = {}, {}
    n = len(batch)
    boundary = None
    for tick in range(n + 1):
        i, j = tick - rank, tick - (1 - rank)
        out = None
        if 0 <= i < n:
            if rank == 0:
                data = batch[i][:, :-1].to(device)
                boundary = torch.where(data < 0, ~data, data)
            else:
                boundary.requires_grad_(torch.is_grad_enabled())
            out = stage(text, boundary, cfg["recompute"])
            if torch.is_grad_enabled():
                graphs[i] = boundary, out
        length = batch[j].size(1) - 1 if 0 <= j < n else 0
        boundary = exchange(out, length, width, rank, device)
        if rank == 0 and length:
            labels = batch[j][:, 1:].to(device)
            value, grads[j] = head(
                text, boundary, labels.masked_fill(labels < 0, -100), cfg["chunk"], denominator
            )
            loss += value
    if torch.is_grad_enabled():
        grad = None
        for tick in range(n + 1):
            i = tick - (1 - rank)
            if rank == 0:
                grad = grads.pop(tick, None)
            length = batch[i].size(1) - 1 if 0 <= i < n else 0
            boundary = exchange(grad, length, width, rank, device)
            grad = None
            if 0 <= i < n:
                x, out = graphs.pop(i)
                out.backward(boundary)
                if rank:
                    grad = x.grad
    return loss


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
