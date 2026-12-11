from streamlit.testing.v1 import AppTest


def test_overview_and_demo_scan(tmp_path,monkeypatch):
    monkeypatch.setenv('PROFIT_STATE_DB',str(tmp_path/'state.sqlite3'))
    app=AppTest.from_file(str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'app.py')).run(timeout=20)
    assert not app.exception
    app.button[0].click().run(timeout=20)
    assert not app.exception
    assert app.metric[0].value=='3'
    app.button[0].click().run(timeout=20)
    assert app.metric[0].value=='3'
    app.query_params['page']='query'
    app.session_state['workspace']='业务问题定位'
    app.run()
    assert not app.exception
    next(b for b in app.button if b.label=='执行查询与检查').click().run(timeout=20)
    assert not app.exception


def test_manual_live_mode_keeps_workspaces_and_optional_store(tmp_path,monkeypatch):
    from pathlib import Path
    monkeypatch.setenv('PROFIT_STATE_DB',str(tmp_path/'test.sqlite3'))
    app=AppTest.from_file(str(Path(__file__).resolve().parents[1]/'app.py')).run()
    next(s for s in app.selectbox if s.label=='数据模式').set_value('live_test').run()
    assert not app.exception
    assert [tab.label for tab in app.tabs[:5]]==['巡查概览','业务问题定位','利润变化分析','异常历史','巡查计划']
    assert app.session_state['workspace']=='巡查概览'
    next(b for b in app.button if b.label=='定位业务问题').click().run()
    assert next(m for m in app.multiselect if m.label=='Store').value==[]
    for page in ['巡查概览','异常历史','巡查计划']:
        from bi_check_agent.ui import WORKSPACES
        app.query_params['page']=next(key for key,label in WORKSPACES.items() if label==page)
        app.session_state['workspace']=page
        app.run()
        assert not app.exception


def test_empty_dimensions_disable_query_and_comparison(tmp_path,monkeypatch):
    from pathlib import Path
    monkeypatch.setenv('PROFIT_STATE_DB',str(tmp_path/'state.sqlite3'))
    app=AppTest.from_file(str(Path(__file__).resolve().parents[1]/'app.py')).run()
    app.query_params['page']='query'
    app.session_state['workspace']='业务问题定位'
    app.run()
    next(m for m in app.multiselect if m.label=='汇总维度').set_value([]).run()
    assert not app.exception
    assert next(b for b in app.button if b.label=='执行查询与检查').disabled
    assert not any(b.label=='比较利润变化' for b in app.button)
    assert any('汇总维度不能为空' in w.value for w in app.warning)


def test_store_options_and_all_store_query(tmp_path,monkeypatch):
    from pathlib import Path
    from bi_check_agent import ui, service
    monkeypatch.setenv('PROFIT_STATE_DB',str(tmp_path/'state.sqlite3'))
    monkeypatch.setattr(ui,'available_business_options',lambda *a:[{'market_place':'Platform A','store':'Store A'},{'market_place':'Platform B','store':'Store B'}])
    seen=[]
    def fake_query(request,mode,progress=None):
        seen.append(request.store)
        return service.query(request,'demo',progress=progress)
    monkeypatch.setattr(ui,'query',fake_query)
    app=AppTest.from_file(str(Path(__file__).resolve().parents[1]/'app.py')).run()
    next(s for s in app.selectbox if s.label=='数据模式').set_value('live_test').run()
    next(b for b in app.button if b.label=='定位业务问题').click().run()
    next(b for b in app.button if b.label=='加载 Marketplace / Store').click().run()
    selector=next(m for m in app.multiselect if m.label=='Store')
    assert selector.options==['Store A','Store B']
    next(b for b in app.button if b.label=='执行查询与检查').click().run()
    assert seen==[[]]
    assert not app.error and not app.exception
    next(m for m in app.multiselect if m.label=='Store').set_value(['Store A','Store B']).run()
    next(b for b in app.button if b.label=='执行查询与检查').click().run()
    assert seen[-1]==['Store A','Store B']
    next(m for m in app.multiselect if m.label=='Marketplace').set_value(['Platform A']).run()
    assert next(m for m in app.multiselect if m.label=='Store').value==['Store A','Store B']
    assert any('已保留筛选' in w.value for w in app.warning)
    assert not app.exception


