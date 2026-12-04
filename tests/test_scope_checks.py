import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend.analysis_protocol import PlanFormatError, parse_plan, validate_action
from backend.app import create_app
from backend.database import encode, now
from backend.cancellation import GenerationCancelled
from backend.clarifications import card_markdown
from backend.engine.context.base import Column, Measure, ModelContext, Relationship
from backend.fields import FieldCheck, field_ref
from backend.field_discovery import cached_check
from backend.language import language_scope
from backend.scope_checks import ScopeCheck, candidate_probes, identifier_lists, independent_scope_checks, missing_filter_values, read_scope_batch, recommend_filter_option
from tests.test_analysis import Provider, mock_scope_reads, plan, result, send
from tests.test_clarifications import clarify, latest, reply
from tests.test_field_discovery import profile


CC = 'Dim_Cost Center'
CE = 'Dim_Cost Element'
ORG = {'term': '0887', 'aliases': ['887'], 'candidates': [
    {'table': CC, 'column': 'CC Number'}, {'table': CC, 'column': 'Legal Entity'}]}
CATEGORY = {'term': 'overhead', 'candidates': [{'table': CE, 'column': 'Class 3I'}]}
BUSINESS_DAX = '''EVALUATE SUMMARIZECOLUMNS(TREATAS({"0887"}, 'Dim_Cost Center'[Legal Entity]),
    TREATAS({"Overhead"}, 'Dim_Cost Element'[Class 2]), "Amount", 125)'''


@pytest.fixture
def case(tmp_path, monkeypatch, request):
    app = create_app(tmp_path)
    cols = {CC: ['CC Number', 'Legal Entity', 'Name', 'City', 'Active', 'CC Cluster Number'],
            CE: ['Class 1', 'Class 2', 'Class 3I', 'CE Category'], 'Dim_Plant': ['Company Code']}
    ctx = ModelContext(tables={t: [Column(n, 'string', t) for n in names] for t, names in cols.items()},
                       relationships=getattr(request, 'param', []))
    model = app.state.powerbi.save('test report', 'desktop', 50100, ctx)
    semantic = app.state.semantics.ensure(model, ctx)
    semantic.update(status='ready', coverage=len(semantic['entries']))
    app.state.semantics._store(model['id'], semantic)
    s = SimpleNamespace(app=app, ctx=ctx, model=model, live=[], amounts=[],
        values={field_ref(CC, 'CC Number'): ['887'], field_ref(CC, 'Legal Entity'): ['0887'],
                field_ref(CE, 'Class 2'): ['Overhead']}, transform=lambda rows: rows)
    def live(*args, **kwargs):
        s.live.append(1)
        return model, ctx
    monkeypatch.setattr(app.state.powerbi, 'require_live', live)
    s.reads = mock_scope_reads(monkeypatch, s.values, lambda rows: s.transform(rows))
    monkeypatch.setattr(app.state.chat.analysis, 'execute', lambda model, dax: (s.amounts.append(dax), result())[1])
    with TestClient(app) as client:
        s.client = client
        s.conv = client.post('/api/conversations', json={'model_id': model['id'], 'mode': 'analysis'}).json()
        def run(replies, text='分析 0887 的 overhead 实际与最新预测差异'):
            s.provider = Provider(replies)
            monkeypatch.setattr(app.state.settings, 'provider', lambda: s.provider)
            return send(client, s.conv, text)
        s.run = run
        yield s


def test_both_terms_found_in_one_engine_read_and_two_plans(case):
    s = case
    events = s.run([encode({'scope_checks': [ORG, CATEGORY], 'semantic_queries': ['最新预测版本规则']}),
                    plan(BUSINESS_DAX), '125 [Q1]'])
    assert events[-1]['type'] == 'done' and s.amounts == [BUSINESS_DAX]
    assert len(s.reads) == 1 and len(s.live) == 2  # Chat entry, then one verification for the batch.
    assert len(s.provider.calls) == 3  # Two plans plus the final summary.
    assert '语义层补充检索' in s.provider.calls[1][0] and 'scope_evidence' in s.provider.calls[1][1][-1].content
    records = latest(s.client, s.conv)['field_previews']
    assert len(records) == 5 and {r['round'] for r in records} == {1}
    adopted = {(r['table'], r['column'], r['adopted_value']) for r in records if 'adopted_value' in r}
    assert adopted == {(CC, 'Legal Entity', '0887'), (CE, 'Class 2', 'Overhead')}
    assert '== "887"' not in s.reads[0] and 'CONTAINSSTRING' not in s.reads[0]
    assert sum(len(r['profile']['dax_queries']) for r in records) == 1
    assert not s.app.state.semantics.bindings(s.conv['id'])
    export = s.client.get(f"/api/conversations/{s.conv['id']}/export")
    assert export.status_code == 200 and '候选字段未命中' in export.text and 'Overhead' in export.text
    assert export.text.count(s.reads[0]) == 1
    assert cached_check(FieldCheck(table=CE, column='Class 2', search_terms=['overhead']), records) is None


def test_conflicting_hits_ask_only_about_the_organization_then_resume(case, monkeypatch):
    s = case
    s.values[field_ref(CC, 'CC Number')].append('0887')
    s.run([encode({'scope_checks': [ORG, CATEGORY]})])
    assert not s.amounts and len(s.reads)==1 and len(s.provider.calls)==1
    msg = latest(s.client, s.conv)
    card = msg['clarification']
    assert '0887' in card['question'] and 'overhead' not in card['question'].lower()
    assert [o['label'] for o in card['options']][:2] == ['CC Number · 0887','Legal Entity · 0887']
    assert not any(o['recommendation'] for o in card['options'])
    assert 'Overhead' not in card['context']
    provider = Provider([plan(BUSINESS_DAX), '125 [Q1]'])
    monkeypatch.setattr(s.app.state.settings,'provider',lambda:provider)
    assert reply(s.client,s.conv,msg,option='B').status_code==200 and s.amounts==[BUSINESS_DAX]
    assert 'Legal Entity' in provider.calls[0][1][-1].content
    assert s.app.state.semantics.bindings(s.conv['id']) == [
        {'literal':'0887','table_name':CC,'column_name':'Legal Entity'}]
    prior=s.client.get(f"/api/conversations/{s.conv['id']}/messages").json()[1]
    assert [r['column'] for r in prior['field_previews'] if r.get('confirmed_value')=='0887']==['Legal Entity']


@pytest.mark.parametrize('legacy', [False, True])
def test_expand_a_missed_value_only_on_request_then_confirm_the_verified_field(case, monkeypatch, legacy):
    s = case
    columns = ['CC Number', 'Legal Entity', 'Name', 'City', 'CC Cluster Number']
    missed = {'term': '0257', 'candidates': [{'table': CC, 'column': c} for c in columns]}
    s.values[field_ref('Dim_Plant', 'Company Code')] = ['0257']
    other = {'term': '北区', 'candidates': [{'table': CC, 'column': c} for c in ('Name', 'City')]}
    for column in ('Name', 'City'):
        s.values[field_ref(CC, column)] = ['北区', '257']
    s.run([encode({'scope_checks': [missed, other]})], text='分析 0257 和北区的费用')
    first = latest(s.client, s.conv)
    if legacy:
        db = s.app.state.db
        card = json.loads(db.one('SELECT payload FROM message_clarifications WHERE message_id=?',
                                 (first['id'],))['payload'])
        option_id = card.pop('scope_expansion')['option_id']
        card['options'] = [o for o in card['options'] if o['id'] != option_id]
        card['context'] = '已在 5 个候选字段核对原值“0257”，均未命中。请确认字段或原值。'
        card['_field_sources'].pop('pending_ids')
        db.execute('UPDATE message_clarifications SET payload=? WHERE message_id=?', (encode(card), first['id']))
        db.execute('UPDATE messages SET content=? WHERE id=?', (card_markdown(card), first['id']))
        first = latest(s.client, s.conv)
    card = first['clarification']
    assert [o['label'] for o in card['options']] == ['指定字段和取值', '补充业务定义', '继续扩大查询范围']
    assert '5 个候选字段' in card['context'] and '继续扩大查询范围' in first['content']
    assert len(s.reads) == len(s.provider.calls) == 1 and not s.amounts

    res = reply(s.client, s.conv, first, option=card['options'][2]['id'])
    events = [json.loads(line) for line in res.text.splitlines()]
    second = latest(s.client, s.conv)
    assert events[-1]['type'] == 'done' and second['clarification']['scope_binding']['literal'] == '0257'
    assert len(s.reads) == 2 and len(s.provider.calls) == 1 and not s.amounts
    assert s.app.state.semantics.bindings(s.conv['id']) == []
    assert all(field_ref(CC, c) not in s.reads[1] for c in columns)
    assert {r['scope_term'] for r in second['field_previews']} == {'0257'}
    assert '== "0257"' in s.reads[1] and '== "257"' not in s.reads[1]
    choice = second['clarification']['scope_binding']['choices']['A']
    assert (choice['table'], choice['column'], choice['value']) == ('Dim_Plant', 'Company Code', '0257')
    assert reply(s.client, s.conv, first, option=card['options'][2]['id']).status_code == 409
    assert reply(s.client, s.conv, second, option='A').status_code == 200
    third = latest(s.client, s.conv)
    assert third['clarification']['scope_binding']['literal'] == '北区' and not s.amounts
    dax = f'EVALUATE SUMMARIZECOLUMNS(TREATAS({{"0257"}}, {field_ref("Dim_Plant", "Company Code")}), ' \
          f'TREATAS({{"北区"}}, {field_ref(CC, "City")}), "Amount", 125)'
    monkeypatch.setattr(s.app.state.settings, 'provider', lambda: Provider([plan(dax), '125 [Q1]']))
    assert reply(s.client, s.conv, third, option='B').status_code == 200
    assert s.amounts == [dax] and len(s.reads) == 2


