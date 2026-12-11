from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from bi_check_agent.rule_catalog import RULES

from bi_check_agent.parser_schema import (
    DIMENSION_ALIASES,
    MARKETPLACE_ALIASES,
    RULE_ALIASES,
    dedupe,
    default_parser_result,
    sanitize_parser_result,
)

CHINESE_MONTH_TO_NUMBER = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12}
MONTH_NAME_TO_NUMBER = {"jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3, "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12}
EXPLICIT_DAY = re.compile(r"(?<![A-Za-z0-9_#.\-])(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})(?:日)?(?![A-Za-z0-9_#.\-])")
SHORT_DAY = re.compile(r"(?<![A-Za-z0-9_#.\-/])(\d{1,2})(?:/|月)(\d{1,2})(?:日)?(?![A-Za-z0-9_#.\-/])")
CODE = r"[A-Za-z0-9][A-Za-z0-9_#.\-]*"


def today_est() -> date:
    return datetime.now(ZoneInfo("America/New_York")).date()


def month_range(year: int, month: int) -> tuple[date, date]:
    start = date(year, month, 1)
    end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return start, end


def _parse_numeric_date_range(text: str, today: date):
    endpoint = r"(?:(20\d{2})[-/年])?\s*(\d{1,2})[-/月]\s*(\d{1,2})(?:日)?"
    pattern = rf"(?<![A-Za-z0-9_#.\-/]){endpoint}\s*(?:到|至|~|－|-|—|through|to)\s*{endpoint}(?![A-Za-z0-9_#.\-/])"
    m = re.search(pattern, text, flags=re.I)
    if not m:
        return None
    y1, m1, d1, y2, m2, d2 = m.groups()
    start = date(int(y1 or today.year), int(m1), int(d1))
    end_year = int(y2) if y2 else start.year + (int(m2) < start.month)
    inclusive_end = date(end_year, int(m2), int(d2))
    if inclusive_end < start:
        raise ValueError('日期范围顺序无效')
    end = inclusive_end + timedelta(days=1)
    return start, end, m.group(0), f"{start.isoformat()} to {inclusive_end.isoformat()}", f"已将用户输入的日期范围 {m.group(0)} 按右开口径转换为 {start.isoformat()} <= date_order < {end.isoformat()}。"


