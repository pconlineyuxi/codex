"""Local Product Profit workbench; one shared engine for queries and monitoring."""
from datetime import date, datetime, timedelta
import json
import os
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st
from dotenv import load_dotenv

from bi_check_agent.ai_parser import parse_business_description
from bi_check_agent.ai_errors import AIServiceError
from bi_check_agent.ai_feedback import remember_ai_outcome, render_ai_notice
from bi_check_agent.models import AnomalyQueryRequest
from bi_check_agent.contracts import analysis_status
from bi_check_agent.service import summarize_findings, without_order_samples, available_business_options
from bi_check_agent.monitor import MonitorStore
from bi_check_agent.patrol_ui import clear_batch_selection
from bi_check_agent.service import RULE_LABELS, query, decompose, evaluate_plan, records
from bi_check_agent.ui_labels import FIELD_LABELS, RULE_LABELS_EN


def _now():
    return datetime.now(ZoneInfo('America/New_York')).date()


def finding_display(frame):
    display = frame.rename(columns=FIELD_LABELS).copy()
    if 'Rule' in display:
        display['Rule'] = display['Rule'].map(lambda rule: RULE_LABELS_EN.get(rule,rule))
    return display


def _csv(label, frame, filename):
    # Prevent a string cell from becoming an Excel formula on export.
    out=frame.copy()
    for c in out:
        out[c]=out[c].map(lambda x: "'"+x if isinstance(x,str) and x.startswith(('=','+','-','@')) else x)
    st.download_button(label,out.to_csv(index=False).encode('utf-8-sig'),filename,'text/csv')


def _err(exc):
    if isinstance(exc, AIServiceError):
        remember_ai_outcome('failed', exc.code)
    if isinstance(exc,(RuntimeError,ValueError)):
        st.error(str(exc))
    else:
        st.error('本次操作未完成，请检查本地服务配置。未将失败判定为检查通过。')


def diagnostic_results(evidence,namespace):
    from bi_check_agent.diagnostics import public
    report=public(evidence.get('diagnostics'))
    if not report:return
    st.markdown('**适用条件与原因核查**')
    if report.get('source_error'):st.warning(report['source_error'])
    items=report['assessments']
    if not items:
        st.info('本次没有规则候选；不代表数据已通过完整性验证。')
        return
    frame=pd.DataFrame([{'Marketplace':i['market_place'],'Store':i['store'],'SKU':i['sku'],'Date':i['day'],
        'Rule':RULE_LABELS_EN[i['rule']],'Assessment':i['assessment_label'],'Matches':i['count'],
        'Evidence':i['conclusion'],'Missing Evidence':'、'.join(i['missing_evidence'])} for i in items])
    st.dataframe(frame,width='stretch',hide_index=True)
    with st.expander('核查证据与 BA 核实记录'):
        identity=__import__('hashlib').sha256(json.dumps(evidence,sort_keys=True,default=str).encode()).hexdigest()
        choices={i['evidence_id']:i for i in items}
        selected=st.selectbox('选择核实分组',list(choices),format_func=lambda key:str(choices[key]['sku'] or '未提供SKU')+' · '+RULE_LABELS_EN[choices[key]['rule']],key=namespace+'_review_item')
        labels={'unknown':'证据不足','waiting_data':'等待数据补齐','normal':'已核实为正常业务','confirmed_error':'已核实为真实错误'}
        label=st.selectbox('BA 核实结论',list(labels),format_func=labels.get,key=namespace+'_review_label')
        note=st.text_area('核实依据',max_chars=4000,key=namespace+'_review_note')
        if st.button('保存核实记录',key=namespace+'_save_review'):
            try:
                MonitorStore().save_review(identity,selected,evidence['mode'],label,note)
                st.success('核实记录已保存。规则调整需复核后实施。')
            except Exception as exc:_err(exc)
        saved=[r for r in MonitorStore().reviews(evidence['mode']) if r['analysis_id']==identity]
        if saved:
            st.dataframe(pd.DataFrame([{'核实结果':labels[r['label']],'依据':r['note']} for r in saved]),hide_index=True,width='stretch')
        with st.expander('原始核查记录'):
            st.json(report)


