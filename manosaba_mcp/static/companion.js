import {$,esc,icon,modal,dialog,post,error,toast,time,refs} from './ui.js';

import {modelName,speakerLabel,pickerMarkup,setupPickers} from './model-picker.js';

const meterLabel={neon:'Gemini',astra:'Codex','agy-third':'Claude'};
const collabHint={
  single:'由主聊负责全部日常吐槽、疑点提示与追问。',
  route:'主聊负责日常接话，深度搭档负责关键疑点。追问只交给指定搭档，失败后由你决定是否改发。',
  review:'主聊先回应，遇到复杂矛盾时由协助方在后台独立补充一条新角度。',
};
const sensitivityHint={
  focused:'前后矛盾、证词与物证（高分线索）交给深度搭档。',
  active:'除矛盾与证词外，剧情转折线索也交给深度搭档。',
};
const hint={quiet:'少打断，主要看证词和疑点。',normal:'有趣的对白和重要转折都会留意。',lively:'更常接话，用量也会增加。',chatty:'几乎隔几句就接话，用量会明显增加。'};
const presets={quiet:12,normal:30,lively:55,chatty:120};
const phrasing={moment:'随口一说',remark:'一起看',answer:'回复',clue:'留意一下',review:'补充线索'};
const caption='等一下，钟芯昨晚就拆了。那九点的钟声是哪儿来的？';
const num=v=>v.toLocaleString('zh-CN');
const percent=n=>n.toFixed(1).replace(/\.0$/,'')+'%';
function isRouting(prefs){return Boolean(prefs?.advisor&&prefs?.advisor_mode==='route')}
function pairSummary(prefs){
  if(isRouting(prefs))return speakerLabel(prefs,prefs.primary)+' + 深度 '+speakerLabel(prefs,prefs.advisor);
  return speakerLabel(prefs,prefs?.primary);
}
function latest(c){return c.messages.findLast(m=>m.role==='partner')}
function elapsed(m){return m.elapsed_ms!=null?' · '+(m.elapsed_ms/1000).toFixed(1)+' 秒':''}

function usageRow(c,key){
  const reading=c.meters[key], budget=c.stats.budget[key];
  let text='点击查询订阅余量';
  if(reading){
    const used=budget?Math.max(0,budget.initial-Math.min(reading.weekly,budget.lowest)):0;
    text='周余 '+percent(reading.weekly)+(reading.short==null?'':' · 5 小时余 '+percent(reading.short));
    if(reading.checked_at===0)text+=' · 更新中';
    if(used>0)text+=' · 降 '+used.toFixed(1)+' 点';
  }
  const tip='刷新 '+meterLabel[key]+' 订阅余量';
  return `<button type="button" data-meter="${key}" title="${tip}"><b>${meterLabel[key]}</b><span>${esc(text)}</span>${icon('right')}</button>`;
}

function message(m){
  const mine=m.role==='player';
  const deep=!mine&&Boolean(m.deep);
  const by=mine?'你':'豆子 · '+modelName(m.provider);
  const source=mine?'':deep?(m.mode==='answer'?'深度回复':'深度推理'):(phrasing[m.mode]||'');
  const cls=mine?'mine':deep?'deep':m.mode==='review'?'review':'';
  return `<article class="comment ${cls}"><div class="comment-meta"><b>${esc(by)}</b>${source?'<span class="role-tag'+(deep?' deep':'')+'">'+source+'</span>':''}<time>${time(m.at)}${elapsed(m)}</time></div>
    <p>${esc(m.text)}</p>${refs(m.refs)}</article>`;
}