def test_each_expansion_checks_one_new_batch_until_the_fields_are_exhausted(case):
    s = case
    s.ctx.tables['More'] = [Column(f'Field {n:02}', 'string', 'More') for n in range(40)]
    s.ctx.tables['More'].append(Column('Amount', 'double', 'More'))
    first_check = {'term': '0257', 'candidates': [{'table': CC, 'column': 'CC Number'}]}
    s.run([encode({'scope_checks': [first_check]})], text='分析 0257 的费用')
    message = latest(s.client, s.conv)
    checked = {(CC, 'CC Number')}
    for n in (1, 2):
        response = reply(s.client, s.conv, message, option=message['clarification']['scope_expansion']['option_id'],
                         supplement="优先查 'More'[Field 39]" if n == 1 else '')
        assert response.status_code == 200
        message = latest(s.client, s.conv)
        additional = {(r['table'], r['column']) for r in message['field_previews']}
        assert additional and checked.isdisjoint(additional) and len(s.reads) == n + 1
        if n == 1:
            assert len(additional) == 36 and ('More', 'Field 39') in additional
        checked.update(additional)
        assert '均未命中' in message['clarification']['context']
    assert message['clarification']['scope_expansion'] is None
    assert len(message['clarification']['options']) == 2 and '已没有其他可核对的字段' in message['content']
    assert ('More', 'Amount') not in checked and len(checked) == 51
    assert not s.amounts and len(s.provider.calls) == 1


def test_manual_definition_on_a_miss_does_not_trigger_the_expansion(case, monkeypatch):
    s = case
    scope = {'term': '0257', 'candidates': [{'table': CC, 'column': 'CC Number'}]}
    s.run([encode({'scope_checks': [scope]})], text='分析 0257 的费用')
    message = latest(s.client, s.conv)
    assert message['clarification']['scope_expansion']
    monkeypatch.setattr(s.app.state.settings, 'provider', lambda: Provider([clarify(COMPARISON_CARD)]))
    assert reply(s.client, s.conv, message, option='B', supplement='取当前法人范围').status_code == 200
    assert latest(s.client, s.conv)['clarification']['topic'] == COMPARISON_CARD['topic']
    assert len(s.reads) == 1 and not s.amounts


def test_expansion_keeps_the_search_position_after_evidence_expires_and_reports_incomplete_reads(case):
    s = case
    scope = {'term': '0257', 'candidates': [{'table': CC, 'column': 'CC Number'}]}
    s.run([encode({'scope_checks': [scope]})], text='分析 0257 的费用')
    first = latest(s.client, s.conv)
    s.app.state.db.execute('UPDATE field_observations SET created_at=? WHERE message_id=?',
                           ('2000-01-01T00:00:00+00:00', first['id']))
    s.transform = lambda rows: []
    events = send(s.client, s.conv, 'Search more fields', language='en', clarification_reply={
        'message_id': first['id'], 'option_id': first['clarification']['scope_expansion']['option_id']})
    card = next(e['clarification'] for e in events if e['type'] == 'clarification')
    assert 'did not complete' in card['context'] and 'absent' not in card['context']
    assert 'scope_binding' not in card and card['scope_expansion'] is None
    assert len(s.reads) == 2 and field_ref(CC, 'CC Number') not in s.reads[-1]
    assert not s.amounts and not s.app.state.semantics.bindings(s.conv['id'])


@pytest.mark.parametrize('case', [
    [Relationship(CC, 'Legal Entity', 'Dim_Plant', 'Company Code')],
    [Relationship(CC, 'CC Number', 'Dim_Plant', 'Company Code', cardinality='many-to-one')],
], indirect=True)
def test_related_filter_is_recommended_on_new_and_pending_cards_and_user_can_choose_the_other(case, monkeypatch):
    s = case
    fields = [(CC, 'Legal Entity'), ('Dim_Plant', 'Company Code')]
    for table, column in fields:
        s.values[field_ref(table, column)] = ['0257']
    scope = {'term': '0257', 'candidates': [{'table': t, 'column': c} for t, c in fields]}
    events = s.run([encode({'scope_checks': [scope]})], text='分析 0257 的费用')
    message = latest(s.client, s.conv)
    card = message['clarification']
    assert card == next(e['clarification'] for e in events if e['type'] == 'clarification')
    recommended = [o for o in card['options'] if o['recommendation']]
    assert len(recommended) == 1 and recommended[0]['id'] == 'B'
    assert CC in recommended[0]['recommendation'] and '0257' in recommended[0]['recommendation']
    assert not s.amounts and not s.app.state.semantics.bindings(s.conv['id']) and len(s.provider.calls) == 1

    db = s.app.state.db
    saved = json.loads(db.one('SELECT payload FROM message_clarifications WHERE message_id=?', (message['id'],))['payload'])
    saved['_field_sources'].pop('recommendation_version')
    for option in saved['options']:
        if s.ctx.relationships[0].cardinality:
            option['recommendation'] = ''  # Previous rule missed a relationship on another column.
        else:
            option.pop('recommendation')
    original = encode(saved)
    saved['_field_sources']['source'][1] = 'different snapshot'
    db.execute('UPDATE message_clarifications SET payload=? WHERE message_id=?', (encode(saved), message['id']))
    assert not any(o.get('recommendation') for o in latest(s.client, s.conv)['clarification']['options'])
    db.execute('UPDATE message_clarifications SET payload=? WHERE message_id=?', (original, message['id']))
    observed = message['field_previews'][0]
    missing = {**observed, 'profile': {**observed['profile'], 'values': []}}
    db.execute('UPDATE field_observations SET result=? WHERE id=?', (encode(missing), observed['id']))
    assert not any(o.get('recommendation') for o in latest(s.client, s.conv)['clarification']['options'])
    db.execute('UPDATE field_observations SET result=? WHERE id=?', (encode(observed), observed['id']))
    assert latest(s.client, s.conv)['clarification'] == card

    dax = f'EVALUATE SUMMARIZECOLUMNS(TREATAS({{"0257"}}, {field_ref(*fields[0])}), "Amount", 125)'
    monkeypatch.setattr(s.app.state.settings, 'provider', lambda: Provider([plan(dax), '125 [Q1]']))
    assert reply(s.client, s.conv, message, option='A').status_code == 200 and s.amounts == [dax]
    assert s.app.state.semantics.bindings(s.conv['id']) == [{'literal': '0257', 'table_name': CC, 'column_name': 'Legal Entity'}]
    answered = s.client.get(f"/api/conversations/{s.conv['id']}/messages").json()[1]['clarification']
    assert answered['answered'] and not any(o.get('recommendation') for o in answered['options'])


@pytest.mark.parametrize('relationship', [None, Relationship('Lines', 'Code', 'Codes', 'Code', is_active=False),
    Relationship('Lines', 'Code', 'Codes', 'Code', cross_filter='both'), Relationship('Lines', 'Other', 'Codes', 'Code')])
def test_field_names_and_ambiguous_relationships_cannot_recommend_an_option(relationship):
    choices = {k: {'table': t, 'column': 'Code', 'value': 'K501'} for k, t in [('A', 'Lines'), ('B', 'Codes')]}
    card = {'options': [{'id': key} for key in choices]}
    recommend_filter_option(card, 'K501', choices, [relationship] if relationship else [])
    assert not any(o['recommendation'] for o in card['options'])


