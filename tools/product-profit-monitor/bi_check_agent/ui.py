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
from bi_check_agent.service import RULE_LABELS, query, decompose, evaluate_plan, records


def _now():
    return datetime.now(ZoneInfo('America/New_York')).date()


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
    st.caption('网页、计划与 Codex 使用同一套判定。以下按平台、店铺、SKU、日汇总；同一对象命中多条规则不重复计入各状态的对象数，不同状态间也可能重叠。')
    if report.get('source_error'):st.warning(report['source_error'])
    items=report['assessments']
    if not items:
        st.info('本次没有规则候选；不代表数据已通过完整性验证。')
        return
    frame=pd.DataFrame([{'平台':i['market_place'],'店铺':i['store'],'SKU':i['sku'],'日期':i['day'],
        '规则':RULE_LABELS[i['rule']],'判定':i['assessment_label'],'命中数':i['count'],
        '已验证事实与定位':i['conclusion'],'原因状态':'待验证' if i['cause_status']=='pending' else '尚未确认',
        '尚缺证据':'；'.join(i['missing_evidence'])} for i in items])
    st.dataframe(frame,width='stretch',hide_index=True)
    with st.expander('核查证据与 BA 核实记录'):
        st.json(report)
        identity=__import__('hashlib').sha256(json.dumps(evidence,sort_keys=True,default=str).encode()).hexdigest()
        choices={i['evidence_id']:i for i in items}
        selected=st.selectbox('选择核实分组',list(choices),format_func=lambda key:str(choices[key]['sku'] or '未提供SKU')+' · '+RULE_LABELS[choices[key]['rule']],key=namespace+'_review_item')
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


def manual_scan(store, mode):
    saved=[p for p in store.plans() if p.get('mode')==('live' if mode=='live_test' else mode)]
    choices={p['id']:p for p in saved}
    selected=st.selectbox('手动巡查计划',['临时检查']+list(choices),format_func=lambda x:choices[x]['name'] if x in choices else x)
    plan=choices.get(selected)
    rules=st.multiselect('手动巡查规则',list(RULE_LABELS),default=(plan or {}).get('rules',['missing_product_cost','shipping_cost_ratio_high']),format_func=RULE_LABELS.get)
    dims=st.multiselect('手动巡查汇总维度',['marketplace','store','sku','main_ir','ir','day','week','month'],default=(plan or {}).get('filters',{}).get('aggregation_dimensions') or ['marketplace','store','sku'])
    left,right=st.columns(2)
    start=left.date_input('巡查开始日期',_now()-timedelta(days=(plan or {}).get('lookback_days',1)))
    end=right.date_input('巡查结束日期（不包含）',_now())
    st.caption('复用所选计划的业务筛选；临时检查覆盖全部店铺。手动触发不启用后台计划或发送通知。')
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
            st.caption('规则候选汇总：是否需要处理，请结合下方适用条件与原因核查。')
            st.dataframe(frame,width='stretch',hide_index=True)
        diagnostic_results(record['evidence'],'manual')
        st.download_button('下载手动巡查记录',json.dumps(record,ensure_ascii=False,indent=2,default=str),'manual-scan.json','application/json')
        scan_questions(record,mode,signature)


