from __future__ import annotations

import json
import os
import re
from datetime import date
from typing import Any

from bi_check_agent.ai_errors import failure_detail as _ai_failure_detail
from bi_check_agent import parser_rules
from bi_check_agent.parser_rules import EXPLICIT_DAY, fallback_parse
from bi_check_agent.parser_schema import (
    ALLOWED_AGGREGATION_DIMENSIONS,
    ANOMALY_RULES,
    FILTER_FIELDS,
    RULE_ALIASES,
    default_parser_result,
    sanitize_parser_result,
)


def today_est():
    return parser_rules.today_est()


def _clean_json_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return {}
    text = value.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?", "", text, flags=re.I).strip()
        text = re.sub(r"```$", "", text).strip()
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, flags=re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                return {}
    return {}


def _merge_rule_overrides(description: str, parsed: dict[str, Any], today: date | None = None) -> dict[str, Any]:
    rule_result = fallback_parse(description,today)
    if rule_result["parsed"]:
        parsed.update(start_date=rule_result["start_date"],end_date=rule_result["end_date"],
                      time_range=rule_result["time_range"])
    elif rule_result["invalid_time_range"]:
        parsed.update(start_date=None,end_date=None,time_range=rule_result["time_range"],invalid_time_range=True)
    elif parsed.get("start_date") or parsed.get("end_date"):
        try:
            span = (date.fromisoformat(parsed["end_date"])-date.fromisoformat(parsed["start_date"])).days
            if not 1 <= span <= 366:
                raise ValueError('invalid date span')
        except (KeyError,TypeError,ValueError):
            parsed.update(start_date=None,end_date=None,time_range=rule_result["time_range"],invalid_time_range=True)
            parsed.setdefault("warnings",[]).append('模型未能识别有效日期范围。请重新选择开始和结束日期。')
    if rule_result.get("aggregation_dimensions") and (
        rule_result.get("aggregation_dimensions_source") == "user_specified"
        or not parsed.get("aggregation_dimensions")
    ):
        parsed["aggregation_dimensions"] = rule_result["aggregation_dimensions"]
        parsed["aggregation_dimensions_source"] = rule_result["aggregation_dimensions_source"]
    if rule_result.get("anomaly_rules"):
        existing = list(parsed.get("anomaly_rules") or [])
        parsed["anomaly_rules"] = existing + [r for r in rule_result["anomaly_rules"] if r not in existing]
    for field in FILTER_FIELDS:
        values = list(parsed.get(field) or [])
        rule_values = list(rule_result.get(field) or [])
        if field in {'sku','ir','main_ir','order_id','store'}:
            values = [value for value in values if not EXPLICIT_DAY.fullmatch(str(value))]
        if field == 'marketplace' and rule_values:
            values = [v for v in values if not any(
                other.lower().startswith(v.lower()+' ') or other.lower()=='neweggbusiness' and v.lower()=='newegg'
                for other in rule_values if other.lower()!=v.lower()
            )]
        merged = values + [v for v in rule_values if str(v).lower() not in {str(x).lower() for x in values}]
        parsed[field] = merged
        parsed.setdefault("filters", {})[field] = merged
    for key in ["warnings", "notes", "unresolved_terms", "missing_required_fields"]:
        parsed.setdefault(key, [])
        for item in rule_result.get(key, []):
            if item not in parsed[key]:
                parsed[key].append(item)
    if parsed.get("start_date") and parsed.get("end_date"):
        parsed["missing_required_fields"] = [f for f in parsed.get("missing_required_fields", []) if f not in {"start_date", "end_date"}]
    if "zero_sales_with_units" in rule_result.get("anomaly_rules", []) and "售价" in description:
        # Remove only the contradicted warning for this recognized expression;
        # keep all other unsupported conditions visible for review.
        for key in ["warnings", "unresolved_terms"]:
            parsed[key] = [item for item in parsed.get(key, []) if not (
                "售价" in str(item) and any(word in str(item) for word in ["不在", "不支持", "无法映射", "未支持", "未识别"])
            )]
    # Deterministic parser owns query mode and required anomaly behavior.
    if rule_result.get("query_mode"):
        parsed["query_mode"] = rule_result["query_mode"]
        parsed["intent"] = rule_result["query_mode"]
    if parsed.get("anomaly_rules") or parsed.get("query_mode") == "data_query":
        parsed["missing_required_fields"] = [f for f in parsed.get("missing_required_fields", []) if f != "anomaly_rules"]
    return parsed


