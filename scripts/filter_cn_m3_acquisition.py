"""Check scope and issuer support in newly acquired M3 source evidence."""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from kurumi.cn_m3_qualify import industry_dictionary
from kurumi.cn_news_relevance import MONEY_CHANGE, SECTOR_MATCHERS

PART_FIELDS = ("input_parts", "evidence_keys", "fact_tokens", "fact_scores", "same_fact_as_v9")
AMBIGUOUS_COUNTRY_NAME = re.compile(r"中国(?:医药|软件|中药|建筑|交建|重工|出版|电信|石油|石化|能源)")
GENERIC_SUFFIX = re.compile(r"(?:行业|市场|产业|领域|企业|消费|供应|生产|需求|贸易|产品|出口|进口)")
COMPANY_ROLE = re.compile(r"拟收购|完成收购|收购.{0,32}(?:股权|%|旗下)|全资子公司|拟增持|拟减持")
SECTOR_SIGNAL = re.compile(
    r"(?:全行业|全国|国内|全球|行业|产业).{0,27}(?:合计|总量|同比|环比|平均|产量|库存|均价|开工率|"
    r"供应量|销量|出货量|产能|份额)|限产|集采|税率|配额|价格指数"
)
AUTHORITY = re.compile(
    r"工业和信息化部|农业农村部|民用航空局|国家能源局|交通运输部|国家电网公司|"
    r"农林牧渔业主管部门|住房和城乡建设部|国家药品监督管理局|商务部|国家发展改革委"
)
LISTING_CASE = re.compile(r"(?:公司|股票|发行人)(?:可能|或将|已经|已|涉嫌|将)?(?:被|触及|违反|符合|存在)")
RULE_REFERENCE = re.compile(r"第.{1,12}(?:条|项)|(?:依据|根据|按照).{0,60}(?:规定|规则)|上市规则")
DATED_QUOTED_RULE = re.compile(r"^(?:据悉|据了解|根据公开资料)[，,]?\s*(20\d{2})年")
CHINA_MONETARY_AUTHORITY = re.compile(r"中国人民银行|人民银行|中国央行|央行.{0,28}(?:降准|人民币|LPR)")
FOREIGN_MONETARY_AUTHORITY = re.compile(r"美联储|欧洲央行|日本央行|G10央行|全球.{0,10}央行")
DOMESTIC_POLICY_CLAUSE = re.compile(
    r"人民银行|中国央行|(?:下调|上调).{0,15}存款准备金率|贷款市场报价利率|逆回购操作利率|人民币"
)
REGIONAL_STATISTIC = re.compile(
    r"(?:省|市|自治区|直辖市|地区|广东|江苏|浙江|山东|河南|上海|重庆|北京|深圳|福建|湖南|四川|河北)"
    r"(?:统计局|海关|全省|全市|.{0,3}进出口总(?:值|额)|.{0,4}地区生产总值)"
)
NATIONAL_STATISTIC = re.compile(
    r"(?:据|由)?国家统计局(?:公布|发布|数据显示|初步核算)|全国.{0,5}(?:生产总值|固定资产|工业产出|"
    r"零售总额|累计进出口|进出口总(?:值|额))|我国.{0,7}(?:生产总值|进出口总(?:值|额))"
)


def issuer_supported(name, part):
    if not AMBIGUOUS_COUNTRY_NAME.fullmatch(name):
        return True
    mentions = list(re.finditer(re.escape(name), part))
    return not mentions or any(not GENERIC_SUFFIX.match(part, m.end()) for m in mentions)


def sector_matches(text, industries):
    return {
        target for names, matcher in SECTOR_MATCHERS if matcher.search(text)
        for name in names for target in industries.get(name, ())
    }


def unsupported_reason(row, part, industries):
    scope, topic = row["scope"], row["topic"]
    if scope == "company":
        name = row["input_heading"].split(" · ", 1)[0]
        return None if issuer_supported(name, part) else "generic_issuer_mention"
    if scope == "industry":
        if topic == "sector_data" and COMPANY_ROLE.search(part) and not SECTOR_SIGNAL.search(part):
            return "company_action_without_sector_evidence"
        if AUTHORITY.search(part):
            without_authority = AUTHORITY.sub(" ", part)
            authority_matches = sector_matches(part, industries) - sector_matches(without_authority, industries)
            if authority_matches.intersection(row["targets"]):
                return "sector_derived_from_authority_name"
    if scope == "market" and topic == "market_rules":
        if LISTING_CASE.search(part[:90]) and RULE_REFERENCE.search(part):
            return "issuer_listing_case_as_system_rule"
        if (year := DATED_QUOTED_RULE.match(part)) and int(year[1]) < row["published_local_day"].year - 1:
            return "historical_rule_as_new_rule"
    if scope == "macro" and topic == "monetary" and FOREIGN_MONETARY_AUTHORITY.search(part):
        clauses = re.split(r"[，,；;。]", part)
        if not any(
            MONEY_CHANGE.search(clause) and DOMESTIC_POLICY_CLAUSE.search(clause)
            and not FOREIGN_MONETARY_AUTHORITY.search(clause)
            for clause in clauses
        ) and not (CHINA_MONETARY_AUTHORITY.search(row["title"]) and DOMESTIC_POLICY_CLAUSE.search(part)):
            return "foreign_policy_as_domestic_policy"
    if scope == "macro" and topic in {"national_output", "external_trade"}:
        if REGIONAL_STATISTIC.search(part) and not NATIONAL_STATISTIC.search(part):
            return "regional_statistics_as_national_statistics"
    return None


def check(source, output, numeric):
    industries = industry_dictionary(numeric)
    counts = Counter()
    for path in sorted(source.glob("year=*/part.parquet")):
        data = pq.ParquetFile(path)
        target = output / path.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(".tmp")
        with pq.ParquetWriter(temporary, data.schema_arrow, compression="zstd") as writer:
            for batch in data.iter_batches(batch_size=2048):
                rows = []
                for row in batch.to_pylist():
                    scope = row["scope"]
                    keep = []
                    counts[f"source_versions/{scope}"] += 1
                    counts[f"source_facts/{scope}"] += len(row["input_parts"])
                    for index, part in enumerate(row["input_parts"]):
                        if reason := unsupported_reason(row, part, industries):
                            counts[f"rejected/{scope}/{reason}"] += 1
                        else:
                            keep.append(index)
                    if keep:
                        for field in PART_FIELDS:
                            row[field] = [row[field][i] for i in keep]
                        rows.append(row)
                        counts[f"qualified_versions/{scope}"] += 1
                        counts[f"qualified_facts/{scope}"] += len(keep)
                writer.write_table(pa.Table.from_pylist(rows, schema=data.schema_arrow))
        temporary.replace(target)
    if not counts:
        raise ValueError(f"No source evidence found in {source}")
    (output / "scope_check.json").write_text(json.dumps(counts, ensure_ascii=False, indent=2), encoding="utf-8")
    return dict(counts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--numeric", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(check(args.source, args.output, args.numeric), ensure_ascii=False))


if __name__ == "__main__":
    main()