def test_cost_center_attribute_on_one_side_filters_through_separate_key_and_overrides_only_weaker_evidence():
    choices = {'A': {'table': 'Fact_PE_Act', 'column': 'Cost Center', 'value': '44200'},
               'B': {'table': CC, 'column': 'CC Number', 'value': '44200'},
               'C': {'table': 'Notes', 'column': 'Code', 'value': '44200'}}
    rels = [Relationship(fact, 'Cost Center Key', CC, 'Cost Center Key', cardinality='many-to-one')
            for fact in ('Fact_PE_Act', 'Fact_PE_Budget', 'Fact_PE_FC')]
    card = {'options': [{'id': key} for key in choices] + [{'id': 'D'}]}
    recommend_filter_option(card, '44200', choices, rels)
    preferred = [o for o in card['options'] if o['recommendation']]
    assert len(preferred) == 1 and preferred[0]['id'] == 'B'
    assert all(term in preferred[0]['recommendation'] for term in ('一对多', '44200', 'Fact_PE_Act', '3 张关联表'))
    assert 'Notes' not in preferred[0]['recommendation']
    prior = [{'literal': '44200', 'table_name': 'Fact_PE_Act', 'column_name': 'Cost Center'}]
    recommend_filter_option(card, '44200', choices, rels, prior)
    assert [o['id'] for o in card['options'] if o['recommendation']] == ['A']
    choices['D'] = {'table': CC, 'column': 'Other Number', 'value': '44200'}
    recommend_filter_option(card, '44200', choices, rels)
    assert not any(o['recommendation'] for o in card['options'])


@pytest.mark.parametrize('relationship,expected', [
    (Relationship('Lines', 'FK', 'Lookup', 'PK', cardinality='many-to-one'), 'B'),
    (Relationship('Lines', 'FK', 'Lookup', 'PK', 'both', cardinality='many-to-one'), 'B'),
    (Relationship('Lookup', 'PK', 'Lines', 'FK', 'both', cardinality='one-to-many'), 'B'),
    (Relationship('Lookup', 'PK', 'Lines', 'FK', 'single', cardinality='one-to-many'), None),
    (Relationship('Lines', 'FK', 'Lookup', 'PK', is_active=False, cardinality='many-to-one'), None),
    (Relationship('Lines', 'FK', 'Lookup', 'PK', cardinality='many-to-many'), None),
    (Relationship('Lines', 'FK', 'Lookup', 'PK', cardinality='one-to-one'), None),
    (Relationship('Lines', 'FK', 'Lookup', 'PK'), None),
])
def test_recommendation_observes_cardinality_and_filter_direction(relationship, expected):
    choices = {k: {'table': t, 'column': 'Number', 'value': '0442'} for k, t in [('A', 'Lines'), ('B', 'Lookup')]}
    card = {'options': [{'id': key} for key in choices]}
    with language_scope('en'):
        recommend_filter_option(card, '0442', choices, [relationship])
    assert [o['id'] for o in card['options'] if o['recommendation']] == ([expected] if expected else [])
    if expected:
        assert 'one side' in card['options'][1]['recommendation'] and '0442' in card['options'][1]['recommendation']


def test_one_side_chains_reach_detail_rows_and_equally_plausible_dimensions_tie():
    choices = {k: {'table': t, 'column': 'Code', 'value': '0442'} for k, t in
               [('A', 'Lines'), ('B', 'Region'), ('C', 'Centers')]}
    card = {'options': [{'id': key} for key in choices]}
    rels = [Relationship('Lines', 'CenterKey', 'Centers', 'Key', cardinality='many-to-one'),
            Relationship('Centers', 'RegionKey', 'Region', 'Key', cardinality='many-to-one')]
    recommend_filter_option(card, '0442', choices, rels)
    assert [o['id'] for o in card['options'] if o['recommendation']] == ['B']
    rels[1] = Relationship('Lines', 'RegionKey', 'Region', 'Key', cardinality='many-to-one')
    recommend_filter_option(card, '0442', choices, rels)
    assert not any(o['recommendation'] for o in card['options'])


def test_recommendation_uses_only_confirmed_definitions_for_this_value():
    choices = {k: {'table': t, 'column': 'Code', 'value': 'K501'} for k, t in [('A', 'Lines'), ('B', 'Codes')]}
    card = {'options': [{'id': key} for key in choices]}
    rels = [Relationship('Lines', 'Code', 'Codes', 'Code')]
    prior = [{'literal': 'K505', 'table_name': 'Lines', 'column_name': 'Code'}]
    rels.append(Relationship('Budget', 'Code', 'Codes', 'Code'))
    entry = {'id': 'lines-code', 'kind': 'column', 'table': 'Lines', 'name': 'Code'}
    rule = {'kind': 'term', 'scope': 'model', 'state': 'candidate', 'title': 'K501', 'aliases': [],
            'filters': [{'object_id': entry['id'], 'values': ['K501']}]}
    dictionary = {'entries': [entry], 'business_dictionary': {'items': [rule]}}
    recommend_filter_option(card, 'K501', choices, rels, prior, dictionary)
    assert not card['options'][0]['recommendation']
    assert 'Lines' in card['options'][1]['recommendation'] and '2 张关联表' in card['options'][1]['recommendation']
    rule['state'] = 'confirmed'
    recommend_filter_option(card, 'K501', choices, rels, prior, dictionary)
    assert '业务词典' in card['options'][0]['recommendation'] and not card['options'][1]['recommendation']
    prior[0].update(literal='K501', table_name='Codes')
    recommend_filter_option(card, 'K501', choices, rels, prior, dictionary)
    assert not any(o['recommendation'] for o in card['options'])


def test_explicit_field_for_this_value_precedes_relationship_advice_and_shared_names_stay_ambiguous():
    choices = {k: {'table': t, 'column': 'Code', 'value': 'K501'} for k, t in [('A', 'Lines'), ('B', 'Codes')]}
    card = {'options': [{'id': key} for key in choices]}
    rels = [Relationship('Lines', 'Code', 'Codes', 'Code')]
    recommend_filter_option(card, 'K501', choices, rels, user_text="""按 'Lines'[Code] = "K501" 汇总""")
    assert '问题中' in card['options'][0]['recommendation'] and not card['options'][1]['recommendation']
    with language_scope('en'):
        recommend_filter_option(card, 'K501', choices, rels, user_text='Code K501')
    assert not card['options'][0]['recommendation'] and 'limits Lines' in card['options'][1]['recommendation']


def test_only_full_literal_match_is_recommended_over_a_longer_value():
    choices = {'A': {'table': 'Codes', 'column': 'Category', 'value': 'Travel expenses'},
               'B': {'table': 'Codes', 'column': 'Subcategory', 'value': 'Travel'}}
    card = {'options': [{'id': key} for key in choices]}
    recommend_filter_option(card, 'travel', choices, [])
    assert not card['options'][0]['recommendation'] and '完整匹配' in card['options'][1]['recommendation']
    choices['B']['value'] = 'Travel by train'
    recommend_filter_option(card, 'travel', choices, [])
    assert not any(o['recommendation'] for o in card['options'])


def test_resumed_plan_can_repeat_the_selected_reference_without_another_read_or_retry(case, monkeypatch):
    s = case
    s.values[field_ref(CC, 'CC Number')].append('0887')
    s.run([encode({'scope_checks': [ORG, CATEGORY]})])
    msg = latest(s.client, s.conv)
    choice = msg['clarification']['scope_binding']['choices']['A']
    assert (choice['field'], choice['column']) == ('F1', 'CC Number')
    dax = BUSINESS_DAX.replace('[Legal Entity]', '[CC Number]')
    query = json.loads(plan(dax))
    query['scope_resolutions'] = [{'field': 'F1', 'value': '0887', 'basis': '用户已选成本中心'}]
    provider = Provider([encode(query), '125 [Q1]'])
    monkeypatch.setattr(s.app.state.settings, 'provider', lambda: provider)

    events = [json.loads(line) for line in reply(s.client, s.conv, msg).text.splitlines()]
    assert events[-1]['type'] == 'done' and s.amounts == [dax]
    assert len(s.reads) == 1 and len(provider.calls) == 2
    system, turns = provider.calls[0]
    assert encode({'table': CC, 'column': 'CC Number', 'value': '0887'}) in system
    assert 'F1' not in turns[-1].content and 'CC Number' in turns[-1].content
    assert not latest(s.client, s.conv)['field_previews']


