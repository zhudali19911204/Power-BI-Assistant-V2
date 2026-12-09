import json
import mimetypes
from dataclasses import asdict
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.engine.core.artifact import ValidationResult
from backend.schemas import SettingsInput


@pytest.fixture
def app(tmp_path):
    return create_app(tmp_path)


@pytest.fixture
def client(app):
    with TestClient(app) as client:
        yield client


def conversation(client, mode="dax"):
    model = client.post('/api/models/demo', json={}).json()
    result = client.post('/api/conversations', json={
        'model_id': model['id'], 'mode': mode, 'query_name': '销售明细' if mode == 'mquery' else ''})
    assert result.status_code == 201
    return result.json(), model


class FakeProvider:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    def stream(self, system, messages, **opts):
        self.calls.append((system, list(messages)))
        reply = next(self.replies)
        for part in (reply[:12], reply[12:]):
            yield part


def send(client, cid, content='计算总额', **extra):
    response = client.post(f'/api/conversations/{cid}/messages', json={'content': content, **extra})
    assert response.status_code == 200, response.text
    return [json.loads(line) for line in response.text.splitlines()]


def test_m_chat_keeps_current_script_and_sends_output_column_types_once(client, app, monkeypatch):
    conv, model = conversation(client, 'mquery')
    provider = FakeProvider(['销售额是当前查询的金额列。'])
    monkeypatch.setattr(app.state.settings, 'provider', lambda: provider)
    assert send(client, conv['id'], "解释 '销售明细'[销售额] 的类型")[-1]['type'] == 'done'
    system = provider.calls[0][0]
    tail = system.split('模型语义词典（未确认建议不可视为事实）：\n', 1)[1]
    entries = json.JSONDecoder().raw_decode(tail)[0]['entries']
    selected = {e['name']: e for e in entries if e['kind'] == 'column' and e['table'] == '销售明细'}
    assert '销售额' in selected and not any('expression' in e for e in entries)
    assert model['context']['table_queries']['销售明细'] in system
    for column in model['context']['tables']['销售明细']:
        name, dtype = column['name'], column['dtype']
        assert (f'[{name}] ({dtype})' in system) == (name not in selected)
        if name in selected:
            assert selected[name]['actual_dtype'] == dtype


def test_local_only_and_csrf(client):
    assert client.get('/api/health').json()['platform'] == 'desktop'
    assert client.get('/').status_code == 200
    assert client.get('/assets/app.js').status_code == 200
    parser=client.get('/assets/vendor/markdown-it.mjs')
    assert parser.status_code == 200
    assert 'javascript' in parser.headers['content-type']
    assert client.get('/assets/messages.css').status_code == 200
    assert client.get('/api/health', headers={'Host': 'attacker.example'}).status_code == 400
    assert client.post('/api/models/demo', json={}, headers={'Origin': 'https://attacker.example'}).status_code == 403
    assert client.post('/api/models/demo', data='{}', headers={'Content-Type': 'text/plain'}).status_code == 415


def test_frontend_assets_ignore_host_file_associations(client, monkeypatch):
    mimetypes.guess_type('app.js')  # Load the system mappings before simulating a Windows override.
    for path, expected in (
        ('app.js', 'text/javascript'),
        ('vendor/markdown-it.mjs', 'text/javascript'),
        ('styles.css', 'text/css'),
        ('favicon.svg', 'image/svg+xml'),
    ):
        monkeypatch.setitem(mimetypes.types_map, Path(path).suffix, 'text/plain')
        assert mimetypes.guess_type(path)[0] == 'text/plain'
        response = client.get('/assets/' + path)
        assert response.status_code == 200
        assert response.headers['content-type'].split(';')[0] == expected
        assert response.headers['x-content-type-options'] == 'nosniff'
    assert client.get('/assets/missing.js').status_code == 404


def test_in_app_guide_serves_the_canonical_utf8_document(client):
    guide = client.get('/help/user-guide.md')
    assert guide.status_code == 200
    assert guide.headers['content-type'].startswith('text/markdown')
    assert guide.content == (Path(__file__).resolve().parents[1] / 'docs' / 'USER_GUIDE.md').read_bytes()
    assert '## 完成第一次提问' in guide.text
    english = client.get('/help/user-guide.en.md')
    assert english.status_code == 200
    assert english.content == (Path(__file__).resolve().parents[1] / 'docs' / 'USER_GUIDE.en.md').read_bytes()
    assert '## Ask your first question' in english.text
    assert client.get('/help/LICENSING.md').status_code == 404


