import {$,$$,esc,post,request} from './ui.js';

const known={neon:'Neon', helium:'Helium', astra:'Astra', demo:'演练'};
const tierNames={low:'低', medium:'中', high:'高', xhigh:'极高', max:'Max', ultra:'Ultra', persistent:'持续', minimal:'极低', none:'关闭'};
const sources=['agy','codex','api'];
const sourceLabel={agy:'Antigravity', codex:'Codex', api:'API'};
const typeOf=key=>key?.startsWith('api:')?'api':key==='astra'||key?.startsWith('codex:')?'codex':'agy';
const groupOf=key=>typeOf(key)==='api'?key.split(':',2).join(':'):typeOf(key);
const tierOf=(prefs,key)=>key==='neon'||key==='helium'?prefs[key+'_effort']:prefs.efforts?.[key];

export function modelName(key){
  if(!key)return '搭档';
  if(known[key])return known[key];
  const id=key.slice(key.indexOf(':')+1);
  if(typeOf(key)==='api')return id.replace(':',' · ');
  const slug=id.replace(/^gemini-(?:[0-9.]+-)?/,'').replace(/(\d)-(\d+)$/,'$1.$2');
  return slug.replace(/^gpt-([0-9.]+)-/,'GPT-$1 ').replace(/-/g,' ').replace(/\b[a-z]/g,c=>c.toUpperCase()).replace('GPT ','GPT-');
}
export function speakerLabel(prefs,key){
  const tier=tierOf(prefs,key)||(key==='astra'?'medium':'');
  return modelName(key)+(tier?' · '+(tierNames[tier]||tier):'');
}

export function pickerMarkup(role,demo){
  const main=role==='primary', label=main?'主聊':'搭档';
  return `<div class="model-picker" data-role="${role}">
    <div role="group" aria-label="${label}来源" class="model-tabs">${sources.filter(s=>!demo||s!=='api').map(s=>
    `<button type="button" data-source="${s}" aria-pressed="false">${sourceLabel[s]}</button>`).join('')}</div>
    <div class="api-source" hidden>
      <label>API 服务<select aria-label="${label} API 服务" data-service></select></label>
      <button type="button" class="catalog-link" data-lookup>查询模型</button>
    </div>
    <input type="search" maxlength="100" placeholder="搜索模型名称…" aria-label="搜索${label}模型" hidden>
    <div class="model-fields">
      <label>${label}模型<select name="${main?'primary':'advisor_engine'}" id="${main?'primaryEngine':'advisorEngine'}" aria-label="${main?'主聊模型':'深度或协助搭档'}" data-model required></select></label>
      <label data-level>思考档位<select aria-label="${label}思考档位" data-tier></select></label>
    </div>
    <small class="model-hint" hidden></small>
  </div>`;
}

function option(value,label){
  return `<option value="${esc(value)}">${esc(label)}</option>`;
}

