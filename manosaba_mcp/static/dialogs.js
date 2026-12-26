import {$,$$,esc,button,noteKinds,visibleKinds,options,modal,dialog,field,area,submit,bindForm,
        request,post,error,copyText} from './ui.js';

function selectKind(types,type){
  return '<label class="field"><span>类型</span><select name="kind">'+options(types,type)+'</select></label>';
}
export function editNote(ctx,note){
  const selected=note?.refs||ctx.selected;
  const kind=note?.kind||(selected.length>1?'conflict':'clue');
  dialog(note?'更新笔记':'记一笔','<form>'+selectKind(noteKinds,kind)+
    area('text','内容','分别写下看到的事实和你的判断。',note?.text)+
    field('refs','依据编号，用空格分隔','例如 2 6',selected.join(' '),140,false)+
    '<small>标记疑点至少需要两条依据。笔记对豆子可见，请把最终猜测留在密封推理里。</small>'+
    submit(note?'保存修订':'保存笔记')+'</form>');
  $('textarea',modal).focus();
  bindForm(async({kind,text,refs})=>{
    const ids=refs.replaceAll('#','').split(/[\s,，、]+/).filter(Boolean).map(Number);
    if(!ids.every(n=>Number.isInteger(n)&&n>0))throw Error('请输入有效的记录编号。');
    if(kind==='conflict'&&new Set(ids).size<2)throw Error('请引用两条不同的记录，再把它们标为疑点。');
    await post('/v1/notes',{case_id:ctx.state.case_id,kind,text,refs:ids,replaces:note?.seq});
    await ctx.finished('笔记已保存');
  });
}

export function observation(ctx,e){
  dialog(e?'校对 #'+e.seq:'手动补录','<form><div class="pair">'+
    (e?'':selectKind(visibleKinds,'line'))+field('speaker','说话人或来源','旁白可留空',e?.speaker,48,false)+
    '</div>'+area('text','玩家已看到的原文','只记录屏幕已经显示的内容。',e?.text)+
    (e?'<small>原始记录会保留，查找时默认使用校对版。</small>':'')+submit(e?'保存校对':'加入笔录')+'</form>');
  bindForm(async d=>{
    await post(e?'/ui/correct':'/v1/observations',{case_id:ctx.state.case_id,...d,...(e?{target:e.seq}:{visible:true})});
    await ctx.finished(e?'已保留原文并加入校对版':'已加入现场笔录');
  });
}

export function guess(ctx){
  dialog('封存我的推理','<form autocomplete="off"><p>每案只能交一次。揭晓前，搭档只能看到你是否已提交。</p>'+
    '<div class="pair">'+field('suspect','嫌疑人','姓名或代称')+
    '<label class="field"><span>把握（%）</span><input name="confidence" required type="number" value="60" min="0" max="100" step="1"></label></div>'+
    area('method','手法','你的推理过程','',500,3)+area('motive','动机','为什么这样做？','',500,2)+
    '<label class="check"><input type="checkbox" required>我决定锁定这份答案，提交后不能修改</label>'+submit('确认封存')+'</form>');
  bindForm(async d=>{
    await post('/ui/guess',{case_id:ctx.state.case_id,...d,confidence:Number(d.confidence)});
    await ctx.finished('你的推理已封存');
  });
}

export function reveal(ctx){
  dialog('揭晓双方推理','<form>'+area('truth','游戏已公布的真相','请以剧情实际揭晓的内容为准。','',400,3)+
    '<label class="check"><input required type="checkbox">确认真相已揭晓，允许公开双方答案</label>'+submit('打开两份推理')+'</form>');
  bindForm(async d=>{
    await post('/ui/reveal',{case_id:ctx.state.case_id,...d,confirmed:true});
    await ctx.finished('双方推理已公开');
  });
}

export async function connect(ctx){
  const data=await request('/ui/connection');
  const config=JSON.stringify({mcpServers:data.mcpServers},null,2);
  const home=location.origin;
  dialog('连接 MCP 与 API','<div class="stack">'+(ctx.state.demo?
    '<p>练习模式使用临时目录和独立端口，正式接入请在正式面板复制配置。</p>':'')+
    '<p>在支持本地 MCP 的客户端添加以下配置。保持同席运行，然后告诉豆子「用 manosaba 的 sync 跟我一起盲玩，只看已发现的信息」。</p>'+
    '<pre>'+esc(config)+'</pre><div class="actions">'+button('copy-config','复制 MCP 配置','copy','outline')+'</div>'+
    '<details><summary>HTTP、实时订阅与鉴权</summary><div class="stack"><p>仅本机可访问。请求使用 Authorization 的 Bearer 认证。令牌位于 <code>'+esc(data.credential)+'</code>，请勿发给聊天模型。</p>'+
    '<pre>Streamable HTTP   '+home+'/mcp\nREST              '+home+'/v1/sync\nSSE               '+home+'/v1/stream</pre>'+
    '<a target="_blank" rel="noreferrer" href="/openapi.json">查看 OpenAPI 规范</a><p>只有手动提问才使用另行配置的模型服务。当前服务已'+(ctx.state.service?'启用 · '+esc(ctx.state.service):'关闭')+'。</p></div></details></div>',true);
  $('[data-action="copy-config"]',modal).onclick=()=>copyText(config).catch(error);
}