@pytest.mark.parametrize('mode', ['dax', 'mquery'])
def test_reply_language_is_pinned_per_turn_and_preserves_report_names(client, app, monkeypatch, mode):
    conv, _ = conversation(client, mode)
    provider = FakeProvider(['The field is numeric.', '该字段为数值。'])
    monkeypatch.setattr(app.state.settings, 'provider', lambda: provider)
    question = "Explain '销售明细'[销售额]."
    assert send(client, conv['id'], question, language='en')[-1]['type'] == 'done'
    client.put('/api/ui/language', json={'language': 'en'})
    assert send(client, conv['id'], '继续解释', language='zh-CN')[-1]['type'] == 'done'
    first, second = provider.calls
    assert 'in English.' in first[0] and '默认生成带简洁英文注释' in first[0]
    assert 'in Simplified Chinese.' in second[0] and '默认生成带简洁中文注释' in second[0]
    assert '销售明细' in first[0] and first[1][-1].content == question
    history = client.get(f"/api/conversations/{conv['id']}/messages").json()
    assert [message['content'] for message in history] == [question, 'The field is numeric.', '继续解释', '该字段为数值。']


def test_settings_secret_encryption_and_restart(client, app, tmp_path):
    key = 'test-private-api-key'
    result = client.put('/api/settings', json={'model': 'my-server-model', 'base_url': 'http://192.168.1.100:8000/v1', 'api_key': key})
    assert result.status_code == 200
    assert result.json()['ready']
    assert key not in result.text
    stored = app.state.db.one('SELECT value FROM settings')['value']
    assert key not in stored
    assert app.state.settings.key(app.state.settings.raw()) == key
    app2 = create_app(tmp_path)
    assert app2.state.settings.key(app2.state.settings.raw()) == key
    client.put('/api/settings', json={'model': 'new-model'})
    assert client.get('/api/settings').json()['has_key']
    client.put('/api/settings', json={'clear_key': True})
    assert not client.get('/api/settings').json()['has_key']


@pytest.mark.parametrize('address', ['file:///etc/passwd', 'https://user:secret@example.com/v1', 'https://example.com/v1?key=secret'])
def test_reject_invalid_model_endpoints(client, address):
    assert client.put('/api/settings', json={'base_url': address}).status_code == 422


def test_generation_stream_grounding_history_and_export(client, app, monkeypatch):
    conv, model = conversation(client)
    provider = FakeProvider(['计算如下：\n```dax\n销售合计 = SUM(\'销售明细\'[销售额])\n```', '可以继续解释。'])
    monkeypatch.setattr(app.state.settings, 'provider', lambda: provider)
    events = send(client, conv['id'])
    assert events[-1]['type'] == 'done'
    obj = next(e for e in events if e['type'] == 'artifacts')['artifacts'][0]
    assert obj['validation']['ok']
    assert not obj['validation']['run_verified']
    assert '销售明细' in provider.calls[0][0]
    assert len(client.get(f"/api/conversations/{conv['id']}/messages").json()) == 2
    send(client, conv['id'], '解释这段公式')
    assert len(provider.calls[1][1]) == 3
    exported = client.get(f"/api/conversations/{conv['id']}/export")
    assert '未经实跑' in exported.text
    assert client.post(f"/api/artifacts/{obj['id']}/apply", json={}).status_code == 409
    assert client.delete(f"/api/conversations/{conv['id']}").status_code == 200
    assert not app.state.db.all('SELECT * FROM artifacts')