def manual_scan(store, mode):
    saved=[p for p in store.plans() if p.get('mode')==('live' if mode=='live_test' else mode)]
    choices={p['id']:p for p in saved}
    selected=st.selectbox('手动巡查计划',['临时检查']+list(choices),format_func=lambda x:choices[x]['name'] if x in choices else x)
    plan=choices.get(selected)
    rules=st.multiselect('手动巡查规则',list(RULE_LABELS),default=(plan or {}).get('rules',['missing_product_cost','shipping_cost_ratio_high']),format_func=RULE_LABELS_EN.get)
    dims=st.multiselect('手动巡查汇总维度',['marketplace','store','sku','main_ir','ir','day','week','month'],default=(plan or {}).get('filters',{}).get('aggregation_dimensions') or ['marketplace','store','sku'],format_func=FIELD_LABELS.get)
    left,right=st.columns(2)
    start=left.date_input('巡查开始日期',_now()-timedelta(days=(plan or {}).get('lookback_days',1)))
    end=right.date_input('巡查结束日期（不包含）',_now())

    if not rules or not dims: st.warning('请至少选择一条规则和一个汇总维度。')
    filters={**(plan or {}).get('filters',{}),'aggregation_dimensions':dims}
    signature=json.dumps([mode,selected,str(start),str(end),rules,filters],sort_keys=True)
    if st.button('立即巡查',type='primary',disabled=not rules or not dims):
        try:
            filters={**(plan or {}).get('filters',{}),'aggregation_dimensions':dims}
            request=AnomalyQueryRequest(start_date=start,end_date=end,anomaly_rules=rules,**filters)
            with st.spinner('执行手动巡查…'):
                progress=st.progress(0,text='准备读取数据…')
                result=query(request,mode,progress=lambda done,total:progress.progress(done/total,text=f'已读取 {done}/{total} 天'))
                progress.empty()
                summary=summarize_findings(result['anomalies'],dims)
                # Manual runs are isolated from formal recovery and notification state.
                from pathlib import Path
                from uuid import uuid4
                record={'id':str(uuid4()),'plan_id':(plan or {}).get('id'),'evidence':result['evidence'],'summary':records(summary)}
                folder=Path(os.getenv('PROFIT_STATE_DB','.runtime/monitor.sqlite3')).parent/'manual-scans'
                folder.mkdir(parents=True,exist_ok=True)
                (folder/(record['id']+'.json')).write_text(json.dumps(record,ensure_ascii=False,default=str))
                from bi_check_agent.profit_analysis import scan_snapshot
                st.session_state['manual_scan_result']=(mode,record)
                st.session_state['manual_scan_snapshot']=scan_snapshot(record,request,result)
                st.session_state['manual_scan_signature']=signature
                st.session_state['manual_scan_failed']=False
                st.session_state['manual_scan_chat']=[]
            st.success('手动巡查完成，已保存独立检查记录；未更新正式异常恢复状态或发送通知。')
        except Exception as exc:
            st.session_state['manual_scan_failed']=True
            _err(exc)
    cached=st.session_state.get('manual_scan_result')
    if cached and cached[0]==mode:
        record=cached[1]
        st.caption(f"检查范围 {record['evidence']['start']} — {record['evidence']['end']} · {record['evidence']['row_count']} 条来源记录")
        frame=pd.DataFrame(record['summary'])
        if reason := record['evidence'].get('ad_scope_limit'):
            st.info(reason+' 本次未执行广告及含广告利润规则。')
        if not record['evidence']['row_count']: st.info('此范围没有查到符合筛选条件的记录。')
        elif set(record['evidence']['query']['anomaly_rules'])==set(record['evidence'].get('not_applicable_rules',[])):
            st.info('本次所选规则均不适用。')
        elif frame.empty: st.info('本次没有命中已执行的规则。')
        else:
            st.dataframe(finding_display(frame),width='stretch',hide_index=True)
        diagnostic_results(record['evidence'],'manual')
        st.download_button('下载手动巡查记录',json.dumps(record,ensure_ascii=False,indent=2,default=str),'manual-scan.json','application/json')
        scan_questions(record,mode,signature)


def scan_questions(record,mode,signature,namespace='manual_scan',title='就本次巡查继续提问',*,side_panel=False):
    from bi_check_agent import profit_analysis
    from bi_check_agent.source_analysis import public_evidence
    st.markdown('**'+title+'**')
    snapshot=st.session_state.get(namespace+'_snapshot')
    status=analysis_status(snapshot,mode,record_id=record['id'],
        scope_matches=signature==st.session_state.get(namespace+'_signature'),
        failed=st.session_state.get(namespace+'_failed',False))
    ready=status!='missing'
    stale=status=='stale'
    if not ready:
        st.info('这份结果没有保留源数据，请重新查询后再提问。' if side_panel else
                '这份旧巡查记录没有保留源数据，请点击“立即巡查”重新运行后再提问。')
    elif stale:
        if not side_panel:
            st.warning('巡查条件已变化或重新巡查未完成。下方保留旧结果，请重新巡查后继续提问。')
        else:
            st.caption('重新查询后可继续提问。')
    elif side_panel:
        st.caption(f"基于本次筛选后的 {len(snapshot['_source_frames']['current']):,} 条源记录。")
    else:
        st.caption(f"基于 {record['evidence']['start']} 至 {record['evidence']['end']}（结束日不含）的 {len(snapshot['_source_frames']['current'])} 条筛选后源记录分析；无需进行利润对比，也不要求成本字段完整。")
    chat=st.session_state.setdefault(namespace+'_chat',[])
    if chat and st.button('清空本次对话',key=namespace+'_clear'):
        st.session_state[namespace+'_chat']=[]
        chat=[]
    evidence_label = '查看回答依据' if side_panel else '查看巡查问答依据'
    if side_panel and not chat and ready and not stale:
        st.write('例如，哪些 SKU 的成本缺失最集中？')
    messages=st.container(height=360,autoscroll=True,border=False) if side_panel else st.container()
    placeholder='输入与本次查询有关的问题' if side_panel else '例如：成本缺失集中在哪些 SKU？有多少条记录同时命中多个规则？'
    if side_panel:
        question=st.chat_input(placeholder,key=namespace+'_question',disabled=not ready or stale)
    else:
        with st.container(border=True):
            question=st.chat_input(placeholder,key=namespace+'_question',disabled=not ready or stale)
    with messages:
        for item in chat:
            with st.chat_message(item['role']):
                st.markdown(item['content'])
                if item.get('evidence'):
                    with st.expander(evidence_label):st.json(public_evidence(item['evidence']))
    if question:
        with messages:
            with st.chat_message('user'):st.markdown(question)
            try:
                with st.chat_message('assistant'):
                    with st.spinner('正在分析筛选后的源数据…'):
                        reply=profit_analysis.answer(snapshot,question,chat)
                    remember_ai_outcome('succeeded')
                    st.markdown(reply['content'])
                    with st.expander(evidence_label):st.json(public_evidence(reply['evidence']))
                chat.extend([{'role':'user','content':question},{'role':'assistant',**reply}])
            except Exception as exc:_err(exc)


