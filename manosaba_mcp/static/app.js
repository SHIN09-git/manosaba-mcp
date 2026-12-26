import {$,$$,esc,icon,button,iconbtn,labels,noteKinds,visibleKinds,tag,refs,modal,dialog,
  field,submit,bindForm,request,post,toast,error,params,time,sourceName} from './ui.js';
import {editNote,observation,guess,reveal,connect,discuss,settings,showShot} from './dialogs.js';
import {openCompanion,refreshCompanion} from './companion.js';

const titles={journal:'现场笔录',people:'人物证词',notes:'案件笔记',seal:'密封推理'};
const subtitles={journal:'TRANSCRIPT',people:'WITNESSES',notes:'CASE NOTES',seal:'PREDICTIONS'};
const tl=$('#timeline');
let state,view='journal',kind='',query='',speaker='',selected=new Set(),timer;
let before=null,displayed=[],generation=0,pollSeq=0,filterTimer;
const pad=n=>String(n).padStart(3,'0');
const caseId=()=>state.case_id;
const selectedIds=()=>[...selected].sort((a,b)=>a-b);
const guardCase=cid=>{if(cid!==caseId())throw Error('已换案，请重新选择记录。')};
const mobileChat=()=>'<button class="link mobile-only" data-action="companion" aria-label="和豆子聊天">'+icon('chat')+'<span>聊天</span></button>';
$$('i[data-icon]').forEach(i=>{i.outerHTML=icon(i.dataset.icon)});