def test_invalid_references_repair_then_pass(client, app, monkeypatch):
    conv, _ = conversation(client)
    corrected = "// 汇总当前筛选范围内的销售额\nSUM('销售明细'[销售额])"
    provider = FakeProvider(['```dax\n合计 = SUM(\'不存在\'[金额])\n```', f'```dax\n合计 =\n{corrected}\n```'])
    monkeypatch.setattr(app.state.settings, 'provider', lambda: provider)
    events = send(client, conv['id'])
    assert not any(e['type'] == 'reset' for e in events)
    assert len(provider.calls) == 2
    assert next(e for e in events if e['type'] == 'artifacts')['artifacts'][0]['validation']['ok']
    assert all('默认生成带简洁中文注释的 DAX' in system for system, _ in provider.calls)
    assert '同步更新与修改有关的注释' in provider.calls[1][1][-1].content
    text=''.join(e['text'] for e in events if e['type']=='delta')
    assert provider.calls[0][1][0].content=='计算总额'
    assert '不存在' in text and '销售明细' in text
    assert '验证修订 · 第 1 轮' in text
    saved=client.get(f"/api/conversations/{conv['id']}/messages").json()[-1]
    assert saved['content']==text
    assert saved['artifacts'][0]['expression']==corrected
    assert saved['content'].startswith('```dax\n合计 = SUM(\'不存在\'[金额])\n```')
    assert '不存在' in client.get(f"/api/conversations/{conv['id']}/export").text


def test_failed_repair_preserves_the_original_response_in_database(client,app,monkeypatch):
    conv,_=conversation(client)
    original='模型评价原文。\n```dax\nTotal = SUM(\'Missing\'[Amount])\n```'
    provider=FakeProvider([original,''])
    monkeypatch.setattr(app.state.settings,'provider',lambda:provider)
    events=send(client,conv['id'],'评价下这个模型')
    assert events[-1]['type']=='error'
    saved=client.get(f"/api/conversations/{conv['id']}/messages").json()[-1]
    assert saved['content'].startswith(original)
    assert saved['status']=='error'
    assert '验证修订' in saved['content']


def test_mquery_is_static_only(client, app, monkeypatch):
    conv, _ = conversation(client, 'mquery')
    provider = FakeProvider(['```powerquery\nlet\n    Source = #table({"x"}, {{1}})\nin\n    Source\n```'])
    monkeypatch.setattr(app.state.settings, 'provider', lambda: provider)
    obj = next(e for e in send(client, conv['id']) if e['type'] == 'artifacts')['artifacts'][0]
    assert obj['kind'] == 'm_script'
    assert not obj['validation']['run_verified']
    assert client.post(f"/api/artifacts/{obj['id']}/apply", json={}).status_code == 409


@pytest.mark.parametrize('mode,tag,name,expression,kind',[
    ('dax','dax','销售合计',
     "// 汇总当前筛选范围内的销售额\nSUM('销售明细'[销售额])",'dax_measure'),
    ('dax','dax-column',"'销售明细'[销售额副本]",
     "// 保留当前行的销售额\n'销售明细'[销售额]",'dax_column'),
    ('dax','dax','日期表',
     '// 生成 2026 年的连续日期\nCALENDAR(DATE(2026,1,1),DATE(2026,12,31))','dax_table'),
    ('mquery','powerquery','',
     '''let
    // 构造文本金额示例，供后续类型转换
    Source = #table({"销售额"}, {{"125"}}),
    // 按中文区域格式将销售额转换为数值
    #"转换类型" = Table.TransformColumnTypes(Source, {{"销售额", type number}}, "zh-CN")
in
    // 返回转换后的结果
    #"转换类型"''','m_script'),
])
def test_code_comments_survive_validation_history_and_export(client,app,monkeypatch,mode,tag,name,expression,kind):
    conv,_=conversation(client,mode)
    code=f'{name} =\n{expression}' if name else expression
    provider=FakeProvider([f'```{tag}\n{code}\n```'])
    monkeypatch.setattr(app.state.settings,'provider',lambda:provider)
    events=send(client,conv['id'])
    assert events[-1]['type']=='done'
    obj=next(e for e in events if e['type']=='artifacts')['artifacts'][0]
    assert (obj['kind'],obj['expression'])==(kind,expression)
    assert obj['validation']['ok'] and not obj['validation']['run_verified']
    assert len(provider.calls)==1
    language='M 代码' if mode=='mquery' else 'DAX'
    assert f'默认生成带简洁中文注释的 {language}' in provider.calls[0][0]
    saved=client.get(f"/api/conversations/{conv['id']}/messages").json()[-1]
    assert saved['artifacts'][0]['expression']==expression
    assert app.state.db.one('SELECT expression FROM artifacts WHERE id=?',(obj['id'],))['expression']==expression
    assert code in client.get(f"/api/conversations/{conv['id']}/export").text