def overview(store, mode):
    st.subheader('计划巡查记录')
    st.caption('上方统计为计划巡查；下方手动巡查独立保存，可在本页继续提问。手动记录不计入计划异常历史。')
    st.caption('先确认检查是否完成，再看异常。没有检查记录不等于没有问题。')
    runs=[r for r in store.runs() if r.get('mode')==mode]
    incidents=[i for i in store.incidents() if i.get('mode')==mode]
    cols=st.columns(4)
    cols[0].metric('待核查异常',sum(i['status']=='open' for i in incidents))
    cols[1].metric('已恢复',sum(i['status']=='recovered' for i in incidents))
    cols[2].metric('失败 / 未完成',sum(r['status']!='succeeded' for r in runs))
    cols[3].metric('检查窗口',len(runs))
    if not runs:
        st.info('还没有巡查记录。先运行一次演示巡查，查看异常证据与后续复查。')
    elif runs:
        last=next((r for r in runs if r['status']=='succeeded'),None)
        if last: st.success(f"最近完成窗口：{last['window_start']} 至 {last['window_end']}（结束日期不包含）")
    if mode=='demo':
        st.markdown('**体验路径**：运行一次巡查 → 打开异常详情 → 重复运行验证去重。查询页可试用 `DEMO-COST` 和 `DEMO-SHIP`。')
        if st.button('运行一次演示巡查',type='primary'):
            plan=next((p for p in store.plans() if p['id']=='demo-daily'),None)
            if plan is None:
                plan=store.save_plan({'id':'demo-daily','name':'Product Profit 每日演示','mode':'demo','shadow':True,'enabled':True,
                     'hour':9,'minute':0,'lookback_days':1,'rules':['missing_product_cost','shipping_cost_ratio_high','ad_spend_without_sales'],'filters':{}})
            with st.spinner('检查演示数据并保存证据…'):
                result=store.run(plan,str(_now()-timedelta(days=1)),str(_now()),evaluate_plan)
            if result['status']=='succeeded': st.rerun()
            else: st.error(result.get('error','检查未完成'))
    if runs:
        st.markdown('**运行记录**')
        data=[{k:r.get(k) for k in ['window_start','window_end','status','attempts','error']} for r in runs[:100]]
        st.dataframe(pd.DataFrame(data),width='stretch',hide_index=True)
    if incidents:
        st.markdown('**最近异常**')
        for i in incidents[:8]:
            with st.container(border=True):
                st.markdown(f"**{RULE_LABELS_EN.get(i['rule'],i['rule'])}** · {'待核查' if i['status']=='open' else '已恢复'}")
                st.write(i['object'])
                st.caption(f"数据窗口 {i['window_start']} — {i['window_end']} · 实测值 {i['value']:.4g}")
                st.link_button('查看证据与历史',f"?incident={i['id']}&mode={mode}")


