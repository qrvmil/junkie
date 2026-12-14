"use strict";
const $ = id => document.getElementById(id);
const locators = {line:"Строка", page:"Страница", paragraph:"Абзац", slide:"Слайд"};
const locator = value => value.replace(/^(\w+):/, (_, k) => (locators[k] || k) + " ");
const make = (name, value) => {
  const element = document.createElement(name);
  element.textContent = value;
  return element;
};
const prefix = "junkie-review-v1:";
let tasks, sources, answers, current, author, pendingVote, busy = false;
let visibleSource, units, textMode = false;
const saving = new Set();
const snippets = new Map();
const normalize = text => text.toLowerCase().replaceAll("ё","е").replace(/[‐‑–—-]/g," ");
function findSnippet(tag, lines) {
  const phrase=normalize(tag).match(/[\p{L}\p{N}]+/gu)?.join(" ");
  if (!phrase) return null;
  const pattern=new RegExp("(?<![\\p{L}\\p{N}])"+phrase.replaceAll(" ","[\\s-]+")+"(?![\\p{L}\\p{N}])","u");
  for (const [location,text,folded] of lines) {
    const match=pattern.exec(folded);
    if(!match) continue;
    const start=Math.max(0,match.index-45), end=match.index+match[0].length+85;
    return {id:locator(location),quote:(start?"…":"")+text.slice(start,end).trim()+(end<text.length?"…":"")};
  }
  return null;
}
async function showSnippets() {
  const id=current.source;
  const missing=group().filter(t=>!defaults(t).citations.length && !snippets.has(t.key));
  if (!missing.length) return;
  try {
    const raw=units || await (await request("/api/source/"+id)).json();
    const lines=raw.map(([k,v])=>[k,v,normalize(v)]);
    for (const t of missing) {
      const match=findSnippet(t.value,lines);
      snippets.set(t.key,match);
      const node=$("snippet-"+t.key);
      if (node) node.textContent=match ? quote(match) : "Точного совпадения нет";
    }
  } catch {
    for (const t of missing) {
      const node=$("snippet-"+t.key);
      if (node) node.textContent="Текст недоступен. Можно оценить по фрагментам.";
    }
  }
}
function notice(message = "") {
  $("notice").textContent = message;
  $("notice").hidden = !message;
}
async function request(path, data) {
  const res = await fetch(path, data ? {
    method:"POST", headers:{"Content-Type":"application/json","X-Junkie":"local"}, body:JSON.stringify(data)
  } : {});
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw Object.assign(new Error(body.error || "Запрос не выполнен (" + res.status + ")."), {status:res.status});
  }
  return res;
}
function filterText() {
  const term = $("search").value.trim().toLowerCase();
  const matches = units.filter(([,v])=>v.toLowerCase().includes(term));
  const content = document.createDocumentFragment();
  for (const [k,v] of matches) content.append(make("small",locator(k)),make("p",v));
  $("units").replaceChildren(matches.length ? content : make("p","Совпадений нет"));
  $("units").scrollTop = 0;
}
async function switchSource(full) {
  textMode = full;
  $("quotes").classList.toggle("active", !full);
  $("text").classList.toggle("active", full);
  $("reader").hidden = !full;
  $("fragments").hidden = full;
  if (!full || units) return;
  const id = current.source;
  $("units").textContent = "Загружаем текст…";
  try {
    const result = await (await request("/api/source/"+id)).json();
    if (current.source !== id) return;
    units = result;
    filterText();
  } catch {
    if (current.source === id) $("units").textContent = "Не удалось прочитать источник. Скачайте оригинал.";
  }
}
const sections = {title:"Названия",description:"Описания",topic:"Темы",tags:"Теги"};
const questions = {
  title:"Какие названия подходят документу?",
  description:"Какие описания точны?",
  topic:"Какие темы подходят документу?",
  tags:"Какие теги подходят документу?"
};
const group = () => tasks.filter(t=>t.source===current.source && t.field===current.field);
const unanswered = t => !answers[t.key];
function draft(t) {
  const saved=JSON.parse(localStorage.getItem(prefix+t.key) || "null");
  // The old single-item form also stored drafts when only the name had changed.
  return saved && (saved.passed!=null || saved.reason?.trim() || saved.concept?.trim()) ? saved : null;
}
const rev = t => answers[t.key]?.rev || 0;
const quote = f => f.id+" «"+f.quote+"»";
function button(label, fn, cls="") {
  const b=make("button",label);
  b.className=cls;
  b.onclick=fn;
  return b;
}
function defaults(t) {
  const source=sources[t.source], tag=t.field==="tags";
  const entry=tag && source.tags.accepted_concepts.find(c=>
    [c.label,...c.aliases].some(v=>normalize(v)===normalize(t.value)));
  const refs=(tag ? entry?.evidence : source.criteria[t.field].evidence) || [];
  const citations=source.fragments.filter(f=>refs.includes(f.id));
  if (tag && !citations.length && snippets.get(t.key)) citations.push(snippets.get(t.key));
  return {concept:tag ? (entry?.label || t.value) : "", citations,
    reason:citations.map(quote).join(" ")};
}
function askName(fn) {
  pendingVote=fn;
  $("name").value=author;
  $("confirm").textContent=fn ? "Запомнить и продолжить" : "Запомнить";
  $("nameDialog").showModal();
}
function markDraft(t,data) {
  localStorage.setItem(prefix+t.key,JSON.stringify(data));
  localStorage.setItem(prefix+"resume",t.key);
}
function progress() {
  const n=Object.keys(answers).length;
  $("count").textContent=n+" / "+tasks.length;
  $("done").max=tasks.length;
  $("done").value=n;
  $("export").hidden=n!==tasks.length;
  const ids=Object.keys(sources).sort();
  $("docLabel").textContent="Документ "+(ids.indexOf(current.source)+1)+" из "+ids.length;
  $("doc").replaceChildren(...ids.map(id=>{
    const list=tasks.filter(t=>t.source===id);
    const complete=list.every(t=>answers[t.key]);
    return new Option((complete ? "✓ " : "")+sources[id].file,id);
  }));
  $("doc").value=current.source;
  $("tabs").replaceChildren();
  for (const [k,label] of Object.entries(sections)) {
    const list=tasks.filter(t=>t.source===current.source && t.field===k);
    if (!list.length) continue;
    const b=button(label,()=>show(list[0]),k===current.field ? "active" : "");
    b.append(make("span",list.filter(t=>answers[t.key]).length+"/"+list.length));
    $("tabs").append(b);
  }
  const remaining=group().filter(unanswered);
  $("status").textContent=remaining.length ? "Осталось в разделе: "+remaining.length : "✓ Раздел готов";
  const next=nextTask();
  $("next").textContent=!next ? "Скачать результаты ↓" :
    next.source!==current.source ? "Следующий документ →" :
    next.field===current.field ? "К пропущенному ↓" : "Далее · "+sections[next.field].toLowerCase()+" →";
  if(n===tasks.length) $("status").textContent="✓ Все оценки сохранены";
}
function nextTask() {
  const rest=tasks.filter(t=>unanswered(t) && (t.source!==current.source || t.field!==current.field));
  return rest.find(t=>tasks.indexOf(t)>tasks.indexOf(current)) || rest[0] || group().find(unanswered);
}
function renderSource() {
  const source=sources[current.source];
  $("download").href="/api/source/"+current.source+"?download";
  const ids=defaults(current).citations.map(f=>f.id);
  $("fragments").replaceChildren();
  for (const f of [...source.fragments].sort((a,b)=>Number(ids.includes(b.id))-Number(ids.includes(a.id)))) {
    const el=make("article","");
    el.classList.toggle("related",ids.includes(f.id));
    const head=make("small","");
    head.append(make("b",f.id),f.purpose+" · "+locator(f.locator));
    el.append(head,make("blockquote",f.quote));
    $("fragments").append(el);
  }
  $("fragments").scrollTop=0;
  if (visibleSource!==current.source) {
    visibleSource=current.source;
    units=null;
    $("search").value="";
    switchSource(false);
  }
}
function show(task) {
  if(busy || !task) return;
  current=task;
  notice();
  const source=sources[task.source], tag=task.field==="tags";
  $("question").textContent=questions[task.field];
  $("rule").textContent=tag ? "Просто жми «Да» или «Нет». Ответ сразу сохранится." :
    "Важно передать: "+source.criteria[task.field].must_convey.join(" · ")+".";
  const exclusions=tag ? source.tags.rejected_examples : source.criteria[task.field].must_not_claim;
  if(exclusions?.length) {
    const help=make("details","");
    help.append(make("summary","Что не подходит?"),make("p",exclusions.join(" · ")));
    $("rule").append(help);
  }
  const ids=defaults(task).citations.map(f=>f.id).join(", ");
  $("hint").textContent=tag ? "Цитаты — подсказки. Совпадения может не быть даже у подходящего тега. Понятие можно изменить." :
    "«Да» сохранит оценку с цитатами "+ids+". Для «Нет» выбери причину.";
  renderSource();
  progress();
  $("list").replaceChildren(...group().map(row));
  if (tag) showSnippets();
  $("list").scrollTop=0;
}
function row(t) {
  const el=make("div","");
  el.className="item";
  el.id="item-"+t.key;
  const saved=answers[t.key], pending=draft(t), def=defaults(t);
  const vote=make("div",""), copy=make("div",""), actions=make("div","");
  vote.className="vote"; copy.className="copy"; actions.className="actions";
  copy.append(make("p",t.value));
  if (t.field==="tags") {
    const snippet=make("small",def.reason || (snippets.has(t.key) ? "Точного совпадения нет" : "Ищу в тексте…"));
    snippet.id="snippet-"+t.key;
    snippet.className="snippet";
    copy.append(snippet);
  }
  if (saved || t.field==="tags" || pending) {
    let caption=pending ? "Черновик" : saved ? "Изменить" : "Понятие";
    if (t.field==="tags") caption+=" · "+(pending?.concept || saved?.concept || def.concept);
    const edit=button(caption,()=>openEditor(t,el,pending || saved || {...def,rev:0,passed:null,reason:""}),"edit");
    if (saved) edit.title=saved.reviewer+" · "+saved.reason;
    copy.append(edit);
  }
  for(const yes of [true,false]){
    const b=button(yes?"✓ Да":"× Нет",()=>voteFor(t,yes),yes?"yes":"no");
    b.setAttribute("aria-pressed",saved?.passed===yes);
    actions.append(b);
  }
  vote.append(copy,actions);
  el.append(vote);
  if(pending)openEditor(t,el,pending);
  return el;
}
function voteFor(t,passed) {
  if (busy || saving.has(t.key)) return;
  if (!author) {askName(()=>voteFor(t,passed));return;}
  const el=$("item-"+t.key);
  const previous=draft(t) || answers[t.key];
  const def=defaults(t);
  if (previous && previous.rev!==rev(t)) {openEditor(t,el,previous);return;}
  if (answers[t.key]?.passed===passed && !draft(t)) {openEditor(t,el,answers[t.key]);return;}
  const data={rev:rev(t),passed,concept:previous?.concept ?? def.concept,reviewer:author,
    reason:previous?.passed===passed && previous.reason ? previous.reason : passed ? def.reason : ""};
  if (t.field==="tags") {
    data.concept=data.concept.trim() || def.concept;
    if (!data.reason.trim()) {
      const verdict=passed ? "подходит" : "не подходит";
      data.reason="Оценка проверяющего без цитаты: «"+t.value+"» "+verdict+" для "+sources[t.source].file;
    }
    save(t,data);
    return;
  }
  if (passed && data.reason && !draft(t)?.reason) {save(t,data);return;}
  markDraft(t,data);
  openEditor(t,el,data);
  el.scrollIntoView({block:"nearest"});
}
function openEditor(t,el,initial) {
  const data={...initial};
  el.querySelector(".editor")?.remove();
  const box=make("div","");
  box.className="editor";
  el.append(box);
  if (data.rev!==rev(t)) {
    const saved=answers[t.key];
    box.append(make("p","Другая вкладка изменила оценку. Сейчас сохранено: "+saved.reviewer+
      " · "+(saved.passed?"Да":"Нет")+" · "+(saved.concept || "")+" "+saved.reason),
      make("p","Твой черновик: "+(data.passed?"Да":"Нет")+" · "+(data.concept || "")+" "+data.reason),
      button("Вернуть мой черновик",()=>{
        data.rev=rev(t); markDraft(t,data);openEditor(t,el,data);
      }),button("Оставить сохранённое",()=>discard(t)));
    return;
  }
  function remember(){markDraft(t,data);}
  function commit(){
    if(!author){askName(commit);return;}
    if(data.passed==null){notice("Выбери «Да» или «Нет» в строке.");return;}
    if(t.field==="tags" && !data.concept.trim()){notice("Введи общее понятие для тега.");return;}
    if(!data.reason.trim()){notice("Выбери причину или напиши свою.");return;}
    data.reviewer=author;
    save(t,data);
  }
  const title=make("strong",data.passed==null ? "Выбери «Да» или «Нет» в строке" : data.passed ? "Почему подходит?" : "Почему не подходит?");
  box.append(title);
  if(t.field==="tags"){
    const label=make("label","Понятие для этого тега и его синонимов");
    const input=make("input","");
    input.value=data.concept;
    const options=make("datalist","");
    options.id="options-"+t.key;
    const concepts=new Set(sources[t.source].tags.accepted_concepts.map(c=>c.label));
    tasks.filter(v=>v.source===t.source && answers[v.key]?.concept).forEach(v=>concepts.add(answers[v.key].concept));
    for (const v of concepts) options.append(new Option(v,v));
    input.setAttribute("list",options.id);
    input.oninput=()=>{data.concept=input.value;remember();};
    label.append(input,options);box.append(label);
  }
  const chips=make("div","");
  chips.className="chips";
  if(data.passed===false) {
    const rule=sources[t.source].criteria[t.field];
    const reasons=t.field==="tags" ? ["Нет в источнике","Слишком общий","Другая тема"] :
      ["Упущено главное","Лишние факты","Искажает смысл"];
    const reference=rule?.must_convey.join(" · ") || sources[t.source].file;
    for(const reason of reasons) chips.append(button(reason,()=>{
      data.reason=reason+" — "+(rule ? "критерий: " : "источник: ")+reference;
      if(rule) data.reason+=". "+defaults(t).reason;
      commit();
    }));
    box.append(make("small","Нажми на причину, чтобы сохранить отказ."));
  } else if(data.passed===true) {
    for(const f of sources[t.source].fragments) chips.append(button(f.id+" · "+f.purpose,()=>{
      data.reason=quote(f);commit();
    }));
    box.append(make("small","Нажми на фрагмент, чтобы сохранить с этой цитатой."));
  }
  box.append(chips);
  const note=make("textarea","");
  note.rows=2; note.maxLength=3000;
  note.value=data.reason || "";
  note.placeholder="Или напиши своё обоснование";
  note.setAttribute("aria-label","Обоснование");
  note.oninput=()=>{data.reason=note.value;remember();};
  const line=make("div","");
  line.className="line";
  if (data.passed!=null) line.append(button("Сохранить",commit,"primary"));
  line.append(button("Отмена",()=>discard(t)));
  box.append(note,line);
}
function discard(t) {
  localStorage.removeItem(prefix+t.key);
  if(localStorage.getItem(prefix+"resume")===t.key) localStorage.removeItem(prefix+"resume");
  $("item-"+t.key).replaceWith(row(t));
}
async function save(t,data) {
  if (busy || saving.has(t.key)) return;
  saving.add(t.key);
  notice();
  markDraft(t,data);
  const el=$("item-"+t.key);
  el.inert=true;
  $("status").textContent="Сохраняю…";
  try {
    answers[t.key]=await (await request("/api/review/"+t.key,data)).json();
    localStorage.removeItem(prefix+t.key);
    if(localStorage.getItem(prefix+"resume")===t.key) localStorage.removeItem(prefix+"resume");
    $("item-"+t.key)?.replaceWith(row(t));
    progress();
    if (group().some(unanswered)) $("status").textContent="✓ Сохранено · осталось "+group().filter(unanswered).length;
  } catch(e) {
    notice(e.message);
    $("status").textContent="Не сохранено";
    if (e.status===409) {
      const refresh=button("Обновить данные",()=>location.reload());
      $("notice").append(" ",refresh);
    } else if (el.isConnected) openEditor(t,el,data);
  } finally {saving.delete(t.key);el.inert=false;}
}
async function download() {
  if (busy || saving.size) return;
  busy=true;
  try {
    const file = await (await request("/api/export",{})).blob();
    const a=make("a",""); a.href=URL.createObjectURL(file); a.download="junkie-reviews.zip"; a.click();
    setTimeout(()=>URL.revokeObjectURL(a.href),30000);
    notice("Метрики пересчитаны. Копия архива сохранена на сервере в папке разметки.");
  } catch(e) {notice(e.message);} finally {busy=false;}
}
async function start() {
  const data=await (await request("/api/tasks")).json();
  ({tasks,sources,answers}=data);
  author=localStorage.getItem(prefix+"author") || "";
  $("author").textContent=author || "Указать имя";
  $("author").onclick=()=>askName(null);
  $("cancel").onclick=()=>$("nameDialog").close();
  $("nameForm").onsubmit=e=>{
    e.preventDefault();
    author=$("name").value.trim();
    if(!author){$("name").focus();return;}
    localStorage.setItem(prefix+"author",author);
    $("author").textContent=author;
    $("nameDialog").close();
    pendingVote?.();
  };
  $("doc").onchange=()=>{
    const list=tasks.filter(t=>t.source===$("doc").value);
    show(list.find(unanswered)||list[0]);
  };
  $("quotes").onclick=()=>switchSource(false);
  $("text").onclick=()=>switchSource(true);
  $("search").oninput=()=>{if(units) filterText();};
  $("export").onclick=download;
  $("next").onclick=()=>{
    const task=nextTask();
    if (!task) return download();
    show(task);
    $("item-"+task.key).scrollIntoView({block:"nearest"});
  };
  document.addEventListener("keydown",e=>{
    if (busy || e.repeat || $("nameDialog").open || e.ctrlKey || e.metaKey || e.altKey ||
        ["INPUT","TEXTAREA","SELECT"].includes(e.target.tagName)) return;
    if(!["1","2"].includes(e.key))return;
    const task=group().find(t=>unanswered(t) && !saving.has(t.key));
    if(!task)return;
    const el=$("item-"+task.key);
    el.scrollIntoView({block:"nearest"});
    if(!el.querySelector(".editor")) voteFor(task,e.key==="1");
  });
  const resume=localStorage.getItem(prefix+"resume");
  const task=tasks.find(t=>t.key===resume) || tasks.find(t=>draft(t)) || tasks.find(unanswered) || tasks[0];
  $("workspace").hidden=false;
  show(task);
  $("item-"+task.key).scrollIntoView({block:"nearest"});
}
start().catch(e=>notice("Ошибка загрузки. "+e.message));