export function discuss(ctx){
  const enabled=Boolean(ctx.state.service);
  dialog(enabled?'外部 API 提问':'整理原文','<form><p>'+(enabled?'将发送问题和相关记录文字到 '+esc(ctx.state.service)+'，可能消耗模型额度。不发送画面或尚未揭晓的答案。':
    '已连接 MCP 时，可以直接在聊天里提问。这里也能把问题和相关原文整理好，复制给没有 MCP 的搭档。')+'</p>'+
    area('question','想讨论什么？','例如，回想刚才的证词，哪一点还需要核实？','',400,3)+
    '<label class="check"><input name="full" type="checkbox">带上本案全部有效记录</label>'+
    submit(enabled?'向模型提问':'整理相关记录')+'</form><div id="answer" class="stack"></div>',true);
  bindForm(async d=>{
    const el=$('#answer');
    const cid=ctx.state.case_id;
    el.innerHTML='<p class="hint">正在整理…</p>';
    let result;
    try{result=await post(enabled?'/v1/ask':'/v1/context',{case_id:cid,question:d.question,full:!!d.full})}
    catch(e){el.replaceChildren();throw e}
    if(!el.isConnected)return;
    ctx.guardCase(cid);
    const meta='使用 '+result.kept+' / '+result.total+' 条记录'+(result.input_tokens?' · 输入 '+result.input_tokens+' tokens':'');
    const text=enabled?result.answer:'请只根据以下已见原文推理，不查攻略。区分事实和猜测，保留不确定性，并引用记录编号。\n\n'+result.text+'\n\n我的问题：'+d.question;
    el.innerHTML='<p class="hint">'+meta+'</p><pre>'+esc(text)+'</pre><div class="actions">'+button('copy-answer',enabled?'复制回答':'复制问题和记录','copy','outline')+'</div>';
    $('[data-action="copy-answer"]',el).onclick=()=>copyText(text).catch(error);
  });
}

export async function showShot(ctx){
  const url=URL.createObjectURL(await request('/v1/screen?area=detail'));
  dialog('当前游戏画面','<div class="stack"><img class="shot" src="'+url+'" alt="当前魔裁窗口画面"><small>按需获取的单帧，只在这里显示，不写入案件库。</small>'+button('settings','调整识别框','tune','outline')+'</div>',true,()=>URL.revokeObjectURL(url));
}