def business_filters(mode,start,end,parsed,namespace="query",windows=None):
    # Use form keys tied to parser output so a new draft fills all filter fields.
    import hashlib
    draft=namespace if namespace.startswith('profit') else namespace+hashlib.sha256(json.dumps(parsed,sort_keys=True,default=str).encode()).hexdigest()[:8]
    filters={}
    fields=['marketplace','store','sku','order_id','main_ir','ir']
    windows=windows or [(start,end)]
    window_key=str(windows)
    loaded=st.session_state.get(namespace+'business_options',{})
    if loaded.get('window')!=window_key: loaded={}
    if mode!='demo':
        if st.button('加载 Marketplace / Store',help='读取选定日期范围的选项。留空表示全部。',
                     key=namespace+'_load_options',disabled=any(lo is None or hi is None or lo>=hi for lo,hi in windows)):
            try:
                with st.spinner('读取平台和店铺名称…'):
                    loaded={'window':window_key,'pairs':[row for lo,hi in windows for row in available_business_options(lo,hi)]}
                    st.session_state[namespace+'business_options']=loaded
                if not loaded['pairs']: st.info('当前日期范围未找到平台和店铺选项。')
            except Exception as exc: _err(exc)
    columns=st.columns(3)
    for idx,key in enumerate(fields):
        label=FIELD_LABELS[key]
        if key in {'marketplace','store'} and mode!='demo':
            pairs=loaded.get('pairs',[])
            if key=='marketplace':
                options=sorted({r['market_place'] for r in pairs if r.get('market_place')})
            else:
                platforms=filters.get('marketplace',[])
                options=sorted({r['store'] for r in pairs if r.get('store') and (not platforms or r.get('market_place') in platforms)})
            selection_key=draft+':'+mode+':'+key
            remembered=st.session_state.get(selection_key,parsed.get(key,[]))
            unavailable=[v for v in remembered if loaded and v not in options]
            options=list(dict.fromkeys(options+remembered))
            if unavailable: st.warning(label+'所选值不在当前可选范围中，已保留筛选，请核对：'+', '.join(unavailable))
            value=columns[idx%3].multiselect(label,options,default=remembered,placeholder='All' if loaded or remembered else '先加载选项',help='留空表示全部。',key=selection_key)
            if value: filters[key]=value
            continue
        value=[x.strip() for x in columns[idx%3].text_input(label,', '.join(parsed.get(key,[])),key=draft+key).split(',') if x.strip()]
        if value:filters[key]=value
    with st.expander('高级筛选'):
        advanced=['follower','category','brand','category_exclude','ir_exclude','attribute_use_for',
                  'attribute_screen_size','attribute_touch','attribute_processor_series']
        advanced_cols=st.columns(3)
        for index,key in enumerate(advanced):
            value=advanced_cols[index%3].text_input(
                FIELD_LABELS[key],', '.join(parsed.get(key,[])),key=draft+key)
            if values := [item.strip() for item in value.split(',') if item.strip()]:
                filters[key]=values
        for index,key in enumerate(['has_product_cost','has_sale_price']):
            default=parsed.get(key,[])
            selected=advanced_cols[index].multiselect(FIELD_LABELS[key],[True,False],
                default=[value for value in default if isinstance(value,bool)],format_func=str,key=draft+key)
            if selected:filters[key]=selected
    return filters


def queries(mode):
    title, scope = st.columns([3,1],vertical_alignment='center')
    title.header('业务问题定位')
    with scope:
        show_query_scope(mode)
    cached=st.session_state.get('result')
    has_result=bool(cached and cached[0]==mode)
    conditions=st.expander('修改查询条件') if has_result else st.container(border=True,key='query-setup')
    with conditions:
        if not has_result:
            st.write('输入业务问题生成查询草稿，或直接选日期和筛选条件。')
        question, parsed = _prepare_query(mode)
        result_scope, desired_signature = _query_form(mode,question,parsed)
    cached=st.session_state.get('result')
    if cached and cached[0]==mode:
        _show_query_result(mode,cached[1],result_scope,desired_signature)


def _prepare_query(mode):
    if 'question' not in st.session_state:
        st.session_state['question']=st.session_state.get('query_question_buffer','')
    text=st.text_area('业务问题',placeholder='查昨天 SKU DEMO-COST 的产品成本缺失数据' if mode=='demo' else '查昨天有广告支出但没有销售的产品',key='question',max_chars=4000)
    st.session_state['query_question_buffer']=text
    question = text.strip()
    draft_key = ('parsed_query_text', question, mode)
    if st.button('解析为查询草稿') and question:
        try:
            with st.spinner('正在解析业务问题…'):
                parsed=parse_business_description(question)
            st.session_state['parsed_query']=(draft_key,parsed)
            remember_ai_outcome(parsed.get('ai_status'), parsed.get('ai_error_code'))
        except Exception as exc:_err(exc)
    cached_draft=st.session_state.get('parsed_query')
    parsed=cached_draft[1] if isinstance(cached_draft,tuple) and cached_draft[0]==draft_key else {}
    if question and not parsed:
        st.info('先解析业务问题，再核对查询条件。手动查询时请清空问题。')
    return question,parsed


