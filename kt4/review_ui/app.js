"use strict";
const $ = id => document.getElementById(id);
const labels = {title:"Название", description:"Описание", topic:"Тема", tags:"Теги"};
const locators = {line:"Строка", page:"Страница", paragraph:"Абзац", slide:"Слайд"};
const locator = value => value.replace(/^(\w+):/, (_, k) => (locators[k] || k) + " ");
const make = (name, value) => {
  const element = document.createElement(name);
  element.textContent = value;
  return element;
};
const prefix = "junkie-review-v1:";
let tasks, sources, answers, current, choice, revision, busy = false, conflict = false;
let visibleSource, units, textMode = false;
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
function setChoice(value) {
  choice = value;
  $("yes").setAttribute("aria-pressed", value === true);
  $("no").setAttribute("aria-pressed", value === false);
}
function payload() {
  return {rev:revision, reviewer:$("author").value.trim(), passed:choice,
    concept:$("concept").value.trim(), reason:$("reason").value.trim()};
}
function draft() {
  if (!current || busy || conflict) return;
  const data = payload();
  if (data.reviewer) localStorage.setItem(prefix+"author",data.reviewer);
  data.reason = $("reason").value;
  data.concept = $("concept").value;
  localStorage.setItem(prefix + current.key, JSON.stringify(data));
  localStorage.setItem(prefix+"resume",current.key);
  $("draft").textContent = "Черновик в этом браузере";
}
function populate(data) {
  setChoice(data.passed ?? null);
  $("reason").value = data.reason || "";
  $("concept").value = data.concept || "";
  $("author").value = data.reviewer || localStorage.getItem(prefix+"author") || "";
}
function selectNext(list, from = -1) {
  return list.find((t,i) => i>from && !answers[t.key]) || list.find(t=>!answers[t.key]) || list[0];
}
function menu() {
  const done = Object.keys(answers).length;
  $("count").textContent = done + " из " + tasks.length + " готово";
  $("done").max = tasks.length;
  $("done").value = done;
  $("export").disabled = busy || done !== tasks.length;
  const documentTasks = tasks.filter(t=>t.source===current.source);
  const completed = list => list.filter(t=>answers[t.key]).length + "/" + list.length;
  $("doc").replaceChildren(...Object.keys(sources).sort().map(id => {
    const group = tasks.filter(t=>t.source===id);
    return new Option(completed(group) + "  ·  " + sources[id].file, id);
  }));
  $("doc").value = current.source;
  $("tabs").replaceChildren();
  for (const [field,label] of Object.entries(labels)) {
    const list = documentTasks.filter(t=>t.field===field);
    if (!list.length) continue;
    const button = make("button", label + " " + completed(list));
    button.classList.toggle("active", field === current.field);
    button.onclick = () => show(selectNext(list));
    $("tabs").append(button);
  }
  const group = documentTasks.filter(t=>t.field===current.field);
  $("pick").replaceChildren(...group.map((t,i) =>
    new Option((answers[t.key] ? "✓ " : "") + (i+1) + "/" + group.length + " · " + t.value, t.key)));
  $("pick").value = current.key;
  $("prev").disabled = tasks.indexOf(current) === 0;
  $("status").textContent = answers[current.key] ? "Проверено" : "На проверке";
  $("save").textContent = answers[current.key] ? "Обновить и далее →" : "Сохранить и далее →";
}
function renderSource(source) {
  $("download").href = "/api/source/" + current.source + "?download";
  $("fragments").replaceChildren();
  for (const f of source.fragments) {
    const el = make("article","");
    el.id = "fragment-" + f.id;
    const head = make("div","");
    head.className = "row";
    const insert = make("button","+ В обоснование");
    insert.onclick = () => {
      const field = $("reason");
      field.value += (field.value.trim() ? " " : "") + f.id + " «" + f.quote + "»";
      draft(); field.focus();
    };
    head.append(make("span",f.id+" · "+locator(f.locator)),insert);
    el.append(head,make("p",f.purpose),make("blockquote",f.quote));
    $("fragments").append(el);
  }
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
function show(task) {
  if (busy) return;
  current = task;
  notice();
  const source = sources[task.source], tag = task.field === "tags";
  if (visibleSource !== current.source) {
    visibleSource = current.source;
    units = null;
    $("search").value = "";
    renderSource(source);
    $("fragments").scrollTop = 0;
    switchSource(textMode);
  }
  menu();
  $("body").scrollTop = 0;
  $("value").textContent = task.value;
  $("value").classList.toggle("long",task.value.length>95);
  $("tag").hidden = !tag;
  $("question").textContent = tag ? "Источник подтверждает тег?" : "Значение соответствует критериям?";
  const rubric = $("rubric");
  rubric.replaceChildren();
  function line(label,values) {
    if (!values?.length) return;
    const p = make("p","");
    p.append(make("b",label),values.join(" · "));
    rubric.append(p);
  }
  if (tag) {
    line("Примеры неподходящих тегов",source.tags.rejected_examples);
    const concepts = source.tags.accepted_concepts;
    const options = new Set([task.value,...concepts.map(c=>c.label)]);
    tasks.filter(t=>t.source===task.source && answers[t.key]?.concept).forEach(t=>options.add(answers[t.key].concept));
    $("suggestions").replaceChildren(...Array.from(options,v=>new Option(v,v)));
    $("conceptList").replaceChildren();
    for (const label of new Set([task.value,...concepts.map(c=>c.label)])) {
      const b = make("button",label);
      const c = concepts.find(c=>c.label===label);
      if (c) b.title = [...c.aliases,...c.evidence].join(" · ");
      b.onclick = () => { $("concept").value=label; draft(); };
      $("conceptList").append(b);
    }
  } else {
    const rule = source.criteria[task.field];
    line("Важно передать",rule.must_convey);
    line("Не должно быть",rule.must_not_claim);
    const links = make("div","");
    links.className = "chips";
    for (const id of rule.evidence) {
      const link = make("button","↗ " + id);
      link.onclick = () => {
        switchSource(false);
        const target = $("fragment-"+id);
        target?.scrollIntoView({block:"center"});
        target?.animate([{background:"#ffdfc6"},{background:"transparent"}],1100);
      };
      links.append(link);
    }
    rubric.append(links);
  }
  const saved = answers[current.key] || {rev:0};
  const pending = JSON.parse(localStorage.getItem(prefix+task.key) || "null");
  revision = saved.rev;
  conflict = Boolean(pending && pending.rev!==revision);
  $("conflict").hidden = !conflict;
  for (const id of ["yes","no","reason","concept"]) $(id).disabled = conflict;
  $("save").disabled = conflict;
  populate(pending || saved);
  $("draft").textContent = pending ? "Черновик в этом браузере" : saved.reviewer ? "Проверил(а) " + saved.reviewer : "";
  if (conflict) {
    $("previous").textContent = "Другая вкладка сохранила оценку. " + saved.reviewer +
      " · " + (saved.passed ? "Да" : "Нет") + " · " + (saved.concept || "") + " " + saved.reason;
    $("restore").onclick=()=>{ conflict=false; draft(); show(task); };
    $("fresh").onclick=()=>{ localStorage.removeItem(prefix+task.key); show(task); };
  }
}
function lock(value) {
  busy = value;
  document.querySelectorAll("button,select,input,textarea").forEach(e=>e.disabled=value);
  $("export").disabled = value || Object.keys(answers).length!==tasks.length;
  $("save").disabled = value || conflict;
}
async function save() {
  if (busy || conflict || !current) return;
  const answer = payload();
  const invalid = !answer.reviewer ? "author" : current.field==="tags" && !answer.concept ? "concept" :
    choice===null ? "yes" : !answer.reason ? "reason" : null;
  if (invalid) {
    notice({author:"Введите имя проверяющего.",concept:"Укажите понятие для тега.",yes:"Выберите «Да» или «Нет».",reason:"Добавьте обоснование по источнику."}[invalid]);
    $(invalid).focus(); return;
  }
  draft(); lock(true);
  try {
    answers[current.key] = await (await request("/api/review/"+current.key,answer)).json();
    localStorage.removeItem(prefix+current.key);
    localStorage.removeItem(prefix+"resume");
    localStorage.setItem(prefix+"author",answer.reviewer);
    lock(false);
    if (tasks.every(t=>answers[t.key])) {
      show(current);
      notice("Все оценки сохранены. Нажмите «Экспорт ZIP», чтобы пересчитать метрики и скачать результаты.");
    } else show(selectNext(tasks,tasks.indexOf(current)));
    if (matchMedia("(max-width:800px)").matches) document.querySelector(".review").scrollIntoView();
  } catch (e) {
    lock(false); notice(e.message);
    if (e.status===409) {
      const link = make("a","Обновить данные");
      link.href="/"; $("notice").append(link);
      localStorage.setItem(prefix+"resume",current.key);
    }
  }
}
async function download() {
  lock(true);
  try {
    const file = await (await request("/api/export",{})).blob();
    const a=make("a",""); a.href=URL.createObjectURL(file); a.download="junkie-reviews.zip"; a.click();
    setTimeout(()=>URL.revokeObjectURL(a.href),30000);
    notice("Метрики пересчитаны. Копия архива сохранена на сервере в папке разметки.");
  } catch(e) {notice(e.message);} finally {lock(false);}
}
async function start() {
  const data=await (await request("/api/tasks")).json();
  ({tasks,sources,answers}=data);
  $("method").textContent = "Одинаковые значения одного поля в одном документе проверяются один раз. Ваши решения будут применены к "+data.forms+" формам. Названия моделей скрыты.";
  $("doc").onchange=()=>show(selectNext(tasks.filter(t=>t.source===$("doc").value)));
  $("pick").onchange=()=>show(tasks.find(t=>t.key===$("pick").value));
  $("quotes").onclick=()=>switchSource(false);
  $("text").onclick=()=>switchSource(true);
  $("search").oninput=()=>{if(units) filterText();};
  $("yes").onclick=()=>{setChoice(true);draft();};
  $("no").onclick=()=>{setChoice(false);draft();};
  for (const id of ["author","concept","reason"]) $(id).oninput=draft;
  $("prev").onclick=()=>show(tasks[Math.max(0,tasks.indexOf(current)-1)]);
  $("skip").onclick=()=>{
    const i=tasks.indexOf(current);
    const next=selectNext(tasks,i);
    show(next===current ? tasks[(i+1)%tasks.length] : next);
  };
  $("save").onclick=save;
  $("export").onclick=download;
  document.addEventListener("keydown",e=>{
    if (busy || e.repeat) return;
    if ((e.ctrlKey || e.metaKey) && e.key==="Enter") { e.preventDefault();save(); }
    else if (!e.ctrlKey && !e.metaKey && !["INPUT","TEXTAREA","SELECT"].includes(e.target.tagName)) {
      if(e.key==="1") $("yes").click();
      if(e.key==="2") $("no").click();
    }
  });
  const resume=localStorage.getItem(prefix+"resume");
  show(tasks.find(t=>t.key===resume) || selectNext(tasks));
}
start().catch(e=>notice("Ошибка загрузки. "+e.message));
