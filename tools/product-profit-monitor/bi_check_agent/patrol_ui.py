"""BA workspace backed by the same daily patrol and reminder ledger as Codex."""
from datetime import datetime, timedelta, timezone
import getpass
import json
import os
import sqlite3

import pandas as pd
import streamlit as st

from bi_check_agent import codex_patrol, patrol_reminders, patrol_tracking

HEALTH_LABELS = {
    'main_query':'主查询', 'lifecycle':'创建／出库复核', 'supplementary':'补充核查',
    'history':'历史复查', 'cost_provenance':'零成本来源复核', 'reminders':'提醒记录',
}
STATUS_LABELS = {
    'observations':'已完成，有疑点', 'partial_assessment':'部分检查未完成',
    'maturity_unverified':'数据到齐情况待核实', 'failed':'执行失败', 'empty_unverified':'无记录，覆盖待核实',
    'no_hits':'本次没有命中规则', 'reviewed':'已复核', 'ok':'成功', 'unavailable':'未取得结果',
    'incomplete':'证据不完整', 'not_needed':'本次无需核查',
}


def shared_account(setting):
    email = str(getattr(st.user,'email','') or '').casefold() if st.user.is_logged_in else ''
    editors = os.getenv('PROFIT_PATROL_EDITOR_EMAILS','')
    allowed = editors if setting=='edit' else editors+','+os.getenv('PROFIT_PATROL_READER_EMAILS','')
    return email if email and email in {entry.strip().casefold() for entry in allowed.split(',')} else None


def operator(mode):
    if mode == 'demo':
        return '演示操作者'
    # The default launcher binds to loopback. Shared deployments require trusted
    # OIDC identity and an explicit editor list for actions against the ledger.
    if os.getenv('PROFIT_PATROL_SHARED') == 'yes':
        return shared_account('edit')
    return '本地用户 '+getpass.getuser()


def _stamp(value):
    if value is None:
        return '未记录'
    return datetime.fromisoformat(value).astimezone(patrol_tracking.ZONE).strftime('%Y-%m-%d %H:%M %Z')


def _label(item):
    platform, store = item['market_place'], item['store']
    channel = 'PCOnline 2B' if platform == store == 'PCOnline' else ' / '.join(filter(None,[platform,store]))
    product = item['sku'] or item.get('actual_ir') or '商品待核对'
    orders = '、'.join(item.get('order_numbers') or [])
    return ' · '.join(filter(None,[item['event_day'],channel,product,orders,patrol_tracking.LABELS.get(item['rule'],item['rule'])]))


def _case_link(case_id, mode):
    # Links from live-test view still refer to the same real BA case.
    return f'?mode={mode}&page=daily&case={case_id}'


def _table(items, mode, *, reminders=False):
    st.dataframe(pd.DataFrame([{
        '业务日':item['event_day'],
        '来源': '创建日（销售）' if item['cohort']=='sales' else '出库日（成本）',
        '平台／店铺':'PCOnline 2B' if item['market_place']==item['store']=='PCOnline' else ' / '.join(filter(None,[item['market_place'],item['store']])),
        '商品':item['sku'] or item.get('actual_ir') or '',
        '订单号':'、'.join(item.get('order_numbers') or []),
        '规则':patrol_tracking.LABELS.get(item['rule'],item['rule']),
        '状态':patrol_tracking.STATE_LABELS[item['state']],
        '提醒原因':patrol_tracking.REASON_LABELS.get(item.get('notification_reason'),'') if reminders else item['reminder_status'],
        '查看':_case_link(item['case_id'],mode),
    } for item in items]),hide_index=True,width='stretch',column_config={'查看':st.column_config.LinkColumn(display_text='打开证据')})


