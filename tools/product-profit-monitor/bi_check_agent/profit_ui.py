"""Independent comparison workflow with persistent results and scoped chat."""
from datetime import date, datetime, timedelta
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
    title, scope = st.columns([3,1],vertical_alignment='center')
    title.header('利润变化分析')
    with scope:
        show_query_scope(mode)
    snapshot=st.session_state.get('profit_snapshot')
    has_result=bool(snapshot and snapshot['mode']==mode)
    conditions=st.expander('修改对比条件') if has_result else st.container(border=True,key='profit-setup')
    with conditions:
        if not has_result:
            st.write('选本期日期。默认与上一等长周期对比，也可以自选对比期。')
        fingerprint=_comparison_form(mode,business_filters,error)
    snapshot=st.session_state.get('profit_snapshot')
    if not snapshot or snapshot['mode']!=mode:
        return
    status=analysis_status(snapshot,mode,scope_matches=fingerprint==snapshot['scope_key'],
        failed=st.session_state.get('profit_last_error',False))
    if status=='stale':
        st.warning('条件已变化或重新分析未完成。下方保留上次成功结果，请重新分析后继续提问。')
    st.markdown('**分析结果**')
    with st.container(key='analysis-workspace'):
        results, follow_up = st.columns([5,3],gap='medium')
        with results:
            _comparison_results(snapshot,csv)
        with follow_up, st.container(border=True,key='analysis-follow-up'):
            _comparison_chat(snapshot,status,error)


def _comparison_form(mode, business_filters, error):
    today = datetime.now(ZoneInfo('America/New_York')).date()
    # The independent form may be initialized from the most recent executed query.
    settings = st.session_state.get('profit_settings_'+mode,{})
    seed = settings.get('current',st.session_state.get('profit_seed_'+mode))
    if seed is None:
        last = st.session_state.get('result')
        seed = last[1]['evidence']['query'] if last and last[0]==mode else {}
        st.session_state['profit_seed_'+mode] = seed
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
    if st.button('开始利润分析',type='primary',disabled=fingerprint is None):
        st.session_state['profit_last_error']=False
        progress=st.progress(0,text='准备读取对比期数据…')
        try:
            snapshot=analysis.compare(current,previous,mode,progress=lambda value,label:progress.progress(min(value,1.0),text=label))
            st.session_state['profit_snapshot']=snapshot
            st.session_state['profit_chat']=[]
            progress.empty()
            st.rerun()
        except Exception as exc:
            st.session_state['profit_last_error']=True
            progress.empty()
            error(exc)
    return fingerprint


def _comparison_results(snapshot, csv):
    current=snapshot['current_request']
    previous=snapshot['previous_request']
    st.caption(f"本期 {current['start_date']} 至 {date.fromisoformat(current['end_date'])-timedelta(days=1)}  /  "
               f"对比期 {previous['start_date']} 至 {date.fromisoformat(previous['end_date'])-timedelta(days=1)}  ·  {snapshot['currency']}")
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
    st.dataframe(frame,width='stretch',hide_index=True,column_order=['Metric','Previous','Current','Change %','Profit Impact'],
        column_config={'Previous':st.column_config.NumberColumn(format='accounting'),
            'Current':st.column_config.NumberColumn(format='accounting'),
            'Profit Impact':st.column_config.NumberColumn(format='accounting')})
    with st.expander('利润影响图'):
        st.bar_chart(frame.set_index('Metric')['Profit Impact'],color='#0f766e',horizontal=True,height=230)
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


def _comparison_chat(snapshot, status, error):
    st.markdown('**追问本次利润变化**')
    source_ready=status!='missing'
    stale=status=='stale'
    if not source_ready:
        st.info('这份旧结果没有保留源数据，请重新分析后再提问。')
    elif stale:
        st.caption('重新分析后可继续提问。')
    else:
        st.caption('基于两期筛选后的源记录。')
    history=st.session_state.setdefault('profit_chat',[])
    if history and st.button('清空本次对话'):
        st.session_state['profit_chat']=[]
        history=[]
    if not history and source_ready and not stale:
        st.write('例如，哪些 SKU 对利润下降贡献最大？')
    messages=st.container(height=360,autoscroll=True,border=False)
    question=st.chat_input('输入与本次利润变化有关的问题',disabled=stale or not source_ready,key='profit_question')
    with messages:
        for item in history:
            with st.chat_message(item['role']):
                _show_reply(item)
        if question:
            with st.chat_message('user'):
                st.markdown(question)
            try:
                with st.chat_message('assistant'):
                    with st.spinner('正在分析筛选后的源数据…'):
                        reply=analysis.answer(snapshot,question,history)
                    remember_ai_outcome('succeeded')
                    _show_reply(reply)
                history.extend([{'role':'user','content':question},{'role':'assistant',**reply}])
            except Exception as exc:
                error(exc)


def _show_reply(item):
    st.markdown(item['content'])
    if item.get('coverage',{}).get('basis')=='filtered_source_records':
        st.caption(f"已执行 {item['coverage']['analysis_operations']} 项源数据分析。")
    if item.get('evidence'):
        with st.expander('查看回答依据'):
            st.json(public_evidence(item['evidence']))