@pytest.mark.parametrize('mismatch', ['unselected_field', 'wrong_value', 'wrong_query', 'numeric_filter', 'expired', 'supplement'])
def test_other_references_require_correction_before_executing_a_resumed_query(case, monkeypatch, mismatch):
    s = case
    s.values[field_ref(CC, 'CC Number')].append('0887')
    s.run([encode({'scope_checks': [ORG]})])
    msg = latest(s.client, s.conv)
    if mismatch == 'expired':
        s.app.state.db.execute('UPDATE field_observations SET created_at=? WHERE message_id=?',
                               ('2000-01-01T00:00:00+00:00', msg['id']))
    dax = BUSINESS_DAX.replace('[Legal Entity]', '[CC Number]')
    invalid = json.loads(plan(BUSINESS_DAX if mismatch == 'wrong_query' else dax))
    if mismatch == 'numeric_filter':
        invalid['queries'][0]['dax'] = dax.replace('"0887"', '0887')
    invalid['scope_resolutions'] = [{'field': 'F2' if mismatch == 'unselected_field' else 'F1',
                                     'value': '887' if mismatch == 'wrong_value' else '0887', 'basis': '已确认'}]
    provider = Provider([encode(invalid), plan(dax), '125 [Q1]'])
    monkeypatch.setattr(s.app.state.settings, 'provider', lambda: provider)

    events = [json.loads(line) for line in reply(s.client, s.conv, msg,
              supplement='只看本期' if mismatch == 'supplement' else '').text.splitlines()]
    assert events[-1]['type'] == 'done' and s.amounts == [dax]
    assert len(provider.calls) == 3
    assert '省略这项 scope_resolutions' in provider.calls[1][1][-1].content


def test_repeated_unverified_reference_reports_missing_evidence_and_runs_no_query(case):
    query = json.loads(plan(BUSINESS_DAX))
    query['scope_resolutions'] = [{'field': 'F1', 'value': '0887', 'basis': '沿用之前的编号'}]
    events = case.run([encode(query)] * 3)
    assert events[-1] == {'type': 'done', 'partial': True} and not case.amounts
    message = latest(case.client, case.conv)
    assert '本轮没有字段核对记录' in message['content'] and message['analysis_resume']
    assert '格式不符合要求' not in message['content']


def test_new_field_check_owns_its_label_after_confirmation(case, monkeypatch):
    s = case
    s.values[field_ref(CC, 'CC Number')].append('0887')
    s.run([encode({'scope_checks': [ORG]})])
    msg = latest(s.client, s.conv)
    assert msg['clarification']['scope_binding']['choices']['A']['field'] == 'F1'
    dax = BUSINESS_DAX.replace('[Legal Entity]', '[CC Number]')
    query = json.loads(plan(dax))
    query['scope_resolutions'] = [{'field': 'F1', 'value': '0887', 'basis': '之前选中的成本中心'}]
    new_check = {'term': 'overhead', 'candidates': [{'table': CE, 'column': 'Class 2'}]}
    provider = Provider([encode({'scope_checks': [new_check]}), encode(query), plan(dax), '125 [Q1]'])
    monkeypatch.setattr(s.app.state.settings, 'provider', lambda: provider)

    events = [json.loads(line) for line in reply(s.client, s.conv, msg).text.splitlines()]
    assert events[-1]['type'] == 'done' and s.amounts == [dax]
    assert '省略这项 scope_resolutions' in provider.calls[2][1][-1].content
    first = latest(s.client, s.conv)['field_previews'][0]
    assert first['label'] == 'F1' and first['table'] == CE


def test_0257_card_follows_the_eight_field_results_without_another_model_call(case):
    s = case
    s.values[field_ref(CC, 'Legal Entity')].append('0257')
    s.values[field_ref('Dim_Plant', 'Company Code')] = ['0257']
    org = {'term': '0257', 'candidates': [{'table': t, 'column': c} for t, c in
           [(CC, 'CC Number'), (CC, 'Legal Entity'), ('Dim_Plant', 'Company Code'), (CC, 'CC Cluster Number')]]}
    overhead = {'term': 'overhead', 'candidates': [{'table': CE, 'column': c}
                for c in ['Class 1', 'Class 2', 'CE Category', 'Class 3I']]}
    events = s.run([encode({'scope_checks': [org, overhead]})], text='2026 年 0257的overhead和去年对比是什么情况')
    kinds = [e['type'] for e in events]
    assert kinds[kinds.index('field_previews') + 1] == 'clarification' and kinds[-1] == 'done'
    assert len(s.provider.calls) == len(s.reads) == 1 and not s.amounts
    saved = latest(s.client, s.conv)
    assert len(saved['field_previews']) == 8
    card = saved['clarification']
    assert '0257' in card['question'] and 'overhead' not in card['question'].lower()
    assert {c['field']: c['column'] for c in card['scope_binding']['choices'].values()} == {
        'F3': 'Legal Entity', 'F5': 'Company Code'}
    assert 'Overhead' not in card['context']


@pytest.mark.parametrize('source', ['user', 'alias', 'binding', 'dictionary', 'description', 'measure'])
def test_multiple_exact_hits_still_use_existing_evidence_to_resolve_scope(case, source):
    s = case
    s.values[field_ref(CC, 'CC Number')].append('0887')
    question = '分析 0887 的 overhead'
    dax = BUSINESS_DAX
    dictionary = s.app.state.semantics.get(s.model['id'])
    entry = next(e for e in dictionary['entries'] if e['kind'] == 'column' and e['name'] == 'Legal Entity')
    basis = ''
    if source == 'user':
        question = '分析 Legal Entity 0887 的 overhead'
    elif source == 'alias':
        entry.update(state='confirmed', aliases=['法人编号'])
        question = '分析法人编号 0887 的 overhead'
    elif source == 'binding':
        s.app.state.db.execute('INSERT INTO conversation_bindings VALUES (?,?,?,?,?)',
                               (s.conv['id'], '0887', CC, 'Legal Entity', now()))
    elif source == 'dictionary':
        dictionary['business_dictionary']['items'] = [{'id': 'org', 'kind': 'term', 'scope': 'model',
            'state': 'confirmed', 'title': '0887', 'aliases': [], 'topic': '', 'targets': [], 'scope_object_ids': [],
            'filters': [{'object_id': entry['id'], 'operator': 'eq', 'values': ['0887']}]}]
    elif source == 'description':
        basis = '运营口径中 0887 指本字段的法人实体'
        entry['facts']['description'] = basis
    else:
        measure = Measure('运营金额', CC, f'CALCULATE([Amount], {field_ref(CC, "Legal Entity")} = "0887")')
        s.ctx.measures.append(measure)
        dax = 'EVALUATE ROW("Amount", [运营金额])'
    s.app.state.semantics._store(s.model['id'], dictionary)
    query = json.loads(plan(dax))
    if basis:
        query['scope_resolutions'] = [{'field': 'F2', 'value': '0887', 'basis': basis}]
    s.run([encode({'scope_checks': [ORG]}), encode(query), '125 [Q1]'], text=question)
    assert s.amounts == [dax] and not latest(s.client, s.conv)['clarification']
    assert any(r.get('adopted_value') == '0887' and r['column'] == 'Legal Entity'
               for r in latest(s.client, s.conv)['field_previews'])


def test_ambiguous_followup_releases_the_card_with_earlier_query_results(case):
    s = case
    s.values[field_ref(CC, 'CC Number')].append('0887')
    first = json.loads(plan())
    first['needs_more'] = True
    events = s.run([encode(first), encode({'scope_checks': [ORG, CATEGORY]})])
    msg = latest(s.client, s.conv)
    assert events[-1]['type'] == 'done' and len(s.provider.calls) == 2
    assert '0887' in msg['clarification']['question'] and '[Q1]' in msg['content']
    assert len(msg['analysis']) == len(s.amounts) == 1 and msg['analysis'][0]['ok']


def test_immediate_card_only_asks_about_the_unresolved_term(case):
    s = case
    s.values[field_ref(CC, 'CC Number')].append('0887')
    s.values[field_ref(CE, 'Class 1')] = ['Overhead']
    s.run([encode({'scope_checks': [ORG, CATEGORY]})], text='对比 Legal Entity 0887 的 overhead')
    card = latest(s.client, s.conv)['clarification']
    assert len(s.provider.calls) == 1 and not s.amounts
    assert 'overhead' in card['question'] and '0887' not in card['question']
    assert {c['column'] for c in card['scope_binding']['choices'].values()} == {'Class 1', 'Class 2'}


@pytest.mark.parametrize('situation', ['alias', 'partial', 'inferred'])
def test_scope_checks_requiring_interpretation_keep_the_planning_step(case, situation):
    s = case
    s.values[field_ref(CE, 'Class 1')] = ['Overhead']
    category = CATEGORY
    text = '分析 overhead'
    if situation == 'alias':
        category = {**CATEGORY, 'term': '场地费用', 'aliases': ['overhead']}
        text = '分析场地费用'
    elif situation == 'partial':
        # Class 3I failed, two other columns genuinely matched.
        s.transform = lambda rows: [row for row in rows if row['[__index]'] != 0]
    else:
        text = '分析费用'
    events = s.run([encode({'scope_checks': [category]}), clarify(COMPARISON_CARD)], text=text)
    assert len(s.provider.calls) == 2 and len(s.reads) == 1 and events[-1]['type'] == 'done'
    assert latest(s.client, s.conv)['clarification']['topic'] == COMPARISON_CARD['topic']


