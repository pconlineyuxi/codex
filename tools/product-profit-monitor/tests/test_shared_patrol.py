from datetime import timedelta
import json
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from bi_check_agent import codex_patrol as patrol, patrol_reminders as reminders, patrol_tracking as tracking
from test_patrol_tracking import DAY, NOW, observation, report, save_legacy, snapshot, state


def test_existing_case_can_be_ignored_while_a_run_is_active(tmp_path, monkeypatch, capsys):
    selected = observation(order_numbers=['SYNTH-01'])
    sibling_rule = observation(rule='unit_cost_non_positive',order_numbers=['SYNTH-01'])
    sibling_order = observation(line=2,order_numbers=['SYNTH-02'])
    rows = [selected]
    original = patrol.build_report

    def build(day, rules, mode, tracking_sink, now):
        def cohort(_day, _rules):
            tracking_sink(snapshot(*rows))
            return {'status':'failed','note':'fixture'}
        return original(day, rules, mode, query_fn=lambda req,_mode: patrol.service.query(req,'demo'),
                        lifecycle_fn=cohort, now=now)

    monkeypatch.setattr(patrol,'build_report',build)
    monkeypatch.setenv('PROFIT_PATROL_OUTPUT_DIR',str(tmp_path))
    mode_dir, case_id = tmp_path/'review', tracking.identity(selected)
    web = patrol.run_patrol(DAY,now=NOW,deliver=False)
    assert patrol.read_notification(mode_dir,web)['items'][0]['case_id']==case_id
    assert tracking.load_state(mode_dir)['cases'][case_id]['last_notified_at'] is None
    args = ['--mode','review','--date',str(DAY)]
    assert patrol.main(args)==0
    first = json.loads(capsys.readouterr().out)['notification']
    assert [i['case_id'] for i in first['items']]==[case_id]
    before = tracking.load_state(mode_dir)['cases'][case_id]['last_notified_at']
    rows.extend([sibling_rule,sibling_order])

    def ignore_during_check(day, phase):
        if phase=='started':
            assert reminders.change(mode_dir,case_id,ignore=True,reason='已另行处理',actor='验收用户')

    checked = patrol.run_patrol(DAY,deliver=False,progress=ignore_during_check)
    expected = {tracking.identity(sibling_rule),tracking.identity(sibling_order)}
    assert {i['case_id'] for i in checked['notification']['items']}==expected
    assert patrol.read_notification(mode_dir,web)['items']==[]
    assert patrol.main(args)==0
    notification = json.loads(capsys.readouterr().out)['notification']
    assert {i['case_id'] for i in notification['items']}==expected
    assert tracking.load_state(mode_dir)['cases'][case_id]['last_notified_at']==before
    ignored = reminders.decisions(mode_dir)[case_id]
    assert ignored['reason']=='已另行处理'
    assert reminders.change(mode_dir,case_id,ignore=False,actor='验收用户',expected_seq=ignored['seq'])
    assert patrol.main(args)==0
    restored = json.loads(capsys.readouterr().out)['notification']
    assert [(i['case_id'],i['notification_reason']) for i in restored['items']]==[(case_id,'restored')]
    assert patrol.main(args)==0
    assert not json.loads(capsys.readouterr().out)['notification']['should_notify']
    assert [event['ignored'] for event in reminders.audit(mode_dir,case_id)]==[0,1]
    assert (mode_dir/'reminder-actions.sqlite3').stat().st_mode & 0o777 == 0o600


def test_ignored_legacy_group_freezes_members_keeps_new_same_sku_and_restores(tmp_path):
    save_legacy(tmp_path)
    s = state()
    def check(rows, offset):
        r = report()
        tracking.review_history(r,s,tmp_path,[snapshot(*rows)],NOW+timedelta(days=offset))
        patrol.atomic_json(tmp_path/'tracking-state.json',s)
        return r['notification']['items']

    old, new = observation(line=1), observation(line=2)
    assert check([old],0)==[]
    case_id = next(iter(s['cases']))
    assert reminders.change(tmp_path,case_id,ignore=True,reason='原分组已人工处理',actor='验收用户')
    assert check([old],3)==[]
    assert [i['case_id'] for i in check([old,new],4)]==[tracking.identity(new)]
    assert tracking.identity(old) not in s['cases']
    action = reminders.decisions(tmp_path)[case_id]
    reminders.change(tmp_path,case_id,ignore=False,actor='验收用户',expected_seq=action['seq'])
    assert [(i['case_id'],i['notification_reason']) for i in check([old,new],4)]==[(case_id,'restored')]


