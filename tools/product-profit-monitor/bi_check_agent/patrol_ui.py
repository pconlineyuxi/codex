"""BA workspace backed by the same daily patrol and reminder ledger as Codex."""
from datetime import date, datetime, timedelta, timezone
import getpass
import json
import os
import sqlite3

import streamlit as st

from bi_check_agent import codex_patrol, patrol_reminders, patrol_tracking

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
    return patrol_tracking.LABELS.get(case['rule'],case['rule'])


def _channel(case):
    platform, store = case['market_place'], case['store']
    if platform == store == 'PCOnline':
        return 'PCOnline 2B'
    return ' / '.join(filter(None,[platform,store]))


def _orders(case):
    return '、'.join(case.get('order_numbers') or [])


def _show_case(case_id, mode):
    st.query_params['mode'] = mode
    st.query_params['case'] = case_id


def _close_case():
    if 'case' in st.query_params:
        del st.query_params['case']


def _case_row(case, mode, *, scope, reason=None):
    with st.container(border=True):
        body, action = st.columns([4,1],vertical_alignment='center')
        body.markdown(f"**{_rule(case)}**")
        detail = [_channel(case),case['sku'] or case.get('actual_ir'),_orders(case),case['event_day']]
        body.caption(' · '.join(value for value in detail if value))
        case_state = patrol_tracking.STATE_LABELS[case['state']]
        if reason:
            body.caption(f'{case_state} · {reason}')
        else:
            body.caption(case_state)
        action.button('查看证据',key=f"{scope}_{case['case_id']}",on_click=_show_case,
                      args=(case['case_id'],mode),width='stretch')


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
        if report['status']=='partial_assessment':
            st.caption('已取得的证据仍可查看。下方「检查范围与覆盖情况」列出未能确认的范围。')


def _report_coverage(report):
    coverage = report.get('history_review') or {}
    if coverage.get('error'):
        st.error(coverage['error'])
    if coverage.get('failed_event_days'):
        st.warning('这些日期复查失败，原疑点仍保留。' + '、'.join(coverage['failed_event_days']))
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
    st.write('**业务订单号**')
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
            st.text('实际商品 '+case['actual_ir'])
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


def _browse_history(cases, decisions, mode):
    st.title('异常历史')
    st.caption('搜索订单号、商品、平台或规则。已暂停提醒的问题可在「已忽略」中查看和撤销。')
    if not cases:
        st.info('尚无历史疑点。')
        return
    view = st.radio('提醒状态',['待跟进','已忽略','全部记录'],horizontal=True,key='daily_history_filter')
    term = st.text_input('搜索疑点',placeholder='输入订单号、SKU、平台或规则',key='daily_history_search').strip().casefold()
    items = _matching_cases(cases,decisions,view,term)
    if not items:
        st.info('当前没有匹配的问题。')
        return
    per_page = 8
    pages = (len(items)+per_page-1)//per_page
    st.caption(f'找到 {len(items)} 条疑点')
    page = st.number_input('结果页',1,pages,1) if pages>1 else 1
    for item in items[(page-1)*per_page:page*per_page]:
        ignored = decisions.get(item['case_id'],{}).get('ignored')
        _case_row(item,mode,scope='history',reason='提醒已暂停' if ignored else None)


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


def _reminder_board(reminders, cases, decisions, mode, navigate):
    entries = reminders['items'] if reminders else []
    st.subheader('本轮需要关注')
    if reminders:
        for key, change in reminders['health_changes'].items():
            current = change.get('current') if isinstance(change,dict) else change
            st.warning(f"{HEALTH_LABELS.get(key,key)} · {STATUS_LABELS.get(current,current)}")
    if entries:
        st.caption('选择「查看证据」核对这条疑点及可执行的下一步。')
        # If the archive predates state for any entry, expose the report rows
        # without linking them to a different or guessed issue.
        page_size = 5
        last_page = (len(entries)+page_size-1)//page_size
        page = st.number_input('提醒页',1,last_page,1,key=f'reminder_page_{mode}') if last_page>1 else 1
        for item in entries[(page-1)*page_size:page*page_size]:
            reason = patrol_tracking.REASON_LABELS.get(item['notification_reason'],'')
            if item['case_id'] in cases:
                _case_row(item,mode,scope='current',reason=reason)
            else:
                st.write(f"**{_rule(item)}** · {reason}")
                st.caption('这条提醒的详情未载入。')
    else:
        if reminders is None:
            st.caption('可重新运行巡检生成本轮提醒。')
        else:
            st.caption('本轮没有新增或到期的疑点提醒。')
        active = _matching_cases(cases,decisions,'待跟进','')
        if active:
            st.markdown('**仍待跟进**')
            for item in active[:3]:
                _case_row(item,mode,scope='pending')
    if cases:
        st.button('查看全部历史问题',on_click=navigate,args=('history',))


def render(mode, *, navigate, history_only=False):
    output = codex_patrol.output_dir()
    mode_dir = output/('demo' if mode=='demo' else 'review')
    actor = operator(mode)
    message = st.session_state.pop('daily_action_result',None)
    if message:
        st.success(message)
    cases, decisions = {}, {}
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
            _browse_history(cases,decisions,mode)
        else:
            st.title('异常历史')
            st.error('历史记录读取失败。请刷新后重试。')
        return False

    st.title('每日数据巡检')
    st.caption('Product Profit · ' + ('演示数据' if mode=='demo' else '真实数据只读复查 · 纽约业务日'))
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
        _reminder_board(reminders,cases,decisions,mode,navigate)
        _report_coverage(report)
    else:
        _manual_run(mode_dir,output,actor,first_run=True)
        st.button('定位业务问题',on_click=navigate,args=('query',))
        if cases:
            st.button('查看全部历史问题',on_click=navigate,args=('history',))
    return False