ACTIVE_CHECK = {'table': CC, 'column': 'Active', 'search_terms': ['Yes', 'Y', 'Active']}
ACTIVE_DAX = BUSINESS_DAX.replace('"Amount",', '''FILTER(ALL('Dim_Cost Center'[Active]), 'Dim_Cost Center'[Active] = "Yes"), "Amount",''')
COMPARISON_CARD = {'topic': '对比方式', 'question': '选择哪种对比方式？',
                   'options': [{'label': '同比', 'value': '与上年同期对比'}, {'label': '环比', 'value': '与上期对比'}]}


def active_preview(monkeypatch, case, **overrides):
    calls = []
    def preview(model_id, body, *, search_terms, automatic):
        calls.append((body.column, search_terms))
        return {**profile(), 'table': body.table, 'column': body.column, 'search_terms': search_terms,
                'values': [{'value': 'Yes', 'count': 5}], 'samples': [], 'checked_at': now(), **overrides}
    monkeypatch.setattr(case.app.state.chat.analysis.fields, 'preview', preview)
    return calls


def test_clarification_resumes_with_verified_active_filter_and_still_asks_about_0887(case, monkeypatch):
    s = case
    reads = active_preview(monkeypatch, s)
    s.values[field_ref(CC, 'CC Number')].append('0887')
    s.run([encode({'field_checks': [ACTIVE_CHECK]}), encode({'scope_checks': [ORG, CATEGORY]})])
    first = latest(s.client, s.conv)
    assert '0887' in first['clarification']['question'] and 'Active' not in first['clarification']['question']
    assert first['field_previews'][0]['column'] == 'Active' and first['field_previews'][0]['profile']['values'][0]['value'] == 'Yes'

    resumed = Provider([plan(ACTIVE_DAX), '125 [Q1]'])
    monkeypatch.setattr(s.app.state.settings, 'provider', lambda: resumed)
    response = reply(s.client, s.conv, first, option='B')
    events = [json.loads(line) for line in response.text.splitlines()]
    assert events[-1]['type'] == 'done' and s.amounts == [ACTIVE_DAX]
    assert reads == [('Active', ['Yes', 'Y', 'Active'])] and len(s.reads) == 1
    assert len(resumed.calls) == 2 and any('沿用口径确认前' in e.get('text', '') for e in events)
    assert any('"Active"' in m.content and '"Yes"' in m.content for m in resumed.calls[0][1])
    assert not latest(s.client, s.conv)['field_previews'] and not any(e['type'] == 'field_previews' for e in events)
    assert s.app.state.semantics.bindings(s.conv['id'])[0]['column_name'] == 'Legal Entity'


@pytest.mark.parametrize('request_profile', [False, True])
def test_exact_probe_also_covers_a_resumed_equality_but_not_a_column_profile(case, monkeypatch, request_profile):
    s = case
    reads = active_preview(monkeypatch, s)
    s.values[field_ref(CC, 'CC Number')].append('0887')
    s.values[field_ref(CC, 'Active')] = ['Yes']
    active = {'term': 'Yes', 'candidates': [{'table': CC, 'column': 'Active'}]}
    s.run([encode({'scope_checks': [ORG, active, CATEGORY]}), plan(ACTIVE_DAX)])
    first = latest(s.client, s.conv)
    assert first['clarification'] and not reads
    profile_request = encode({'field_checks': [{'table': CC, 'column': 'Active'}]})
    resumed = Provider(([profile_request] if request_profile else []) + [plan(ACTIVE_DAX), '125 [Q1]'])
    monkeypatch.setattr(s.app.state.settings, 'provider', lambda: resumed)
    reply(s.client, s.conv, first, option='B')
    assert reads == ([('Active', [])] if request_profile else [])
    assert len(s.reads) == 1 and s.amounts == [ACTIVE_DAX]
    assert len(latest(s.client, s.conv)['field_previews']) == int(request_profile)


@pytest.mark.parametrize('change', ['new_value', 'different_column', 'truncated', 'miss', 'engine', 'expired', 'new_question'])
def test_uncovered_filter_still_reads_desktop_after_clarification(case, monkeypatch, change):
    s = case
    overrides = {'truncated': True} if change == 'truncated' else {}
    if change == 'miss':
        overrides.update(values=[], samples=[{'value': 'Yes'}])
    reads = active_preview(monkeypatch, s, **overrides)
    s.run([encode({'field_checks': [ACTIVE_CHECK]}), clarify(COMPARISON_CARD)])
    first = latest(s.client, s.conv)
    assert first['clarification']['topic'] == '对比方式'
    if change == 'engine':
        s.model['report']['engine_pid'] = 100
    if change == 'expired':
        s.app.state.db.execute('UPDATE field_observations SET created_at=? WHERE message_id=?',
                               ('2000-01-01T00:00:00+00:00', first['id']))
    dax = ACTIVE_DAX.replace('"Yes"', '"No"') if change == 'new_value' else ACTIVE_DAX
    if change == 'different_column':
        dax = dax.replace('[Active]', '[Name]')
    resumed = Provider([plan(dax), plan(dax), '125 [Q1]'])
    monkeypatch.setattr(s.app.state.settings, 'provider', lambda: resumed)
    if change == 'new_question':
        send(s.client, s.conv, '重新分析实际金额')
    else:
        assert reply(s.client, s.conv, first).status_code == 200
    assert len(reads) == 2 and s.amounts == [dax]
    records = latest(s.client, s.conv)['field_previews']
    assert len([r for r in records if not r.get('scope_term')]) == 1
    assert {r['scope_term'].casefold() for r in records if r.get('scope_term')} == (
        set() if change == 'new_question' else {'0887', 'overhead'})


def test_successive_cards_keep_original_evidence_and_covered_field_searches(case, monkeypatch):
    s = case
    reads = active_preview(monkeypatch, s)
    s.run([encode({'field_checks': [ACTIVE_CHECK]}), encode({'scope_checks': [ORG, CATEGORY]}), clarify(COMPARISON_CARD)])
    first = latest(s.client, s.conv)
    second = Provider([clarify({'topic': '期间', 'question': '采用哪个期间？',
                                'options': [{'label': '本期', 'value': '采用本期'}, {'label': '上期', 'value': '采用上期'}]})])
    monkeypatch.setattr(s.app.state.settings, 'provider', lambda: second)
    reply(s.client, s.conv, first)
    next_card = latest(s.client, s.conv)
    resumed = Provider([encode({'field_checks': [{**ACTIVE_CHECK, 'search_terms': ['Yes']}]}), plan(ACTIVE_DAX), '125 [Q1]'])
    monkeypatch.setattr(s.app.state.settings, 'provider', lambda: resumed)
    reply(s.client, s.conv, next_card)
    assert len(reads) == 1 and s.amounts == [ACTIVE_DAX]
    assert 'prior_field_profiles' in resumed.calls[1][1][-1].content and 'matched_distinct_count' in resumed.calls[1][1][-1].content
    assert not latest(s.client, s.conv)['field_previews']


@pytest.mark.parametrize('legacy,latest_profile', [(True, 'same'), (True, 'missing'), (True, 'newer'), (False, 'newer')])
def test_resume_checks_provenance_of_the_original_field_read(case, monkeypatch, legacy, latest_profile):
    s = case
    reads = active_preview(monkeypatch, s)
    s.run([encode({'field_checks': [ACTIVE_CHECK]}), clarify(COMPARISON_CARD)])
    first = latest(s.client, s.conv)
    if legacy:
        # Old cards have no server-side list of source observations.
        s.app.state.db.execute('UPDATE message_clarifications SET payload=? WHERE message_id=?',
                               (encode(first['clarification']), first['id']))
    if latest_profile != 'missing':
        p = dict(first['field_previews'][0]['profile'])
        if latest_profile == 'newer':
            p.update(checked_at=now(), values=[{'value': 'No', 'count': 5}])
        s.app.state.semantics.values.remember(s.model, p)
    reuse = latest_profile == 'same'
    resumed = Provider(([plan(ACTIVE_DAX)] if reuse else [plan(ACTIVE_DAX)] * 2) + ['125 [Q1]'])
    monkeypatch.setattr(s.app.state.settings, 'provider', lambda: resumed)
    reply(s.client, s.conv, first)
    assert s.amounts == [ACTIVE_DAX] and len(reads) == (1 if reuse else 2)