def ai_parse(description: str) -> dict[str, Any]:
    api_key = os.getenv("OPENAI_API_KEY")
    model = os.getenv("OPENAI_MODEL", "gpt-5.4")
    today = today_est()
    if not api_key:
        fallback = fallback_parse(description,today)
        fallback['ai_status'] = 'not_configured'
        fallback['warnings'].append('尚未配置模型 API Key，当前使用本地规则解析；请核对草稿。')
        return fallback

    system_prompt = f"""
You are a strict parser for a controlled product-profit data anomaly query tool.
Convert the user's natural-language request into JSON only.
Do not write SQL. Do not calculate metrics. Do not invent filters or anomaly rules.

Hard rules:
- intent/query_mode is data_query for normal data lookup and data_anomaly_query only when the user explicitly asks for anomalies/problems or names an anomaly rule; data_domain is product_profit.
- Timezone is America/New_York. Current local date is {today.isoformat()}.
- Resolve relative dates against this current date, never your training cutoff or example data.
- 今年/this year means the current calendar year, 去年/last year means the preceding calendar year.
- 今年截至目前/year to date starts January 1 and ends tomorrow (exclusive).
- All date ranges are left-closed and right-open: date_order >= start_date AND date_order < end_date.
- Full natural month ranges must use first day of next month as end_date.
- Empty filter arrays mean no restriction / all values.
- Business filters apply to both type='order' and type='ad_daily'.
- Only choose anomaly_rules from: {ANOMALY_RULES}
- Supported business aliases: {RULE_ALIASES}
- 售价为0/售价是0/售价等于零 maps to existing zero_sales_with_units (sales = 0 AND units != 0); this is supported. Explain that this rule checks sales amount with nonzero quantity, not price_unit alone.
- Only choose aggregation_dimensions from: {ALLOWED_AGGREGATION_DIMENSIONS}
- aggregation_dimensions must not be empty. If none are specified or derived from the filters, use ["main_ir"] and aggregation_dimensions_source="default_main_ir_when_empty".
- Only choose filter fields from: {FILTER_FIELDS}
- If the user asks for normal data without anomaly language, keep anomaly_rules empty and do not add missing_required_fields for anomaly_rules.
- If the user says only "异常" without a specific anomaly type, keep anomaly_rules empty and add missing_required_fields=["anomaly_rules"].

Return this JSON shape:
{{
  "parsed": true,
  "intent": "data_query|data_anomaly_query",
  "query_mode": "data_query|data_anomaly_query",
  "data_domain": "product_profit",
  "start_date": "YYYY-MM-DD"|null,
  "end_date": "YYYY-MM-DD"|null,
  "time_range": {{"start_date": "YYYY-MM-DD"|null, "end_date": "YYYY-MM-DD"|null, "timezone": "America/New_York", "boundary": "left_closed_right_open", "source_text": string|null, "display_label": string|null}},
  "anomaly_rules": [],
  "aggregation_dimensions": [],
  "aggregation_dimensions_source": "user_specified|default_main_ir_when_empty|not_specified",
  "filters": {{"marketplace": [], "store": [], "sku": [], "main_ir": [], "ir": [], "order_id": [], "follower": [], "brand": [], "category": [], "category_exclude": [], "ir_exclude": [], "attribute_use_for": [], "attribute_screen_size": [], "attribute_touch": [], "attribute_processor_series": []}},
  "output_level": "aggregate_with_anomaly_samples",
  "filter_policy": {{"empty_array_means_all": true, "apply_same_business_filters_to_order_and_ad_daily": true}},
  "missing_required_fields": [],
  "confidence": {{}},
  "warnings": [],
  "unresolved_terms": [],
  "notes": []
}}
""".strip()
    try:
        from openai import OpenAI
        client = OpenAI(api_key=api_key, timeout=20, max_retries=1)
        response = client.chat.completions.create(
            model=model,
            response_format={"type": "json_object"},
            messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": description}],
        )
        choice = response.choices[0]
        if getattr(choice, 'finish_reason', None) not in (None, 'stop'):
            raise ValueError('Incomplete parser response')
        raw = _clean_json_dict(choice.message.content or "{}")
        if not isinstance(raw, dict) or not raw:
            raise ValueError('Empty or invalid parser response')
        merged = default_parser_result()
        merged.update(raw)
        merged["source"] = "openai_with_rule_validation_v20"
        merged['ai_status'] = 'succeeded'
        merged['ai_error_code'] = None
        return sanitize_parser_result(_merge_rule_overrides(description, sanitize_parser_result(merged),today))
    except Exception as exc:
        fallback = fallback_parse(description,today)
        fallback["source"] = "fallback_after_ai_error_v20"
        code, message = _ai_failure_detail(exc)
        fallback['ai_status'] = 'failed'
        fallback['ai_error_code'] = code
        fallback.setdefault("warnings", []).append(message + ' 已使用本地规则生成草稿，可能遗漏条件；请核对日期、筛选、汇总维度和检查规则。')
        return sanitize_parser_result(fallback)


def parse_business_description(description: str) -> dict[str, Any]:
    if not description.strip():
        result = default_parser_result()
        result["missing_required_fields"] = ["description"]
        result["notes"].append("请输入自然语言查询描述。")
        return sanitize_parser_result(result)
    if len(description)>4000:
        raise ValueError('业务问题过长，请控制在 4000 字以内。')
    result=ai_parse(description)
    for field in ['has_product_cost','has_sale_price']:
        m=re.search(rf'{field}\s*(?:=|为|是)\s*(true|false|是|否)',description,re.I)
        if m: result[field]=[m.group(1).lower() in {'true','是'}]
    return result
