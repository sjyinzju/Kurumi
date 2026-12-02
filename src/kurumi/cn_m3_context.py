"""Compact source dates, financial table roles and matching weekly observations."""

import re
from functools import lru_cache


CONTEXT_FORMAT = "source-dates-and-reporting-columns.v1"


_QUARTER_COLUMNS = re.compile(
    r"^(?:"
    r"本报告期比上年同期\|年初至报告期末比上\n本报告期\|年初至报告期末\n增减\|年同期增减"
    r"|本报告期比上年同\|年初至报告期末比\n本报告期\|年初至报告期末\n期增减\|上年同期增减"
    r")$"
)
_HALF_YEAR_COLUMNS = re.compile(
    r"^本报告期\|本报告期比上(?P<prior>年?)\n主要会计数据\|上年同期"
    r"\n[（(]1[－–-]6月[）)]\|(?P<tail>年?)同期增减(?P<unit>[（(]%[）)])$"
)
_BALANCE_COLUMNS = re.compile(
    r"^本报告期末比上(?P<prior>年度|年)?\n本报告期末\|上年末"
    r"\n(?P<tail>年度|度)?末增减(?P<unit>[（(]%[）)])$"
)
_PRINTED_VALUE = re.compile(r"^[+−-]?[\d,]+(?:\.\d+)?%?$")
_PUBLICATION_DAY = re.compile(r"(?m)^(?P<heading>[^\n]+ · )(?P<year>20\d{2})-(?P<month>\d{2})-(?P<day>\d{2})$")
_DECIMAL = r"\d+(?:\.\d+)?"
_WEEK = r"(?P<week>20\d{2}-\d{2}-\d{2})"
_DIRECTION = rf"(?P<direction>增加|减少)(?P<change>{_DECIMAL})"
_EIA_STOCK = re.compile(
    rf"美国能源信息署发布，截至{_WEEK}当周，美国商业原油库存（不含战略石油储备）"
    rf"较前一周{_DIRECTION}万桶，至(?P<level>{_DECIMAL})亿桶。"
)
_EIA_OUTPUT = re.compile(
    rf"美国能源信息署估计，截至{_WEEK}当周，美国原油日均产量"
    rf"较前一周{_DIRECTION}万桶，至(?P<level>{_DECIMAL})万桶/日。"
)


def _accounting_cells(text, count):
    cells = text.split("|")
    return (len(cells) == count and 2 <= len(cells[0]) <= 32
            and sum(bool(_PRINTED_VALUE.fullmatch(cell.strip())) for cell in cells[1:]) >= 2)


@lru_cache(maxsize=25_000)
def compact_reporting_columns(text):
    """Reassemble the original column order while leaving every data cell intact."""
    lines = text.split("\n")
    result = []
    i = 0
    while i + 3 < len(lines):
        header = "\n".join(lines[i:i + 3])
        rendered = None
        following = lines[i + 3]
        if _QUARTER_COLUMNS.fullmatch(header) and _accounting_cells(following, 5):
            rendered = "本报告期|本期同比增减|年初至报告期末|累计同比增减"
        elif ((half := _HALF_YEAR_COLUMNS.fullmatch(header)) and bool(half["prior"]) != bool(half["tail"])
              and _accounting_cells(following, 4)):
            rendered = "主要会计数据|本期(1-6月)|上年同期|同比(%)"
        elif ((balances := _BALANCE_COLUMNS.fullmatch(header))
              and (balances["prior"] or "") + (balances["tail"] or "") == "年度"
              and _accounting_cells(following, 4)):
            rendered = "本报告期末|上年度末|比上年度末增减(%)"
        if rendered:
            result.append(rendered)
            i += 3
        else:
            result.append(lines[i])
            i += 1
    return "\n".join((*result, *lines[i:]))


def compact_publication_days(text):
    """Use the complete basic calendar date in evidence headings."""
    return _PUBLICATION_DAY.sub(r"\g<heading>\g<year>\g<month>\g<day>", text)


def render_petroleum_week(document, positions):
    """Keep each printed level and change under the common original weekly release."""
    if document.get("provider") != "EIA-WPSR-archived-original":
        return None
    findings = []
    weeks = set()
    for position in positions:
        fact = document["input_parts"][position]
        stock = _EIA_STOCK.fullmatch(fact)
        output = _EIA_OUTPUT.fullmatch(fact)
        if stock:
            weeks.add(stock["week"])
            findings.append(
                f'美国商业原油库存（不含战略储备）{stock["level"]}亿桶，周{stock["direction"]}{stock["change"]}万桶'
            )
        elif output:
            weeks.add(output["week"])
            findings.append(
                f'美国原油日均产量估计{output["level"]}万桶/日，较前周{output["direction"]}{output["change"]}万桶/日'
            )
        else:
            return None
    if not findings or len(weeks) != 1:
        return None
    week = weeks.pop()
    publication = document["published_local_day"]
    return f"美国EIA周报 · {publication:%Y%m%d}\n截至{week}当周，" + "。".join(findings) + "。"