def _query_form(mode, question, parsed):
    import hashlib
    form_id=mode+hashlib.sha256(question.encode()).hexdigest()[:12]+hashlib.sha256(
        json.dumps(parsed,sort_keys=True,default=str).encode()).hexdigest()[:12]
    if parsed:
        for warning in parsed.get('warnings',[]):
            st.warning(warning)
        if parsed.get('ai_status') in {'failed','not_configured'}:
            st.caption('以下为本地规则解析草稿；parsed=true 仅表示识别到了日期范围，不表示 AI 调用成功或所有条件都已识别。')
        field_gaps = parsed.get('missing_required_fields') or parsed.get('unresolved_terms')
        with st.expander('查看解析结果与未识别条件',expanded=bool(field_gaps)):
            st.json(parsed)
    def parsed_date(name,fallback):
        try:return date.fromisoformat(parsed.get(name,''))
        except (ValueError,TypeError):return fallback
    c1,c2=st.columns(2)
    explicit_dates=bool(parsed and (not parsed.get('start_date') or not parsed.get('end_date')))
    start=c1.date_input('开始日期',value=parsed_date('start_date',None if explicit_dates else _now()-timedelta(days=1 if mode=='live_test' else 7)),key='query_start_'+form_id)
    end=c2.date_input('结束日期（不包含）',value=parsed_date('end_date',None if explicit_dates else _now()),key='query_end_'+form_id)
    dates_ready=start is not None and end is not None and start<end
    if not dates_ready:
        st.warning('请选择有效的起止日期，结束日期必须晚于开始日期。')
    elif (end-start).days>366:
        st.warning('单次查询最多一年，请缩短日期范围。')
        dates_ready=False
    filters=business_filters(mode,start,end,parsed,namespace='query_'+form_id)
    dims=st.multiselect('汇总维度',['main_ir','ir','sku','marketplace','store','day','week','month'],default=parsed.get('aggregation_dimensions') or ['marketplace','store','sku'],format_func=FIELD_LABELS.get,key='query_dims_'+form_id)
    if not dims: st.warning('汇总维度不能为空，请至少选择一个汇总维度。')
    rules=st.multiselect('检查规则（留空只查询）',list(RULE_LABELS),default=parsed.get('anomaly_rules',[]),format_func=RULE_LABELS_EN.get,key='query_rules_'+form_id)
    unresolved=parsed.get('unresolved_terms',[]) or parsed.get('unsupported_filters',{})
    scope_key=hashlib.sha256(json.dumps([str(start),str(end),dims,rules,filters],
        sort_keys=True,default=str).encode()).hexdigest()[:12]
    confirm = bool(parsed and (unresolved or parsed.get('missing_required_fields')
        or parsed.get('ai_status') in {'failed','not_configured'} or not rules
        or not filters.get('marketplace') and not filters.get('store')))
    accepted=st.checkbox('我已核对查询日期、业务范围和检查规则',key='query_confirm_'+form_id+scope_key) if confirm else True
    accepted=accepted and (not question or bool(parsed))
    if st.button('执行查询与检查',type='primary',disabled=not accepted or not dims or not dates_ready):
        try:
            request=AnomalyQueryRequest(start_date=start,end_date=end,aggregation_dimensions=dims,anomaly_rules=rules,**filters)
            with st.spinner('读取数据并核对规则…'):
                progress=st.progress(0,text='准备读取数据…')
                result=query(request,mode,progress=lambda done,total:progress.progress(done/total,text=f'已读取 {done}/{total} 天'))
                progress.empty()
            st.session_state['result']=(mode,result)
            st.session_state['query_result_scope']=(form_id,scope_key)
            st.session_state['query_scan_failed']=False
            st.rerun()
        except Exception as exc:
            st.session_state['query_scan_failed']=True
            _err(exc)
    try:
        desired=AnomalyQueryRequest(start_date=start,end_date=end,aggregation_dimensions=dims,anomaly_rules=rules,**filters)
        desired_signature=json.dumps(desired.model_dump(mode='json'),sort_keys=True) if accepted else 'unconfirmed'
    except ValueError:
        desired_signature='invalid'
    return (form_id,scope_key),desired_signature


def _show_query_result(mode, result, result_scope, desired_signature):
    import hashlib
    from bi_check_agent.profit_analysis import scan_snapshot

    is_prior = st.session_state.get('query_scan_failed') or st.session_state.get('query_result_scope') != result_scope
    if is_prior:
        st.warning('查询条件已变化或重查未完成。请重新执行查询后再继续提问。')
    st.markdown('**上次成功的查询结果**' if is_prior else '**查询结果**')
    query_id=hashlib.sha256(json.dumps(result['evidence'],sort_keys=True,default=str).encode()).hexdigest()
    summary=summarize_findings(result['anomalies'],result['evidence']['query']['aggregation_dimensions'])
    record={'id':query_id,'evidence':result['evidence'],'summary':records(summary)}
    previous_snapshot=st.session_state.get('query_scan_snapshot',{})
    if previous_snapshot.get('id')!=query_id:
        saved_request=AnomalyQueryRequest.model_validate(result['evidence']['query'])
        st.session_state['query_scan_snapshot']=scan_snapshot(record,saved_request,result)
        st.session_state['query_scan_signature']=json.dumps(saved_request.model_dump(mode='json'),sort_keys=True)
        st.session_state['query_scan_chat']=[]
    with st.container(key='analysis-workspace'):
        results, follow_up = st.columns([5,3],gap='medium')
        with results:
            _query_result_tables(result,summary)
        with follow_up, st.container(border=True,key='analysis-follow-up'):
            if result['evidence']['row_count']:
                scan_questions(record,mode,'unconfirmed' if is_prior else desired_signature,namespace='query_scan',
                    title='追问本次查询',side_panel=True)
            else:
                st.markdown('**追问本次查询**')
                st.caption('查到源记录后即可追问。')


