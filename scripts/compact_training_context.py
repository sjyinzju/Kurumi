"""Compact co-period facts and exact table roles for the frozen training payload."""

from __future__ import annotations

import re


_DATED_HEADING = re.compile(r"^(?P<title>.+?) · (?P<date>20\d{6})$")
_WPSR_HEADING = re.compile(r"^美国EIA石油周报（(?P<week>20\d{2}-\d{2}-\d{2})当周） · (?P<date>20\d{6})$")
_WPSR_FACT = re.compile(
    r"^截至(?P<week>20\d{2}-\d{2}-\d{2})当周，美国(?P<role>商业原油库存（不含战略储备）|"
    r"原油日均产量估计|车用汽油库存|馏分燃料油库存)"
    r"(?P<level>\d+(?:\.\d+)?)(?P<unit>百万桶|千桶/日)，较前周(?P<change>增加|减少)"
    r"(?P<amount>\d+(?:\.\d+)?)(?P=unit)。$"
)
_ROLE_HEADERS = {
    "本报告期末|上年末": "期末|上年末",
    "本报告期|上年同期": "本期|上年同期",
    "本报告期|本期同比增减|年初至报告期末|累计同比增减": "本期|本期同比|年初至期末|累计同比",
    "本报告期|年初至报告期末": "本期|年初至期末",
    "本报告期末|上年度末|比上年度末增减(%)": "期末|上年度末|较上年度末增减(%)",
    "主要会计数据|本期(1-6月)|上年同期|同比(%)": "主要会计数据|本期1–6月|上年同期|同比(%)",
}
_FILING = re.compile(r"年度报告|年报|季报|半年报|半年度报告|季度报告|业绩快报|一季度|三季度")
_AMOUNT = re.compile(r"[+−-]?\d[\d,.]*%?")
_SCOPE = re.compile(r"^\[(?:News|Company announcements)\]$")


def _table_rows_intact(header, following):
    width = 1 + header.count("|")
    cells = following.lstrip("|").split("|")
    return len(cells) in (width, width + 1) and bool(cells[0].strip()) and sum(
        bool(_AMOUNT.fullmatch(c.strip())) for c in cells
    ) >= 2


def compact_weekly_eia(lines):
    title = _WPSR_HEADING.fullmatch(lines[0])
    if title is None or len(lines) < 2:
        return None
    values = [_WPSR_FACT.fullmatch(line) for line in lines[1:]]
    if any(value is None or value["week"] != title["week"] for value in values):
        return None
    if len({value["role"] for value in values}) != len(values):
        return None
    measurements = [
        f'{v["role"]}{v["level"]}{v["unit"]}，周{v["change"]}{v["amount"]}{v["unit"]}'
        for v in values
    ]
    return f'美国EIA石油周报·{title["date"]}\n截至{title["week"]}当周，' + "；".join(measurements) + "。"


def compact_section(text):
    if not text:
        return text
    revised = []
    for block in text.split("\n\n"):
        lines = block.split("\n")
        first = 1 if _SCOPE.fullmatch(lines[0]) and len(lines) > 1 else 0
        if first == 1:
            prefix, body = lines[:1], lines[1:]
        else:
            prefix, body = [], lines
        if combined := compact_weekly_eia(body):
            revised.append("\n".join([*prefix, combined]))
            continue
        filing = _FILING.search(body[0])
        for i, line in enumerate(body):
            # Standalone headers and the published dates of sources within a fused event.
            matched = _DATED_HEADING.fullmatch(line) if i == 0 or line.startswith(("公告 · ", "报道 · ")) else None
            if matched:
                body[i] = f'{matched["title"]}·{matched["date"]}'
            elif (filing and line in _ROLE_HEADERS and i + 1 < len(body)
                  and _table_rows_intact(line, body[i + 1])):
                body[i] = _ROLE_HEADERS[line]
        revised.append("\n".join([*prefix, *body]))
    return "\n\n".join(revised)