def test_ignored_reopen_and_failed_source_preserve_evidence_and_health(tmp_path):
    s = state()
    row = observation()
    key = tracking.identity(row)
    tracking.review_history(report(),s,tmp_path,[snapshot(row)],NOW)
    patrol.atomic_json(tmp_path/'tracking-state.json',s)
    reminders.change(tmp_path,key,ignore=True,reason='已知问题',actor='验收用户')

    def fail(*args):
        raise RuntimeError('disconnected')

    failed = patrol.failed_report(DAY,'review',RuntimeError('disconnected'),NOW)
    tracking.review_history(failed,s,tmp_path,[],NOW+timedelta(days=3),review_fn=fail)
    assert failed['notification']['should_notify']
    assert failed['notification']['items']==[]
    assert failed['notification']['health_changes']['history']['current']=='failed'
    assert s['cases'][key]['state']=='unknown'
    tracking.review_history(report(),s,tmp_path,[snapshot(observation(status='clear'))],NOW+timedelta(days=4))
    reopened = report()
    tracking.review_history(reopened,s,tmp_path,[snapshot(row)],NOW+timedelta(days=5))
    assert reopened['notification']['items']==[]
    assert s['cases'][key]['state']=='open'


def test_invalid_and_stale_actions_do_not_overwrite_latest(tmp_path):
    row = observation()
    s = state()
    key = tracking.identity(row)
    tracking.review_history(report(),s,tmp_path,[snapshot(row)],NOW)
    patrol.atomic_json(tmp_path/'tracking-state.json',s)
    with pytest.raises(ValueError,match='原因'):
        reminders.change(tmp_path,key,ignore=True,reason='  ',actor='A')
    with pytest.raises(ValueError,match='不存在'):
        reminders.change(tmp_path,'0'*64,ignore=True,reason='理由',actor='A')
    assert not (tmp_path/'reminder-actions.sqlite3').exists()
    reminders.change(tmp_path,key,ignore=True,reason='理由',actor='A')
    first = reminders.decisions(tmp_path)[key]['seq']
    reminders.change(tmp_path,key,ignore=False,actor='B',expected_seq=first)
    with pytest.raises(ValueError,match='已更新'):
        reminders.change(tmp_path,key,ignore=True,reason='旧页面',actor='A')
    assert not reminders.decisions(tmp_path)[key]['ignored']


def test_web_operator_flow_persists_across_independent_sessions(tmp_path,monkeypatch):
    monkeypatch.setenv('PROFIT_PATROL_OUTPUT_DIR',str(tmp_path/'patrol'))
    monkeypatch.setenv('PROFIT_STATE_DB',str(tmp_path/'monitor.sqlite3'))
    app_path = str(Path(__file__).resolve().parents[1]/'app.py')

    def open_app(**params):
        app = AppTest.from_file(app_path)
        app.query_params.update({'mode':'demo','page':'daily',**params})
        return app.run(timeout=20)

    def button(app,label):
        return next(b for b in app.button if b.label==label)

    app = open_app()
    button(app,'运行每日巡检').click().run(timeout=20)
    assert not app.exception and not app.error
    folder = tmp_path/'patrol'/'demo'
    key = next(iter(tracking.load_state(folder)['cases']))
    app = open_app(case=key)
    button(app,'忽略后续提醒').click().run()
    assert any('请填写忽略原因' in w.value for w in app.warning)
    next(t for t in app.text_area if t.label=='忽略原因').set_value('暂不需要继续提醒')
    button(app,'忽略后续提醒').click().run()
    assert not app.exception and not app.error
    assert reminders.decisions(folder)[key]['ignored']
    second = open_app(case=key)
    assert any('已忽略后续提醒' in i.value for i in second.info)
    button(second,'撤销忽略').click().run()
    assert not second.exception and not second.error
    assert not reminders.decisions(folder)[key]['ignored']
    assert button(open_app(case=key),'忽略后续提醒')
    missing = open_app(case='0'*64)
    assert any('链接在当前数据模式下不可用' in w.value for w in missing.warning)
    assert not (tmp_path/'patrol'/'review').exists()


def test_shared_mode_requires_allowlisted_reader_and_editor(monkeypatch):
    from types import SimpleNamespace
    from bi_check_agent import patrol_ui

    monkeypatch.setenv('PROFIT_PATROL_SHARED','yes')
    monkeypatch.setenv('PROFIT_PATROL_READER_EMAILS','reader@example.com')
    monkeypatch.setenv('PROFIT_PATROL_EDITOR_EMAILS','editor@example.com')
    for email, can_read, can_edit in [
        ('external@example.com',False,False),('Reader@example.com',True,False),('editor@example.com',True,True),
    ]:
        monkeypatch.setattr(patrol_ui.st,'user',SimpleNamespace(is_logged_in=True,email=email))
        assert bool(patrol_ui.shared_account('read'))==can_read
        assert bool(patrol_ui.operator('live'))==can_edit
    monkeypatch.setattr(patrol_ui.st,'user',SimpleNamespace(is_logged_in=False))
    assert patrol_ui.shared_account('read') is None


