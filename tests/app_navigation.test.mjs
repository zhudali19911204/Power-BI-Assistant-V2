import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {parseHTML} from 'linkedom';

const tick=()=>new Promise(resolve=>setImmediate(resolve));

test('a saved English preference mounts immediately and rapid toggles persist in click order',async()=>{
  const {mountLanguage}=await import('../frontend/i18n.js');
  const {document}=parseHTML('<html lang="en"><body><button id="language-toggle"><span>English</span></button><p>新建对话</p></body></html>');
  const button=document.querySelector('button'),saved=[],pending=[];
  mountLanguage(document,{
    save:locale=>{saved.push(locale);return new Promise(resolve=>pending.push(resolve));},
    onChange(){},onError:assert.fail,
  });
  assert.equal(button.textContent,'中文');assert.equal(document.querySelector('p').textContent,'New chat');
  const field=document.createElement('p');field.textContent='新建对话';document.body.append(field);
  const first=button.onclick(),second=button.onclick();
  assert.equal(document.documentElement.lang,'en');assert.equal(field.textContent,'新建对话');
  await tick();assert.deepEqual(saved,['zh-CN']);
  pending.shift()();await first;await tick();assert.deepEqual(saved,['zh-CN','en']);
  pending.shift()();await second;
  const reset=button.onclick();await tick();pending.shift()();await reset;
});

test('a saved dark theme mounts immediately and only the latest failed save is reported', async () => {
  const { mountTheme } = await import('../frontend/theme.js');
  const html = await readFile(new URL('../frontend/index.html', import.meta.url), 'utf8');
  const { document } = parseHTML(html);
  const root = document.documentElement;
  const button = document.querySelector('#theme-toggle');
  root.dataset.theme = 'dark';
  const writes = [];
  const notices = [];
  let failFirst;
  mountTheme(document, {
    async save(theme) {
      writes.push(theme);
      if (writes.length === 1) await new Promise((_, reject) => { failFirst = reject; });
      if (writes.length === 3) throw new Error('offline');
    },
    onError: message => notices.push(message),
  });
  assert.equal(button.getAttribute('aria-pressed'), 'true');
  assert.deepEqual(writes, []);
  button.onclick();
  assert.equal(root.dataset.theme, 'light');
  button.onclick();
  assert.equal(root.dataset.theme, 'dark');
  const last = button.onclick();
  await tick();
  assert.deepEqual(writes, ['light']);
  failFirst(new Error('offline'));
  await last;
  assert.deepEqual(writes, ['light', 'dark', 'light']);
  assert.equal(notices.length, 1);
  assert.equal(root.dataset.theme, 'light');
  await button.onclick();
  assert.deepEqual(writes, ['light', 'dark', 'light', 'dark']);
  assert.equal(button.getAttribute('aria-pressed'), 'true');
});

test('first report selection resumes the unsent question and attachments in their own workspace',async()=>{
  const {window,document}=parseHTML(await readFile(new URL('../frontend/index.html',import.meta.url),'utf8'));
  const guide=await readFile(new URL('../docs/USER_GUIDE.md',import.meta.url),'utf8');
  const englishGuide=await readFile(new URL('../docs/USER_GUIDE.en.md',import.meta.url),'utf8');
  const $=s=>document.querySelector(s),modal=$('#modal'),input=$('#prompt');
  Object.defineProperty($('#query-select'),'value',{value:'',writable:true});
  modal.showModal=()=>{modal.open=true;};
  modal.close=()=>{modal.open=false;modal.dispatchEvent(new window.Event('close'));};
  const context={tables:{Sales:[]},measures:[],relationships:[],table_queries:{},shared_expressions:{}};
  const model={id:'real',name:'销售报表',source:'desktop',live:true,semantics:{status:'ready'},context};
  const demo={id:'demo',name:'示例模型',source:'demo',live:false,context};
  const file=Object.assign(new Blob(['screenshot'],{type:'image/png'}),{name:'截图.png'});
  const image={id:'b'.repeat(32),name:file.name,url:'/api/images/'+'b'.repeat(32)};
  let pendingConnect,pendingUpload,focusCount=0;
  input.focus=()=>{focusCount++;};
  const requests=[],languageWrites=[],themeWrites=[],savedGlobals={};
  const responses={'/api/settings':{ready:true},'/api/models':[], '/api/conversations':[], '/api/ui/layout':{},
    '/api/desktop/instances':[{port:51001,report:{name:model.name}}],'/api/models/connect':model,
    '/api/models/demo':demo,'/api/models/real/connection':{model_id:model.id,live:true,connection:{status:'connected'}},
    '/api/images':image,'/api/llm/profiles':[]};
  async function fetchMock(path,options={}){
    requests.push(path);
    if(path==='/api/ui/language'&&options.method==='PUT'){
      const preference=JSON.parse(options.body);languageWrites.push(preference.language);return Response.json(preference);
    }
    if(path==='/api/ui/theme'&&options.method==='PUT'){
      const preference=JSON.parse(options.body);themeWrites.push(preference.theme);return Response.json(preference);
    }
    if(path==='/help/user-guide.md')return new Response(guide);
    if(path==='/help/user-guide.en.md')return new Response(englishGuide);
    if(!Object.hasOwn(responses,path))throw new Error('Unexpected '+path);
    if(path==='/api/models/connect')await pendingConnect;
    if(path==='/api/images')await pendingUpload;
    return Response.json(responses[path]);
  }
  for(const [key,value] of Object.entries({document,window,fetch:fetchMock,innerWidth:1440,setInterval:()=>0,
    requestAnimationFrame:setImmediate,cancelAnimationFrame:clearImmediate})){
    savedGlobals[key]=Object.getOwnPropertyDescriptor(globalThis,key);
    Object.defineProperty(globalThis,key,{value,writable:true,configurable:true});
  }
  async function click(selector){$(selector).click();await tick();await tick();}
  function draft(text){input.value=text;input.dispatchEvent(new window.Event('input',{bubbles:true}));}
  async function paste(){
    const event=new window.Event('paste',{bubbles:true,cancelable:true});
    Object.defineProperty(event,'clipboardData',{value:{items:[{kind:'file',type:file.type,getAsFile:()=>file}]}});
    input.dispatchEvent(event);await tick();await tick();
  }
  try{
    await import('../frontend/app.js?first-connection-test');await tick();await tick();
    assert.equal($('#calibration-open').hidden,true);
    draft('按月计算销售额');await paste();
    const imageKey=$('.image-draft').dataset.imageKey;
    await click('#theme-toggle');
    assert.equal(document.documentElement.dataset.theme,'dark');
    assert.equal($('#theme-toggle').title,'切换到浅色主题');
    assert.equal($('#theme-toggle').getAttribute('aria-pressed'),'true');
    await click('#language-toggle');
    assert.equal(document.documentElement.lang,'en');
    assert.equal($('#language-toggle').textContent,'中文');
    assert.equal($('#theme-toggle').getAttribute('aria-label'),'Dark theme');
    assert.equal($('#theme-toggle').title,'Switch to light theme');
    await click('#theme-toggle');
    assert.equal(document.documentElement.dataset.theme,'light');
    assert.equal($('#theme-toggle').getAttribute('aria-pressed'),'false');
    assert.equal($('#theme-toggle').title,'Switch to dark theme');
    assert.deepEqual(themeWrites,['dark','light']);
    assert.equal($('#page-title').textContent,'DAX Assistant');
    assert.equal($('[data-mode="analysis"]').textContent,'Data Analysis');
    assert.equal($('#send-button').getAttribute('aria-label'),'Send message');
    assert.match($('#welcome-title').textContent,/report/i);
    assert.match($('#history-context [data-usage]').textContent,/New chat/);
    assert.equal(input.value,'按月计算销售额');assert.equal($('.image-draft').dataset.imageKey,imageKey);
    await click('.welcome [data-open-guide]');
    assert.equal($('#user-guide article h2').textContent,'Ask your first question');
    await click('[data-guide-action="settings"]');
    assert.equal($('#modal-title').textContent,'Model services');await click('#modal-close');
    await click('#language-toggle');
    assert.deepEqual(languageWrites,['en','zh-CN']);
    assert.equal($('#language-toggle').textContent,'English');
    await click('.welcome [data-open-guide]');
    assert.equal($('#user-guide article h2').textContent,'完成第一次提问');
    await click('[data-guide-action="settings"]');
    assert.equal($('#modal-title').textContent,'模型服务设置');await click('#modal-close');
    await click('.sidebar [data-open-guide]');
    await click('[data-guide-action="connect"]');
    assert.equal($('#modal-title').textContent,'连接 Power BI');await click('#modal-close');
    assert.equal(input.value,'按月计算销售额');assert.equal($('.image-draft').dataset.imageKey,imageKey);
    await $('#composer-form').onsubmit({preventDefault(){}});
    assert.equal($('#modal-title').textContent,'连接 Power BI');
    await click('#modal-close');assert.equal(input.value,'按月计算销售额');
    await click('#welcome-connect');await click('[data-port]');
    assert.equal(input.value,'按月计算销售额');assert.equal($('.image-draft').dataset.imageKey,imageKey);
    assert.equal($('.image-draft img').getAttribute('src'),image.url);
    assert.ok(focusCount);assert.equal(modal.open,false);assert.equal($('#welcome-connect'),null);
    assert.equal($('#calibration-open').hidden,false);
    const shortcuts=$('#prompt-actions');
    await click('[data-prompt="0"]');
    const chineseDraft=input.value;
    await click('#language-toggle');assert.equal(input.value,chineseDraft);
    assert.equal($('.model-name').textContent,model.name);
    await click('[data-prompt="1"]');
    assert.match(input.value,/Explain.*DAX/i);assert.ok(input.value.endsWith('按月计算销售额'));
    assert.ok(!input.value.includes('请基于当前模型'));
    await click('#language-toggle');draft('按月计算销售额');
    assert.equal(shortcuts.nextElementSibling,$('#calibration-open'));
    assert.equal(shortcuts.parentElement.nextElementSibling,$('#composer-form'));
    await click('#calibration-open');
    assert.equal($('#modal-title').textContent,'用已知结果校准');
    await click('#modal-close');
    assert.equal($('#send-button').disabled,false);

    await click('#connect-open');await click('#demo-load');
    assert.equal(input.value,'');assert.equal($('.image-draft'),null);
    await click('[data-mode="analysis"]');draft('比较各地区的销售额');
    assert.equal($('#calibration-open').hidden,true);
    let finishUpload;pendingUpload=new Promise(resolve=>{finishUpload=resolve;});
    await paste();assert.ok($('.image-draft.uploading'));
    let finishConnect;pendingConnect=new Promise(resolve=>{finishConnect=resolve;});
    await click('#welcome-connect');await click('[data-port]');
    await click('#modal-close');await click('[data-mode="dax"]');draft('另一个工作区');
    finishConnect();await tick();await tick();
    assert.equal(input.value,'另一个工作区');assert.equal($('#connection-label').textContent,'示例模型');
    assert.equal($('.image-draft'),null);
    await click('[data-mode="analysis"]');await click('#welcome-connect');await click('[data-port]');
    assert.equal(input.value,'比较各地区的销售额');assert.ok($('.image-draft.uploading'));
    finishUpload();await tick();await tick();
    assert.equal($('.image-draft img').getAttribute('src'),image.url);assert.equal($('#send-button').disabled,false);
    assert.equal(requests.filter(p=>p==='/api/conversations').length,1); // Initial history load only.
    assert.equal($('#welcome-connect'),null);
  }finally{
    for(const [key,descriptor] of Object.entries(savedGlobals)){
      if(descriptor)Object.defineProperty(globalThis,key,descriptor);else delete globalThis[key];
    }
  }
});

