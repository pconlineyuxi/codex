"""BA workspace backed by the same daily patrol and reminder ledger as Codex."""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import getpass
import json
import os
import sqlite3

import pandas as pd
import streamlit as st

from bi_check_agent import codex_patrol, cost_provenance, patrol_reminders, patrol_tracking
from bi_check_agent.ui_labels import RULE_LABELS_EN

HEALTH_LABELS = {
    'main_query':'主查询', 'lifecycle':'创建／出库复核', 'supplementary':'补充核查',
    'history':'历史复查', 'cost_provenance':'零成本来源复核', 'reminders':'提醒记录',
}
STATUS_LABELS = {
    'observations':'巡检完成，有疑点', 'partial_assessment':'巡检完成，部分证据待核实',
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


def _rule(case):
    return RULE_LABELS_EN.get(case['rule'],case['rule'])


def _channel(case):
    platform, store = case['market_place'], case['store']
    if platform == store == 'PCOnline':
        return 'PCOnline 2B'
    return ' / '.join(filter(None,[platform,store]))


def _orders(case):
    return '、'.join(case.get('order_numbers') or [])


def _close_case():
    if 'case' in st.query_params:
        del st.query_params['case']


def _observed_reason(case):
    review = case.get('cost_review') or {}
    if review.get('code') in cost_provenance.LABELS:
        return cost_provenance.LABELS[review['code']]
    if case['state']=='open' and case['reason'] in {'open','legacy_group_hit'}:
        return '规则仍命中，根因待核实'
    return patrol_tracking.EVIDENCE_LABELS.get(case['reason'],'原因待核实')


def _group_rows(items):
    groups = defaultdict(list)
    for case in items:
        groups[case['rule']].append(case)
    return sorted(groups.values(),key=lambda group:(
        not any(case['priority']=='high' for case in group),-len(group),_rule(group[0]),
    ))


def _issue_frame(items):
    return pd.DataFrame([{
        'Order ID':_orders(case) or '—',
        'SKU':case.get('sku') or case.get('actual_ir') or '—',
        'Business Date':case['event_day'],
        'Marketplace / Store':_channel(case),
        'Status':patrol_tracking.STATE_LABELS[case['state']],
        'Evidence':_observed_reason(case),
        'Reminder':patrol_tracking.REASON_LABELS.get(case.get('notification_reason'),''),
        'Actual IR':case.get('actual_ir') or '—',
    } for case in items])


def clear_batch_selection():
    for key in list(st.session_state):
        if key.startswith('batch_'):
            del st.session_state[key]


def _batch_form(mode_dir, key, cases, expected, actor, ignore):
    action = '批量忽略' if ignore else '批量恢复'
    with st.form('form_'+key):
        st.write(f"**{action} · {len(expected)} 条**")
        st.caption('此操作同步到网页和 Codex 的提醒。')
        reason = st.text_area('忽略原因',max_chars=500) if ignore else ''
        confirm, cancel = st.columns(2)
        submitted = confirm.form_submit_button(f'确认{action}',type='primary',width='stretch')
        dismissed = cancel.form_submit_button('取消',width='stretch')
    if dismissed:
        st.session_state.pop(key,None)
        st.rerun()
    if not submitted:
        return
    # The frozen mapping contains the same per-record versions used by the
    # individual action. Refuse a selection that left the current view.
    if not expected.keys() <= cases.keys():
        st.warning('所选记录已变化，请取消后重新选择。')
        return
    try:
        count = patrol_reminders.change_many(mode_dir,expected,ignore=ignore,actor=actor,reason=reason)
    except ValueError as exc:
        st.warning(str(exc))
    except (OSError,sqlite3.Error):
        st.error('无法保存批量操作，请重试。')
    else:
        st.session_state.pop(key,None)
        message = f'已忽略 {count} 条提醒。' if ignore else f'已恢复 {count} 条提醒，下一轮巡检按最新证据判断。'
        st.session_state['daily_action_result'] = message
        st.rerun()


def _issue_groups(items, cases, decisions, mode, mode_dir, actor, *, view, ignore):
    for group in _group_rows(items):
        rule = group[0]['rule']
        reasons = Counter(_observed_reason(case) for case in group)
        leading_reason, count = reasons.most_common(1)[0]
        summary = leading_reason if len(reasons)==1 else f'{leading_reason} {count} 条，另有 {len(reasons)-1} 类证据'
        label = f'{_rule(group[0])} · {len(group)} 条 · {summary}'
        panel_key = f'issues_{mode}_{view}_{rule}'
        section = st.expander(label,key=panel_key,on_change='rerun')
        if section.open:
            with section:
                if len(reasons)>1:
                    chosen = st.multiselect('Evidence',list(reasons),key='reason_'+panel_key,
                        format_func=lambda value:f'{value}（{reasons[value]}）',placeholder='全部核查结果',
                        on_change=clear_batch_selection)
                    group = [case for case in group if not chosen or _observed_reason(case) in chosen]
                _issue_table(group,cases,decisions,mode,mode_dir,actor,view=view,ignore=ignore)


def _issue_table(items, cases, decisions, mode, mode_dir, actor, *, view, ignore):
    keys = [case['case_id'] for case in items]
    # Selection indices belong to this exact result set and order.
    scope = sha256(json.dumps(keys).encode()).hexdigest()[:12]
    rule = items[0]['rule']
    key = f'{mode}_{view}_{rule}_{scope}'
    transaction = 'batch_'+key
    available = {case_id:cases[case_id] for case_id in keys if case_id in cases}
    action = '批量忽略' if ignore else '批量恢复'
    can_edit = bool(actor and ignore is not None and available)
    frame = _issue_frame(items)
    toolbar = st.container(horizontal=True)
    event = st.dataframe(frame,key='table_'+key,hide_index=True,height=min(len(items)*35+42,365),
        on_select='rerun',selection_mode='multi-row' if can_edit else 'single-row')
    selected = [keys[index] for index in event.selection.rows if 0 <= index < len(keys) and keys[index] in available]
    with toolbar:
        if st.button('查看所选证据',disabled=len(selected)!=1,key='detail_'+key):
            st.query_params['case'] = selected[0]
            st.rerun()
        if not can_edit:
            return
        chosen = st.button(f'{action}所选（{len(selected)}）',disabled=not selected,key='chosen_'+key)
        all_rows = st.button(f'{action}当前列表（{len(available)}）',key='all_'+key)
    if chosen or all_rows:
        selected_keys = available if all_rows else selected
        clear_batch_selection()
        st.session_state[transaction] = {
            case_id:decisions.get(case_id,{}).get('seq') for case_id in selected_keys
        }
    if expected := st.session_state.get(transaction):
        _batch_form(mode_dir,transaction,available,expected,actor,ignore)


def _report_summary(report, reminders, active_count):
    with st.container(border=True,key='patrol-summary'):
        if not report:
            st.subheader('暂无可查看的巡检结果')
            st.write('运行一次巡检后，这里会显示检查结果和需要跟进的问题。')
            return
        state = STATUS_LABELS.get(report['status'],report['status'])
        st.subheader(state)
        st.caption(f"业务日 {report['window']['start']} · 运行于 {_stamp(report['checked_at'])}")
        recent, active = st.columns(2)
        recent.metric('本轮提醒',len(reminders['items']) if reminders is not None else '待生成')
        active.metric('待跟进问题',active_count if active_count is not None else '待核对')
        if not report['query_succeeded']:
            st.error(report['error']['message'])
            prior = report.get('previous_successful_window')
            if prior:
                st.caption(f"上一次主查询成功的业务日为 {prior['start']}。")


def _report_coverage(report, reminders, health):
    coverage = report.get('history_review') or {}
    changes = reminders.get('health_changes',{}) if reminders else {}
    statuses = {**health, 'main_query':'ok' if report['query_succeeded'] else 'failed'}
    for key, change in changes.items():
        statuses[key] = change.get('current') if isinstance(change,dict) else change
    st.write('　·　'.join(
        f"**{label}** {STATUS_LABELS.get(statuses[key],statuses[key])}"
        for key, label in HEALTH_LABELS.items() if statuses.get(key)
    ))
    with st.expander('检查详情'):
        if coverage.get('error'):
            st.error(coverage['error'])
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


def _next_step(case):
    if case['state'] in {'clear','exempt'}:
        return None
    code = (case.get('cost_review') or {}).get('code')
    if code in {'purchase_cost_available','po_requires_review','no_po_cost_still_suspect'}:
        return '按实际商品核对采购与入库单据，再追查基础成本的写入或计算记录。'
    reason = case['reason']
    if reason in {'query_failed','evidence_read_failed','duplicate_source','missing_source','source_incomplete',
                  'unknown_input','record_or_rule_not_available','excluded_fixed_filter','legacy_group_unverified'}:
        return '先补齐或重新读取标示的来源证据，再判断疑点是否仍成立。'
    if case['rule']=='outbound_match':
        return '按出库单核对订单号、商品、序列号或数量，确认实际对应的订单行。'
    if case['cohort']=='cost':
        return '按实际出库商品核对原始订单行的基础成本、装拆件成本和采购证据。'
    return '核对订单数量、净销售额和履约状态，再确认销售补齐任务的处理记录。'


def _detail(mode_dir, case, decision, actor):
    case_id = case['case_id']
    st.title(_rule(case))
    st.caption(' · '.join(filter(None,[_channel(case),case['sku'] or case.get('actual_ir'),case['event_day']])))
    st.write('**Order ID**')
    st.text(_orders(case) or '待核实')
    reference = case.get('order_reference_basis')
    if reference in {'current_group','last_known'}:
        st.caption('订单号来自本次分组匹配。' if reference=='current_group' else '订单号来自上次记录，本次未核实。')
    with st.container(border=True):
        st.subheader('核查依据')
        st.write(patrol_tracking.STATE_LABELS[case['state']])
        evidence = patrol_tracking.EVIDENCE_LABELS.get(case['reason'])
        if evidence and evidence!=patrol_tracking.STATE_LABELS[case['state']]:
            st.write(evidence)
        st.caption(f"首次发现 {_stamp(case['first_seen_at'])} · 最近复查 {_stamp(case['last_checked_at'])}")
        if case.get('actual_ir') and case.get('sku'):
            st.text('Actual IR  '+case['actual_ir'])
        if case.get('cost_review'):
            st.write(case['cost_review']['summary'])
            with st.expander('查看成本与采购证据'):
                st.json(case['cost_review'])
        if next_step := _next_step(case):
            st.write('**下一步**')
            st.write(next_step)
            if case['rule']=='zero_sales_with_units' and case['state']=='open':
                st.caption('已知是 Amazon 换货单时，可继续核对原单、关联换货单及退货退款。')
    st.subheader('提醒管理')
    st.caption('忽略会暂停这一项的网页和 Codex 提醒。后续复查和操作记录会保留。')
    if case['identity_kind']=='legacy_group':
        st.caption('这条旧记录按业务日和原分组复查。此操作涵盖当前已匹配的疑点，新发现的订单行仍会提醒。')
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


def _matching_cases(cases, decisions, view, keyword):
    items = []
    for key, case in cases.items():
        ignored = bool(decisions.get(key,{}).get('ignored'))
        if view=='已忽略' and not ignored:
            continue
        if view=='待跟进' and (ignored or case['state'] in {'clear','exempt'}):
            continue
        search = ' '.join(filter(None,[_channel(case),_orders(case),case['sku'],case.get('actual_ir'),_rule(case),case['event_day']]))
        if keyword in search.casefold():
            items.append(case)
    return sorted(items,key=lambda case:(
        case['priority']!='high',case['state'] in {'clear','exempt'},-date.fromisoformat(case['event_day']).toordinal(),
        case['case_id'],
    ))


def _browse_history(cases, decisions, mode, mode_dir, actor):
    st.header('异常历史')
    if not cases:
        st.info('尚无历史疑点。')
        return
    views = ['待跟进','已忽略','全部记录']
    tab_group = st.tabs(views,key='history_views_'+mode,on_change=clear_batch_selection)
    for view, tab in zip(views,tab_group):
        if tab.open:
            with tab:
                term = st.text_input('搜索疑点',placeholder='Order ID、SKU、Marketplace、Rule',
                    key=f'history_search_{mode}_{view}',label_visibility='collapsed',
                    on_change=clear_batch_selection).strip().casefold()
                items = _matching_cases(cases,decisions,view,term)
                if items:
                    ignore = {'待跟进':True,'已忽略':False}.get(view)
                    _issue_groups(items,cases,decisions,mode,mode_dir,actor,view='history_'+view,ignore=ignore)
                else:
                    st.caption('没有匹配的疑点。')


def _manual_run(mode_dir, output, actor, *, first_run):
    panel = st.container(border=True) if first_run else st.popover('手动运行巡检')
    with panel:
        st.caption('按纽约业务日核查全部店铺的创建日销售和实际出库日成本。')
        yesterday = datetime.now(patrol_tracking.ZONE).date()-timedelta(days=1)
        day = st.date_input('巡检业务日',yesterday,max_value=yesterday,key='daily_date')
        if st.button('运行每日巡检',type='primary',disabled=actor is None):
            progress = st.empty()
            try:
                with st.spinner('正在读取巡检数据并复查历史疑点…'):
                    codex_patrol.run_patrol(day,mode=mode_dir.name,output=output,deliver=False,
                        progress=lambda day,status:progress.caption(f"{day} · "+{
                            'started':'正在复查','checked':'已读取','failed':'读取失败'}[status]))
            except (OSError,RuntimeError,ValueError):
                st.error('无法启动巡检或保存结果。如 Codex 正在巡检，完成后可刷新查看结果。')
            else:
                st.rerun()
            finally:
                progress.empty()


def _reminder_board(reminders, cases, decisions, mode, mode_dir, actor):
    current = reminders['items'] if reminders else []
    pending = _matching_cases(cases,decisions,'待跟进','')
    views = [('本轮提醒',current),('待跟进',pending)]
    tabs = st.tabs([label for label,_ in views],key='daily_views_'+mode,on_change=clear_batch_selection)
    for (label,items), tab in zip(views,tabs):
        if not tab.open:
            continue
        with tab:
            if items:
                _issue_groups(items,cases,decisions,mode,mode_dir,actor,view=label,ignore=True)
            elif label=='本轮提醒' and reminders is None:
                st.caption('运行巡检后可查看本轮提醒。')
            else:
                st.caption('本轮没有提醒。' if label=='本轮提醒' else '没有待跟进的疑点。')


def render(mode, *, navigate, history_only=False):
    output = codex_patrol.output_dir()
    mode_dir = output/('demo' if mode=='demo' else 'review')
    actor = operator(mode)
    message = st.session_state.pop('daily_action_result',None)
    if message:
        st.success(message)
    cases, decisions = {}, {}
    state = {}
    history_readable = True
    try:
        state = patrol_tracking.load_state(mode_dir)
        decisions = patrol_reminders.decisions(mode_dir)
        now = datetime.now(timezone.utc)
        cases = {key:patrol_tracking.public_case(key,case,now) for key,case in state['cases'].items()}
    except (ValueError,OSError,KeyError,TypeError,sqlite3.Error):
        history_readable = False
        cases = {}

    selected = st.query_params.get('case')
    if selected in cases:
        st.button('返回异常历史' if history_only else '返回巡查概览',on_click=_close_case)
        _detail(mode_dir,cases[selected],decisions.get(selected),actor)
        return True
    if history_only:
        if selected and history_readable:
            st.warning('这个疑点链接在当前数据模式下不可用。')
        if history_readable:
            _browse_history(cases,decisions,mode,mode_dir,actor)
        else:
            st.title('异常历史')
            st.error('历史记录读取失败。请刷新后重试。')
        return False

    st.header('巡检概览')
    if not history_readable:
        st.error('历史问题或提醒记录读取失败。请刷新后重试。')
    elif selected:
        st.warning('这个疑点链接在当前数据模式下不可用。')
    if not actor:
        st.caption('当前账号可查看巡检和历史。手动复查和提醒管理需操作权限。')
    report = None
    reminders = None
    latest = mode_dir/'latest.json'
    try:
        if latest.is_file():
            report = json.loads(latest.read_text())
            if not isinstance(report,dict) or not {'status','window','checked_at','query_succeeded'} <= report.keys():
                raise ValueError('Invalid patrol report')
            reminders = codex_patrol.read_notification(mode_dir,report)
            archived_items = (report.get('notification') or {}).get('items',[])
            if archived_items and not any(item.get('case_id') for item in archived_items):
                reminders = None
    except (ValueError,OSError,KeyError,TypeError):
        report = None
        st.error('最近巡检报告读取失败。请重新运行巡检。')
    active_count = len(_matching_cases(cases,decisions,'待跟进','')) if history_readable else None
    _report_summary(report,reminders,active_count)
    if report:
        with st.container(horizontal=True,gap='small'):
            st.button('定位业务问题',on_click=navigate,args=('query',))
            _manual_run(mode_dir,output,actor,first_run=False)
        health = state.get('health',{}) if state.get('last_run_at')==report['checked_at'] else {}
        _report_coverage(report,reminders,health)
        _reminder_board(reminders,cases,decisions,mode,mode_dir,actor)
        if cases:
            st.button('查看全部历史问题',on_click=navigate,args=('history',))
    else:
        _manual_run(mode_dir,output,actor,first_run=True)
        st.button('定位业务问题',on_click=navigate,args=('query',))
        if cases:
            st.button('查看全部历史问题',on_click=navigate,args=('history',))
    return False