def test_preupgrade_legacy_ignore_adopts_only_unique_known_reference(tmp_path):
    s = state()
    legacy = observation(identity_kind='legacy_group',order_numbers=['KNOWN'])
    case_id = tracking.identity(legacy)
    s['cases'][case_id] = tracking._new_case(legacy,NOW.isoformat())
    patrol.atomic_json(tmp_path/'tracking-state.json',s)
    reminders.change(tmp_path,case_id,ignore=True,reason='已有历史记录',actor='A')
    known = observation(order_numbers=['KNOWN'])
    new = observation(line=2,order_numbers=['NEW'])
    first = report()
    tracking.review_history(first,s,tmp_path,[snapshot(known,new)],NOW)
    assert [i['case_id'] for i in first['notification']['items']]==[tracking.identity(new)]
    another_line = observation(line=3,order_numbers=['KNOWN'])
    second = report()
    tracking.review_history(second,s,tmp_path,[snapshot(known,new,another_line)],NOW+timedelta(hours=1))
    assert [i['case_id'] for i in second['notification']['items']]==[tracking.identity(another_line)]


def test_real_patrol_home_opens_evidence_and_history_without_choosing_twice(tmp_path,monkeypatch):
    monkeypatch.setenv('PROFIT_PATROL_OUTPUT_DIR',str(tmp_path/'patrol'))
    monkeypatch.setenv('PROFIT_STATE_DB',str(tmp_path/'monitor.sqlite3'))
    mode_dir = tmp_path/'patrol'/'review'
    mode_dir.mkdir(parents=True)
    row = observation(order_numbers=['SO-TEST-01'])
    key = tracking.identity(row)
    data = state()
    latest = report()
    tracking.review_history(latest,data,mode_dir,[snapshot(row)],NOW)
    latest['checked_at'] = NOW.isoformat()
    patrol.atomic_json(mode_dir/'tracking-state.json',data)
    patrol.atomic_json(mode_dir/'latest.json',latest)

    path = str(Path(__file__).resolve().parents[1]/'app.py')
    app = AppTest.from_file(path)
    app.query_params.update({'mode':'live','page':'daily'})
    app.run()
    assert not app.exception and not app.error
    assert any('**1 条**，涉及 1 类规则' in item.value for item in app.markdown)
    assert any('本轮提醒 1 条' in item.value for item in app.caption)
    assert app.session_state['daily_views_live']=='待跟进'
    assert any(button.label=='批量忽略当前列表（1）' for button in app.button)
    next(b for b in app.button if b.label=='查看检查详情').click().run()
    assert any(heading.value=='检查详情' for heading in app.subheader)
    app.query_params['case'] = key
    app.run()
    assert not app.exception
    assert app.query_params['case']==[key]
    assert any(header.value=='核查依据' for header in app.subheader)
    assert any('下一步' in item.value for item in app.markdown)
    next(b for b in app.button if b.label=='返回巡查概览').click().run()
    assert 'case' not in app.query_params
    next(b for b in app.button if b.label=='查看全部历史问题').click().run()
    assert app.query_params['page']==['history']
    next(i for i in app.text_input if i.label=='搜索疑点').set_value('SO-TEST-01').run()
    app.query_params['case'] = key
    app.run()
    assert app.query_params['case']==[key]
    fresh = AppTest.from_file(path)
    fresh.query_params.update({'mode':'live','page':'history','case':key})
    fresh.run()
    assert not fresh.exception
    next(b for b in fresh.button if b.label=='返回异常历史').click().run()
    assert fresh.header[0].value=='异常历史'


def test_batch_reminder_changes_are_atomic_and_apply_only_to_explicit_cases(tmp_path):
    rows = [observation(line=number) for number in range(1,5)]
    keys = [tracking.identity(row) for row in rows]
    data = state()
    initial = report()
    tracking.review_history(initial,data,tmp_path,[snapshot(*rows)],NOW)
    patrol.atomic_json(tmp_path/'tracking-state.json',data)

    assert reminders.change_many(tmp_path,dict.fromkeys(keys[:2]),ignore=True,actor='Tester',reason='Known')==2
    after_ignore = reminders.decisions(tmp_path)
    assert set(after_ignore)==set(keys[:2])
    notification = reminders.current_notification(initial['notification'],after_ignore)
    assert {item['case_id'] for item in notification['items']}==set(keys[2:])

    versions = {key:after_ignore[key]['seq'] for key in keys[:2]}
    with pytest.raises(ValueError,match='已更新'):
        reminders.change_many(tmp_path,{keys[0]:versions[keys[0]],keys[1]:0},ignore=False,actor='Tester')
    assert reminders.decisions(tmp_path)==after_ignore
    assert reminders.change_many(tmp_path,versions,ignore=False,actor='Tester')==2
    rerun = report()
    tracking.review_history(rerun,data,tmp_path,[snapshot(*rows)],NOW+timedelta(hours=1))
    assert {item['case_id'] for item in rerun['notification']['items'] if item['notification_reason']=='restored'}==set(keys[:2])
