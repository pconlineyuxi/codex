"""Shared read-only assessments. Rule hits are candidates, never root-cause proof."""
from collections import Counter
from datetime import datetime, time, timedelta, timezone
from hashlib import sha256
import json
import os
from zoneinfo import ZoneInfo

import pandas as pd

from bi_check_agent import core, patrol_policy, cost_provenance, outbound_evidence
from bi_check_agent.rule_catalog import rules_with_tag

ZONE = ZoneInfo('America/New_York')
KEY = ['order_id', 'market_place', 'store', 'sku', 'ir', 'date_order']
LABELS = {'waiting_data':'等待数据', 'unknown':'无法判断', 'business_observation':'经营观察',
          'suspected_error':'疑似数据错误', 'verified_difference':'已验证数据差异'}
COST_RULES = frozenset(rules_with_tag('lifecycle_cost'))
SALES_RULES = frozenset(rules_with_tag('lifecycle_sales'))


def key_for(row):
    def value(k):
        v = row.get(k)
        if v is None or pd.isna(v): return None
        return pd.Timestamp(v).isoformat() if k == 'date_order' else str(v)
    values=[value(k) for k in KEY]
    if values[-1] is None:
        values.append(None if pd.isna(row.get('day')) else str(row.get('day')))
    return sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def cost_due(scan, now):
    """The business deadline, shared with creation/outbound cohort checks."""
    if scan is None or pd.isna(scan): return None
    stamp = pd.Timestamp(scan)
    stamp = stamp.tz_localize('UTC') if stamp.tzinfo is None else stamp.tz_convert('UTC')
    day = stamp.tz_convert(ZONE).date()
    return now >= datetime.combine(day + timedelta(days=1), time(9), ZONE)


SOURCE_SQL = """
SELECT p.order_line_id,p.order_name AS order_id,p.market_place,p.store,p.sku,p.ir,p.date_order,
       p.product_cost_unit AS source_cost,p.price_subtotal-ABS(p.promotion) AS source_sales, p.units AS source_units,
       p.hardware_cost AS source_hardware_cost,p.removed_hardware AS source_removed_hardware,
       sl.product_cost_unit AS raw_cost,sl.order_id AS raw_order_id,sl.product_id,so.create_date AS created_at,so.name AS order_number,
       so.state AS order_state,so.walmart_status,so.is_amazon_canceled,
       so.amz_fulfullment_order_status,so.cwzy_ss_order_status,sl.qty_delivered,
       outbound.last_scan_at,outbound.positive_scan_records, matches.line_matches,
       mv.result_matches,mv.result_cost,mv.result_sales,mv.result_units,mv.result_hardware_cost,mv.result_removed_hardware
FROM bi.ba_profit_order_line_info p
JOIN public.sale_order_line sl ON sl.id=p.order_line_id
JOIN public.sale_order so ON so.id=sl.order_id
LEFT JOIN LATERAL (
    SELECT MAX(h.scan_time) AS last_scan_at, COUNT(*) AS positive_scan_records FROM public.order_outbound_history h
    WHERE h.order_id=sl.order_id AND h.product_id=sl.product_id AND h.scan_qty>0
) outbound ON TRUE
LEFT JOIN LATERAL (
    SELECT COUNT(*) AS line_matches FROM public.sale_order_line x
    WHERE x.order_id=sl.order_id AND x.product_id=sl.product_id
) matches ON TRUE
LEFT JOIN LATERAL (
    SELECT COUNT(*) AS result_matches,MIN(m.product_cost_unit) AS result_cost,
           MIN(m.price_subtotal-ABS(m.promotion)) AS result_sales, MIN(m.units) AS result_units,
           MIN(m.hardware_cost) AS result_hardware_cost, MIN(m.removed_hardware) AS result_removed_hardware
    FROM bi.ba_mv_profit_order_line_and_ad_info m
    WHERE m.type='order' AND m.order_name=p.order_name
      AND m.market_place IS NOT DISTINCT FROM p.market_place
      AND m.store IS NOT DISTINCT FROM p.store AND m.sku IS NOT DISTINCT FROM p.sku
      AND m.ir IS NOT DISTINCT FROM p.ir AND m.date_order=p.date_order
      AND m.main_ir NOT IN ('SHIPPING FEE','SHIPMENT DISCOUNT','GIFT WRAPPER FEE','PROMOTION DISCOUNT')
) mv ON TRUE
WHERE p.order_name IN ({placeholders})
  AND p.date_order>=:start AND p.date_order<:end
  AND p.main_ir NOT IN ('SHIPPING FEE','SHIPMENT DISCOUNT','GIFT WRAPPER FEE','PROMOTION DISCOUNT')
LIMIT :max_rows
"""