def test_failed_response_saved_and_lock_released(client, app, monkeypatch):
    conv, _ = conversation(client)
    provider = FakeProvider([''])
    monkeypatch.setattr(app.state.settings, 'provider', lambda: provider)
    events = send(client, conv['id'])
    assert events[-1]['type'] == 'error'
    assert not app.state.chat.locks[conv['id']].locked()
    messages = client.get(f"/api/conversations/{conv['id']}/messages").json()
    assert messages[-1]['status'] == 'error'


def test_idle_timeout_preserves_streamed_text_history_and_export(client, app, monkeypatch):
    import threading
    resume = threading.Event()
    conv, _ = conversation(client)

    class Provider:
        idle_timeout = 0.08
        generation_timeout = 2
        def stream(self, *args, **kwargs):
            yield '这段已经生成的回复需要保留。'
            resume.wait(2)
            yield '迟到的内容'

    monkeypatch.setattr(app.state.settings, 'provider', lambda: Provider())
    try:
        events = send(client, conv['id'], '评价模型')
        assert events[-1]['type'] == 'error' and '未返回新数据' in events[-1]['text']
        assert not any(e['type'] == 'reset' for e in events)
        saved = client.get(f"/api/conversations/{conv['id']}/messages").json()[-1]
        assert saved['status'] == 'error'
        assert saved['content'].startswith('这段已经生成的回复需要保留。')
        assert '迟到的内容' not in saved['content']
        assert '这段已经生成的回复需要保留。' in client.get(f"/api/conversations/{conv['id']}/export").text
        assert not app.state.chat.generation_status(conv['id'])['running']
    finally:
        resume.set()


def test_orphan_stream_does_not_keep_history_in_connecting_state(client,app):
    conv,_=conversation(client)
    from backend.database import uid,now
    app.state.db.execute('INSERT INTO messages VALUES (?,?,?,?,?,?)',(
        uid(),conv['id'],'assistant','','streaming',now()))
    messages=client.get(f"/api/conversations/{conv['id']}/messages").json()
    assert messages[-1]['status']=='error'
    assert '请求已中断' in messages[-1]['content']


def test_live_history_reports_progress_and_partial_text(client,app):
    conv,_=conversation(client)
    from backend.database import uid,now
    message_id=uid()
    app.state.db.execute('INSERT INTO messages VALUES (?,?,?,?,?,?)',(
        message_id,conv['id'],'assistant','部分回复','streaming',now()))
    import threading
    lock=threading.Lock();lock.acquire()
    app.state.chat.locks[conv['id']]=lock
    app.state.chat.progress[message_id]={'stage':'模型正在分析','elapsed':5}
    app.state.chat.active_messages[conv['id']]=message_id
    try:
        messages=client.get(f"/api/conversations/{conv['id']}/messages").json()
        assert messages[-1]['status']=='streaming'
        assert messages[-1]['progress']['stage']=='模型正在分析'
        assert messages[-1]['content']=='部分回复'
    finally:
        lock.release()


def test_live_snapshot_never_reactivated_implicitly(client, app, tmp_path):
    _, model = conversation(client)
    app.state.powerbi.live_ids.add(model['id'])
    assert app.state.powerbi.get(model['id'])['live']
    assert not create_app(tmp_path).state.powerbi.get(model['id'])['live']