function showAccess(msg){
  $('#app').hidden=true;$('#access').hidden=false;$('#accessInfo').textContent=msg;
}
async function init(){
  const code=location.hash.slice(1);
  if(code)history.replaceState(null,'',location.pathname);
  try{
    const health=await request('/health');
    if(code||health.demo){
      try{await request('/ui/session',{method:'POST',headers:{Authorization:'Bearer '+code}})}
      catch(e){if(e.status!==401)throw e}
    }
    await refresh(true);
    $('#app').hidden=false;$('#access').hidden=true;
    if(state.count&&!state.demo)tl.scrollTop=tl.scrollHeight;
    schedule();
  }catch(e){
    showAccess(e.status===401?'请双击项目目录中的「魔裁陪玩.cmd」。启动脚本会在本机打开有权限的玩家面板。':'无法连接同席，请启动本机服务后刷新。');
    if(e.status!==401)console.error(e);
  }
}
function schedule(){
  clearTimeout(timer);
  timer=setTimeout(async()=>{
    try{await refresh(false)}
    catch(e){
      if(e.status===401){modal.close();showAccess('面板会话已结束，请重新双击「魔裁陪玩.cmd」。');return}
      $('#stateDot').className='error';$('#stateLabel').textContent='连接中断';$('#stateHint').textContent='正在重连';
      if(state)state.revision='';
    }
    schedule();
  },document.hidden?4500:state?.companion?.busy?140:state?.companion?.active?500:1400);
}
document.addEventListener('visibilitychange',()=>{if(state&&!document.hidden){refresh(false).catch(error);schedule()}});
async function refresh(force=false){
  const seq=++pollSeq;
  const fresh=await request('/ui/state?revision='+(force?'':state?.revision||''));
  if(!fresh||seq!==pollSeq)return;
  const changed=state&&state.case_id!==fresh.case_id;
  const added=state&&state.count!==fresh.count;
  const wasPinned=tl.scrollHeight-tl.scrollTop-tl.clientHeight<75;
  if(changed){
    if(modal.open)modal.close();
    reset('journal');tl.replaceChildren();$('#sidebarNotes').replaceChildren();
  }
  const prior=state;
  state=fresh;
  updateChrome();
  refreshCompanion(state,prior);
  if(!prior||changed||force||added||view==='seal'){
    if(!prior||changed)renderHeader();
    await renderList(changed||!prior?'start':wasPinned&&view==='journal'&&!query&&!kind?'bottom':'keep');
  }
  if(added&&!changed&&fresh.notes.some(e=>e.seq>prior.count&&e.source==='partner'&&e.kind==='conflict')){
    toast('豆子记下了一处疑点，可以在案件笔记中查看。');
  }
}
function updateChrome(){
  $('#caseTitle').textContent=state.title;
  $('.mobile-case span').textContent=state.title;
  $('#eventN').textContent=state.observation_count||'';
  $('#noteN').textContent=state.note_count||'';
  $('#sealDot').hidden=!(state.seals.partner&&!state.seals.revealed);
  const cap=state.capture;
  $('#stateDot').className=state.demo?'demo':cap.state;
  $('#stateLabel').textContent=state.demo?'练习模式':cap.state==='error'?'正在重试':cap.message;
  $('#stateHint').textContent=state.demo?'原创案件 · 不读取游戏':cap.state==='error'?cap.message:
    cap.state==='live'?'仅识别游戏窗口':cap.state==='off'?'自动采集已停':'支持窗口化与无边框模式';
  $('#lookBtn').hidden=state.demo||cap.state!=='live';
  $('#watchBtn').innerHTML=state.demo?icon('info')+'玩法说明':cap.enabled?icon('pause')+'暂停同步':icon('play')+'开始同步';
  $('#watchBtn').classList.toggle('primary',state.demo||!cap.enabled);
  $('#watchBtn').classList.toggle('outline',!state.demo&&cap.enabled);
  $('#sidebarNotes').innerHTML=state.notes.length?
    state.notes.slice(-5).reverse().map(e=>'<article class="jot"><div class="byline">'+tag(e.kind)+'<small>'+sourceName(e.source)+'</small></div>'+
      '<button class="note-open" data-action="ref" data-id="'+e.seq+'">'+esc(e.text)+'</button>'+refs(e.refs)+'</article>').join('')+
      '<div class="hint">'+button('all-notes','查看全部笔记','arrow','link')+'</div>':
    '<div class="hint">'+icon('cite')+'<p>点笔录旁的引用图标，把证词和物证放进同一条笔记。豆子记下的疑点也会出现在这里。</p></div>';
}
function reset(next){
  view=next;kind='';query='';speaker='';before=null;displayed=[];selected.clear();generation++;
  clearTimeout(filterTimer);
}
function renderHeader(){
  $$('nav button').forEach(b=>{
    b.classList.toggle('active',b.dataset.view===view);
    if(b.dataset.view===view)b.setAttribute('aria-current','page');else b.removeAttribute('aria-current');
  });
  $('#folio').textContent='NO. '+pad(caseId())+'   /   '+subtitles[view];
  $('#pageTitle').textContent=titles[view];
  $('#pageActions').innerHTML=({journal:searchBar(),notes:button('note','记一笔','plus','primary'),people:searchBar(),seal:''})[view];
  const search=$('#search');
  if(search)search.oninput=()=>{
    query=search.value.trim();clearTimeout(filterTimer);
    filterTimer=setTimeout(()=>renderList('start').catch(error),160);
  };
  filters();footer();
}
function searchBar(){
  return '<label class="search">'+icon('search')+'<input id="search" type="search" aria-label="搜索本案" maxlength="120" placeholder="'+(view==='people'&&!speaker?'搜索人物':'搜索原文或 #号')+'" value="'+esc(query)+'"></label>';
}
function filters(){
  const types=view==='journal'?['','line','testimony','evidence','scene','choice']:
    view==='notes'?['',...noteKinds]:[];
  $('#filters').innerHTML=speaker?button('people','所有人物','chevron','link')+'<span class="tag">'+esc(speaker)+'</span>':
    types.map(t=>'<button class="chip '+(t===kind?'active':'')+'" data-filter="'+t+'">'+(labels[t]||'全部')+'</button>').join('');
}
function footer(){
  const el=$('#footer');
  if(selected.size)el.innerHTML=button('clear','取消选中','close','link')+button('note','引用 '+selected.size+' 条记笔记','edit','primary');
  else if(view==='journal'||view==='people'){
    el.innerHTML=button('observation','手动补录','plus','link')+mobileChat()+
      '<span class="small">'+(state.demo?'练习记录仅本次保留':'已自动保存在本机')+'</span>'+button('note','记一笔','edit','outline');
  }else el.innerHTML=view==='notes'?mobileChat()+button('discuss','整理问题','chat','outline'):'';
}
function journalEntry(e,detail=false){
  const note=noteKinds.includes(e.kind);
  const by=e.speaker||(note?sourceName(e.source):e.kind==='reveal'?'本案已揭晓':e.kind==='line'?'旁白':'现场');
  const checked=selected.has(e.seq);
  const actions=detail||e.superseded_by||e.kind==='reveal'?'':'<div class="entry-actions">'+
    (!note||e.source==='player'?iconbtn('edit',note?'更新笔记':'校对原文','edit','data-id="'+e.seq+'"'):'')+
    '<button type="button" class="icon-button '+(checked?'selected':'')+'" data-action="select" data-id="'+e.seq+'" aria-pressed="'+checked+'" aria-label="引用第 '+e.seq+' 条" title="引用到笔记">'+icon(checked?'check':'cite')+'</button></div>';
  const status=e.confidence!=null&&e.confidence<.90?'<span class="tag uncertain">待核对</span>':'';
  return '<article class="entry '+(checked&&!detail?'is-checked ':'')+(e.superseded_by?'is-stale':'')+'" data-entry="'+e.seq+'">'+
    '<button class="num" data-action="ref" data-id="'+e.seq+'">#'+pad(e.seq)+'</button>'+
    '<div><div class="byline"><strong>'+esc(by)+'</strong>'+(e.kind!=='line'?tag(e.kind):'')+status+
    (e.replaces?'<small>修订 #'+e.replaces+'</small>':'')+
    '<time>'+time(e.at)+'</time>'+actions+'</div><p class="copy">'+esc(e.text)+'</p>'+
    refs([...e.refs,...[e.superseded_by,e.replaces].filter(Boolean)])+'</div></article>';
}
function empty(){
  const filtered=query||kind||speaker;
  let title='等待第一句对白',body='游戏窗口出现后，同席会自动记录已显示的对白。',cta='';
  if(filtered){title='没有匹配的记录';body='换个关键词，或清除当前筛选。';cta=button('reset','清除筛选','','outline')}
  else if(view==='notes'){title='还没有案件笔记';body='可以先留下一个问题，或从现场笔录中选几条原文作依据。';cta=button('note','记下第一个问题','edit','outline')}
  else if(view==='people'){title='还没有人物证词';body='有姓名的对白和证词会按人物归档。可先补录一条带姓名的对白。';cta=button('observation','手动补录','plus','outline')}
  else if(state.demo){title='这是一个新练习案件';body='点击案名可以回到雨夜放映室。';cta=button('observation','添加第一条','plus','outline')}
  else if(state.capture.state==='live'){body='正在等对白稳定。若画面已有文字，请检查识别框。';cta=button('settings','检查识别框','tune','outline')}
  else{
    if(!state.capture.enabled)body='开始同步后，同席只识别魔裁游戏窗口里的文字。也可以手动补录线索。';
    cta=button('game','从 Steam 启动魔裁','play','primary');
  }
  return '<div class="empty"><img src="/static/letter.svg" alt=""><h2>'+title+'</h2><p>'+body+'</p>'+cta+'</div>';
}
function peopleView(){
  const people=state.people.filter(p=>p.speaker.toLowerCase().includes(query.toLowerCase()));
  if(!people.length)return empty();
  return '<div class="people-grid">'+people.map(p=>'<button class="person" data-person="'+esc(p.speaker)+'"><small>'+p.count+' 条</small><b>'+esc(p.speaker)+'</b><p>'+esc(p.latest)+'</p></button>').join('')+'</div>';
}
function sealView(){
  const s=state.seals;
  const roles=[['player','你的推理'],['partner','豆子的推理']];
  if(s.revealed)return '<div class="seal-page"><h2>真相揭晓</h2><blockquote>'+esc(s.truth)+'</blockquote>'+
    roles.map(([k,label])=>{
      const a=s.answers[k];
      return '<section class="seal-answer"><h3>'+label+' · '+esc(a.suspect)+'（'+a.confidence+'%）</h3><p>手法　'+esc(a.method)+'</p><p>动机　'+esc(a.motive)+'</p><small>封存回执 '+a.receipt+'</small></section>';
    }).join('')+'</div>';
  return '<div class="seal-page"><div class="seal-lead"><img alt="" src="/static/letter.svg"><div><h2>各自推理，一起揭晓</h2><p>在真相揭晓前，分别选定嫌疑人，写下手法、动机和把握。每人每案只有一次机会。</p></div></div>'+
    '<div class="envelopes">'+roles.map(([k,label])=>'<div class="envelope '+(s[k]?'sealed':'')+'">'+icon(s[k]?'lock':'mail')+'<h3>'+label+'</h3><small>'+(s[k]?'已封存':'尚未提交')+'</small></div>').join('')+'</div>'+
    (!s.player?button('guess','封存我的推理','lock','primary full'):s.partner?button('reveal','剧情已揭晓，打开两份推理','mail','primary full'):
    '<div class="notice">你的答案已密封。现在可以请豆子用 seal 提交自己的推理。</div>')+
    '<p class="footnote">你的答案只在这里填写，不要发到聊天里。部分客户端会展示豆子的工具参数，建议你先封存。</p></div>';
}
async function renderList(mode='start'){
  const gen=++generation,pos=tl.scrollTop,prevH=tl.scrollHeight;
  let html;
  if(view==='seal')html=sealView();
  else if(view==='people'&&!speaker)html=peopleView();
  else{
    const id=/^#\d+$/.test(query)?Number(query.slice(1)):null;
    let result;
    if(!query&&!speaker&&!kind&&view==='journal'&&mode!=='older'&&displayed.length<=36){
      const batch=state.events.filter(e=>!e.superseded_by&&visibleKinds.includes(e.kind));
      result={events:batch,before:state.observation_count>batch.length?state.events[0]?.seq:null};
    }else{
      result=await request('/v1/find?'+params({q:id?'':query,speaker,kind:kind||(view==='notes'?'notes':view==='journal'&&!id?'observations':''),
        before:mode==='older'?before:null,at:id,limit:id?1:36,case_id:caseId()}));
      if(gen!==generation)return;
    }
    if(mode==='older')displayed=result.events.concat(displayed);
    else if(mode==='keep'&&displayed.length>36){
      const start=result.events[0]?.seq||1;
      const stale=new Set(result.events.map(e=>e.replaces));
      displayed=displayed.filter(e=>e.seq<start&&!stale.has(e.seq)).concat(result.events);
    }else displayed=result.events;
    before=mode==='keep'&&displayed.length>36?before:result.before;
    html=(before?button('older','读取更早的记录','','link').replace('class="link"','class="link load-more"'):'')+
      (displayed.length?displayed.map(e=>journalEntry(e)).join(''):empty());
  }
  if(gen!==generation)return;
  tl.innerHTML=html;
  tl.scrollTop=mode==='bottom'?tl.scrollHeight:mode==='keep'?pos:mode==='older'?tl.scrollHeight-prevH+pos:0;
  footer();
}
async function change(next){
  reset(next);renderHeader();await renderList(next==='journal'&&!state.demo?'bottom':'start');
}
function chooseCase(){
  dialog('切换案件','<div class="cases">'+state.cases.map(c=>'<button class="case-row '+(c.id===caseId()?'active':'')+'" data-case="'+c.id+'"><strong>'+esc(c.title)+'</strong><small>'+c.counter+' 条记录</small></button>').join('')+'</div><div class="ornament"><i></i></div>'+
    '<form>'+field('title','新建一个独立案件','输入案名')+'<small>换案时暂停同步，旧案保留。重新开局时，聊天客户端也请新开对话。</small>'+submit('新建并切换')+'</form>');
  bindForm(async d=>{await post('/ui/cases',d);await finished('新案件已建立')});
}
async function finished(message){
  modal.close();selected.clear();await refresh(true);footer();if(message)toast(message);
}
async function detail(id){
  const cid=caseId();
  const result=await request('/v1/find?'+params({at:id,limit:1,case_id:cid}));
  guardCase(cid);
  const e=result.events[0];if(!e)throw Error('无法找到这条记录。');
  dialog('记录 #'+pad(id),journalEntry(e,true)+'<p class="footnote">'+sourceName(e.source)+' · '+new Date(e.at).toLocaleString('zh-CN')+
    (e.confidence!==null?' · OCR 置信度 '+Math.round(e.confidence*100)+'%':'')+'</p>'+
    (!e.superseded_by&&e.kind!=='reveal'?'<div class="actions">'+button('ref-note','引用作笔记','cite','outline','data-id="'+id+'"')+'</div>':''));
}
async function act(btn){
  const a=btn.dataset.action,id=Number(btn.dataset.id);
  if(btn.dataset.view){await change(btn.dataset.view);return}
  if(btn.dataset.filter!==undefined){kind=btn.dataset.filter;filters();await renderList();return}
  if(btn.dataset.person){speaker=btn.dataset.person;query='';renderHeader();await renderList();return}
  if(btn.dataset.case){
    if(Number(btn.dataset.case)!==caseId())await post('/ui/cases/'+btn.dataset.case);
    await finished();return;
  }
  const ctx={state,finished,selected:selectedIds(),guardCase,refresh,latest:()=>state};
  switch(a){
    case 'companion':openCompanion(ctx);break;
    case 'pause-party':await post('/ui/companion/stop');await refresh(true);break;
    case 'close':modal.close();break;
    case 'cases':chooseCase();break;
    case 'all-notes':await change('notes');break;
    case 'people':await change('people');break;
    case 'reset':await change(view);break;
    case 'older':await renderList('older');break;
    case 'select':
      if(selected.has(id))selected.delete(id);
      else if(selected.size<12)selected.add(id);else throw Error('一条笔记最多引用 12 条记录。');
      btn.setAttribute('aria-pressed',String(selected.has(id)));btn.classList.toggle('selected',selected.has(id));
      btn.innerHTML=icon(selected.has(id)?'check':'cite');btn.closest('article').classList.toggle('is-checked',selected.has(id));footer();break;
    case 'clear':selected.clear();await renderList('keep');break;
    case 'ref':await detail(id);break;
    case 'ref-note':editNote({...ctx,selected:[id]});break;
    case 'note':editNote(ctx);break;
    case 'observation':observation(ctx);break;
    case 'edit':{
      const e=displayed.find(e=>e.seq===id);
      if(e&&visibleKinds.includes(e.kind))observation(ctx,e);else if(e)editNote(ctx,e);
      break;}
    case 'guess':guess(ctx);break;
    case 'reveal':reveal(ctx);break;
    case 'discuss':discuss(ctx);break;
    case 'look':await showShot(ctx);break;
    case 'settings':await settings(ctx);break;
    case 'connect':await connect(ctx);break;
    case 'game':
      await post('/ui/game');toast('已请求 Steam 启动游戏');await refresh(true);break;
    case 'watch':
      if(state.demo){
        dialog('练习模式','<div class="stack"><p>点「实时陪玩」，选一位搭档，再点「开始演练」。等豆子开口后，试着问一句「会不会是录音？」。</p><p>你还可以点两条证词旁的引用图标，记下疑点。再去「密封推理」提交猜测，体验双方揭晓。</p><p>练习期间不访问游戏、不调用外部模型。关闭练习服务后数据会清除。正式使用请双击「魔裁陪玩.cmd」。</p>'+button('close','明白了','','primary')+'</div>');
      }else{
        await post('/ui/watch?enabled='+!state.capture.enabled);
        await refresh(true);schedule();
      }
      break;
    case 'more':dialog('更多操作','<div class="stack">'+button('settings','识别设置','tune')+button('connect','MCP 与 API','plug')+button('discuss',state.service?'外部 API 提问':'整理原文','copy')+'<a download href="/ui/export">导出手记</a></div>');break;
  }
}
document.addEventListener('click',async e=>{
  const b=e.target.closest('button[data-action],button[data-view],button[data-filter],button[data-person],button[data-case]');
  if(!b||b.disabled||b.dataset.busy)return;
  b.dataset.busy='1';
  try{await act(b)}catch(err){error(err)}finally{delete b.dataset.busy}
});
init();
