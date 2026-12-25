"use strict";
const $ = id => document.getElementById(id);
const all = selector => document.querySelectorAll(selector);
let state, page = "settings", selected, ruleVersion, toastTimer, lastList, refreshSequence = 0;
const modes = {ai:"Qwen", template:"Шаблон", off:"Выкл."};
function toast(text, error=false) {
  clearTimeout(toastTimer);
  $("toast").hidden = false;
  $("toast").classList.toggle("error", error);
  $("toast").textContent = text;
  toastTimer = setTimeout(() => $("toast").hidden = true, error ? 6500 : 3500);
}
async function api(path, body) {
  const response = await fetch("/api/" + path, body === undefined ? {} : {
    method:"POST", headers:{"Content-Type":"application/json","X-Bot-Me":"1"}, body:JSON.stringify(body)
  });
  if (response.status === 401) {
    closeFacts();
    $("shell").hidden = true; $("gate").hidden = false;
    throw new Error("Войдите через Start.cmd");
  }
  if (!response.ok) {
    const result = await response.json().catch(()=>({}));
    throw new Error(result.error || "Ошибка локальной панели");
  }
  return response.json();
}
function bind(id, fn, event="click") {
  $(id).addEventListener(event, async e => {
    e.preventDefault();
    const button = event === "submit" ? e.submitter : $(id);
    if (button) button.disabled = true;
    try { await fn(e); }
    catch (err) { toast(err.message, true); }
    finally { if (button) button.disabled = false; }
  });
}
function form(id, fn) {bind(id, fn, "submit");}
function go(next) {
  if(next!=="chats")closeFacts();
  page = next;
  all("main section").forEach(s=>s.hidden=s.id!==page);
  all("[data-page]").forEach(b=>{
    b.classList.toggle("selected", b.dataset.page===page);
    if (b.dataset.page===page) $("heading").textContent=b.querySelector("span").textContent;
  });
  $("connect-banner").hidden=state.connected || page==="account";
  if (page === "write") recipientInfo();
  window.scrollTo(0,0);
}
all("[data-page]").forEach(b=>b.onclick=()=>go(b.dataset.page));
all("[data-open]").forEach(b=>b.onclick=()=>go(b.dataset.open));
const selectedChat = id => state.chats.find(c=>c.peer===Number(id));
const when = ts => new Date(ts*1000).toLocaleString("ru-RU");
function paintSettings() {
  $("thinking").checked=state.settings.thinking;
  $("owner_commands").checked=state.settings.owner_commands;
  $("web_search").checked=!!state.settings.web_search;
  for(const k of ["prompt","default","template","delay","new_chat_memory"]) $(k).value=state.settings[k];
  $("template-row").open=$("default").value==="template";
  hints();
  paintSearch();
}
function paintSearch(){
  const {search,settings}=state;
  $("search-row").hidden=typeof settings.web_search!=="boolean";
  $("search-pending").hidden=$("web_search").checked===settings.web_search;
  $("search-dot").classList.toggle("good",!!search?.available);
  const status=search?.status||"Нет данных о состоянии поиска";
  if($("search-status").textContent!==status)$("search-status").textContent=status;
}
$("web_search").onchange=paintSearch;
function hints() {
  $("new-memory-row").hidden=$("default").value!=="ai";
  $("retention-note").hidden=$("new-memory-row").hidden||!Number($("new_chat_memory").value);
  $("count").textContent=$("prompt").value.length+" / 1800";
  $("default-help").textContent = {
    off:"Новые чаты будут выключены. Включите нужные в разделе «Личные чаты».",
    ai:"Qwen ответит уже на первое сообщение в новом чате.",
    template:"Для чатов без индивидуального правила будет отправляться один и тот же текст."
  }[$("default").value];
}
$("default").onchange=()=>{
  if($("default").value==="template")$("template-row").open=true;
  hints();
};
$("new_chat_memory").onchange=hints;
$("prompt").oninput=hints;
$("template").oninvalid=()=>{$("template-row").open=true;};
$("command-help").onclick=()=>$("commands").showModal();
$("close-help").onclick=()=>$("commands").close();
$("mobile-api").onclick=()=>{
  $("model-config").scrollIntoView({block:"start"});
  $("api-provider").focus({preventScroll:true});
};
function modelTitle(id) {
  const qwen=id.match(/^qwen[._-]?(\d+(?:[._]\d+)?)[-_:](\d+(?:\.\d+)?b)/i);
  return qwen?"Qwen "+qwen[1].replace("_",".")+" · "+qwen[2].toUpperCase():id;
}
function apiFeedback(message="", error=false){
  $("api-feedback").hidden=!message;
  $("api-feedback").textContent=message;
  $("api-feedback").classList.toggle("error",error);
}
function showModelId(){
  const field=$("api-model");
  $("api-model-id").textContent=field.title=field.value;
  $("save-api").disabled=!field.value;
}
function fillModels(models, selected){
  const field=$("api-model");
  field.replaceChildren();
  if(!models.length)field.add(new Option("Сначала загрузи список",""));
  else if(models.length>1&&!models.includes(selected))field.add(new Option("Выбери модель",""));
  for(const name of models)field.add(new Option(name,name));
  if(models.includes(selected))field.value=selected;
  showModelId();
}
function endpointChanged(){
  const saved=state.model_api;
  const jan=$("api-provider").value==="jan";
  const same=saved.provider===$("api-provider").value && (!jan||$("api-url").value.trim()===saved.url);
  const hasKey=same && saved.has_key;
  $("api-jan").hidden=!jan;
  $("api-url").required=jan;
  $("api-url").disabled=!jan;
  $("api-key").value="";
  $("api-key").placeholder=hasKey?"Ключ сохранён · введи новый для замены":"Если сервер требует ключ";
  $("remove-key-row").hidden=!hasKey;
  $("remove-key").checked=false;
  $("api-key").disabled=false;
  const id=same && (saved.model||state.model);
  fillModels(id?[id]:[],id);
  apiFeedback();
}
function paintAPI(){
  const saved=state.model_api;
  $("api-provider").value=saved.provider;
  $("api-url").value=saved.url||"http://127.0.0.1:1337/v1";
  endpointChanged();
}
$("api-provider").onchange=endpointChanged;
$("api-url").oninput=endpointChanged;
$("api-model").onchange=showModelId;
$("remove-key").onchange=()=>{
  $("api-key").value="";
  $("api-key").disabled=$("remove-key").checked;
};
function connection(){
  const provider=$("api-provider").value;
  const config={provider};
  if(provider==="jan"){
    config.url=$("api-url").value.trim();
    const key=$("api-key").value.trim();
    if(key||$("remove-key").checked)config.key=key;
  }
  return config;
}
async function updateModel(save){
  if(!$("api-url").reportValidity())return;
  const config=connection();
  const selected=$("api-model").value;
  if(save)config.model=selected;
  const form=$("model-config");
  form.inert=true;
  apiFeedback(save?"Проверяю подключение и загружаю модель…":"Получаю список моделей…");
  try{
    if(save){
      state.model_api=await api("model",config);
      paintAPI();
      apiFeedback("Модель подключена. Настройки сохранены.");
      await refresh();
    }else{
      const {models}=await api("model/list",config);
      fillModels(models,selected);
      apiFeedback("Список загружен. Нажми «Подключить и сохранить», чтобы применить модель.");
    }
  }catch(err){
    apiFeedback(err.message,true);
  }finally{form.inert=false;}
}
bind("load-models",()=>updateModel(false));
form("model-config",()=>updateModel(true));

