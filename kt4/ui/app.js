"use strict";
const $ = id => document.getElementById(id);
const icons = {
  archive:'M3 4h18v5H3z M5 9v11h14V9 M10 13h4',
  star:'m12 2.8 2.9 5.9 6.5 1-4.7 4.6 1.1 6.5-5.8-3.1-5.8 3.1 1.1-6.5-4.7-4.6 6.5-1z',
  history:'M3 10a9 9 0 1 1 2.3 8M3 4v6h6M12 7v5l3 2',
  chart:'M4 20V4m0 16h17M9 16v-4m5 4V6m5 10V9',
  laptop:'M4 5h16v12H4z M2 19h20',
  plus:'M12 4v16M4 12h16', x:'M6 6l12 12M6 18 18 6',
  arrow:'M4 12h16m-7-7 7 7-7 7', menu:'M3 5h18M3 12h18M3 19h18',
  search:'M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 0 1 15 0ZM16 16l5 5',
  type:'M3 8V5h13v3M9.5 5v14m-3 0h6M15 12h7m-3.5 0v7',
  spark:'M10 4c1 6 2 7 8 8-6 1-7 2-8 9-1-7-2-8-8-9 6-1 7-2 8-8zM19 2v6m-3-3h6',
  help:'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM9.5 9a2.5 2.5 0 1 1 4 2c-1 .6-1.5 1-1.5 2.1M12 16.3v.1',
  sort:'M8 4v16l-4-4M13 5h8M13 11h6M13 17h4', filter:'M3 6h18M6 12h12m-9 6h6',
  down:'M6 9l6 6 6-6', list:'M8 6h13M8 12h13M8 18h13M3 6h.6M3 12h.6M3 18h.6',
  grid:'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z',
  upload:'M4 14v6h16v-6M12 16V3l-5 5M12 3l5 5',
  download:'M4 14v6h16v-6M12 3v12l-5-5M12 15l5-5',
};
const icon = name => '<svg aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" viewBox="0 0 24 24"><path d="'+icons[name]+'"/></svg>';
document.querySelectorAll("[data-icon]").forEach(node => node.outerHTML = icon(node.dataset.icon));
const esc = value => String(value).replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
const sizes = n => n >= 1048576 ? (n / 1048576).toFixed(1).replace('.',',')+' МБ' : Math.max(1,Math.round(n/1024))+' КБ';
const date = value => new Date(value+'T12:00:00').toLocaleDateString('ru-RU',{day:'numeric',month:'short',year:'numeric'}).replace(' г.','');
const title = d => d.sample ? d.filename.replace(/^\d{3}_/,'').replace(/\.[^.]*$/,'').replace(/_+/g,' ').trim() : d.filename.replace(/\.[^.]*$/,'');
const topicList = ['Машинное обучение','Математика','Робототехника','Сети','Кулинария','Документы','Программирование','Прочее'];
const tone = t => 't'+(topicList.includes(t)?topicList.indexOf(t):7);
const badge = d => '<span class="tag '+tone(d.topic)+'">'+esc(d.topic)+'</span>';
const fileIcon = d => '<span class="file '+esc(d.format)+'"><svg viewBox="0 0 35 42" aria-hidden="true"><path d="M7 1h15l11 11v25a4 4 0 0 1-4 4H7a4 4 0 0 1-4-4V5a4 4 0 0 1 4-4" fill="currentColor" opacity=".14"/><path d="M22 1v8a3 3 0 0 0 3 3h8" fill="currentColor" opacity=".45"/></svg><b>'+esc(d.format.toUpperCase())+'</b></span>';
let library = [], page = 'all', mode = null, view = 'list', query = '', limit = 18, found = null;
let serial = 0, timer, hasHybrid = false, demo = false;
const pages = {all:'Мой архив',recent:'Недавние',starred:'Избранное',metrics:'Сравнение поиска'};

