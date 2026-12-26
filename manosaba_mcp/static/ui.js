const icons = {
  book:'M12 6Q7 3 2 5v15q5-2 10 1 5-3 10-1V5q-5-2-10 1Zm0 0v15M5 9l4 1m-4 3 4 1M19 9l-4 1m4 3-4 1',
  people:'M15 21v-2a5 5 0 0 0-5-5H7a5 5 0 0 0-5 5v2M12 7a3.7 3.7 0 1 1-7.4 0 3.7 3.7 0 1 1 7.4 0ZM16 3.6a3.7 3.7 0 0 1 0 7.1m1 3.5q5 1 5 6.8',
  file:'M5 2h10l5 5v15H5ZM14 2v6h6M8 12h8m-8 4h6',
  mail:'M2 5h20v15H2ZM2 5l10 8L22 5M2 20l7-9m13 9-7-9',
  eye:'M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12Zm13.5 0a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0Z',
  pin:'m14 3 7 7-3 1-4 5v4L4 10h4l5-4Zm-5 12-7 7',
  tune:'M3 6h3m5 0h10M3 18h8m5 0h5M3 12h11m5 0h2M6 4h5v4H6ZM11 16h5v4h-5ZM14 10h5v4h-5Z',
  chevron:'m6 9 6 6 6-6',right:'m9 5 7 7-7 7',close:'M6 6l12 12M6 18 18 6',
  plus:'M12 5v14M5 12h14', play:'M6 4v16l14-8Z',pause:'M8 5v14M16 5v14',
  download:'M12 3v13m-5-5 5 5 5-5M4 16v5h16v-5',
  plug:'m13 8 5-5m-1 9 5-5M10 5l9 9m-8-8-5 5q-2 2 1 5t5 2l6-5M8 17l-5 5',
  search:'M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 1 1 15 0ZM16 16l5 5',
  chat:'M5 18q-3-2-3-7 0-8 10-8t10 8q0 9-12 8l-6 3ZM7 9h10m-10 4h6',
  edit:'M5 14 17 2l5 5L10 19l-6 1Zm9-9 5 5M14 21h8',
  cite:'M4 5h16v15H4ZM8 9h2v3l-2 3m6-6h2v3l-2 3',
  check:'m4 12 5 5L20 6', lock:'M5 10h14v11H5ZM8 10V7a4 4 0 1 1 8 0v3m-4 4v3',
  info:'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0ZM12 11v6M12 7v.4',
  dots:'M4 12h1m6 0h1m6 0h1',copy:'M8 8h13v13H8ZM3 15V3h12',arrow:'M4 12h16m-6-6 6 6-6 6',
  sound:'M4 9h4l5-5v16l-5-5H4Zm13-1q4 4 0 8m3-11q6 7 0 14',
};
export const $ = (s,root=document)=>root.querySelector(s);
export const $$ = (s,root=document)=>[...root.querySelectorAll(s)];
export const esc = value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
export function icon(k){
  return '<i aria-hidden="true" data-icon="'+k+'"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linejoin="round" stroke-linecap="round"><path d="'+icons[k]+'"/></svg></i>';
}
export const labels={line:'对白',scene:'现场',testimony:'证词',evidence:'物证',choice:'选项',clue:'线索',conflict:'疑点',question:'待查',hypothesis:'推测',alibi:'不在场',relation:'关系',reveal:'已揭晓'};
export const noteKinds=['clue','conflict','hypothesis','question','alibi','relation'];
export const visibleKinds=['line','testimony','evidence','scene','choice'];
export const options=(keys,selected)=>keys.map(k=>'<option value="'+k+'" '+(k===selected?'selected':'')+'>'+labels[k]+'</option>').join('');
export function button(action,label,i='',type='subtle',attrs=''){
  return '<button type="button" class="'+(type==='link'?'link':'button '+type)+'" data-action="'+action+'" '+attrs+'>'+(i?icon(i):'')+esc(label)+'</button>';
}
export const iconbtn=(action,label,i,attrs='')=>'<button class="icon-button" type="button" title="'+label+'" aria-label="'+label+'" data-action="'+action+'" '+attrs+'>'+icon(i)+'</button>';
export const submit=(text)=>'<div class="actions">'+button('close','取消')+'<button type="submit" class="button primary">'+text+'</button></div>';
export const field=(name,label,placeholder='',value='',limit=60,required=true)=>'<label class="field"><span>'+esc(label)+'</span><input name="'+name+'" autocomplete="off" maxlength="'+limit+'" '+(required?'required':'')+' placeholder="'+esc(placeholder)+'" value="'+esc(value)+'"></label>';
export const area=(name,label,placeholder='',value='',limit=1200,rows=4)=>'<label class="field"><span>'+esc(label)+'</span><textarea required rows="'+rows+'" name="'+name+'" maxlength="'+limit+'" placeholder="'+esc(placeholder)+'">'+esc(value)+'</textarea></label>';
export const refs=(nums)=>nums?.length?'<div class="refs">'+nums.map(n=>'<button type="button" data-action="ref" data-id="'+n+'" class="ref">#'+n+'</button>').join('')+'</div>':'';
export const tag=k=>'<span class="tag '+k+'">'+labels[k]+'</span>';
export async function request(path,opts={}){
  const res=await fetch(path,{cache:'no-store',...opts});
  if(!res.ok){
    let error;try{error=await res.json()}catch{}
    const problem=new Error(error?.detail||'请求未成功，请检查本机服务。');
    problem.status=res.status;throw problem;
  }
  if(res.status===204)return null;
  if(res.headers.get('content-type')?.startsWith('image/'))return res.blob();
  return res.json();
}
export const post=(url,data={})=>request(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
export const modal=$('#modal');
let toastTimer;
export function toast(text){
  const el=$('#toast');el.textContent=text;el.hidden=false;
  clearTimeout(toastTimer);toastTimer=setTimeout(()=>el.hidden=true,3600);
}
export function error(e){
  const message=e instanceof TypeError && /fetch/i.test(e.message)?'连接中断，请检查同席服务。': e.message||String(e);
  if(modal.open){$('#formError').hidden=false;$('#formError').textContent=message}
  else toast(message);
}
let cleanup=()=>{};
export function dialog(title,html,wide=false,after=()=>{}){
  cleanup();cleanup=after;
  modal.classList.toggle('wide',wide);
  $('#formError').hidden=true;
  $('#modalTitle').textContent=title;
  $('#modalBody').innerHTML=html;
  if(!modal.open)modal.showModal();
  modal.scrollTop=0;
  $('input:not([type="checkbox"]):not([type="hidden"]),textarea,select',modal)?.focus({preventScroll:true});
}
modal.addEventListener('close',()=>{cleanup();cleanup=()=>{};$('#modalBody').replaceChildren();});
export function bindForm(fn,formId='form'){
  const form=$(formId,modal);
  form.addEventListener('submit',async e=>{
    e.preventDefault();
    if(form.dataset.busy)return;
    const data=Object.fromEntries(new FormData(form));
    $('#formError').hidden=true;
    form.dataset.busy='1';
    const b=$('button[type="submit"]',form);
    if(b)b.disabled=true;
    try{await fn(data,form)}catch(e){error(e)}
    finally{delete form.dataset.busy;if(b)b.disabled=false}
  });
}
export function copyText(text){
  return navigator.clipboard.writeText(text).then(()=>{if(modal.open){
    const el=$('#formError');el.hidden=false;el.textContent='已复制到剪贴板。';
  }else toast('已复制')});
}
export const params=o=>new URLSearchParams(Object.entries(o).filter(([,v])=>v!==undefined&&v!==null&&v!==''));
export const time=t=>new Date(t).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit',hour12:false});
export const sourceName=s=>({partner:'豆子',player:'我',ocr:'画面识别',bridge:'接入',system:'系统'})[s]||s;