def fetch_source(rows, request, query_fn):
    names = sorted(set(rows.order_id.dropna().astype(str))) if 'order_id' in rows else []
    frames, total, size = [], 0, 0
    cap = int(os.getenv('MAX_RESULT_ROWS', '50000'))
    if cap < 1: raise ValueError('读取上限必须大于零')
    for offset in range(0, len(names), 200):
        params = {f'o{i}':n for i,n in enumerate(names[offset:offset+200])}
        params.update(start=str(request.start_date),end=str(request.end_date),max_rows=cap+1)
        placeholders = ','.join(':'+k for k in params if k.startswith('o'))
        kind='sales' if set(request.anomaly_rules)&SALES_RULES else 'cost'
        sql=SOURCE_SQL
        if kind=='cost':
            # The deployed profit view takes cost unchanged from this base view.
            # Avoid its unrelated settlement/promotion joins for cost-only probes.
            sql=sql.replace('FROM bi.ba_profit_order_line_info p','FROM bi.ba_order_line_info p').replace('p.price_subtotal-ABS(p.promotion) AS source_sales, p.units AS source_units',
                    'NULL::double precision AS source_sales, NULL::double precision AS source_units')
        from bi_check_agent.db import source_timezone
        with source_timezone():
            frame = query_fn(sql.format(placeholders=placeholders), params)
        if len(frame)>cap: raise ValueError('原因核查来源超限')
        total += len(frame)
        size += int(frame.memory_usage(index=True,deep=True).sum())
        if total>int(os.getenv('MAX_QUERY_TOTAL_ROWS','500000')) or size>int(os.getenv('MAX_QUERY_MEMORY_MB','256'))*1024*1024:
            raise ValueError('原因核查超过累计上限')
        frame=frame.copy()
        frame['_source_kind']=kind
        if kind=='cost':
            frame=outbound_evidence.enrich_source(frame, query_fn)
            frame=cost_provenance.enrich(frame, query_fn)
        frames.append(frame)
    return pd.concat(frames,ignore_index=True) if frames else pd.DataFrame()