def test_manual_scan_runs_without_enabling_schedule(tmp_path,monkeypatch):
    from pathlib import Path
    from bi_check_agent import ui, service
    monkeypatch.setenv('PROFIT_STATE_DB',str(tmp_path/'state.sqlite3'))
    seen=[]
    def fake_query(request,mode,progress=None):
        seen.append((request,mode))
        return service.query(request,'demo',progress=progress)
    monkeypatch.setattr(ui,'query',fake_query)
    app=AppTest.from_file(str(Path(__file__).resolve().parents[1]/'app.py')).run()
    next(s for s in app.selectbox if s.label=='数据模式').set_value('live_test').run()
    app.query_params['page']='daily'
    app.session_state['workspace']='巡查概览'
    app.run()
    next(b for b in app.button if b.label=='立即巡查').click().run()
    assert not app.exception and not app.error
    assert seen[0][1]=='live_test'
    assert seen[0][0].anomaly_rules and seen[0][0].aggregation_dimensions
    assert len(list((tmp_path/'manual-scans').glob('*.json')))==1
    from bi_check_agent.monitor import MonitorStore
    assert MonitorStore(tmp_path/'state.sqlite3').plans()==[]
    assert MonitorStore(tmp_path/'state.sqlite3').outbox()==[]


def test_profit_analysis_chat_persists_and_blocks_stale_scope(tmp_path,monkeypatch):
    from pathlib import Path
    from datetime import timedelta
    from bi_check_agent import profit_analysis
    monkeypatch.setenv('PROFIT_STATE_DB',str(tmp_path/'state.sqlite3'))
    captured=[]
    def fake_answer(snapshot,question,history):
        captured.append((snapshot['id'],question,len(history)))
        return {'content':'根据 [total]，这是本次数据的解释。','coverage':{'complete':True},'evidence':{'analysis_id':snapshot['id']}}
    monkeypatch.setattr(profit_analysis,'answer',fake_answer)
    app=AppTest.from_file(str(Path(__file__).resolve().parents[1]/'app.py')).run()
    app.query_params['page']='profit'
    app.session_state['workspace']='利润变化分析'
    app.run()
    next(t for t in app.text_input if t.label=='SKU').set_value('DEMO-HEALTHY').run()
    next(b for b in app.button if b.label=='开始利润分析').click().run(timeout=20)
    assert not app.exception and not app.error
    assert len(app.metric)==3 and not app.chat_input[0].disabled
    initial=app.session_state['profit_snapshot']['id']
    app.chat_input[0].set_value('费用变化说明什么？').run(timeout=20)
    assert not app.exception
    assert len(app.session_state['profit_chat'])==2
    app.chat_input[0].set_value('还有哪些不能确定？').run(timeout=20)
    assert captured[-1][2]==2
    assert app.session_state['profit_snapshot']['id']==initial
    # Merely redrawing/downloading must not rerun the data query or discard chat.
    app.run()
    assert len(app.session_state['profit_chat'])==4
    end=next(d for d in app.date_input if d.label=='本期结束日期（包含当天）')
    end.set_value(end.value-timedelta(days=1)).run()
    assert app.chat_input[0].disabled
    assert any('条件已变化' in w.value for w in app.warning)
    assert app.session_state['profit_snapshot']['id']==initial
    next(b for b in app.button if b.label=='开始利润分析').click().run(timeout=20)
    assert app.session_state['profit_snapshot']['id']!=initial
    assert app.session_state['profit_chat']==[]
    assert not app.chat_input[0].disabled
    app.query_params['page']='query'
    app.session_state['workspace']='业务问题定位'
    app.run()
    app.query_params['page']='profit'
    app.session_state['workspace']='利润变化分析'
    app.run()
    assert len(app.metric)==3 and not app.chat_input[0].disabled


