"""无动量 Adafactor；矩阵按行分块，保留权重舍入残差。"""

import torch
import torch.distributed as dist


def tiles(x):
    return x.split(max(1, 2**23 // x[0].numel()))


@torch.no_grad()
def update(p, state, step, lr, scale):
    if not state:
        state["error"] = torch.zeros_like(p)
        state["row"] = p.new_zeros(p.shape[0], dtype=torch.float32)
        if p.ndim == 2:
            state["col"] = p.new_zeros(p.shape[1], dtype=torch.float32)
    rate = step**-0.8
    row = state["row"]
    col = state.get("col")
    if col is not None:
        col.mul_(1 - rate)
    for g, r in zip(tiles(p.grad), row.split(tiles(p)[0].shape[0]), strict=True):
        v = g.float().mul_(scale).square_().add_(1e-30)
        if col is not None:
            col.add_(v.sum(0), alpha=rate / p.size(0))
            v = v.mean(1)
        r.lerp_(v, rate)
    factors = row.rsqrt()
    if col is not None:
        factors = (row / row.mean()).rsqrt_()[:, None]
        columns = col.rsqrt()

    def direction(g, f):
        u = g.float().mul_(scale).mul_(f)
        if col is not None:
            u.mul_(columns)
        return u

    rows = factors.split(tiles(p)[0].shape[0])
    rms = sum(direction(g, f).square_().sum() for g, f in zip(tiles(p.grad), rows, strict=True))
    alpha = -lr / (rms / p.numel()).sqrt().clamp_min_(1)
    for w, e, g, f in zip(tiles(p), tiles(state["error"]), tiles(p.grad), rows, strict=True):
        delta = direction(g, f).mul_(alpha).add_(e)
        old = w.float()
        w.copy_(old + delta)
        e.copy_(delta.sub_(w.float().sub_(old)))
    p.grad = None


@torch.no_grad()
def optimize(text, states, step, lr):
    norms = []
    for name, p in text.named_parameters():
        if not p.requires_grad or p.grad is None:
            raise RuntimeError(f"缺少梯度：{name}")
        norms.append(torch.linalg.vector_norm(p.grad, dtype=torch.float32))
    norms = torch.stack(norms)
    total = norms.square().sum()
    dist.all_reduce(total)
    norm = total.sqrt()
    if not torch.isfinite(norm) or norm <= 0 or (step == 1 and norms.min() == 0):
        raise ArithmeticError("梯度异常")
    scale = norm.clamp_min(1).reciprocal()
    for name, p in text.named_parameters():
        update(p, states.setdefault(name, {}), step, lr, scale)
    return norm.item()