def test_ambiguous_selection_requires_an_existing_source(case):
    s = case
    s.values[field_ref(CC,'CC Number')].append('0887')
    query = json.loads(plan(BUSINESS_DAX))
    query['scope_resolutions'] = [{'field':'F2','value':'0887','basis':'通常应该是法人'}]
    s.run([encode({'scope_checks':[ORG]}), encode(query)], text='分析 CC Number 0887')
    assert len(s.provider.calls)==2 and not s.amounts and latest(s.client,s.conv)['clarification']
    query['scope_resolutions'][0]['basis']='Legal Entity 0887'
    s.run([encode({'scope_checks':[ORG]}),encode(query),'125 [Q1]'],text='分析 Legal Entity 0887')
    assert s.amounts == [BUSINESS_DAX]


def test_ai_requested_field_choice_uses_verified_options(case):
    s=case
    s.values[field_ref(CC,'CC Number')].append('0887')
    ask={'topic':'字段归属','question':'请选择 0887 的归属？','options':[
        {'label':'模型猜测一','value':'猜测一'},{'label':'模型猜测二','value':'猜测二'}]}
    s.run([encode({'scope_checks':[ORG, CATEGORY]}),encode({'clarification':ask})],text='请核对 Legal Entity 0887 的 overhead')
    card=latest(s.client,s.conv)['clarification']
    assert len(s.reads)==1 and len(s.provider.calls)==2 and not s.amounts
    assert len(card['scope_binding']['choices'])==2 and '猜测' not in encode(card)
    assert 'Overhead' not in card['context']


def test_targeted_contains_lookup_can_resolve_a_term_after_an_exact_miss(case, monkeypatch):
    s=case
    s.values.clear()
    details=profile()
    details.update(values=[{'value':'Overhead Services','count':1,'value_truncated':False}],
                   search_terms=['overhead'],truncated=False)
    monkeypatch.setattr(s.app.state.chat.analysis.fields,'preview',lambda *a,**k:details)
    fuzzy={'field_checks':[{'table':CE,'column':'Class 2','related_term':'overhead','search_terms':['overhead']}]}
    dax=BUSINESS_DAX.replace('"Overhead"','"Overhead Services"')
    s.run([encode({'scope_checks':[CATEGORY]}),encode(fuzzy),plan(dax),'125 [Q1]'],text='分析 Class 2 的 overhead')
    records=latest(s.client,s.conv)['field_previews']
    assert len(s.reads)==1 and s.amounts==[dax] and records[-1]['adopted_value']=='Overhead Services'


@pytest.mark.parametrize('switch_to_exact', [True, False])
def test_repeated_legacy_misses_get_a_targeted_batch_or_a_single_question(case, monkeypatch, switch_to_exact):
    s=case
    reads=[]
    def miss(model,body,**kwargs):
        reads.append(body.column)
        p=profile()
        p.update(values=[],truncated=False,search_terms=['0887'])
        p['statistics']['matched_distinct_count']=0
        return p
    monkeypatch.setattr(s.app.state.chat.analysis.fields,'preview',miss)
    def search(column):
        return encode({'field_checks':[{'table':CC,'column':column,'search_terms':['0887']}]})
    replies=[search('City'),search('Name'),search('CC Number')]
    replies+=([encode({'scope_checks':[ORG,CATEGORY]}),plan(BUSINESS_DAX),'125 [Q1]'] if switch_to_exact else [search('CC Number')])
    s.run(replies)
    assert reads==['City','Name'] and '连续两批未命中' in s.provider.calls[3][1][-1].content
    if switch_to_exact:
        assert len(s.reads)==1 and s.amounts==[BUSINESS_DAX]
    else:
        assert not s.reads and not s.amounts and '0887' in latest(s.client,s.conv)['clarification']['question']


def test_missing_row_is_an_error_and_other_terms_keep_their_real_hits(case):
    s = case
    s.transform=lambda rows: [r for r in rows if r['[__index]']!=0]
    s.run([encode({'scope_checks':[ORG, CATEGORY]}), plan(BUSINESS_DAX)])
    msg=latest(s.client,s.conv)
    assert not s.amounts and msg['clarification'] and '0887' in msg['clarification']['question']
    assert not msg['field_previews'][0]['ok']
    assert any(r['ok'] and r['column']=='Class 2' and r['profile']['values'] for r in msg['field_previews'])


def test_duplicate_miss_stops_without_another_physical_read(case):
    s=case
    by_name={'scope_checks':[{'term':'Unknown','candidates':[{'table':CC,'column':'Name'}]}]}
    s.run([encode(by_name),encode(by_name)])
    assert len(s.reads)==1 and len(s.provider.calls)==2 and not s.amounts
    card=latest(s.client,s.conv)['clarification']
    assert 'Unknown' in card['question'] and '0887' not in encode(card)


@pytest.mark.parametrize('wrong', [BUSINESS_DAX.replace('"0887"','"887"'),
                                   BUSINESS_DAX.replace('[Class 2]','[Class 3I]')])
def test_wrong_known_field_or_changed_code_is_fixed_before_querying(case, wrong):
    s=case
    s.run([encode({'scope_checks':[ORG, CATEGORY]}),plan(wrong),plan(BUSINESS_DAX),'125 [Q1]'])
    assert s.amounts==[BUSINESS_DAX] and len(s.reads)==1
    assert '筛选不一致' in s.provider.calls[2][1][-1].content


def test_a_confirmed_report_filter_adds_the_correct_field_and_actual_spelling(case):
    s=case
    dictionary=s.app.state.semantics.get(s.model['id'])
    target=next(e['id'] for e in dictionary['entries'] if e['name']=='Class 2' and e['kind']=='column')
    dictionary['business_dictionary']['items']=[{'id':'meaning','kind':'term','scope':'model','title':'间接费',
        'state':'confirmed','aliases':[],'topic':'','targets':[],'scope_object_ids':[],
        'filters':[{'object_id':target,'operator':'eq','values':['Overhead']}]}]
    s.app.state.semantics._store(s.model['id'],dictionary)
    s.run([encode({'scope_checks':[{'term':'间接费','candidates':[{'table':CC,'column':'Name'}]}]}),
           plan(BUSINESS_DAX),'125 [Q1]'],text='分析间接费')
    records=latest(s.client,s.conv)['field_previews']
    assert s.amounts==[BUSINESS_DAX] and records[0]['column']=='Class 2' and records[0]['adopted_value']=='Overhead'


def test_two_unproductive_batches_stop_only_the_outstanding_term(case):
    s=case
    probes=[{'term':'unknown','candidates':[{'table':CC,'column':c}]} for c in ('City','Name','CC Number')]
    s.run([encode({'scope_checks':[probes[0], CATEGORY]}),
           encode({'scope_checks':[probes[1]]}),encode({'scope_checks':[probes[2]]})])
    assert len(s.reads)==2 and not s.amounts
    card=latest(s.client,s.conv)['clarification']
    assert 'unknown' in card['question'] and 'Overhead' not in card['context']


def test_previous_hits_are_checked_again_and_an_exact_miss_drops_the_hint(case):
    s=case
    s.run([encode({'scope_checks':[CATEGORY]}),plan(BUSINESS_DAX),'125 [Q1]'],text='分析 overhead 的费用')
    evidence=s.app.state.semantics.values
    assert evidence.preview_hints(s.model,'overhead')=={(CE,'Class 2')}
    assert not evidence.preview_hints({**s.model,'fingerprint':'changed'},'overhead')
    s.values.clear()
    attempt={'scope_checks':[{'term':'overhead','candidates':[{'table':CC,'column':'Name'}]}]}
    s.run([encode(attempt),encode(attempt)])
    assert len(s.reads)==2 and field_ref(CE,'Class 2') in s.reads[-1]
    assert not evidence.preview_hints(s.model,'overhead') and latest(s.client,s.conv)['clarification']


def test_explicit_scope_can_produce_an_empty_result(case):
    s=case
    s.values.clear()
    s.run([encode({'scope_checks':[ORG]}),plan(BUSINESS_DAX),'本次筛选无匹配结果。[Q1]'],text='检查 Legal Entity 0887')
    assert s.amounts==[BUSINESS_DAX] and not latest(s.client,s.conv)['clarification']
    assert all(not r['profile']['values'] and 'adopted_value' not in r for r in latest(s.client,s.conv)['field_previews'])


@pytest.mark.parametrize('error', [GenerationCancelled(), HTTPException(504,'等待查询超时')])
def test_cancel_or_timeout_stops_the_batch_without_treating_failure_as_an_empty_field(case,monkeypatch,error):
    s=case
    def fail(*args):raise error
    monkeypatch.setattr('backend.analysis_fields.read_scope_batch',fail)
    events=s.run([encode({'scope_checks':[ORG, CATEGORY]})])
    assert not s.amounts and len(s.provider.calls)==1
    msg=latest(s.client,s.conv)
    if isinstance(error,GenerationCancelled):
        assert msg['status']=='cancelled' and not msg['field_previews'] and not msg['clarification']
    else:
        assert events[-1]['type']=='done' and '超时' in msg['clarification']['context']
        assert all(not r['ok'] and r['profile'] is None for r in msg['field_previews'])