def scan_questions(record,mode,signature,namespace='manual_scan',title='就本次巡查继续提问'):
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
        st.info('这份旧巡查记录没有保留源数据，请点击“立即巡查”重新运行后再提问。')
    elif stale:
        st.warning('巡查条件已变化或重新巡查未完成。下方保留旧结果，请重新巡查后继续提问。')
    else:
        st.caption(f"基于 {record['evidence']['start']} 至 {record['evidence']['end']}（结束日不含）的 {len(snapshot['_source_frames']['current'])} 条筛选后源记录分析；无需进行利润对比，也不要求成本字段完整。")
    chat=st.session_state.setdefault(namespace+'_chat',[])
    if chat and st.button('清空本次对话',key=namespace+'_clear'):
        st.session_state[namespace+'_chat']=[]
        chat=[]
    for item in chat:
        with st.chat_message(item['role']):
            st.markdown(item['content'])
            if item.get('evidence'):
                with st.expander('查看巡查问答依据'):st.json(public_evidence(item['evidence']))
    with st.container(border=True):
        question=st.chat_input('例如：成本缺失集中在哪些 SKU？有多少条记录同时命中多个规则？',key=namespace+'_question',disabled=not ready or stale)
    if question:
        with st.chat_message('user'):st.markdown(question)
        try:
            with st.chat_message('assistant'):
                with st.spinner('分析本次巡查的源数据…'):
                    reply=profit_analysis.answer(snapshot,question,chat)
                remember_ai_outcome('succeeded')
                st.markdown(reply['content'])
                with st.expander('查看巡查问答依据'):st.json(public_evidence(reply['evidence']))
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
                st.markdown(f"**{RULE_LABELS.get(i['rule'],i['rule'])}** · {'待核查' if i['status']=='open' else '已恢复'}")
                st.write(i['object'])
                st.caption(f"数据窗口 {i['window_start']} — {i['window_end']} · 实测值 {i['value']:.4g}")
                st.link_button('查看证据与历史',f"?incident={i['id']}&mode={mode}")


def business_filters(mode,start,end,parsed,namespace="query",windows=None):
    # Use form keys tied to parser output so a new draft fills all filter fields.
    import hashlib
    draft=namespace if namespace.startswith('profit') else namespace+hashlib.sha256(json.dumps(parsed,sort_keys=True,default=str).encode()).hexdigest()[:8]
    c1,c2,c3=st.columns(3)
    filters={}
    fields=[('sku','SKU'),('ir','IR'),('main_ir','Main IR'),('marketplace','平台'),('store','店铺'),('order_id','订单号')]
    windows=windows or [(start,end)]
    window_key=str(windows)
    loaded=st.session_state.get(namespace+'business_options',{})
    if loaded.get('window')!=window_key: loaded={}
    if mode!='demo':
        if st.button('加载当前日期范围内的平台和店铺选项'):
            try:
                with st.spinner('读取平台和店铺名称…'):
                    loaded={'window':window_key,'pairs':[row for lo,hi in windows for row in available_business_options(lo,hi)]}
                    st.session_state[namespace+'business_options']=loaded
                if not loaded['pairs']: st.info('当前日期范围未找到平台和店铺选项。')
            except Exception as exc: _err(exc)
        st.caption('平台、店铺均可多选；留空不限制。修改日期后请重新加载选项；已选条件会保留，不会自动扩大查询范围。')
    for idx,(key,label) in enumerate(fields):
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
            value=[c1,c2,c3][idx%3].multiselect(label+'（留空为全部）',options,default=remembered,key=selection_key)
            if value: filters[key]=value
            continue
        value=[x.strip() for x in [c1,c2,c3][idx%3].text_input(label,', '.join(parsed.get(key,[])),key=draft+key).split(',') if x.strip()]
        if value:filters[key]=value
    with st.expander('更多已支持的业务筛选'):
        for key,label in [('follower','负责人'),('category','品类'),('brand','品牌'),('category_exclude','排除品类'),('ir_exclude','排除 IR'),('attribute_use_for','用途'),('attribute_screen_size','屏幕尺寸'),('attribute_touch','触屏'),('attribute_processor_series','处理器系列')]:
            vals=[x.strip() for x in st.text_input(label,', '.join(parsed.get(key,[])),key=draft+key).split(',') if x.strip()]
            if vals:filters[key]=vals
    with st.expander('销售价格与成本标记'):
        for key,label in [('has_product_cost','有产品成本标记'),('has_sale_price','有销售价格标记')]:
            default=parsed.get(key,[])
            # Parser values are validated booleans, never infer absence as false.
            selected=st.multiselect(label,[True,False],default=[v for v in default if isinstance(v,bool)],
                format_func=lambda x:'是' if x else '否',key=draft+key)
            if selected:filters[key]=selected
    return filters