def parse_time_range(description: str, today: date | None = None):
    today = today or today_est()
    text = description.strip().lower()
    numeric = _parse_numeric_date_range(text, today)
    if numeric:
        return numeric
    single = list(EXPLICIT_DAY.finditer(text))
    if single:
        if len(single) > 1:
            raise ValueError('需要一个连续日期范围')
        match = single[0]
        start = date(*map(int,match.groups()))
        return start,start+timedelta(days=1),match.group(0),str(start),'已按纽约时区单日解析。'
    single = list(SHORT_DAY.finditer(text))
    if single:
        if len(single) > 1:
            raise ValueError('需要一个连续日期范围')
        match = single[0]
        start = date(today.year,*map(int,match.groups()))
        return start,start+timedelta(days=1),match.group(0),str(start),'已按纽约时区当前年份解析单日。'
    # Match whole-year requests only; leave month/day-qualified requests to the
    # more specific rules or the date-anchored AI parser.
    year_phrase = re.search(r"今年截至(?:目前|今天)|今年至今|year to date|\bytd\b|今年|去年|this year|last year", text)
    if year_phrase and not re.search(r"月|季度|半年|昨天|今天|昨日|今日|(?:\d+)\s*(?:天|日)|today|yesterday", text.replace(year_phrase.group(0), "")):
        phrase = year_phrase.group(0)
        year = today.year - (1 if phrase in {"去年", "last year"} else 0)
        start = date(year, 1, 1)
        end = today + timedelta(days=1) if phrase in {"今年截至目前", "今年截至今天", "今年至今", "year to date", "ytd"} else date(year + 1, 1, 1)
        return start, end, phrase, f"{year}年", "已按纽约当前日期解析年份，结束日期不包含；实际数据完整性需另行核对。"
    for phrase, offset in [('前天',2),('昨天',1),('昨日',1),('yesterday',1),('今天',0),('今日',0),('today',0)]:
        pattern = rf"(?<![A-Za-z0-9_#.\-]){phrase}(?![A-Za-z0-9_#.\-])" if phrase.isascii() else phrase
        if re.search(pattern,text):
            start=today-timedelta(days=offset)
            end=start+timedelta(days=1)
            return start,end,phrase,str(start),'已按纽约时区自然日解析，结束日期不包含。'
    m = re.search(r"(?:过去|最近|近|last|past)\s*(\d+)\s*(?:天|日|days?)", text, flags=re.I)
    if m:
        days = int(m.group(1))
        if not 1 <= days <= 366:
            raise ValueError('查询范围须为 1 至 366 天')
        start = today - timedelta(days=days - 1)
        end = today + timedelta(days=1)
        return start, end, m.group(0), f"最近{days}个自然日（含今天）", f"已按美东日期解析最近 {days} 个自然日；End Date 为明天 00:00，右侧不包含。"
    if any(x in text for x in ["过去一周", "最近一周", "近一周", "last 7 days", "past 7 days"]):
        start = today - timedelta(days=6)
        end = today + timedelta(days=1)
        return start, end, "过去一周/最近一周", "最近7个自然日（含今天）", "已按美东日期解析最近 7 个自然日；End Date 为明天 00:00，右侧不包含。"
    if any(x in text for x in ["上个月", "last month"]):
        first_this = date(today.year, today.month, 1)
        last_month_end = first_this
        start = date(first_this.year - 1, 12, 1) if first_this.month == 1 else date(first_this.year, first_this.month - 1, 1)
        return start, last_month_end, "上个月/last month", start.strftime("%Y-%m"), "已按美东自然月解析上个月，End Date 为不包含边界。"
    if any(x in text for x in ["本月", "this month"]):
        start = date(today.year, today.month, 1)
        end = month_range(today.year, today.month)[1]
        return start, end, "本月/this month", start.strftime("%Y-%m"), "已按美东自然月解析本月，End Date 为不包含边界。"
    if any(x in text for x in ["上周", "last week"]):
        this_monday = today - timedelta(days=today.weekday())
        start = this_monday - timedelta(days=7)
        return start, this_monday, "上周/last week", f"week of {start.isoformat()}", "已按美东周一到周一解析上周。"
    m = re.search(r"(20\d{2})\s*年\s*(1[0-2]|0?[1-9]|十一|十二|十|[一二三四五六七八九])\s*月", description)
    if m:
        month = CHINESE_MONTH_TO_NUMBER.get(m.group(2), int(m.group(2)) if m.group(2).isdigit() else None)
        start, end = month_range(int(m.group(1)), month)
        return start, end, m.group(0), f"{start:%Y-%m}", "已按完整自然月解析，End Date 为下月 1 日。"
    m = re.search(r"(今年|去年)\s*(1[0-2]|0?[1-9]|十一|十二|十|[一二三四五六七八九])\s*月", description)
    if m:
        month = int(m.group(2)) if m.group(2).isdigit() else CHINESE_MONTH_TO_NUMBER[m.group(2)]
        start, end = month_range(today.year-(m.group(1)=='去年'), month)
        return start, end, m.group(0), f"{start:%Y-%m}", "已按指定年份的完整自然月解析，End Date 为下月 1 日。"
    m = re.search(r"\b(20\d{2})[-/](1[0-2]|0?[1-9])\b", text)
    if m:
        start, end = month_range(int(m.group(1)), int(m.group(2)))
        return start, end, m.group(0), f"{start:%Y-%m}", "已按完整自然月解析，End Date 为下月 1 日。"
    for name, month in MONTH_NAME_TO_NUMBER.items():
        if re.search(rf"(?<![A-Za-z0-9_#.\-]){name}(?![A-Za-z0-9_#.\-])", text):
            start, end = month_range(today.year, month)
            return start, end, name, f"{start:%Y-%m}", "已按当前年份的英文月份解析，End Date 为下月 1 日。"
    return None


def _alias_matches(text, aliases):
    lookup = {alias.lower():value for alias,value in aliases}
    parts = '|'.join(re.escape(alias) for alias in sorted(lookup,key=len,reverse=True))
    return [lookup[m.group().lower()] for m in re.finditer(
        rf"(?<![A-Za-z0-9_#.\-])(?:{parts})(?![A-Za-z0-9_#.\-])",text,re.I)]