test('business term and analysis convention drafts survive clipboard editing and accidental dialog dismissal',async t=>{
  const {window,document}=parseHTML(await readFile(new URL('../frontend/index.html',import.meta.url),'utf8'));
  const $=selector=>document.querySelector(selector),modal=$('#modal');
  Object.defineProperty($('#query-select'),'value',{value:'',writable:true});
  modal.showModal=()=>{modal.open=true;};
  modal.close=()=>{modal.open=false;modal.dispatchEvent(new window.Event('close'));};
  modal.getBoundingClientRect=()=>({left:100,right:700,top:100,bottom:700});
  const model={id:'report',name:'销售报表',source:'desktop',live:true,semantics:{status:'ready'},
    context:{tables:{},measures:[],relationships:[],table_queries:{},shared_expressions:{}}};
  const responses={'/api/settings':{ready:true},'/api/models':[model],'/api/conversations':[], '/api/ui/layout':{},
    '/api/models/report/connection':{model_id:model.id,live:true,connection:{status:'connected'}},
    '/api/models/report/semantics':{status:'ready',stage:'已同步',coverage:0,entries:[]},
    '/api/semantic-dictionaries':{dictionaries:[]}};
  const fetch=async path=>{
    const route=path.split('?')[0];
    assert.ok(Object.hasOwn(responses,route),route);
    return Response.json(responses[route]);
  };
  for(const [key,value] of Object.entries({document,window,fetch,innerWidth:1440,setInterval:()=>0,
    requestAnimationFrame:setImmediate,cancelAnimationFrame:clearImmediate})){
    const previous=Object.getOwnPropertyDescriptor(globalThis,key);
    Object.defineProperty(globalThis,key,{value,writable:true,configurable:true});
    t.after(()=>{if(previous)Object.defineProperty(globalThis,key,previous);else delete globalThis[key];});
  }
  async function click(selector){$(selector).click();await tick();await tick();}
  function dispatch(target,type,properties={}){
    const event=Object.assign(new window.Event(type,{bubbles:true,cancelable:true}),properties);
    target.dispatchEvent(event);
    return event;
  }
  await import('../frontend/app.js?business-editor-clipboard');await tick();await tick();
  for(const kind of ['term','convention']){
    await click('[data-open-semantics]');await click('[data-semantic-tab="business"]');await click(`[data-business-new="${kind}"]`);
    const form=$('[data-business-form]'),title=form.querySelector('[name="title"]'),meaning=form.querySelector('[name="meaning"]');
    title.value='本月含税销售额';
    title.focus();
    assert.equal(dispatch(title,'keydown',{key:'c',ctrlKey:true}).defaultPrevented,false);
    assert.equal(dispatch(title,'copy').defaultPrevented,false);
    meaning.focus();
    assert.equal(dispatch(meaning,'keydown',{key:'v',ctrlKey:true}).defaultPrevented,false);
    const pasted=dispatch(meaning,'paste',{clipboardData:{getData:()=>title.value}});
    assert.equal(pasted.defaultPrevented,false);
    // Linkedom has no native clipboard default action. Apply the accepted paste to the textarea.
    meaning.value=pasted.clipboardData.getData('text/plain');dispatch(meaning,'input');
    dispatch(modal,'click',{clientX:75,clientY:300});
    assert.equal(modal.open,true);
    assert.equal(dispatch(modal,'cancel').defaultPrevented,true);
    assert.equal($('[data-business-form]'),form);
    assert.equal(meaning.value,'本月含税销售额');

    await click('[data-manage-dictionaries]');
    assert.equal($('#semantic-workbench').hidden,true);
    assert.equal(dispatch(modal,'cancel').defaultPrevented,true);
    await tick();await tick();
    assert.equal($('#dictionary-library'),null);
    assert.equal($('#semantic-workbench').hidden,false);
    assert.equal(modal.open,true);
    assert.equal($('[data-business-form] [name="meaning"]'),meaning);
    assert.equal(meaning.value,'本月含税销售额');
    await click('#modal-close');assert.equal(modal.open,false);
  }
});

