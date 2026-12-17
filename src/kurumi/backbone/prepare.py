"""在发布工作区内运行，复用发布方的文档切窗与标签屏蔽。"""

import hashlib
import json
import os
import sys
from array import array
from pathlib import Path

import cpt_dataset as source


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def prepare(root, output):
    dataset = root / "corpus/cpt"
    manifest = source.read_manifest(dataset)
    revision = digest(dataset / "manifest.json")
    tokenizer = dataset / manifest["tokenizer"]["path"]
    if revision != "c0174a6f791f431087de76e4dc793a3fa32a3059aa909a5882bf33db67112dd5":
        raise ValueError("发布版本改变")
    if digest(tokenizer) != manifest["tokenizer"]["sha256"]:
        raise ValueError("分词器不符")
    if any(manifest["validation"]["cross_partition_overlaps"].values()):
        raise ValueError("跨划分污染")
    output.mkdir(exist_ok=True)
    metadata = dict(
        manifest=revision,
        loader=digest(root / "cpt_dataset.py"),
        tokenizer=digest(tokenizer),
        shards={},
        splits={},
    )
    settings = source.Packing(4096, bos_id=2, eos_id=1, pad_id=0)
    owners = {}
    fields = ["doc_id", "component_id", "work_id", "case_family"]
    for split in ("validation", "train"):
        for shard in manifest["shards"][split]:
            path = dataset / shard["path"]
            if path.stat().st_size != shard["bytes"]:
                raise ValueError("分片不完整")
            metadata["shards"][shard["path"]] = digest(path)
        body = unknown = undated = 0
        columns = fields + ["split", "license_id", "access_evidence", "published", "body_token_count"]
        for row in source.iter_text(dataset, split, columns=columns):
            if row["split"] != split or not row["access_evidence"] or not row["license_id"]:
                raise ValueError("来源或划分异常")
            for field in fields:
                key = field, row[field]
                if row[field] and owners.setdefault(key, split) != split:
                    raise ValueError("跨划分作品或版本")
            n = row["body_token_count"]
            body += n
            if row["license_id"] == "unknown":
                unknown += n
            if not row["published"]:
                undated += n
            elif row["published"] > manifest["published_at"][:10]:
                raise ValueError("日期晚于发布快照")
        if body != manifest["splits"][split]["body_token_count"]:
            raise ValueError("正文计数不符")
        path = output / split
        index = []
        offset = count = 0
        with path.with_suffix(".part").open("wb") as stream:
            for row in source.iter_sequences(dataset, split, tokenizer, settings):
                ids, labels = row["input_ids"], row["labels"]
                # 负数按位取反后还原输入；负号表示该位置不计入损失。
                array("i", (x if y != -100 else ~x for x, y in zip(ids, labels, strict=True))).tofile(stream)
                index.append((offset, len(ids), row["loss_tokens"]))
                offset += len(ids)
                count += row["loss_tokens"]
        ref = manifest["cpu_loader"][split]
        if (len(index), offset, count) != (ref["sequences"], ref["real_tokens"], ref["loss_tokens"]):
            raise ValueError("重编码计数不符")
        path.with_suffix(".part").replace(path)
        path.with_suffix(".json").write_text(json.dumps(index))
        stats = dict(
            body=body,
            unknown_license=unknown,
            undated=undated,
            real=offset,
            targets=count,
            windows=len(index),
            sha256=digest(path),
        )
        metadata["splits"][split] = stats
        print(split, stats, flush=True)
    (output / "ready.tmp").write_text(json.dumps(metadata, sort_keys=True))
    (output / "ready.tmp").replace(output / "ready.json")


if __name__ == "__main__":
    os.umask(0o077)
    prepare(Path(sys.argv[1]), Path(sys.argv[2]))