def assess(rule, row, source, now, *, matches=1):
    """No free-text causal claims. Each conclusion has explicit prerequisite facts."""
    result = {'assessment':'business_observation','cause_status':'unresolved',
              'reason_code':'business_signal','facts':[], 'missing_evidence':[],
              'conclusion':'规则条件命中，需结合业务判断。'}
    if rule not in COST_RULES | SALES_RULES:
        if rule in rules_with_tag('patrol_data_issue'):
            result.update(assessment='suspected_error',reason_code='rule_candidate',conclusion='规则条件命中，尚需验证业务适用条件。')
        return result
    result.update(assessment='unknown',reason_code='source_unavailable',conclusion='缺少唯一匹配的来源证据，暂不能判断。',
                  missing_evidence=['订单行、实际出库与直接利润来源'])
    if matches != 1:
        result.update(reason_code='ambiguous_match',conclusion='来源或结果不唯一，无法把异常归属到具体订单行。')
        return result
    if source is None: return result
    if isinstance(source.get('cost_review'),dict): result['cost_review']=source['cost_review']
    required = ['order_line_id','result_matches','result_cost','result_sales','source_cost','source_sales','raw_cost','last_scan_at','line_matches','created_at','order_state','walmart_status']
    if any(k not in source for k in required): return result
    if pd.isna(source['result_matches']) or source['result_matches'] != 1:
        result.update(reason_code='ambiguous_result',conclusion='结果视图缺少唯一对应记录，无法验证本次候选。')
        return result
    operands = {'result_cost':'product_cost_unit'} if rule in COST_RULES else {'result_sales':'sales'}
    if rule in {'zero_sales_with_units','zero_units_with_sales'}:
        operands['result_units'] = 'units'
        required += ['result_units','source_units']
    if rule=='unit_cost_non_positive':
        operands.update(result_hardware_cost='hardware_cost',result_removed_hardware='removed_hardware')
        required += ['result_hardware_cost','result_removed_hardware','source_hardware_cost','source_removed_hardware']
    if any(key not in source for key in required):
        return result
    def same(a,b):
        if pd.isna(a) or pd.isna(b): return pd.isna(a) and pd.isna(b)
        return abs(float(a)-float(b))<=1e-8
    if any(not same(source[key],row.get(value)) for key,value in operands.items()):
        result.update(reason_code='snapshot_changed',conclusion='核查时结果金额或数量已变化，请重新查询后判断。')
        return result
    source_fields = {k:k.replace('result_','source_') for k in operands}
    source_changed = any(not same(source[result_key],source[source_key]) for result_key,source_key in source_fields.items())
    if rule in {'zero_sales_with_units','zero_units_with_sales','unit_cost_non_positive'}:
        if any(pd.isna(source[key]) for key in {*operands,*source_fields.values()}):
            result.update(reason_code='source_operand_missing',conclusion='销售数量或总成本计算所需字段缺失，无法复核规则。')
            return result
    context = {**row,**source}
    if 'result_units' in operands:
        context['units'] = source['source_units']
    applicability = patrol_policy.decision(rule,context,now)
    if applicability and (applicability['reason'] not in {'stale_unfulfilled','confirmed_marketing_sample'} or not source_changed):
        state = applicability['state']
        result.update(assessment={'exempt':'business_observation','deferred':'waiting_data','unknown':'unknown'}[state],
                      cause_status='not_applicable' if state=='exempt' else 'unresolved',
                      reason_code=applicability['reason'],conclusion=patrol_policy.REASONS[applicability['reason']],
                      applicability_state=state,missing_evidence=[] if state=='exempt' else ['实际平台履约状态'])
        return result
    if source['order_state']!='sale' or source['walmart_status']=='cancelled':
        result.update(reason_code='business_scope_changed',conclusion='来源业务状态已变化，需要重新核对覆盖范围。')
        return result
    result['missing_evidence'] = ['对应补齐任务的完成记录及覆盖范围']
    result['facts'] = ['已唯一关联到订单行及本次结果记录。']
    measurements = {'raw_cost','source_cost','result_cost','source_sales','result_sales',*operands,*source_fields.values()}
    result['measurements']={k:None if pd.isna(source[k]) else float(source[k]) for k in sorted(measurements)}
    result['sources']=['public.sale_order_line','public.order_outbound_history',
                       'bi.ba_order_line_info' if source.get('_source_kind')=='cost' else 'bi.ba_profit_order_line_info',
                       'bi.ba_mv_profit_order_line_and_ad_info']
    if rule in COST_RULES:
        if not outbound_evidence.resolved(source):
            result.update(reason_code='ambiguous_outbound',conclusion='同一订单商品对应多条订单行，无法确认具体出库归属。')
            return result
        due = cost_due(source['last_scan_at'],now)
        if due is None:
            result.update(assessment='waiting_data',reason_code='not_shipped',conclusion='未发现有效出库扫描，尚不能要求成本已经补齐。')
            return result
        result['facts'].append('已找到有效出库扫描。')
        if not due:
            result.update(assessment='waiting_data',reason_code='before_cost_deadline',conclusion='尚未到出库后次日纽约时间 09:00 的预期成本补齐时点。')
            return result
        result['facts'].append('已超过预期成本补齐时点；此时点不代表任务成功。')
        if rule=='missing_product_cost' and pd.isna(source['raw_cost']):
            result.update(assessment='suspected_error',cause_status='pending',reason_code='raw_cost_missing',
                          conclusion='已定位到销售订单行原始成本字段为空；为何未写入仍待任务证据核实。')
            result['facts'].append('销售订单行原始成本字段为空。')
        elif source_changed:
            result.update(assessment='verified_difference',cause_status='pending',reason_code='source_result_mismatch',
                          conclusion='同一次来源核查中，直接利润来源与结果视图的成本字段不一致；刷新或计算原因仍待核实。')
            result['facts'].append('同一次数据库读取已验证来源与结果成本不一致。')
        else:
            result.update(assessment='suspected_error',cause_status='pending',reason_code='cost_still_non_positive',
                          conclusion='出库并超过预期时点后，来源成本仍命中规则；需核查成本写入及计算依据。')
    else:
        created = pd.Timestamp(source['created_at'])
        if pd.isna(created): return result
        created = created.tz_localize('UTC') if created.tzinfo is None else created.tz_convert('UTC')
        due = datetime.combine(created.tz_convert(ZONE).date()+timedelta(days=1),time(),ZONE)
        if now < due:
            result.update(assessment='waiting_data',reason_code='before_sales_deadline',conclusion='尚未到创建当日销售补齐的预期时点。')
        elif source_changed:
            result.update(assessment='verified_difference',cause_status='pending',reason_code='source_result_mismatch',conclusion='直接利润来源与结果视图的销售金额或数量不一致，原因待核实。')
            result['facts'].append('同一次数据库读取已验证来源与结果的销售金额或数量不一致。')
        else:
            result.update(assessment='suspected_error',cause_status='pending',reason_code='sales_still_abnormal',conclusion='超过预期补齐时点后来源销售仍命中规则，需核对原始销售及补齐任务。')
    return result