test('actual app navigation keeps background streams, drafts and independent send controls',async()=>{
  const html=await readFile(new URL('../frontend/index.html',import.meta.url),'utf8');
  const {window,document}=parseHTML(html),savedGlobals={};
  assert.deepEqual([...document.querySelectorAll('.workspace-nav [data-mode]')].map(button=>button.dataset.mode),
    ['mquery','dax','analysis']);
  assert.equal(document.querySelector('.workspace-nav .active').dataset.mode,'dax');
  const selectProto=window.HTMLSelectElement.prototype;
  const valueDescriptor=Object.getOwnPropertyDescriptor(selectProto,'value');
  Object.defineProperty(selectProto,'value',{configurable:true,get(){return [...this.options].find(o=>o.selected)?.value||this.options[0]?.value||'';},
    set(value){for(const option of this.options)option.selected=option.value===value;}});
  const scroll=document.querySelector('#message-scroll');
  Object.assign(scroll,{scrollHeight:1000,clientHeight:400,scrollTop:600,scrollTo({top}){this.scrollTop=top;}});
  const modal=document.querySelector('#modal');modal.showModal=()=>{modal.open=true;};modal.close=()=>{modal.open=false;modal.dispatchEvent(new window.Event('close'));};
  const reader=document.querySelector('#code-reader');reader.showModal=()=>{reader.open=true;};reader.close=()=>{reader.open=false;reader.dispatchEvent(new window.Event('close'));};
  const tableReader=document.querySelector('#table-reader');tableReader.showModal=()=>{tableReader.open=true;};tableReader.close=()=>{tableReader.open=false;tableReader.dispatchEvent(new window.Event('close'));};
  const layoutWrites=[];
  const settings={ready:true,model:'test-service',active_profile_id:'profile',name:'测试服务',
    reasoning_level:'low',reasoning_control:{supported:true}};
  const model={id:'model',name:'测试模型',source:'desktop',live:false,connection:{status:'disconnected'},semantics:{status:'inventory',coverage:0,total:1,confirmed:0},
    context:{tables:{事实表:[{name:'金额',dtype:'double'}],度量表:[]},measures:[],relationships:[],table_queries:{事实表:'let x=1 in x'},shared_expressions:{}}};
  const knownModels=new Map([[model.id,model]]),syncRequests=[];let pendingSync=null,failSync=false;
  function refreshedModel(previous){
    const fresh={...previous,id:'synced-'+(knownModels.size),semantics:{status:'inventory',can_answer:true,coverage:1,total:2,confirmed:0},
      context:{...previous.context,tables:{...previous.context.tables,事实表:[...previous.context.tables.事实表,{name:'同步新增字段'+knownModels.size,dtype:'string'}]}}};
    knownModels.set(fresh.id,fresh);return fresh;
  }
  const conversations=[],messages=new Map(),streams=new Map(),previewCalls=[],semanticRequests=[];
  let nextId=0,pendingPreview=null,pendingSemantics=null;
  const imageMeta={id:'a'.repeat(32),name:'截图.png',url:'/api/images/'+'a'.repeat(32),mime_type:'image/png',width:80,height:40,size:100};
  const uploads=[],cancellations=[],writes=[],dictionaryDeletes=[],dictionaryAssociations=[];let failWrite=true;
  const intervals=[];let connectionStatus='disconnected',connectionPort=51413;
  let semanticProfile={model_id:'model',status:'inventory',stage:'本地事实已整理',error:'',coverage:0,entries:[{
    id:'amount',kind:'column',table:'事实表',name:'金额',facts:{dtype:'double'},state:'unresolved',business_name:'金额',
    meaning:'业务口径待确认',role:'数值',unit:'',aliases:[]}]};
  const fieldProfile={model_id:'model',table:'事实表',column:'金额',dtype:'double',scope:'全模型范围，未应用报表筛选',
    statistics:{row_count:10,distinct_count:3,blank_count:1,empty_string_count:null,matched_distinct_count:3},
    values:[{value:125,count:7,value_truncated:false},{value:500,count:2,value_truncated:false},{value:null,count:1,value_truncated:false}],
    samples:[{value:125,value_truncated:false}],search_terms:[],truncated:false,limit:50,run_verified:true,
    checked_at:'2026-11-06T08:00:00Z',seconds:0.1,dax_queries:['EVALUATE ROW("x",1)']};
  const fieldRecord={id:'field-check',model_id:'model',table:'事实表',column:'金额',label:'F1',reason:'识别口径',
    ok:true,error:'',scope_term:'125',profile:{...fieldProfile,kind:'exact',values:[{value:'125'}],search_terms:['125']}};
  const json=value=>new Response(JSON.stringify(value),{headers:{'Content-Type':'application/json'}});
  const savedTemplate={id:'saved-analysis',name:'月度分析模板',model_id:'model',model_name:'测试模型',
    prompt:'分析 {{月份}} 的金额',parameters:['月份'],defaults:{月份:'2026-10'},revision:1};
  async function fetchMock(path,opts={}) {
    if(path==='/api/ui/language')return json(JSON.parse(opts.body));
    if(path==='/api/analysis-templates')return json([savedTemplate]);
    if(path==='/api/analysis-templates/saved-analysis')return json(savedTemplate);
    if(path==='/api/analysis-templates/parameters/recognize')return json({candidates:[{name:'月份',value:'2026-11',spans:[[3,10]]}]});
    if(path==='/api/analysis-templates/saved-analysis/runs'&&opts.method==='POST') {
      const body=JSON.parse(opts.body),conversation={id:'template-run',title:'月度分析模板',mode:'analysis',model_id:body.model_id};
      conversations.unshift(conversation);
      messages.set(conversation.id,[{role:'user',content:`分析 ${body.values.月份} 的金额`,status:'complete'},
        {id:'template-run-answer',role:'assistant',content:'模板运行取得新结果。',status:'complete',analysis:[
          {id:'template-query',ok:true,rows:[{金额:250}],columns:['金额'],row_count:1,dax:'EVALUATE ROW("金额",250)'}]}]);
      return json({id:body.request_id,conversation});
    }
    if(path==='/api/messages/template-run-answer/analysis-template')return json({name:'2026-11 月度金额',prompt:'分析 2026-11 的金额',
      model_id:'model',source_message_id:'template-run-answer',defaults:{}});
    if(path==='/api/images'&&opts.method==='POST'){uploads.push(opts);return json(imageMeta);}
    if(path==='/api/settings')return json(settings);
    if(path==='/api/ui/layout'){
      if(opts.method==='PUT')layoutWrites.push(JSON.parse(opts.body));
      return json({context_width:360,sidebar_width:300});
    }
    if(path==='/api/llm/profiles')return json([]);
    if(path==='/api/models')return json([...knownModels.values()]);
    if(path==='/api/desktop/instances')return json([]);
    if(path.includes('/semantics/reuse-preview?'))return json({source_model_id:'saved-history',source_name:'历史费用模型',source_updated_at:'saved-revision',metadata_status:'read',changes:{preserved:1,added:0,modified:0,removed:0,items:[]}});
    if(path.endsWith('/semantics/reuse')){dictionaryAssociations.push(JSON.parse(opts.body));return json(semanticProfile);}
    if(path.startsWith('/api/semantic-dictionaries/')){dictionaryDeletes.push(path);return json({detail:'历史词典已删除'});}
    if(path.startsWith('/api/semantic-dictionaries'))return json({dictionaries:dictionaryDeletes.length?[]:[{
      model_id:'saved-history',name:'历史费用模型',group:'history-group',updated_at:'saved-revision',total:1,coverage:1,
      confirmed:1,business_count:1,shared_objects:1,same_schema:true}],target_busy:false});
    const modelPath=path.match(/^\/api\/models\/([^/]+)(?:\/(.*))?$/),modelId=modelPath?.[1];
    if(modelPath&&!modelPath[2])return json(knownModels.get(modelId));
    if(modelPath?.[2]==='connection')return json({model_id:modelId,live:connectionStatus==='connected',
      port:connectionPort,connection:{status:connectionStatus,detail:'连接状态测试'}});
    if(modelPath?.[2]==='semantics'){
      semanticRequests.push(modelId);
      if(pendingSemantics){const waiting=pendingSemantics;pendingSemantics=null;await waiting;}
      return json(semanticProfile);
    }
    if(modelPath?.[2]==='refresh'){syncRequests.push({modelId});return json(refreshedModel(knownModels.get(modelId)));}
    if(path==='/api/models/model/semantics/build'){
      semanticProfile={...semanticProfile,status:'ready',stage:'测试语义完成',coverage:1,
        entries:semanticProfile.entries.map(e=>({...e,state:'candidate'}))};
      model.semantics={...model.semantics,status:'ready',coverage:1};return json(semanticProfile);
    }
    if(path==='/api/models/model/fields/preview'){
      previewCalls.push(JSON.parse(opts.body));
      if(pendingPreview){const waiting=pendingPreview;pendingPreview=null;await waiting;}
      return json(fieldProfile);
    }
    if(path==='/api/conversations'&&opts.method==='POST') {
      const body=JSON.parse(opts.body),conversation={...body,id:'c'+(++nextId),generating:false};
      conversations.unshift(conversation);return json(conversation);
    }
    if(path==='/api/conversations')return json(conversations);
    if(path==='/api/artifacts/measure-test/apply'||path==='/api/artifacts/column-test/apply'){
      const body=JSON.parse(opts.body);writes.push(body);
      if(failWrite){failWrite=false;return new Response(JSON.stringify({detail:'测试：目标度量验证失败'}),{status:409});}
      const result={ok:true,detail:'已写入所选表',name:body.name,home_table:body.home_table,applied_at:'2026-11-10T08:00:00Z',
        validation:{ok:true,run_verified:true,errors:[],warnings:[]}};
      for(const rows of messages.values())for(const message of rows)for(const artifact of message.artifacts||[])
        if(path===`/api/artifacts/${artifact.id}/apply`)Object.assign(artifact,result);
      return json(result);
    }
    const id=path.split('/')[3];
    if(path.endsWith('/context')){
      const analysis=conversations.find(c=>c.id===id)?.mode==='analysis';
      const rows=messages.get(id)||[],limit=analysis?16:20;
      return json({automatic:true,auto_percent:80,percent:Math.floor(100*rows.length/limit),
        messages:rows.length,message_limit:limit,chars:rows.reduce((sum,row)=>sum+row.content.length,0),
        char_limit:analysis?40000:60000,can_compress:rows.length>4,summary:[]});
    }
    if(path.endsWith('/refresh-model')){
      syncRequests.push({conversationId:id});
      if(pendingSync){const waiting=pendingSync;pendingSync=null;await waiting;}
      if(failSync){failSync=false;return new Response(JSON.stringify({detail:'测试：模型暂不可读取'}),{status:409});}
      const conversation=conversations.find(c=>c.id===id),fresh=refreshedModel(knownModels.get(conversation.model_id));
      conversation.model_id=fresh.id;
      for(const message of messages.get(id)||[])if(message.role==='assistant')message.model_stale=true;
      return json({conversation,model:fresh});
    }
    if(path.endsWith('/cancel')){
      cancellations.push({id,...JSON.parse(opts.body)});
      const record=streams.get(id);
      messages.set(id,[...(messages.get(id)||[]),{role:'user',content:record.body.content,status:'complete'},
        {id:record.messageId,role:'assistant',content:record.text+'\n\n[已中止]',status:'cancelled',artifacts:[]}]);
      record.emit({type:'cancelled',text:'已中止'});record.controller.close();return json({running:false});
    }
    if(path.endsWith('/generation'))return json({running:false});
    if(path.endsWith('/messages/partial-ui/resume')&&opts.method==='POST'){
      const body=JSON.parse(opts.body), partial=messages.get(id).at(-1);
      assert.equal(body.version,partial.analysis_resume);
      assert.equal(body.content,undefined);
      delete partial.analysis_resume;
      Object.assign(partial,{content:'已补齐分月明细 [Q2]',status:'complete'});
      return new Response([{type:'start',message_id:partial.id},{type:'delta',text:partial.content},{type:'done'}]
        .map(event=>JSON.stringify(event)+'\n').join(''));
    }
    if(path.endsWith('/messages')&&opts.method==='POST') {
      const body=JSON.parse(opts.body);let controller;
      const response=new Response(new ReadableStream({start(value){controller=value;}}));
      const record={body,text:'',controller,emit(event){
        if(event.type==='start')this.messageId=event.message_id;
        if(event.type==='clarification')this.clarification=event.clarification;
        if(event.type==='field_previews')this.field_previews=event.records;
        if(event.type==='artifacts')this.artifacts=event.artifacts;
        if(event.type==='delta')this.text+=event.text;
        if(event.type==='done'){
          const previous=messages.get(id)||[];
          previous.forEach(m=>{if(m.clarification)m.clarification.answered=true;});
          messages.set(id,[...previous,{role:'user',status:'complete',content:body.content,images:body.image_ids?.length?[imageMeta]:[],artifacts:[]},
            {id:this.messageId||'answer-'+id,role:'assistant',status:'complete',content:this.text,artifacts:this.artifacts||[],analysis:[],
              clarification:this.clarification||null,field_previews:this.field_previews||[]}]);
        }
        controller.enqueue(new TextEncoder().encode(JSON.stringify(event)+'\n'));
      }};
      streams.set(id,record);return response;
    }
    if(path.endsWith('/messages'))return json(messages.get(id)||[]);
    throw new Error('Unexpected '+path);
  }
  const replacements={document,window,fetch:fetchMock,requestAnimationFrame:cb=>setImmediate(cb),cancelAnimationFrame:clearImmediate,
    setInterval:(callback,ms)=>{intervals.push({callback,ms});return intervals.length;},innerWidth:1440};
  for(const [key,value] of Object.entries(replacements)){savedGlobals[key]=Object.getOwnPropertyDescriptor(globalThis,key);Object.defineProperty(globalThis,key,{value,writable:true,configurable:true});}
  const $=s=>document.querySelector(s);
  async function click(selector){$(selector).click();await tick();await tick();}
  function draft(text){$('#prompt').value=text;$('#prompt').dispatchEvent(new window.Event('input',{bubbles:true}));}
  async function send(text){draft(text);$('#composer-form').dispatchEvent(new window.Event('submit',{bubbles:true,cancelable:true}));await tick();await tick();}
  async function pollConnection(status){
    connectionStatus=status;intervals.find(timer=>timer.ms===3000).callback();await tick();await tick();
  }
  try {
    await import('../frontend/app.js?navigation-test');await tick();await tick();
    assert.equal($('#messages #welcome-connect'),null);
    assert.equal($('#welcome-title').textContent,'需要计算什么指标？');
    await click('[data-mode="mquery"]');
    assert.equal($('#connection-label').textContent,'等待 Desktop');
    assert.equal($('#messages #welcome-connect'),null);
    assert.equal($('#welcome-title').textContent,'需要怎样转换数据？');
    await click('#connect-open');
    assert.equal(modal.open,true);assert.equal($('#modal-title').textContent,'连接 Power BI');
    await click('#modal-close');
    await pollConnection('connected');assert.equal($('#welcome-connect'),null);
    draft('清洗查询的待发送草稿');
    const snapshotFields=$('#model-tree').firstChild;
    await pollConnection('disconnected');
    assert.equal($('#messages #welcome-connect'),null);
    assert.equal($('#welcome-title').textContent,'需要怎样转换数据？');
    assert.equal($('#connection-label').textContent,'等待 Desktop');
    assert.equal($('#prompt').value,'清洗查询的待发送草稿');
    assert.equal($('#model-tree').firstChild,snapshotFields);
    await click('#connect-open');
    assert.equal(modal.open,true);assert.equal($('#modal-title').textContent,'连接 Power BI');
    await click('#modal-close');
    await pollConnection('connected');
    assert.equal($('#welcome-connect'),null);assert.equal($('#prompt').value,'清洗查询的待发送草稿');
    await click('[data-mode="dax"]');
    assert.equal($('#welcome-connect'),null);
    const shortcuts=$('#prompt-actions');
    assert.equal(shortcuts.hidden,false);
    assert.deepEqual([...shortcuts.querySelectorAll('button')].map(b=>b.textContent),['生成指标','解释 DAX','优化公式']);
    await click('#prompt-actions [data-prompt="0"]');
    const starter=$('#prompt').value;
    draft(starter+'本月的采购总额');
    await click('#prompt-actions [data-prompt="1"]');
    assert.match($('#prompt').value,/请解释下面的 DAX.+\n本月的采购总额$/);
    await click('#prompt-actions [data-prompt="1"]');
    assert.equal($('#prompt').value.split('请解释下面的 DAX').length,2);
    draft('SUM(费用[金额])');
    await click('#prompt-actions [data-prompt="2"]');
    assert.match($('#prompt').value,/请检查并优化.*\nSUM\(费用\[金额\]\)$/);
    assert.equal(streams.size,0);
    assert.equal($('#context-resizer').getAttribute('aria-valuenow'),'360');
    assert.equal($('#sidebar-resizer').getAttribute('aria-valuenow'),'300');
    await click('#toggle-context');assert.equal($('#toggle-context').getAttribute('aria-expanded'),'false');
    await click('#toggle-context');assert.equal($('#toggle-context').getAttribute('aria-expanded'),'true');
    const resizeKey=new window.Event('keydown',{bubbles:true,cancelable:true});Object.assign(resizeKey,{key:'ArrowLeft'});
    $('#context-resizer').dispatchEvent(resizeKey);await tick();assert.deepEqual(layoutWrites,[{context_width:376}]);
    const leftResizeKey=new window.Event('keydown',{bubbles:true,cancelable:true});Object.assign(leftResizeKey,{key:'ArrowRight'});
    $('#sidebar-resizer').dispatchEvent(leftResizeKey);await tick();
    assert.equal($('#sidebar-resizer').getAttribute('aria-valuenow'),'316');
    assert.equal($('#context-resizer').getAttribute('aria-valuenow'),'376');
    assert.deepEqual(layoutWrites.at(-1),{sidebar_width:316});
    assert.equal($('#connection-label').textContent,'Desktop 已连接');
    assert.equal($('#active-llm').textContent,'test-service · 低强度');
    const initialProfile=semanticProfile;
    semanticProfile={...initialProfile,entries:initialProfile.entries.map(entry=>({
      ...entry,state:'confirmed',business_name:'已发生费用',aliases:['实际支出'],
    }))};
    await click('[data-open-semantics]');await click('#modal-close');
    globalThis.innerWidth=1000;window.dispatchEvent(new window.Event('resize'));
    await click('#toggle-context');
    const fieldSearch=$('#field-search'),prompt=$('#prompt');
    fieldSearch.value='实际支出';fieldSearch.dispatchEvent(new window.Event('input'));
    const hit=$('#model-tree [data-ref]');
    assert.equal(hit.querySelector('strong').textContent,'已发生费用');
    assert.equal(hit.querySelector('small').textContent,"'事实表'[金额]");
    draft('按字段排序');
    // LinkeDOM has no textarea selection API.
    prompt.selectionStart=1;prompt.selectionEnd=3;
    prompt.setRangeText=(ref,start,end)=>{prompt.value=prompt.value.slice(0,start)+ref+prompt.value.slice(end);};
    await click('#model-tree [data-ref]');
    assert.equal(prompt.value,"按'事实表'[金额]排序");
    assert.equal($('#toggle-context').getAttribute('aria-expanded'),'false');
    globalThis.innerWidth=1440;window.dispatchEvent(new window.Event('resize'));
    semanticProfile=initialProfile;
    await click('[data-open-semantics]');await click('#modal-close');
    assert.equal($('#model-tree [data-ref]'),null);
    fieldSearch.value='';fieldSearch.dispatchEvent(new window.Event('input'));
    const treeNode=$('#model-tree').firstChild;draft('重连期间保留的草稿');
    connectionStatus='reconnecting';intervals.find(timer=>timer.ms===3000).callback();await tick();await tick();
    assert.equal($('#connection-label').textContent,'自动重连中');assert.equal($('#prompt').value,'重连期间保留的草稿');
    assert.equal($('#model-tree').firstChild,treeNode);assert.equal(document.querySelector('.status-dot').classList.contains('connected'),false);
    connectionStatus='connected';connectionPort=60001;intervals.find(timer=>timer.ms===3000).callback();await tick();await tick();
    assert.equal($('#connection-label').textContent,'Desktop 已连接');assert.equal($('#model-tree').firstChild,treeNode);
    assert.equal($('#stop-button').disabled,true);assert.equal($('#stop-button').type,'button');
    // Service configuration is an editor: dismissing IME or using a chat shortcut
    // must not close it and discard the unsaved fields.
    await click('#settings-open');await click('[data-add]');
    assert.ok(modal.classList.contains('model-settings-modal'));
    assert.equal($('[data-model-advanced]').hasAttribute('open'),false);
    assert.ok($('.model-editor-footer [data-save-use]'));
    assert.equal($('.model-editor-scroll [data-save-use]'),null);
    const serviceName=$('[name="name"]');serviceName.value='尚未保存的服务配置';
    $('[name="api_key"]').value='test-only-unsaved-key';
    function appKey(target,options,handled=false){
      const event=new window.Event('keydown',{bubbles:true,cancelable:true});
      Object.assign(event,{key:'k',ctrlKey:true,metaKey:false,isComposing:false,keyCode:75,...options});
      if(handled)event.preventDefault();
      target.dispatchEvent(event);return event;
    }
    appKey(serviceName,{});
    assert.equal(modal.open,true);assert.equal($('[name="name"]'),serviceName);
    const editorCancel=new window.Event('cancel',{cancelable:true});modal.dispatchEvent(editorCancel);
    // LinkeDOM has no native dialog default action; simulate an uncancelled Escape.
    if(!editorCancel.defaultPrevented)modal.close();
    assert.equal(editorCancel.defaultPrevented,true);assert.equal(modal.open,true);
    assert.equal(serviceName.value,'尚未保存的服务配置');
    assert.equal($('[name="api_key"]').value,'test-only-unsaved-key');
    const originalBounds=modal.getBoundingClientRect;
    modal.getBoundingClientRect=()=>({left:100,right:660,top:100,bottom:700});
    const outsideClick=new window.Event('click',{bubbles:true});
    Object.assign(outsideClick,{clientX:690,clientY:280});modal.dispatchEvent(outsideClick);
    modal.getBoundingClientRect=originalBounds;
    assert.equal(modal.open,true);assert.equal(serviceName.value,'尚未保存的服务配置');
    await click('#modal-close');assert.equal(modal.open,false);
    // Escape still dismisses the service list, which has no in-progress editor.
    await click('#settings-open');
    const listCancel=new window.Event('cancel',{cancelable:true});modal.dispatchEvent(listCancel);
    assert.equal(listCancel.defaultPrevented,false);modal.close();
    draft('输入法正在编辑的草稿');
    appKey($('#prompt'),{isComposing:true});assert.equal($('#prompt').value,'输入法正在编辑的草稿');
    appKey($('#prompt'),{keyCode:229});assert.equal($('#prompt').value,'输入法正在编辑的草稿');
    appKey($('#prompt'),{},true);assert.equal($('#prompt').value,'输入法正在编辑的草稿');
    appKey($('#prompt'),{repeat:true});assert.equal($('#prompt').value,'输入法正在编辑的草稿');
    appKey($('#prompt'),{});assert.equal($('#prompt').value,'');
    await send('先建立词典再生成');
    assert.equal(streams.size,0);assert.equal($('#prompt').value,'先建立词典再生成');
    assert.ok($('#semantic-workbench'));
    assert.equal(modal.classList.contains('model-settings-modal'),false);
    assert.ok($('#semantic-workbench').textContent.includes('业务口径待确认'));
    await click('[data-build-semantics]');
    assert.ok($('#semantic-workbench').textContent.includes('测试语义完成'));
    const dictionary=$('#semantic-workbench'),dictionarySearch=$('[data-semantic-search]'),pendingOnly=$('[data-semantic-pending]');
    dictionarySearch.value='金额';dictionarySearch.dispatchEvent(new window.Event('input',{bubbles:true}));
    pendingOnly.checked=true;pendingOnly.dispatchEvent(new window.Event('change',{bubbles:true}));
    modal.scrollTop=275;
    await click('[data-semantic-preview="amount"]');
    assert.ok(dictionary.hidden);assert.ok($('#field-preview').textContent.includes('返回业务字典'));
    assert.equal($('#modal-title').textContent,'事实表[金额]');
    await click('[data-field-back]');
    assert.equal($('#semantic-workbench'),dictionary);assert.equal(dictionary.hidden,false);
    assert.equal($('[data-semantic-search]'),dictionarySearch);assert.equal(dictionarySearch.value,'金额');
    assert.equal($('[data-semantic-pending]'),pendingOnly);assert.equal(pendingOnly.checked,true);
    assert.equal(modal.scrollTop,275);assert.equal($('#modal-title').textContent,'模型语义层');
    assert.equal($('#field-preview'),null);assert.ok(modal.open);
    await click('[data-semantic-preview="amount"]');
    await click('#modal-close');
    assert.ok(modal.open);assert.equal(dictionary.hidden,false);assert.equal(modal.scrollTop,275);
    let finishPreview;pendingPreview=new Promise(resolve=>{finishPreview=resolve;});
    await click('[data-semantic-preview="amount"]');
    assert.equal($('[data-field-back]').disabled,false);
    const cancel=new window.Event('cancel',{cancelable:true});modal.dispatchEvent(cancel);
    assert.ok(cancel.defaultPrevented);assert.ok(modal.open);assert.equal(dictionary.hidden,false);
    finishPreview();await tick();await tick();
    assert.equal($('#semantic-workbench'),dictionary);assert.equal($('#field-preview'),null);
    assert.equal($('#modal-title').textContent,'模型语义层');
    assert.ok(modal.classList.contains('wide-modal'));
    assert.equal(document.querySelectorAll('#semantic-workbench [data-semantic-tab]').length,3);
    await click('[data-manage-dictionaries]');
    assert.equal($('#modal-title').textContent,'业务词典管理');
    assert.ok(dictionary.hidden);assert.ok($('#dictionary-library'));
    assert.equal(document.querySelectorAll('#dictionary-library [data-semantic-tab]').length,0);
    await click('[data-dictionary-back-to-model]');await tick();
    assert.equal($('#modal-title').textContent,'模型语义层');assert.equal(dictionary.hidden,false);
    assert.equal($('[data-semantic-search]').value,'金额');assert.equal($('[data-semantic-pending]').hasAttribute('checked'),true);
    assert.equal(modal.scrollTop,275);
    await click('[data-manage-dictionaries]');await click('#modal-close');await tick();
    assert.ok(modal.open);assert.equal(dictionary.hidden,false);assert.equal($('#dictionary-library'),null);
    await click('[data-manage-dictionaries]');await click('[data-dictionary-preview="saved-history"]');
    await click('[data-dictionary-associate]');await tick();
    assert.deepEqual(dictionaryAssociations,[{source_model_id:'saved-history',source_updated_at:'saved-revision'}]);
    assert.equal($('#modal-title').textContent,'模型语义层');assert.equal(dictionary.hidden,false);
    const dictionaryPreviewCount=previewCalls.length;
    await click('#modal-close');
    assert.equal(modal.open,false);
    draft('预览不改动这段草稿');
    await click('[data-preview-column="金额"]');
    assert.equal(modal.classList.contains('wide-modal'),false);
    assert.equal(previewCalls.length,dictionaryPreviewCount+1);
    assert.deepEqual(previewCalls.at(-1),{table:'事实表',column:'金额',search:'',limit:50});
    assert.equal($('[data-field-back]'),null);
    assert.ok($('#modal-body').textContent.includes('125'));
    assert.ok($('#modal-title').textContent.includes('事实表[金额]'));
    assert.equal($('#prompt').value,'预览不改动这段草稿');
    await click('#modal-close');
    await click('[data-mode="analysis"]');assert.equal($('#page-title').textContent,'数据分析助手');
    const imageFile=Object.assign(new Blob(['screenshot'],{type:'image/png'}),{name:'截图.png'});
    const paste=new window.Event('paste',{bubbles:true,cancelable:true});
    Object.defineProperty(paste,'clipboardData',{value:{items:[{kind:'file',type:'image/png',getAsFile:()=>imageFile}]}});
    $('#prompt').dispatchEvent(paste);await tick();await tick();
    assert.equal(uploads.length,1);assert.equal($('[data-image-drafts]').querySelectorAll('.image-draft').length,1);
    await click('[data-mode="dax"]');assert.equal($('[data-image-drafts]').hidden,true);
    await click('[data-mode="analysis"]');assert.equal($('[data-image-drafts]').querySelectorAll('.image-draft').length,1);
    await send('分析请求');const analysis=streams.get('c1');assert.ok(analysis);
    assert.equal(shortcuts.hidden,true);
    assert.deepEqual(analysis.body.image_ids,[imageMeta.id]);assert.equal(analysis.body.images,undefined);
    assert.equal($('[data-image-drafts]').hidden,true);
    assert.ok($('#messages').querySelector('.message-image img'));
    await click('[data-open-image]');assert.ok($('#modal-body').querySelector('.image-full-preview'));await click('#modal-close');
    analysis.emit({type:'start',message_id:'answer-c1'});analysis.emit({type:'delta',text:'第一段分析。'});await tick();await tick();
    const streamingReply=$('#messages article.message.assistant');
    await click('#language-toggle');
    assert.equal(analysis.body.language,'zh-CN');
    assert.equal($('#page-title').textContent,'Data Analysis');
    assert.equal($('#messages article.message.assistant'),streamingReply);
    assert.ok(streamingReply.textContent.includes('第一段分析。'));
    assert.match($('#messages article.message.user').textContent,/分析请求/);
    await click('#language-toggle');
    await pollConnection('disconnected');
    assert.equal($('#messages article.message.assistant'),streamingReply);
    assert.ok(streamingReply.textContent.includes('第一段分析。'));assert.equal($('#welcome-connect'),null);
    await pollConnection('connected');
    assert.equal($('#send-button').disabled,true);
    assert.equal($('#stop-button').disabled,false);assert.equal($('#send-button').getAttribute('aria-label'),'发送消息');
    await click('[data-mode="dax"]');draft('DAX 页面草稿');
    assert.equal($('#page-title').textContent,'DAX 助手');assert.equal($('#send-button').disabled,false);
    assert.equal($('#stop-button').disabled,true);
    assert.equal($('#background-generations').hidden,false);
    analysis.emit({type:'delta',text:'后台续写。'});await tick();await tick();
    assert.ok(!$('#messages').textContent.includes('后台续写'));
    await click('[data-mode="analysis"]');
    assert.ok($('#messages').textContent.includes('第一段分析。后台续写。'));
    assert.equal($('#send-button').disabled,true);
    await click('[data-mode="dax"]');assert.equal($('#prompt').value,'DAX 页面草稿');
    await click('#language-toggle');
    await send('DAX 请求');const dax=streams.get('c2');assert.ok(dax);assert.equal($('#send-button').disabled,true);
    assert.equal(dax.body.language,'en');assert.equal(dax.body.content,'DAX 请求');
    await click('#language-toggle');
    assert.equal($('#refresh-model').disabled,true);
    analysis.emit({type:'done'});analysis.controller.close();await tick();await tick();await tick();
    assert.equal($('#page-title').textContent,'DAX 助手');assert.equal($('#send-button').disabled,true);
    assert.ok(!$('#messages').textContent.includes('第一段分析'));
    assert.ok(document.querySelector('.history-task.complete'));
    dax.emit({type:'start',message_id:'answer-c2'});dax.emit({type:'delta',text:'DAX 回复。'});
    dax.emit({type:'artifacts',artifacts:[{id:'measure-test',kind:'dax_measure',name:'候选金额',home_table:'事实表',
      expression:'SUM(事实表[金额])',validation:{ok:true,run_verified:true,errors:[],warnings:[]}},
      {id:'column-test',kind:'dax_column',name:'新金额列',home_table:'事实表',expression:'事实表[金额] * 2',
        validation:{ok:true,run_verified:true,verification_scope:'row_sample',sample:'50 行',errors:[],warnings:['仅抽样检查']}}]});
    dax.emit({type:'done'});dax.controller.close();await tick();await tick();await tick();
    assert.equal($('#send-button').disabled,false);assert.ok($('#messages').textContent.includes('DAX 回复。'));
    assert.equal($('#history-context progress').getAttribute('value'),'10');
    await click('[data-apply="measure-test"]');
    assert.equal($('#write-measure-name').value,'候选金额');assert.equal($('#write-home-table').value,'事实表');
    $('#write-measure-name').value='   ';await click('#confirm-write');assert.equal(writes.length,0);
    $('#write-measure-name').value='自定义金额';$('#write-measure-name').dispatchEvent(new window.Event('input'));
    $('#write-home-table').value='度量表';$('#write-home-table').dispatchEvent(new window.Event('change'));
    $('#overwrite-measure').checked=true;
    assert.ok($('#write-target-notice').textContent.includes('自定义金额，存放于 度量表'));
    const writeName=$('#write-measure-name');modal.scrollTop=160;
    await click('#modal [data-code-toggle-wrap]');await click('#modal [data-code-expand]');
    assert.equal(reader.open,true);assert.equal(modal.open,true);
    assert.equal($('#code-reader code').textContent,'SUM(事实表[金额])');
    assert.equal($('#code-reader .code-block').dataset.codeWrapped,'false');
    await click('[data-code-reader-close]');
    assert.equal(reader.open,false);assert.equal($('#write-measure-name'),writeName);
    assert.equal(writeName.value,'自定义金额');assert.equal($('#overwrite-measure').checked,true);
    assert.equal(modal.scrollTop,160);
    await click('#confirm-write');
    assert.equal(modal.open,true);assert.equal($('#confirm-write').disabled,false);
    assert.equal($('#write-measure-name').value,'自定义金额');assert.equal($('#write-home-table').value,'度量表');
    await click('#confirm-write');
    assert.deepEqual(writes.at(-1),{name:'自定义金额',home_table:'度量表',overwrite:true});
    assert.equal(modal.open,false);assert.ok($('#messages').textContent.includes('自定义金额'));
    assert.ok($('[data-apply="measure-test"]').textContent.includes('已写入模型'));
    assert.ok($('#messages').textContent.includes('计算列 · 事实表[新金额列]'));
    assert.ok($('#messages').textContent.includes('Desktop 行上下文抽样通过'));
    await click('[data-apply="column-test"]');
    assert.ok($('#modal-body').textContent.includes('计算列名称')&&$('#modal-body').textContent.includes('所属表'));
    assert.ok($('#modal-body').textContent.includes('执行完整计算'));
    assert.equal($('#overwrite-measure'),null);
    assert.equal($('#write-measure-name').value,'新金额列');assert.equal($('#write-home-table').value,'事实表');
    $('#write-measure-name').value='实际计算列';$('#write-measure-name').dispatchEvent(new window.Event('input'));
    await click('#confirm-write');
    assert.deepEqual(writes.at(-1),{name:'实际计算列',home_table:'事实表',overwrite:false});
    assert.ok($('#messages').textContent.includes('计算列 · 事实表[实际计算列]'));
    assert.ok($('[data-apply="column-test"]').textContent.includes('已写入模型'));
    await click('[data-conversation="c1"]');
    assert.equal($('#page-title').textContent,'数据分析助手');
    assert.equal($('#history-context [data-percent]').textContent,'12%');
    assert.ok($('#messages').textContent.includes('第一段分析。后台续写。'));
    assert.equal(analysis.body.llm_profile_id,'profile');
    assert.ok(!$('#toasts').textContent.includes('请等待本次响应完成'));

    await send('先讨论费用口径');
    const firstQuestion=streams.get('c1');
    const card={topic:'费用分类',question:'personnel 费用采用哪个分类字段？',context:'成本中心：0257',answered:false,
      options:[{id:'A',label:'费用类别',value:'按 CE Category 筛选',detail:'费用类别字段'},
        {id:'B',label:'一级分类',value:'按 Class 1 筛选',detail:'一级分类字段'}]};
    firstQuestion.emit({type:'start',message_id:'card-1'});
    firstQuestion.emit({type:'field_previews',records:[fieldRecord]});await tick();await tick();
    assert.equal($('#messages').querySelector('[data-field-evidence]'),null);
    firstQuestion.emit({type:'field_previews',records:[fieldRecord,{...fieldRecord,id:'field-alternative',label:'F2',column:'成本'}]});
    await tick();await tick();
    assert.ok($('#messages').querySelector('[data-field-evidence]'));
    firstQuestion.emit({type:'clarification',clarification:card});
    firstQuestion.emit({type:'delta',text:'存储用的问题及选项，不应在卡片上方重复显示。'});
    firstQuestion.emit({type:'done'});firstQuestion.controller.close();await tick();await tick();await tick();
    assert.equal(document.querySelectorAll('[data-clarification] h3').length,1);
    assert.ok(!$('#messages').textContent.includes('存储用的问题'));
    assert.ok($('#messages').querySelector('[data-field-evidence]'));
    await click('[data-field-evidence] [data-preview-column]');assert.equal(previewCalls.length,dictionaryPreviewCount+2);
    await click('#modal-close');
    const choice=$('[data-clarification-choice][value="B"]');choice.checked=true;
    choice.dispatchEvent(new window.Event('change',{bubbles:true}));await tick();await tick();
    $('[data-clarification-supplement]').value='personnel，保留 0257';
    $('[data-clarification-supplement]').dispatchEvent(new window.Event('input',{bubbles:true}));
    draft('独立的聊天草稿');await click('[data-mode="dax"]');await click('[data-mode="analysis"]');
    assert.ok($('[data-clarification-choice][value="B"]').hasAttribute('checked'));
    assert.equal($('[data-clarification-supplement]').value,'personnel，保留 0257');
    await click('[data-confirm-clarification="card-1"]');
    const continuation=streams.get('c1');assert.notEqual(continuation,firstQuestion);
    assert.deepEqual(continuation.body.clarification_reply,{message_id:'card-1',option_id:'B',supplement:'personnel，保留 0257'});
    assert.equal($('#prompt').value,'独立的聊天草稿');
    assert.equal($('#send-button').disabled,true);
    continuation.emit({type:'start',message_id:'card-2'});
    continuation.emit({type:'clarification',clarification:{...card,topic:'时间范围',question:'采用哪个时间范围？'}});
    continuation.emit({type:'delta',text:'下一项待确认。'});
    continuation.emit({type:'done'});continuation.controller.close();await tick();await tick();await tick();
    assert.equal(document.querySelectorAll('[data-confirm-clarification]').length,1);
    assert.equal($('[data-confirm-clarification]').dataset.confirmClarification,'card-2');
    assert.equal($('#prompt').value,'独立的聊天草稿');
    await send('中止测试');const stopped=streams.get('c1');
    stopped.emit({type:'start',message_id:'stopped-answer'});stopped.emit({type:'delta',text:'这段文字需要保留。'});
    await tick();await tick();
    assert.equal($('#stop-button').disabled,false);assert.equal($('#send-button').disabled,true);
    await click('#stop-button');await tick();await tick();
    assert.equal(cancellations.at(-1).generation_id,stopped.body.generation_id);
    assert.equal($('#stop-button').disabled,true);assert.equal($('#send-button').disabled,false);
    assert.ok($('#messages').textContent.includes('这段文字需要保留。'));
    assert.ok($('#messages').textContent.includes('已中止'));

    // A stale/unfinished delta must never block sending when a historical dictionary exists.
    for(const status of ['inventory','building','error']){
      semanticProfile={...semanticProfile,status,coverage:0,has_history:true,entries:semanticProfile.entries.map(e=>({
        ...e,state:'unresolved',meaning:'',previous_definition:{meaning:'原有金额定义',state:'confirmed'}}))};
      await click('[data-open-semantics]');await click('#modal-close');
      const previous=streams.get('c1');await send('使用历史语义继续提问 '+status);
      const current=streams.get('c1');assert.notEqual(current,previous);
      assert.equal(current.body.content,'使用历史语义继续提问 '+status);
      assert.equal(modal.open,false);assert.equal($('#prompt').value,'');
      current.emit({type:'start',message_id:'delta-'+status});current.emit({type:'delta',text:'按可用语义回答。'});
      current.emit({type:'done'});current.controller.close();await tick();await tick();await tick();
    }

    // Semantic preflight owns the send before any await; newer drafts remain editable.
    let releaseSemantics;
    pendingSemantics=new Promise(resolve=>{releaseSemantics=resolve;});
    const semanticCount=semanticRequests.length,messageCount=messages.get('c1').length;
    draft('只能提交一次的需求');
    const preparing=$('#composer-form').onsubmit({preventDefault(){}});
    await tick();await tick();
    assert.equal($('#send-button').disabled,true);
    assert.equal($('#refresh-model').disabled,true);
    assert.equal($('#stop-button').disabled,true);
    await $('#composer-form').onsubmit({preventDefault(){}});
    assert.equal(semanticRequests.length,semanticCount+1);
    const syncCount=syncRequests.length;
    await click('#refresh-model');assert.equal(syncRequests.length,syncCount);
    draft('检查期间新输入的草稿');
    releaseSemantics();await tick();await tick();
    const single=streams.get('c1');
    assert.equal(single.body.content,'只能提交一次的需求');
    assert.equal($('#prompt').value,'检查期间新输入的草稿');
    single.emit({type:'done'});single.controller.close();await preparing;
    assert.equal(messages.get('c1').length,messageCount+2);
    assert.equal(semanticRequests.length,semanticCount+1);
    assert.equal($('#send-button').disabled,false);
    await click('[data-mode="dax"]');await click('[data-mode="analysis"]');
    assert.equal($('#prompt').value,'检查期间新输入的草稿');

    // A failed check unlocks the composer and preserves the request for retry.
    let rejectSemantics;
    pendingSemantics=new Promise((resolve,reject)=>{rejectSemantics=reject;});
    draft('检查失败后保留的需求');
    const failedPreflight=$('#composer-form').onsubmit({preventDefault(){}});
    await tick();rejectSemantics(new Error('测试语义检查失败'));await failedPreflight;
    assert.equal($('#send-button').disabled,false);assert.equal($('#refresh-model').disabled,false);
    assert.equal($('#prompt').value,'检查失败后保留的需求');
    assert.equal(streams.get('c1'),single);

    // Navigating away during the check must not send into or overwrite another view.
    pendingSemantics=new Promise(resolve=>{releaseSemantics=resolve;});
    const abandoned=$('#composer-form').onsubmit({preventDefault(){}});
    await tick();await click('[data-mode="dax"]');draft('另一个工作区的输入');
    releaseSemantics();await abandoned;
    assert.equal($('#prompt').value,'另一个工作区的输入');
    assert.equal(streams.get('c1'),single);
    await click('[data-mode="analysis"]');
    assert.equal($('#prompt').value,'检查失败后保留的需求');assert.equal($('#send-button').disabled,false);

    // Synchronization keeps the conversation, history and edits, even after navigation.
    const conversationCount=conversations.length;
    const unsentImage=new window.Event('paste',{bubbles:true,cancelable:true});
    Object.defineProperty(unsentImage,'clipboardData',{value:{items:[{kind:'file',type:'image/png',getAsFile:()=>imageFile}]}});
    $('#prompt').dispatchEvent(unsentImage);await tick();await tick();
    assert.equal($('[data-image-drafts]').querySelectorAll('.image-draft').length,1);
    draft('同步前草稿');let releaseSync;
    pendingSync=new Promise(resolve=>{releaseSync=resolve;});
    await click('#refresh-model');assert.equal($('#send-button').disabled,true);
    assert.equal($('#refresh-model').disabled,true);
    draft('同步期间继续输入的草稿');await click('[data-mode="dax"]');draft('另一个页面的草稿');
    const foreignTree=$('#model-tree').firstChild;
    releaseSync();await tick();await tick();await tick();
    assert.equal($('#page-title').textContent,'DAX 助手');assert.equal($('#prompt').value,'另一个页面的草稿');
    assert.equal($('#model-tree').firstChild,foreignTree);
    await click('[data-conversation="c1"]');
    assert.equal($('#prompt').value,'同步期间继续输入的草稿');assert.equal(conversations.length,conversationCount);
    assert.equal(syncRequests.at(-1).conversationId,'c1');assert.ok($('#model-tree').textContent.includes('同步新增字段'));
    assert.ok($('#messages').textContent.includes('第一段分析。后台续写。'));
    assert.ok($('#messages').textContent.includes('同步前回复'));
    assert.equal($('[data-image-drafts]').querySelectorAll('.image-draft').length,1);
    const imageDraft=$('[data-image-drafts]').querySelector('.image-draft');
    const imageKey=imageDraft.dataset.imageKey,imageSource=imageDraft.querySelector('img').getAttribute('src');
    const article=$('#messages').querySelector('article.message.assistant');
    const contentNode=article.querySelector('.message-content'),caption=$('#conversation-caption').textContent;
    await click('#refresh-model');
    assert.equal($('#messages').querySelector('article.message.assistant'),article);
    assert.equal(article.querySelector('.message-content'),contentNode);
    assert.equal($('[data-image-drafts]').querySelector('.image-draft').dataset.imageKey,imageKey);
    assert.equal($('[data-image-drafts]').querySelector('img').getAttribute('src'),imageSource);
    assert.equal($('#conversation-caption').textContent,caption);
    assert.equal($('#prompt').value,'同步期间继续输入的草稿');assert.equal(conversations.length,conversationCount);
    failSync=true;const successfulModel=conversations.find(c=>c.id==='c1').model_id;
    await click('#refresh-model');
    assert.equal(conversations.find(c=>c.id==='c1').model_id,successfulModel);
    assert.equal($('#send-button').disabled,false);assert.equal($('#refresh-model').disabled,false);
    assert.equal($('#prompt').value,'同步期间继续输入的草稿');
    await send('同步后在原对话继续');const followup=streams.get('c1');
    assert.equal(conversations.length,conversationCount);assert.equal(followup.body.content,'同步后在原对话继续');
    followup.emit({type:'start',message_id:'after-sync'});followup.emit({type:'delta',text:'使用新结构继续回答。'});
    followup.emit({type:'done'});followup.controller.close();await tick();await tick();await tick();
    assert.ok(!$('#messages').lastElementChild.querySelector('.message-label').textContent.includes('同步前回复'));
    await click('#new-chat');draft('尚未发送的草稿');await click('#refresh-model');
    assert.equal(conversations.length,conversationCount);assert.equal($('#prompt').value,'尚未发送的草稿');
    assert.ok(syncRequests.at(-1).modelId);
    await click('#connect-open');
    assert.ok($('#manage-dictionaries'));
    await click('#manage-dictionaries');
    assert.ok($('#dictionary-library').textContent.includes('历史费用模型'));
    await click('[data-dictionary-delete="saved-history"]');
    assert.equal(dictionaryDeletes.length,0);
    await click('[data-dictionary-delete-confirm="saved-history"]');
    assert.equal(dictionaryDeletes.length,1);
    await click('#modal-close');
    assert.equal($('#prompt').value,'尚未发送的草稿');
    // Template runs open a separate analysis and preserve the original conversation draft.
    await click('#analysis-templates-open');await click('[data-template-run="saved-analysis"]');
    const runMonth=$('[data-template-value="月份"]');
    assert.equal(runMonth.value,'2026-10');
    runMonth.value='2026-11';runMonth.dispatchEvent(new window.Event('input',{bubbles:true}));
    assert.ok($('[data-template-preview]').textContent.includes('2026-11'));
    const runForm=$('[data-template-run-form]');runForm.reportValidity=()=>true;
    runForm.dispatchEvent(new window.Event('submit',{bubbles:true,cancelable:true}));
    await tick();await tick();await tick();await tick();
    assert.equal(modal.open,false);assert.equal($('#conversation-caption').textContent,'月度分析模板');
    assert.ok($('#messages').textContent.includes('模板运行取得新结果'));
    const resultEvidence=$('[data-evidence="template-query"]');resultEvidence.setAttribute('open','');
    await click('[data-table-expand="template-query"]');assert.equal(tableReader.open,true);
    assert.equal($('#table-reader td').textContent,'250');
    appKey($('#table-reader'),{});assert.equal($('#conversation-caption').textContent,'月度分析模板');
    await click('[data-table-reader-close]');assert.equal(tableReader.open,false);
    assert.equal($('[data-evidence="template-query"]'),resultEvidence);assert.ok(resultEvidence.hasAttribute('open'));
    await click('[data-save-analysis-template="template-run-answer"]');
    assert.equal($('[name="name"]').value,'2026-11 月度金额');
    assert.equal($('[name="prompt"]').value,'分析 {{月份}} 的金额');
    assert.equal($('[data-template-parameter-count]').textContent,'1 个可填写参数');
    assert.equal($('[data-template-default="月份"]').value,'2026-11');
    assert.equal($('[data-template-editor-preview]').textContent,'分析 2026-11 的金额');
    await click('#modal-close');await click('#template-return');
    assert.equal($('#prompt').value,'尚未发送的草稿');
    const previous=messages.get('c1');
    previous.push({id:'partial-ui',role:'assistant',content:'已保留总额 [Q1]',status:'partial',analysis_resume:'checkpoint1'});
    const savedCount=previous.length;
    await click('[data-conversation="c1"]');
    assert.equal($('[data-resume-analysis="partial-ui"]').textContent,'继续未完成部分');
    draft('留给下一题的草稿');
    await click('[data-resume-analysis="partial-ui"]');await tick();await tick();
    assert.equal(messages.get('c1').length,savedCount);
    assert.ok($('#messages').textContent.includes('已补齐分月明细 [Q2]'));
    assert.equal($('[data-resume-analysis]'),null);
    assert.equal($('#prompt').value,'留给下一题的草稿');
  } finally {
    Object.defineProperty(selectProto,'value',valueDescriptor);
    for(const [key,descriptor] of Object.entries(savedGlobals)){
      if(descriptor)Object.defineProperty(globalThis,key,descriptor);else delete globalThis[key];
    }
  }
});