@pytest.mark.parametrize('outcome', ['unique', 'ambiguous', 'missing'])
def test_all_candidates_across_physical_reads_are_considered_before_deciding(case, outcome):
    s=case
    terms=['北区','西区','东区','南区','集团','配送','批发','海运']
    columns=['Name','Legal Entity','City','CC Number','Active']
    candidates=[{'table':CC,'column':c,'basis':'字段名称及与报表度量的关系'} for c in columns]
    groups=[{'term':term,'candidates':candidates} for term in terms]
    s.values[field_ref(CC,'Name')]=terms[:7] if outcome!='ambiguous' else terms
    s.values[field_ref(CC,'Active')]=[] if outcome=='missing' else ['海运']
    replies=[encode({'scope_checks':groups})]
    if outcome=='unique':
        replies.extend([plan(BUSINESS_DAX),'125 [Q1]'])
    s.run(replies,text='分析'+'、'.join(terms))
    msg=latest(s.client,s.conv)
    records=msg['field_previews']
    assert len(records)==40 and len(s.reads)==2 and {r['round'] for r in records}=={1}
    assert records[-1]['label']=='F40' and records[-1]['column']=='Active'
    assert all(sum(r['scope_term']==term for r in records)==5 for term in terms)
    assert all(r['ok'] for r in records)
    if outcome=='unique':
        assert s.amounts==[BUSINESS_DAX] and not msg['clarification']
        feedback=json.loads(s.provider.calls[1][1][-1].content.split('\n',1)[1])
        assert feedback['scope_evidence'][-1]['matches'][0]['field']=='F40'
    else:
        assert not s.amounts and len(s.provider.calls)==1
        card=msg['clarification']
        assert '海运' in card['question']
        if outcome=='ambiguous':
            assert {c['field'] for c in card['scope_binding']['choices'].values()}=={'F8','F40'}
        else:
            assert '5 个候选字段' in card['context'] and 'scope_binding' not in card


CENTERS = '46000 46211 46221 46243 46281 46251 46261 46300'.split()
CENTER_QUESTION = '2025 年 0257 成本中心 ' + ' '.join(CENTERS) + ' 不包含K812的 overhead费用是多少'


@pytest.mark.parametrize('lookup', [True, False])
def test_each_listed_value_is_read_and_omitted_filters_are_restored_before_execution(case, lookup):
    s=case
    s.values[field_ref(CC,'CC Number')]=CENTERS
    s.values[field_ref(CC,'Legal Entity')]=['0257']
    s.values[field_ref(CE,'CE Category')]=['K812']
    groups=[{**ORG,'term':'0257'},{'term':CENTERS[0],'members':CENTERS[:2],
            'candidates':[{'table':CC,'column':'CC Number'}]},
            {'term':'K812','candidates':[{'table':CE,'column':'CE Category'}]},CATEGORY]
    def dax(members):
        return ('EVALUATE SUMMARIZECOLUMNS(TREATAS({"0257"}, '+field_ref(CC,'Legal Entity')+'), '
                +'TREATAS({'+','.join(json.dumps(v) for v in members)+'}, '+field_ref(CC,'CC Number')+'), '
                +'TREATAS({"Overhead"}, '+field_ref(CE,'Class 2')+'), FILTER(ALL('+field_ref(CE,'CE Category')
                +'), '+field_ref(CE,'CE Category')+' <> "K812"), "Year", 2025, "Amount", 125)')
    incomplete=dax(CENTERS[:1])
    if not lookup:
        incomplete=incomplete.replace('"0257"','"0258"').replace('"K812"','"K811"')
    s.run(([encode({'scope_checks':groups})] if lookup else [])+
          [plan(incomplete),plan(dax(CENTERS)),'125 [Q1]'],text=CENTER_QUESTION)
    assert s.amounts==[dax(CENTERS)]
    assert len(s.reads)==1
    assert all(v in ''.join(s.reads) for v in CENTERS)
    assert all(v in s.provider.calls[-2][1][-1].content for v in CENTERS[1:])
    if not lookup:
        assert all(v in s.provider.calls[-2][1][-1].content for v in ('0257','K812'))
    records=latest(s.client,s.conv)['field_previews']
    assert {r['scope_term'] for r in records}.issuperset(CENTERS)
    assert all('scope_members' not in r for r in records)


def test_legacy_members_become_independent_originals_and_do_not_invent_values_or_group_amounts():
    assert not identifier_lists('2024、2025 年金额 100,000 元')
    text='编码 A101 A102 A103 A104'
    scopes=[ScopeCheck(term='A101', members=['A102','A999'],candidates=ORG['candidates']),
            ScopeCheck(term='A103', members=['A104'],candidates=ORG['candidates'])]
    checks=independent_scope_checks(scopes,text,identifier_lists(text))
    assert {c.term for c in checks}=={'A101','A102','A103','A104'}
    assert all(not c.members for c in checks)


def test_variable_filter_must_apply_the_list_to_the_verified_field():
    records=[{'ok':True,'scope_term':v,'table':CC,'column':'CC Number',
              'profile':{'values':[{'value':v}]}} for v in CENTERS]
    def check(col):
        dax=('DEFINE VAR targetCodes={'+','.join(CENTERS)+'} EVALUATE SUMMARIZECOLUMNS('
             +field_ref(CC,'CC Number')+',TREATAS(targetCodes,'+field_ref(CC,col)+'),"Amount",1)')
        ctx=ModelContext(tables={CC: [Column(c, 'string', CC) for c in ('CC Number', 'Name')]})
        return missing_filter_values(records,parse_plan(plan(dax)),ctx,CENTERS)
    assert not check('CC Number') and CENTERS[-1] in check('Name')


def test_repeated_partial_filter_does_not_ask_user_to_repeat_resolved_values(case):
    s=case
    s.values[field_ref(CC,'CC Number')]=CENTERS
    group={'term':'46000','candidates':[{'table':CC,'column':'CC Number'}]}
    partial=plan(f'EVALUATE CALCULATETABLE(ROW("A",1),TREATAS({{"46000"}},{field_ref(CC,"CC Number")}))')
    s.run([encode({'scope_checks':[group]}),partial,partial,partial],text='成本中心 '+' '.join(CENTERS))
    message=latest(s.client,s.conv)
    assert not message['clarification'] and not s.amounts and '筛选原值与核对结果不一致' in message['content']


def test_confirmation_preserves_all_individual_reads_and_binds_only_the_selected_value(case, monkeypatch):
    s=case
    columns=['CC Number','Name','Legal Entity','Active','City']
    candidates=[{'table':CC,'column':c} for c in columns]
    terms=[CENTERS[0],'北区','甲方','海运']
    s.values[field_ref(CC,'CC Number')]=CENTERS
    s.values[field_ref(CC,'Name')]=terms
    groups=[{'term':t,'candidates':candidates} for t in terms]
    s.run([encode({'scope_checks':groups})],text='成本中心 '+' '.join(CENTERS)+'，北区、甲方和海运的费用')
    first=latest(s.client,s.conv)
    binding=first['clarification']['scope_binding']
    assert len(first['field_previews'])==55 and 'members' not in binding
    assert binding['choices']['A']['field']=='F1'
    def query(members):
        dax='EVALUATE CALCULATETABLE(ROW("Amount", 125),TREATAS({'+','.join(json.dumps(v) for v in members)+'},'+field_ref(CC,'CC Number')+'))'
        obj=json.loads(plan(dax))
        obj['scope_resolutions']=[{'field':'F1','value':CENTERS[0],'basis':'已选择字段'}]
        return dax,encode(obj)
    complete,valid=query(CENTERS)
    resumed=Provider([query(CENTERS[:1])[1],valid,'125 [Q1]'])
    monkeypatch.setattr(s.app.state.settings,'provider',lambda:resumed)
    response=reply(s.client,s.conv,first,option='A')
    assert response.status_code==200 and s.amounts==[complete] and len(s.reads)==2
    assert all(v in resumed.calls[0][1][-1].content for v in CENTERS)