def build(rows, anomalies, request, mode, query_fn, now=None):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None: raise ValueError('核查时间必须带时区')
    failures, frames = [], []
    if not anomalies.empty and mode!='demo':
        for kind, rules in [('cost',COST_RULES),('sales',SALES_RULES)]:
            candidates=anomalies[anomalies['anomaly_rules'].map(lambda value:bool(set(value.split(', ')) & rules))]
            if candidates.empty:
                continue
            part=request.model_copy(update={'anomaly_rules':sorted(set(request.anomaly_rules)&rules)})
            try:
                frames.append(fetch_source(candidates,part,query_fn))
            except Exception:
                failures.append(kind)
    source=pd.concat(frames,ignore_index=True) if frames else pd.DataFrame()
    failure='来源核查未完成，保留候选，不确认原因或恢复。' if failures else None
    indexed = {}
    for record in source.to_dict('records'):
        indexed.setdefault((key_for(record),record['_source_kind']),[]).append(record)
    counts = Counter(key_for(row) for row in rows.to_dict('records') if row.get('type')=='order')
    grouped = {}
    unresolved = set()
    for row in anomalies.to_dict('records'):
        obj = key_for(row)
        for rule in row['anomaly_rules'].split(', '):
            candidates = indexed.get((obj,'cost' if rule in COST_RULES else 'sales'),[])
            item = assess(rule,row,candidates[0] if len(candidates)==1 else None,now,
                          matches=max(len(candidates),counts.get(obj,1)))
            if mode=='demo':
                item.update(assessment='business_observation' if rule not in COST_RULES|SALES_RULES else 'suspected_error',
                            cause_status='unresolved',reason_code='synthetic_demo',facts=['合成演示样本。'],missing_evidence=[],conclusion='演示规则命中，不代表真实业务原因。')
            if item['assessment'] in {'unknown','waiting_data'}: unresolved.add(obj)
            group = tuple(None if pd.isna(row.get(k)) else str(row.get(k)) for k in ['market_place','store','sku','day'])
            identity = (group,rule,item['assessment'],item['reason_code'])
            measurements=item.pop('measurements',{})
            cost_review=item.pop('cost_review',None)
            if identity not in grouped:
                grouped[identity] = {**dict(zip(['market_place','store','sku','day'],group)),**item,'rule':rule,'count':0,'object_keys':[],'measurement_ranges':{}}
            grouped[identity]['count']+=1
            grouped[identity]['object_keys'].append(obj)
            if cost_review:
                reviews=grouped[identity].setdefault('cost_reviews',[])
                if cost_review not in reviews: reviews.append(cost_review)
            for field,value in measurements.items():
                span=grouped[identity]['measurement_ranges'].setdefault(field,{'min':None,'max':None,'missing_count':0})
                if value is None:span['missing_count']+=1
                else:
                    span['min']=value if span['min'] is None else min(span['min'],value)
                    span['max']=value if span['max'] is None else max(span['max'],value)
    items = list(grouped.values())
    for i,item in enumerate(items):
        item['evidence_id']='diagnosis-'+sha256(json.dumps([request.model_dump(mode='json'),item],sort_keys=True,default=str).encode()).hexdigest()[:16]
        item['assessment_label']=LABELS[item['assessment']]
    return {'schema_version':1,'source_status':'failed' if failure else ('read' if not source.empty else 'not_read'),
            'checked_at':now.isoformat(),
            'source_session_timezone':'UTC','business_timezone':str(ZONE),
            'source_error':failure,'failed_cohorts':failures,'job_completion_verified':False,'assessments':items,
            'unresolved_keys':sorted(unresolved),
            'summary':{state:len({obj for i in items if i['assessment']==state for obj in i['object_keys']}) for state in LABELS},
            'rule_hit_count':sum(i['count'] for i in items),
            'limitations':['任务完成记录尚未接入；数据差异及原始字段缺失不能证明具体任务失败。',
                           '销售与退款抵消不是已确认业务情形，未作为异常解释或豁免。']}


def public(report):
    if report is None: return None
    return {k:([{a:b for a,b in item.items() if a!='object_keys'} for item in value] if k=='assessments' else value)
            for k,value in report.items() if k!='unresolved_keys'}