def queries(mode):
    st.subheader('业务问题定位')
    st.write('描述问题，核对范围，再用同一套规则查看证据。')
    if 'question' not in st.session_state:
        st.session_state['question']=st.session_state.get('query_question_buffer','')
    text=st.text_area('业务问题',placeholder='查昨天 SKU DEMO-COST 的产品成本缺失数据' if mode=='demo' else '查昨天有广告支出但没有销售的产品',key='question')
    st.session_state['query_question_buffer']=text
    question = text.strip()
    draft_key = ('parsed_query_text', question, mode)
    if st.button('解析为查询草稿') and question:
        try:
            parsed=parse_business_description(question)
            st.session_state['parsed_query']=(draft_key,parsed)
            remember_ai_outcome(parsed.get('ai_status'), parsed.get('ai_error_code'))
        except Exception as exc:_err(exc)
    cached_draft=st.session_state.get('parsed_query')
    parsed=cached_draft[1] if isinstance(cached_draft,tuple) and cached_draft[0]==draft_key else {}
    if question and not parsed:
        st.info('业务问题已更新，请先解析为查询草稿。也可清空问题后手动设置查询条件。')
    import hashlib
    form_id=mode+hashlib.sha256(question.encode()).hexdigest()[:12]+hashlib.sha256(
        json.dumps(parsed,sort_keys=True,default=str).encode()).hexdigest()[:12]
    if parsed:
        if parsed.get('ai_status') in {'failed','not_configured'}:
            for warning in parsed.get('warnings',[]):
                st.warning(warning)
            st.caption('以下为本地规则解析草稿；parsed=true 仅表示识别到了日期范围，不表示 AI 调用成功或所有条件都已识别。')
        st.caption('解析结果仅作为草稿；以下实际执行范围需要你核对。')
        with st.expander('查看解析结果与未识别条件',expanded=bool(parsed.get('missing_required_fields') or parsed.get('unresolved_terms'))): st.json(parsed)
    def parsed_date(name,fallback):
        try:return date.fromisoformat(parsed.get(name,''))
        except (ValueError,TypeError):return fallback
    c1,c2=st.columns(2)
    start=c1.date_input('开始日期',value=parsed_date('start_date',_now()-timedelta(days=1 if mode=='live_test' else 7)),key='query_start_'+form_id)
    end=c2.date_input('结束日期（不包含）',value=parsed_date('end_date',_now()),key='query_end_'+form_id)
    filters=business_filters(mode,start,end,parsed,namespace='query_'+form_id)
    dims=st.multiselect('汇总维度',['main_ir','ir','sku','marketplace','store','day','week','month'],default=parsed.get('aggregation_dimensions') or ['marketplace','store','sku'],key='query_dims_'+form_id)
    if not dims: st.warning('汇总维度不能为空，请至少选择一个汇总维度。')
    rules=st.multiselect('检查规则（留空只查询）',list(RULE_LABELS),default=parsed.get('anomaly_rules',[]),format_func=RULE_LABELS.get,key='query_rules_'+form_id)
    unresolved=parsed.get('unresolved_terms',[]) or parsed.get('unsupported_filters',{})
    if parsed:
        st.caption(f"本次范围 · {start} 至 {end}（结束日期不包含） · {len(rules)} 条规则 · "
                   + ('平台已筛选' if filters.get('marketplace') else '全部平台') + ' / '
                   + ('店铺已筛选' if filters.get('store') else '全部店铺'))
    scope_key=hashlib.sha256(json.dumps([str(start),str(end),dims,rules,filters],
        sort_keys=True,default=str).encode()).hexdigest()[:12]
    confirm = bool(parsed and (unresolved or parsed.get('missing_required_fields')
        or parsed.get('ai_status') in {'failed','not_configured'} or not rules
        or not filters.get('marketplace') and not filters.get('store')))
    accepted=st.checkbox('我已核对查询日期、业务范围和检查规则',key='query_confirm_'+form_id+scope_key) if confirm else True
    accepted=accepted and (not question or bool(parsed))
    if st.button('执行查询与检查',type='primary',disabled=not accepted or not dims):
        try:
            request=AnomalyQueryRequest(start_date=start,end_date=end,aggregation_dimensions=dims,anomaly_rules=rules,**filters)
            with st.spinner('读取数据并核对规则…'):
                progress=st.progress(0,text='准备读取数据…')
                result=query(request,mode,progress=lambda done,total:progress.progress(done/total,text=f'已读取 {done}/{total} 天'))
                progress.empty()
            st.session_state['result']=(mode,result)
            st.session_state['query_result_scope']=(form_id,scope_key)
            st.session_state['query_scan_failed']=False
        except Exception as exc:
            st.session_state['query_scan_failed']=True
            _err(exc)
    cached=st.session_state.get('result')
    if cached and cached[0]==mode:
        result=cached[1]
        st.divider()
        is_prior = st.session_state.get('query_scan_failed') or st.session_state.get('query_result_scope') != (form_id,scope_key)
        st.markdown('**上次成功的查询结果**' if is_prior else '**查询结果**')
        st.caption(f"实际范围 {result['evidence']['start']} — {result['evidence']['end']} · {result['evidence']['row_count']} 条来源记录 · {result['evidence']['currency']}")
        st.dataframe(result['aggregate'],width='stretch',hide_index=True)
        _csv('下载聚合结果',result['aggregate'],'profit-summary.csv')
        if result['evidence'].get('unknown_rule_inputs'):
            st.warning('部分规则所需字段缺失，本次不能确认这些规则通过。请查看查询凭据中的 unknown_rule_inputs。')
        if reason := result['evidence'].get('ad_scope_limit'):
            st.info(reason+' 广告费及含广告利润显示为空。')
        if skipped := result['evidence'].get('not_applicable_rules'):
            st.caption('本次不适用的规则 · '+'、'.join(RULE_LABELS[r] for r in skipped))
        if not result['evidence']['row_count']: st.info('此范围没有查到符合筛选条件的记录。')
        elif not result['evidence']['query']['anomaly_rules']: st.info('本次只查询数据。')
        elif set(result['evidence']['query']['anomaly_rules'])==set(result['evidence'].get('not_applicable_rules',[])):
            st.info('本次所选规则均不适用。')
        elif result['anomalies'].empty: st.info('本次没有命中已执行的规则。')
        else:
            st.markdown('**规则候选汇总**')
            summary=summarize_findings(result['anomalies'],result['evidence']['query']['aggregation_dimensions'])
            st.dataframe(summary,width='stretch',hide_index=True)
            _csv('下载异常汇总',summary,'profit-findings-summary.csv')
        st.info(result['evidence']['localization_limit'])
        diagnostic_results(result['evidence'],'query')
        with st.expander('查询凭据'):
            st.json(result['evidence'])
        # Existing query sessions already retain source rows, so enable chat
        # without forcing an additional database read.
        import hashlib
        from bi_check_agent.profit_analysis import scan_snapshot
        query_id=hashlib.sha256(json.dumps(result['evidence'],sort_keys=True,default=str).encode()).hexdigest()
        summary=summarize_findings(result['anomalies'],result['evidence']['query']['aggregation_dimensions'])
        record={'id':query_id,'evidence':result['evidence'],'summary':records(summary)}
        previous_snapshot=st.session_state.get('query_scan_snapshot',{})
        if previous_snapshot.get('id')!=query_id:
            saved_request=AnomalyQueryRequest.model_validate(result['evidence']['query'])
            st.session_state['query_scan_snapshot']=scan_snapshot(record,saved_request,result)
            st.session_state['query_scan_signature']=json.dumps(saved_request.model_dump(mode='json'),sort_keys=True)
            st.session_state['query_scan_chat']=[]
        try:
            desired=AnomalyQueryRequest(start_date=start,end_date=end,aggregation_dimensions=dims,anomaly_rules=rules,**filters)
            desired_signature=json.dumps(desired.model_dump(mode='json'),sort_keys=True) if accepted and not is_prior else 'unconfirmed'
        except ValueError: desired_signature='invalid'
        scan_questions(record,mode,desired_signature,namespace='query_scan',title='就本次查询与检查继续提问')
    else:
        with st.container(border=True):
            st.markdown('**就本次查询与检查继续提问**')
            st.caption('先执行上面的查询与检查，完成后即可在这里针对筛选后的源数据提问。')
            st.chat_input('查询完成后，在这里输入问题',disabled=True,key='query_pending_question')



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
        format_func=lambda x:f"{RULE_LABELS.get(by[x]['rule'],by[x]['rule'])} · {by[x]['object']} · {by[x]['window_start']}")
    detail=without_order_samples(store.incident(selected))
    st.write('状态：'+('待核查' if detail['status']=='open' else '已恢复'))
    st.json(detail.get('evidence',{}))
    st.markdown('**检查历史**');st.json(detail.get('history',[]))
    st.download_button('下载异常凭据',json.dumps(detail,ensure_ascii=False,indent=2,default=str),'incident.json','application/json')