def test_write_revalidates_and_audits(client, app, monkeypatch):
    conv, model = conversation(client)
    expression = "// 汇总当前筛选范围内的销售额\nSUM('销售明细'[销售额])"
    provider = FakeProvider([f'```dax\n销售合计 =\n{expression}\n```'])
    monkeypatch.setattr(app.state.settings, 'provider', lambda: provider)
    obj = next(e for e in send(client, conv['id']) if e['type'] == 'artifacts')['artifacts'][0]
    validation = {**obj['validation'], 'run_verified': True}
    app.state.db.execute('UPDATE artifacts SET validation=? WHERE id=?', (json.dumps(validation), obj['id']))
    from backend.powerbi import context_from_dict
    monkeypatch.setattr(app.state.powerbi, 'require_live', lambda *a, **k: (model, context_from_dict(model['context'])))
    calls = []
    class Evaluator:
        def __init__(self, *a): pass
        def evaluate_with_defines(self, home, definitions, target):
            assert definitions == [('销售合计',expression)]
            calls.append('validate')
            return ValidationResult(ok=True, run_verified=True, sample=2)
    class Writer:
        def __init__(self, *a): pass
        def write_measure(self, table, name, code, **k):
            assert name == '销售合计' and code == expression
            calls.append(('write',k['overwrite']))
            from backend.engine.context.live_writer import WriteResult
            return WriteResult(True,'已写入')
    monkeypatch.setattr('backend.routes.artifacts.LiveDesktopEvaluator', Evaluator)
    monkeypatch.setattr('backend.routes.artifacts.LiveDesktopWriter', Writer)
    monkeypatch.setattr(app.state.powerbi, 'update_after_write', lambda *a: None)
    response = client.post(f"/api/artifacts/{obj['id']}/apply",json={})
    assert response.status_code == 200
    assert calls == ['validate',('write',False)]
    assert app.state.db.one('SELECT applied_at FROM artifacts')['applied_at']
    assert len(app.state.db.all('SELECT * FROM audit')) == 1


def test_historical_static_artifacts_can_be_revalidated_as_a_group(client,app,monkeypatch):
    conv,model=conversation(client)
    provider=FakeProvider(['```dax\nBase = 1\n```\n```dax\nTarget = [Base]*2\n```'])
    monkeypatch.setattr(app.state.settings,'provider',lambda:provider)
    send(client,conv['id'])
    saved=client.get(f"/api/conversations/{conv['id']}/messages").json()[-1]
    before=saved['content']
    from backend.powerbi import context_from_dict
    monkeypatch.setattr(app.state.powerbi,'require_live',lambda *a,**k:(model,context_from_dict(model['context'])))
    observed=[]
    class Evaluator:
        def __init__(self,*a):pass
        def evaluate_with_defines(self,home,definitions,target):
            observed.append((definitions,target))
            if target=='Target' and len(definitions)==1:
                return ValidationResult(ok=False,run_verified=True,errors=['Missing Base'])
            return ValidationResult(ok=True,run_verified=True,sample=2)
    monkeypatch.setattr('backend.chat.LiveDesktopEvaluator',Evaluator)
    response=client.post(f"/api/messages/{saved['id']}/validate",json={})
    assert response.status_code==200,response.text
    assert all(o['validation']['ok'] and o['validation']['run_verified'] for o in response.json()['artifacts'])
    assert any(len(definitions)==2 and target=='Target' for definitions,target in observed)
    assert client.get(f"/api/conversations/{conv['id']}/messages").json()[-1]['content']==before


def test_multiple_failed_repairs_never_delete_any_previously_streamed_text(client,app,monkeypatch):
    conv,_=conversation(client)
    replies=[f'第{n}版分析。\n```dax\nTotal = SUM(\'Missing{n}\'[Amount])\n```' for n in range(3)]
    provider=FakeProvider(replies)
    monkeypatch.setattr(app.state.settings,'provider',lambda:provider)
    events=send(client,conv['id'])
    assert not any(e['type']=='reset' for e in events)
    text=''.join(e['text'] for e in events if e['type']=='delta')
    assert all(reply in text for reply in replies)
    assert text.count('### 验证修订')==2
    saved=client.get(f"/api/conversations/{conv['id']}/messages").json()[-1]
    assert saved['content']==text
    assert all(not o['validation']['ok'] for o in saved['artifacts'])


def test_new_calibration_requests_cannot_have_multiple_expected_results(client,app):
    conv,_=conversation(client)
    response=client.post(f"/api/conversations/{conv['id']}/messages",json={
        'content':'校准这个度量',
        'points':[{'filters':[],'expected':100},{'filters':[],'expected':200}]})
    assert response.status_code==422
    assert not app.state.db.all('SELECT * FROM messages')


def test_calibration_schema_accepts_many_filters_and_one_result():
    from backend.schemas import MessageInput
    request=MessageInput(content='校准这个度量',points=[{
        'filters':[{'table':'客户','column':'地区','value':'华东'},
                   {'table':'日期','column':'年份','value':2026}],
        'expected':1200,'tolerance':0.01}])
    assert len(request.points)==1 and len(request.points[0].filters)==2
    assert request.points[0].expected==1200
