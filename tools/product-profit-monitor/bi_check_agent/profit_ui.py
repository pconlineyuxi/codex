"""Independent comparison workflow with persistent results and scoped chat."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import json

import pandas as pd
import streamlit as st

from bi_check_agent.models import AnomalyQueryRequest
from bi_check_agent.contracts import analysis_status
from bi_check_agent import profit_analysis as analysis
from bi_check_agent.ai_feedback import remember_ai_outcome
from bi_check_agent.service import amount_change_percent
from bi_check_agent.source_analysis import public_evidence
from bi_check_agent.ui_labels import FIELD_LABELS, PROFIT_ITEMS


def render(mode, business_filters, csv, error, show_query_scope):
    st.header('利润变化分析')
    today = datetime.now(ZoneInfo('America/New_York')).date()
    # The independent form may be initialized from the most recent executed query.
    settings = st.session_state.get('profit_settings_'+mode,{})
    seed = settings.get('current',st.session_state.get('profit_seed_'+mode))
    if seed is None:
        last = st.session_state.get('result')
        seed = last[1]['evidence']['query'] if last and last[0]==mode else {}
        st.session_state['profit_seed_'+mode] = seed
    from datetime import date
    c1,c2=st.columns(2)
    start=c1.date_input('本期开始日期',date.fromisoformat(seed['start_date']) if seed.get('start_date') else today-timedelta(days=7),key='profit_start')
    inclusive_end=c2.date_input('本期结束日期（包含当天）',date.fromisoformat(seed['end_date'])-timedelta(days=1) if seed.get('end_date') else today-timedelta(days=1),key='profit_end')
    end=inclusive_end+timedelta(days=1)
    period=st.segmented_control('对比方式',['上一等长周期','自定义对比期'],
        default=settings.get('period','上一等长周期'),required=True,key='profit_period')
    if end<=start:
        st.warning('本期结束日期不能早于开始日期。')
        return
    previous_start,previous_end=analysis.previous_equal_period(start,end)
    if period=='自定义对比期':
        c1,c2=st.columns(2)
        previous_start=c1.date_input('对比期开始日期',date.fromisoformat(settings['previous']['start_date']) if settings.get('previous') else previous_start,key='profit_previous_start')
        previous_end=c2.date_input('对比期结束日期（包含当天）',date.fromisoformat(settings['previous']['end_date'])-timedelta(days=1) if settings.get('previous') else previous_end-timedelta(days=1),key='profit_previous_end')+timedelta(days=1)
    days=(end-start).days
    previous_days=(previous_end-previous_start).days
    st.write(f'**对比期** {previous_start} — {previous_end-timedelta(days=1)} · {previous_days} 天')
    if days != previous_days: st.warning('两个时期天数不同，总额变化同时受周期长度影响；不能直接理解为经营效率变化。')
    if max(start,previous_start)<min(end,previous_end): st.warning('两个时期存在日期重叠，请确认这是你希望比较的范围。')
    filters=business_filters(mode,start,end,seed,namespace='profit_'+mode,windows=[(previous_start,previous_end),(start,end)])
    dims=st.multiselect('分析汇总维度',['marketplace','store','sku','main_ir','ir'],default=[d for d in seed.get('aggregation_dimensions',['marketplace','store','sku']) if d in {'marketplace','store','sku','main_ir','ir'}] or ['marketplace','store','sku'],key='profit_dims',format_func=FIELD_LABELS.get)
    if not dims: st.warning('请至少选择一个分析汇总维度。')
    current=previous=None
    fingerprint=None
    try:
        current=AnomalyQueryRequest(start_date=start,end_date=end,aggregation_dimensions=dims,**filters)
        previous=AnomalyQueryRequest(start_date=previous_start,end_date=previous_end,aggregation_dimensions=dims,**filters)
        fingerprint=analysis.scope_key(current,previous,mode)
        st.session_state['profit_settings_'+mode]={'current':current.model_dump(mode='json'),'previous':previous.model_dump(mode='json'),'period':period}
    except ValueError:
        st.warning('请核对日期范围与汇总维度后再分析。')
    with st.container(horizontal=True):
        run=st.button('开始利润分析',type='primary',disabled=fingerprint is None)
        show_query_scope(mode)
    progress_slot=st.empty()
    result_slot=st.empty()
    if run:
        st.session_state['profit_last_error']=False
        progress=progress_slot.progress(0,text='准备读取对比期数据…')
        try:
            snapshot=analysis.compare(current,previous,mode,progress=lambda value,label:progress.progress(min(value,1.0),text=label))
            st.session_state['profit_snapshot']=snapshot
            st.session_state['profit_chat']=[]
            progress.progress(1.0,text='分析完成，结果与对话已绑定到本次数据。')
        except Exception as exc:
            st.session_state['profit_last_error']=True
            progress.empty()
            error(exc)
    with result_slot.container():
        snapshot=st.session_state.get('profit_snapshot')
        if not snapshot or snapshot['mode']!=mode:
            return
        status=analysis_status(snapshot,mode,scope_matches=fingerprint==snapshot['scope_key'],
            failed=st.session_state.get('profit_last_error',False))
        stale=status=='stale'
        if stale: st.warning('条件已变化或重新分析未完成。下方保留上次成功结果；请重新分析后继续提问。')
        st.divider()
        st.markdown('**分析结果**')
        st.caption(f"结果对应：本期 {snapshot['current_request']['start_date']} 至 {snapshot['current_request']['end_date']}（结束日不含），对比期 {snapshot['previous_request']['start_date']} 至 {snapshot['previous_request']['end_date']}（结束日不含）。金额口径：{snapshot['currency']}")
        report=snapshot['report']
        cols=st.columns(3)
        for col,label,key in zip(cols,['Previous Profit','Current Profit','Profit Δ'],['previous_profit','current_profit','difference']):
            col.metric(label,f'{report[key]:,.2f}')
        biggest=max(report['components'],key=lambda row:abs(row['contribution']))
        st.write(f"**最大影响项** · {PROFIT_ITEMS[biggest['item']]} {biggest['contribution']:+,.2f}")
        frame=pd.DataFrame(report['components']).rename(columns={
            'item':'Metric','previous':'Previous','current':'Current','contribution':'Profit Impact',
        })
        frame['Metric']=frame['Metric'].map(PROFIT_ITEMS)
        frame['Change %']=[amount_change_percent(row['previous'],row['current']) for row in report['components']]
        frame=frame.drop(columns=['change_percent'],errors='ignore')
        frame['Change %']=frame['Change %'].map(lambda value:'—' if pd.isna(value) else f'{value:+.2f}%')
        st.bar_chart(frame.set_index('Metric')['Profit Impact'],color='#0f766e')
        st.dataframe(frame,width='stretch',hide_index=True,column_order=['Metric','Previous','Current','Change %','Profit Impact'])
        with st.expander('指标说明'):
            st.write('Change % =（Current − Previous）÷ Previous。Previous 为 0 时显示 —。')
            st.write('Profit Impact 的正值增加利润。Gross Sales 为扣除 Promotion 前的金额。')
            st.caption(report['conclusion'])
            if snapshot['current_evidence'].get('testing_note'):
                st.caption(snapshot['current_evidence']['testing_note'])
        with st.expander('查看两个时期的汇总数据'):
            for p,label in [('previous','对比期'),('current','本期')]:
                st.markdown('**'+label+'**')
                table=pd.DataFrame(snapshot[p+'_aggregate'])
                st.dataframe(table.rename(columns=FIELD_LABELS),width='stretch',hide_index=True)
                csv('下载'+label+'汇总数据',table,'profit-'+p+'.csv')
        with st.expander('本次计算与范围凭据'):
            st.json({k:snapshot[k] for k in ['id','current_request','previous_request','current_evidence','previous_evidence']})
        st.markdown('**就这份数据继续提问**')
        source_ready=status!='missing'
        if not source_ready:
            st.info('这份旧结果没有保留源数据，请重新分析后再提问。')
        history=st.session_state.setdefault('profit_chat',[])
        if history and st.button('清空本次对话'):
            st.session_state['profit_chat']=[]
            history=[]
        for item in history:
            with st.chat_message(item['role']):
                st.markdown(item['content'])
                if item.get('coverage',{}).get('basis')=='filtered_source_records':
                    st.caption(f"已执行 {item['coverage']['analysis_operations']} 项源数据分析，可展开核对筛选条件、参与计算记录数及返回范围。")
                if item.get('evidence'):
                    with st.expander('查看回答所用数据与证据编号'): st.json(public_evidence(item['evidence']))
        question=st.chat_input('针对本次利润对比，输入你的问题…',disabled=stale or not source_ready,key='profit_question')
        if question:
            with st.chat_message('user'): st.markdown(question)
            try:
                with st.chat_message('assistant'):
                    with st.spinner('分析筛选后的源数据并回答…'):
                        reply=analysis.answer(snapshot,question,history)
                    remember_ai_outcome('succeeded')
                    st.markdown(reply['content'])
                    if reply.get('coverage',{}).get('basis')=='filtered_source_records':
                        st.caption(f"已执行 {reply['coverage']['analysis_operations']} 项源数据分析，可展开核对分析范围和证据。")
                    with st.expander('查看回答所用数据与证据编号'):st.json(public_evidence(reply['evidence']))
                history.extend([{'role':'user','content':question},{'role':'assistant',**reply}])
            except Exception as exc:error(exc)