def _query_result_tables(result, summary):
    st.caption(f"实际范围 {result['evidence']['start']} — {result['evidence']['end']} · {result['evidence']['row_count']} 条来源记录 · {result['evidence']['currency']}")
    st.dataframe(result['aggregate'].rename(columns=FIELD_LABELS),width='stretch',hide_index=True)
    _csv('下载聚合结果',result['aggregate'],'profit-summary.csv')
    if result['evidence'].get('unknown_rule_inputs'):
        st.warning('部分规则所需字段缺失，本次不能确认这些规则通过。请查看查询凭据中的 unknown_rule_inputs。')
    if reason := result['evidence'].get('ad_scope_limit'):
        st.info(reason+' 广告费及含广告利润显示为空。')
    if skipped := result['evidence'].get('not_applicable_rules'):
        st.caption('本次不适用的规则 · '+'、'.join(RULE_LABELS_EN[r] for r in skipped))
    if not result['evidence']['row_count']: st.info('此范围没有查到符合筛选条件的记录。')
    elif not result['evidence']['query']['anomaly_rules']: st.info('本次只查询数据。')
    elif set(result['evidence']['query']['anomaly_rules'])==set(result['evidence'].get('not_applicable_rules',[])):
        st.info('本次所选规则均不适用。')
    elif result['anomalies'].empty: st.info('本次没有命中已执行的规则。')
    else:
        st.markdown('**规则候选汇总**')
        st.dataframe(finding_display(summary),width='stretch',hide_index=True)
        _csv('下载异常汇总',summary,'profit-findings-summary.csv')
    with st.expander('核查与查询凭据'):
        diagnostic_results(result['evidence'],'query')
        with st.expander('查询凭据'):
            st.json(result['evidence'])



def history(store,mode):
    st.subheader('异常证据与历史')
    st.info('这里仅展示计划巡查的异常与恢复历史。手动巡查结果和对话在巡查概览，业务查询结果和对话在业务问题定位；当前对话随浏览器会话保留。')
    items=[i for i in store.incidents() if i.get('mode')==mode]
    if not items:
        st.info('当前模式暂无异常记录。请先运行巡查。');return
    ids=[i['id'] for i in items];by={i['id']:i for i in items}
    desired=st.query_params.get('incident')
    if desired and desired not in by:
        st.warning('此旧版异常链接不属于当前数据模式。')
        return
    selected=st.selectbox('选择异常',ids,index=ids.index(desired) if desired else 0,
        format_func=lambda x:f"{RULE_LABELS_EN.get(by[x]['rule'],by[x]['rule'])} · {by[x]['object']} · {by[x]['window_start']}")
    detail=without_order_samples(store.incident(selected))
    st.write('状态：'+('待核查' if detail['status']=='open' else '已恢复'))
    st.json(detail.get('evidence',{}))
    st.markdown('**检查历史**');st.json(detail.get('history',[]))
    st.download_button('下载异常凭据',json.dumps(detail,ensure_ascii=False,indent=2,default=str),'incident.json','application/json')


