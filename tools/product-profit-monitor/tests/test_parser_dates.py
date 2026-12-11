from datetime import date
from types import SimpleNamespace
import json
import pytest
from bi_check_agent import ai_parser, parser_rules

@pytest.mark.parametrize('text,start,end', [
    ('今年是哪个日期范围？', '2026-01-01', '2027-01-01'),
    ('查询今年 SKU ABC123 的数据', '2026-01-01', '2027-01-01'),
    ('查询今年的数据', '2026-01-01', '2027-01-01'),
    ('this year', '2026-01-01', '2027-01-01'),
    ('去年', '2025-01-01', '2026-01-01'),
    ('今年至今', '2026-01-01', '2026-09-10'),
    ('今年八月', '2026-08-01', '2026-09-01'),
    ('昨天', '2026-09-08', '2026-09-09'),
])
def test_relative_dates(text, start, end):
    result = parser_rules.parse_time_range(text, date(2026, 9, 9))
    assert tuple(d.isoformat() for d in result[:2]) == (start, end)


def test_ai_gets_current_date_and_wrong_year_is_overridden(monkeypatch):
    import openai
    monkeypatch.setenv('OPENAI_API_KEY', 'test-only')
    monkeypatch.delenv('OPENAI_MODEL', raising=False)
    monkeypatch.setattr(parser_rules, 'today_est', lambda: date(2026, 9, 9))
    monkeypatch.setattr(ai_parser, 'today_est', lambda: date(2026, 9, 9))
    def create(**kwargs):
        assert kwargs['model'] == 'gpt-5.4'
        assert '2026-09-09' in kwargs['messages'][0]['content']
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({'start_date':'2023-01-01','end_date':'2024-01-01'})))])
    monkeypatch.setattr(openai, 'OpenAI', lambda **kwargs: SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    result = ai_parser.ai_parse('查询今年的数据')
    assert result['start_date'] == '2026-01-01'
    assert result['end_date'] == '2027-01-01'
    assert result['time_range']['start_date'] == result['start_date']
    assert result['source'] == 'openai_with_rule_validation_v20'


def test_year_rollover():
    assert parser_rules.parse_time_range('今年', date(2027,1,1))[:2] == (date(2027,1,1), date(2028,1,1))


@pytest.mark.parametrize('phrase',['售价为0','售价为 0','售价是0','售价等于零','售价=0'])
def test_zero_price_business_alias(phrase):
    result=parser_rules.fallback_parse('查昨天'+phrase+'的数据，按SKU汇总')
    assert 'zero_sales_with_units' in result['anomaly_rules']
    assert any('sales = 0' in note and 'units != 0' in note for note in result['notes'])


def test_recognized_rule_clears_only_its_false_warning():
    result=ai_parser._merge_rule_overrides('查昨天售价为0的数据', {
        'warnings':['售价为0不在允许的 anomaly_rules 列表中，无法映射。','未支持仓库筛选'],
        'unresolved_terms':['售价为0无法映射','仓库'],
        'missing_required_fields':['anomaly_rules'],
    })
    assert result['anomaly_rules']==['zero_sales_with_units']
    assert result['warnings']==['未支持仓库筛选']
    assert result['unresolved_terms']==['仓库']
    assert 'anomaly_rules' not in result['missing_required_fields']


def test_nonzero_price_is_not_zero_price_rule():
    assert 'zero_sales_with_units' not in parser_rules.fallback_parse('售价为0.5')['anomaly_rules']


def test_dated_sku_does_not_add_date_or_platform_from_product_code():
    draft=parser_rules.fallback_parse('查 2026-12-10 的 SKU AMAZON_TEST-123，按 Marketplace、Store、SKU 汇总')
    assert draft['sku']==['AMAZON_TEST-123']
    assert draft['marketplace']==[]
    assert draft['aggregation_dimensions']==['marketplace','store','sku']


def test_largest_alias_matches_once_and_date_is_not_a_dimension():
    draft=parser_rules.fallback_parse('查最近365天 Amazon US 的数据，按 Main IR 汇总',date(2026,12,11))
    assert draft['marketplace']==['Amazon US']
    assert draft['aggregation_dimensions']==['main_ir']
    assert (date.fromisoformat(draft['end_date'])-date.fromisoformat(draft['start_date'])).days==365
    assert parser_rules.fallback_parse('昨天 Neweggbusiness')['marketplace']==['Neweggbusiness']


@pytest.mark.parametrize('question', ['2026-02-30', '2026-13-10 到 2026-12-12','2026-12-02 到 2026-12-01',
    '2026-01-01 到 2027-12-01','最近367天','最近0天'])
def test_invalid_dates_are_actionable_drafts_without_a_substitute_range(question):
    draft=parser_rules.fallback_parse(question,date(2026,12,11))
    assert not draft['parsed'] and draft['invalid_time_range']
    assert draft['start_date'] is None and draft['end_date'] is None
    assert set(draft['missing_required_fields'])=={'start_date','end_date'}
    assert draft['warnings']


def test_implicit_year_rollover_and_short_day():
    today=date(2026,12,11)
    assert parser_rules.parse_time_range('查 12/31 到 1/2',today)[:2]==(date(2026,12,31),date(2027,1,3))
    assert parser_rules.parse_time_range('查9/7',today)[:2]==(date(2026,9,7),date(2026,9,8))
    assert parser_rules.parse_time_range('去年八月',today)[:2]==(date(2025,8,1),date(2025,9,1))


def test_ai_values_do_not_override_date_validation_or_invent_sku():
    draft=ai_parser._merge_rule_overrides('查 2026-02-30 的 SKU ITEM123', {
        'sku':['2026-02-30','ITEM123'],'start_date':'2026-03-02','end_date':'2026-03-03',
        'time_range':{'start_date':'2026-03-02','end_date':'2026-03-03'},
    })
    assert draft['invalid_time_range'] and draft['time_range']['start_date'] is None
    assert draft['sku']==['ITEM123']