def test_failed_comparison_keeps_previous_result(tmp_path,monkeypatch):
    from pathlib import Path
    from bi_check_agent import profit_analysis
    monkeypatch.setenv('PROFIT_STATE_DB',str(tmp_path/'state.sqlite3'))
    app=AppTest.from_file(str(Path(__file__).resolve().parents[1]/'app.py')).run()
    app.query_params['page']='profit'
    app.session_state['workspace']='利润变化分析'
    app.run()
    next(t for t in app.text_input if t.label=='SKU').set_value('DEMO-HEALTHY').run()
    next(b for b in app.button if b.label=='开始利润分析').click().run(timeout=20)
    initial=app.session_state['profit_snapshot']['id']
    def fail(*a,**kw):raise RuntimeError('测试读取失败')
    monkeypatch.setattr(profit_analysis,'compare',fail)
    next(b for b in app.button if b.label=='开始利润分析').click().run()
    assert any('测试读取失败' in e.value for e in app.error)
    assert app.session_state['profit_snapshot']['id']==initial
    assert len(app.metric)==3 and app.chat_input[0].disabled


def test_old_profit_snapshot_cannot_silently_use_aggregate_chat(tmp_path,monkeypatch):
    from pathlib import Path
    monkeypatch.setenv('PROFIT_STATE_DB',str(tmp_path/'state.sqlite3'))
    app=AppTest.from_file(str(Path(__file__).resolve().parents[1]/'app.py')).run()
    app.query_params['page']='profit'
    app.session_state['workspace']='利润变化分析'
    app.run()
    next(t for t in app.text_input if t.label=='SKU').set_value('DEMO-HEALTHY').run()
    next(b for b in app.button if b.label=='开始利润分析').click().run(timeout=20)
    old=dict(app.session_state['profit_snapshot'])
    old.pop('_source_frames')
    app.session_state['profit_snapshot']=old
    app.run()
    assert len(app.metric)==3
    assert app.chat_input[0].disabled
    assert any('旧结果没有保留源数据' in info.value for info in app.info)


def test_editing_question_invalidates_draft_and_scope_confirmation(tmp_path,monkeypatch):
    from pathlib import Path
    from bi_check_agent import ui
    monkeypatch.setenv('PROFIT_STATE_DB',str(tmp_path/'state.sqlite3'))
    def parse(text):
        return {'start_date':'2026-11-01' if text=='查 A' else '2026-12-01','end_date':'2026-12-02',
                'ai_status':'succeeded','anomaly_rules':[]}
    monkeypatch.setattr(ui,'parse_business_description',parse)
    app=AppTest.from_file(str(Path(__file__).resolve().parents[1]/'app.py')).run()
    app.query_params['page']='query'
    app.session_state['workspace']='业务问题定位'
    app.run()
    def button(label):return next(b for b in app.button if b.label==label)
    def question():return next(t for t in app.text_area if t.label=='业务问题')
    question().set_value('查 A').run()
    assert button('执行查询与检查').disabled
    button('解析为查询草稿').click().run()
    next(c for c in app.checkbox if c.label=='我已核对查询日期、业务范围和检查规则').check().run()
    assert not button('执行查询与检查').disabled
    question().set_value('查 B').run()
    assert button('执行查询与检查').disabled
    button('解析为查询草稿').click().run()
    assert str(next(d for d in app.date_input if d.label=='开始日期').value)=='2026-12-01'
    assert button('执行查询与检查').disabled


def test_invalid_date_draft_requires_real_dates_even_after_confirmation(tmp_path,monkeypatch):
    from pathlib import Path
    from bi_check_agent import ui
    from bi_check_agent.parser_rules import fallback_parse
    monkeypatch.setenv('PROFIT_STATE_DB',str(tmp_path/'state.sqlite3'))
    monkeypatch.setattr(ui,'parse_business_description',fallback_parse)
    app=AppTest.from_file(str(Path(__file__).resolve().parents[1]/'app.py'))
    app.query_params['page']='query'
    app.run()
    next(t for t in app.text_area if t.label=='业务问题').set_value('查 2026-02-30').run()
    next(b for b in app.button if b.label=='解析为查询草稿').click().run()
    next(c for c in app.checkbox if c.label=='我已核对查询日期、业务范围和检查规则').check().run()
    assert not app.exception
    assert all(widget.value is None for widget in app.date_input)
    assert next(b for b in app.button if b.label=='执行查询与检查').disabled
