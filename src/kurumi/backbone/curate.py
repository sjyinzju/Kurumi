"""按整份发布文档精选，直接引用原始窗口坐标和稳定正文 ID。"""

import heapq
import json
import os
from collections import Counter, defaultdict
from itertools import groupby
from pathlib import Path

import cpt_dataset as source
import numpy as np
from prepare import digest

DATA = Path("../data/corpus/cpt")
CACHE = Path("../tokens")
FINAL = Path("reports/cpt_final")
OUT = Path("tokens")
FIELDS = """doc_id part reading_break text_token_count body_token_count primary_category primary_topic
work_id case_family component_id source author ability_tags depth_score foundation_score content_type
sequence_id body_hashes""".split()


def read(path):
    return json.loads(Path(path).read_bytes())


def write(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True))
    tmp.replace(path)


def sketch(tokens):
    # 固定 8-gram 一致抽样，同一片段在不同文档有相同指纹。
    windows = np.lib.stride_tricks.sliding_window_view(tokens.astype(np.uint64), 8)
    hashed = windows @ (np.uint64(1000003) ** np.arange(8, dtype=np.uint64))
    hashed ^= hashed >> 31
    return set(hashed[hashed % 128 == 0].tolist())


def documents(split, anchors, positions, probes, weights):
    index = read(CACHE / f"{split}.json")
    tokens = np.memmap(CACHE / split, dtype="i4", mode="r")
    cursor = 0
    for doc, parts in groupby(source.iter_text(DATA, split, columns=FIELDS), lambda r: r["doc_id"]):
        rows = list(parts)
        first = rows[0]
        ids = {r["sequence_id"] for r in rows}
        bodies = {b for r in rows for b in r["body_hashes"]}
        start = cursor
        size = 0
        for i, r in enumerate(rows):
            if i and (r["reading_break"] or r["part"] != rows[i - 1]["part"] + 1):
                cursor = advance(index, cursor, size)
                size = 0
            size += r["text_token_count"] + int(size > 0)
        cursor = advance(index, cursor, size)
        a = index[start][0]
        b = index[cursor - 1][0] + index[cursor - 1][1]
        chunk = tokens[a:b]
        assert chunk[0] == ~2 and chunk[-1] == 1
        topic = first["primary_topic"]
        assert all(r["primary_topic"] == topic for r in rows)
        body = sum(r["body_token_count"] for r in rows)
        tags = Counter()
        density = 0
        for r in rows:
            n = r["body_token_count"]
            tags.update({k: n for k in r["ability_tags"]})
            density += n * (
                sum(weights["ability_weights"].get(k, 1) for k in r["ability_tags"])
                + 2 * r["depth_score"]
                + r["foundation_score"]
            )
        yield dict(
            doc=doc,
            topic=topic,
            category=first["primary_category"],
            family=first["case_family"] or first["work_id"],
            work=first["work_id"],
            component=first["component_id"],
            author=first["author"] or first["source"],
            source=first["source"],
            kind=first["content_type"],
            body=body,
            tags=tags,
            density=density / body,
            anchors=ids & anchors,
            positions=bodies & positions,
            probes=ids & probes,
            sketch=sketch(chunk) if len(chunk) >= 8 else set(),
            start=start,
            end=cursor,
            n=sum(r[2] for r in index[start:cursor]),
        )
    assert cursor == len(index)


def advance(index, cursor, size):
    left = size + 2
    while left > 4096:
        assert index[cursor][1] == 4096
        cursor += 1
        left -= 4095
    if index[cursor][1] != left:
        raise ValueError((cursor, index[cursor], left))
    return cursor + 1