class Picker {
  constructor(root,prefs,key,change,fetchRemote){
    this.root=root;
    this.prefs=prefs;
    this.key=key;
    this.group=groupOf(key);
    this.lastApi=this.group.startsWith('api:')?this.group:null;
    this.seen=new Map();
    this.tiers=new Map();
    this.model=$('[data-model]',root);
    this.tier=$('[data-tier]',root);
    this.service=$('[data-service]',root);
    this.fetch=$('[data-lookup]',root);
    this.search=$('input[type=search]',root);
    this.blocked=null;
    this.active=true;
    this.model.innerHTML=option(key,modelName(key));
    for(const btn of $$('[data-source]',root)){
      btn.onclick=()=>{
        const kind=btn.dataset.source;
        if(!this.catalog||kind===typeOf(this.key))return;
        const apis=this.catalog.sources.filter(s=>s.kind==='api'&&s.models.some(m=>m.id!==this.blocked));
        const group=kind==='api'?(apis.find(s=>s.id===this.lastApi)||apis[0])?.id:kind;
        this.pickGroup(group);
        change();
      };
    }
    this.fetch.onclick=()=>fetchRemote(this.group);
    this.service.onchange=()=>{this.pickGroup(this.service.value);change()};
    this.model.onchange=()=>{
      if(!this.model.value)return;
      this.key=this.model.value;
      this.seen.set(this.group,this.key);
      this.renderTier();
      change();
    };
    this.tier.onchange=()=>{this.tiers.set(this.key,this.tier.value); change()};
    this.search.oninput=()=>this.renderChoices();
    this.search.onkeydown=ev=>{
      if(ev.key==='Enter'&&!ev.isComposing){ev.preventDefault();this.model.focus()}
    };
  }
  get source(){return this.catalog?.sources.find(s=>s.id===this.group)}
  get isApi(){return typeOf(this.key)==='api'}
  pickGroup(group){
    if(!group)return;
    this.seen.set(this.group,this.key);
    this.group=group;
    if(group.startsWith('api:'))this.lastApi=group;
    const available=this.source?.models.filter(m=>m.id!==this.blocked)||[];
    this.key=available.find(m=>m.id===this.seen.get(group))?.id||available[0]?.id||'';
    this.search.value='';
    this.render();
  }
  update(catalog){
    this.catalog=catalog;
    this.search.value='';
    this.render();
  }
  render(){
    const apis=this.catalog.sources.filter(s=>s.kind==='api');
    for(const btn of $$('[data-source]',this.root)){
      const kind=btn.dataset.source;
      btn.setAttribute('aria-pressed',String(kind===typeOf(this.key)));
      const possible=this.catalog.sources.some(s=>(kind==='api'?s.kind==='api':s.id===kind)&&s.models.some(m=>m.id!==this.blocked));
      btn.disabled=!possible;
      btn.title=kind==='api'?(apis.length?'单独计费，确认后才会调用':'本机清单中没有文本 API'):'使用客户端订阅';
    }
    $('.api-source',this.root).hidden=!this.isApi;
    this.service.innerHTML=apis.map(s=>option(s.id,s.label)).join('');
    for(const [i,s] of apis.entries())this.service.options[i].disabled=!s.models.some(m=>m.id!==this.blocked);
    this.service.value=this.group;
    this.fetch.hidden=!this.source?.can_list;
    this.fetch.title='只向所选服务请求模型目录，不发送剧情或聊天。';
    this.search.hidden=!this.isApi||this.source?.models.length<=16;
    this.renderChoices();
    this.renderTier();
  }
  renderChoices(){
    const q=this.search.value.trim().toLowerCase();
    const models=(this.source?.models||[]).filter(m=>m.id!==this.blocked);
    const current=models.find(m=>m.id===this.key);
    const shown=models.filter(m=>!q||m.label.toLowerCase().includes(q));
    const keep=q&&current&&!shown.includes(current)?[current,...shown]:shown;
    this.model.innerHTML=(current?'':option('',modelName(this.key)+'（不可用）'))+keep.map(m=>option(m.id,m.label)).join('');
    this.model.value=current?this.key:'';
    this.model.title=current?.label||'请重新选择';
    this.hint(!current?'当前模型已不在列表中，请重新选择。':q&&!shown.length?'没有匹配项，仍保留当前选择。':'');
  }
  hint(text){
    const el=$('.model-hint',this.root);
    el.textContent=text;
    el.hidden=!text;
  }
  renderTier(){
    const item=this.source?.models.find(m=>m.id===this.key);
    const levels=item?.tiers||[];
    const saved=this.tiers.get(this.key)||tierOf(this.prefs,this.key);
    $('[data-level]',this.root).hidden=!levels.length;
    this.tier.required=Boolean(levels.length);
    const lost=saved&&levels.length&&!levels.includes(saved);
    this.tier.innerHTML=(lost?option('','请重选'):'')+levels.map(k=>option(k,this.catalog.tiers[k]||k)).join('');
    this.tier.value=lost?'':saved||item?.default||'';
    if(lost)this.hint('此前档位已不可用，请重选。');
    if(this.tier.value)this.tiers.set(this.key,this.tier.value);
    this.setActive(this.active);
  }
  setActive(on){
    this.active=on;
    this.model.disabled=!on;
    this.tier.disabled=!on||!this.tier.required;
    this.service.disabled=!on||!this.isApi;
  }
}