def extract_aggregation_dimensions(text: str):
    clause = re.search(r"(?:按照?|group\s+by)\s*([^。；;\n]+)",text,re.I)
    if not clause:
        clause = re.search(r"(?:汇总|聚合|分组)\s*(?:维度)?\s*[:：为是]\s*([^。；;\n]+)",text)
    if not clause:
        return [], [], []
    phrase = re.split(r"汇总|聚合|分组|分析|[。；;]",clause.group(1),maxsplit=1)[0]
    dims = _alias_matches(phrase,[(alias,dim) for dim,aliases in DIMENSION_ALIASES.items() for alias in aliases])
    return dedupe(dims), [], []


def extract_anomaly_rules(text: str):
    low = text.lower()
    rules = []
    for rule, aliases in RULE_ALIASES.items():
        if any(alias.lower() in low for alias in aliases):
            rules.append(rule)
    compact = re.sub(r"\s+", "", low)
    if re.search(r"售价(?:为|是|等于|=|：|:)?(?:0(?![\d.])|零)", compact):
        rules.append("zero_sales_with_units")
    if re.search(r"units?(?:=|为|是)?0.*(?:sales|销售|销售额|price_subtotal).*?(?:不为|不是|!=|<>|大于|>|非)0", compact, flags=re.I) or re.search(r"(?:销量|数量)(?:=|为|是)?0.*(?:销售|销售额).*?(?:不为|不是|!=|<>|大于|>|非)0", compact, flags=re.I):
        rules.append("zero_units_with_sales")
    if re.search(r"(?:sales|销售|销售额|price_subtotal)(?:=|为|是)?0.*units?.*?(?:不为|不是|!=|<>|大于|>|非)0", compact, flags=re.I) or re.search(r"(?:销售|销售额)(?:=|为|是)?0.*(?:销量|数量).*?(?:不为|不是|!=|<>|大于|>|非)0", compact, flags=re.I):
        rules.append("zero_sales_with_units")
    if "异常" in text and not rules:
        # Conservative default: do not run every rule silently; ask for confirmation.
        return [], ["识别到“异常”，但未能确定具体异常规则。请选择成本、销量、销售额、运费、促销、广告或利润率异常。"]
    return dedupe(rules), []


def infer_query_mode(text: str, rules: list[str]) -> str:
    anomaly_words = ["异常", "不对", "错误", "问题", "缺失", "为0", "大于", "小于", "超过", "negative", "missing", "ratio", "anomaly", "error"]
    if rules or any(w.lower() in text.lower() for w in anomaly_words):
        return "data_anomaly_query"
    return "data_query"


def extract_filters(text: str, result: dict) -> None:
    text = EXPLICIT_DAY.sub(' ',text)
    result["filters"]["marketplace"].extend(_alias_matches(text,MARKETPLACE_ALIASES.items()))
    patterns = {
        "main_ir": r"(?:main\s*ir|主\s*ir|主产品)\s*(?:是|为|=|:)\s*([A-Za-z0-9_#\-.]+)",
        "ir": r"\bir\b\s*(?:是|为|=|:)\s*([A-Za-z0-9_#\-.]+)",
        "sku": r"\bsku\b\s*(?:是|为|=|:)\s*([A-Za-z0-9_#\-.]+)",
        "store": r"\bstore\b\s*(?:是|为|=|:)\s*([A-Za-z0-9_#\-.]+)",
        "order_id": r"(?:order\s*id|订单号)\s*(?:是|为|=|:)\s*([A-Za-z0-9_#\-.]+)",
    }
    for field, pattern in patterns.items():
        probe = re.sub(r"(?:main\s*ir|主\s*ir)\b"," ",text,flags=re.I) if field=='ir' else text
        for m in re.finditer(pattern, probe, flags=re.I):
            result["filters"][field].append(m.group(1).rstrip('.'))
    # Common compact forms: "IR ABC", "ABC 这个IR", "SKU ABC", "ABC 这个SKU" without equals.
    for field, token in [("main_ir",r"main\s*ir|主\s*ir|主产品"),("sku","sku"),("ir","ir")]:
        probe = re.sub(r"(?:main\s*ir|主\s*ir)\b"," ",text,flags=re.I) if field=='ir' else text
        for pattern in (rf"(?<![A-Za-z0-9_])(?:{token})(?![A-Za-z0-9_])\s+({CODE})",
                        rf"(?<![A-Za-z0-9_#.\-])({CODE})\s*(?:这个|该)\s*(?:{token})(?![A-Za-z0-9_])"):
            result["filters"][field].extend(
                m.group(1).rstrip('.') for m in re.finditer(pattern,probe,re.I)
                if len(m.group(1))>=4 and m.group(1).lower() not in {'main','group','store','marketplace','sku','yesterday','today'})