export function refreshCompanion(state,old){
  const c=state.companion,last=latest(c),routing=isRouting(c.prefs);
  const tag=$('#companionBtn');
  const connecting=c.active&&!state.demo&&!c.busy&&!c.ready&&!c.main_limit;
  const status=c.main_limit&&!c.busy?c.main_limit:connecting&&c.info==='正在看新对白'?'正在准备下一次连接，仍会同步对白。':c.active&&!state.demo&&c.info==='正在看新对白'&&state.capture.state!=='live'?
    (state.capture.enabled?'等游戏窗口出现，也可以手动补录。':'同步已关闭，可以手动补录或开始同步。'):c.info;
  $('#quickPause').hidden=!c.active;
  tag.classList.toggle('active',c.active);
  const activeName=routing?modelName(c.prefs.primary)+'+'+modelName(c.prefs.advisor):modelName(c.prefs.primary);
  const label=c.active?(state.demo?'演练中':activeName+(connecting?' 连接中':' 陪玩中')):'实时陪玩';
  $('span',tag).textContent=label;
  tag.title=c.active&&!state.demo?pairSummary(c.prefs):label;
  $('#packetBtn').innerHTML=icon('copy')+(state.service?'外部 API 提问':'整理原文');
  const tile=$('#companionNote');
  tile.hidden=!c.active&&!last;
  if(c.active||last){
    const title=c.busy?(c.speaking?.deep?'深度推理中…':'正在想…'):c.active?'陪玩中':'已暂停';
    const body=c.resend?'追问未完成，点此查看改发选项。':last?last.text:status;
    const html=`<button data-action="companion" class="latest-comment">
      <span><b>豆子</b>${esc((state.demo?'离线演练':pairSummary(c.prefs))+' · '+title)}${icon('chevron')}</span>
      <span class="last-copy">${esc(body)}</span>
      <span class="reply-hint">${last?time(last.at)+' · '+esc(modelName(last.provider)):'仅在出现新内容时判断'} <em>${c.active?'回一句':'查看聊天'}</em></span></button>`;
    if(tile.innerHTML!==html)tile.innerHTML=html;
  }else tile.replaceChildren();
  if(old&&old.case_id===state.case_id&&old.companion.active&&!c.active&&!modal.open)toast(c.info);
  if(old&&old.case_id===state.case_id&&last&&last.id!==latest(old.companion)?.id&&
    c.panel_only===old.companion.panel_only&&!modal.open&&window.innerWidth<981)
    toast('豆子　'+last.text);
  if(!$('#party')||!modal.open)return;
  const root=$('#party'),s=c.stats;
  root.dataset.live=String(c.active);
  const timeline=$('#banter');
  const key=JSON.stringify([state.case_id,c.messages.map(m=>[m.id,Boolean(m.deep)]),state.demo,c.active]);
  let pinBottom=false;
  if(key!==timeline.dataset.key){
    pinBottom=!timeline.dataset.key||timeline.scrollHeight-timeline.scrollTop-timeline.clientHeight<45;
    timeline.dataset.key=key;
    timeline.innerHTML=c.messages.length?c.messages.map(message).join(''):`<div class="empty-chat">
        <div class="mini-caption"><div><b>◆　豆子</b><small>留意一下</small><span>#1　#2</span></div><p>${caption}</p></div>
        <p>${state.demo?'点「开始演练」，看看豆子会怎么接话。':'字幕示例 · 游戏在前台时显示，点击可穿透；深度推理会标注搭档名。'}</p>
      </div>`;
  }
  $('#partyInfo').textContent=status;
  $('#partyInfo').classList.toggle('thinking',c.busy);
  const alert=$('#partyWarning');
  alert.hidden=!c.warning;
  alert.textContent=c.warning;
  const resend=$('#resendQuestion');
  $('#resendRow').hidden=!c.resend;
  if(c.resend){
    const question=c.messages.find(m=>m.id===c.resend.message_id&&m.role==='player');
    const preview=$('#resendPreview');
    preview.textContent=question?'「'+question.text+'」':'';
    preview.title=preview.textContent;
    resend.textContent='改发给 '+speakerLabel(c.prefs,c.resend.target);
    resend.dataset.message=String(c.resend.message_id);
    resend.dataset.target=c.resend.target;
  }
  const cap=$('#seatForm').elements;
  const showRoute=c.active?routing:cap.collab_mode.value==='route';
  const mainCap=c.active?c.prefs.per_hour:cap.per_hour.value;
  const secondCap=c.active?(routing?c.prefs.deep_per_hour:c.prefs.advice_per_hour):(showRoute?cap.deep_per_hour.value:cap.advice_per_hour.value);
  $('#today').textContent=state.demo?'离线演练 · 不扣额度':
    '近 1 小时 · 主聊 '+s.main+' / '+mainCap+' · '+(showRoute?'深度 ':'协助 ')+s.advisor+' / '+secondCap;
  $('#tokenCount').textContent=state.demo?'使用原创剧情，演示回复预先写好。':
    num(s.tokens)+' token（含缓存 '+num(s.cached)+'）'+(s.unknown?' · '+s.unknown+' 次尚无统计':'');
  $('#apiStats').textContent=!state.demo&&s.api?'其中 API '+s.api+' / '+(c.active?c.prefs.api_per_hour:cap.api_per_hour.value)+' 次 · '+num(s.api_tokens)+' token':'';
  $('#speedStats').textContent=state.demo||!c.automatic?'':'日常短评 · 5 秒内生成并校验 '+c.on_time+' / '+c.automatic+' 条';
  $('#deepStats').textContent=state.demo||!c.deep_count?'':'本次深度推理 · '+c.deep_count+' 条'+(c.deep_avg_ms!=null?' · 均耗时 '+(c.deep_avg_ms/1000).toFixed(1)+' 秒':'');
  $('#delayStats').textContent=state.demo?'':('静默 '+c.skipped+' · 迟到仅聊天 '+c.panel_only+' · 跳过 '+c.late);
  const meters=$('#meters');
  if(meters&&!meters.querySelector('[disabled]'))meters.innerHTML=usageRow(c,'neon')+usageRow(c,'astra')+usageRow(c,'agy-third');
  const input=$('#chatInput'),send=$('#chatSend');
  const askDeep=routing&&c.prefs.route_questions;
  const paused=askDeep&&c.deep_state==='paused';
  input.dataset.target=paused?'local':askDeep?c.prefs.advisor:c.prefs.primary;
  input.disabled=!c.active||c.queued;
  input.placeholder=c.queued?'正在处理上一条留言…':!c.active?'开始陪玩后，可以在这里回复':
    paused?'深度搭档已暂停，留言留在本机':askDeep?'只发给 '+speakerLabel(c.prefs,c.prefs.advisor)+'…':'回豆子一句…';
  send.textContent=paused?'留言':'发送';
  send.disabled=input.disabled||!input.value.trim();
  $('#stopParty').hidden=!c.active;
  $('#saveParty').textContent=c.active?'应用设置':state.demo?'开始演练':'开始陪玩';
  let partnerText='尚未开始';
  if(state.demo){
    partnerText=c.active?(routing?'演练 · 模拟分工':'演练中'):'演练';
  }else if(c.active){
    if(routing){
      const pState=c.speaking&&!c.speaking.deep?' 思考中':c.main_limit?' 已限额':connecting?' 连接中':' 就绪';
      const dState=c.speaking?.deep?' 推理中':({ready:' 就绪',paused:' 已暂停',limited:' 已限额',warming:' 预热中'}[c.deep_state]||' 待就绪');
      partnerText=speakerLabel(c.prefs,c.prefs.primary)+pState+' · 深度 '+speakerLabel(c.prefs,c.prefs.advisor)+dState;
    }else{
      partnerText=speakerLabel(c.prefs,c.prefs.primary)+(c.main_limit?' 已限额':connecting?' 连接中':c.busy?' 思考中':' 已就绪')+(c.reviewing?' · '+speakerLabel(c.prefs,c.prefs.advisor)+' 复核中':'');
    }
  }
  const activeEl=$('#activePartner');
  activeEl.textContent=partnerText;
  activeEl.title=c.deep_notice||'';
  if(pinBottom)timeline.scrollTop=timeline.scrollHeight;
}