def _check_summary(mode_dir, report, mode):
    if not report:
        st.info('尚无每日巡检记录。')
        return
    state = STATUS_LABELS.get(report['status'], report['status'])
    st.write(f"**最近巡检 · {report['window']['start']} · {state}**")
    st.caption(f"运行时间 {_stamp(report['checked_at'])} · 纽约业务日期 · 全部平台及店铺")
    if not report['query_succeeded']:
        st.error(report['error']['message'])
        prior = report.get('previous_successful_window')
        if prior:
            st.caption(f"上一次主查询成功的业务日 {prior['start']}")
    coverage = report.get('history_review') or {}
    if coverage.get('error'):
        st.error(coverage['error'])
    if coverage.get('failed_event_days'):
        st.warning('部分日期复查失败，原疑点仍保留。'+ '、'.join(coverage['failed_event_days']))
    notification = codex_patrol.read_notification(mode_dir,report)
    st.markdown('**本次需关注**')
    archived = report.get('notification') or {}
    if archived.get('items') and not any(i.get('case_id') for i in archived['items']):
        st.caption('这份归档生成于提醒管理上线前。重新运行巡检可生成当前提醒，历史问题仍可直接查看。')
    if notification:
        for key, change in notification['health_changes'].items():
            current = change.get('current') if isinstance(change,dict) else change
            st.write(f"{HEALTH_LABELS.get(key,key)} · {STATUS_LABELS.get(current,current)}")
        if notification['items']:
            _table(notification['items'],mode,reminders=True)
        elif not notification['health_changes']:
            st.info('本次没有需要提醒的事项。')
    else:
        st.info('这次运行未生成提醒结果，运行新一轮后可重新核对。')
    with st.expander('检查范围与覆盖情况'):
        for label, key in [('历史报告缺失','unavailable_report_days'),('复查失败','failed_event_days'),
                           ('成本证据不完整','cost_evidence_incomplete_days'),('已复查日期','checked_event_days')]:
            dates = coverage.get(key,[])
            st.write(f"{label} · {'、'.join(dates) if dates else '无记录'}")
        report_limitations = report.get('limitations',[])
        for entry in report_limitations:
            st.caption(entry)
        life = report.get('lifecycle_review') or {}
        for key, label in [('sales','创建日销售'), ('cost','实际出库日成本')]:
            section = life.get(key)
            if section:
                st.write(f"{label} · 查到 {section['candidate_lines']} 个候选订单行，实际检查 {section['evaluated_lines']} 个订单行")
        ad = report.get('advertising_observation') or {}
        if ad:
            st.caption('广告结果为订单日期下的经营观察，同日账面销售用于对照。')
            st.json(ad)


def _detail(mode_dir, case, decision, actor):
    case_id = case['case_id']
    st.markdown('**'+_label(case)+'**')
    st.write(patrol_tracking.STATE_LABELS[case['state']]+' · '+patrol_tracking.EVIDENCE_LABELS.get(case['reason'],case['reason']))
    st.caption(f"首次发现 {_stamp(case['first_seen_at'])} · 最近复查 {_stamp(case['last_checked_at'])}")
    if case.get('actual_ir'):
        st.write('实际商品 '+case['actual_ir'])
    reference = case.get('order_reference_basis')
    if case['identity_kind']=='legacy_group':
        st.info('旧报告按原业务日和分组复查。忽略仅应用于这条分组及操作时已经匹配到的疑点。以后在同一分组发现的不同订单行会单独提醒。')
    if reference in {'current_group','last_known'}:
        st.caption('订单号来自本次分组匹配。' if reference=='current_group' else '订单号来自上次记录，本次未核实。')
    if case.get('cost_review'):
        st.write(case['cost_review']['summary'])
        with st.expander('查看成本与采购证据'):
            st.json(case['cost_review'])
    if case['rule']=='zero_sales_with_units':
        st.caption('如已知是 Amazon 换货单，可继续核对原单、关联换货单及退货退款。')
    ignored = bool(decision and decision['ignored'])
    if ignored:
        st.info('已忽略后续提醒。巡检继续复查，证据和原判定仍保留。')
        st.text(decision['reason'])
    if actor:
        with st.form('reminder_action_'+case_id+str(decision['seq'] if decision else 0)):
            reason = '' if ignored else st.text_area('忽略原因',max_chars=500,placeholder='说明这一条疑点为何无需继续提醒')
            submit = st.form_submit_button('撤销忽略' if ignored else '忽略后续提醒')
        if submit:
            try:
                patrol_reminders.change(mode_dir,case_id,ignore=not ignored,actor=actor,reason=reason,
                    expected_seq=decision['seq'] if decision else None)
            except ValueError as exc:
                st.warning(str(exc))
            except (OSError,sqlite3.Error):
                st.error('无法保存提醒操作，请重试。')
            else:
                st.session_state['daily_action_result'] = '已恢复这条问题的提醒。下一次巡检将按最新证据判断。' if ignored else '已忽略这条问题的后续提醒。'
                st.rerun()
    events = patrol_reminders.audit(mode_dir,case_id)
    if events:
        with st.expander('提醒操作记录'):
            for event in events:
                action = '忽略提醒' if event['ignored'] else '撤销忽略'
                st.write(f"{_stamp(event['at'])} · {event['actor']} · {action}")
                if event['reason']:
                    st.text(event['reason'])