def scan():
    table = read("reports/cpt_expert/capabilities.json")["subjects"]
    cells = [v["representative"] for t in table for v in t["capabilities"].values()]
    anchors = {v["sequence_id"] for v in cells if v}
    chains = read(FINAL / "released_learning_chains.json")
    positions = {s["unit_id"] for c in chains for s in c["steps"]}
    held = read(FINAL / "internal_skill_probes.json")
    probes = {p["source"]["sequence_id"] for p in held["probes"]}
    assert not held["include_in_training"] and held["split"] == "validation"
    assert (
        len(table),
        len(cells),
        cells.count(None),
        len(chains),
        sum(len(c["steps"]) for c in chains),
        len(held["probes"]),
    ) == (82, 820, 2, 19, 47, 12)
    cfg = read("cpt_sampling.json")
    meta = read(CACHE / "ready.json")
    assert (
        digest(DATA / "manifest.json")
        == meta["manifest"]
        == "c0174a6f791f431087de76e4dc793a3fa32a3059aa909a5882bf33db67112dd5"
    )
    assert not any(read(DATA / "manifest.json")["validation"]["cross_partition_overlaps"].values())
    for split in ["validation", "train"]:
        assert digest(CACHE / split) == meta["splits"][split]["sha256"]
        docs = list(documents(split, anchors, positions, probes, cfg["stages"]["deepening"]))
        print(
            split,
            len(docs),
            sum(d["body"] for d in docs),
            sum(d["n"] for d in docs),
            [len(set().union(*(d[k] for d in docs))) for k in ("anchors", "positions", "probes")],
            flush=True,
        )
        if split == "validation":
            val = docs
            assert set().union(*(d["probes"] for d in val)) == probes
    for key in ("doc", "work", "family", "component"):
        assert not ({d[key] for d in docs} & {d[key] for d in val} - {""})
    for key, expected in (("anchors", anchors), ("positions", positions), ("probes", set())):
        assert set().union(*(d[key] for d in docs)) == expected
    return docs, val, cfg, meta


def bucket(d):
    return "classic" if d["topic"].startswith("K15.") else d["category"]


def choose(docs, val, cfg):
    # 每次选择后覆盖单调增加，旧优先级是上界，可按需重算。
    budget = dict(finance=39.8, classic=6, quantitative=22, economics=13, rules=6, industry=11, context=2.2)
    weights = cfg["stages"]["deepening"]["topic_weights"]
    selected = {}
    held = defaultdict(list)
    for i, d in enumerate(val):
        for h in d["sketch"]:
            held[h].append(i)
    seen = set()
    exposure = Counter()
    supply = Counter(d["topic"] for d in docs)
    blocked = set()
    for d in docs:
        matches = Counter(i for h in d["sketch"] for i in held[h])
        for i, hits in matches.items():
            if hits >= 5 and hits >= 0.5 * min(len(d["sketch"]), len(val[i]["sketch"])):
                blocked.add(d["doc"])

    def score(d):
        t = d["topic"]
        novel = 1 - len(seen & d["sketch"]) / max(1, len(d["sketch"]))
        breadth = sum((n / d["body"]) / (1 + exposure[t, k] / 50000) for k, n in d["tags"].items())
        diversity = sum(
            1 / (1 + exposure[k, d[k]] / scale)
            for k, scale in (("author", 100000), ("source", 500000), ("family", 50000), ("topic", 600000))
        )
        value = 1 + d["density"] + breadth + diversity + 2 / supply[t] ** 0.5
        if d["kind"] in ("textbook", "case_study", "course"):
            value *= 1.2
        return value * (0.2 + 0.8 * novel) * weights.get(t, 1)

    def add(d):
        assert d["doc"] not in blocked
        selected[d["doc"]] = len(selected)
        seen.update(d["sketch"])
        for k in ("author", "source", "family", "topic"):
            exposure[k, d[k]] += d["n"]
        for k, n in d["tags"].items():
            exposure[d["topic"], k] += n
        exposure[bucket(d)] += d["n"]

    for d in docs:
        if d["positions"] or d["anchors"]:
            add(d)
    for t in sorted(supply):
        pool = [d for d in docs if d["topic"] == t and d["doc"] not in blocked]
        if not exposure["topic", t]:
            add(max(pool, key=score))
        for tag in sorted(set().union(*(d["tags"] for d in pool))):
            if not exposure[t, tag]:
                add(max((d for d in pool if tag in d["tags"]), key=score))
        if len(pool) <= 10:
            for d in pool:
                if d["doc"] not in selected:
                    add(d)
    for group, goal in budget.items():
        queue = [
            (-score(d), d["doc"], d)
            for d in docs
            if bucket(d) == group and d["doc"] not in selected and d["doc"] not in blocked
        ]
        heapq.heapify(queue)
        while queue:
            _, key, d = heapq.heappop(queue)
            if exposure[group] + d["n"] > round(goal * 1e6):
                continue
            item = (-score(d), key, d)
            if queue and item[:2] > queue[0][:2]:
                heapq.heappush(queue, item)
            else:
                add(d)
    print(
        "selected", len(selected), "quarantined", len(blocked), {k: exposure[k] for k in budget}, flush=True
    )
    return selected, blocked