def plans(store,mode,*,read_only=False):
    st.subheader('巡查计划')
    st.caption('自定义计划独立于每日巡检，只在后台 worker 运行时执行。团队每日巡检及提醒请在巡查概览处理。')
    if read_only:
        st.info('当前模式可查看正式计划。请切换到正式巡查数据模式管理已配置的计划。')
    plans=[p for p in store.plans() if p.get('mode')==mode]
    choice=st.selectbox('编辑计划',['新建计划']+[p['id'] for p in plans])
    current=next((p for p in plans if p['id']==choice),{})
    name=st.text_input('计划名称',current.get('name','Product Profit 每日巡查'),key=choice+'name')
    c1,c2,c3=st.columns(3)
    hour=c1.number_input('执行小时',0,23,current.get('hour',9),key=choice+'h')
    minute=c2.number_input('执行分钟',0,59,current.get('minute',0),key=choice+'m')
    days=c3.number_input('回看完整业务日',1,30,current.get('lookback_days',1),key=choice+'d')
    rules=st.multiselect('启用规则',list(RULE_LABELS),default=current.get('rules',['missing_product_cost','shipping_cost_ratio_high','ad_spend_without_sales']),format_func=RULE_LABELS.get,key=choice+'rules')
    filters=st.text_area('业务范围 JSON',json.dumps(current.get('filters',{}),ensure_ascii=False,indent=2),key=choice+'filters',help='例：{"marketplace":["Amazon"],"store":["Store A"]}；空对象检查全部范围。')
    worsening_text=st.text_area('恶化增量 JSON（空对象表示不启用恶化通知）',json.dumps(current.get('worsening_deltas',{}),ensure_ascii=False),key=choice+'worsening',help='例如 {"shipping_cost_ratio_high":0.1}：运费占比比上次通知增加 10 个百分点才升级。')
    enabled=st.checkbox('启用后台巡查',value=current.get('enabled',False),key=choice+'enabled',disabled=read_only)
    shadow=st.checkbox('影子运行：只保存结果，不发送飞书',value=current.get('shadow',True),disabled=mode=='demo',key=choice+'shadow')
    confirmed=st.checkbox('已用真实异常与正常样本核对这些规则',value=current.get('rules_confirmed',False),disabled=mode=='demo',key=choice+'confirm')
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
    with st.expander('通知队列与配置要求'):
        st.write('飞书只发送给已确认的 Yuxi 接收人。应用凭证通过 .env 配置；演示和影子运行不发送。')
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
    page = st.session_state['workspace']
    st.query_params['page'] = next(key for key, label in WORKSPACES.items() if label == page)
    for key in ('case', 'incident'):
        if key in st.query_params:
            del st.query_params[key]