def fallback_parse(description: str, today: date | None = None) -> dict:
    result = default_parser_result()
    text = description or ""
    try:
        parsed_range = parse_time_range(text,today)
    except (ValueError,OverflowError):
        parsed_range = None
        result['invalid_time_range'] = True
        result['warnings'].append('日期无效、顺序有误或超过一年。请重新选择开始和结束日期。')
    if parsed_range:
        start, end, source, label, note = parsed_range
        result["start_date"] = start.isoformat()
        result["end_date"] = end.isoformat()
        result["time_range"].update({"start_date": start.isoformat(), "end_date": end.isoformat(), "source_text": source, "display_label": label})
        result["notes"].append(note)
        result["confidence"]["time_range"] = 0.98
        if (end-start).days>366:
            result["start_date"] = result["end_date"] = None
            result["time_range"].update(start_date=None,end_date=None)
            result["invalid_time_range"] = True
            result["warnings"].append("查询范围超过一年，请重新选择开始和结束日期。")
    dims, dim_warnings, unresolved = extract_aggregation_dimensions(text)
    result["warnings"].extend(dim_warnings)
    result["unresolved_terms"].extend(unresolved)
    rules, warnings = extract_anomaly_rules(text)
    result["anomaly_rules"] = rules
    if 'zero_sales_with_units' in rules and '售价' in text:
        result['notes'].append('“售价为0”按现有规则 zero_sales_with_units 检查：销售额 sales = 0 且数量 units != 0；不是单独检查 price_unit。')
    result["warnings"].extend(warnings)
    result["query_mode"] = infer_query_mode(text, rules)
    result["intent"] = result["query_mode"]
    extract_filters(text, result)
    for field, values in result["filters"].items():
        result[field] = dedupe(values)
        result["filters"][field] = result[field]
    if dims:
        result["aggregation_dimensions"] = dims
        result["aggregation_dimensions_source"] = "user_specified"
    elif any(RULES[rule].level == 'aggregate' for rule in rules):
        result["aggregation_dimensions"] = ["marketplace", "store", "sku", "day"]
        result["aggregation_dimensions_source"] = "derived_from_rule_grain"
    elif result.get("sku"):
        result["aggregation_dimensions"] = ["sku"]
        result["aggregation_dimensions_source"] = "derived_from_sku_filter"
    elif result.get("ir"):
        result["aggregation_dimensions"] = ["ir"]
        result["aggregation_dimensions_source"] = "derived_from_ir_filter"
    elif result.get("main_ir"):
        result["aggregation_dimensions"] = ["main_ir"]
        result["aggregation_dimensions_source"] = "derived_from_main_ir_filter"
    else:
        result["aggregation_dimensions"] = ["main_ir"]
        result["aggregation_dimensions_source"] = "default_main_ir_when_empty"
    for required in ["start_date", "end_date"]:
        if not result.get(required):
            result["missing_required_fields"].append(required)
    if result["query_mode"] == "data_anomaly_query" and "异常" in text and not result["anomaly_rules"]:
        result["missing_required_fields"].append("anomaly_rules")
    if not any(result.get(k) for k in ["sku", "main_ir", "ir", "marketplace", "store", "order_id"]):
        result["notes"].append("没有识别到明确的 SKU / IR / Main IR / Marketplace / Store / Order ID；如需缩小范围，请补充定位 filter。")
    return sanitize_parser_result(result)
