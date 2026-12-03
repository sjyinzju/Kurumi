"""Pack the original M3 update across ranks and average its replicated gradients."""

from dataclasses import dataclass
from functools import partial

import torch
import torch.distributed as dist


def balanced_pair(view, rows, rank):
    """Pair the shortest and longest originals inside this update."""
    lengths = dict(view._plans(list(dict.fromkeys(row[5] for row in rows)), "tokens"))
    order = sorted(range(len(rows)), key=lambda index: lengths[rows[index][5]])
    return [rows[index] for index in sorted((order[rank], order[-rank - 1]))]


@dataclass
class GradientBucket:
    parameters: list
    sizes: list
    storage: torch.Tensor | None = None
    pending: int = 0
    work: object = None


class OverlappedGradientAverage:
    """Launch fixed FP32 buckets in the same order on every rank."""

    def __init__(self, parameters, bucket_bytes=32 * 2**20):
        self.buckets = []
        self.hooks = []
        grouped = []
        size = 0
        for parameter in reversed(list(parameters)):
            if grouped and size + parameter.numel() * 4 > bucket_bytes:
                self.add_bucket(grouped)
                grouped, size = [], 0
            grouped.append(parameter)
            size += parameter.numel() * 4
        self.add_bucket(grouped)

    def add_bucket(self, parameters):
        bucket = GradientBucket(parameters, [p.numel() for p in parameters])
        self.buckets.append(bucket)
        offset = 0
        for parameter, size in zip(parameters, bucket.sizes, strict=True):
            hook = partial(self.accumulate, bucket, offset, size)
            self.hooks.append(parameter.register_post_accumulate_grad_hook(hook))
            offset += size

    def start(self):
        self.next_bucket = 0
        for bucket in self.buckets:
            bucket.pending = len(bucket.parameters)
            bucket.work = None

    @torch.no_grad()
    def accumulate(self, bucket, offset, size, parameter):
        gradient = parameter.grad
        if gradient is None or gradient.dtype != torch.float32:
            raise ValueError("Replicated M3 gradients must be FP32")
        if bucket.storage is None:
            bucket.storage = gradient.new_empty(sum(bucket.sizes))
        bucket.storage.narrow(0, offset, size).copy_(gradient.reshape(-1))
        bucket.pending -= 1
        while self.next_bucket < len(self.buckets):
            ready = self.buckets[self.next_bucket]
            if ready.pending:
                break
            ready.work = dist.all_reduce(ready.storage, op=dist.ReduceOp.AVG, async_op=True)
            self.next_bucket += 1

    def finish(self):
        if self.next_bucket != len(self.buckets):
            raise ValueError("An M3 replicated parameter did not contribute a gradient")
        for bucket in self.buckets:
            bucket.work.wait()
            gradients = bucket.storage.split(bucket.sizes)
            for parameter, gradient in zip(bucket.parameters, gradients, strict=True):
                parameter.grad = gradient.view_as(parameter)

    def close(self):
        for handle in self.hooks:
            handle.remove()