def _sync_mode():
    st.query_params['mode'] = st.session_state['workspace_mode']
    _open_workspace('daily')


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
        st.session_state['data_policy']=policy
    st.set_page_config(page_title='Product Profit · 数据巡检',page_icon='🔎',layout='wide')
    st.markdown("""<style>
    .stApp {background:var(--secondary-background-color)}
    .block-container {padding-top:1.6rem;max-width:1200px}
    .st-key-patrol-summary [data-testid="stMetric"] {padding:.45rem 0}
    .st-key-patrol-summary [data-testid="stMetricValue"] {font-variant-numeric:tabular-nums}
    .st-key-patrol-summary h2 {padding-top:0}
    </style>""",unsafe_allow_html=True)
    modes = {'demo':'演示数据','live_test':'真实数据测试（只读）','live':'正式巡查数据（只读）'}
    url_mode = st.query_params.get('mode','demo')
    url_page = st.query_params.get('page','daily')
    if st.query_params.get('case') and url_page!='history':
        url_page = 'daily'
    elif st.query_params.get('incident'):
        url_page = 'history'
    with st.sidebar:
        st.markdown('### Product Profit')
        st.caption('利润数据巡检与问题定位')
        sections = list(WORKSPACES.values())
        page = st.radio('工作区',sections,index=sections.index(WORKSPACES.get(url_page,WORKSPACES['daily'])),
            key='workspace',on_change=_sync_workspace)
        st.divider()
        mode = st.selectbox('数据模式',list(modes),index=list(modes).index(url_mode) if url_mode in modes else 0,
            format_func=modes.__getitem__,key='workspace_mode',on_change=_sync_mode)
        with st.expander('数据口径'):
            st.caption('净销售额已扣除促销。单件总成本 = 基础产品成本 + 改装成本 − 拆件成本。')
            st.caption('按固定规则排除部分费用类 Main IR 及空值。')
    if mode=='demo':
        st.caption('演示数据')
    ai_notice=st.empty()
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
                st.caption('自选日期、规则和范围。结果可用于进一步提问。')
                manual_scan(store,mode)
    elif page=='业务问题定位':
        show_query_scope(mode)
        queries(mode)
    elif page=='利润变化分析':
        show_query_scope(mode)
        from bi_check_agent.profit_ui import render
        render(mode,business_filters,_csv,_err)
    elif page=='异常历史':
        from bi_check_agent.patrol_ui import render
        render(mode,history_only=True,navigate=_open_workspace)
        with st.expander('旧版计划异常历史',expanded=bool(st.query_params.get('incident'))):
            history(store,monitor_mode)
    else:
        from bi_check_agent.patrol_ui import operator
        plans(store,monitor_mode,read_only=mode=='live_test' or operator(mode) is None)
        with st.expander('查看自定义计划的运行记录'):
            overview(store,monitor_mode)
    render_ai_notice(ai_notice)


def show_query_scope(mode):
    if mode=='live_test':
        st.caption('真实数据只读查询 · 刷新完整性、源币种和源日期时区待核对。')
    elif mode=='live':
        st.caption('正式口径查询 · 按已验证的刷新范围读取。')
    with st.expander('查看查询口径'):
        st.caption('净销售额已扣除促销。单件总成本 = 基础产品成本 + 改装成本 − 拆件成本。AI 问答基于筛选后的来源记录。')
        st.caption('固定排除 SHIPPING FEE、SHIPMENT DISCOUNT、GIFT WRAPPER FEE、PROMOTION DISCOUNT 和 Main IR 空值。')
