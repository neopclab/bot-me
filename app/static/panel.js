"use strict";
const $ = id => document.getElementById(id);
const all = selector => document.querySelectorAll(selector);
let state, page = "settings", selected, ruleVersion, toastTimer, lastList, generation = 0;
let turns = [], busy = false, refreshSequence = 0;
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
  for(const k of ["prompt","default","template","delay","new_chat_memory"]) $(k).value=state.settings[k];
  $("template-row").open=$("default").value==="template";
  hints();
}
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
function openPreview(){
  $("preview").scrollIntoView({block:"center"});
  $("question").focus({preventScroll:true});
}
$("mobile-preview").onclick=openPreview;
$("try-command").onclick=()=>{
  $("commands").close();
  $("question").value="/ask Уточни время встречи";
  openPreview();
};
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
function ruleControls() {
  const inherited=$("mode").value==="inherit";
  const ai=inherited?state.settings.default==="ai":$("mode").value==="ai";
  $("mode").querySelector('[value="inherit"]').textContent=modes[state.settings.default]+" · автоматически";
  $("memory-controls").hidden=!ai;
  $("consent-row").hidden=!ai||inherited||!Number($("memory").value);
  $("automatic-memory").hidden=!ai||!inherited||!Number($("memory").value);
  $("consent-help").hidden=!ai||!!Number($("memory").value);
  const c=selectedChat(selected);
  const allowed=state.settings.owner_commands&&state.enabled&&c?.can_send&&c.mode==="ai";
  $("command-info").textContent=allowed
    ?"Скопируй команду с номером этого чата, допиши задание и отправь боту. Собеседник увидит только результат."
    :"Нужны включённые команды и автоответы, режим Qwen и входящее за последние 24 часа.";
  $("copy-ask").disabled=$("copy-ai").disabled=!allowed;
}
for(const name of ["ask","ai"]){
  bind("copy-"+name,async()=>{
    const c=selectedChat(selected);
    await navigator.clipboard.writeText("/"+name+" #"+c.peer+" ");
    toast("Команда скопирована. Допиши задание в личке бота.");
  });
}
function choose(peer) {
  selected=peer;
  const c=selectedChat(peer);
  if(!c) return;
  ruleVersion=JSON.stringify(c.rule);
  $("contact").textContent=c.name;
  $("last").textContent=(c.username?"@"+c.username+" · ":"")+"ID "+c.peer+" · "+when(c.last);
  $("mode").value=c.rule.mode;
  $("personal").value=c.rule.prompt;
  $("consent").checked=c.rule.memory>0&&c.rule.consent;
  $("memory").value=c.memory_limit;
  $("clear").textContent="Очистить память ("+c.count+")";
  ruleControls();
}
$("mode").onchange=()=>{
  if($("mode").value!=="ai"){
    const c=selectedChat(selected);
    $("memory").value=$("mode").value==="inherit"&&c?.rule.mode==="inherit"?c.memory_limit:0;
    $("consent").checked=false;
  }
  ruleControls();
};
$("consent").onchange=()=>{if(!$("consent").checked)$("memory").value="0";ruleControls();};
$("memory").onchange=()=>{
  if($("mode").value==="inherit")$("mode").value="ai";
  if(!+$("memory").value||+$("memory").value>selectedChat(selected).rule.memory)$("consent").checked=false;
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
    $("clear").textContent="Очистить память ("+c.count+")";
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
async function refresh(initial=false) {
  const seq=++refreshSequence;
  const s=await api("state");
  if (seq!==refreshSequence)return;
  state=s;
  $("shell").hidden=false; $("gate").hidden=true;
  if(initial){paintSettings();go(location.search==="?setup" && !s.connected ? "account" : page); history.replaceState(null,"","/");}
  $("model").textContent=s.model.replace("qwen","Qwen ").replace(":"," · ").replace("b","B");
  $("model-status").textContent=s.status;
  $("test-status").textContent=s.status==="Готова"?"Локально · "+$("model").textContent:s.status;
  for(const id of ["test-dot","model-dot"])$(id).classList.toggle("good",s.ready);
  $("retry").hidden=s.status!=="Проверьте Ollama";
  $("active").setAttribute("aria-checked",String(s.enabled));
  $("active-label").textContent=s.enabled?"Включены":"На паузе";
  $("active").title=s.enabled?"После перезапуска автоответы возобновятся автоматически":"Пауза сохраняется до ручного включения";
  account(); chats(); ruleControls();
  $("events").replaceChildren();
  for(const entry of s.log){
    const row=document.createElement("div");
    row.textContent=when(entry.ts)+" · "+entry.message+(Number.isFinite(entry.seconds)?" · "+entry.seconds.toLocaleString("ru-RU")+" с":"");
    $("events").append(row);
  }
  if(!s.log.length)$("events").textContent="Событий пока нет";
}
form("unlock",async()=>{await api("login",{value:$("key").value.trim()});$("key").value="";await refresh(true);});
bind("lock",async()=>{await api("lock",{});location.reload();});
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
    delay:+$("delay").value,thinking:$("thinking").checked,owner_commands:$("owner_commands").checked
  });
  await refresh();paintSettings();
  toast("Настройки сохранены");
});
form("attach",async()=>{
  const value=$("token").value.trim();$("token").value="";
  await api("attach",{value});await refresh();toast("Бот подключён. Подтвердите владельца.");
});
bind("detach",async()=>{
  if(!confirm("Удалить локальный токен, все чаты, правила и память? Общий промпт останется. В Telegram также отключите автоматизацию."))return;
  await api("detach",{});location.reload();
});
form("rule",async()=>{
  const ai=$("mode").value==="ai";
  if(ai&&+$("memory").value&&!$("consent").checked)throw new Error("Подтвердите согласие на выбранный объём памяти или выберите «Без памяти».");
  await api("chats/"+selected+"/rule",{mode:$("mode").value,prompt:$("personal").value,memory:ai?+$("memory").value:0,consent:ai&&+$("memory").value>0&&$("consent").checked});
  await refresh();choose(selected);toast("Правило сохранено");
});
bind("clear",async()=>{
  if(!confirm("Удалить локальную память этого чата?"))return;
  await api("chats/"+selected+"/clear",{});await refresh();toast("Память очищена");
});
bind("write-peer",async()=>{$("recipient").value=selected;go("write");});
function bubble(role, text) {
  const line=document.createElement("div");
  line.className="bubble "+role; line.textContent=text;
  line.dataset.time=new Date().toLocaleTimeString("ru-RU",{hour:"2-digit",minute:"2-digit"});
  $("transcript").append(line);$("transcript").scrollTop=$("transcript").scrollHeight;
  return line;
}
bind("reset",async()=>{
  generation++;turns=[];$("question").value="";
  all(".bubble").forEach(n=>n.remove());$("empty").hidden=false;
});
all(".sample").forEach(b=>b.onclick=()=>{$("question").value=b.textContent;$("simulate").requestSubmit();});
$("question").onkeydown=e=>{if(e.key==="Enter"&&!e.shiftKey){e.preventDefault();$("simulate").requestSubmit();}};
form("simulate",async()=>{
  const text=$("question").value.trim(), current=generation;
  if(busy||!text)return;
  if(!state.ready)throw new Error("Дождитесь загрузки модели");
  busy=true;$("question").value="";$("empty").hidden=true;
  bubble("user",text);const loading=bubble("assistant","Qwen отвечает…");
  try{
    const answer=await api("generate",{text,prompt:$("prompt").value,history:turns.slice(-12),thinking:$("thinking").checked});
    if(current!==generation)return;
    loading.remove();bubble("assistant",answer.text);
    if(!/^\/(ask|ai)\s/i.test(text)) turns.push({role:"user",content:text});
    turns.push({role:"assistant",content:answer.text.slice(0,1800)});
    turns=turns.slice(-12);
  }catch(err){loading.textContent=err.message;}
  finally{busy=false;}
});
form("draft",async()=>{
  const text=$("task").value.trim(), peer=+$("recipient").value||null;
  const answer=await api("generate",{text,prompt:state.settings.prompt,draft:true,peer});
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