def plans(store,mode,*,read_only=False):
    st.header('巡查计划')
    if read_only:
        st.info('当前模式可查看正式计划。请切换到正式巡查数据模式管理已配置的计划。')
    plans=[p for p in store.plans() if p.get('mode')==mode]
    plan_names = {plan['id']:plan['name'] for plan in plans}
    choice=st.selectbox('编辑计划',['新建计划',*plan_names],format_func=lambda key:plan_names.get(key,key))
    current=next((p for p in plans if p['id']==choice),{})
    name=st.text_input('计划名称',current.get('name','Product Profit 每日巡查'),key=choice+'name',disabled=read_only)
    c1,c2,c3=st.columns(3)
    hour=c1.number_input('执行小时',0,23,current.get('hour',9),key=choice+'h',disabled=read_only)
    minute=c2.number_input('执行分钟',0,59,current.get('minute',0),key=choice+'m',disabled=read_only)
    days=c3.number_input('回看完整业务日',1,30,current.get('lookback_days',1),key=choice+'d',disabled=read_only)
    rules=st.multiselect('启用规则',list(RULE_LABELS),default=current.get('rules',['missing_product_cost','shipping_cost_ratio_high','ad_spend_without_sales']),format_func=RULE_LABELS_EN.get,key=choice+'rules',disabled=read_only)
    enabled=st.checkbox('启用后台巡查',value=current.get('enabled',False),key=choice+'enabled',disabled=read_only)
    with st.expander('高级设置'):
        filters=st.text_area('Scope JSON',json.dumps(current.get('filters',{}),ensure_ascii=False,indent=2),
            key=choice+'filters',help='空对象表示全部范围。',disabled=read_only)
        worsening_text=st.text_area('Escalation Thresholds JSON',json.dumps(current.get('worsening_deltas',{}),ensure_ascii=False),
            key=choice+'worsening',help='例如 shipping_cost_ratio_high 为 0.1，表示运费占比增加 10 个百分点才升级。',disabled=read_only)
        shadow=st.checkbox('仅保存结果',value=current.get('shadow',True),disabled=mode=='demo' or read_only,
            key=choice+'shadow',help='影子模式，暂停发送飞书。')
        confirmed=st.checkbox('已用真实异常与正常样本核对规则',value=current.get('rules_confirmed',False),
            disabled=mode=='demo' or read_only,key=choice+'confirm')
    if st.button('保存计划',type='primary',disabled=read_only):
        try:
            f=json.loads(filters)
            if not isinstance(f,dict):raise ValueError('业务范围必须为 JSON 对象')
            allowed=set(AnomalyQueryRequest.model_fields)-{'data_domain','start_date','end_date','anomaly_rules','output_level','unsupported_filters'}
            if set(f)-allowed:raise ValueError('业务范围中包含不支持的字段')
            AnomalyQueryRequest(start_date=_now()-timedelta(days=1),end_date=_now(),**f)
            if not rules:raise ValueError('请至少启用一条规则')
            worsening=json.loads(worsening_text)
            import math
            if not isinstance(worsening,dict) or set(worsening)-set(rules) or any(not isinstance(v,(int,float)) or not math.isfinite(v) or v<=0 for v in worsening.values()):
                raise ValueError('恶化增量需对应已选规则，且为有限正数。')
            payload={**current,'name':name,'mode':mode,'enabled':enabled,'shadow':True if mode=='demo' else shadow,
                     'hour':hour,'minute':minute,'lookback_days':days,'worsening_deltas':worsening,'rules':rules,'filters':f,'rules_confirmed':confirmed}
            if not current:payload.pop('id',None)
            store.save_plan(payload);st.success('计划已保存；后台进程运行时会按计划执行。')
        except Exception as exc:_err(exc)
    if current:
        st.caption('此操作更新计划异常状态；如需检查后继续问 AI，请到巡查概览选择该计划进行手动巡查。')
        if st.button('执行计划检查（写入异常历史）',disabled=read_only):
            result=store.run(current,str(_now()-timedelta(days=1)),str(_now()),evaluate_plan)
            if result['status']=='succeeded':st.success('检查完成，请到异常历史查看证据。')
            elif result['status']=='partial_assessment':st.warning('部分证据未取得，已保留相关异常及已核实的发现。')
            else:st.error(result.get('error') or '检查未完成')
    with st.expander('通知记录'):
        items=[x for x in store.outbox() if x.get('mode')==mode or x.get('plan',{}).get('mode')==mode]
        st.json(items[:20])


WORKSPACES = {
    'daily': '巡查概览',
    'query': '业务问题定位',
    'profit': '利润变化分析',
    'history': '异常历史',
    'settings': '巡查计划',
}


def _open_workspace(workspace):
    st.session_state['workspace'] = WORKSPACES[workspace]
    _sync_workspace()


def _sync_workspace():
    clear_batch_selection()
    page = st.session_state['workspace']
    st.query_params['page'] = next(key for key, label in WORKSPACES.items() if label == page)
    for key in ('case', 'incident'):
        if key in st.query_params:
            del st.query_params[key]


def _sync_mode():
    clear_batch_selection()
    st.query_params['mode'] = st.session_state['workspace_mode']
    if 'case' in st.query_params:
        del st.query_params['case']
    if 'incident' in st.query_params:
        del st.query_params['incident']