// The client carries only service/model IDs. Credentials never enter the page.
export function setupPickers(form,prefs,demo,onChange){
  const primary=prefs.primary;
  const advisor=prefs.advisor||(primary==='neon'?'astra':'neon');
  const refresh=$('#refreshModels',form), save=$('#saveParty',form);
  const feedback=$('#modelFeedback',form), consent=$('#confirmApi',form);
  const main=new Picker($('[data-role=primary]',form),prefs,primary,changed,lookup);
  const second=new Picker($('[data-role=advisor]',form),prefs,advisor,changed,lookup);
  const pair=[main,second];
  let catalog=null, waiting=false, signature='';
  function report(text,warning=false){
    feedback.textContent=text;
    feedback.hidden=!text;
    feedback.classList.toggle('problem',warning);
  }
  function changed(){
    if(!catalog)return;
    sync();
    onChange();
  }
  function sync(){
    const two=form.elements.collab_mode.value!=='single';
    second.setActive(two);
    if(!catalog)return;
    if(second.blocked!==main.key){
      second.blocked=main.key;
      if(second.key===main.key){
        const alt=catalog.sources.filter(s=>s.kind==='subscription').flatMap(s=>s.models).find(m=>m.id!==main.key);
        if(alt){
          second.key=alt.id;
          second.group=groupOf(alt.id);
          second.search.value='';
        }
      }
      second.render();
    }
    const targets=pair.filter(p=>p.active&&p.isApi);
    const paid=targets.length>0;
    const next=JSON.stringify([main.key,two?second.key:null,form.elements.collab_mode.value]);
    if(signature!==next)consent.checked=false;
    signature=next;
    $('#apiBudget',form).hidden=!paid;
    $('#paidRow',form).hidden=!paid;
    $('#paidText',form).textContent=paid?'允许 '+targets.map(p=>p.group.slice(4)).filter((v,i,a)=>a.indexOf(v)===i).join('、')+' 使用 API，可能产生费用。':'';
    consent.required=paid;
    consent.disabled=!paid;
    form.elements.api_per_hour.disabled=!paid;
    if(!demo)$('#seatHelp',form).textContent=paid?
      '将相关原文和聊天发给选中的搭档。API 按服务方规则计费，所有 API 搭档共用次数上限。':
      '使用所选订阅，只发送相关原文和聊天。不会自动改用 API。关闭面板后仍会陪玩。';
  }
  function populate(data){
    catalog=data;
    consent.checked=false;
    for(const picker of pair)picker.update(data);
    sync();
    onChange();
  }
  function pending(busy){
    waiting=busy;
    refresh.disabled=busy;
    save.disabled=busy||!catalog;
    for(const p of pair)p.fetch.disabled=busy;
    refresh.textContent=busy?'刷新中…':'刷新模型';
  }
  async function load(fresh=false,service=null){
    if(waiting)return;
    pending(true);
    if(fresh)report(service?'正在查询 '+service+' 的模型目录…':'正在读取 Codex、Antigravity 和本机 API 清单…');
    try{
      const base='/ui/companion/models';
      const data=service?await post(base+'/api/'+encodeURIComponent(service)):fresh?await post(base+'/refresh'):await request(base);
      if(!form.isConnected)return;
      populate(data);
      const cli=data.sources.filter(s=>s.kind==='subscription').reduce((n,s)=>n+s.models.length,0);
      const apis=data.sources.filter(s=>s.kind==='api');
      const text=service?service+' 现有 '+(apis.find(s=>s.id==='api:'+service)?.models.length??0)+' 个可选模型。':
        (!data.cached.length?'内置选项 · 刷新可读取已登录客户端':cli+' 组订阅模型 · '+apis.length+' 个 API 服务');
      report(demo?'':(fresh?'已刷新 · ':'')+text+(data.notices.length?' '+data.notices.join(' '):''),data.notices.length>0);
    }catch(e){
      if(form.isConnected)report(e.message+' 请重试。',true);
    }finally{if(form.isConnected)pending(false)}
  }
  function lookup(group){
    if(group.startsWith('api:'))load(true,group.slice(4));
  }
  refresh.onclick=()=>load(true);
  load();
  return {
    sync,
    apply(data){
      if(!catalog||waiting)return false;
      data.primary=main.key;
      data.advisor=second.active?second.key:null;
      data.neon_effort=prefs.neon_effort||'high';
      data.helium_effort=prefs.helium_effort||'high';
      data.efforts={};
      for(const p of pair.filter(p=>p.active)){
        if(p.key!==p.model.value)return false;
        if(p.isApi)continue;
        if(p.key==='neon'||p.key==='helium')data[p.key+'_effort']=p.tier.value;
        else data.efforts[p.key]=p.tier.value;
      }
      return true;
    },
    confirmed:()=>!consent.disabled&&consent.checked,
    clear:()=>{consent.checked=false}
  };
}