function number(field,label,v,min,max,rowId=''){
  return `<label class="small-number"${rowId?' id="'+rowId+'"':''}>${label}<input name="${field}" value="${v}" type="number" min="${min}" max="${max}" step="1" required></label>`;
}
function radioOption(field,key,label,selected){
  return `<label><input type="radio" name="${field}" value="${key}" ${selected===key?'checked':''}><span>${label}</span></label>`;
}

export function openCompanion(ctx){
  const {demo,companion:c,case_id:cid}=ctx.state;
  const p=c.prefs;
  const collab=!p.advisor?'single':p.advisor_mode==='route'?'route':'review';
  const sensitivity=p.route_sensitivity||'focused';
  const routeQuestions=p.route_questions??true;
  const deepPerHour=p.deep_per_hour??12;
  const overlayStyle=p.overlay_style||'transparent';
  const typewriter=p.typewriter??true;
  const replyHotkey=p.reply_hotkey??'B';
  dialog('实时陪玩',`<div id="party">
    <form id="seatForm">
      <section class="seat-chooser">
        <div class="seat-heading"><b id="primaryHeading">谁来陪我玩</b>
          <button class="catalog-link" id="refreshModels" type="button" ${demo?'hidden':''}>刷新模型</button>
        </div>
        <small id="modelFeedback" role="status" hidden></small>
        <div class="partner-group">
          ${pickerMarkup('primary',demo)}
          <div class="collab-row"><span>协作方式</span><div class="pace collab">${radioOption('collab_mode','single','单模型',collab)}${radioOption('collab_mode','route','智能分工',collab)}${radioOption('collab_mode','review','背景复核',collab)}</div></div>
          <small id="collabHint"></small>
          <div class="collab-card" id="collabBox">
            <strong id="advisorLabel">深度推理搭档</strong>
            ${pickerMarkup('advisor',demo)}
            <div class="route-options" id="routeOptions">
              <div class="sensitivity-row"><span>触发灵敏度</span><div class="pace effort">${radioOption('route_sensitivity','focused','精准',sensitivity)}${radioOption('route_sensitivity','active','积极',sensitivity)}</div></div>
              <small id="sensitivityHint"></small>
              <label class="check route-q"><input type="checkbox" name="route_questions" ${routeQuestions?'checked':''}><span>我的追问直接交给深度搭档回答</span></label>
            </div>
          </div>
        </div>
        <div class="api-budget" id="apiBudget" hidden>
          ${number('api_per_hour','每小时 API 总次数',p.api_per_hour??12,1,240)}
          <small>主聊和搭档合计。单独查询模型目录不生成回复。服务与密钥变量名来自本机 api-registry.json。</small>
        </div>
        <div class="pace-row"><span>插话频率</span><div class="pace effort">${radioOption('pace','quiet','安静',p.pace)}${radioOption('pace','normal','自然',p.pace)}${radioOption('pace','lively','健谈',p.pace)}${radioOption('pace','chatty','话痨',p.pace)}</div></div>
        <small id="paceHint"></small>
        <div class="label-select"><label for="side">游戏字幕</label><select id="side" name="position">
            <option value="random">随机位置</option><option value="right">右上角</option><option value="left">左上角</option><option value="panel">仅面板</option></select>
          <span class="duration"><input name="seconds" type="number" value="${p.seconds}" min="5" max="25" step="1" required> 秒</span></div>
        <div class="overlay-style-row"><span>字幕样式</span><div class="pace effort">${radioOption('overlay_style','transparent','透明浮字',overlayStyle)}${radioOption('overlay_style','card','经典卡片',overlayStyle)}</div></div>
        <label class="check typewriter-note"><input name="typewriter" type="checkbox" ${typewriter?'checked':''}>
          <span>逐字打字机显示（完成后再开始计时）</span></label>
        <label class="check timing-note"><input name="late_to_panel" type="checkbox" ${p.late_to_panel?'checked':''}>
          <span>已翻页且耗时超过 5 秒时，不弹屏幕字幕（仅留聊天）</span></label>
        <div class="hotkey-block" ${demo?'hidden':''}>
          <div class="hotkey-row"><label for="replyHotkey">快捷回复键</label><input id="replyHotkey" name="reply_hotkey" type="text" maxlength="24" value="${esc(replyHotkey)}" placeholder="留空关闭，如 B / Alt+R" autocomplete="off"></div>
          <small>仅游戏在前台时生效，切出游戏或弹窗输入时自动停用，不干扰打字；留空关闭。</small>
        </div>
        <details class="guard-limits" ${demo?'hidden':''}><summary>订阅余量与上限</summary>
          <div class="caps">
            <div id="meters"></div>
            ${number('per_hour','每小时主聊次数',p.per_hour,1,240)}
            ${number('deep_per_hour','每小时深度推理次数',deepPerHour,1,80,'deepCapRow')}
            ${number('advice_per_hour','每小时协助次数',p.advice_per_hour,1,10,'adviceCapRow')}
            ${number('astra_week','Codex 周降幅上限（百分点）',p.astra_week,1,95)}
            ${number('neon_week','Gemini 周降幅上限（百分点）',p.neon_week,1,95)}
            ${number('third_week','Claude 周降幅上限（百分点）',p.third_week??10,1,95)}
            <small>从本周首次陪玩前的余量起算。同一客户端的同类订阅共享上限。Antigravity 的 Gemini 和 Claude 分开统计。深度搭档受限时，订阅主聊可接手自动短评。追问不自动转发。</small>
            <label class="check"><input type="checkbox" name="bridge" ${p.bridge?'checked':''}>允许 API 补录的对白触发陪玩</label>
          </div>
        </details>
        <p class="seat-help" id="seatHelp">${demo?'仅演示互动。不会访问游戏、订阅或外部模型。':'只发送相关原文和聊天。'}</p>
      </section>
      <label class="check paid-row" id="paidRow" hidden><input type="checkbox" id="confirmApi" autocomplete="off" disabled><span id="paidText"></span></label>
      <div class="seat-actions"><button type="button" class="button subtle" id="stopParty">暂停陪玩</button><button type="submit" class="button primary" id="saveParty">开始陪玩</button></div>
    </form>
    <section class="banter-room">
      <div class="banter-top"><strong>和豆子聊天</strong><span id="activePartner"></span></div>
      <div id="banter" aria-live="polite"></div>
      <p id="partyInfo" role="status"></p><small hidden id="partyWarning"></small>
      <div id="resendRow" hidden>
        <small><b id="resendPreview"></b>只发送这条追问和相关原文，不附带聊天记录。使用一次主聊额度，API 可能计费。</small>
        <button id="resendQuestion" type="button" class="button outline"></button>
      </div>
      <form id="replyForm"><input maxlength="360" id="chatInput" aria-label="回复豆子" autocomplete="off" required><button type="submit" id="chatSend" class="button primary" disabled>发送</button></form>
      <div class="spend"><span id="today"></span><span id="tokenCount"></span><span id="apiStats"></span>
        <span id="speedStats" title="仅统计本次日常主聊写入聊天的自动短评，从采集到完整对白到通过校验，不含绘制。"></span>
        <span id="deepStats" title="仅统计本次分工模式下深度搭档写入聊天的回应条数与平均耗时，不含绘制。"></span>
        <span id="delayStats"></span></div>
    </section></div>`,true,()=>modal.classList.remove('party-modal'));
  modal.classList.add('party-modal');
  const form=$('#seatForm'),fields=form.elements;
  fields.position.value=p.position;
  const pickers=setupPickers(form,p,demo,()=>{
    selected();
    if(form.isConnected)refreshCompanion(ctx.latest());
  });
  function selected(){
    const mode=fields.collab_mode.value;
    const advisorOn=mode!=='single';
    pickers.sync();
    $('#primaryHeading').textContent=mode==='route'?'日常主聊':'谁来陪我玩';
    $('#collabHint').textContent=collabHint[mode]||'';
    $('#collabBox').hidden=!advisorOn;
    $('#advisorLabel').textContent=mode==='route'?'深度推理搭档':'协助复核搭档';
    $('#routeOptions').hidden=mode!=='route';
    $('#sensitivityHint').textContent=sensitivityHint[fields.route_sensitivity.value]||'';
    const isRoute=mode==='route';
    $('#deepCapRow').hidden=!isRoute;
    $('#adviceCapRow').hidden=isRoute;
    if(demo){
      form.querySelectorAll('.guard-limits input').forEach(el=>{el.disabled=true});
    }else{
      fields.deep_per_hour.disabled=!isRoute;
      fields.advice_per_hour.disabled=isRoute;
    }
    $('#paceHint').textContent=hint[fields.pace.value]+(demo?'':' 每小时主聊最多 '+fields.per_hour.value+' 次。');
    const hideDuration=fields.position.value==='panel';
    $('.duration').hidden=hideDuration;
    fields.seconds.disabled=hideDuration;
    $('.overlay-style-row').hidden=hideDuration;
    $('.typewriter-note').hidden=hideDuration;
    $('.timing-note').hidden=demo||hideDuration;
    if(fields.reply_hotkey)fields.reply_hotkey.disabled=demo;
  }
  form.addEventListener('change',ev=>{
    if(ev.target.name==='pace')fields.per_hour.value=presets[fields.pace.value];
    selected();
    refreshCompanion(ctx.latest());
  });
  form.addEventListener('invalid',ev=>{
    const details=ev.target.closest('details');
    if(details&&!details.open)details.open=true;
  },true);
  $('.guard-limits').ontoggle=ev=>{
    if(ev.target.open&&modal.open)ev.target.scrollIntoView({block:'nearest'});
  };
  selected();
  const root=$('#party');
  const stillHere=()=>root.isConnected&&ctx.latest().case_id===cid;
  async function submit(btn,url,data){
    if(!stillHere()||btn.disabled)return false;
    $('#formError').hidden=true;
    btn.disabled=true;
    try{
      ctx.guardCase(cid);
      await post(url,data);
      await ctx.refresh(true);
      return stillHere();
    }catch(e){if(stillHere()){error(e);$('#formError').scrollIntoView({block:'nearest'})}return false}
    finally{btn.disabled=false}
  }
  const save=$('#saveParty');
  save.addEventListener('click',()=>{
    const limits=$('.guard-limits');
    if(limits&&!limits.hidden&&!limits.open&&limits.querySelector(':invalid'))limits.open=true;
  });
  form.onsubmit=async ev=>{
    ev.preventDefault();
    const data=Object.fromEntries(new FormData(form));
    const defaults={
      seconds:p.seconds,
      per_hour:p.per_hour,
      advice_per_hour:p.advice_per_hour,
      deep_per_hour:deepPerHour,
      astra_week:p.astra_week,
      neon_week:p.neon_week,
      third_week:p.third_week??10,
      api_per_hour:p.api_per_hour??12,
    };
    for(const key of Object.keys(defaults)){
      const el=fields[key];
      const raw=data[key]??el?.value;
      const val=Number(raw);
      data[key]=el&&Number.isInteger(val)&&val>=Number(el.min)&&val<=Number(el.max)?val:defaults[key];
    }
    const mode=fields.collab_mode.value;
    if(!pickers.apply(data))return;
    data.advisor_mode=mode==='route'?'route':'review';
    data.route_sensitivity=fields.route_sensitivity.value||'focused';
    data.route_questions=fields.route_questions.checked;
    delete data.collab_mode;
    delete data.advisor_engine;
    data.bridge=fields.bridge.checked;
    data.late_to_panel=fields.late_to_panel.checked;
    data.overlay_style=fields.overlay_style.value||overlayStyle;
    data.typewriter=fields.typewriter.checked;
    data.reply_hotkey=demo?replyHotkey:(fields.reply_hotkey?.value??'').trim();
    if(await submit(save,'/ui/companion/start',{case_id:cid,prefs:data,confirm:true,confirm_api:pickers.confirmed()}))pickers.clear();
    if(stillHere())refreshCompanion(ctx.latest());
  };
  $('#stopParty').onclick=ev=>submit(ev.currentTarget,'/ui/companion/stop',{});
  $('#resendQuestion').onclick=async ev=>{
    const btn=ev.currentTarget;
    const data={case_id:cid,message_id:Number(btn.dataset.message),target:btn.dataset.target};
    await submit(btn,'/ui/companion/resend',data);
    if(stillHere())refreshCompanion(ctx.latest());
  };
  $('#meters').onclick=async ev=>{
    const btn=ev.target.closest('[data-meter]');
    if(!btn||btn.disabled)return;
    $('span',btn).textContent='正在检查…';
    await submit(btn,'/ui/companion/check/'+btn.dataset.meter,{});
    if(stillHere())refreshCompanion(ctx.latest());
  };
  const input=$('#chatInput'),send=$('#chatSend');
  const syncSend=()=>{send.disabled=input.disabled||!input.value.trim()};
  input.oninput=syncSend;
  $('#replyForm').onsubmit=async ev=>{
    ev.preventDefault();
    const text=input.value.trim();
    if(!text)return;
    const ok=await submit(send,'/ui/companion/message',{case_id:cid,text,target:input.dataset.target});
    if(ok&&input.value.trim()===text)input.value='';
    if(stillHere()){
      refreshCompanion(ctx.latest());
      syncSend();
    }
  };
  const timeline=$('#banter');
  let atBottom=true;
  timeline.onscroll=()=>{atBottom=timeline.scrollHeight-timeline.clientHeight-timeline.scrollTop<45};
  const resize=new ResizeObserver(()=>{if(atBottom)timeline.scrollTop=timeline.scrollHeight});
  resize.observe(timeline);
  modal.addEventListener('close',()=>resize.disconnect(),{once:true});
  refreshCompanion(ctx.state);
  if(c.active&&!input.disabled&&!matchMedia('(max-width: 730px)').matches)input.focus({preventScroll:true});
}