async function api(url, data) {
  const options = {headers:{'X-Junkie':'local'}};
  if (data !== undefined) {
    options.method = 'POST';
    if(data instanceof FormData) options.body=data;
    else { options.headers['Content-Type']='application/json'; options.body=JSON.stringify(data); }
  }
  const response = await fetch('/api/'+url,options);
  const object = await response.json().catch(()=>({}));
  if(!response.ok) throw Error(object.error || 'Не удалось выполнить запрос');
  return object;
}
function notify(text) {
  clearTimeout(timer);
  $('toast').textContent = text; $('toast').hidden=false;
  timer=setTimeout(()=>$('toast').hidden=true,3600);
}
function details(html,preview=false) {
  $('content').innerHTML=html; $('modal').classList.toggle('preview',preview);
  if(!$('modal').open) $('modal').showModal();
}
function updateButtons(){
  $('starCount').textContent=library.filter(d=>d.favorite).length || '';
  $('count').textContent=library.length;
  document.querySelectorAll('[data-section]').forEach(node=>node.classList.toggle('selected',node.dataset.section===page));
  for (const [field,value] of [['mode',mode],['view',view]]) {
    document.querySelectorAll('[data-'+field+']').forEach(node=>node.setAttribute('aria-pressed',String(node.dataset[field]===value)));
  }
  $('formatLabel').textContent=$('format').value.toUpperCase() || 'Формат';
  $('sortLabel').textContent=$('sort').selectedOptions[0].textContent;
  $('sortControl').hidden=!!query || page==='recent';
  $('clear').hidden=!$('query').value;
}
async function load() {
  const data = await api('library');
  library=data.documents; hasHybrid=data.hybrid; demo=data.demo;
  mode ??= hasHybrid?'hybrid':'bm25';
  $('account').textContent=demo?'Демо-архив':'Личный архив';
  const topics = [...new Set(library.map(d=>d.topic))].sort((a,b)=>a.localeCompare(b,'ru'));
  const formats=[...new Set(library.map(d=>d.format))].sort();
  const savedFormat=$('format').value;
  $('format').replaceChildren(new Option('Все форматы',''),...formats.map(f=>new Option(f.toUpperCase(),f)));
  if(formats.includes(savedFormat)) $('format').value=savedFormat;
  $('topics').innerHTML=topics.map(t=>'<button data-section="'+esc(t)+'"><span class="dot '+tone(t)+'"></span>'+esc(t)+'</button>').join('');
  document.querySelector('.topics').hidden=!topics.length;
  updateButtons();
}
function subset(){
  return library.filter(d=>(page==='all'||page===d.topic||(page==='recent'&&d.opened)||(page==='starred'&&d.favorite))
    &&(!$('format').value||d.format===$('format').value));
}
function sorted(docs){
  const byName=(a,b)=>title(a).localeCompare(title(b),'ru',{numeric:true});
  if(page==='recent') return docs.sort((a,b)=>b.opened-a.opened);
  if($('sort').value==='name') return docs.sort(byName);
  if($('sort').value==='size') return docs.sort((a,b)=>b.size-a.size);
  const byDate=$('sort').value==='old'?1:-1;
  const startsWithNumber=d=>Number(/^\d/.test(title(d)));
  return docs.sort((a,b)=>byDate*a.date.localeCompare(b.date)||startsWithNumber(a)-startsWithNumber(b)||byName(a,b));
}
function row(d){
  return '<article class="doc '+(view==='list'?'row':'')+'"><button class="openDoc" data-doc="'+esc(d.id)+'" title="'+esc(d.filename)+'">'+fileIcon(d)+
    '<span class="texts"><span class="title">'+esc(title(d))+'</span><span class="sub">'+esc(d.format.toUpperCase())+' · '+sizes(d.size)+(d.source==='url'?' · Ссылка':'')+(d.semantic?' · По смыслу':'')+'</span>'+
    (d.snippet?'<span class="snippet">'+esc(d.snippet)+'</span>':'')+'</span></button>'+badge(d)+
    '<span class="date">'+date(d.date)+'</span><button class="star iconBtn" data-star="'+esc(d.id)+'" aria-label="'+
    (d.favorite?'Убрать из избранного':'В избранное')+'" aria-pressed="'+d.favorite+'">'+icon('star')+'</button></article>';
}
function render(){
  updateButtons();
  const docs=subset();
  const entries=query?(found?.results||[]).flatMap(r=>{const d=docs.find(d=>d.id===r.id);return d?[{...d,snippet:r.snippet,semantic:r.semantic}]:[]}):sorted(docs);
  $('listTitle').textContent=query?'Результаты поиска':page==='all'?'Все материалы':page==='recent'?'Открытые недавно':'Материалы';
  $('total').textContent=entries.length+(found?.more?'+':'');
  $('status').textContent=query&&found?(found.dense?'BM25 + E5':'BM25')+' · '+found.elapsed.toLocaleString('ru-RU')+' мс'+(found.more?' · Показаны первые 5 совпадений. Уточните запрос, чтобы сузить поиск.':''):'';
  $('more').hidden=entries.length<=limit;
  $('results').className=entries.length?view:'';
  const columns='<div class="columnNames row"><span>Название</span><span>Тема</span><span>Добавлено</span></div>';
  if(entries.length) $('results').innerHTML=(view==='list'?columns:'')+entries.slice(0,limit).map(row).join('');
  else {
    let empty=query?['search','Ничего не найдено','Попробуйте другие слова или измените фильтр.']:
      $('format').value?['filter','Файлов этого формата нет','Сбросьте фильтр, чтобы увидеть все форматы.']:
      page==='recent'?['history','Здесь пока пусто','Откройте любой материал из архива.']:
      page==='starred'?['star','В избранном пока пусто','Нажмите звезду рядом с нужным материалом.']:
      ['archive','Архив ждёт первый файл','Загрузите документ, чтобы начать поиск.'];
    $('results').innerHTML='<div class="empty">'+icon(empty[0])+'<h3>'+empty[1]+'</h3><span>'+empty[2]+'</span></div>';
  }
}
async function refresh(){
  const requestId=++serial;
  found=null;limit=18;
  if(query){
    updateButtons(); $('status').textContent='Идёт поиск…'; $('results').replaceChildren(); $('more').hidden=true;
    try{
      const data=await api('search',{query,mode,ids:subset().map(d=>d.id)});
      if(requestId!==serial)return;
      found=data;
    } catch(e){if(requestId===serial){$('status').textContent=e.message; $('total').textContent='—';} return;}
  }
  render();
}
function changePage(section){
  page=section; query=''; $('query').value=''; $('format').value='';
  $('sidebar').classList.remove('shown');$('shade').hidden=true;
  $('pageTitle').textContent=pages[page]||page;
  document.title='Junkie · '+$('pageTitle').textContent;
  $('library').hidden=page==='metrics';$('metrics').hidden=page!=='metrics';
  window.scrollTo(0,0); updateButtons();
  if(page==='metrics'){++serial; showMetrics().catch(e=>notify(e.message));} else refresh();
}
async function preview(key){
  const item=library.find(d=>d.id===key);
  const data=await api('doc/'+encodeURIComponent(key));
  Object.assign(item,await api('doc/'+encodeURIComponent(key)+'/open',{}));
  details('<h2>'+esc(title(data))+'</h2>'+badge(data)+'<p>'+esc(data.filename)+' · '+sizes(data.size)+' · '+date(data.date)+'</p>'+
    '<pre>'+esc(data.text)+'</pre>'+(data.truncated?'<p>Показано начало документа. Полная версия доступна в оригинале.</p>':'')+
    '<a class="primary" href="/api/file/'+encodeURIComponent(key)+'" download>'+icon('download')+'Скачать оригинал</a>',true);
  if(page==='recent')render();
}
function uploadDialog(){
  details('<h2>Добавить файлы</h2><p>Оригиналы и поисковый индекс остаются на этом устройстве.</p><button class="drop" id="drop">'+icon('upload')+'<strong>Выберите или перетащите файлы</strong><small>PDF, DOCX, PPTX, TXT, MD, HTML, TEX · до 25 МБ</small></button><p id="uploadState" role="status"></p>');
  const drop=$('drop');
  drop.onclick=()=>$('files').click();
  drop.ondragover=e=>{e.preventDefault();drop.classList.add('over');};
  drop.ondragleave=()=>drop.classList.remove('over');
  drop.ondrop=e=>{e.preventDefault();drop.classList.remove('over'); if(!drop.disabled)upload([...e.dataTransfer.files]).catch(err=>notify(err.message));};
}
async function upload(files){
  if(!files.length)return;
  const state=$('uploadState'); $('drop').disabled=true;$('add').disabled=true;
  const errors=[];let added=0;
  try{
    for(const file of files){
      state.textContent='Индексирую '+file.name+'…';
      const form=new FormData();form.append('file',file);
      try{await api('upload',form);added++;}catch(e){errors.push(file.name+' — '+e.message);}
    }
    if(added){await load();$('sort').value='date';changePage('all');}
    if(errors.length){state.textContent=errors.join(' · ');if(!$('modal').open)notify(errors.join(' · '));}
    else{$('modal').close();notify('Добавлено файлов — '+added);}
  }finally{$('files').value='';$('add').disabled=false;if($('drop'))$('drop').disabled=false;}
}
function metricTable(trials) {
  const fmt=(n,d=2)=>n.toLocaleString('ru-RU',{minimumFractionDigits:d,maximumFractionDigits:d});
  const total=(key,field)=>trials.reduce((sum,t)=>sum+t[key][field],0);
  const fields=[
    ['HitRate@5','HitRate@5'],['MRR@5','MRR@5'],['Recall@5','Recall@5'],['Precision@5','Precision@5'],
    ['Верное действие','ActionAccuracy'],['Смысловые запросы','semantic_hits'],['Задержка P95','p95_ms']
  ];
  const body=fields.map(([name,field])=>{
    const methods=['current','hybrid'];
    const values=methods.map(k=>total(k,field)/trials.length);
    const cells=values.map((v,i)=>{
      const best=(v-values[1-i])*(field==='p95_ms'?-1:1)>0;
      const label=field==='semantic_hits'?total(methods[i],field)+' / '+total(methods[i],'semantic_count'):
        field==='p95_ms'?fmt(v)+' мс':field==='MRR@5'?fmt(v,4):fmt(v*100)+'%';
      return '<td class="'+(best?'best':'')+'">'+label+'</td>';
    });
    return '<tr><td>'+name+'</td>'+cells.join('')+'</tr>';
  }).join('');
  return '<table><thead><tr><th>Метрика</th><th>BM25</th><th>BM25 + E5</th></tr></thead><tbody>'+body+'</tbody></table>';
}
async function showMetrics(){
  const data=await api('metrics');
  const local=data.local;
  const delta=local.hybrid.hits-local.current.hits;
  const plannerDelta=data.trials.reduce((n,t)=>n+t.hybrid.hits-t.current.hits,0);
  const sign=value=>(value>0?'+':'')+value;
  $('metrics').innerHTML='<div class="summary"><h2>Как меняется HitRate@5</h2>Разница в числе запросов, где нужный документ попал в первую пятёрку после подключения E5. В локальном режиме '+sign(delta)+' из '+local.current.searches+', с планировщиком Junkie '+sign(plannerDelta)+' из '+data.trials.reduce((n,t)=>n+t.current.searches,0)+'.</div>'+
    '<h2>Локальный поиск в библиотеке</h2><p class="intro">Правила B1 без OpenRouter. Один прогон на открытой выборке КТ-4. Из '+local.current.requests+' запросов для '+local.current.searches+' известны подходящие документы.</p>'+metricTable([local])+
    '<h2>Junkie с планировщиком</h2><p class="intro">Средние по трём повторам на той же выборке. Для каждой пары использованы одинаковые записанные ответы модели, включая переводы и фильтры.</p>'+metricTable(data.trials)+
    '<h3>Как читать результаты</h3><p class="intro">HitRate@5 показывает, как часто нужный документ попадает в первые пять результатов. Чем выше MRR@5, тем ближе первое верное совпадение к началу списка. Для смысловых запросов показано число попаданий за все повторы. Задержка P95 измерена на готовом индексе без сетевых вызовов. Ваши файлы и запросы в этот отчёт не входят.</p>';
}
$('hamburger').onclick=()=>{$('sidebar').classList.add('shown');$('shade').hidden=false;};
$('shade').onclick=()=>{$('sidebar').classList.remove('shown');$('shade').hidden=true;};
$('close').onclick=()=>$('modal').close();
$('modal').onclick=e=>{if(e.target===$('modal'))$('modal').close();};
$('add').onclick=uploadDialog;
$('files').onchange=e=>upload([...e.target.files]).catch(err=>notify(err.message));
$('about').onclick=()=>details('<h2>Как работает поиск</h2><h3>По словам · BM25</h3><p>Ищет слова из запроса в названиях и тексте. Подходит для терминов и точных имён файлов.</p><h3>Гибридный · BM25 + E5</h3><p>Дополнительно сравнивает смысл запроса с фрагментами документов. Полезно, если вы помните идею, а не формулировку. Пометка «По смыслу» означает, что документ попал в выдачу только благодаря E5. Такие совпадения могут быть приблизительными. Для точных имён и сортировки по дате используется обычный поиск.</p><p>Оба режима работают локально. Ключ OpenRouter не нужен.</p>');
$('searchBox').onsubmit=e=>{e.preventDefault(); query=$('query').value.trim();refresh();};
$('query').oninput=()=>{$('clear').hidden=!$('query').value;if(!$('query').value&&query){query='';refresh();}};
$('clear').onclick=()=>{$('query').value='';query='';refresh();$('query').focus();};
$('format').onchange=refresh;
$('sort').onchange=render;
$('more').onclick=()=>{limit+=18;render();};
document.addEventListener('keydown',e=>{
  if(e.key==='Escape')$('shade').click();
  if((e.key==='/'||(e.key==='k'&&(e.ctrlKey||e.metaKey)))&&!$('modal').open&&document.activeElement!==$('query')&&page!=='metrics'){
    e.preventDefault();$('query').focus();
  }
});
document.addEventListener('click',async e=>{
  const button=e.target.closest('button');
  if(!button)return;
  const data=button.dataset;
  try{
    if(data.section)changePage(data.section);
    if(data.view){view=data.view;render();}
    if(data.mode){
      if(data.mode==='hybrid'&&!hasHybrid){notify('Локальная модель E5 не подключена');return;}
      mode=data.mode; query=$('query').value.trim();refresh();
    }
    if(data.star){
      const doc=library.find(d=>d.id===data.star);
      Object.assign(doc,await api('doc/'+encodeURIComponent(doc.id)+'/favorite',{}));
      if(page==='starred'&&query)refresh();else render();
    }
    if(data.doc)await preview(data.doc);
  }catch(error){notify(error.message);}
});
load().then(render).catch(e=>$('status').textContent='Не удалось загрузить архив. '+e.message);