def summarize(docs):
    groups = defaultdict(list)
    for d in docs:
        for key in ("all", d["category"], d["topic"]):
            groups[key].append(d)
        if bucket(d) == "classic":
            groups["classic"].append(d)
    stats = {}
    for k, items in groups.items():
        authors = Counter()
        sources = Counter()
        tags = Counter()
        for d in items:
            authors[d["author"]] += d["body"]
            sources[d["source"]] += d["body"]
            tags.update(d["tags"])
        n = sum(authors.values())
        size = sum(len(d["sketch"]) for d in items)
        stats[k] = dict(
            body=n,
            targets=sum(d["n"] for d in items),
            docs=len(items),
            families=len({d["family"] for d in items}),
            sources=len(sources),
            authors=len(authors),
            author_top=max(authors.values()) / n,
            source_top=max(sources.values()) / n,
            tags=tags,
            cases=sum(d["kind"] == "case_study" for d in items),
            density=sum(d["body"] * d["density"] for d in items) / n,
            overlap=1 - len(set().union(*(d["sketch"] for d in items))) / max(size, 1),
        )
    return stats


def publish(docs, selected, blocked, cfg, meta):
    kept = [d for d in docs if d["doc"] in selected]
    before, after = summarize(docs), summarize(kept)
    assert before.keys() == after.keys()
    assert all(before[k]["tags"].keys() == after[k]["tags"].keys() for k in before)
    total = after["all"]["targets"]
    assert 99_500_000 <= total <= 100_500_000
    for k, (low, high) in {**cfg["category_ranges"], "classic": cfg["investment_classics_range"]}.items():
        for metric in ("body", "targets"):
            share = after[k][metric] / after["all"][metric]
            if not low <= share <= high:
                raise ValueError((k, metric, share))
    OUT.mkdir(exist_ok=True)
    write(OUT / "audit.json", dict(original=before, selected=after))
    write(OUT / "documents.json", dict(selected=selected, quarantine=sorted(blocked)))
    ids = set()
    count = 0
    with (OUT / "bodies.bin").open("wb") as f:
        for r in source.iter_text(DATA, columns=["doc_id", "body_hashes"]):
            flag = int(r["doc_id"] in selected)
            for h in r["body_hashes"]:
                key = bytes.fromhex(h)
                assert len(key) == 32 and key not in ids
                ids.add(key)
                count += flag
                f.write(bytes([flag]) + key)
    assert len(ids) == 2800246
    del ids
    index = read(CACHE / "train.json")
    # 原窗口只读映射，保留原始偏移，避免复制 1.4 GB。
    sub = [r for d in kept for r in index[d["start"] : d["end"]]]
    assert sum(r[2] for r in sub) == total
    write(OUT / "train.json", sub)
    for k in ("train", "validation", "validation.json"):
        if not (OUT / k).exists():
            (OUT / k).symlink_to((CACHE / k).resolve())
        assert (OUT / k).samefile(CACHE / k)
    stats = meta["splits"]["train"]
    meta["splits"]["train"] = dict(
        body=after["all"]["body"],
        targets=total,
        windows=len(sub),
        real=stats["real"],
        sha256=stats["sha256"],
        selected_real=sum(r[1] for r in sub),
        body_ids=count,
    )
    meta["selection"] = {
        f.name: digest(f)
        for f in [
            OUT / k for k in ("train.json", "validation.json", "bodies.bin", "documents.json", "audit.json")
        ]
        + list(Path("reports").glob("*/*.json"))
        + [Path("cpt_sampling.json"), Path(__file__)]
    }
    print(meta["splits"]["train"], flush=True)
    write(OUT / "ready.json", meta)


if __name__ == "__main__":
    os.umask(0o077)
    docs, val, cfg, meta = scan()
    selected, blocked = choose(docs, val, cfg)
    publish(docs, selected, blocked, cfg, meta)