def main():
    load_dotenv()
    from bi_check_agent.versioning import rule_source_version
    policy=rule_source_version()
    if st.session_state.get('data_policy')!=policy:
        # Old results and their source frames were read under a different scope.
        for key in ['result','manual_scan_result','manual_scan_snapshot','manual_scan_chat','profit_snapshot','profit_chat','query_scan_snapshot','query_scan_chat']:
            st.session_state.pop(key,None)
        for key in list(st.session_state):
            if key.endswith('business_options'): st.session_state.pop(key,None)
        st.session_state.pop('parsed_query',None)
        st.session_state['data_policy']=policy
    st.set_page_config(page_title='Product Profit · 数据巡检',page_icon='🔎',layout='wide',initial_sidebar_state='collapsed')
    st.markdown("""<style>
    .stApp {background:var(--secondary-background-color)}
    .block-container {padding-top:3.5rem;max-width:1320px}
    .st-key-workspace [role="tablist"] {gap:.7rem;overflow-x:auto}
    .st-key-workspace [role="tab"] {min-height:2.65rem;flex-shrink:0;padding:0 .5rem}
    .st-key-workspace [role="tab"][aria-selected="true"] {font-weight:650}
    .st-key-workspace [data-testid="stTabPanel"] {padding-top:.7rem}
    [data-testid="stSidebar"], [data-testid="stSidebarCollapsedControl"] {display:none}
    .st-key-patrol-summary, .st-key-patrol-evidence {background:var(--background-color)}
    .st-key-patrol-summary {border-top:3px solid #527b85}
    .st-key-patrol-summary h3, .st-key-patrol-evidence h3 {font-size:1rem;padding-top:0}
    .st-key-patrol-summary strong {font-size:1.15rem}
    .st-key-patrol-summary .patrol-jump {display:inline-flex;align-items:center;padding:0.45rem 0.7rem;
        border:1px solid color-mix(in srgb,var(--text-color) 20%,transparent);border-radius:0.5rem;
        color:var(--text-color);font-weight:600;text-decoration:none}
    .st-key-patrol-summary .patrol-jump:hover {border-color:var(--primary-color)}
    .st-key-patrol-evidence {border-left:3px solid #527b85;min-height:8rem}
    .st-key-patrol-evidence [data-testid="stText"] * {overflow-wrap:anywhere;white-space:pre-wrap}
    .st-key-analysis-follow-up {background:var(--background-color);border-top:3px solid #527b85}
    .st-key-query-setup, .st-key-profit-setup {background:var(--background-color)}
    #patrol-issues {scroll-margin-top:4rem}
    </style>""",unsafe_allow_html=True)
    modes = {'demo':'演示数据','live_test':'真实数据测试（只读）','live':'正式巡查数据（只读）'}
    url_mode = st.query_params.get('mode','demo')
    url_page = st.query_params.get('page','daily')
    if st.query_params.get('case') and url_page!='history':
        url_page = 'daily'
    elif st.query_params.get('incident'):
        url_page = 'history'
    masthead, mode_control = st.columns([3,1],vertical_alignment='center')
    masthead.markdown('### Product Profit')
    with mode_control.popover(modes.get(url_mode,modes['demo']),icon=':material/storage:',width='stretch'):
        mode = st.selectbox('数据模式',list(modes),index=list(modes).index(url_mode) if url_mode in modes else 0,
            format_func=modes.__getitem__,key='workspace_mode',on_change=_sync_mode)
    ai_notice=st.empty()
    sections = list(WORKSPACES.values())
    if 'workspace' not in st.session_state:
        st.session_state['workspace'] = WORKSPACES.get(url_page,WORKSPACES['daily'])
    tabs = st.tabs(sections,default=WORKSPACES.get(url_page,WORKSPACES['daily']),key='workspace',on_change=_sync_workspace)
    active_tab = next((tab for tab in tabs if tab.open),tabs[0])
    with active_tab:
        _render_workspace(sections[tabs.index(active_tab)],mode)
    render_ai_notice(ai_notice)


def _render_workspace(page,mode):
    store=MonitorStore(os.getenv('PROFIT_STATE_DB','.runtime/monitor.sqlite3'))
    monitor_mode='live' if mode=='live_test' else mode
    if mode!='demo' and os.getenv('PROFIT_PATROL_SHARED')=='yes':
        from bi_check_agent.patrol_ui import shared_account
        if not st.user.is_logged_in:
            st.info('请登录后查看真实巡检数据。')
            if st.button('登录'):
                st.login()
            return
        if not shared_account('read'):
            st.warning('当前账号没有真实巡检数据访问权限。')
            return
    if page=='巡查概览':
        from bi_check_agent.patrol_ui import render
        if mode=='demo' and st.query_params.get('page')!='daily':
            overview(store,monitor_mode)
        showing_case = render(mode, navigate=_open_workspace)
        if not showing_case:
            with st.expander('按筛选条件临时检查'):
                manual_scan(store,mode)
    elif page=='业务问题定位':
        queries(mode)
    elif page=='利润变化分析':
        from bi_check_agent.profit_ui import render
        render(mode,business_filters,_csv,_err,show_query_scope)
    elif page=='异常历史':
        from bi_check_agent.patrol_ui import render
        showing_case = render(mode,history_only=True,navigate=_open_workspace)
        if not showing_case:
            with st.expander('自定义计划异常',expanded=bool(st.query_params.get('incident'))):
                history(store,monitor_mode)
    else:
        from bi_check_agent.patrol_ui import operator
        plans(store,monitor_mode,read_only=mode=='live_test' or operator(mode) is None)
        with st.expander('查看自定义计划的运行记录'):
            overview(store,monitor_mode)


def show_query_scope(mode):
    with st.popover('查询口径',icon=':material/info:'):
        if mode=='live_test':
            st.write('真实数据只读查询。刷新完整性、源币种和源日期时区待核对。')
        elif mode=='live':
            st.write('正式口径查询按已验证的刷新范围读取。')
        st.write('Sales 已扣除 Promotion。Unit Cost = Base Product Cost + Hardware Cost − Removed Hardware。')
        st.write('固定排除 SHIPPING FEE、SHIPMENT DISCOUNT、GIFT WRAPPER FEE、PROMOTION DISCOUNT 和 Main IR 空值。')
