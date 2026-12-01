"""Read industry membership from the original CSRC table coordinates."""

from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

import fitz
import pyarrow as pa
import pyarrow.parquet as pq

STOCK = re.compile(r"[0-9]{6}")
INDUSTRY = re.compile(r"[0-9]{2}")
PDF_DAY = re.compile(r"D:([0-9]{4})([0-9]{2})([0-9]{2})")


def column_rows(page):
    width = page.rect.width
    words = page.get_text("words", sort=True)
    stocks = [w for w in words if STOCK.fullmatch(w[4]) and .56 < w[0] / width < .78]
    groups = [w for w in words if INDUSTRY.fullmatch(w[4]) and .26 < w[0] / width < .37]
    if not stocks:
        if any(STOCK.fullmatch(w[4]) for w in words):
            raise ValueError(f"Stock codes outside the verified column on page {page.number + 1}")
        return []
    if any(STOCK.fullmatch(w[4]) and w not in stocks for w in words):
        raise ValueError(f"Unexpected six-digit token outside the stock-code column on page {page.number + 1}")
    groups.sort(key=lambda w: w[1])
    if not groups or any(not any(abs(g[1] - w[1]) < 3.5 for w in stocks) for g in groups):
        raise ValueError(f"Industry column fails to align with stock codes on page {page.number + 1}")
    stock_column = min(w[0] for w in stocks)
    groups_y = [g[1] for g in groups]
    names = []
    for group, limit in zip(groups, [*groups_y[1:], page.rect.height], strict=True):
        labels = [w for w in words if group[2] + 5 < w[0] < stock_column - 8 and
                  group[1] - 3 < w[1] < limit - 3]
        label = "".join(w[4] for w in labels)
        names.append(label if re.search(r"[\u4e00-\u9fff]", label) else None)
    output = []
    for stock in stocks:
        idx = bisect.bisect_right(groups_y, stock[1] + 3) - 1
        if idx < 0:
            raise ValueError(f"Unassigned issuer on page {page.number + 1}")
        issuer_name = "".join(w[4] for w in words if w[0] > stock[2] and abs(w[1] - stock[1]) <= 3.5)
        if not issuer_name:
            raise ValueError(f"Missing issuer name on page {page.number + 1}, code {stock[4]}")
        output.append((stock[4], groups[idx][4], names[idx], issuer_name, page.number + 1))
    return output


def original_pdf_dates(document):
    values = []
    for key in ("creationDate", "modDate"):
        raw = document.metadata.get(key, "")
        match = PDF_DAY.match(raw)
        if match:
            values.append(date(*map(int, match.groups())))
    return values


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("source", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    entries = {}
    for line in (args.source / "receipt.jsonl").read_text("utf-8").splitlines():
        row = json.loads(line)
        prior = entries.get(row["quarter"])
        if prior and prior["published_date"] != row["published_date"]:
            raise ValueError(f"Conflicting original publication dates for {row['quarter']}")
        if not prior or row["status"] == "verified":
            entries[row["quarter"]] = row
    ordered = sorted(entries.values(), key=lambda r: r["published_date"])
    all_rows, proof = [], []
    for i, release in enumerate(ordered):
        q = release["quarter"]
        published = date.fromisoformat(release["published_date"])
        admitted_day = published + timedelta(days=1)
        next_day = (date.fromisoformat(ordered[i+1]["published_date"]) + timedelta(days=1)
                    if i+1 < len(ordered) else date(2022, 1, 1))
        if release["status"] != "verified":
            proof.append(dict(quarter=q, status="source_unresolved", published_date=published.isoformat()))
            continue
        if len(release["attachments"]) != 1:
            raise ValueError(f"Unexpected attachment count for {q}")
        src = release["attachments"][0]
        path = args.source / src["file"]
        if hashlib.sha256(path.read_bytes()).hexdigest() != src["sha256"]:
            raise ValueError(f"Attachment content changed for {q}")
        try:
            with fitz.open(path) as document:
                dates = original_pdf_dates(document)
                rows = [row for page in document for row in column_rows(page)]
                page_count = len(document)
            groups = defaultdict(Counter)
            for _, code, name, _, _ in rows:
                if name:
                    groups[code][name] += 1
            unresolved = set(code for _, code, name, _, _ in rows if not name and len(groups[code]) != 1)
            admissible = bool(dates and max(dates) <= published)
            state = "dated_original" if admissible else "attachment_clock_needs_corroboration"
            positions = defaultdict(list)
            for row in rows:
                positions[row[0]].append(row)
            duplicates = {share: [list(row[1:]) for row in copies] for share, copies in positions.items()
                          if len(copies) > 1}
            conflicts = {share for share, copies in positions.items() if len({r[1:4] for r in copies}) > 1}
            for share, copies in positions.items():
                if share in conflicts or copies[0][1] in unresolved:
                    continue
                _, code, label, issuer, page = copies[0]
                if not label:
                    label = next(iter(groups[code]))
                all_rows.append(dict(quarter=q, published_date=published, first_local_day=admitted_day,
                                     next_local_day=next_day, stock_code=share, industry_code=code,
                                     industry_name=label, issuer_name=issuer, page=page,
                                     status=state, source=release["source"], attachment=src["url"],
                                     attachment_sha256=src["sha256"]))
            dropped = sum(share in conflicts or copies[0][1] in unresolved for share, copies in positions.items())
            proof.append(dict(quarter=q, rows=len(positions) - dropped, industries=len(groups),
                              pages=page_count, originally_displayed_rows=len(rows), duplicates=duplicates,
                              conflicting_codes=sorted(conflicts),
                              unresolved_industry_labels=sorted(unresolved),
                              industry_labels={code: dict(labels) for code, labels in groups.items()},
                              published_date=published.isoformat(), status=state,
                              attachment_metadata_dates=[d.isoformat() for d in dates]))
            print(q, len(positions) - dropped, len(groups), state, dropped, flush=True)
        except ValueError as err:
            print(q, "layout_unresolved", err, flush=True)
            proof.append(dict(quarter=q, status="layout_unresolved", error=str(err)))
    pq.write_table(pa.Table.from_pylist(all_rows), args.output / "industry_snapshot_rows.parquet", compression="zstd")
    (args.output / "layout_audit.json").write_text(json.dumps(proof, ensure_ascii=False, indent=2) + "\n", "utf-8")


if __name__ == "__main__":
    main()