export async function settings(ctx){
  const current=structuredClone(ctx.state.layout),live=ctx.state.capture.state==='live'&&!ctx.state.demo;
  const can='<canvas id="frame" aria-label="在游戏画面上拖动以选择文字范围"></canvas>';
  const rects=['body','name'];
  const fallback={body:[.205,.793,.83,.972],name:[.13,.635,.48,.79],threshold:168,settle_ms:380,dark_text:false};
  let active='body',url=null,image=null,start=null;
  dialog('识别设置','<form><p>红框识别对白，蓝框识别姓名。'+(live?'选中类型，再在当前画面上拖出方框。':'开始同步并打开游戏后，可以在画面上拖动选框。')+'</p>'+
    (live?'<div class="frame-tools"><button type="button" class="chip active" data-box="body">对白</button><button type="button" class="chip" data-box="name">姓名</button><button type="button" class="button outline" id="testLayoutBtn">测试当前框</button><small>在画面内拖动选框</small></div><div id="layoutTestResult" class="layout-test" hidden></div>'+can:'')+
    '<label class="check"><input name="with_name" type="checkbox" '+(current.name?'checked':'')+'>同时识别人名</label>'+
    '<div class="pair"><label class="field"><span>文字亮度阈值</span><input type="number" min="80" max="235" name="threshold" required value="'+current.threshold+'"></label>'+
    '<label class="field"><span>停稳时间（毫秒）</span><input name="settle" type="number" min="160" max="1800" required value="'+current.settle_ms+'"></label></div>'+
    '<label class="check"><input name="dark" type="checkbox" '+(current.dark_text?'checked':'')+'>识别浅底深色文字</label>'+
    '<details><summary>精确设置位置</summary><div class="stack"><p>按左、上、右、下填写 0 到 1 的相对位置。</p>'+
    rects.map(r=>field(r,r==='name'?'姓名范围':'对白范围','',(current[r]||fallback[r]).join(', '),90)).join('')+'</div></details>'+
    '<div class="actions">'+button('defaults','恢复默认','','link')+'<button type="submit" class="button primary">保存设置</button></div></form>',true,()=>{if(url)URL.revokeObjectURL(url)});
  const form=$('form',modal),fields=form.elements,canvas=$('canvas',form);
  const rect=r=>fields[r].value.trim().split(/[，,\s]+/).map(Number);
  function draw(){
    if(!image||!canvas)return;
    const c=canvas.getContext('2d'),w=canvas.width,h=canvas.height;
    c.drawImage(image,0,0,w,h);
    for(const r of rects){
      if(r==='name'&&!fields.with_name.checked)continue;
      const [x,y,b,d]=rect(r);
      c.lineWidth=r===active?5:3;
      c.strokeStyle=r==='body'?'#ff605e':'#56d6ff';
      c.fillStyle=r==='body'?'#e13e371c':'#76c9ff24';
      c.fillRect(x*w,y*h,(b-x)*w,(d-y)*h);
      c.strokeRect(x*w,y*h,(b-x)*w,(d-y)*h);
    }
  }
  $('[data-action="defaults"]',form).onclick=()=>{
    fields.with_name.checked=true;fields.dark.checked=false;
    for(const r of rects)fields[r].value=fallback[r].join(', ');
    fields.threshold.value=fallback.threshold;fields.settle.value=fallback.settle_ms;draw();
  };
  form.addEventListener('input',draw);
  function readLayout(){
    const layout={body:rect('body'),name:fields.with_name.checked?rect('name'):null,settle_ms:Number(fields.settle.value),
      threshold:Number(fields.threshold.value),dark_text:!!fields.dark.checked};
    for(const r of [layout.body,layout.name]){
      if(r&&(r.length!==4||!r.every(v=>Number.isFinite(v)&&v>=0&&v<=1)||r[2]-r[0]<.03||r[3]-r[1]<.018))
        throw Error('识别框太小或超出画面，请重新框选。');
    }
    return layout;
  }
  bindForm(async ()=>{
    await post('/ui/layout',readLayout());await ctx.finished('识别范围已更新');
  });
  if(!live)return;
  const testBtn=$('#testLayoutBtn',form),testBox=$('#layoutTestResult',form);
  if(testBtn){
    testBtn.onclick=async()=>{
      if(testBtn.disabled)return;
      $('#formError').hidden=true;
      testBtn.disabled=true;
      testBox.hidden=false;
      testBox.textContent='正在识别当前游戏画面…';
      try{
        const res=await post('/ui/layout/test',readLayout());
        if(!testBox.isConnected)return;
        if(!res.text){
          testBox.innerHTML='<span>未识别到对白文字，可调整框位或亮度阈值后再试。</span>';
        }else{
          const conf=res.confidence!=null?' · 正文置信度 '+Math.round(res.confidence*100)+'%':'';
          testBox.innerHTML='<div><b>说话人</b><span>'+esc(res.speaker||'（无说话人）')+'</span><small>'+conf+'</small></div>'+
            '<div><b>对白</b><span>'+esc(res.text)+'</span></div>';
        }
      }catch(e){if(testBox.isConnected){testBox.hidden=true;error(e)}}
      finally{testBtn.disabled=false}
    };
  }
  const blob=await request('/v1/screen?area=detail');
  if(!canvas.isConnected)return;
  url=URL.createObjectURL(blob);
  const img=new Image();img.src=url;await img.decode();image=img;
  canvas.width=img.naturalWidth;canvas.height=img.naturalHeight;draw();
  $$('[data-box]',form).forEach(b=>b.onclick=()=>{
    active=b.dataset.box;if(active==='name')fields.with_name.checked=true;
    $$('[data-box]',form).forEach(btn=>btn.classList.toggle('active',btn===b));draw();
  });
  function point(e){
    const r=canvas.getBoundingClientRect();
    return [(e.clientX-r.left)/r.width,(e.clientY-r.top)/r.height].map(v=>Math.min(1,Math.max(0,v)));
  }
  canvas.onpointerdown=e=>{canvas.setPointerCapture(e.pointerId);start=point(e)};
  canvas.onpointermove=e=>{
    if(!start)return;
    const [x,y]=point(e);
    fields[active].value=[Math.min(x,start[0]),Math.min(y,start[1]),Math.max(x,start[0]),Math.max(y,start[1])].map(v=>v.toFixed(4)).join(', ');
    draw();
  };
  canvas.onpointerup=canvas.onpointercancel=()=>{start=null};
}