def test_two_ambiguous_terms_are_confirmed_in_sequence_from_the_original_read(case, monkeypatch):
    s=case
    s.values[field_ref(CC,'CC Number')]=CENTERS
    s.values[field_ref(CC,'Name')]=[CENTERS[0]]
    for col in ('Class 1','CE Category'):
        s.values[field_ref(CE,col)]=['K812']
    groups=[{'term':CENTERS[0],'candidates':[{'table':CC,'column':c} for c in ('CC Number','Name')]},
            {'term':'K812','candidates':[{'table':CE,'column':c} for c in ('Class 1','CE Category')]}]
    s.run([encode({'scope_checks':groups})],text='成本中心 '+' '.join(CENTERS)+'，排除 K812 的费用')
    first=latest(s.client,s.conv)
    assert '46000' in first['clarification']['question']
    assert reply(s.client,s.conv,first,option='A').status_code==200
    second=latest(s.client,s.conv)
    assert 'K812' in second['clarification']['question'] and not s.amounts
    assert len(s.reads)==len(s.provider.calls)==1
    dax=('EVALUATE CALCULATETABLE(ROW("A",1),TREATAS({'+','.join(json.dumps(v) for v in CENTERS)
         +'},'+field_ref(CC,'CC Number')+'),'+field_ref(CE,'CE Category')+' <> "K812")')
    resumed=Provider([plan(dax),'125 [Q1]'])
    monkeypatch.setattr(s.app.state.settings,'provider',lambda:resumed)
    assert reply(s.client,s.conv,second,option='B').status_code==200 and s.amounts==[dax]
    records=s.app.state.chat.analysis.field_records(first['id'])
    assert {(r['column'],r['confirmed_value']) for r in records if 'confirmed_value' in r}=={
        ('CC Number','46000'),('CE Category','K812')}
    assert len(s.reads)==1


EXPENSE_VALUES = ['Material_LVA', 'Partner_Hospitality', 'Partner_Travelling']
EXPENSE_QUESTION = ('取数规则如下\nDepreciation:Depreciation\nLow Value Assets:Material_LVA\n'
                    'Hospitality:Partner_Hospitality\nTravel:Partner_Travelling\n指标:Amount\n单位:KCNY')


def expense_query(detail_column):
    pairs = [('Depreciation', 'Class 2'), *((v, detail_column) for v in EXPENSE_VALUES)]
    return 'EVALUATE ROW(' + ','.join(
        f'"{v}",CALCULATE([Amount],TREATAS({{"{v}"}},{field_ref(CE, col)}))' for v, col in pairs) + ')'


@pytest.mark.parametrize('first_plan', ['legacy_members', 'partial_checks', 'direct_dax'])
def test_each_expense_value_uses_its_own_exact_match_after_clarification(case, monkeypatch, first_plan):
    s = case
    s.values[field_ref(CE, 'Class 2')] = ['Depreciation']
    s.values[field_ref(CE, 'CE Category')] = ['Depreciation']
    s.values[field_ref(CE, 'Class 3I')] = EXPENSE_VALUES
    column = {'table': CE, 'column': 'Class 2'}
    dep = {'term': 'Depreciation', 'candidates': [column, {'table': CE, 'column': 'CE Category'}]}
    question = EXPENSE_QUESTION
    if first_plan == 'legacy_members':
        plans = [encode({'scope_checks': [{**dep, 'members': EXPENSE_VALUES, 'aliases': [EXPENSE_VALUES[0]]}]})]
    elif first_plan == 'partial_checks':
        question = '取数规则如下\nDepreciation:Depreciation\n明细费用：' + '+'.join(EXPENSE_VALUES)
        plans = [encode({'scope_checks': [{**dep, 'aliases': [EXPENSE_VALUES[0]]}]}),
                 encode({'scope_checks': [{'term': v, 'candidates': [column]} for v in EXPENSE_VALUES]})]
    else:
        # A previous real read supplies CE Category as another candidate for the direct plan.
        with s.app.state.db.connection() as db:
            db.execute('INSERT INTO scope_value_hints VALUES (?,?,?,?,?)',
                       (s.model['id'], s.model['fingerprint'], 'depreciation', CE, 'CE Category'))
        plans = [plan(expense_query('Class 2'))]
    s.run(plans, text=question)
    msg = latest(s.client, s.conv)
    records = msg['field_previews']
    assert {r['scope_term'] for r in records} == {'Depreciation', *EXPENSE_VALUES}
    for value in EXPENSE_VALUES:
        by_column = {r['column']: r['profile']['values'] for r in records if r['scope_term'] == value}
        assert by_column['Class 2'] == [] and by_column['Class 3I'] == [{'value': value}]
    assert all(r['search_terms'] == [r['scope_term']] and 'scope_members' not in r for r in records)
    binding = msg['clarification']['scope_binding']
    assert binding['literal'] == 'Depreciation' and 'members' not in binding and not s.amounts
    choice = next(k for k, v in binding['choices'].items() if v['column'] == 'Class 2')
    provider = Provider([plan(expense_query('Class 2')), plan(expense_query('Class 3I')), '125 [Q1]'])
    monkeypatch.setattr(s.app.state.settings, 'provider', lambda: provider)
    assert reply(s.client, s.conv, msg, option=choice).status_code == 200
    assert s.amounts == [expense_query('Class 3I')]
    assert all(v in provider.calls[1][1][-1].content for v in EXPENSE_VALUES)
    assert [b['literal'] for b in s.app.state.semantics.bindings(s.conv['id'])] == ['Depreciation']


def test_pending_legacy_card_rechecks_its_other_values_before_executing(case, monkeypatch):
    s = case
    s.values[field_ref(CE, 'Class 2')] = ['Depreciation']
    s.values[field_ref(CE, 'CE Category')] = ['Depreciation']
    s.values[field_ref(CE, 'Class 3I')] = EXPENSE_VALUES
    dep = {'term': 'Depreciation', 'candidates': [{'table': CE, 'column': c} for c in ('Class 2', 'CE Category')]}
    s.run([encode({'scope_checks': [dep]})], text='分析 Depreciation 和 ' + '、'.join(EXPENSE_VALUES))
    msg = latest(s.client, s.conv)
    with s.app.state.db.connection() as db:
        card = json.loads(db.execute('SELECT payload FROM message_clarifications WHERE message_id=?',
                                     (msg['id'],)).fetchone()[0])
        card['scope_binding']['members'] = ['Depreciation', *EXPENSE_VALUES]
        card['options'][0]['value'] = '按 Class 2 筛选全部 4 个原值'
        db.execute('UPDATE message_clarifications SET payload=? WHERE message_id=?', (encode(card), msg['id']))
        for record in msg['field_previews']:
            record['scope_members'] = card['scope_binding']['members']
            db.execute('UPDATE field_observations SET result=? WHERE id=?', (encode(record), record['id']))
    msg = latest(s.client, s.conv)
    assert 'members' not in msg['clarification']['scope_binding']
    assert '全部' not in msg['clarification']['options'][0]['value']
    provider = Provider([plan(expense_query('Class 2')), plan(expense_query('Class 3I')), '125 [Q1]'])
    monkeypatch.setattr(s.app.state.settings, 'provider', lambda: provider)
    assert reply(s.client, s.conv, msg, option='A').status_code == 200
    assert s.amounts == [expense_query('Class 3I')]
    checked = latest(s.client, s.conv)['field_previews']
    assert {r['scope_term'] for r in checked} == set(EXPENSE_VALUES)
    assert all(r['profile']['values'] == [{'value': r['scope_term']}] for r in checked if r['column'] == 'Class 3I')


def test_every_verified_field_is_selectable_on_the_card(case):
    s=case
    columns=['CC Number','Legal Entity','Name','City','Active','CC Cluster Number']
    for column in columns:
        s.values[field_ref(CC,column)]=['0257']
    group={'term':'0257','candidates':[{'table':CC,'column':column} for column in columns]}
    s.run([encode({'scope_checks':[group]})],text='分析 0257 的费用')
    card=latest(s.client,s.conv)['clarification']
    assert len(card['options'])==6 and card['scope_binding']['choices']['F']['column']==columns[-1]


def test_unknown_field_does_not_break_other_probes_and_literals_are_escaped(case):
    s=case
    term='a"*?'
    s.values[field_ref(CC,'Name')]=[term]
    g=ScopeCheck(term=term,candidates=[{'table':CC,'column':'Name'},{'table':'missing','column':'bad'}])
    results,dax=read_scope_batch(s.app.state.powerbi,s.model['id'],candidate_probes([g],s.ctx,[],{}))
    assert '== "a""*?"' in dax and 'missing' not in dax
    assert results[0]['profile']['values']==[{'value':term}] and not results[1]['ok']


@pytest.mark.parametrize('data', [
    {'scope_checks':[{'term':' ','candidates':[]}]}, {'scope_checks':[{'term':'A','candidates':[]}]},
    {'scope_checks':[ORG],'queries':json.loads(plan())['queries']},
    {'scope_resolutions':[{'field':'F1','value':'x','basis':'x'}]},
])
def test_protocol_rejects_invalid_scope_actions(data):
    with pytest.raises(PlanFormatError):validate_action(parse_plan(encode(data)),'analysis_plan')