def _browse_history(mode_dir, mode, actor):
    st.subheader('历史问题')
    now = datetime.now(timezone.utc)
    state = patrol_tracking.load_state(mode_dir)
    decisions = patrol_reminders.decisions(mode_dir)
    cases = {key:patrol_tracking.public_case(key,case,now) for key,case in state['cases'].items()}
    if not cases:
        st.info('尚无历史疑点。')
        return
    desired = st.query_params.get('case')
    if desired and desired not in cases:
        st.warning('这个疑点链接在当前数据模式下不可用。')
    if desired in cases:
        _detail(mode_dir,cases[desired],decisions.get(desired),actor)
        st.divider()
    view = st.radio('提醒状态',['待跟踪','已忽略','全部记录'],horizontal=True,key='daily_history_filter')
    term = st.text_input('按订单号、商品、平台、店铺或规则搜索',key='daily_history_search').strip().casefold()
    items = []
    for key, case in cases.items():
        ignored = bool(decisions.get(key,{}).get('ignored'))
        if view=='已忽略' and not ignored or view=='待跟踪' and (ignored or case['state'] in {'clear','exempt'}):
            continue
        if term and term not in (_label(case)+' '+(case['actual_ir'] or '')).casefold():
            continue
        items.append({**case,'reminder_status':'已忽略' if ignored else '正常跟踪'})
    items.sort(key=lambda x:(x['event_day'],x['last_checked_at'],x['case_id']), reverse=True)
    if not items:
        st.info('当前没有匹配的问题。')
        return
    _table(items,mode)
    if desired not in cases:
        selected = st.selectbox('选择问题查看证据', [i['case_id'] for i in items],index=None,
            format_func=lambda value:_label(cases[value]),key='daily_case_selection')
        if selected:
            _detail(mode_dir,cases[selected],decisions.get(selected),actor)


def render(mode, *, history_only=False):
    daily_mode = 'demo' if mode=='demo' else 'review'
    output = codex_patrol.output_dir()
    mode_dir = output/daily_mode
    actor = operator(mode)
    st.subheader('每日巡检')
    st.caption('与 Codex 共用规则、历史和提醒。按纽约时间分别复核订单创建日的销售和实际出库日的成本。')
    if not actor:
        st.info('当前账号可查看，拥有巡检操作权限的账号可以复查和管理提醒。')
    message = st.session_state.pop('daily_action_result',None)
    if message:
        st.success(message)
    if not history_only:
        yesterday = datetime.now(patrol_tracking.ZONE).date()-timedelta(days=1)
        day = st.date_input('巡检业务日',yesterday,max_value=yesterday,key='daily_date')
        if st.button('运行每日巡检',type='primary',disabled=actor is None):
            progress = st.empty()
            try:
                with st.spinner('正在读取巡检数据并复查历史疑点…'):
                    codex_patrol.run_patrol(day,mode=daily_mode,output=output,deliver=False,
                        progress=lambda d,status:progress.caption(f"{d} · "+{'started':'正在复查','checked':'已读取','failed':'读取失败'}[status]))
            except (OSError,RuntimeError,ValueError):
                st.error('无法启动巡检或保存结果。如 Codex 正在巡检，完成后可刷新查看结果。')
            finally:
                progress.empty()
        try:
            latest = mode_dir/'latest.json'
            _check_summary(mode_dir,json.loads(latest.read_text()) if latest.exists() else None,mode)
        except (ValueError,OSError,KeyError,TypeError):
            st.error('最近巡检记录不可读，无法判断提醒。')
    try:
        _browse_history(mode_dir,mode,actor)
    except (ValueError,OSError,KeyError,TypeError,sqlite3.Error):
        st.error('历史问题或提醒记录不可读，无法展示或保存操作。')