function account() {
  $("telegram-dot").classList.toggle("good",state.connected);
  $("telegram-status").textContent=state.connected?"Telegram подключён":"Telegram не подключён";
  $("bot-chat").hidden=!state.bot;
  if(state.bot)$("bot-chat").href="https://t.me/"+state.bot;
  else $("bot-chat").removeAttribute("href");
  $("attach").hidden=!!state.bot;
  $("botname").textContent=state.bot ? "@"+state.bot+(state.online?" · На связи":" · Подключение…") : "";
  $("verify").hidden=!state.nonce;
  if(state.nonce) $("verify").href="https://t.me/"+state.bot+"?start="+state.nonce;
  else $("verify").removeAttribute("href");
  $("owner-info").textContent=state.owner?"Владелец подтверждён.":"Откройте одноразовую ссылку под своим аккаунтом и нажмите «Запустить». Не пересылайте ссылку.";
  $("connected").textContent=state.connected?"Профиль подключён. Ответы разрешены.":"Ожидается подключение профиля и разрешение на ответы.";
  $("detach").hidden=!state.bot;
  $("connect-title").textContent=!state.bot?"Подключите профиль Telegram":!state.owner?"Подтвердите владельца в Telegram":"Завершите подключение профиля";
  $("connect-banner").querySelector("button").textContent=state.bot?"Продолжить":"Подключить";
  $("connect-banner").hidden=state.connected||page==="account";
}
function paintList() {
  $("list").replaceChildren();
  const search=$("search").value.toLowerCase();
  for (const c of state.chats) {
    if(![c.name, "@"+c.username, String(c.peer)].some(t=>t.toLowerCase().includes(search))) continue;
    const b=document.createElement("button"), small=document.createElement("small");
    const avatar=document.createElement("span"), name=document.createElement("span");
    avatar.className="initials";
    avatar.textContent=c.name.split(/\s+/).slice(0,2).map(word=>Array.from(word)[0]).join("").toUpperCase();
    name.textContent=c.name;
    small.textContent=modes[c.mode];
    b.append(avatar,name,small); b.classList.toggle("selected", c.peer===selected);
    b.onclick=()=>{choose(c.peer);paintList();};
    $("list").append(b);
  }
  if(!$("list").childElementCount) $("list").textContent="Ничего не найдено";
}
$("search").oninput=paintList;
function chatAvailability(c){
  if(!c)return;
  // The saved chat policy governs the next incoming message even after the command window closes.
  const active=c.auto_reply??(state.connected&&state.enabled&&["ai","template"].includes(c.mode));
  const reason=!state.connected?"Telegram не подключён.":
    !state.enabled?"Автоответы на паузе.":
    c.mode==="off"?"Автоответы в этом чате отключены.":"";
  const reply=active
    ?(c.mode==="template"?"На следующее сообщение бот ответит по шаблону без подтверждения.":
      "Qwen ответит на следующее сообщение без подтверждения.")
    :reason||"Автоответы в этом чате недоступны.";
  $("auto-reply-dot").classList.toggle("good",active);
  if($("auto-reply-info").textContent!==reply)$("auto-reply-info").textContent=reply;
  const blocked=c.command_block??(reason||
    (!state.settings.owner_commands?"Команды владельца выключены в настройках.":
      c.mode!=="ai"?"Для команд выбери режим Qwen.":
      !c.can_send?"Новое сообщение собеседника снова откроет окно для команд на 24 часа.":""));
  const info=blocked||"Скопируй команду с номером чата, допиши вопрос для /ai или задание для /ask и отправь боту. Собеседник увидит только результат.";
  if($("command-info").textContent!==info)$("command-info").textContent=info;
  $("copy-ask").disabled=$("copy-ai").disabled=!!blocked;
}
function ruleControls() {
  const inherited=$("mode").value==="inherit";
  const ai=inherited?state.settings.default==="ai":$("mode").value==="ai";
  const remember=ai&&Number($("memory").value)>0;
  $("mode").querySelector('[value="inherit"]').textContent=modes[state.settings.default]+" · автоматически";
  $("memory-controls").hidden=!ai;
  const notes=remember&&$("long_term").checked;
  const auto=notes&&$("auto_consent").checked, confirmed=$("consent").checked;
  const c=selectedChat(selected);
  $("consent-row").hidden=!remember||(!notes&&inherited);
  $("consent-label").textContent=confirmed?"Согласие подтверждено":"Подтвердить вручную";
  $("notes-options").hidden=!notes;
  const active=confirmed&&c?.rule.long_term&&+$("memory").value<=c.rule.memory;
  $("notes-status").classList.toggle("good",!!active);
  $("notes-status").textContent=active?"Заметки включены для этого чата.":confirmed?
    "Заметки включатся после сохранения.":auto?
    "Заметки ждут согласия. Автоответы от него не зависят.":
    "Чтобы включить заметки, подтверди полученное согласие вручную.";
  $("request-tools").hidden=!auto||confirmed||!c?.consent_request||+$("memory").value!==c.memory_limit;
  $("automatic-memory").hidden=!remember||!inherited;
  $("consent-help").hidden=remember;
  $("history-help").hidden=$("long-term-row").hidden=!remember;
  $("fact-consent").hidden=!notes;
  chatAvailability(c);
}
bind("copy-request",async()=>{
  const chat=selectedChat(selected);
  if(!chat?.consent_request||+$("memory").value!==chat.memory_limit)return;
  await navigator.clipboard.writeText(chat.consent_request);
  toast("Вопрос скопирован. Отправь его сам в этот чат.");
});
const quantity=new Intl.PluralRules("ru");
function counted(n,one,few,many){
  return n+" "+({one,few}[quantity.select(n)]||many);
}
function memorySummary(c){
  $("memory-count").textContent=counted(c.count,"реплика","реплики","реплик")+" · "+
    counted(c.fact_count,"заметка","заметки","заметок");
  $("open-facts").hidden=!c.rule.long_term;
  $("clear").hidden=!c.count&&!c.fact_count;
}
// A delayed response belongs only to the dialog that requested it.
let factSession;
function closeFacts(){
  factSession=null;
  $("facts").close();
  $("fact-list").replaceChildren();
  $("facts-peer").textContent=$("facts-status").textContent="";
}
$("close-facts").onclick=closeFacts;
$("facts").oncancel=closeFacts;
window.addEventListener("pagehide",closeFacts);
function factStatus(message){
  $("facts-status").hidden=!message;
  $("facts-status").textContent=message;
}
async function loadFacts(session){
  factStatus("Загружаю заметки…");
  try{
    const {facts}=await api(session.path);
    if(factSession!==session)return;
    $("fact-list").replaceChildren();
    factStatus(facts.length?"":"Здесь появятся заметки из новых сообщений.");
    for(const fact of facts){
      const item=document.createElement("li"), row=document.createElement("div");
      const meta=document.createElement("div"), kind=document.createElement("b"), date=document.createElement("small");
      const text=document.createElement("p"), forget=document.createElement("button");
      row.className="row";
      kind.textContent=fact.kind;
      date.textContent=new Date(fact.ts*1000).toLocaleDateString("ru-RU");
      text.textContent=fact.text;
      forget.className="link";
      forget.textContent="Забыть";
      forget.onclick=()=>forgetFact(session,fact.id);
      meta.append(kind,date);
      row.append(meta,forget);
      item.append(row,text);
      $("fact-list").append(item);
    }
  } catch(err) {
    if(factSession===session)factStatus(err.message);
  }
}
async function forgetFact(session,id){
  if(factSession!==session||!confirm("Забыть заметку и исходную реплику в памяти бота? В Telegram сообщение останется."))return;
  $("fact-list").inert=true;
  try{
    await api(session.path+"/"+encodeURIComponent(id)+"/delete",{});
    if(factSession===session){
      $("fact-list").replaceChildren();
      await loadFacts(session);
    }
    await refresh();
  }catch(err){
    if(factSession===session)factStatus(err.message);
  }finally{
    if(factSession===session)$("fact-list").inert=false;
  }
}
$("open-facts").onclick=()=>{
  const c=selectedChat(selected);
  if(!c?.rule.long_term)return;
  factSession={path:"chats/"+c.peer+"/facts"};
  $("fact-list").inert=false;
  $("facts-peer").textContent=c.name;
  $("facts").showModal();
  loadFacts(factSession);
};
for(const name of ["ask","ai"]){
  bind("copy-"+name,async()=>{
    const c=selectedChat(selected);
    await navigator.clipboard.writeText("/"+name+" #"+c.peer+" ");
    toast("Команда скопирована. Допиши задание в личке бота.");
  });
}
function choose(peer) {
  closeFacts();
  selected=peer;
  const c=selectedChat(peer);
  if(!c) return;
  ruleVersion=JSON.stringify(c.rule);
  $("contact").textContent=c.name;
  $("last").textContent=(c.username?"@"+c.username+" · ":"")+"ID "+c.peer+" · "+when(c.last);
  $("mode").value=c.rule.mode;
  $("personal").value=c.rule.prompt;
  $("memory").value=c.memory_limit;
  $("long_term").checked=c.memory_limit>0&&c.rule.notes_enabled;
  $("auto_consent").checked=c.rule.auto_consent;
  $("consent-row").open=false;
  restoreConfirmation(c);
  memorySummary(c);
  ruleControls();
}
function restoreConfirmation(c){
  const limit=+$("memory").value;
  $("consent").checked=!!(limit&&c.rule.consent&&limit<=c.rule.memory&&
    (!$("long_term").checked||c.rule.long_term));
}
$("mode").onchange=()=>{
  if($("mode").value!=="ai"){
    const c=selectedChat(selected);
    $("memory").value=$("mode").value==="inherit"&&c?.rule.mode==="inherit"?c.memory_limit:0;
    $("long_term").checked=!!(+$("memory").value&&c?.rule.notes_enabled);
    restoreConfirmation(c);
  }
  ruleControls();
};
$("consent").onchange=()=>{
  if(!$("consent").checked){
    if($("mode").value==="inherit")$("mode").value="ai";
    $("memory").value="0";
    $("long_term").checked=false;
  }
  ruleControls();
};
$("memory").onchange=()=>{
  if($("mode").value==="inherit")$("mode").value="ai";
  const c=selectedChat(selected);
  if(!+$("memory").value)$("long_term").checked=false;
  else if(!c.memory_limit)$("long_term").checked=c.rule.notes_enabled;
  restoreConfirmation(c);
  ruleControls();
};
$("auto_consent").onchange=ruleControls;
$("long_term").onchange=()=>{
  restoreConfirmation(selectedChat(selected));
  ruleControls();
};
function chats() {
  const changed=JSON.stringify(state.chats);
  if(lastList===changed)return;
  lastList=changed;
  $("chat-count").hidden=!state.chats.length;
  $("chat-count").textContent=state.chats.length;
  $("no-chats").hidden=!!state.chats.length;
  $("chat-grid").hidden=!state.chats.length;
  const c=selectedChat(selected);
  if(!c) choose(state.chats[0]?.peer);
  else if(ruleVersion!==JSON.stringify(c.rule))choose(selected);
  else {
    memorySummary(c);
    $("last").textContent=(c.username?"@"+c.username+" · ":"")+"ID "+c.peer+" · "+when(c.last);
  }
  paintList();
  const old=$("recipient").value;
  $("recipient").replaceChildren(new Option("Другой пользователь", ""));
  for(const item of state.chats) $("recipient").add(new Option(item.name+" · "+item.peer, item.peer));
  if(selectedChat(old))$("recipient").value=old;
  recipientInfo();
}
function recipientInfo(){
  const c=selectedChat($("recipient").value);
  $("username").hidden=!!c;
  $("send").hidden=!c?.can_send;
  $("window").textContent=c?.can_send?"От имени вашего профиля. Отправка доступна до "+when(c.last+86400)+".":"Для начала разговора скопируйте текст и откройте чат. Отправка через бота доступна 24 часа после входящего сообщения.";
}
$("recipient").onchange=recipientInfo;
let requestingCheck=false;
function paintHealth(s){
  const h=s.health;
  $("health").hidden=!h;
  if(!h)return;
  function signal(id,text,tone=""){
    const el=$(id);
    if(el.textContent!==text)el.textContent=text;
    el.className=tone;
  }
  if(!s.bot)signal("health-telegram","Не подключён");
  else if(!h.polling)signal("health-telegram","Опрос задерживается","waiting");
  else if(!s.online)signal("health-telegram","Подключение…");
  else if(!s.connected)signal("health-telegram","Ожидает привязки");
  else signal("health-telegram","На связи","good");
  signal("health-replies",!s.connected?"Нет подключения":s.enabled?"Включены":"На паузе",
    s.connected&&s.enabled?"good":"");
  const checking=requestingCheck||h.model_checking;
  signal("health-model",checking?"Идёт проверка…":s.status,checking?"":s.ready?"good":"waiting");
  $("model-checked").textContent=h.model_checked?when(h.model_checked):"Пока нет";
  $("next-check").textContent=h.next_check?when(h.next_check):"Не назначена";
  $("check-now").disabled=checking;
  $("check-now").querySelector("span").textContent=checking?"Проверяем…":"Проверить сейчас";
}
$("check-now").onclick=async()=>{
  if(requestingCheck||state.health.model_checking)return;
  requestingCheck=true;
  paintHealth(state);
  try{
    const result=await api("check",{});
    toast(result.started?"Проверка модели запущена":"Проверка модели уже идёт");
    await refresh();
  }catch(err){toast(err.message,true);}
  finally{requestingCheck=false;paintHealth(state);}
};
async function refresh(initial=false) {
  const seq=++refreshSequence;
  const s=await api("state");
  if (seq!==refreshSequence)return;
  const editingSearch=state&&$("web_search").checked!==state.settings.web_search;
  state=s;
  $("shell").hidden=false; $("gate").hidden=true;
  if(initial){paintSettings();paintAPI();go(location.search==="?setup" && !s.connected ? "account" : page); history.replaceState(null,"","/");}
  else {
    if(!editingSearch)$("web_search").checked=!!s.settings.web_search;
    paintSearch();
  }
  const title=modelTitle(s.model)||s.backend;
  $("model").textContent=title;
  $("model").title=s.model;
  $("model-status").textContent=s.status;
  $("api-title").textContent=title;
  $("api-title").title=s.model;
  $("api-running").textContent="Текущая модель · "+s.backend;
  $("api-status").textContent=s.status;
  for(const id of ["api-dot","model-dot"])$(id).classList.toggle("good",s.ready);
  $("retry").hidden=s.ready||/^(Проверка|Загрузка|Прогрев)/.test(s.status);
  $("active").setAttribute("aria-checked",String(s.enabled));
  $("active-label").textContent=s.enabled?"Автоответы включены":"Автоответы на паузе";
  $("active").title=s.enabled?"После перезапуска автоответы возобновятся автоматически":"Пауза сохраняется до ручного включения";
  account(); chats(); ruleControls(); paintHealth(s);
  $("events").replaceChildren();
  for(const entry of s.log){
    const row=document.createElement("div");
    row.textContent=when(entry.ts)+" · "+entry.message+(Number.isFinite(entry.seconds)?" · "+entry.seconds.toLocaleString("ru-RU")+" с":"");
    $("events").append(row);
  }
  if(!s.log.length)$("events").textContent="Событий пока нет";
}
form("unlock",async()=>{await api("login",{value:$("key").value.trim()});$("key").value="";await refresh(true);});
bind("lock",async()=>{closeFacts();await api("lock",{});location.reload();});
bind("retry", async()=>{await api("retry",{});await refresh();});
bind("active",async()=>{
  if(!state.enabled&&!state.connected){go("account");toast("Сначала завершите подключение");return;}
  if(!state.enabled&&!confirm("Включить автоответы по сохранённым правилам? После перезапуска они включатся автоматически."))return;
  await api("active",{on:!state.enabled});await refresh();
});
form("config",async()=>{
  if(state.enabled && state.settings.default!==$("default").value && $("default").value!=="off" &&
    !confirm("Это правило сразу начнёт действовать во всех доступных чатах без индивидуальной настройки. Сохранить?"))return;
  await api("config",{
    prompt:$("prompt").value,default:$("default").value,
    new_chat_memory:+$("new_chat_memory").value,template:$("template").value,
    delay:+$("delay").value,thinking:$("thinking").checked,owner_commands:$("owner_commands").checked,
    web_search:$("search-row").hidden?undefined:$("web_search").checked
  });
  await refresh();paintSettings();
  toast("Настройки сохранены");
});
form("attach",async()=>{
  const value=$("token").value.trim();$("token").value="";
  await api("attach",{value});await refresh();toast("Бот подключён. Подтвердите владельца.");
});
bind("detach",async()=>{
  if(!confirm("Удалить локальный токен, все чаты, правила и память? Общий промпт и подключение API останутся. В Telegram также отключите автоматизацию."))return;
  await api("detach",{});location.reload();
});
form("rule",async()=>{
  const c=selectedChat(selected), mode=$("mode").value;
  const notes_enabled=$("long_term").checked, auto_consent=$("auto_consent").checked;
  const limit=+$("memory").value;
  const long_term=!!(limit&&notes_enabled&&$("consent").checked&&(mode==="ai"||mode==="inherit"));
  const memory=mode==="ai"||long_term?limit:0;
  const consent=memory>0&&($("consent").checked||(c.rule.consent&&memory<=c.rule.memory));
  if(memory&&!consent){
    $("consent-row").open=true;
    $("consent").focus();
    throw new Error("Подтверди согласие собеседника или выбери «Без памяти».");
  }
  if(c.fact_count&&!long_term&&!confirm("При сохранении правила все заметки этого чата будут удалены. Продолжить?"))return;
  await api("chats/"+c.peer+"/rule",{mode,prompt:$("personal").value,memory,consent,long_term,notes_enabled,auto_consent});
  await refresh();
  if(c.peer===selected)choose(selected);
  toast("Правило сохранено");
});
bind("clear",async()=>{
  if(!confirm("Удалить историю и все заметки этого чата из памяти бота? В Telegram переписка останется."))return;
  await api("chats/"+selected+"/clear",{});await refresh();toast("Память очищена");
});
bind("write-peer",async()=>{$("recipient").value=selected;go("write");});
form("draft",async()=>{
  const text=$("task").value.trim(), peer=+$("recipient").value||null;
  const answer=await api("generate",{text,peer});
  if(peer===(+$("recipient").value||null))$("out").value=answer.text;
});
bind("copy",async()=>{if(!$("out").value.trim())return;await navigator.clipboard.writeText($("out").value);toast("Скопировано");});
bind("open-chat",async()=>{
  const c=selectedChat($("recipient").value);
  const name=(c?c.username:$("username").value.trim()).replace(/^@/,"");
  if(name&&/^[a-z0-9_]{4,32}$/i.test(name))window.open("https://t.me/"+name,"_blank","noopener,noreferrer");
  else if(c)location.href="tg://user?id="+c.peer;
  else throw new Error("Укажите @username");
});
bind("send",async()=>{
  const c=selectedChat($("recipient").value), text=$("out").value.trim();
  if(!c?.can_send||!text)throw new Error("Выберите получателя и введите текст");
  if(!confirm("Отправить от вашего имени?\n"+c.name+" · "+c.peer+"\n\n"+text))return;
  await api("chats/"+c.peer+"/send",{text,latest:c.seen});
  $("out").value="";toast("Сообщение отправлено");await refresh();
});
(async()=>{
  const key=location.hash.slice(1);
  history.replaceState(null,"",location.pathname+location.search);
  try{
    if(key)await api("login",{value:key});
    await refresh(true);
  }catch(e){$("gate").hidden=false;if(key)toast(e.message,true);}
  setInterval(()=>{if(!$("shell").hidden) refresh().catch(()=>{$("model-status").textContent="Нет связи";});},4000);
})();
