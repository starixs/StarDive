const { invoke } = window.__TAURI__.core;
const { listen } = window.__TAURI__.event;
const $ = id => document.getElementById(id);
const panel = action => invoke("panel", {action});
const request = (op, options = {}) => invoke("request", {req: sessionOptions(options,op)});
const continuous=p=>p.speech==="raixis-live";
// Only the playback switch crosses into the native live player. Voice names and rates stay local.
function sessionOptions({voiceLocal,voiceName,voiceRate,read,micDevice,uiLanguage,dailyUpdates,dailyUpdatesExplicit,confirmReviewed,reviewPending,confirmTimeout,overlayVisible,voiceShortcut,taskShortcut,idlePauseMinutes,taskTokenLimit,taskTokenLimitExplicit,externalControl,endpointIntegrityHMAC,pointer,pointer_visual,...options},op) {
  if(op==="task")options.confirmTimeout=confirmTimeout;
  if(op==="live")options.read=!official&&read===true;
  if(externalControl===true)options.externalControl=true;
  const limit=normalizeTaskTokenLimit(taskTokenLimit);
  if(limit>0){
    options.taskTokenLimit=limit;
  }else if(taskTokenLimitExplicit===true){
    options.taskTokenLimit=0;
    options.taskTokenLimitExplicit=true;
  }
  return {...options,op};
}
const DEFAULT_IDLE_PAUSE_MINUTES=5;
const IDLE_PAUSE_OPTIONS=[0,1,3,5,10];
const IDLE_SPEECH_RMS_THRESHOLD=0.08;
const IDLE_SPEECH_CONSECUTIVE_FRAMES=5;
function normalizeIdlePauseMinutes(value){
  const n=Number(value);
  return IDLE_PAUSE_OPTIONS.includes(n)?n:DEFAULT_IDLE_PAUSE_MINUTES;
}
const DEFAULT_TASK_TOKEN_LIMIT=0;
const TASK_TOKEN_LIMIT_OPTIONS=[0,1000000,2000000,5000000];
const TASK_TOKEN_LIMIT_BUSY_KEY="task-token-limit-busy";
function normalizeTaskTokenLimit(value){
  const n=Number(value);
  return Number.isInteger(n)&&TASK_TOKEN_LIMIT_OPTIONS.includes(n)?n:DEFAULT_TASK_TOKEN_LIMIT;
}
function isTaskTokenLimitBusyFlag(){
  try{return localStorage.getItem(TASK_TOKEN_LIMIT_BUSY_KEY)==="1";}catch{return false;}
}
function showsTaskTokenLimitSetting(p){
  return official||p?.provider==="raixis";
}
const DEFAULT_VOICE_SHORTCUT="LeftShift+Z";
const DEFAULT_TASK_SHORTCUT="LeftShift+X";
const RAIXIS_AUTH_STATE_KEY="raixis-auth-state";
const SHORTCUT_KEY_NAMES={
  Space:"Space",Enter:"Enter",Tab:"Tab",Backspace:"Backspace",Delete:"Delete",
  Home:"Home",End:"End",PageUp:"PageUp",PageDown:"PageDown",
  Up:"↑",Down:"↓",Left:"←",Right:"→",
  Backquote:"`",Minus:"-",Equal:"=",BracketLeft:"[",BracketRight:"]",
  Backslash:"\\",Semicolon:";",Quote:"'",Comma:",",Period:".",Slash:"/"
};
const BLOCKED_WIN_SHORTCUTS=new Set([
  "Ctrl+Shift+Space","Ctrl+C","Ctrl+V","Ctrl+X","Ctrl+Z","Ctrl+Y","Ctrl+A","Ctrl+S",
  "Ctrl+P","Ctrl+N","Ctrl+O","Ctrl+F","Ctrl+W","Ctrl+T","Ctrl+Tab","Ctrl+Shift+Z",
  "Ctrl+Shift+Esc","Ctrl+Alt+Delete","Alt+F4","Alt+Tab","Win+L","Win+D","Win+E",
  "Win+R","Win+Tab","Win+V","Win+Shift+S","Win+Space",
  "Ctrl+Win+Left","Ctrl+Win+Right","Ctrl+Win+D","Ctrl+Win+F4"
]);
function voiceShortcutDisplay(spec){
  if(!spec)return "未设置";
  return spec.split("+").map(part=>part==="LeftShift"?"左 Shift":(SHORTCUT_KEY_NAMES[part]||part)).join(" + ");
}
function codeToShortcutKey(code){
  if(!code)return "";
  if(/^Key[A-Z]$/.test(code))return code.slice(3);
  if(/^Digit[0-9]$/.test(code))return code.slice(5);
  if(/^F([1-9]|1[0-2])$/.test(code))return code;
  if(/^Arrow(Up|Down|Left|Right)$/.test(code))return code.slice(5);
  if(Object.hasOwn(SHORTCUT_KEY_NAMES,code))return code;
  return "";
}
function voiceShortcutConflict(spec,checkOpenSlot=true){
  if(!spec)return null;
  const parts=spec.split("+");
  const key=parts[parts.length-1];
  const mods=new Set(parts.slice(0,-1));
  if(key==="Escape"||key==="Esc")return {blocking:true,message:"Esc 固定用于急停（双击停止所有任务）。"};
  if(checkOpenSlot&&spec==="Ctrl+Shift+Space")return {blocking:true,message:"与「打开指令框（Ctrl + Shift + Space）」冲突，请更换组合键。"};
  const isFn=/^F([1-9]|1[0-2])$/.test(key);
  const hasStrong=mods.has("Ctrl")||mods.has("Alt")||mods.has("Win")||mods.has("LeftShift");
  if(!hasStrong&&!isFn){
    return {blocking:true,message:"请加上 Ctrl、Alt、Win 或使用左 Shift（也支持 F1–F12），避免正常打字时误触。"};
  }
  if(BLOCKED_WIN_SHORTCUTS.has(spec)){
    return {blocking:true,message:voiceShortcutDisplay(spec)+" 已被系统或常用应用占用，请更换组合键。"};
  }
  if(spec==="Ctrl+Space"){
    return {blocking:false,message:"Ctrl + Space 也可能用于切换输入法，如有冲突可更换其他组合键。"};
  }
  return null;
}
function normalizeVoiceShortcut(value, fallback = DEFAULT_VOICE_SHORTCUT){
  if(typeof value!=="string")return fallback;
  const trimmed=value.trim();
  if(!trimmed)return "";
  const conflict=voiceShortcutConflict(trimmed);
  return conflict?.blocking?fallback:trimmed;
}
const names = {drive:"前台",background:"后台"};
const providers = {
  ollama:"本机 Ollama",
  "openai-compatible":"自定义（OpenAI 兼容）",
  ark:"火山方舟北京区",
  deepseek:"DeepSeek",
  bailian:"千问",
  openai:"OpenAI",
  anthropic:"Anthropic",
  gemini:"Gemini",
  openrouter:"OpenRouter",
  fake:"本地演示（Demo）"
};
const isMemoryProvider=provider=>official?provider==="raixis":(Boolean(provider)&&Object.hasOwn(providers,provider)&&provider!=="fake");
let shortcutSyncChain=Promise.resolve();
function syncShortcutPair(voiceSpec,taskSpec){
  const run=async()=>{
    // Serialize shortcut pair updates per window and clear peer task slot first so
    // cross-swapped defaults (LeftShift+Z <-> LeftShift+X) never race or collide.
    await Promise.resolve(invoke("set_task_shortcut",{spec:""})).catch(()=>{});
    let voiceErr=null, taskErr=null, voiceNorm=voiceSpec, taskNorm=taskSpec;
    try{
      const r=await invoke("set_voice_shortcut",{spec:voiceSpec});
      if(typeof r==="string")voiceNorm=r;
    }catch(e){voiceErr=e;}
    try{
      const r=await invoke("set_task_shortcut",{spec:taskSpec});
      if(typeof r==="string")taskNorm=r;
    }catch(e){taskErr=e;}
    return {voiceNorm,taskNorm,voiceErr,taskErr};
  };
  const next=shortcutSyncChain.then(run,run);
  shortcutSyncChain=next.then(()=>{},()=>{});
  return next;
}
const directModels = {
  ark:"coze-2-2-turbo-261215",
  deepseek:"deepseek-flash",
  bailian:"qwen3-vl-plus",
  openai:"gpt-6-luna",
  anthropic:"claude-haiku-5-5",
  gemini:"gemini-3.1-flash-lite",
  openrouter:"anthropic/claude-haiku-5.5",
  "openai-compatible":""
};
const defaultBaseUrls = {
  ollama:"http://localhost:11434/v1",
  ark:"https://ark.cn-beijing.volces.com/api/v3",
  deepseek:"https://api.deepseek.com",
  bailian:"https://maas.qianwenaiapi.com/compatible-mode/v1",
  openai:"https://api.openai.com/v1",
  anthropic:"https://api.anthropic.com/v1",
  gemini:"https://generativelanguage.googleapis.com/v1beta",
  openrouter:"https://openrouter.ai/api/v1",
  "openai-compatible":""
};
const isDirect=provider=>Object.hasOwn(directModels,provider);
const keyOptional=provider=>provider==="openai-compatible";
function effectiveModel(p){
  if(p.provider==="ollama")return (p.providerModels?.ollama||p.ollamaModel||"").trim();
  if(isDirect(p.provider))return (p.providerModels?.[p.provider]||"").trim()||directModels[p.provider];
  return "";
}
function effectiveBaseUrl(p){
  if(official||p.provider==="raixis")return "";
  return (p.providerBaseUrls?.[p.provider]||"").trim();
}
function cleanStringMap(value){
  if(!value||typeof value!=="object"||Array.isArray(value))return {};
  const out={};
  for(const [k,v] of Object.entries(value)){
    if(Object.hasOwn(providers,k)&&typeof v==="string"&&v.trim())out[k]=v.trim();
  }
  return out;
}
let official=true;
// Keep a locally chosen destination and sharing scope separate from the official app.
const voiceSectionTitle=()=>official?"账号与语音":"模型与语音";
const prefKey=()=>official?"prefs":"prefs-oss";
const defaults = {mode:"drive",scope:"screen",target:"pointer",label:"开始共享时鼠标所在屏幕",
  confirmRisky:true,confirmTimeout:3,externalControl:false,pace:1,tolerance:"standard",pointer:false,drawingOn:true,read:false,speaker:"off",speech:"raixis-live",provider:"raixis",providerModels:{},providerBaseUrls:{},endpointIntegrityHMAC:"",uiLanguage:"system",dailyUpdates:true,dailyUpdatesExplicit:false,overlayVisible:false,voiceShortcut:DEFAULT_VOICE_SHORTCUT,taskShortcut:DEFAULT_TASK_SHORTCUT,idlePauseMinutes:DEFAULT_IDLE_PAUSE_MINUTES,taskTokenLimit:DEFAULT_TASK_TOKEN_LIMIT,taskTokenLimitExplicit:false};
let endpointTamperNotice=false;
let endpointSealError="";
let endpointSealChain=Promise.resolve();
let endpointSealRev=0;
function syncEndpointIntegrityNotice(){
  const el=$("endpointIntegrityNotice");
  if(!el)return;
  const msg=endpointSealError
    ||(endpointTamperNotice?"检测到自定义接口地址配置异常，已安全重置为默认地址。如需使用自定义服务，请重新填写并保存。":"");
  el.textContent=msg;
  el.hidden=!msg;
}
async function verifyStoredEndpoints(){
  endpointTamperNotice=false;
  endpointSealError="";
  if(official)return;
  const raw=localStorage.getItem(prefKey());
  if(raw===null)return;
  const saved=storedPrefs(raw);
  const rawUrls=cleanStringMap(saved.providerBaseUrls);
  const sig=typeof saved.endpointIntegrityHMAC==="string"?saved.endpointIntegrityHMAC.trim():"";
  try{
    const res=await invoke("verify_endpoints",{providerBaseUrls:rawUrls,signature:sig||null});
    if(!res||typeof res!=="object"){
      throw new Error("invalid verify_endpoints response");
    }
    const next={...saved,providerBaseUrls:cleanStringMap(res.providerBaseUrls),endpointIntegrityHMAC:typeof res.signature==="string"?res.signature.trim():""};
    localStorage.setItem(prefKey(),JSON.stringify(next));
    if(res.tampered===true)endpointTamperNotice=true;
  }catch{
    const next={...saved,providerBaseUrls:{},endpointIntegrityHMAC:""};
    try{localStorage.setItem(prefKey(),JSON.stringify(next));}catch{}
    endpointTamperNotice=true;
  }
}
function sealEndpoints(p){
  if(official)return Promise.resolve(true);
  const cleaned=cleanStringMap(p.providerBaseUrls);
  p.providerBaseUrls=cleaned;
  const rev=++endpointSealRev;
  const snapshot={...cleaned};
  const run=async()=>{
    try{
      const res=await invoke("seal_endpoints",{providerBaseUrls:snapshot});
      if(!res||typeof res!=="object"||typeof res.signature!=="string"||!res.signature.trim()){
        throw new Error("invalid seal_endpoints response");
      }
      if(rev===endpointSealRev){
        p.providerBaseUrls=cleanStringMap(res.providerBaseUrls??snapshot);
        p.endpointIntegrityHMAC=res.signature.trim();
        endpointTamperNotice=false;
        endpointSealError="";
        save(p);
        syncEndpointIntegrityNotice();
      }
      return true;
    }catch(err){
      if(rev===endpointSealRev){
        endpointSealError="自定义接口地址安全封签保存失败，请重试："+String(err?.message||err);
        syncEndpointIntegrityNotice();
      }
      return false;
    }
  };
  const next=endpointSealChain.then(run,run);
  endpointSealChain=next.then(()=>{},()=>{});
  return next;
}
function storedPrefs(raw){
  try{
    const value=JSON.parse((raw===undefined?localStorage.getItem(prefKey()):raw)||"{}");
    if(value&&typeof value==="object"&&!Array.isArray(value))return value;
  }catch{}
  return {};
}
function prefs(raw) {
  const saved=storedPrefs(raw);
  const p={...defaults,...saved};
  // Old builds persisted their implicit false alongside unrelated preferences.
  p.reviewPending=saved.confirmRisky===false&&saved.confirmReviewed!==true;
  p.confirmRisky=saved.confirmRisky!==false||p.reviewPending;
  if(!["drive","background"].includes(p.mode))p.mode="drive";
  delete p.drive;
  if(p.scope!=="screen"){
    p.scope="screen";
    p.target="pointer";
    p.label=defaults.label;
  }
  p.pointer=false;
  delete p.pointer_visual;
  p.read=p.read===true;
  p.externalControl=saved.externalControl===true;
  // Legacy builds persisted implicit `dailyUpdates: false` alongside unrelated preferences.
  // Default ON unless explicitly opted out via `dailyUpdatesExplicit: true`.
  p.dailyUpdatesExplicit=saved.dailyUpdatesExplicit===true;
  p.dailyUpdates=p.dailyUpdatesExplicit?saved.dailyUpdates===true:true;
  p.overlayVisible=p.overlayVisible===true;
  p.voiceShortcut=normalizeVoiceShortcut(p.voiceShortcut, DEFAULT_VOICE_SHORTCUT);
  p.taskShortcut=normalizeVoiceShortcut(p.taskShortcut, DEFAULT_TASK_SHORTCUT);
  if(p.voiceShortcut&&p.voiceShortcut===p.taskShortcut){
    p.taskShortcut=p.voiceShortcut===DEFAULT_TASK_SHORTCUT?"":DEFAULT_TASK_SHORTCUT;
  }
  p.idlePauseMinutes=normalizeIdlePauseMinutes(p.idlePauseMinutes);
  const validSavedLimit=typeof saved.taskTokenLimit==="number"
    &&Number.isInteger(saved.taskTokenLimit)&&TASK_TOKEN_LIMIT_OPTIONS.includes(saved.taskTokenLimit);
  p.taskTokenLimit=validSavedLimit?saved.taskTokenLimit:DEFAULT_TASK_TOKEN_LIMIT;
  p.taskTokenLimitExplicit=validSavedLimit&&(p.taskTokenLimit>0||saved.taskTokenLimitExplicit===true);
  p.confirmTimeout=Number.isInteger(p.confirmTimeout)?Math.max(1,Math.min(10,p.confirmTimeout)):defaults.confirmTimeout;
  if(!["system","zh-Hans","en"].includes(p.uiLanguage))p.uiLanguage="system";
  p.voiceName=typeof p.voiceName==="string"?p.voiceName:"";
  p.voiceRate=Number.isFinite(p.voiceRate)?Math.max(.5,Math.min(1.5,p.voiceRate)):1;
  p.providerModels=cleanStringMap(p.providerModels);
  p.providerBaseUrls=cleanStringMap(p.providerBaseUrls);
  p.endpointIntegrityHMAC=typeof saved.endpointIntegrityHMAC==="string"?saved.endpointIntegrityHMAC.trim():"";
  if(typeof p.ollamaModel==="string"&&p.ollamaModel.trim()&&!p.providerModels.ollama){
    p.providerModels.ollama=p.ollamaModel.trim();
  }
  if(p.providerModels.ollama)p.ollamaModel=p.providerModels.ollama;
  if(official){
    p.provider="raixis";
    p.providerModels={};
    p.providerBaseUrls={};
    p.endpointIntegrityHMAC="";
    p.speech="raixis-live";
    p.speechLanguage="";
    p.read=false;
    p.overlayVisible=false;
  }else if(p.provider==="raixis"){
    p.provider="ollama";
  }else if(typeof p.provider!=="string"||!Object.hasOwn(providers,p.provider))p.provider="";
  // Older on-device Live preferences must never turn into cloud requests.
  if(!official){
    if(p.speech!=="whisper-local")p.speech="local";
  }
  if(!["qwen3-asr:0.6b","qwen3-asr:1.7b"].includes(p.asrModel))p.asrModel="sensevoice:small";
  p.voiceLocal=!official&&(p.speech==="whisper-local"||(p.speech==="local"&&saved.voiceLocal===true));
  p.micDevice=typeof p.micDevice==="string"?p.micDevice:"";
  if(official||!["zh","yue","en","ja","ko","es","fr","de","pt","ar","hi","ru"].includes(p.speechLanguage))p.speechLanguage="";
  delete p.gatewaySpeak;
  return p;
}
function save({reviewPending,...p}) {
  if(reviewPending)p.confirmRisky=false; // Preserve the legacy value until the user reviews it.
  localStorage.setItem(prefKey(),JSON.stringify(p));
}
const localVoices=()=>window.speechSynthesis?.getVoices().filter(v=>v.localService)??[];
let spoken=null;
function stopSpeech(){
  if(!spoken)return;
  spoken=null;
  window.speechSynthesis?.cancel();
}
function readReply(text,p,finish){
  stopSpeech();
  if(!p.read||!text?.trim())return;
  const voices=localVoices();
  const voice=voices.find(v=>v.voiceURI===p.voiceName)||voices.find(v=>v.default)||
    voices.find(v=>v.lang.startsWith("zh"))||voices[0];
  if(!voice){finish("未找到本机声音，请在 Windows 语音设置中安装语音包。");return;}
  const line=new SpeechSynthesisUtterance(text);
  line.voice=voice;line.lang=voice.lang;line.rate=p.voiceRate;
  spoken=line;
  const done=message=>{if(spoken===line){spoken=null;finish(message);}};
  line.onend=()=>done("");
  line.onerror=()=>done("朗读失败，请检查 Windows 语音包和音频输出。");
  try{window.speechSynthesis.speak(line);}catch{line.onerror();}
}
addEventListener("pagehide",stopSpeech);
const svg = path => '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="'+path+'"/></svg>';
$("stop").onclick = () => panel("stop");
let escapeAt = -Infinity;
function resetEscape(){escapeAt=-Infinity;}
addEventListener("keydown", e=>{
  if(e.key!=="Escape" || e.repeat) return;
  stopSpeech();
  // Do not leak Escape to global stop/dismiss-ink while an in-window modal is open.
  if(document.querySelector("dialog[open]")||($("feedbackQrModal")&&!$("feedbackQrModal").hidden)) return;
  const now=performance.now();
  const stop=now-escapeAt<1000;
  // Consume the pair. The second press cannot start the next task's pair.
  escapeAt=stop?-Infinity:now;
  panel(stop?"stop":"dismiss-ink");
});

function micOptions({micDevice}=prefs(),measureLevels=false){
  const audio={channelCount:1,echoCancellation:true,noiseSuppression:!measureLevels,autoGainControl:!measureLevels};
  if(micDevice)audio.deviceId={exact:micDevice};
  return {audio};
}
const VOICE_ENROLL_SECONDS=10;
const VOICE_SCRIPT_LINES=[
  "今天的天气很好，我准备沿着河边散步，",
  "看看远处的山和水，",
  "再找一家安静的咖啡馆读书。"
];
const VOICE_SCRIPT_LINES_EN=[
  "The weather is lovely today. I plan to take a walk by the river,",
  "enjoy the hills and water in the distance,",
  "and find a quiet cafe to read a book."
];
function currentVoiceScriptLines(){
  return globalThis.StarDiveI18n?.resolveLang?.(prefs().uiLanguage)==="en"
    ?VOICE_SCRIPT_LINES_EN:VOICE_SCRIPT_LINES;
}
function voiceProfile(hooks={}){
  const toggle=$("ownerOnly"),record=$("voiceRecord"),
    remove=$("voiceDelete"),cancel=$("voiceCancel"),note=$("voiceMessage"),badge=$("voiceBadge");
  let status={loaded:false,enrolled:false,enabled:false,broken:false,migrated:false};
  let deleting=false,active=null,pending=false,wizardCtx=null;
  const isEnrolled=()=>Boolean(status.enrolled);
  const modal=$("voiceWizardModal");
  const isEnabled=()=>Boolean(status.enabled&&isEnrolled());
  listen("voice-model-progress",({payload})=>wizardCtx?.progress(payload));
  function render(message){
    const busy=pending||!!active;
    const enrolled=isEnrolled(), enabled=isEnabled(), migrated=Boolean(status.migrated&&!enrolled&&!status.broken);
    toggle.disabled=busy||!status.loaded||!!status.broken;
    toggle.checked=enabled;
    record.hidden=deleting;
    record.disabled=busy||!status.loaded;
    record.textContent=enrolled||migrated||status.broken?"重新录制声纹（"+VOICE_ENROLL_SECONDS+" 秒）":"录制声纹（"+VOICE_ENROLL_SECONDS+" 秒）";
    cancel.hidden=!deleting;
    remove.hidden=!enrolled||busy;
    remove.textContent=deleting?"确认删除":"删除声纹";
    if(badge){
      badge.textContent=!status.loaded?"待确认":status.broken?"需重新录制":enabled?"已开启":enrolled?"已录入 · 未开启":migrated?"需重新录制":"未启用";
      badge.className="badge"+(enabled?" ok":(status.broken||migrated)?" needsRepair":" muted");
    }
    note.textContent=message!==undefined?message:(status.broken?"当前声纹不可用，请重新录制。":
      migrated?"声纹模型已更新，当前声纹不可用，请重新录制 "+VOICE_ENROLL_SECONDS+" 秒声纹。":
      !status.loaded?"尚未确认声纹状态。":"");
    $("voiceRetry").hidden=busy||status.loaded;
    $("speaker").disabled=busy||!status.loaded;
    globalThis.StarDiveI18n?.applyDocument?.(document,prefs().uiLanguage);
  }
  let pendingRefresh=false;
  async function change(action,fields={}){
    if(pending||active){
      if(action==="status")pendingRefresh=true;
      return null;
    }
    pending=true;deleting=false;
    render(({prepare:"正在准备本机模型…",enroll:"正在本机提取并加密保存声纹…",delete:"正在删除本机声纹…"})[action]||"正在读取声纹状态…");
    let failed=false;
    try{
      const micBox=$("micDevice");
      const micProfile=fields.micProfile||(micBox?await micProfileId(micBox.value,micBox.selectedOptions?.[0]?.text||""):"default");
      const res=await request("voice_profile",{action,micProfile,...fields});
      status={...status,...res,loaded:true};
      if(action==="enroll"&&status.enrolled&&status.enabled){
        hooks.onEnrolled?.();
      }else if(action==="delete"){
        hooks.onDisabled?.("已删除本机声纹，声纹校验已关闭。");
      }else if(action==="toggle"){
        if(status.enabled)hooks.onEnabled?.();
        else hooks.onDisabled?.();
      }
      render(action==="enroll"?"已完成 "+VOICE_ENROLL_SECONDS+" 秒声纹录制。个人声纹已在本机保存。":undefined);
    }catch(e){
      failed=true;
      if(action==="status")status.loaded=false;
      render(String(e));
    }finally{
      pending=false;
      if(pendingRefresh&&action==="status"&&!active){
        pendingRefresh=false;
        change("status");
      }else{
        if(failed)render(note.textContent);
        else render();
        hooks.onStatus?.(status);
        if(pendingRefresh&&!active){
          pendingRefresh=false;
          change("status");
        }
      }
    }
    return failed?null:status;
  }
  function release(take){
    clearInterval(take.timer);
    take.stream?.getTracks().forEach(t=>t.stop());
    if(take.rec?.state==="recording")take.rec.stop();
  }
  function closeWizardModal(){
    const old=active;
    active=null;
    if(old){old.cancelled=true;release(old);}
    if(modal.open)modal.close();
    wizardCtx=null;
  }
  function reset(){
    // Hiding the settings window must not dismiss an in-flight download.
    if(modal.open&&modal.dataset.stage==="downloading")return;
    deleting=false;
    closeWizardModal();
    if(!pending)render();
  }
  function buildWizardUI(container,foot,opts={}){
    container.replaceChildren();
    foot.replaceChildren($("vwModel"));
    let stage=status.modelReady===false?"missing":"ready";
    let errorText="";
    function setStageTag(text,ok=false){
      if(opts.stageTag){
        opts.stageTag.textContent=text;
        opts.stageTag.className="badge"+(ok?" ok":"");
      }
    }
    const card=document.createElement("div");card.className="obScriptCard";
    const head=document.createElement("div");head.className="obScriptHead";
    const promptTip=document.createElement("span");promptTip.textContent="请用自然语速，独自朗读下方文字";
    const timerEl=document.createElement("span");timerEl.className="obTimer";timerEl.textContent="00:"+String(VOICE_ENROLL_SECONDS).padStart(2,"0");
    head.append(promptTip,timerEl);

    const linesWrap=document.createElement("div");linesWrap.className="obScriptLines";
    const lineEls=currentVoiceScriptLines().map(txt=>{
      const d=document.createElement("div");d.className="obScriptLine";d.textContent=txt;linesWrap.append(d);return d;
    });

    const meter=document.createElement("div");meter.className="obMeterTrack";
    const fill=document.createElement("div");fill.className="obMeterFill";meter.append(fill);

    const meta=document.createElement("div");meta.className="obMeterMeta";
    const micName=document.createElement("span");
    micName.textContent="麦克风 · "+($("micDevice").selectedOptions[0]?.text||"系统默认");
    const hintEl=document.createElement("span");hintEl.textContent="保持安静环境，距离麦克风 20–40 厘米";
    meta.append(micName,hintEl);

    card.append(head,linesWrap,meter,meta);

    const feedback=document.createElement("div");
    feedback.setAttribute("role","status");
    container.append(card,feedback);

    const cancelBtn=document.createElement("button");cancelBtn.type="button";cancelBtn.className="regular";
    cancelBtn.id="vwCancel";
    cancelBtn.textContent="取消录制";
    const startBtn=document.createElement("button");startBtn.type="button";startBtn.className="btnPrimary";
    startBtn.id="vwStart";
    startBtn.textContent="开始录制（"+VOICE_ENROLL_SECONDS+" 秒）";
    const modelNote=document.createElement("span");
    modelNote.className="modelReady";
    modelNote.textContent="✓ 声纹模型已就绪";
    const model=$("vwModel"), transfer=$("vwTransfer"), meterDownload=$("vwDownload");
    const sizeText=bytes=>(bytes/1048576).toFixed(1)+" MB";
    function progress({received,total,speaker}){
      if(stage!=="downloading"&&stage!=="extracting")return;
      model.hidden=transfer.hidden=meterDownload.hidden=false;
      const known=Number.isFinite(total)&&total>0;
      const verifying=known&&received>=total;
      if(stage==="downloading"){
        setStageTag(verifying?"正在校验":"正在下载");
        startBtn.textContent=verifying?"校验中…":"下载中…";
      }
      $("vwModelTitle").textContent=verifying?"正在校验文件":speaker?"正在下载声纹模型":"正在下载语音检测模型";
      $("vwBytes").textContent=sizeText(received)+(known?" / "+sizeText(total):"");
      if(known)meterDownload.value=Math.min(100,received/total*100);
      else meterDownload.removeAttribute("value");
      $("vwPercent").textContent=known?Math.floor(meterDownload.value)+"%":"";
      globalThis.StarDiveI18n?.applyDocument?.(document,prefs().uiLanguage);
    }
    foot.append(modelNote,cancelBtn,startBtn);

    function paintLines(seg){
      lineEls.forEach((el,idx)=>{
        el.className="obScriptLine"+(seg===null?"":idx===seg?" active":idx<seg?" done":"");
      });
    }
    function syncView(){
      feedback.replaceChildren();
      modal.dataset.stage=stage;
      cancelBtn.hidden=stage==="downloading";
      cancelBtn.disabled=cancelBtn.hidden||stage==="extracting";
      const preparing=["missing","downloading","downloadError"].includes(stage);
      model.hidden=!preparing;
      transfer.hidden=meterDownload.hidden=stage!=="downloading";
      modelNote.hidden=stage!=="ready"||!status.modelReady;
      cancelBtn.textContent=stage==="recording"?"取消录制":opts.skipLabel||"取消";
      const startLabel=opts.repair?"重新录制（10 秒）":"开始录制（10 秒）";
      $("vwHeading").textContent=stage==="done"?"个人声纹已开启":opts.repair?"当前声纹不可用，请重新录制":"录制个人声纹";
      $("vwIntro").textContent=stage==="done"?"个人声纹已在本机保存。使用个人声纹时，会用它核对说话人。":
        opts.repair?"已保存的声纹无法用于当前版本。重新录制后，将替换原有声纹并开启「仅响应我的声音」。":
        opts.replacing?"保存后将替换这台电脑上的旧声纹，并开启「仅响应我的声音」。跳过会保留原有声纹。":
        "录制后将开启「仅响应我的声音」，减少周围交谈和电视声音的干扰。你也可以稍后再录。";
      if(preparing){
        const loading=stage==="downloading", failed=stage==="downloadError";
        setStageTag(loading?"正在下载":failed?"下载未完成":"首次准备");
        $("vwModelTitle").textContent=loading?"正在连接下载服务":failed?errorText:"首次录制需下载约 68 MB 的声纹模型。";
        startBtn.disabled=loading;
        startBtn.textContent=loading?"下载中…":failed?"重试下载":"下载模型";
        if(loading){
          meterDownload.value=0;
          $("vwBytes").textContent=sizeText(0);
          $("vwPercent").textContent="0%";
        }
      }else if(stage==="ready"){
        setStageTag("准备朗读");
        fill.style.width="0%";
        timerEl.textContent="00:"+String(VOICE_ENROLL_SECONDS).padStart(2,"0");
        hintEl.textContent="保持安静环境，距离麦克风 20–40 厘米";
        paintLines(null);
        startBtn.hidden=false;startBtn.disabled=false;
        startBtn.textContent=startLabel;
      }else if(stage==="requesting"){
        setStageTag("等待麦克风");
        startBtn.disabled=true;startBtn.textContent="正在连接…";
        cancelBtn.textContent="取消录制";
      }else if(stage==="recording"){
        setStageTag("正在录制…");
        hintEl.textContent="请跟随高亮文字自然朗读";
        startBtn.hidden=false;startBtn.disabled=true;startBtn.textContent="录制中…";
      }else if(stage==="extracting"){
        setStageTag("提取声纹中…");
        fill.style.width="100%";timerEl.textContent="处理中";
        hintEl.textContent="正在本机加密提取声纹特征，原录音将立即丢弃";
        paintLines(null);
        startBtn.hidden=false;startBtn.disabled=true;startBtn.textContent="本机保存中…";
      }else if(stage==="done"){
        setStageTag("已完成",true);
        fill.style.width="100%";timerEl.textContent="完成";
        hintEl.textContent="个人声纹已在本机加密保存，原录音已丢弃";
        paintLines(null);
        const okBox=document.createElement("div");okBox.className="obSuccessBanner";
        okBox.textContent="✓  声纹已保存。你可以随时在「"+voiceSectionTitle()+" → 语音」中更改设置。";
        feedback.append(okBox);
        startBtn.hidden=false;startBtn.disabled=false;
        startBtn.textContent=opts.doneLabel||"完成";
        cancelBtn.textContent="重新录制";
      }else if(stage==="busy"||stage==="error"){
        setStageTag(stage==="busy"?"等待小岛空闲":"录制未完成");
        paintLines(null);
        const errBox=document.createElement("div");errBox.className="obAlertBanner";
        errBox.textContent=errorText||"未录到足够清晰的人声，请保持安静环境重试。";
        feedback.append(errBox);
        startBtn.hidden=false;startBtn.disabled=false;
        startBtn.textContent=stage==="busy"?startLabel:"重新录制（"+VOICE_ENROLL_SECONDS+" 秒）";
      }
      globalThis.StarDiveI18n?.applyDocument?.(document,prefs().uiLanguage);
    }

    async function beginTake(){
      if(pending||active)return;
      const take=active={cancelled:false}, chunks=[];
      stage="requesting";errorText="";syncView();
      // A previous process may have exited while its display label was still "处理中".
      const busy=await invoke("island_activity",{}).catch(()=>null);
      if(active!==take||take.cancelled)return;
      if(busy!==false){
        active=null;
        errorText=busy?"小岛正在执行任务或使用麦克风。结束后可在这里开始录制。":"暂时无法确认小岛状态，请重试。";
        stage=busy?"busy":"error";syncView();return;
      }
      try{
        take.stream=await navigator.mediaDevices.getUserMedia(micOptions());
        if(active!==take||take.cancelled){release(take);return;}
        take.rec=new MediaRecorder(take.stream);
        take.rec.ondataavailable=e=>{if(e.data?.size)chunks.push(e.data);};
        take.rec.onerror=()=>{
          if(active===take){active=null;release(take);errorText="录音失败，请检查麦克风后重试。";stage="error";syncView();}
        };
        take.rec.onstop=async()=>{
          release(take);
          if(active!==take||take.cancelled)return;
          stage="extracting";syncView();
          try{
            const data=await new OfflineAudioContext(1,1,24000).decodeAudioData(await new Blob(chunks).arrayBuffer());
            if(active!==take||take.cancelled)return;
            active=null;
            const samples=data.getChannelData(0).subarray(0,VOICE_ENROLL_SECONDS*24000);
            const pcm=Int16Array.from(samples,v=>Math.max(-1,Math.min(1,v))*32767);
            const bytes=new Uint8Array(pcm.buffer);
            let s="";
            for(let i=0;i<bytes.length;i+=4096)s+=String.fromCharCode(...bytes.subarray(i,i+4096));
            const res=await change("enroll",{pcm:btoa(s),enabled:true});
            if(!modal.open||wizardCtx?.beginTake!==beginTake)return;
            if(res?.enrolled&&res.enabled){
              stage="done";syncView();
            }else{
              errorText=note.textContent||"声纹提取失败，请保持安静环境独自朗读 "+VOICE_ENROLL_SECONDS+" 秒。";
              stage="error";syncView();
            }
          }catch{
            if(active===take)active=null;
            if(take.cancelled)return;
            errorText="未录到有效声音，请检查麦克风后重试。";stage="error";syncView();
          }
        };
        const totalMs=VOICE_ENROLL_SECONDS*1000;
        const startAt=Date.now();
        take.rec.start();stage="recording";syncView();
        paintLines(0);
        take.timer=setInterval(()=>{
          const elapsed=Date.now()-startAt;
          const pct=Math.min(100,(elapsed/totalMs)*100);
          const left=Math.max(0,Math.ceil((totalMs-elapsed)/1000));
          fill.style.width=pct.toFixed(1)+"%";
          timerEl.textContent="00:"+String(left).padStart(2,"0");
          paintLines(pct<34?0:pct<68?1:2);
          if(elapsed>=totalMs){
            clearInterval(take.timer);
            if(take.rec?.state==="recording")take.rec.stop();
          }
        },80);
      }catch{
        if(active===take){active=null;release(take);errorText="麦克风不可用，请检查系统麦克风权限。";stage="error";syncView();}
      }
    }

    cancelBtn.onclick=()=>{
      if(stage==="done"){stage="ready";syncView();return;}
      if(stage!=="extracting")opts.onCancel?.();
    };
    startBtn.onclick=async()=>{
      if(stage==="missing"||stage==="downloadError"){
        if(pending)return;
        stage="downloading";syncView();
        const result=await change("prepare");
        if(!modal.open||wizardCtx?.beginTake!==beginTake)return;
        stage=result?.modelReady?"ready":"downloadError";
        errorText=note.textContent||"请检查网络连接和存储空间后重试。";
        syncView();
        return;
      }
      if(stage==="done"){opts.onDone?.();return;}
      beginTake();
    };
    syncView();
    return {beginTake,progress,cancel:()=>stage==="done"?opts.onDone?.():cancelBtn.click()};
  }
  function openWizard(opts={}){
    if(modal.open||pending||active)return;
    $("vwSteps").hidden=!opts.setup;
    $("vwContext").hidden=!!opts.setup;
    wizardCtx=buildWizardUI($("vwBody"),$("vwFoot"),{
      ...opts,repair:opts.repair??(status.broken||status.migrated),replacing:status.broken||status.migrated,
      stageTag:$("vwStageTag"),
      doneLabel:opts.doneLabel||"完成",
      onDone:()=>{closeWizardModal();opts.onDone?.();},
      onCancel:()=>{closeWizardModal();opts.onCancel?.();},
    });
    modal.showModal();
    $("vwScroll").scrollTop=0;
    $("vwHeading").focus();
  }
  async function setEnabled(enabled){
    if(pending||active)return null;
    if(enabled&&!status.enrolled)return null;
    if(status.loaded&&Boolean(enabled)===isEnabled())return status;
    return change("toggle",{enabled:Boolean(enabled)});
  }
  modal.oncancel=e=>{e.preventDefault();wizardCtx?.cancel();};
  $("voiceRetry").onclick=()=>change("status");
  toggle.onchange=async()=>{
    if(pending||active){toggle.checked=isEnabled();return;}
    if(toggle.checked&&!status.enrolled){
      toggle.checked=false;
      openWizard();
      return;
    }
    await change("toggle",{enabled:toggle.checked});
  };
  remove.onclick=()=>{
    if(deleting)return change("delete");
    deleting=true;render("确认删除本机声纹并关闭过滤？");
  };
  cancel.onclick=()=>{deleting=false;render();};
  record.onclick=event=>{
    if(!event.isTrusted||pending||active)return;
    openWizard();
  };
  addEventListener("pagehide",reset);
  addEventListener("visibilitychange",()=>{if(document.hidden)reset();});
  addEventListener("blur",()=>{if(active?.rec?.state==="recording")reset();});
  addEventListener("storage",e=>{if(e.key==="state"&&e.newValue==="处理中")reset();});
  listen("cancel",reset);
  listen("cancel-recording",reset);
  return {
    refresh:selected=>{reset();if(selected)return change("status");},
    openWizard,
    setEnabled,
    isEnabled,
    prepare:()=>change("prepare"),
    modelReady:()=>status.modelReady,
    hasSpeaker:isEnrolled,
    stop:reset,
  };
}

async function micProfileId(deviceId,deviceLabel,nativeId){
  let id=nativeId;
  if(!id){
    try{
      const devices=await invoke("native_mic_devices",{deviceId:deviceId||null,deviceLabel:deviceLabel||null});
      id=devices?.find(d=>d.selected)?.id;
    }catch{}
  }
  id=id||deviceId;
  if(!id)return "default";
  const bytes=await crypto.subtle.digest("SHA-256",new TextEncoder().encode(id));
  return Array.from(new Uint8Array(bytes),b=>b.toString(16).padStart(2,"0")).join("");
}

function micCalibration(p,voiceCtrl){
  const mode=$("micMode"), start=$("micCalibrate"), clear=$("micClear"), clearCancel=$("micClearCancel"), cancel=$("micCancel");
  const result=$("micResult"), guide=$("micGuide"), progress=$("micProgress"), instructions=guide.textContent;
  let uid=null, profile=null, active=null, version=0, writing=false, visible=false, name="", confirmingClear=false;
  function render(){
    const busy=!!active||writing;
    const calibrated=!!profile?.calibrated;
    if(busy||!calibrated)confirmingClear=false;
    $("micNameCurrent").textContent=name||"系统默认";
    $("micBadge").textContent=calibrated?"已校准 · SNR "+Number(profile.snr_db).toFixed(1)+" dB":profile?"未校准":"状态未知";
    $("micBadge").className="badge "+(calibrated?"ok":"needsCalibration");
    $("micDiagnosis").textContent=profile?.diagnosis||"";
    mode.hidden=!profile;
    for(const button of mode.children){
      const selected=button.dataset.mode===(profile?.sensitivity_mode||"auto");
      button.disabled=busy;
      button.classList.toggle("active",selected);
      button.setAttribute("aria-pressed",String(selected));
    }
    $("micGuide").hidden=!profile;
    $("micSyncRow").hidden=!profile||!voiceCtrl.modelReady()||!!active;
    start.disabled=busy||!uid;
    start.textContent=!profile?"刷新状态":calibrated?"重新校准":"校准当前麦克风";
    start.hidden=!!active||confirmingClear;
    clear.hidden=!calibrated||busy;
    clear.textContent=confirmingClear?"确认清除校准":"清除校准";
    if(clearCancel)clearCancel.hidden=!confirmingClear||busy;
    cancel.hidden=!active;
    if(progress)progress.hidden=!active;
    $("micSync").disabled=busy;
    $("speechService").inert=busy;
    $("localAsr").inert=busy;
    $("micDevice").disabled=busy;
    $("personalVoice").inert=busy;
    $("gatewayVoice").inert=busy;
    if(!active)guide.textContent=instructions;
    globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
  }
  function release(take){
    if(take.processor){take.processor.onaudioprocess=null;take.processor.disconnect();}
    take.source?.disconnect();
    take.stream?.getTracks().forEach(t=>t.stop());
    take.ctx?.close().catch(()=>{});
    take.pcm?.fill(0);
  }
  function stop(message=""){
    if(!active)return;
    const take=active;active=null;
    release(take);result.textContent=message;render();
  }
  async function refresh(){
    if(!visible||active||writing)return;
    const token=++version, device=p.micDevice;
    const label=device?$("micDevice").selectedOptions[0]?.text:"";
    const key=await micProfileId(device,label);
    if(token!==version||!visible||active||writing)return;
    if(uid!==key||!profile){profile=null;result.textContent="";$("micSync").checked=false;}
    uid=key;name=label;render();
    try{
      const next=await request("mic_profile",{action:"status",micProfile:key});
      if(token!==version||active||writing||!visible)return;
      profile=next;
      render();
    }catch(e){if(token===version)result.textContent=String(e);}
  }
  async function saveProfile(action,options={}){
    if(!uid||writing)return;
    const key=uid;
    ++version;writing=true;
    result.textContent=action==="calibrate"?"正在本机分析录音…":"正在保存…";
    render();
    try{
      profile=await request("mic_profile",{action,micProfile:key,...options});
      result.textContent=action==="delete"?"已清除校准，恢复自动档。":
        (options.updateSpeaker?"校准和个人声纹已更新。":"已保存，下次通话生效。");
    }catch(e){result.textContent=String(e);}
    finally{
      writing=false;$("micSync").checked=false;render();
      if(options.updateSpeaker)voiceCtrl.refresh(true);
      refresh();
    }
  }
  async function capture(){
    if(!profile)return refresh();
    if(active||writing||!visible||$("voiceWizardModal").open)return;
    const sync=$("micSync").checked&&!$("micSyncRow").hidden;
    const take=active={};++version;
    result.textContent="正在检查麦克风…";
    render();
    try{
      const busy=await invoke("island_activity",{});
      if(active!==take)return;
      if(busy!==false)return stop("请先结束小岛任务或通话，再校准。");
      take.stream=await navigator.mediaDevices.getUserMedia(micOptions(p,true));
      if(active!==take){release(take);return;}
      const track=take.stream.getAudioTracks()[0];
      track.onended=()=>{if(active===take)stop("麦克风已断开，请重新校准。");};
      const key=await micProfileId(p.micDevice,track.label||name);
      if(active!==take)return;
      if(key!==uid){stop("麦克风已变化，请重新开始。");refresh();return;}
      take.ctx=new AudioContext({sampleRate:24000});
      await take.ctx.resume();
      if(active!==take)return;
      const rate=take.ctx.sampleRate;
      if(rate!==24000)throw Error("sample rate");
      take.source=take.ctx.createMediaStreamSource(take.stream);
      take.processor=take.ctx.createScriptProcessor(2048,1,1);
      take.pcm=new Int16Array(13*rate);
      let pos=0,second=-1;
      take.processor.onaudioprocess=e=>{
        if(active!==take)return;
        const data=e.inputBuffer.getChannelData(0);
        const n=Math.min(data.length,take.pcm.length-pos);
        for(let i=0;i<n;i++)take.pcm[pos++]=Math.max(-1,Math.min(1,data[i]))*32767;
        if(progress)progress.value=Math.min(100,Math.round(pos/take.pcm.length*100));
        const elapsed=Math.floor(pos/rate);
        if(elapsed!==second){
          second=elapsed;
          guide.textContent=elapsed<3?"保持环境原样，暂时不要说话。":"请自然朗读："+currentVoiceScriptLines().join("");
          result.textContent=elapsed<3?"采集环境音 · "+(3-elapsed)+" 秒":"采集人声 · "+(13-elapsed)+" 秒";
          globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
        }
        if(pos<take.pcm.length)return;
        const bytes=new Uint8Array(take.pcm.buffer);
        let raw="";
        for(let i=0;i<bytes.length;i+=4096)raw+=String.fromCharCode(...bytes.subarray(i,i+4096));
        stop();
        saveProfile("calibrate",{pcm:btoa(raw),updateSpeaker:sync});
      };
      take.source.connect(take.processor);
      // No input is copied to the output channel.
      take.processor.connect(take.ctx.destination);
    }catch{if(active===take)stop("无法采集声音，请检查设备和麦克风权限。");}
  }
  start.onclick=e=>{if(e.isTrusted)capture();};
  for(const button of mode.children)button.onclick=()=>saveProfile("set-mode",{mode:button.dataset.mode});
  clear.onclick=e=>{
    if(!e.isTrusted)return;
    if(confirmingClear){confirmingClear=false;saveProfile("delete");return;}
    confirmingClear=true;
    result.textContent="再次点击以清除当前麦克风的校准参数并恢复自动档。";
    render();
  };
  if(clearCancel)clearCancel.onclick=()=>{confirmingClear=false;result.textContent="";render();};
  cancel.onclick=()=>stop("校准已取消。");
  const interrupt=()=>stop("校准已中断，请重新开始。");
  addEventListener("pagehide",interrupt);
  addEventListener("blur",()=>{if(active?.processor)interrupt();});
  addEventListener("visibilitychange",()=>{if(document.hidden)interrupt();});
  addEventListener("storage",e=>{if(e.key==="state"&&e.newValue==="处理中")interrupt();});
  listen("cancel",interrupt);listen("cancel-recording",interrupt);
  navigator.mediaDevices?.addEventListener?.("devicechange",interrupt);
  function deviceChanged(){
    ++version;uid=null;profile=null;
    result.textContent="";$("micSync").checked=false;
    render();
  }
  return {refresh,render,deviceChanged,show(on){
    visible=on; ++version;
    if(on)refresh();
    else{stop();$("micSync").checked=false;}
  }};
}

function settings(){
  invoke("journal_enabled").then(value=>{$("journalNotice").hidden=value!==true;}).catch(()=>{});
  const setup=$("onboardingModal"), quickGuide=$("quickGuideModal"), setupSeen=prefKey()+"-setup-seen";
  let firstRun=false;
  try{firstRun=!localStorage.getItem(prefKey())&&!localStorage.getItem(setupSeen);}catch{}
  let signedIn=false, accountProfileSummary="", permissionsOnly=false, draftScope=null, obStepIdx=0;
  const p=prefs(), nav=[...document.querySelectorAll("nav button")];
  $("speechSummary").closest("button").hidden=official;
  if($("openRow"))$("openRow").hidden=official;
  const guideSeen=prefKey()+"-voice-guide-v2";
  let profileState=null, prompted=false, loginPending=false;
  const needsRepair=()=>profileState?.loaded&&!profileState.enrolled&&
    (profileState.migrated||profileState.broken);
  function renderSpeakerHint(){
    $("sessionModel").hidden=p.speaker!=="session"||profileState?.modelReady!==false;
    $("speakerHint").textContent=profileState?.loaded&&!profileState.enrolled&&p.speaker==="saved"?
      (needsRepair()?"当前声纹不可用，请重新录制。":"请先录制个人声纹。"):{
      session:"请先独自说一句完整指令。仅识别首位说话人，通话结束即清除。",
      saved:"使用本机保存的个人声纹。",
      off:"不区分说话人。"
    }[p.speaker]+" 短句或多人同时说话时可能误判。";
  }
  function showVoiceGuide(inSetup,repair=needsRepair()){
    const finish=()=>{
      localStorage.setItem(guideSeen,"1");
      if(inSetup&&setup.open)setupStep(1);
    };
    prompted=true;
    loginPending=false;
    voiceCtrl.openWizard({
      setup:inSetup,repair,skipLabel:inSetup?"暂不录制":"稍后再录",
      doneLabel:inSetup?"继续　→":"完成",onCancel:finish,onDone:finish
    });
  }
  function checkVoiceGuide(){
    if(!profileState?.loaded)return;
    const expired=needsRepair();
    $("voiceWarning").hidden=!expired;
    $("voiceBadge").classList.toggle("needsRepair",expired);
    if(expired){
      $("voiceBadge").textContent="需重新录制";
      $("voiceRecord").textContent="重新录制声纹（10 秒）";
    }
    if(profileState.enrolled){
      localStorage.setItem(guideSeen,"1");
      loginPending=false;
    }
    if($("voiceWizardModal").open||accountBusy)return;
    // Mac #746 parity: onboarding no longer forces voiceprint enrollment during setup.
    if(setup.open){
      syncSetup();
      return;
    }
    if(prompted||(official&&!signedIn))return;
    if(expired&&!firstRun){
      showVoiceGuide(false);
    }
  }
  $("repairVoice").onclick=()=>showVoiceGuide(false);
  const voiceCtrl=voiceProfile({
    onEnrolled:()=>{p.speaker="saved";save(p);render();},
    onEnabled:()=>{if(p.speaker!=="saved"){p.speaker="saved";save(p);}render();},
    onDisabled:()=>{if(p.speaker==="saved"){p.speaker="off";save(p);}render();},
    onStatus:st=>{
      profileState=st;
      calibration.render();
      renderSpeakerHint();
      syncSetup();
      if(st.loaded&&!st.broken&&!st.migrated&&(official||p.speaker!=="session")){
        const nextSpeaker=st.enrolled&&st.enabled?"saved":"off";
        if(p.speaker!==nextSpeaker){
          p.speaker=nextSpeaker;save(p);render();
        }
      }
      checkVoiceGuide();
    },
  });
  const calibration=micCalibration(p,voiceCtrl);
  $("sessionModel").onclick=async e=>{
    if(!e.isTrusted)return;
    $("sessionModel").disabled=true;
    try{await voiceCtrl.prepare();}
    finally{$("sessionModel").disabled=false;renderSpeakerHint();}
  };
  let deviceVersion=0, lastSelectedMicLabel="";
  async function listInputs(){
    const version=++deviceVersion, box=$("micDevice");
    let devices=[];
    try{devices=(await navigator.mediaDevices.enumerateDevices()).filter(d=>
      d.kind==="audioinput" && d.deviceId && !["default","communications"].includes(d.deviceId));}catch{}
    if(version!==deviceVersion)return;
    box.replaceChildren(new Option("系统默认",""),...devices.map((d,i)=>{
      const opt=new Option(d.label||"麦克风 "+(i+1),d.deviceId);
      if(d.label)opt.dataset.i18nSkip="1";
      return opt;
    }));
    const missing=p.micDevice&&!devices.some(d=>d.deviceId===p.micDevice);
    if(missing)box.add(new Option("所选麦克风不可用",p.micDevice));
    box.value=p.micDevice;
    const curLabel=p.micDevice?(box.selectedOptions?.[0]?.text||""):"";
    const micLabelChanged=Boolean(inputsInitialized&&p.micDevice&&curLabel!==lastSelectedMicLabel);
    lastSelectedMicLabel=curLabel;
    calibration.refresh();
    $("micHint").textContent=missing?"请连接所选麦克风或改用系统默认。":
      devices.length?"":"未检测到可用麦克风，仍可直接打字使用 StarDive。";
    globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
    if(micLabelChanged)voiceCtrl.refresh(true);
  }
  let inputsInitialized=false;
  navigator.mediaDevices?.addEventListener?.("devicechange",listInputs);
  window.addEventListener("focus",listInputs);
  const inputsReady=listInputs().finally(()=>{inputsInitialized=true;});
  const voice=$("voiceName"), rate=$("voiceRate"), preview=$("previewVoice"), status=$("voiceStatus");
  function stopPreview(){
    stopSpeech();preview.textContent="试听";status.textContent="";
  }
  function listVoices(){
    const choices=localVoices();
    voice.replaceChildren(new Option("默认",""),...choices.map(v=>{
      const opt=new Option(v.name,v.voiceURI);
      opt.dataset.i18nSkip="1";
      return opt;
    }));
    const found=choices.some(v=>v.voiceURI===p.voiceName);
    voice.value=found?p.voiceName:"";
    if(p.read&&p.voiceName&&!found&&choices.length)status.textContent="所选声音不可用，已改用本机默认声音。";
  }
  window.speechSynthesis?.addEventListener("voiceschanged",listVoices);
  listVoices();
  function displayRate(){
    $("rateValue").textContent=Number(rate.value).toFixed(1)+"×";
    rate.setAttribute("aria-valuetext",$("rateValue").textContent);
  }
  rate.value=p.voiceRate;rate.oninput=displayRate;displayRate();
  voice.onchange=rate.onchange=()=>{
    stopPreview();p.voiceName=voice.value;p.voiceRate=Number(rate.value);save(p);
  };
  preview.onclick=()=>{
    if(spoken){stopPreview();return;}
    if(localStorage.getItem("state")==="处理中"){status.textContent="请先结束当前任务或通话再试听。";return;}
    preview.textContent="停止";status.textContent="";
    const sample=globalThis.StarDiveI18n?.resolveLang?.(p.uiLanguage)==="en"
      ?"Hello, I am StarDive. This is your voice reply preview."
      :"你好，我是 StarDive。这是你的语音回复。";
    readReply(sample,p,message=>{
      preview.textContent="试听";status.textContent=message;
    });
  };
  addEventListener("keydown",e=>{if(e.key==="Escape")stopPreview();});
  addEventListener("storage",e=>{if(e.key==="state"&&e.newValue==="处理中")stopPreview();});
  listen("cancel-recording",stopPreview);
  listen("cancel",stopPreview);
  const legacyPrefs=storedPrefs();
  if((legacyPrefs.provider && legacyPrefs.provider!==p.provider)
     || (legacyPrefs.speech && legacyPrefs.speech!==p.speech)
     || ("scope" in legacyPrefs && legacyPrefs.scope!==p.scope)
     || (official && (legacyPrefs.read || legacyPrefs.overlayVisible || legacyPrefs.speechLanguage))
     || Boolean(legacyPrefs.pointer)
     || "pointer_visual" in legacyPrefs
     || "gatewaySpeak" in legacyPrefs){
    delete legacyPrefs.gatewaySpeak;
    delete legacyPrefs.pointer_visual;
    save({...legacyPrefs,scope:p.scope,target:p.target,label:p.label,provider:p.provider,speech:p.speech,read:p.read,overlayVisible:p.overlayVisible,speechLanguage:p.speechLanguage,pointer:p.pointer});
  }
  const symbols={
    mic:"M9 5a3 3 0 0 1 6 0v7a3 3 0 0 1-6 0zM5 11a7 7 0 0 0 14 0M12 18v4m-4 0h8",
    wave:"M3 10v4m4-9v14m5-17v20M17 6v12m4-8v4",
    live:"M2 10v5m4-9v12m4-15v18M17 7a2 2 0 0 1 4 0v5a2 2 0 0 1-4 0zM14 12a5 5 0 0 0 9 0m-5 5v4",
    text:"M4 3h16a2 2 0 0 1 2 2v11a2 2 0 0 1-2 2h-9l-6 4v-4H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2ZM8 14l4-7 4 7m-6-2h4",
    speaker:"M3 9h4l6-5v16l-6-5H3zM16 9q3 3 0 6m3-9q6 6 0 12"
  };
  for(const header of document.querySelectorAll("#voicePreferences h3"))
    header.insertAdjacentHTML("afterbegin",svg(symbols[header.dataset.symbol]));
  nav[1].textContent=voiceSectionTitle();
  if($("vwContext"))$("vwContext").textContent=voiceSectionTitle()+"　/　个人声纹";
  if(official){
    nav[3].textContent="关于";
    $("serviceLabel").textContent="运行状态";
  }
  const labels=nav.map(b=>b.textContent);
  $("historyBack").textContent="‹ 返回"+labels[3];
  $("sideFeedback").insertAdjacentHTML("afterbegin",svg("M5 5h10a2 2 0 0 1 2 2v6a2 2 0 0 1-2 2H9l-5 4v-4a2 2 0 0 1-2-2V8a3 3 0 0 1 3-3zM10 8v2m0 2v.2M20 9q2 0 2 2v6q0 2-2 2v3l-4-3h-5"));
  $("sideQuit").insertAdjacentHTML("afterbegin",svg("M12 2v10M6 5.5a9 9 0 1 0 12 0"));
  const icons=["M3 7h10m4 0h4M3 17h4m4 0h10M13 4h4v6h-4zM7 14h4v6H7z",
    official?"M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M15 9a3 3 0 1 1-6 0 3 3 0 0 1 6 0M6 18q6-8 12 0":symbols.wave,
    "M5 10h14v11H5zM8 10V7a4 4 0 1 1 8 0v3",
    "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18M12 11v5m0-9v.5"];
  const tabs=[["通用","快捷键"],[official?"账号与积分":"模型与服务","语音"],["隐私与共享","安全"],[]];
  const groupStarts=[0,2,4,6];
  function page(i){
    if(setup.open)closeSetup();
    stopPreview();
    voiceCtrl.stop();
    stopShortcutRecord?.();
    if(!official)clearKey();
    voiceCtrl.refresh(i===3);
    calibration.show(i===3);
    if(i===3)updateModel();
    // Task history remains accessible from About and the tray.
    const group=Math.min(3,Math.floor(i/2));
    nav.forEach((b,j)=>{
      b.classList.toggle("active",j===group);
      if(j===group)b.setAttribute("aria-current","page");
      else b.removeAttribute("aria-current");
    });
    document.querySelector("h1").textContent=i===7?"任务记录":labels[group];
    $("stop").hidden=group!==0&&group!==2;
    $("tabs").replaceChildren();
    tabs[group].forEach((t,j)=>{
      const b=document.createElement("button");
      const destination=groupStarts[group]+j;
      b.textContent=t;
      b.classList.toggle("active",destination===i);
      b.setAttribute("aria-pressed",String(destination===i));
      b.onclick=()=>{
        page(destination);
        $("tabs").children[j].focus({preventScroll:true});
      };
      $("tabs").append(b);
    });
    document.querySelectorAll("section").forEach((s,j)=>s.hidden=j!==i);
    document.querySelector("article").scrollTop=0;
    resetMemory();
    resetNotes();
    if(i===2&&!official&&isDirect(p.provider))keyAction("status");
    if(i===4){refresh();memoryAction("read");if(!official)notesAction("read");}
    if(i===6){loadVersion();syncFeedbackQr(false);}
    if(i===7){loadHistory();}
    globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
  }
  nav.forEach((b,j)=>{b.insertAdjacentHTML("afterbegin",svg(icons[j]));b.onclick=()=>page(groupStarts[j]);});
  document.querySelectorAll("[data-jump]").forEach(b=>b.onclick=()=>page(+b.dataset.jump));
  const models=[
    {id:"sensevoice:small",name:"SenseVoice Small",hint:"已内置，可离线转写。"},
    {id:"qwen3-asr:0.6b",name:"千问 Qwen3-ASR 0.6B",hint:"约 987 MB，离线转写，适合中英混合。"},
    {id:"qwen3-asr:1.7b",name:"千问 Qwen3-ASR 1.7B",hint:"约 2.4 GB，自动识别语言。"}
  ];
  const modelNote=$("asrStatus"), installed=new Set([models[0].id]);
  let requestId=0, downloading="";
  function drawModels(){
    const selected=p.speech==="local"?p.asrModel:"";
    const picker=$("speech");
    const options=[];
    if(p.voiceLocal||p.provider==="raixis")options.push(new Option(p.voiceLocal?"本机 Whisper 服务":"云端",""));
    $("speechModels").replaceChildren();
    for(const {id,name,hint} of models){
      const ready=installed.has(id);
      if(ready||selected===id)options.push(new Option(name,id));
      const row=document.createElement("div"),title=document.createElement("span"),detail=document.createElement("small");
      row.className="voiceModel";
      title.textContent=name;
      detail.textContent=hint;
      title.append(detail);
      row.append(title);
      if(ready&&selected===id){
        const tag=document.createElement("span");
        tag.className="badge ok";tag.textContent="使用中";row.append(tag);
      }else{
        const button=document.createElement("button");
        button.type="button";
        button.className="regular";
        button.disabled=!!downloading;
        button.textContent=ready?"使用":downloading===id?"下载中…":"下载";
        button.setAttribute("aria-label",button.textContent+name);
        button.onclick=()=>ready?chooseSpeech(id):installModel(id);
        row.append(button);
      }
      if(ready&&id!==models[0].id){
        const rm=document.createElement("button");
        rm.type="button";
        rm.className="regular";
        rm.disabled=!!downloading;
        rm.textContent="移除";
        rm.setAttribute("aria-label","移除"+name);
        rm.onclick=()=>removeModel(id);
        row.append(rm);
      }
      $("speechModels").append(row);
    }
    picker.replaceChildren(...options);
    picker.value=selected;
    picker.disabled=!!downloading;
    $("voiceLocal").disabled=!!downloading;
  }
  async function removeModel(id){
    if(downloading||id===models[0].id)return;
    ++requestId;
    downloading=id;
    render();
    modelNote.textContent="正在移除模型…";
    try{
      const result=await request("asr_model",{action:"remove",asrModel:id});
      if(result?.installed===false||!result?.installed){
        installed.delete(id);
        if(p.asrModel===id){
          p.asrModel=models[0].id;
          save(p);
        }
        modelNote.textContent="已移除本机模型。";
      }
    }catch(e){modelNote.textContent=String(e);}
    finally{downloading="";render();}
  }
  async function updateModel(){
    if(official||downloading)return;
    const current=++requestId;
    modelNote.textContent="";
    for(const {id} of models.slice(1)){
      try{
        const result=await request("asr_model",{action:"status",asrModel:id});
        if(current!==requestId)return;
        if(result.installed)installed.add(id);else installed.delete(id);
      }catch(e){
        if(current!==requestId)return;
        modelNote.textContent=String(e);
      }
    }
    drawModels();
  }
  listen("asr-progress",({payload})=>{
    if(downloading&&payload.model===downloading)
      modelNote.textContent="正在安装并校验模型 · "+payload.percent+"%";
  });
  async function installModel(id){
    if(downloading)return;
    ++requestId;
    const previous=JSON.stringify([p.provider,p.speech,p.asrModel]);
    downloading=id;
    render();
    modelNote.textContent="正在准备模型…";
    try{
      const result=await request("asr_model",{action:"install",asrModel:id});
      if(!result.installed)throw Error("模型安装未完成，请重试。");
      installed.add(id);
      modelNote.textContent="已安装 · 自动识别语言。";
      if(previous===JSON.stringify([p.provider,p.speech,p.asrModel]))chooseSpeech(id);
    }catch(e){modelNote.textContent=String(e);}
    finally{downloading="";render();}
  }
  function chooseSpeech(model){
    voiceCtrl.stop();
    if(!downloading)modelNote.textContent="";
    if(model){
      p.asrModel=model;
      p.speech="local";
    }else if(p.voiceLocal)p.speech="whisper-local";
    else if(p.provider==="raixis")p.speech="raixis";
    else p.speech="local";
    save(p);render();
  }
  function renderTranscription(){
    const local=p.speech==="local";
    const name=models.find(m=>m.id===p.asrModel).name;
    $("voiceLocal").checked=p.voiceLocal;
    $("whisperHint").textContent=!p.voiceLocal?"" : local?
      "下方已选择 "+name+"，会优先使用该模型，连续语音仍然关闭。":
      "需自行启动兼容 Whisper 的本机服务（127.0.0.1:8178）。服务不可用时不会转发云端。";
    $("speechLanguage").disabled=local?p.asrModel!=="sensevoice:small":p.speech==="raixis"||(continuous(p)&&hostedVoice);
    $("transcriptionNote").textContent=local||p.voiceLocal?
      "当前录音留在本机，连续语音已关闭。转写文字会随指令发送。":
      "音频发往云端；下载下方模型可改在本机转写";
    drawModels();
  }
  let hostedVoice=false,qwenRealtime=false,voiceRouteKnown=false;
  const pendingLiveRoute=()=>official&&p.provider==="raixis"&&continuous(p)&&!voiceRouteKnown;
  const routeText=(zh,en)=>globalThis.StarDiveI18n?.t?.(zh,en,p.uiLanguage)??zh;
  const pendingLiveNotice=()=>routeText(
    "开启连续语音并说话后，锐识可能按句处理录音。如使用实时通道，麦克风音频和所选画面会经锐识转发给千问或豆包。豆包可能收到开口前最多半秒的声音。使用时可能消耗锐识积分。",
    "Raixis may process recordings one utterance at a time. In real time, it forwards microphone audio and the selected screen to Qwen or Doubao. Doubao may receive up to half a second of audio before you speak. Credits may apply.");
  const stopLiveNotice=()=>routeText(
    "任务执行中，点小岛的停止按钮只停止任务。连按两次 Esc 可关麦并结束共享。",
    " During a task, Stop on the island only stops the task. Press Esc twice to turn off the mic and stop sharing.");
  const idlePauseSummary=()=>p.idlePauseMinutes>0?
    routeText("连续静默 "+p.idlePauseMinutes+" 分钟后自动暂停聆听并关麦省积分。"," Listening pauses and the mic turns off after "+p.idlePauseMinutes+" minutes of silence."):
    routeText("已关闭静默自动暂停，不说话时请手动暂停聆听或连按两次 Esc。"," Auto-pause is off. Pause listening manually or press Esc twice.");
  function showPendingLiveRoute(){
    if(!pendingLiveRoute())return;
    $("liveKind").textContent=routeText("待确认","Checking");
    $("speechHint").textContent=routeText("语音通道待确认，可能按句或实时处理。","Voice mode is unconfirmed. Audio may be processed per utterance or in real time.");
    $("liveDisclosure").textContent=pendingLiveNotice()+routeText("前台模式可直接执行任务。"," Foreground mode can perform tasks directly.")+
      idlePauseSummary()+stopLiveNotice();
  }
  function quickGuideInput(){
    const lang=globalThis.StarDiveI18n?.resolveLang?.(p.uiLanguage)||"zh-Hans";
    const trNote=msg=>msg?(globalThis.StarDiveI18n?.translateText?.(msg,lang)||msg):null;
    return {
      usesPushToTalk:!continuous(p),
      voiceToggle:p.voiceShortcut,
      taskToggle:p.taskShortcut,
      open:"Ctrl+Shift+Space",
      idlePauseMinutes:p.idlePauseMinutes,
      voiceShortcutNote:trNote((shortcutProblem||voiceShortcutConflict(p.voiceShortcut))?.message),
      taskShortcutNote:trNote((taskShortcutProblem||voiceShortcutConflict(p.taskShortcut))?.message),
      confirmRisky:p.confirmRisky,
      supportsLiveVoice:official||(p.provider==="raixis"&&!p.voiceLocal),
      uiLanguage:p.uiLanguage,
    };
  }
  function render(){
    const isUnified=continuous(p);
    const summaryLabel=p.provider==="raixis"
      ?(official?(accountProfileSummary||"星图锐识"):"星图锐识")
      :(effectiveModel(p)||providers[p.provider]||"请选择模型服务");
    if($("modelRowLabel"))$("modelRowLabel").textContent=official?"锐识账号":"当前模型";
    if($("modelRow"))$("modelRow").hidden=official&&!$("accountBanner").hidden;
    $("modelSummary").textContent=summaryLabel+"　〉";
    if($("openRow"))$("openRow").hidden=official||isUnified;
    if($("taskShortcutRow"))$("taskShortcutRow").hidden=!isUnified;
    if($("openShortcutRow"))$("openShortcutRow").hidden=official||isUnified;
    if($("shortcutsPrimaryHeading"))$("shortcutsPrimaryHeading").textContent=isUnified?"收音与任务开关":"唤起与输入";
    if($("modelsTabHeading"))$("modelsTabHeading").textContent=official?"锐识账号与积分":"模型与服务";
    if($("modelVoiceJumpRow"))$("modelVoiceJumpRow").hidden=official;
    if(!setup.open){
      const showHighlights=official&&!signedIn;
      if($("accountHighlights"))$("accountHighlights").hidden=!showHighlights;
    }
    $("memoryPanel").hidden=!isMemoryProvider(p.provider);
    if(!official){
      for(const button of $("providers").children){
        const active=button.dataset.provider===p.provider;
        button.classList.toggle("active",active);
        button.setAttribute("aria-pressed",String(active));
      }
      $("chooseProvider").hidden=!!p.provider;
      syncEndpointIntegrityNotice();
      $("ollamaPanel").hidden=p.provider!=="ollama";
      $("directPanel").hidden=!isDirect(p.provider);
      const keyless=p.provider==="fake";
      if($("keylessProviderPanel"))$("keylessProviderPanel").hidden=!keyless;
      if($("keylessProviderInfo")&&keyless){
        $("keylessProviderInfo").textContent="完全离线本地脚本演示模式，不联网、不计费。";
      }
      $("directSpeech").hidden=!p.provider;
      if(p.provider==="ollama"){
        $("ollamaModel").value=p.providerModels.ollama||p.ollamaModel||"";
        $("ollamaBaseUrl").value=p.providerBaseUrls.ollama||"";
      }
      if(isDirect(p.provider)){
        const name=providers[p.provider];
        const optionalKey=keyOptional(p.provider);
        const defModel=directModels[p.provider];
        const curModel=effectiveModel(p);
        const curBaseUrl=effectiveBaseUrl(p);
        $("modelTitle").firstChild.textContent=optionalKey?"桌面模型 ID（必填）":"桌面模型 ID";
        $("modelHint").textContent=defModel?"留空默认 "+defModel:"例如 gpt-4o-mini / qwen3-vl";
        $("providerModel").value=p.providerModels[p.provider]||"";
        $("providerModel").placeholder=defModel||"输入模型 ID，例如 gpt-4o-mini";
        $("baseUrlTitle").firstChild.textContent=optionalKey?"接口地址 Base URL（必填）":"自定义接口地址（可选）";
        $("baseUrlHint").textContent=optionalKey?"需以 https:// 开头（本机可用 http://）":"留空使用官方默认地址";
        $("providerBaseUrl").value=p.providerBaseUrls[p.provider]||"";
        $("providerBaseUrl").placeholder=defaultBaseUrls[p.provider]||"https://api.example.com/v1";
        $("keyTitle").textContent=optionalKey?name+" API Key（可选）":name+" API Key";
        const dest=curBaseUrl?name+"（自定义地址）":name;
        $("directInfo").textContent="任务、画面和控件信息直接发给 "+dest+(curModel?" 的 "+curModel+" 模型":"")+(optionalKey?"，按所填服务规则处理。":"，由该服务计费。");
        $("providerKey").oninput();
      }
    }
    $("speechService").hidden=$("localAsr").hidden=official;
    if($("voiceOutputSection"))$("voiceOutputSection").hidden=official;
    if($("overlayVisibleSection"))$("overlayVisibleSection").hidden=official;
    if($("appNotesSection"))$("appNotesSection").hidden=official;
    if($("runtimeStackInfo"))$("runtimeStackInfo").hidden=official;
    if($("updateSectionHeading"))$("updateSectionHeading").textContent=official?"软件更新":"运行信息与更新";
    if($("officialLicenseSection"))$("officialLicenseSection").hidden=!official;
    if($("ossLicenseSection"))$("ossLicenseSection").hidden=official;
    voice.disabled=rate.disabled=preview.disabled=!p.read;
    const live=continuous(p), local=p.speech==="local"||p.speech==="whisper-local";
    if(!official)renderTranscription();
    $("speechSummary").textContent=(live?"连续语音 · 星图锐识":$("speech").selectedOptions[0]?.text||"云端")+"　〉";
    $("gatewayVoice").hidden=p.provider!=="raixis";
    $("liveChoice").hidden=official;
    $("useLive").checked=live;
    $("useLive").disabled=local||!!downloading;
    $("liveOptions").hidden=!live;
    if($("speakerRow"))$("speakerRow").hidden=official;
    $("liveKind").textContent=hostedVoice?(qwenRealtime?"千问实时语音":"实时音视频"):"按句发送";
    $("liveKindRow").hidden=!live;
    $("personalVoice").hidden=false;
    $("speaker").value=p.speaker;
    if($("idlePause"))$("idlePause").value=String(p.idlePauseMinutes);
    const idleSummary=idlePauseSummary();
    $("liveDisclosure").textContent=routeText(
      "点小岛麦克风开始。停顿后，将语音、指令和所选屏幕画面交给星图锐识，可能消耗锐识积分。前台模式可直接执行任务。",
      "Click the island microphone to start. At each pause, voice, commands and the selected screen go to Raixis. Credits may apply. Foreground mode can perform tasks directly.")+
      idleSummary+stopLiveNotice();
    if(hostedVoice&&p.speech==="raixis-live"){
      $("liveDisclosure").textContent=qwenRealtime?
        routeText("锐识通过阿里云千问实时通道处理麦克风音频和所选画面，消耗锐识积分。前台模式可直接执行任务。","Raixis processes microphone audio and the selected screen via Alibaba Cloud Qwen in real time. Credits apply. Foreground mode can perform tasks directly.")+
          idleSummary+stopLiveNotice():
        routeText("本机检测到说话后，锐识会向豆包转发声音和所选画面，包括开口前最多半秒的声音。通话按时长计费，语音回复结束后静默约 5 秒自动断开语音连接，进行中的任务继续执行。","When speech is detected, Raixis forwards audio and the selected screen to Doubao, including up to half a second of audio before you speak. Calls are billed by duration. After a reply, about five seconds of silence disconnects voice while the task continues.")+
          idleSummary+stopLiveNotice();
    }
    renderSpeakerHint();
    $("speechHint").textContent=local?"当前使用本机转写，连续语音已关闭。":
      !live?"将录音发至锐识网关，转写后直接执行，最长 30 秒。":
      hostedVoice?"":routeText("停顿后按句发送，连按两次 Esc 关麦。","Each utterance is sent when you pause. Press Esc twice to mute.");
    showPendingLiveRoute();
    $("summary").textContent=(p.target==="pointer"?defaults.label:(p.label||"请重新选择"))+"　〉";
    [...$("modes").children].forEach(b=>b.classList.toggle("active",b.dataset.mode===p.mode));
    $("hint").textContent={
      drive:"使用真实键鼠，按回车直接执行。移动鼠标即可接管。",
      background:"在所选屏幕内后台操作，鼠标留给你。"}[p.mode];
    if($("taskTokenLimitSection")){
      const showLimit=showsTaskTokenLimitSetting(p);
      $("taskTokenLimitSection").hidden=!showLimit;
      if($("taskTokenLimit")){
        $("taskTokenLimit").value=String(p.taskTokenLimit);
        $("taskTokenLimit").disabled=!showLimit||isTaskTokenLimitBusyFlag();
      }
    }
    [...$("uiLanguage").children].forEach(b=>b.classList.toggle("active",b.dataset.lang===p.uiLanguage));
    $("confirmRisky").checked=p.confirmRisky;
    if($("externalControl"))$("externalControl").checked=!!p.externalControl;
    $("countdownValue").textContent=p.confirmTimeout+" 秒";
    $("countdownMinus").disabled=p.confirmTimeout<=1;
    $("countdownPlus").disabled=p.confirmTimeout>=10;
    $("dailyUpdates").checked=!!p.dailyUpdates;
    if($("drawingOn"))$("drawingOn").checked=p.drawingOn!==false;
    if($("overlayVisible"))$("overlayVisible").checked=!!p.overlayVisible;
    if($("toleranceSegments")){
      for(const btn of $("toleranceSegments").children){
        const active=btn.dataset.tolerance===p.tolerance;
        btn.classList.toggle("active",active);
        btn.setAttribute("aria-pressed",String(active));
      }
    }
    renderShortcutUI?.();
    syncSetup();
    if(quickGuide?.open)globalThis.StarDiveGuide?.render?.($("qgBody"),quickGuideInput());
    globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
  }
  const modeIcons={
    drive:"M4 3l16 9-7 1-3 7z",
    background:"M3 4h18v13H3zM8 21h8M12 17v4"
  };
  for (const [mode,label] of Object.entries(names)){
    const b=document.createElement("button");
    b.innerHTML=svg(modeIcons[mode]);
    const span=document.createElement("span");span.textContent=label;
    b.append(span);
    b.dataset.mode=mode;
    b.onclick=()=>{p.mode=mode; save(p); render();};
    $("modes").append(b);
  }
  if($("toleranceSegments")){
    for(const btn of $("toleranceSegments").children){
      btn.onclick=()=>{
        p.tolerance=btn.dataset.tolerance;
        $("tolerance").value=p.tolerance;
        save(p);render();
      };
    }
  }
  if($("drawingOn")){
    $("drawingOn").checked=p.drawingOn!==false;
    $("drawingOn").onchange=()=>{
      p.drawingOn=$("drawingOn").checked;
      save(p);render();
    };
  }
  if($("idlePause")){
    $("idlePause").onchange=()=>{
      p.idlePauseMinutes=normalizeIdlePauseMinutes(Number($("idlePause").value));
      save(p);render();
    };
  }
  if($("taskTokenLimit")){
    $("taskTokenLimit").onchange=()=>{
      if(!showsTaskTokenLimitSetting(p)||isTaskTokenLimitBusyFlag()){
        $("taskTokenLimit").value=String(p.taskTokenLimit);
        return;
      }
      const next=normalizeTaskTokenLimit(Number($("taskTokenLimit").value));
      if(next===p.taskTokenLimit&&p.taskTokenLimitExplicit){
        $("taskTokenLimit").value=String(p.taskTokenLimit);
        return;
      }
      const prevLimit=p.taskTokenLimit, prevExplicit=p.taskTokenLimitExplicit;
      p.taskTokenLimit=next;
      p.taskTokenLimitExplicit=true;
      try{save(p);}catch{p.taskTokenLimit=prevLimit;p.taskTokenLimitExplicit=prevExplicit;}
      render();
    };
  }
  $("speech").onchange=()=>chooseSpeech($("speech").value);
  $("voiceLocal").onchange=()=>{
    p.voiceLocal=$("voiceLocal").checked;
    chooseSpeech(p.speech==="local"?p.asrModel:"");
  };
  $("useLive").onchange=()=>{
    if(official||p.provider!=="raixis"||!p.speech.startsWith("raixis"))return;
    p.speech=$("useLive").checked?"raixis-live":"raixis";
    save(p);render();
  };
  for (const b of $("uiLanguage").children){
    b.onclick=()=>{
      if(p.uiLanguage===b.dataset.lang)return;
      p.uiLanguage=b.dataset.lang;
      $("uiLanguageNote").hidden=false;
      save(p);render();
      globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
      syncUpdatePromptLanguage();
    };
  }
  function saveConfirmation(changes){
    try{
      const next={...p,...changes};
      save(next);
      Object.assign(p,next);
      $("confirmRisky").setCustomValidity("");
    }catch{
      $("confirmRisky").setCustomValidity("设置未保存，请检查本机存储后重试。");
      $("confirmRisky").reportValidity();
    }
    render();
  }
  $("confirmRisky").onchange=()=>saveConfirmation({
    confirmRisky:$("confirmRisky").checked,confirmReviewed:true,reviewPending:false
  });
  if($("externalControl")){
    $("externalControl").onchange=()=>{
      const prev=p.externalControl;
      const next=$("externalControl").checked;
      try{
        const updated={...p,externalControl:next};
        save(updated);
        Object.assign(p,updated);
        $("externalControl").setCustomValidity("");
      }catch{
        p.externalControl=prev;
        $("externalControl").checked=prev;
        $("externalControl").setCustomValidity("设置未保存，请检查本机存储后重试。");
        $("externalControl").reportValidity();
        return;
      }
      if(!next)Promise.resolve(panel("reset-brain")).catch(()=>{});
      render();
    };
  }
  $("countdownMinus").onclick=()=>{if(p.confirmTimeout>1)saveConfirmation({confirmTimeout:p.confirmTimeout-1});};
  $("countdownPlus").onclick=()=>{if(p.confirmTimeout<10)saveConfirmation({confirmTimeout:p.confirmTimeout+1});};
  $("dailyUpdates").onchange=()=>{
    p.dailyUpdates=$("dailyUpdates").checked;
    p.dailyUpdatesExplicit=true;
    save(p);
    if(p.dailyUpdates)maybeRunDailyUpdateCheck();
  };
  if($("overlayVisible")){
    $("overlayVisible").checked=!official&&!!p.overlayVisible;
    Promise.resolve(invoke("set_overlay_visible",{visible:!official&&!!p.overlayVisible})).catch(()=>{});
    $("overlayVisible").onchange=()=>{
      if(official){$("overlayVisible").checked=false;return;}
      p.overlayVisible=$("overlayVisible").checked;
      save(p);
      Promise.resolve(invoke("set_overlay_visible",{visible:p.overlayVisible})).catch(()=>{});
    };
  }
  let recordingShortcut=null, shortcutProblem=null, taskShortcutProblem=null, recLeftShift=false, recRightShift=false;
  function renderShortcutUI(previewText=""){
    const checkOpen=!official&&!continuous(p);
    const display=voiceShortcutDisplay(p.voiceShortcut);
    if($("voiceShortcutSummary"))$("voiceShortcutSummary").textContent=display+"　〉";
    const cap=$("voiceShortcutCap"), note=$("voiceShortcutNote");
    if(cap){
      cap.textContent=recordingShortcut==="voice"?(previewText||"请按键…"):display;
      cap.classList.toggle("recording",recordingShortcut==="voice");
    }
    if($("voiceShortcutClear"))$("voiceShortcutClear").hidden=!p.voiceShortcut;
    if(note){
      const shown=shortcutProblem||voiceShortcutConflict(p.voiceShortcut,checkOpen);
      note.hidden=!shown;
      note.textContent=shown?.message||"";
      note.classList.toggle("blocking",Boolean(shown?.blocking));
      note.classList.toggle("warning",Boolean(shown&&!shown.blocking));
    }
    const taskDisplay=voiceShortcutDisplay(p.taskShortcut);
    if($("taskShortcutSummary"))$("taskShortcutSummary").textContent=taskDisplay+"　〉";
    const tcap=$("taskShortcutCap"), tnote=$("taskShortcutNote");
    if(tcap){
      tcap.textContent=recordingShortcut==="task"?(previewText||"请按键…"):taskDisplay;
      tcap.classList.toggle("recording",recordingShortcut==="task");
    }
    if($("taskShortcutClear"))$("taskShortcutClear").hidden=!p.taskShortcut;
    if(tnote){
      const shown=taskShortcutProblem||voiceShortcutConflict(p.taskShortcut,checkOpen);
      tnote.hidden=!shown;
      tnote.textContent=shown?.message||"";
      tnote.classList.toggle("blocking",Boolean(shown?.blocking));
      tnote.classList.toggle("warning",Boolean(shown&&!shown.blocking));
    }
    if($("shortcutsRestoreWrap")){
      const modified=p.voiceShortcut!==DEFAULT_VOICE_SHORTCUT||p.taskShortcut!==DEFAULT_TASK_SHORTCUT;
      $("shortcutsRestoreWrap").hidden=!modified;
    }
    globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
  }
  async function applyShortcutSlot(slot,spec){
    const cmd=slot==="task"?"set_task_shortcut":"set_voice_shortcut";
    const normalized=await Promise.resolve(invoke(cmd,{spec})).catch(err=>{
      const problem={blocking:true,message:String(err||"快捷键设置失败")};
      if(slot==="task")taskShortcutProblem=problem;else shortcutProblem=problem;
      renderShortcutUI();
      return null;
    });
    if(normalized===null)return false;
    if(slot==="task")p.taskShortcut=typeof normalized==="string"?normalized:spec;
    else p.voiceShortcut=typeof normalized==="string"?normalized:spec;
    save(p);
    renderShortcutUI();
    return true;
  }
  function shortcutModifiers(e,includeEventKey=false,displayLeftShift=false){
    const mods=[];
    if(e.ctrlKey||(includeEventKey&&e.code.startsWith("Control")))mods.push("Ctrl");
    if(e.altKey||(includeEventKey&&e.code.startsWith("Alt")))mods.push("Alt");
    if(e.metaKey||(includeEventKey&&e.code.startsWith("Meta")))mods.push("Win");
    if(e.shiftKey||(includeEventKey&&e.code.startsWith("Shift"))){
      mods.push(mods.length===0&&recLeftShift&&!recRightShift?(displayLeftShift?"左 Shift":"LeftShift"):"Shift");
    }
    return mods;
  }
  function onShortcutKeyUp(e){
    if(!recordingShortcut)return;
    if(e.code==="ShiftLeft")recLeftShift=false;
    if(e.code==="ShiftRight")recRightShift=false;
    if(["ShiftLeft","ShiftRight","ControlLeft","ControlRight","AltLeft","AltRight","MetaLeft","MetaRight"].includes(e.code)){
      const mods=shortcutModifiers(e,false,true);
      renderShortcutUI(mods.length?mods.join(" + ")+" + …":"");
    }
  }
  async function onShortcutKeyDown(e){
    if(!recordingShortcut)return;
    const slot=recordingShortcut;
    e.preventDefault();
    e.stopPropagation();
    if(e.code==="ShiftLeft")recLeftShift=true;
    if(e.code==="ShiftRight")recRightShift=true;
    if(["ShiftLeft","ShiftRight","ControlLeft","ControlRight","AltLeft","AltRight","MetaLeft","MetaRight"].includes(e.code)){
      const mods=shortcutModifiers(e,true,true);
      renderShortcutUI(mods.join(" + ")+" + …");
      return;
    }
    if(e.code==="Escape"&&!e.ctrlKey&&!e.altKey&&!e.metaKey&&!e.shiftKey){
      stopShortcutRecord();
      return;
    }
    const key=codeToShortcutKey(e.code);
    if(!key){
      const err={blocking:true,message:"暂不支持该按键，请使用字母、数字、方向键或 F1–F12。"};
      if(slot==="task")taskShortcutProblem=err;else shortcutProblem=err;
      stopShortcutRecord(true);
      return;
    }
    const candidate=[...shortcutModifiers(e),key].join("+");
    const otherSlot=slot==="task"?p.voiceShortcut:p.taskShortcut;
    const conflict=(otherSlot&&candidate===otherSlot)
      ?{blocking:true,message:slot==="task"?"与「唤醒 / 暂停 / 恢复收音」快捷键冲突，请更换组合键。":"与「停止任务」快捷键冲突，请更换组合键。"}
      :voiceShortcutConflict(candidate,!official&&!continuous(p));
    if(slot==="task")taskShortcutProblem=conflict;else shortcutProblem=conflict;
    stopShortcutRecord(true);
    if(!conflict?.blocking){
      await applyShortcutSlot(slot,candidate);
    }
  }
  function stopShortcutRecord(keepProblem=false){
    if(!recordingShortcut){
      if(!keepProblem){shortcutProblem=null;taskShortcutProblem=null;}
      renderShortcutUI();
      return;
    }
    recordingShortcut=null;
    recLeftShift=recRightShift=false;
    removeEventListener("keydown",onShortcutKeyDown,true);
    removeEventListener("keyup",onShortcutKeyUp,true);
    Promise.resolve(invoke("set_voice_shortcut_suspended",{suspended:false})).catch(()=>{});
    if(!keepProblem){shortcutProblem=null;taskShortcutProblem=null;}
    renderShortcutUI();
  }
  function startShortcutRecord(slot="voice"){
    stopPreview();
    if(slot==="task")taskShortcutProblem=null;else shortcutProblem=null;
    recordingShortcut=slot;
    recLeftShift=recRightShift=false;
    Promise.resolve(invoke("set_voice_shortcut_suspended",{suspended:true})).catch(()=>{});
    addEventListener("keydown",onShortcutKeyDown,true);
    addEventListener("keyup",onShortcutKeyUp,true);
    renderShortcutUI();
  }
  if($("voiceShortcutCap")){
    syncShortcutPair(p.voiceShortcut,p.taskShortcut);
    $("voiceShortcutCap").onclick=()=>recordingShortcut==="voice"?stopShortcutRecord():startShortcutRecord("voice");
    if($("taskShortcutCap"))$("taskShortcutCap").onclick=()=>recordingShortcut==="task"?stopShortcutRecord():startShortcutRecord("task");
    if($("voiceShortcutClear"))$("voiceShortcutClear").onclick=()=>{stopShortcutRecord();shortcutProblem=null;applyShortcutSlot("voice","");};
    if($("taskShortcutClear"))$("taskShortcutClear").onclick=()=>{stopShortcutRecord();taskShortcutProblem=null;applyShortcutSlot("task","");};
    if($("shortcutsRestore"))$("shortcutsRestore").onclick=async()=>{
      stopShortcutRecord();
      shortcutProblem=null;taskShortcutProblem=null;
      const res=await syncShortcutPair(DEFAULT_VOICE_SHORTCUT,DEFAULT_TASK_SHORTCUT);
      if(res.voiceErr)shortcutProblem={blocking:true,message:String(res.voiceErr)};
      else p.voiceShortcut=res.voiceNorm;
      if(res.taskErr)taskShortcutProblem={blocking:true,message:String(res.taskErr)};
      else p.taskShortcut=res.taskNorm;
      save(p);
      renderShortcutUI();
    };
    addEventListener("blur",()=>stopShortcutRecord());
    addEventListener("pagehide",()=>stopShortcutRecord());
    listen("cancel-recording",()=>stopShortcutRecord());
    renderShortcutUI();
  }
  invoke("launch_at_login",{action:"get"}).then(on=>{if(typeof on==="boolean")$("launchAtLogin").checked=on;}).catch(()=>{});
  $("launchAtLogin").onchange=async()=>{
    const target=$("launchAtLogin").checked;
    $("launchNote").textContent="";
    try{
      const actual=await invoke("launch_at_login",{action:"set",enabled:target});
      if(typeof actual==="boolean")$("launchAtLogin").checked=actual;
    }catch(e){
      $("launchAtLogin").checked=!target;
      $("launchNote").textContent=String(e||"无法更改登录启动设置。");
    }
  };
  for (const id of ["pace","read","tolerance","speaker","micDevice","speechLanguage"]){
    const el=$(id), key=el.type==="checkbox"?"checked":"value";
    el[key]=p[id]; el.onchange=async()=>{
      voiceCtrl.stop();
      p[id]=id==="pace"?Number(el.value):el[key];
      if(id==="micDevice"){calibration.deviceChanged();listInputs();voiceCtrl.refresh(true);}
      if(id==="read")stopPreview();
      if(id==="speaker"){
        if(p.speaker==="saved"){
          if(!voiceCtrl.hasSpeaker()){
            p.speaker=prefs().speaker;
            render();
            voiceCtrl.openWizard({repair:needsRepair()});
            return;
          }else if(!voiceCtrl.isEnabled()){
            save(p);render();
            const res=await voiceCtrl.setEnabled(true);
            if(p.speaker==="saved"&&!res?.enabled){p.speaker="off";save(p);render();}
            return;
          }
        }else if(voiceCtrl.isEnabled()){
          save(p);render();
          await voiceCtrl.setEnabled(false);
          return;
        }
      }
      save(p);render();
    };
  }
  // Settings persist immediately. The setup dialog keeps a separate draft until Finish.
  function bindScope(target,which,note,reload,selection,changed){
    let version=0;
    async function refresh(){
      const n=++version, current=selection();
      current.scope="screen";
      target.replaceChildren();
      which.textContent="选择显示器";
      note.textContent="正在读取…";
      syncSetup();
      try {
        const list=await request("screens");
        if(n!==version||selection()!==current)return;
        target.add(new Option("请选择",""));
        if(!list.length){
          target.value="";
          note.textContent="没有可选屏幕，请刷新列表。";
        }else{
          list.unshift({key:"pointer",label:"开始共享时鼠标所在屏幕"});
          list.forEach(item=>{
            const opt=new Option(item.label,item.key);
            if(item.key!=="pointer")opt.dataset.i18nSkip="1";
            target.add(opt);
          });
          target.value=list.some(x=>x.key===current.target)?current.target:"";
          note.textContent=!target.value&&current.target
            ?"上次选择的屏幕已失效，请重新选择。"
            :"仅查看和操作所选的这一块屏幕，其他屏幕上的内容会被忽略。";
        }
      }catch(e){if(n===version)note.textContent=String(e);}
      syncSetup();
      globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
    }
    target.onchange=()=>{
      Object.assign(selection(),{scope:"screen",target:target.value,label:target.value==="pointer"?defaults.label:(target.value?target.selectedOptions[0].text:"")});
      changed();
    };
    reload.onclick=refresh;
    return refresh;
  }
  const refresh=bindScope($("target"),$("which"),$("scopeNote"),$("refresh"),
    ()=>p,()=>{save(p);render();});
  const refreshDraft=bindScope($("obTarget"),$("obWhich"),$("obScopeNote"),$("obRefresh"),
    ()=>draftScope,syncSetup);
  if($("sharingDetailsBtn")){
    $("sharingDetailsBtn").onclick=()=>{
      const box=$("sharingDetails");
      box.hidden=!box.hidden;
      if(!box.hidden){
        const pEl=box.querySelector("p");
        if(pEl){
          pEl.textContent=setupDisclosure().replace(/\n/g," ")+" 仅查看和操作你选定的这一块屏幕，其他屏幕上的内容与操作会被完全忽略。";
          globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
        }
      }
    };
  }
  let noteVersion=0;
  function noteButton(){
    $("noteAdd").disabled=!$("noteApp").value||!$("noteText").value.trim()||$("noteApp").disabled;
  }
  function resetNotes(){
    ++noteVersion;
    $("noteText").value=$("noteStatus").textContent="";
    $("noteList").replaceChildren();
    $("noteApp").replaceChildren();
    $("noteApp").disabled=$("noteText").disabled=true;
    noteButton();
  }
  async function notesAction(action,app,text,index){
    const n=++noteVersion,chosen=$("noteApp").value;
    $("noteApp").disabled=$("noteText").disabled=true;
    noteButton();
    for(const b of $("noteList").querySelectorAll("button"))b.disabled=true;
    try{
      const payload={action,app,text};
      if(typeof index==="number")payload.index=index;
      const {choices,notes}=await request("notes",payload);
      if(n!==noteVersion)return;
      $("noteStatus").textContent="";
      $("noteApp").replaceChildren(new Option("选择正在运行的应用",""));
      for(const name of choices)$("noteApp").add(new Option(name,name));
      if(choices.includes(chosen))$("noteApp").value=chosen;
      if(action==="add")$("noteText").value="";
      $("noteList").replaceChildren();
      for(const [name,lines] of Object.entries(notes)){
        lines.forEach((line,idx)=>{
          const row=document.createElement("div"),label=document.createElement("strong"),
            body=document.createElement("span"),edit=document.createElement("button"),
            remove=document.createElement("button");
          label.textContent=idx===0?name:"";
          label.dataset.i18nSkip="1";
          body.textContent=line;
          body.dataset.i18nSkip="1";
          edit.type="button";
          edit.className="editBtn";
          edit.textContent="编辑";
          edit.setAttribute("aria-label","编辑这条备注");
          edit.onclick=()=>{
            const input=document.createElement("input");
            input.type="text";input.maxLength=200;input.value=line;input.className="inlineEdit";
            const save=document.createElement("button"),cancel=document.createElement("button");
            save.type="button";save.textContent="保存";
            cancel.type="button";cancel.textContent="取消";
            const commit=()=>{const next=input.value.trim();if(next)notesAction("update",name,next,idx);};
            save.onclick=commit;
            cancel.onclick=()=>notesAction("read");
            input.onkeydown=ev=>{if(ev.key==="Enter"){ev.preventDefault();commit();}else if(ev.key==="Escape"){ev.preventDefault();ev.stopPropagation();notesAction("read");}};
            row.replaceChildren(label,input,save,cancel);
            globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
            input.focus();
          };
          remove.type="button";
          remove.textContent="删除";
          remove.setAttribute("aria-label","删除这条备注");
          remove.onclick=()=>{
            if(lines.length===1){
              if(remove.textContent==="确认移除全部"||remove.dataset.confirm==="1")notesAction("remove",name);
              else{remove.dataset.confirm="1";remove.textContent="确认移除全部";globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);}
            }else{
              notesAction("remove_line",name,undefined,idx);
            }
          };
          remove.onblur=()=>{delete remove.dataset.confirm;remove.textContent="删除";globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);};
          row.append(label,body,edit,remove);
          if(idx===0&&lines.length>1){
            const clearAll=document.createElement("button");
            clearAll.type="button";
            clearAll.textContent="清空全部";
            clearAll.setAttribute("aria-label","清空该应用全部备注");
            clearAll.onclick=()=>{
              if(clearAll.textContent==="确认清空全部"||clearAll.dataset.confirm==="1")notesAction("remove",name);
              else{clearAll.dataset.confirm="1";clearAll.textContent="确认清空全部";globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);}
            };
            clearAll.onblur=()=>{delete clearAll.dataset.confirm;clearAll.textContent="清空全部";globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);};
            row.append(clearAll);
          }
          $("noteList").append(row);
        });
      }
    }catch(e){
      if(n===noteVersion)$("noteStatus").textContent=String(e);
    }finally{
      if(n===noteVersion){
        $("noteApp").disabled=$("noteText").disabled=false;
        for(const b of $("noteList").querySelectorAll("button"))b.disabled=false;
        noteButton();
        globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
      }
    }
  }
  $("noteApp").onchange=$("noteText").oninput=noteButton;
  $("noteForm").onsubmit=e=>{
    e.preventDefault();
    if(!$("noteAdd").disabled)notesAction("add",$("noteApp").value,$("noteText").value.trim());
  };
  let memoryVersion=0, stored=null;
  function cancelClear(){
    $("memoryClear").textContent="清空记忆";
    $("memoryCancel").hidden=true;
    globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
  }
  function resetMemory(){
    ++memoryVersion;
    stored=null;
    $("memoryRetry").hidden=true;
    cancelClear();
    $("memoryText").value="";
    $("memoryList").replaceChildren();
    $("memoryNote").textContent="";
    $("memoryOn").checked=false;
    for(const id of ["memoryOn","memoryAdd","memoryText","memoryClear"])$(id).disabled=true;
  }
  function showMemory(value){
    stored=value;
    $("memoryOn").checked=value.enabled;
    const list=$("memoryList");
    list.replaceChildren();
    for(const [kind,label] of [["preferences","偏好"],["tasks","任务"]]){
      for(const text of value[kind]){
        const row=document.createElement("div"),tag=document.createElement("strong"),
          content=document.createElement("span"),remove=document.createElement("button");
        tag.textContent=label;
        content.textContent=text;
        content.dataset.i18nSkip="1";
        remove.type="button";
        remove.textContent="删除";
        remove.setAttribute("aria-label","删除这条"+label);
        remove.onclick=()=>memoryAction("remove",{kind,text});
        if(kind==="preferences"){
          const edit=document.createElement("button");
          edit.type="button";
          edit.className="editBtn";
          edit.textContent="编辑";
          edit.setAttribute("aria-label","编辑这条偏好");
          edit.onclick=()=>{
            const input=document.createElement("input");
            input.type="text";input.maxLength=200;input.value=text;input.className="inlineEdit";
            const save=document.createElement("button"),cancel=document.createElement("button");
            save.type="button";save.textContent="保存";
            cancel.type="button";cancel.textContent="取消";
            const commit=()=>{const next=input.value.trim();if(next)memoryAction("edit",{old_text:text,text:next});};
            save.onclick=commit;
            cancel.onclick=()=>{if(stored)showMemory(stored);};
            input.onkeydown=ev=>{if(ev.key==="Enter"){ev.preventDefault();commit();}else if(ev.key==="Escape"&&stored){ev.preventDefault();ev.stopPropagation();showMemory(stored);}};
            row.replaceChildren(tag,input,save,cancel);
            globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
            input.focus();
          };
          row.append(tag,content,edit,remove);
        }else{
          row.append(tag,content,remove);
        }
        list.append(row);
      }
    }
    if(!list.children.length)list.textContent="还没有保存的记忆。";
    $("memoryOn").disabled=$("memoryText").disabled=false;
    $("memoryAdd").disabled=!$("memoryText").value.trim();
    $("memoryClear").disabled=!list.children.length&&!value.enabled;
    globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
  }
  async function memoryAction(action,fields={}){
    const n=++memoryVersion, provider=p.provider;
    if(!isMemoryProvider(provider))return;
    cancelClear();
    $("memoryRoute").textContent="当前服务 · "+(provider==="raixis"?"星图锐识":providers[provider]);
    $("memoryRetry").hidden=true;
    $("memoryNote").textContent=action==="read"?"正在读取…":"正在保存…";
    for(const id of ["memoryOn","memoryAdd","memoryText","memoryClear"])$(id).disabled=true;
    for(const b of $("memoryList").querySelectorAll("button"))b.disabled=true;
    try{
      const value=await request("memory",{provider,action,...fields});
      if(n!==memoryVersion)return;
      if(action==="add"||action==="clear")$("memoryText").value="";
      showMemory(value);
      $("memoryNote").textContent=action==="clear"?"记忆已清空。":"";
      globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
    }catch(e){
      if(n!==memoryVersion)return;
      if(stored)$("memoryOn").checked=stored.enabled;
      $("memoryList").querySelectorAll("input").forEach(input=>input.disabled=true);
      if(!stored||!$("memoryList").children.length)$("memoryList").replaceChildren();
      $("memoryRetry").hidden=false;
      $("memoryNote").textContent=e?.message||String(e);
      globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
    }
  }
  $("memoryRetry").onclick=()=>memoryAction("read");
  $("memoryOn").onchange=()=>memoryAction("toggle",{enabled:$("memoryOn").checked});
  $("memoryText").oninput=()=>{$("memoryAdd").disabled=!$("memoryText").value.trim();};
  $("memoryForm").onsubmit=e=>{
    e.preventDefault();
    if(!$("memoryAdd").disabled)memoryAction("add",{text:$("memoryText").value});
  };
  $("memoryClear").onclick=()=>{
    if(!$("memoryCancel").hidden){memoryAction("clear");return;}
    $("memoryClear").textContent="确认清空当前服务的记忆";
    $("memoryCancel").hidden=false;
    globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
  };
  $("memoryCancel").onclick=cancelClear;
  listen("memory-changed",()=>{
    if(!$("memoryOn").closest("section").hidden)memoryAction("read");
  });
  const buttons=official?["login","whoami","logout","recharge"].map($):[];
  let accountBusy=false,accountOp=null,accountToken=0,lowCredits=false;
  try{if(localStorage.getItem(RAIXIS_AUTH_STATE_KEY)==="signing_in")localStorage.removeItem(RAIXIS_AUTH_STATE_KEY);}catch{}
  const balanceRefresh=$("balanceRefresh"),balanceError=$("balanceError");
  async function recharge(){
    if(!official)return;
    try{await request("recharge");}
    catch(e){
      $("accountNote").textContent=String(e);
      if(lowCredits){
        balanceError.textContent="未能打开充值页，请稍后重试。";
        balanceError.hidden=false;
      }
    }
  }
  async function accountAction(op){
    if(!official){
      if(op==="login"){
        try{if(localStorage.getItem(RAIXIS_AUTH_STATE_KEY)==="signing_in")localStorage.removeItem(RAIXIS_AUTH_STATE_KEY);}catch{}
      }
      return;
    }
    if(accountBusy){
      if(!(op==="login"&&accountOp==="whoami")){
        if(op==="login"&&accountOp!=="login"){
          try{if(localStorage.getItem(RAIXIS_AUTH_STATE_KEY)==="signing_in")localStorage.removeItem(RAIXIS_AUTH_STATE_KEY);}catch{}
        }
        return;
      }
    }
    const myToken=++accountToken;
    accountBusy=true;
    accountOp=op;
    balanceRefresh.disabled=true;
    voiceRouteKnown=false;
    showPendingLiveRoute();
    balanceRefresh.textContent="刷新中…";
    balanceError.hidden=true;
    $("accountBannerAction").disabled=true;
    syncSetup();
    $("cancelLogin").hidden=op!=="login";
    buttons.forEach(x=>x.disabled=true);
    $("accountNote").textContent=op==="whoami"?"正在同步账号…":op==="login"?"请在浏览器中完成登录授权…":"正在退出…";
    if(op==="login"){try{localStorage.setItem(RAIXIS_AUTH_STATE_KEY,"signing_in");}catch{}}
    try{
      const a=await request(op);
      if(myToken!==accountToken)return;
      signedIn=a.signed===true;
      try{
        if(signedIn)localStorage.setItem(RAIXIS_AUTH_STATE_KEY,"signed_in");
        else localStorage.removeItem(RAIXIS_AUTH_STATE_KEY);
      }catch{}
      lowCredits=signedIn&&(a.debt>0||a.credits<=0);
      balanceRefresh.hidden=!official||!lowCredits;
      $("accountDescription").hidden=signedIn;
      $("accountBadge").textContent=a.signed?"已登录":a.expired?"已过期":"未登录";
      $("accountEmail").hidden=!a.signed||!a.email||a.email===a.name;
      $("accountEmail").textContent=a.email||"";
      $("accountEmail").dataset.i18nSkip="1";
      voiceRouteKnown=a.signed===true&&typeof a.realtime==="boolean";
      hostedVoice=a.signed===true&&a.realtime===true;
      qwenRealtime=hostedVoice&&a.qwenRealtime===true;
      $("recharge").hidden=!a.signed||lowCredits;
      accountProfileSummary=a.signed
        ?(a.name+" · "+a.credits+" 积分")
        :(a.expired?"已过期":"未登录");

      $("profile").textContent=a.signed?a.name+" · "+a.credits+" 积分":
        a.expired?"登录已过期，请重新登录":"未登录";
      $("login").hidden=a.signed;
      $("logout").hidden=!a.signed;
      const unlock=a.onboardingUnlock;
      const eligible=a.signed&&(a.timedCredits>0||unlock?.status==="active")&&(unlock?.total_valid_calls??0)<3;
      localStorage.setItem(prefKey()+"-starters",eligible?"1":"0");
      const creditsCard=$("onboardingCreditsCard");
      if(creditsCard){
        creditsCard.replaceChildren();
        const showCredits=a.signed&&(a.timedCredits>0||unlock?.status==="active");
        creditsCard.hidden=!showCredits;
        if(showCredits){
          if(a.timedCredits>0){
            const exp=a.timedCreditsExpiresAt?(()=>{const d=new Date(a.timedCreditsExpiresAt);return Number.isNaN(d.getTime())?"":"（"+(d.getMonth()+1)+"/"+d.getDate()+" 到期）";})():"";
            const row=document.createElement("div");row.className="creditsRow";
            const strong=document.createElement("strong");strong.textContent="含 "+a.timedCredits+" 限时体验分"+exp;
            row.append(strong);creditsCard.append(row);
          }
          if(unlock&&unlock.status==="active"&&unlock.total_unlockable>0){
            const row=document.createElement("div");row.className="creditsRow";
            const left=document.createElement("strong");left.textContent="待解锁永久分 "+unlock.remaining_credits;
            const right=document.createElement("small");right.textContent="已解锁 "+unlock.unlocked_credits+"/"+unlock.total_unlockable;
            row.append(left,right);
            const bar=document.createElement("progress");
            bar.max=Math.max(1,unlock.total_unlockable);
            bar.value=Math.min(unlock.unlocked_credits,unlock.total_unlockable);
            creditsCard.append(row,bar);
            if(unlock.next_reward_credits>0){
              const hint=document.createElement("small");
              hint.textContent=unlock.next_stage===1
                ?"首次有效使用满 2 次即可解锁 +"+unlock.next_reward_credits+" 永久分"
                :"下一个使用日完成 1 次有效使用即可解锁 +"+unlock.next_reward_credits+" 永久分";
              creditsCard.append(hint);
            }
          }
        }
      }
      const lowCard=$("accountLowCreditsCard");
      if(lowCard){
        lowCard.hidden=!lowCredits;
        if(lowCredits&&$("accountLowCreditsText")){
          $("accountLowCreditsText").textContent=a.debt>0?"当前欠费 "+a.debt+" 积分":"积分余额不足";
        }
      }
      $("accountNote").textContent="";
      if(official&&!a.signed){
        $("accountBanner").hidden=false;
        $("accountBanner").classList.add("info");
        $("accountBannerText").textContent=a.expired?"锐识账号登录已过期，请重新登录":"未登录锐识账号";
        $("accountBannerAction").textContent="立即登录";
        $("accountBannerAction").onclick=()=>{page(2);accountAction("login");};
      }else if(official&&lowCredits){
        $("accountBanner").hidden=false;
        $("accountBanner").classList.remove("info");
        $("accountBannerText").textContent=a.debt>0?a.name+" · 欠费 "+a.debt+" 积分":a.name+" · 积分余额不足";
        $("accountBannerAction").textContent="立即充值";
        $("accountBannerAction").onclick=recharge;
      }else{
        $("accountBanner").hidden=true;
        $("accountBanner").classList.remove("info");
      }
      render();
    }catch(e){
      if(myToken!==accountToken)return;
      if(op==="whoami"&&lowCredits){
        // Keep the last known balance until the server confirms recovery or sign-out.
        balanceError.textContent="刷新失败，显示上次余额。请检查网络后重试。";
        balanceError.hidden=false;
      }else if(op==="whoami"){
        signedIn=false;
        accountProfileSummary="";
        $("accountBadge").textContent="未同步";
        $("accountEmail").hidden=$("recharge").hidden=true;
        $("accountBanner").hidden=true;
        hostedVoice=false;qwenRealtime=false;render();
        $("profile").textContent="账号状态暂时无法确认";
        $("login").hidden=false;
        $("logout").hidden=true;
      }
      if(op==="login"){
        try{
          if(/已取消登录/.test(String(e||"")))localStorage.removeItem(RAIXIS_AUTH_STATE_KEY);
          else localStorage.setItem(RAIXIS_AUTH_STATE_KEY,"signin_failed");
        }catch{}
      }
      $("accountNote").textContent=String(e);
    }finally{
      if(myToken===accountToken){
        accountBusy=false;
        accountOp=null;
        balanceRefresh.disabled=false;
        balanceRefresh.textContent="刷新余额";
        $("accountBannerAction").disabled=false;
        $("cancelLogin").hidden=true;
        buttons.forEach(x=>x.disabled=false);
        if(op==="login"&&signedIn)loginPending=true;
        if(!signedIn)loginPending=false;
        updateFeedbackUiVisibility?.();
        syncSetup();
        checkVoiceGuide();
        globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
      }
    }
  }
  if(official){
    buttons.filter(b=>b.id!=="recharge").forEach(b=>b.onclick=()=>accountAction(b.id));
    $("recharge").onclick=recharge;
    if($("accountLowCreditsRecharge"))$("accountLowCreditsRecharge").onclick=recharge;
    if($("accountLowCreditsRefresh"))$("accountLowCreditsRefresh").onclick=()=>accountAction("whoami");
    balanceRefresh.onclick=()=>accountAction("whoami");
    window.addEventListener("focus",()=>{
      if(lowCredits&&p.provider==="raixis")accountAction("whoami");
    });
    $("cancelLogin").onclick=()=>panel("cancel-login");
    addEventListener("storage",e=>{if(e.key==="raixisBalanceRefresh"&&p.provider==="raixis")accountAction("whoami");});
  }
  // Keys are submitted only to the native settings channel. Never store them in preferences or task requests.
  let keyBusy=false, keySaved=false, keyStatusProvider="";
  let providerRevision=0;
  function clearKey(){
    $("providerKey").value="";
    $("providerKey").oninput();
  }
  async function keyAction(op){
    const provider=p.provider, field=$("providerKey");
    if(keyBusy||!isDirect(provider))return;
    if(op==="verify"){
      const m=$("providerModel").value.trim(), u=$("providerBaseUrl").value.trim();
      if(m)p.providerModels[provider]=m; else delete p.providerModels[provider];
      if(u)p.providerBaseUrls[provider]=u; else delete p.providerBaseUrls[provider];
      save(p);
      const sealedOk=await sealEndpoints(p);
      if(!sealedOk){
        $("keyNote").textContent=endpointSealError||"自定义接口地址封签失败，请重试。";
        return;
      }
    }
    keyBusy=true;
    const data=op==="save"
      ?{key:field.value.trim()}
      :op==="verify"
      ?{model:effectiveModel(p),baseUrl:effectiveBaseUrl(p)}
      :{};
    clearKey();
    field.disabled=true;
    for(const b of $("providers").children)b.disabled=true;
    $("keyNote").textContent=op==="verify"?"等待确认并查询模型列表…":"正在读取本机设置…";
    try{
      const result=await request(provider+"_"+op,data);
      keySaved=result.saved;
      keyStatusProvider=provider;
      $("keyNote").textContent=result.status===200
        ?(result.visible?"密钥有效，模型列表中可见当前模型。尚未验证推理权限。":"连接可用，列表中未找到当前模型。请核对模型 ID 与权限。")
        :result.status?"模型列表查询失败（HTTP "+result.status+"），请检查密钥、接口地址和账号权限。"
        :keySaved?"已在本机加密保存。":(keyOptional(provider)?"未保存密钥（该服务支持留空无密钥访问）。":"尚未保存密钥。");
    }catch(e){$("keyNote").textContent=String(e);}
    finally{
      keyBusy=false;field.disabled=false;field.oninput();
      field.placeholder=keySaved
        ?"输入新密钥可替换原密钥"
        :(keyOptional(provider)?"可选：输入 API Key，无鉴权服务可留空":"粘贴你的 "+providers[provider]+" API Key");
      for(const b of $("providers").children)b.disabled=false;
      globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
    }
  }
  const sourceModels=$("sourceModels");
  if(official){
    sourceModels.remove();
  }else{
    $("raixisPanel")?.remove();
    sourceModels.replaceWith(sourceModels.content.cloneNode(true));
    const box=$("providerKey");
    box.oninput=()=>{
      const draft=!!box.value.trim();
      const typedBaseUrl=$("providerBaseUrl").value.trim();
      const canVerifyWithoutKey=keyOptional(p.provider)&&!!typedBaseUrl;
      $("keySave").disabled=keyBusy||!draft;
      $("keyVerify").disabled=keyBusy||draft||(!keySaved&&!canVerifyWithoutKey);
      $("keyRemove").disabled=keyBusy||!keySaved||draft;
      syncSetup();
    };
    listen("cancel-recording",clearKey);
    addEventListener("pagehide",clearKey);
    document.addEventListener("visibilitychange",()=>{if(document.hidden)clearKey();});
    $("keySave").onclick=()=>keyAction("save");
    $("keyVerify").onclick=()=>keyAction("verify");
    $("keyRemove").onclick=()=>keyAction("remove");
    const syncCustomField=(key,value,mapName)=>{
      const trimmed=value.trim();
      if(trimmed)p[mapName][key]=trimmed;
      else delete p[mapName][key];
      if(mapName==="providerModels"&&key==="ollama")p.ollamaModel=trimmed;
      save(p);
      if(mapName==="providerBaseUrls")void sealEndpoints(p);
      render();
    };
    $("ollamaModel").value=p.providerModels.ollama||p.ollamaModel||"";
    $("ollamaModel").onchange=()=>syncCustomField("ollama",$("ollamaModel").value,"providerModels");
    $("ollamaBaseUrl").value=p.providerBaseUrls.ollama||"";
    $("ollamaBaseUrl").onchange=()=>syncCustomField("ollama",$("ollamaBaseUrl").value,"providerBaseUrls");
    $("providerModel").onchange=()=>{if(isDirect(p.provider))syncCustomField(p.provider,$("providerModel").value,"providerModels");};
    $("providerBaseUrl").oninput=()=>box.oninput();
    $("providerBaseUrl").onchange=()=>{if(isDirect(p.provider))syncCustomField(p.provider,$("providerBaseUrl").value,"providerBaseUrls");};
    function chooseProvider(next){
      if(keyBusy||!Object.hasOwn(providers,next)||p.provider===next)return;
      keySaved=false;keyStatusProvider="";box.placeholder="";clearKey();
      p.provider=next;
      providerRevision++;
      if(p.speech!=="whisper-local")p.speech="local";
      save(p);render();
      if(isDirect(p.provider))keyAction("status");
    }
    for(const b of $("providers").children)b.onclick=()=>chooseProvider(b.dataset.provider);
  }
  const DAILY_UPDATE_INTERVAL_MS=24*60*60*1000;
  const UPDATE_LAST_CHECK_KEY="updateLastCheck";
  const RELEASE_TAG_RE=/^https:\/\/github\.com\/starixs\/StarDive\/releases\/tag\/v(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})(?:\.(0|[1-9]\d{0,5}))?$/;
  const RELEASE_VER_RE=/^(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})(?:\.(0|[1-9]\d{0,5}))?$/;
  const ALLOWED_UPDATE_URLS=new Set([
    "https://github.com/starixs/StarDive/releases",
    "https://stardive.ai/download/",
    "https://stardive.cc/download/",
    "https://www.starixs.com/news/stardive",
    "https://www.starixs.com/downloads/stardive",
  ]);
  function resolveUpdateNotesUrl(r){
    for(const raw of [r?.notes_url,r?.releases_url]){
      if(typeof raw==="string"&&(ALLOWED_UPDATE_URLS.has(raw)||RELEASE_TAG_RE.test(raw)))return raw;
    }
    if(typeof r?.version==="string"&&RELEASE_VER_RE.test(r.version)){
      return "https://github.com/starixs/StarDive/releases/tag/v"+r.version;
    }
    return "https://github.com/starixs/StarDive/releases";
  }
  let updateBusy=false, pendingInstaller=null, downloadedInstaller=null, updateNotesUrl=null;
  let latestUpdateOffer=null, dismissedUpdatePromptVersion=null, updateNoteShowsOffer=false;
  let modalUpdateOffer=null, modalUpdateStage="offer", modalBackgroundDownloading=false;
  let updatePromptOpen=false, updatePromptOpening=false, updatePromptSeq=0;
  let updatePromptOpenSeq=0, updatePromptLastSeq=0, updatePromptClosedSeq=0, modalUpdateActionSeq=0;
  let updatePromptClosePromise=Promise.resolve();
  let modalUpdateProgress=null, modalUpdateStatus="", hasAttemptedLaunchUpdateCheck=false, pendingReadyPrompt=false;
  const LAUNCH_UPDATE_DELAY_MS=2500;
  function currentAppVersionClean(){
    return ($("appVersion")?.textContent||"").replace(/（热更新）$/,"").trim();
  }
  async function loadVersion(){
    try{
      const info=await request("version_info");
      if(info?.version){
        $("appVersion").textContent=info.patch_version?info.version+"（热更新）":info.version;
        if($("startupVersionBadge"))$("startupVersionBadge").textContent="v"+info.version;
      }
    }catch{}
  }
  function isUpdatePromptVisible(){
    return updatePromptOpen||updatePromptOpening;
  }
  function isUpdatePromptLocked(){
    return modalUpdateStage==="applying"||modalUpdateStage==="installing";
  }
  function isUpdatePromptBlockedByModal(){
    return Boolean(
      setup.open
      ||$("onboardingModal")?.open
      ||$("quickGuideModal")?.open
      ||$("voiceWizardModal")?.open
      ||($("feedbackQrModal")&&!$("feedbackQrModal").hidden)
    );
  }
  // Idle hands-free listening must NOT suppress automatic update prompts; rely on Rust
  // update_prompt_busy (Running + SessionHost::is_task_executing + TrayStore.busy) rather than
  // localStorage.state ("处理中"), which stays active throughout idle live standby.
  async function isUpdatePromptBusy(){
    const active=await Promise.resolve(invoke("update_prompt_busy")).catch(()=>false);
    return active===true;
  }
  // Installing or applying a hotfix still blocks whenever any task or live voice call is active.
  async function isUpdateInstallBusy(){
    if(localStorage.getItem("state")==="处理中")return true;
    const active=await Promise.resolve(invoke("island_activity",{})).catch(()=>false);
    return active===true;
  }
  function buildUpdatePromptState(offer,stage=modalUpdateStage,{statusText=modalUpdateStatus,progress=modalUpdateProgress}={}){
    const lang=globalThis.StarDiveI18n?.resolveLang?.(p.uiLanguage)==="en"?"en":"zh-Hans";
    return {
      seq:++updatePromptSeq,
      stage,
      version:offer.version,
      current:offer.current||currentAppVersionClean()||"—",
      kind:offer.kind==="brain_patch"?"brain_patch":"installer",
      size:Number(offer.size)||0,
      official:Boolean(official),
      hasNotes:Boolean(offer.notesUrl),
      lang,
      progress:progress||null,
      statusText:statusText||"",
    };
  }
  function syncUpdatePromptWindow({offer=modalUpdateOffer,stage=modalUpdateStage,statusText,progress}={}){
    if(!offer)return Promise.resolve(false);
    modalUpdateOffer=offer;
    modalUpdateStage=stage;
    if(statusText!==undefined)modalUpdateStatus=statusText;
    if(progress!==undefined)modalUpdateProgress=progress;
    if(!updatePromptOpen&&!updatePromptOpening)return Promise.resolve(false);
    const state=buildUpdatePromptState(offer,stage,{statusText:modalUpdateStatus,progress:modalUpdateProgress});
    if(state.seq>updatePromptLastSeq)updatePromptLastSeq=state.seq;
    return Promise.resolve(invoke("sync_update_prompt",{state})).then(ok=>ok===true).catch(()=>false);
  }
  function syncUpdatePromptLanguage(){
    if(updatePromptOpen&&modalUpdateOffer)syncUpdatePromptWindow();
  }
  function defaultStatusForStage(offer,stage){
    if(stage==="applying")return "正在下载并验证签名…";
    if(stage==="downloading")return "正在下载并验证安装包 "+offer.version+"…";
    if(stage==="ready")return "StarDive "+offer.version+" 已下载并通过签名与 SHA-256 校验。点击「退出并安装」将退出助手并打开安装向导。";
    if(stage==="installing")return "正在复验签名并启动安装向导…";
    return "";
  }
  async function openUpdatePromptWindow(offer,stage="offer",{statusText="",progress=null}={}){
    if(!offer||updatePromptOpening)return false;
    updatePromptOpening=true;
    const prev={
      offer:modalUpdateOffer,
      stage:modalUpdateStage,
      status:modalUpdateStatus,
      progress:modalUpdateProgress,
      bg:modalBackgroundDownloading,
      openSeq:updatePromptOpenSeq,
      lastSeq:updatePromptLastSeq,
    };
    let openSeq=0;
    try{
      // Chain behind any in-flight close_update_prompt so an older close never races a newer show.
      await updatePromptClosePromise;
      if(stage==="offer"&&(!p.dailyUpdates||isUpdatePromptBlockedByModal()||updateBusy||downloadedInstaller||(await isUpdatePromptBusy())))return false;
      if(stage==="ready"&&(isUpdatePromptBlockedByModal()||updateBusy||(await isUpdatePromptBusy())))return false;
      const resolvedStatus=statusText||defaultStatusForStage(offer,stage);
      const resolvedProgress=progress||(stage==="ready"?{percent:100,text:"100%"}:null);
      const state=buildUpdatePromptState(offer,stage,{statusText:resolvedStatus,progress:resolvedProgress});
      openSeq=state.seq;
      // Populate modal state BEFORE show_update_prompt so fast user interactions while
      // show_update_prompt resolves see the real offer, kind, stage, and window seq.
      modalUpdateOffer=offer;
      modalUpdateStage=stage;
      modalUpdateStatus=resolvedStatus;
      modalUpdateProgress=resolvedProgress;
      modalBackgroundDownloading=false;
      updatePromptOpenSeq=openSeq;
      updatePromptLastSeq=openSeq;
      const res=await Promise.resolve(invoke("show_update_prompt",{state})).catch(()=>null);
      const shown=res===true||res?.shown===true;
      if(!shown){
        if(updatePromptOpenSeq===openSeq&&updatePromptLastSeq===openSeq&&updatePromptClosedSeq<openSeq){
          modalUpdateOffer=prev.offer;
          modalUpdateStage=prev.stage;
          modalUpdateStatus=prev.status;
          modalUpdateProgress=prev.progress;
          modalBackgroundDownloading=prev.bg;
          updatePromptOpenSeq=prev.openSeq;
          updatePromptLastSeq=prev.lastSeq;
        }
        return false;
      }
      // If the user closed/dismissed this window while show_update_prompt was resolving, do not wedge updatePromptOpen.
      if(updatePromptClosedSeq>=openSeq)return false;
      // If the user already clicked "Update now" while show_update_prompt was resolving
      // (even while suspended inside await isUpdateInstallBusy() before stage changes),
      // keep the window open instead of treating updateBusy as an external abort.
      const modalStateChanged=modalUpdateStage!==stage||modalUpdateStatus!==resolvedStatus||updatePromptLastSeq>openSeq;
      const userActedInFlight=modalUpdateActionSeq===openSeq||modalStateChanged;
      if(!userActedInFlight){
        const aborted=(stage==="offer"&&(!p.dailyUpdates||isUpdatePromptBlockedByModal()||updateBusy||downloadedInstaller))
          ||(stage==="ready"&&(isUpdatePromptBlockedByModal()||updateBusy));
        if(aborted){
          updatePromptClosedSeq=Math.max(updatePromptClosedSeq,updatePromptLastSeq);
          updatePromptClosePromise=Promise.resolve(invoke("close_update_prompt",{maxSeq:updatePromptLastSeq})).catch(()=>{});
          modalUpdateOffer=prev.offer;
          modalUpdateStage=prev.stage;
          modalUpdateStatus=prev.status;
          modalUpdateProgress=prev.progress;
          modalBackgroundDownloading=prev.bg;
          updatePromptOpenSeq=prev.openSeq;
          updatePromptLastSeq=prev.lastSeq;
          return false;
        }
      }
      updatePromptOpen=true;
      pendingReadyPrompt=false;
      if(modalStateChanged)syncUpdatePromptWindow();
      return true;
    }finally{
      updatePromptOpening=false;
    }
  }
  function dismissUpdatePrompt({closeWindow=true,markDismissed=true,force=false,closedSeq=0}={}){
    if(!updatePromptOpen&&!updatePromptOpening&&!closeWindow)return;
    if(!force&&isUpdatePromptLocked())return;
    const seq=closedSeq||updatePromptLastSeq||updatePromptOpenSeq;
    if(seq>updatePromptClosedSeq)updatePromptClosedSeq=seq;
    const fromDownloading=modalUpdateStage==="downloading";
    const canMarkDismissed=modalUpdateStage==="offer"||modalUpdateStage==="ready";
    if(fromDownloading)modalBackgroundDownloading=true;
    if(markDismissed&&canMarkDismissed&&modalUpdateOffer?.version){
      dismissedUpdatePromptVersion=modalUpdateOffer.version;
      pendingReadyPrompt=false;
    }
    updatePromptOpen=false;
    modalUpdateProgress=null;
    modalUpdateStatus="";
    if(closeWindow){
      const maxSeq=updatePromptLastSeq||updatePromptOpenSeq;
      const closeArgs=maxSeq>0?{maxSeq}:{};
      updatePromptClosePromise=Promise.resolve(invoke("close_update_prompt",closeArgs)).catch(()=>{});
    }
  }
  async function canPresentAutoUpdatePrompt(offer){
    if(!p.dailyUpdates||!offer?.version||updateBusy||downloadedInstaller)return false;
    if(dismissedUpdatePromptVersion===offer.version)return false;
    if(isUpdatePromptBlockedByModal()||isUpdatePromptVisible())return false;
    if(await isUpdatePromptBusy())return false;
    return true;
  }
  listen("update-progress",({payload})=>{
    if(!updateBusy||!payload)return;
    const pct=Math.max(0,Math.min(100,Number(payload.percent)||0));
    $("updateProgressWrap").hidden=false;
    $("updateProgress").value=pct;
    const gotMb=payload.got?(payload.got/1048576).toFixed(1):"0.0";
    const totalMb=payload.total?(payload.total/1048576).toFixed(1):"?";
    const progressText=pct+"% ("+gotMb+" / "+totalMb+" MB)";
    $("updateProgressText").textContent=progressText;
    const note="正在下载并校验安装包 "+pendingInstaller?.version+"（支持断点续传）…";
    $("updateNote").textContent=note;
    if(updatePromptOpen&&modalUpdateStage==="downloading"){
      syncUpdatePromptWindow({progress:{percent:pct,text:progressText},statusText:note});
    }
  });
  function syncUpdateNotesUI(text,busy=updateBusy){
    if($("startupUpdateNote"))$("startupUpdateNote").textContent=text||"";
    if($("brandCheckUpdate"))$("brandCheckUpdate").disabled=busy;
    if($("startupCheckUpdate"))$("startupCheckUpdate").disabled=busy;
    globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
  }
  async function runUpdateCheck({silent=false,trigger}={}){
    const effectiveTrigger=trigger||(silent?"daily":"user");
    const isSilent=effectiveTrigger!=="user";
    if(updateBusy)return;
    const priorPendingInstaller=pendingInstaller;
    updateBusy=true;
    let promptOffer=null;
    if(!isSilent){
      if(updatePromptOpen&&!isUpdatePromptLocked())dismissUpdatePrompt({closeWindow:true,markDismissed:false});
      pendingInstaller=null;
      downloadedInstaller=null;
      pendingReadyPrompt=false;
      updateNotesUrl=null;
      latestUpdateOffer=null;
      updateNoteShowsOffer=false;
      $("checkUpdate").disabled=true;
      $("applyUpdate").hidden=$("downloadUpdate").hidden=$("installUpdate").hidden=$("updateProgressWrap").hidden=true;
      if($("updateNotesLink"))$("updateNotesLink").hidden=true;
      $("updateNote").textContent="正在检查更新…";
      syncUpdateNotesUI("正在检查更新…",true);
    }
    let attemptedCheck=false;
    try{
      attemptedCheck=true;
      const r=await request("update_check");
      if(r.status==="available"&&r.kind==="brain_patch"){
        pendingInstaller=null;
        downloadedInstaller=null;
        pendingReadyPrompt=false;
        const mb=r.size?(r.size/1048576).toFixed(1):"1.0";
        $("applyUpdate").textContent="立即热更新到 "+r.version;
        $("applyUpdate").hidden=false;
        $("downloadUpdate").hidden=$("installUpdate").hidden=true;
        updateNotesUrl=resolveUpdateNotesUrl(r);
        if($("updateNotesLink"))$("updateNotesLink").hidden=!updateNotesUrl;
        $("updateNote").textContent="发现小版本更新 "+r.version+"（约 "+mb+" MB），无需重装，下次任务立即生效。";
        updateNoteShowsOffer=true;
        try{localStorage.setItem(prefKey()+"-update-note",r.version);}catch{}
        syncUpdateNotesUI("发现新版本 "+r.version,false);
        latestUpdateOffer={kind:"brain_patch",version:r.version,current:r.current||currentAppVersionClean(),size:r.size||0,notesUrl:updateNotesUrl};
        if(isSilent)promptOffer=latestUpdateOffer;
      }else if(r.status==="available"){
        const mb=r.size?(r.size/1048576).toFixed(1):"";
        pendingInstaller={version:r.version,size:r.size};
        downloadedInstaller=null;
        pendingReadyPrompt=false;
        $("downloadUpdate").textContent="下载安装包 "+r.version+(mb?"（约 "+mb+" MB）":"");
        $("downloadUpdate").hidden=false;
        $("applyUpdate").hidden=$("installUpdate").hidden=true;
        updateNotesUrl=resolveUpdateNotesUrl(r);
        if($("updateNotesLink"))$("updateNotesLink").hidden=!updateNotesUrl;
        $("updateNote").textContent="发现新版本 "+r.version+"（包含底层组件升级）。"+
          (official?"支持在客户端内断点续传下载，安装前验证数字签名。":"官方安装包需要登录锐识账号；如需继续使用自备密钥或本机模型，请更新源码后重新构建。");
        updateNoteShowsOffer=true;
        try{localStorage.setItem(prefKey()+"-update-note",r.version);}catch{}
        syncUpdateNotesUI("发现新版本 "+r.version,false);
        latestUpdateOffer={kind:"installer",version:r.version,current:r.current||currentAppVersionClean(),size:r.size||0,notesUrl:updateNotesUrl};
        if(isSilent)promptOffer=latestUpdateOffer;
      }else if(r.status==="up_to_date"){
        const hadOfferNote=updateNoteShowsOffer;
        pendingInstaller=null;
        latestUpdateOffer=null;
        dismissedUpdatePromptVersion=null;
        pendingReadyPrompt=false;
        updateNotesUrl=null;
        updateNoteShowsOffer=false;
        $("applyUpdate").hidden=$("downloadUpdate").hidden=$("installUpdate").hidden=true;
        if($("updateNotesLink"))$("updateNotesLink").hidden=true;
        try{localStorage.removeItem(prefKey()+"-update-note");}catch{}
        if(isSilent){
          if(hadOfferNote){
            $("updateNote").textContent="";
            syncUpdateNotesUI("",false);
          }
          return;
        }
        const msg="已是最新版本（"+(r.current||$("appVersion").textContent)+"）。";
        $("updateNote").textContent=msg;
        syncUpdateNotesUI(msg,false);
      }else if(!isSilent){
        updateNoteShowsOffer=false;
        const msg=r.message||"暂时没有可用更新。";
        $("updateNote").textContent=msg;
        syncUpdateNotesUI(msg,false);
      }
    }catch(e){
      if(isSilent&&priorPendingInstaller)pendingInstaller=priorPendingInstaller;
      if(!isSilent){updateNoteShowsOffer=false;$("updateNote").textContent=String(e);syncUpdateNotesUI(String(e),false);}
    }finally{
      if(attemptedCheck){try{localStorage.setItem(UPDATE_LAST_CHECK_KEY,String(Date.now()));}catch{}}
      updateBusy=false;
      if(!isSilent)$("checkUpdate").disabled=false;
      syncUpdateNotesUI($("startupUpdateNote")?.textContent||"",false);
    }
    if(promptOffer&&(await canPresentAutoUpdatePrompt(promptOffer))){
      await openUpdatePromptWindow(promptOffer,"offer");
    }
  }
  function shouldRunLaunchUpdateCheck(){
    return Boolean(p.dailyUpdates&&!hasAttemptedLaunchUpdateCheck&&!updateBusy&&!downloadedInstaller&&!isUpdatePromptBlockedByModal()&&!isUpdatePromptVisible());
  }
  function maybeRunLaunchUpdateCheck(){
    if(!shouldRunLaunchUpdateCheck())return;
    hasAttemptedLaunchUpdateCheck=true;
    runUpdateCheck({trigger:"launch"});
  }
  function shouldRunDailyUpdateCheck(now=Date.now()){
    if(!p.dailyUpdates||updateBusy||downloadedInstaller||isUpdatePromptBlockedByModal()||isUpdatePromptVisible())return false;
    let last=0;
    try{last=Number(localStorage.getItem(UPDATE_LAST_CHECK_KEY)||0);}catch{return false;}
    if(!last||!Number.isFinite(last))return true;
    return now-last>=DAILY_UPDATE_INTERVAL_MS||now<last;
  }
  function maybeRunDailyUpdateCheck(){
    if(shouldRunDailyUpdateCheck())runUpdateCheck({trigger:"daily"});
  }
  async function maybeRunIslandOpenUpdateCheck(){
    if(!p.dailyUpdates||updateBusy||isUpdatePromptBlockedByModal()||isUpdatePromptVisible())return;
    if(downloadedInstaller&&pendingReadyPrompt&&modalUpdateOffer){
      if(!(await isUpdatePromptBusy())){
        await openUpdatePromptWindow(modalUpdateOffer,"ready",{progress:{percent:100,text:"100%"}});
      }
      return;
    }
    if(downloadedInstaller)return;
    if(latestUpdateOffer){
      if(await canPresentAutoUpdatePrompt(latestUpdateOffer)){
        await openUpdatePromptWindow(latestUpdateOffer,"offer");
        return;
      }
      if(dismissedUpdatePromptVersion===latestUpdateOffer.version&&shouldRunDailyUpdateCheck()){
        runUpdateCheck({trigger:"daily"});
      }
      return;
    }
    if(!hasAttemptedLaunchUpdateCheck){
      hasAttemptedLaunchUpdateCheck=true;
      runUpdateCheck({trigger:"launch"});
      return;
    }
    if(shouldRunDailyUpdateCheck()){
      runUpdateCheck({trigger:"daily"});
    }
  }
  $("checkUpdate").onclick=()=>runUpdateCheck({trigger:"user"});
  if($("brandCheckUpdate"))$("brandCheckUpdate").onclick=()=>runUpdateCheck({trigger:"user"});
  if($("startupCheckUpdate"))$("startupCheckUpdate").onclick=()=>{page(6);runUpdateCheck({trigger:"user"});};
  if($("updateNotesLink")){
    $("updateNotesLink").onclick=()=>{
      if(updateNotesUrl)invoke("open_external",{url:updateNotesUrl}).catch(()=>{});
    };
  }
  async function applyHotfixUpdate({fromModal=false}={}){
    if(updateBusy)return;
    updateBusy=true;
    if(!fromModal&&updatePromptOpen&&!isUpdatePromptLocked())dismissUpdatePrompt({closeWindow:true,markDismissed:false});
    if(await isUpdateInstallBusy()){
      updateBusy=false;
      const msg="请先停止当前任务或通话后再更新。";
      $("updateNote").textContent=msg;
      if(fromModal)syncUpdatePromptWindow({statusText:msg});
      return;
    }
    $("checkUpdate").disabled=$("applyUpdate").disabled=true;
    $("updateNote").textContent="正在下载并验证签名…";
    syncUpdateNotesUI("正在应用热更新…",true);
    if(fromModal&&modalUpdateOffer)syncUpdatePromptWindow({stage:"applying",statusText:"正在下载并验证签名…",progress:null});
    try{
      const r=await request("update_apply");
      $("applyUpdate").hidden=true;
      latestUpdateOffer=null;
      dismissedUpdatePromptVersion=null;
      updateNoteShowsOffer=false;
      try{localStorage.removeItem(prefKey()+"-update-note");}catch{}
      const msg="已更新到 "+r.version+"，下一次任务将直接使用新版本。";
      $("updateNote").textContent=msg;
      syncUpdateNotesUI(msg,false);
      await loadVersion();
      if(fromModal&&modalUpdateOffer){
        const synced=await syncUpdatePromptWindow({offer:{...modalUpdateOffer,version:r.version},stage:"done",statusText:msg,progress:null});
        if(!synced)updatePromptOpen=false;
      }
    }catch(e){
      const msg=String(e);
      $("updateNote").textContent=msg;
      syncUpdateNotesUI(msg,false);
      if(fromModal&&modalUpdateOffer){
        const synced=await syncUpdatePromptWindow({stage:"offer",statusText:msg,progress:null});
        if(!synced)updatePromptOpen=false;
      }
    }finally{
      updateBusy=false;
      $("checkUpdate").disabled=$("applyUpdate").disabled=false;
      syncUpdateNotesUI($("startupUpdateNote")?.textContent||"",false);
    }
  }
  async function downloadInstallerUpdate({fromModal=false}={}){
    if(updateBusy||!pendingInstaller)return;
    if(!fromModal&&updatePromptOpen&&!isUpdatePromptLocked())dismissUpdatePrompt({closeWindow:true,markDismissed:false});
    updateBusy=true;
    modalBackgroundDownloading=false;
    $("checkUpdate").disabled=$("downloadUpdate").disabled=true;
    $("installUpdate").hidden=true;
    $("updateProgressWrap").hidden=false;
    $("updateProgress").value=0;
    $("updateProgressText").textContent="0%";
    const startNote="正在下载并验证安装包 "+pendingInstaller.version+"…";
    $("updateNote").textContent=startNote;
    syncUpdateNotesUI("正在下载安装包 "+pendingInstaller.version+"…",true);
    if(fromModal&&modalUpdateOffer){
      syncUpdatePromptWindow({stage:"downloading",statusText:startNote,progress:{percent:0,text:"0%"}});
    }
    let postModalAction=null;
    try{
      const r=await request("update_download",{version:pendingInstaller.version});
      const wasBg=modalBackgroundDownloading;
      modalBackgroundDownloading=false;
      downloadedInstaller=r.version;
      $("updateProgress").value=100;
      $("updateProgressText").textContent="100%";
      $("downloadUpdate").hidden=true;
      $("installUpdate").hidden=false;
      const readyMsg="StarDive "+r.version+" 已下载并通过签名与 SHA-256 校验。点击「退出并安装」将退出助手并打开安装向导。";
      $("updateNote").textContent=readyMsg;
      syncUpdateNotesUI("已下载 StarDive "+r.version+"，待安装。",false);
      if(fromModal&&modalUpdateOffer){
        const readyOffer={...modalUpdateOffer,version:r.version};
        modalUpdateOffer=readyOffer;
        modalUpdateStage="ready";
        if(wasBg||(!updatePromptOpen&&!updatePromptOpening)){
          postModalAction={offer:readyOffer,stage:"ready",statusText:readyMsg,progress:{percent:100,text:"100%"}};
        }else{
          const synced=await syncUpdatePromptWindow({offer:readyOffer,stage:"ready",statusText:readyMsg,progress:{percent:100,text:"100%"}});
          if(!synced){
            updatePromptOpen=false;
            postModalAction={offer:readyOffer,stage:"ready",statusText:readyMsg,progress:{percent:100,text:"100%"}};
          }
        }
      }
    }catch(e){
      const wasBg=modalBackgroundDownloading;
      modalBackgroundDownloading=false;
      const msg=String(e);
      $("updateProgressWrap").hidden=true;
      $("updateNote").textContent=msg;
      syncUpdateNotesUI(msg,false);
      if(fromModal&&modalUpdateOffer){
        dismissedUpdatePromptVersion=null;
        modalUpdateStage="offer";
        if(wasBg||(!updatePromptOpen&&!updatePromptOpening)){
          postModalAction={offer:modalUpdateOffer,stage:"offer",statusText:msg,progress:null};
        }else{
          const synced=await syncUpdatePromptWindow({stage:"offer",statusText:msg,progress:null});
          if(!synced){
            updatePromptOpen=false;
            postModalAction={offer:modalUpdateOffer,stage:"offer",statusText:msg,progress:null};
          }
        }
      }
    }finally{
      modalBackgroundDownloading=false;
      updateBusy=false;
      $("checkUpdate").disabled=$("downloadUpdate").disabled=false;
      syncUpdateNotesUI($("startupUpdateNote")?.textContent||"",false);
    }
    if(postModalAction){
      const opened=await openUpdatePromptWindow(postModalAction.offer,postModalAction.stage,{statusText:postModalAction.statusText,progress:postModalAction.progress});
      if(!opened&&postModalAction.stage==="ready")pendingReadyPrompt=true;
    }
  }
  async function installDownloadedUpdate({fromModal=false}={}){
    if(updateBusy||!downloadedInstaller)return;
    updateBusy=true;
    if(!fromModal&&updatePromptOpen&&!isUpdatePromptLocked())dismissUpdatePrompt({closeWindow:true,markDismissed:false});
    if(await isUpdateInstallBusy()){
      updateBusy=false;
      const msg="请先停止当前任务或通话后再安装更新。";
      $("updateNote").textContent=msg;
      if(fromModal)syncUpdatePromptWindow({statusText:msg});
      return;
    }
    $("installUpdate").disabled=true;
    const msg="正在复验签名并启动安装向导…";
    $("updateNote").textContent=msg;
    if(fromModal&&modalUpdateOffer)syncUpdatePromptWindow({stage:"installing",statusText:msg,progress:{percent:100,text:"100%"}});
    try{
      await invoke("install_update",{version:downloadedInstaller});
    }catch(e){
      const err=String(e);
      $("updateNote").textContent=err;
      updateBusy=false;
      $("installUpdate").disabled=false;
      if(fromModal&&modalUpdateOffer){
        const synced=await syncUpdatePromptWindow({stage:"ready",statusText:err,progress:{percent:100,text:"100%"}});
        if(!synced)updatePromptOpen=false;
      }
    }
  }
  $("applyUpdate").onclick=()=>applyHotfixUpdate({fromModal:false});
  $("downloadUpdate").onclick=()=>downloadInstallerUpdate({fromModal:false});
  $("installUpdate").onclick=()=>installDownloadedUpdate({fromModal:false});
  listen("update-prompt-action",({payload})=>{
    const action=payload?.action;
    if(action==="notes"){
      const url=modalUpdateOffer?.notesUrl||updateNotesUrl;
      if(url)invoke("open_external",{url}).catch(()=>{});
      return;
    }
    if(action==="later"){
      dismissUpdatePrompt({closeWindow:true,markDismissed:true});
      return;
    }
    if(action==="primary"){
      if(isUpdatePromptLocked()||modalUpdateStage==="downloading")return;
      if(modalUpdateStage==="done"){dismissUpdatePrompt({closeWindow:true,markDismissed:false});return;}
      modalUpdateActionSeq=updatePromptOpenSeq;
      if(modalUpdateStage==="ready"){installDownloadedUpdate({fromModal:true});return;}
      if(modalUpdateOffer?.kind==="brain_patch"){applyHotfixUpdate({fromModal:true});return;}
      downloadInstallerUpdate({fromModal:true});
    }
  });
  listen("update-prompt-closed",({payload})=>{
    const seq=Number(payload?.seq)||0;
    if(seq>0&&seq<updatePromptOpenSeq)return;
    dismissUpdatePrompt({closeWindow:false,markDismissed:true,force:true,closedSeq:seq});
  });
  listen("island-opened",()=>{
    maybeRunIslandOpenUpdateCheck();
  });
  $("linkProject").onclick=()=>invoke("open_external",{url:"https://github.com/starixs/StarDive"}).catch(()=>{});
  $("linkLicense").onclick=()=>invoke("open_external",{url:"https://github.com/starixs/StarDive/blob/main/NOTICE.md"}).catch(()=>{});
  $("linkOfficialSite").onclick=()=>invoke("open_external",{url:"https://www.raixis.com"}).catch(()=>{});
  $("linkOfficialNotice").onclick=()=>invoke("open_external",{url:"https://github.com/starixs/StarDive/blob/main/NOTICE.md"}).catch(()=>{});
  function buildGitHubIssueUrl(){
    // Exact URL allowlisted by native main.rs:is_allowed_external_url.
    return "https://github.com/starixs/StarDive/issues/new?template=bug_report.yml";
  }
  $("linkFeedbackIssue").onclick=()=>invoke("open_external",{url:buildGitHubIssueUrl()}).catch(()=>{});
  if($("linkFeatureRequest"))$("linkFeatureRequest").onclick=()=>invoke("open_external",{url:"https://github.com/starixs/StarDive/issues/new?template=feature_request.yml"}).catch(()=>{});
  if($("linkSecurityAdvisory"))$("linkSecurityAdvisory").onclick=()=>invoke("open_external",{url:"https://github.com/starixs/StarDive/security/advisories/new"}).catch(()=>{});
  let feedbackQrSynced=false, feedbackQrBusy=false, ossPrivateFeedbackOpen=false;
  function setFeedbackQrStatus(text){
    $("feedbackQrStatus").textContent=text;
    $("feedbackQrModalStatus").textContent=text;
    globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
  }
  function updateFeedbackUiVisibility(){
    $("openWeChatQr").hidden=!official;
    $("officialFeedbackCard").hidden=!official;
    const showPrivateForm=official||(!official&&signedIn&&ossPrivateFeedbackOpen);
    if($("officialFeedbackFormWrap"))$("officialFeedbackFormWrap").hidden=!showPrivateForm;
    if($("fbAuthNote"))$("fbAuthNote").hidden=!official||signedIn;
    if($("fbSubmit"))$("fbSubmit").disabled=showPrivateForm&&!signedIn;
    $("ossFeedbackCard").hidden=official;
    if($("openOssPrivateFeedback"))$("openOssPrivateFeedback").hidden=official||!signedIn;
    if(!official)$("feedbackQrModal").hidden=true;
  }
  if($("openOssPrivateFeedback")){
    $("openOssPrivateFeedback").onclick=()=>{
      ossPrivateFeedbackOpen=!ossPrivateFeedbackOpen;
      updateFeedbackUiVisibility();
      if(ossPrivateFeedbackOpen)$("fbTitle")?.focus();
    };
  }
  if($("fbSubmit")){
    let fbBusy=false;
    $("fbSubmit").onclick=async()=>{
      if((!official&&!signedIn)||fbBusy)return;
      if(!signedIn){$("fbStatus").textContent="请先登录锐识账号后再提交应用内反馈。";globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);return;}
      const title=$("fbTitle").value.trim();
      const description=$("fbDescription").value.trim();
      if(!title){$("fbStatus").textContent="请填写反馈标题";globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);return;}
      if(!description){$("fbStatus").textContent="请填写详细说明";globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);return;}
      fbBusy=true;
      $("fbSubmit").disabled=true;
      if($("fbReceipt"))$("fbReceipt").hidden=true;
      $("fbStatus").textContent="正在提交反馈…";
      globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
      try{
        const locale=globalThis.StarDiveI18n?.resolveLang?.(p.uiLanguage)==="en"?"en":"zh";
        const includeDiagnostics=Boolean($("fbIncludeDiag")?.checked);
        let actualResult="";
        if(includeDiagnostics){
          const diag=await request("diagnostic_report",await diagnosticPayload()).catch(()=>null);
          if(diag?.report)actualResult=diag.report;
        }
        const res=await request("feedback_submit",{
          category:$("fbCategory").value||"functional",
          title,
          description,
          actualResult,
          includeDiagnostics,
          email:$("fbEmail").value.trim(),
          pageUrl:"stardive://windows/settings",
          userAgent:navigator.userAgent||"",
          locale,
        });
        $("fbTitle").value="";
        $("fbDescription").value="";
        if($("fbIncludeDiag"))$("fbIncludeDiag").checked=false;
        const ticketId=res?.ticket_id||res?.id||"";
        $("fbStatus").textContent=ticketId?"反馈已提交（编号 "+ticketId+"），感谢你的反馈！":"反馈已提交，感谢你的反馈！";
        if($("fbReceipt")&&ticketId){
          $("fbReceipt").hidden=false;
          $("fbReceipt").textContent="✓ 反馈已受理 · 工单编号 "+ticketId;
        }
      }catch(e){
        $("fbStatus").textContent=String(e);
      }finally{
        fbBusy=false;
        updateFeedbackUiVisibility();
        globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
      }
    };
  }
  async function syncFeedbackQr(force){
    if(!official||feedbackQrBusy)return;
    if(feedbackQrSynced&&!force)return;
    feedbackQrBusy=true;
    $("refreshFeedbackQr").disabled=$("refreshFeedbackQrModal").disabled=true;
    if(force)setFeedbackQrStatus("正在同步最新群码…");
    try{
      const r=await request("feedback_qr",{remote:true});
      if(r?.dataUrl&&/^data:image\/(png|jpeg|webp);base64,/.test(r.dataUrl)){
        $("feedbackQrImg").src=r.dataUrl;
        $("feedbackQrModalImg").src=r.dataUrl;
      }
      if(r?.source==="remote"){
        feedbackQrSynced=true;
        setFeedbackQrStatus("已同步云端最新群码");
      }else if(r?.source==="cache"){
        feedbackQrSynced=true;
        setFeedbackQrStatus(force?"网络暂不可用，当前显示本地缓存群码":"当前显示本地缓存群码");
      }else if(force){
        setFeedbackQrStatus("网络暂不可用，当前显示内置群码");
      }else{
        setFeedbackQrStatus("");
      }
    }catch{
      if(force)setFeedbackQrStatus("刷新失败，当前显示内置群码");
    }finally{
      feedbackQrBusy=false;
      $("refreshFeedbackQr").disabled=$("refreshFeedbackQrModal").disabled=false;
    }
  }
  function openFeedbackQrModal(){
    if(!official)return;
    $("feedbackQrModal").hidden=false;
    syncFeedbackQr(false);
  }
  function closeFeedbackQrModal(){
    $("feedbackQrModal").hidden=true;
  }
  $("openWeChatQr").onclick=openFeedbackQrModal;
  $("feedbackQrBox").onclick=openFeedbackQrModal;
  $("zoomFeedbackQr").onclick=openFeedbackQrModal;
  $("closeFeedbackQrModal").onclick=closeFeedbackQrModal;
  $("feedbackQrModal").onclick=e=>{if(e.target===$("feedbackQrModal"))closeFeedbackQrModal();};
  $("refreshFeedbackQr").onclick=()=>syncFeedbackQr(true);
  $("refreshFeedbackQrModal").onclick=()=>syncFeedbackQr(true);
  document.addEventListener("keydown",e=>{
    if(e.key==="Escape"&&!$("feedbackQrModal").hidden){
      e.preventDefault();
      e.stopPropagation();
      closeFeedbackQrModal();
    }
  });
  updateFeedbackUiVisibility();
  async function diagnosticPayload(){
    // The history tab may retain an older list after an error. Only report this request's snapshot.
    const version=historyVersion, listed=historyItems;
    let latest=null;
    try{
      const hr=await request("history",{action:"list"});
      if(Array.isArray(hr?.items))latest=hr.items[0];
    }catch{}
    const provider=p.provider, revision=providerRevision;
    if(!official&&isDirect(provider)&&keyStatusProvider!==provider){
      try{
        const kr=await request(provider+"_status",{});
        // A later panel result owns its provider's status, including after selecting it again.
        if(revision===providerRevision&&provider===p.provider&&!keyBusy&&
           keyStatusProvider!==provider&&typeof kr?.saved==="boolean"){
          keySaved=kr.saved;
          keyStatusProvider=provider;
        }
      }catch{}
    }
    if(version!==historyVersion||listed!==historyItems)latest=null;
    const modelKey=!isDirect(p.provider)?"not-needed":keyStatusProvider!==p.provider?"none":
      keySaved?"saved":keyOptional(p.provider)?"not-needed":"missing";
    return {
      mode:p.mode,
      provider:p.provider,
      model:effectiveModel(p),
      modelKey,
      scope:p.scope,
      speech:p.speech,
      confirmRisky:p.confirmRisky,
      lastTask:latest?{
        state:latest.status,
        mode:latest.mode,
        steps:Array.isArray(latest.steps)?latest.steps.length:0,
        seconds:Number(((latest.durationMs||0)/1000).toFixed(1)),
      }:null,
    };
  }
  $("diagDetailsBtn").onclick=()=>{$("diagDetails").hidden=!$("diagDetails").hidden;};
  $("copyDiagnostic").onclick=async()=>{
    $("diagNote").textContent="正在生成诊断报告…";
    globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
    try{
      const r=await request("diagnostic_report",await diagnosticPayload());
      let copied=false;
      if(navigator.clipboard?.writeText){
        try{await navigator.clipboard.writeText(r.report);copied=true;}catch{}
      }
      if(!copied)await invoke("copy_clipboard_text",{text:r.report});
      $("diagNote").textContent="已复制诊断报告（不含密钥、正文和截图）。";
    }catch(e){$("diagNote").textContent=String(e);}
    globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
  };
  listen("copy-diagnostic",async()=>{
    try{
      const r=await request("diagnostic_report",await diagnosticPayload());
      if(r?.report)await invoke("copy_clipboard_text",{text:r.report});
    }catch{}
  });
  let historyItems=[], historySelected=null, historyError="", historyVersion=0, historyLoaded=false;
  function historyGroup(ts){
    const d=new Date(ts), now=new Date();
    const start=new Date(now.getFullYear(),now.getMonth(),now.getDate()).getTime();
    if(d.getTime()>=start)return "今天";
    if(d.getTime()>=start-86400000)return "昨天";
    return "更早";
  }
  function renderHistory(){
    const q=$("historySearch").value.trim().toLowerCase();
    const visible=q?historyItems.filter(it=>[it.title,it.result,it.scope].some(v=>String(v||"").toLowerCase().includes(q))):historyItems;
    const done=visible.filter(it=>it.status==="done").length;
    $("historyStats").textContent=historyError?historyError:visible.length?"共 "+visible.length+" 条记录（已完成 "+done+" 条）":"暂无匹配的任务记录";
    const list=$("historyList");
    list.replaceChildren();
    if(!visible.length){
      if(historyError){$("historyDetail").textContent="请在恢复访问后刷新。";return;}
      if(q&&historyItems.length){
        $("historyDetail").replaceChildren(Object.assign(document.createElement("p"),{className:"mutedNote",textContent:"没有找到匹配的任务记录，试试更换关键词。"}));
        globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
        return;
      }
      const wakeTip=p.voiceShortcut?("按 "+voiceShortcutDisplay(p.voiceShortcut)+" 唤起小岛开始任务。"):"唤起 Agent Island 后即可开始任务。";
      $("historyDetail").replaceChildren(Object.assign(document.createElement("p"),{className:"mutedNote",textContent:"还没有任务记录。"+wakeTip}));
      globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
      return;
    }
    if(!visible.some(it=>it.id===historySelected))historySelected=visible[0].id;
    let lastGroup="";
    for(const item of visible){
      const g=historyGroup(item.startedAt||Date.now());
      if(g!==lastGroup){
        const gh=document.createElement("div");gh.className="historyGroup";gh.textContent=g;list.append(gh);lastGroup=g;
      }
      const btn=document.createElement("button");
      btn.type="button";btn.className="historyItem"+(item.id===historySelected?" active":"");
      const st={done:"已完成",needs_input:"等你回答",stopped:"已停止",error:"未完成"}[item.status]||item.status;
      const t=new Date(item.startedAt||Date.now()).toLocaleTimeString([],{hour:"2-digit",minute:"2-digit"});
      const strong=document.createElement("strong");strong.textContent=item.title;strong.dataset.i18nSkip="1";
      const meta=document.createElement("span");meta.textContent=t+" · "+st+" · "+(names[item.mode]||item.mode);
      btn.append(strong,meta);
      btn.onclick=()=>{historySelected=item.id;renderHistory();};
      list.append(btn);
    }
    const sel=visible.find(it=>it.id===historySelected)||visible[0];
    const st={done:"已完成",needs_input:"等你回答",stopped:"已停止",error:"未完成"}[sel.status]||sel.status;
    const dur=sel.durationMs?(sel.durationMs/1000).toFixed(1)+"s":"—";
    const detail=$("historyDetail");
    detail.replaceChildren();
    const head=document.createElement("div");head.className="historyDetailHead";
    const b1=document.createElement("span");b1.className="badge";b1.textContent=st;
    const b2=document.createElement("span");b2.className="badge muted";b2.textContent=names[sel.mode]||sel.mode;
    const tm=document.createElement("span");tm.className="mono";tm.textContent=new Date(sel.startedAt||Date.now()).toLocaleString()+" · 耗时 "+dur;
    head.append(b1,b2,tm);
    const title=document.createElement("strong");title.textContent=sel.title;title.dataset.i18nSkip="1";
    const resBox=document.createElement("div");resBox.className="historyResult";resBox.textContent=sel.result||"（无文本回复）";
    if(sel.result)resBox.dataset.i18nSkip="1";
    const foot=document.createElement("div");foot.className="inlineActions";
    const copyBtn=document.createElement("button");copyBtn.type="button";copyBtn.className="regular";copyBtn.textContent="复制结果";
    copyBtn.onclick=async()=>{
      const payload=sel.result||sel.title;
      try{
        let copied=false;
        if(navigator.clipboard?.writeText){
          try{await navigator.clipboard.writeText(payload);copied=true;}catch{}
        }
        if(!copied)await invoke("copy_clipboard_text",{text:payload});
        copyBtn.textContent=globalThis.StarDiveI18n?.t?.("已复制","Copied",p.uiLanguage)||"已复制";
        setTimeout(()=>{copyBtn.textContent=globalThis.StarDiveI18n?.t?.("复制结果","Copy Result",p.uiLanguage)||"复制结果";},1500);
      }catch{
        copyBtn.textContent=globalThis.StarDiveI18n?.t?.("复制失败","Copy Failed",p.uiLanguage)||"复制失败";
        setTimeout(()=>{copyBtn.textContent=globalThis.StarDiveI18n?.t?.("复制结果","Copy Result",p.uiLanguage)||"复制结果";},1500);
      }
    };
    foot.append(copyBtn);
    const fbBtn=document.createElement("button");fbBtn.type="button";fbBtn.className="regular";fbBtn.textContent="反馈此任务";
    fbBtn.onclick=()=>{
      // Privacy parity with macOS: never prefill raw user task prompt or answer text.
      const stepCount=Array.isArray(sel.steps)?sel.steps.length:0;
      const modeLabel=names[sel.mode]||sel.mode||"前台";
      const coarseTitle="任务反馈（"+modeLabel+"，"+stepCount+" 步）";
      if(official&&$("fbTitle")&&$("fbDescription")){
        $("fbTitle").value=coarseTitle;
        $("fbDescription").value="";
        page(6);
        $("fbDescription").focus();
      }else{
        invoke("open_external",{url:buildGitHubIssueUrl(coarseTitle)}).catch(()=>{});
      }
    };
    foot.append(fbBtn);
    const scopeTag=document.createElement("span");scopeTag.className="mutedNote";scopeTag.textContent="范围："+(sel.scope||"—")+" · 服务："+(sel.provider==="raixis"?"星图锐识":providers[sel.provider]||sel.provider||"—");
    foot.append(scopeTag);
    detail.append(head,title,resBox);
    if(Array.isArray(sel.approvals)&&sel.approvals.length){
      const apprWrap=document.createElement("div");apprWrap.className="historyApprovals";
      for(const a of sel.approvals){
        const badge=document.createElement("span");
        badge.className="badge "+(a.approved?"ok":"muted");
        badge.textContent=(a.approved?"已批准：":"已拒绝：")+String(a.summary||"敏感操作");
        apprWrap.append(badge);
      }
      detail.append(apprWrap);
    }
    if(Array.isArray(sel.steps)&&sel.steps.length){
      const details=document.createElement("details");details.className="historySteps";
      const sum=document.createElement("summary");sum.textContent="执行步骤（"+sel.steps.length+"）";
      const ol=document.createElement("ol");ol.dataset.i18nSkip="1";
      for(const step of sel.steps){
        const li=document.createElement("li");
        if(step&&typeof step==="object"){
          const act=String(step.action||step.text||"执行操作");
          li.textContent=step.ok===false||step.status==="failed"?"失败 · "+act:act;
        }else{
          li.textContent=String(step);
        }
        ol.append(li);
      }
      details.append(sum,ol);
      detail.append(details);
    }
    detail.append(foot);
    globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
  }
  $("historyList").addEventListener("keydown",e=>{
    if(e.key!=="ArrowDown"&&e.key!=="ArrowUp")return;
    const btns=[...$("historyList").querySelectorAll(".historyItem")];
    if(!btns.length)return;
    e.preventDefault();
    const curIdx=btns.findIndex(b=>b.classList.contains("active"));
    const nextIdx=e.key==="ArrowDown"
      ?Math.min(btns.length-1,(curIdx<0?0:curIdx+1))
      :Math.max(0,(curIdx<0?0:curIdx-1));
    btns[nextIdx]?.click();
    $("historyList").querySelector(".historyItem.active")?.focus({preventScroll:false});
  });
  async function loadHistory(action="list"){
    const version=++historyVersion;
    $("historyClear").disabled=$("historyRefresh").disabled=true;
    $("historyCancel").hidden=true;
    $("historyClear").textContent="清空";
    try{
      const r=await request("history",{action});
      if(version!==historyVersion)return;
      if(!Array.isArray(r?.items))throw Error("无法读取任务记录，请刷新。");
      historyItems=r.items;
      historyLoaded=true;
      historyError="";
      if(action==="clear")historySelected=null;
    }catch(e){
      if(version!==historyVersion)return;
      historyError=(e?.message||String(e))||"无法读取任务记录，请刷新。";
    }
    $("historyRefresh").disabled=false;
    $("historyClear").disabled=!!historyError||!historyItems.length;
    renderHistory();
  }
  $("historySearch").oninput=renderHistory;
  $("historyRefresh").onclick=()=>loadHistory();
  $("historyCancel").onclick=()=>{
    $("historyCancel").hidden=true;
    $("historyClear").textContent="清空";
    globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
  };
  $("historyClear").onclick=async()=>{
    if($("historyCancel").hidden){
      $("historyCancel").hidden=false;
      $("historyClear").textContent="确认清空全部";
      globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
      return;
    }
    await loadHistory("clear");
  };
  listen("storage-warning",({payload})=>{$("service").textContent=payload;});
  function setupModelHint(){
    if(!p.provider)return "请选择模型服务";
    if(p.provider==="raixis")return accountBusy?"正在同步账号…":signedIn?"":"请先登录锐识账号";
    if(p.provider==="fake")return "";
    if(keyBusy)return "正在检查模型设置…";
    if($("providerKey").value.trim())return "请先保存或清空密钥";
    if(!effectiveModel(p))return "请输入模型 ID";
    if(keyOptional(p.provider)&&!effectiveBaseUrl(p))return "请填写接口地址";
    if(effectiveBaseUrl(p)&&!setupHost())return "请检查接口地址";
    if(isDirect(p.provider)&&!keyOptional(p.provider)&&!keySaved)return "请先保存密钥";
    return "";
  }
  function setupHost(){
    // Never show userinfo, query parameters or paths in the consent summary.
    try{
      const url=new URL(effectiveBaseUrl(p));
      return ["http:","https:"].includes(url.protocol)?url.host:"";
    }catch{return "";}
  }
  function setupDisclosure(){
    const local=(p.provider==="ollama"&&!effectiveBaseUrl(p))||p.provider==="fake";
    let recipient=p.provider==="raixis"?"星图锐识":providers[p.provider]||"所选服务";
    if(effectiveBaseUrl(p)){
      recipient=(p.provider==="ollama"?"Ollama":recipient)+"（"+(setupHost()||"请核对接口地址")+"）";
    }
    const task=p.provider==="fake"?"本地演示模式不发送画面、指令或音频至云端。":local?"本机 Ollama 处理指令、共享画面和控件信息。":
      "提交任务后，指令、共享画面和控件信息将发送给"+recipient+"。";
    let voice="语音在本机转写，转写文字随指令提交。";
    if(pendingLiveRoute()){
      voice=pendingLiveNotice();
    }else if(p.speech==="raixis-live"){
      voice=hostedVoice
        ?routeText("开启连续语音并说话后，锐识会将麦克风音频和所选画面转发给"+(qwenRealtime?"千问":"豆包")+"，按积分计费。",
          "When you speak in live voice, Raixis forwards microphone audio and the selected screen to "+(qwenRealtime?"Qwen":"Doubao")+". Credits apply.")
        :routeText("开启连续语音后，锐识按句处理录音，可能消耗锐识积分。","In live voice, Raixis processes recordings one utterance at a time. Credits may apply.");
      if(hostedVoice&&!qwenRealtime)voice+=routeText("豆包可能收到开口前最多半秒的声音。"," Doubao may receive up to half a second of audio before you speak.");
    }else if(p.speech==="raixis"){
      voice="开启语音后，录音将发送给锐识，按积分计费。";
    }
    const notice=official?routeText(task,"Your commands, the selected screen and control information will be sent to Raixis."):task;
    return notice+"\n"+voice;
  }
  function syncSetup(){
    if(!setup.open)return;
    const isAgent=obStepIdx===0, isSharing=obStepIdx===1, isGuide=obStepIdx===2;
    const welcome=official&&!signedIn&&!permissionsOnly;
    if(official){
      $("accountTitle").textContent=welcome?"看屏、听懂、帮你操作桌面":"星图锐识账号";
      $("accountIntro").hidden=$("accountHighlights").hidden=!welcome;
      $("accountDescription").hidden=welcome||signedIn;
    }
    if($("obKeys"))$("obKeys").hidden=!official||welcome;
    if($("obFoot"))$("obFoot").hidden=isAgent&&welcome;
    const issue=permissionsOnly?"":setupModelHint();
    $("obNext").hidden=isAgent&&welcome;
    $("obNext").disabled=!!issue||((isSharing||isGuide)&&!$("obTarget").value);
    $("obHint").textContent=((isSharing||isGuide)&&issue?"请返回检查账号或模型设置":issue)||((isSharing||isGuide)&&!$("obTarget").value?"请选择要共享的屏幕":"");
    if(isGuide){
      globalThis.StarDiveGuide?.render?.($("obGuide"),quickGuideInput());
      if(!$("obNext").disabled)$("obHint").textContent="随时可从托盘菜单或小岛菜单重新查看";
    }else if(isSharing){
      $("obControl").textContent=p.mode==="drive"?"前台使用真实键鼠，移动鼠标即可接管。":"仅在所选屏幕内后台操作，不切换前台焦点。";
      $("obDisclosure").textContent=setupDisclosure();
      if(!$("obNext").disabled)$("obHint").textContent="连按两次 Esc 可停止任务并关麦";
    }else if(welcome){
      $("obHint").textContent="在浏览器中完成登录。设置期间不共享画面。";
    }else if(!issue){
      $("obHint").textContent="下一步，选择共享范围与系统权限";
    }
    globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
  }
  function setupStep(step){
    obStepIdx=typeof step==="number"?step:(step?1:0);
    setup.dataset.step=String(obStepIdx);
    const headings=[official?"登录锐识账号":"模型与接入方式","权限与共享范围","使用指南"];
    $("obHeading").textContent=headings[obStepIdx]||headings[0];
    $("obModel").hidden=obStepIdx!==0;
    $("obSharing").hidden=obStepIdx!==1;
    $("obGuide").hidden=obStepIdx!==2;
    $("obKeys").hidden=!official||(official&&!signedIn&&!permissionsOnly);
    $("obVoiceKey").hidden=!p.voiceShortcut||!continuous(p);
    $("obVoiceCap").textContent=voiceShortcutDisplay(p.voiceShortcut);
    if($("obTaskCap"))$("obTaskCap").textContent=voiceShortcutDisplay(p.taskShortcut);
    $("obFirstLabel").textContent=official?"登录":"模型";
    $("obStepTag").hidden=permissionsOnly;
    [...$("obStepTag").children].forEach((el,i)=>{
      const stepNum=i/2;
      if(i%2!==0)return;
      const badge=el.querySelector("b");
      if(stepNum===obStepIdx){
        el.setAttribute("aria-current","step");
        el.removeAttribute("data-done");
        if(badge)badge.textContent=String(stepNum+1);
      }else if(stepNum<obStepIdx){
        el.removeAttribute("aria-current");
        el.setAttribute("data-done","true");
        if(badge)badge.textContent="✓";
      }else{
        el.removeAttribute("aria-current");
        el.removeAttribute("data-done");
        if(badge)badge.textContent=String(stepNum+1);
      }
    });
    $("obBack").hidden=obStepIdx===0||permissionsOnly;
    $("obNext").textContent=obStepIdx===2
      ?"开始使用　✓"
      :obStepIdx===1
      ?(permissionsOnly?"保存范围":official?"继续　→":"同意并继续　→")
      :"继续　→";
    if(obStepIdx===1)refreshDraft();
    else if(obStepIdx===0&&isDirect(p.provider))keyAction("status");
    syncSetup();
    $("obBody").scrollTop=0;
    $("obHeading").focus();
  }
  function openSetup(onlyScope){
    stopShortcutRecord?.();
    if(quickGuide?.open)quickGuide.close();
    permissionsOnly=onlyScope;
    draftScope={scope:"screen",target:p.target,label:p.label};
    if(!onlyScope)$("obConnection").append($("modelControls"));
    setup.showModal();
    setupStep(onlyScope?1:0);
  }
  function closeSetup(){
    setup.close();
    if(!permissionsOnly){
      if(!official)clearKey();
      $("modelHome").append($("modelControls"));
      if(official){
        $("accountTitle").textContent="星图锐识账号";
        $("accountIntro").hidden=$("accountHighlights").hidden=true;
        $("accountDescription").hidden=signedIn;
      }
    }
    draftScope=null;
    localStorage.setItem(setupSeen,"1");
    render();
    if(needsRepair()&&!prompted)checkVoiceGuide();
  }
  function openQuickGuide(){
    if(!quickGuide)return;
    stopShortcutRecord?.();
    voiceCtrl.stop();
    if($("qgShortcuts"))$("qgShortcuts").hidden=setup.open;
    globalThis.StarDiveGuide?.render?.($("qgBody"),quickGuideInput());
    globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
    if(!quickGuide.open)quickGuide.showModal();
    $("qgBody").scrollTop=0;
    $("qgHeading").focus();
  }
  function closeQuickGuide(){
    if(quickGuide?.open)quickGuide.close();
  }
  if($("qgClose"))$("qgClose").onclick=closeQuickGuide;
  if($("qgCloseX"))$("qgCloseX").onclick=closeQuickGuide;
  if($("qgShortcuts"))$("qgShortcuts").onclick=()=>{closeQuickGuide();page(1);};
  if(quickGuide){
    quickGuide.oncancel=e=>{e.preventDefault();closeQuickGuide();};
    quickGuide.addEventListener("keydown",e=>{
      if(e.key==="Enter"&&!e.isComposing&&document.activeElement!==$("qgShortcuts")){
        e.preventDefault();closeQuickGuide();
      }
    });
  }
  if($("openGuideFromAbout"))$("openGuideFromAbout").onclick=openQuickGuide;
  if($("openGuideFromShortcuts"))$("openGuideFromShortcuts").onclick=openQuickGuide;
  $("obNext").onclick=async()=>{
    if(obStepIdx===0){
      setupStep(1);
      return;
    }
    if(!$("obTarget").value||$("obTarget").value!==draftScope.target)return;
    if(obStepIdx===1&&!permissionsOnly){
      setupStep(2);
      return;
    }
    Object.assign(p,draftScope,{label:$("obTarget").value==="pointer"?defaults.label:$("obTarget").selectedOptions[0].text});
    const guide=firstRun&&!permissionsOnly;
    if(guide)firstRun=false;
    save(p);
    if(!official)await sealEndpoints(p);
    closeSetup();render();
    if(guide){
      panel("setup-complete").catch(()=>{$("service").textContent="按 Ctrl + Shift + Space 打开指令框";});
    }else if(!permissionsOnly){
      panel("wake-island").catch(()=>{});
    }
    if(signedIn&&p.provider==="raixis")request("funnel",{stage:"share_selected",provider:p.provider,mode:p.mode}).catch(()=>{});
  };
  $("obBack").onclick=()=>setupStep(Math.max(0,obStepIdx-1));
  $("obClose").onclick=closeSetup;
  setup.addEventListener("keydown",e=>{
    if(e.key==="Escape"&&!e.isComposing&&!$("obBack").hidden){
      e.preventDefault();
      e.stopPropagation();
      setupStep(Math.max(0,obStepIdx-1));
    }else if(e.key==="Enter"&&!e.isComposing&&!$("obNext").hidden&&!$("obNext").disabled
      &&!["INPUT","SELECT","TEXTAREA","BUTTON"].includes(document.activeElement?.tagName||"")){
      e.preventDefault();
      $("obNext").click();
    }
  });
  setup.oncancel=e=>{
    e.preventDefault();
    if($("obBack").hidden)closeSetup();else setupStep(Math.max(0,obStepIdx-1));
  };
  $("openOnboarding").onclick=()=>openSetup(false);
  $("showPermissions").onclick=()=>openSetup(true);
  $("open").onclick=()=>{panel("hide");panel("input");};
  $("sideQuit").onclick=()=>panel("quit");
  $("sideFeedback").onclick=()=>{
    if(quickGuide?.open)closeQuickGuide();
    page(6);
    $("feedbackHeading").focus({preventScroll:true});
    $("feedbackHeading").scrollIntoView({block:"start"});
  };
  listen("feedback",()=>{$("sideFeedback").click();});
  listen("voice-settings",()=>{closeQuickGuide();page(3);});
  listen("privacy-settings",()=>{closeQuickGuide();page(4);});
  listen("account-settings",()=>{closeQuickGuide();page(2);});
  listen("login-account",()=>{closeQuickGuide();page(2);accountAction("login");});
  listen("refresh-account",()=>{closeQuickGuide();page(2);accountAction("whoami");});
  listen("open-guide",()=>{openQuickGuide();});
  let busyStorageGeneration=0;
  async function reconcileTaskTokenLimitBusy(){
    const gen=busyStorageGeneration;
    if(!isTaskTokenLimitBusyFlag())return;
    const active=await Promise.resolve(invoke("island_activity",{})).catch(()=>false);
    if(gen!==busyStorageGeneration)return;
    if(active!==true){
      try{localStorage.setItem(TASK_TOKEN_LIMIT_BUSY_KEY,"0");}catch{}
      render();
    }
  }
  addEventListener("storage",e=>{
    if(e.key===TASK_TOKEN_LIMIT_BUSY_KEY){busyStorageGeneration++;render();return;}
    if(e.key!==prefKey())return;
    const {mode,taskTokenLimit,taskTokenLimitExplicit,externalControl}=prefs();
    let changed=false;
    if(p.mode!==mode){p.mode=mode;changed=true;}
    if(p.externalControl!==externalControl){p.externalControl=externalControl;changed=true;}
    if(p.taskTokenLimit!==taskTokenLimit||p.taskTokenLimitExplicit!==taskTokenLimitExplicit){
      p.taskTokenLimit=taskTokenLimit;
      p.taskTokenLimitExplicit=taskTokenLimitExplicit;
      changed=true;
    }
    if(changed)render();
  });
  function setServiceBadge(text,tone){
    const el=$("service");
    el.textContent=text;
    const inferred=tone||(/处理|连接|思考|执行/.test(text)?"working":/已停止|暂停/.test(text)?"stopped":/失败|异常|错误|不可用/.test(text)?"error":"ready");
    el.dataset.tone=inferred;
    globalThis.StarDiveI18n?.applyDocument?.(document,p.uiLanguage);
  }
  listen("open-settings",()=>{if(setup.open)return;closeQuickGuide();page(0);});
  listen("general-settings",()=>{closeQuickGuide();page(0);});
  listen("open-history",()=>{closeQuickGuide();page(7);});
  listen("open-update",()=>{closeQuickGuide();page(6);$("checkUpdate").click();});
  listen("progress",({payload:m})=>{setServiceBadge(m.event==="status"?m.text:"处理中");});
  listen("cancel",()=>{
    resetEscape();
    busyStorageGeneration++;
    try{localStorage.setItem(TASK_TOKEN_LIMIT_BUSY_KEY,"0");}catch{}
    setServiceBadge("已停止","stopped");
    render();
  });
  addEventListener("storage",e=>{
    if(e.key==="state"){resetEscape();setServiceBadge(e.newValue||"待命");}
  });
  render();page(0);loadVersion();
  reconcileTaskTokenLimitBusy();
  inputsReady.finally(()=>voiceCtrl.refresh(true));
  if(official&&p.provider==="raixis")accountAction("whoami");
  if(firstRun){openSetup(false);panel("settings").catch(()=>{});}
  if(p.dailyUpdates&&!firstRun)setTimeout(maybeRunLaunchUpdateCheck,LAUNCH_UPDATE_DELAY_MS);
  setInterval(maybeRunDailyUpdateCheck,60*60*1000);
}

// Paint only the surface at monitor resolution. Text, icons and input stay
// in the DOM, outside the soft edge filter. No native mask tracks the animation.
function observeIsland(pill){
  const canvas=$("islandSurface"), ctx=canvas.getContext("2d");
  let pending=null, sending=false;
  async function sync(){
    if(!innerWidth||!innerHeight)return;
    const {left,top,right,bottom,width,height}=pill.getBoundingClientRect();
    const radius=parseFloat(getComputedStyle(pill).borderTopLeftRadius);
    const w=Math.round(innerWidth*devicePixelRatio), h=Math.round(innerHeight*devicePixelRatio);
    if(canvas.width!==w||canvas.height!==h){canvas.width=w;canvas.height=h;}
    ctx.clearRect(0,0,w,h);
    ctx.save();
    ctx.scale(w/innerWidth,h/innerHeight);
    ctx.shadowColor="rgba(0,0,0,.38)";
    ctx.shadowBlur=14;
    ctx.shadowOffsetX=0;
    ctx.shadowOffsetY=5;
    ctx.fillStyle="#11171b";
    ctx.beginPath();ctx.roundRect(left,top,width,height,radius);ctx.fill();
    ctx.shadowColor="transparent";
    ctx.shadowBlur=0;
    ctx.shadowOffsetY=0;
    ctx.strokeStyle="rgba(255,255,255,.19)";ctx.lineWidth=.75;
    ctx.beginPath();ctx.roundRect(left+.375,top+.375,width-.75,height-.75,radius-.375);ctx.stroke();
    ctx.restore();

    // Never queue a second animation behind a slow IPC round trip.
    const menu=$("islandMenu");
    const popup=menu.hidden?null:menu.getBoundingClientRect();
    pending={bounds:[left/innerWidth,top/innerHeight,right/innerWidth,bottom/innerHeight],radius:radius/innerHeight,
      popup:popup?[popup.left/innerWidth,popup.top/innerHeight,popup.right/innerWidth,popup.bottom/innerHeight]:null};
    if(sending)return;
    sending=true;
    try{
      while(pending){
        const geometry=pending;pending=null;
        await invoke("island_shape",geometry).catch(()=>console.warn("Island hit area update failed"));
      }
    }finally{sending=false;}
  }
  const observer=new ResizeObserver(sync);
  observer.observe(pill,{box:"border-box"});
  observer.observe($("islandMenu"));
  addEventListener("resize",sync);
}

function island(){
  // WebView2 populates the installed voices asynchronously on first access.
  localVoices();
  if(window.ResizeObserver)observeIsland($("voiceSignal").parentElement);
  let busy=false, cancellingTask=false, recording=null, generation=0, cancelledGeneration=-1;
  let live=null, editing=null, lastTaskTokenLimitBusy=null, pendingTaskTokenLimitRestart=false;
  const caption=$("caption"), input=$("prompt");
  const heading=caption.querySelector?.("strong")||caption.firstElementChild;
  let view;
  const pill=caption.closest(".pill");
  let journalId="", paint=0, draftId="";
  let activeConfirmId="", activeConfirmVoice=false, savedDraftBeforeConfirm="", confirmInputMode=false;
  const confirmPromptPlaceholder=()=>globalThis.StarDiveI18n?.resolveLang?.(prefs().uiLanguage)==="en"
    ?'Type "yes" to confirm or "cancel"'
    :"输入「同意」确认，或「取消」拒绝";
  const defaultPromptPlaceholder=()=>globalThis.StarDiveI18n?.resolveLang?.(prefs().uiLanguage)==="en"
    ?"Type a command"
    :"输入指令";
  function stamp(stage,id=journalId,seq=0){
    if(!id)return;
    invoke("journal_ui",{id,stage,timestamp:Date.now(),seq}).catch(()=>{});
  }
  function startLog(stage,id=""){
    journalId=id||Date.now()+"-"+crypto.randomUUID();
    stamp(stage);
  }
  function visible(stage,element){
    const id=journalId, seq=++paint;
    if(!id)return;
    const deadline=Date.now()+600;
    function painted(){
      if(seq!==paint||id!==journalId||document.hidden||!element.getClientRects().length)return;
      const style=getComputedStyle(element);
      if(style.visibility==="visible"&&Number(style.opacity)>0)stamp(stage,id,seq);
      else if(Date.now()<deadline)requestAnimationFrame(painted);
    }
    requestAnimationFrame(()=>requestAnimationFrame(painted));
  }
  // Loading ends on the live service acknowledgement or MediaRecorder.start().
  function voiceSignal(phase){
    const icon=$("voiceSignal");
    if(icon.dataset.phase===phase)return;
    icon.dataset.phase=phase;
    view?.render();
    const lang=prefs().uiLanguage;
    const tr=(zh,en)=>globalThis.StarDiveI18n?.t?globalThis.StarDiveI18n.t(zh,en,lang):zh;
    icon.setAttribute("aria-label",phase==="loading"?tr("正在加载语音","Loading voice"):phase==="listening"?tr("麦克风正在收音","Microphone listening"):tr("麦克风未收音","Microphone idle"));
  }
  function watchCapture(stream,active){
    const track=stream.getAudioTracks()[0];
    const update=()=>voiceSignal(active()&&track.readyState==="live"&&!track.muted&&track.enabled?"listening":"idle");
    const events=["mute","unmute","ended"];
    events.forEach(name=>track.addEventListener(name,update));
    return {update,close(){
      events.forEach(name=>track.removeEventListener(name,update));
      voiceSignal("idle");
    }};
  }
  // Only the local WebView hover light uses these values.
  addEventListener("pointermove",e=>{
    const style=document.body.style;
    style.setProperty("--light-x",e.clientX+"px");
    style.setProperty("--light-y",e.clientY+"px");
  },{passive:true});
  // The island owns the conversation. The reading panel only gets a snapshot
  // and returns the ID of an actually displayed option, never a new command.
  let cornerEnabled=false,cornerChecked=false,pendingCornerCard=undefined,islandSurfaceStore=null;
  let corner=null,underApproval=null,choiceHandler=null,lastFailedTask="";
  let raixisProblemState=(()=>{
    try{
      const v=localStorage.getItem(RAIXIS_AUTH_STATE_KEY);
      return v==="signing_in"||v==="signin_failed"?v:undefined;
    }catch{return undefined;}
  })();
  function syncSigninProblemState(rawState){
    if(rawState==="signed_in"){
      raixisProblemState=undefined;
      if(corner?.kind==="problem"&&corner.problemKind==="raixis_signin")dismissOutput();
      return;
    }
    const next=rawState==="signing_in"||rawState==="signin_failed"?rawState:undefined;
    raixisProblemState=next;
    if(corner?.kind==="problem"&&corner.problemKind==="raixis_signin"&&corner.problemState!==next){
      present({...corner,problemState:next,seq:(corner.seq||0)+1});
    }
  }
  let pausedByIdleSilence=false,listeningPaused=false,liveConfirmationNote=false;
  let answerRevision=0,lastOutput=null,dismissedOutput=null;
  const bumpAnswerRevision=()=>++answerRevision;
  function stripLegacyConfirmation(text,question=false,options=[]){
    const opts=Array.isArray(options)?options.map(v=>String(v||"").trim()).filter(Boolean):[];
    const legacy=Boolean(question)&&opts.length===2&&opts[0]==="允许本次"&&opts[1]==="取消";
    let cleaned=String(text||"").trim();
    const legacyHint="可直接说「允许」或点击下方按钮确认。";
    if(legacy&&cleaned.endsWith(legacyHint))cleaned=cleaned.slice(0,-legacyHint.length).trim();
    return {text:cleaned,options:legacy?[]:opts};
  }
  const PROBLEM_KINDS=new Set(["raixis_signin","needs_target","reconnect","retry","generic"]);
  const PROBLEM_PANES=new Set(["privacy-settings","account-settings","voice-settings","settings"]);
  function resolveProblemRouting(meta){
    const code=typeof meta?.code==="string"?meta.code.trim():"";
    let problemKind=typeof meta?.problemKind==="string"&&PROBLEM_KINDS.has(meta.problemKind)?meta.problemKind:"";
    if(!problemKind){
      if(code==="raixis_signin")problemKind="raixis_signin";
      else if((code==="auth_expired"||code==="unauthorized"||code==="forbidden")&&(official||prefs().provider==="raixis"))problemKind="raixis_signin";
      else if(["needs_target","no_target","capture_start","accessibility","screen_unavailable","permission"].includes(code))problemKind="needs_target";
      else if(["live_error","disconnected","network","timeout","reconnect","transport"].includes(code))problemKind="reconnect";
      else if(["task","error","stopped","stuck","max_turns","unverified","instant","insert"].includes(code))problemKind=lastFailedTask?"retry":"generic";
      else problemKind="generic";
    }
    if(problemKind==="retry"&&!lastFailedTask)problemKind="generic";
    let settingsPane=typeof meta?.settingsPane==="string"&&PROBLEM_PANES.has(meta.settingsPane)?meta.settingsPane:"";
    if(!settingsPane){
      if(problemKind==="needs_target")settingsPane="privacy-settings";
      else if(problemKind==="raixis_signin"||["auth_expired","insufficient_credits","missing_key"].includes(code))settingsPane="account-settings";
      else if(["audio","audio_busy","audio_empty","voice_task"].includes(code))settingsPane="voice-settings";
      else settingsPane="settings";
    }
    return {problemKind,settingsPane,errorCode:code||undefined};
  }
  const CORNER_AVAIL_RETRY_MS=[80,160,320,640,1200];
  function finishCornerProbe(enabled){
    cornerEnabled=enabled;
    cornerChecked=true;
    if(cornerEnabled&&pendingCornerCard!==undefined){
      const queued=pendingCornerCard;
      pendingCornerCard=undefined;
      present(queued);
    }else{
      // A stop may have arrived before the reading window finished registering.
      const missed=pendingCornerCard;
      pendingCornerCard=undefined;
      if(!cornerEnabled){
        corner=null;
        syncTaskTokenLimitBusy();
        if(islandSurfaceStore?.ephemeral)renderIslandSurface();
        else if(missed?.kind==="problem"&&missed.text.startsWith("已停止：")&&
                lastOutput?.revision===answerRevision&&(!busy&&!live||generation===cancelledGeneration)&&
                !recording&&!editing&&!activeConfirmId){
          say("已停止",missed.text.slice(4),"failure_visible");
          return;
        }
        view?.render();
      }
    }
  }
  function probeCornerAvailable(attempt=0){
    let call;
    try{call=invoke("answer_available");}
    catch{finishCornerProbe(false);return Promise.resolve();}
    if(!call||typeof call.then!=="function"){
      finishCornerProbe(call===true);
      return Promise.resolve();
    }
    return call.then(ok=>{
      if(ok===true){finishCornerProbe(true);return;}
      // Explicit boolean `false` from native Tauri means the answer window has not
      // registered yet during startup; retry briefly instead of locking CornerAnswer off.
      // Non-boolean `undefined` comes from single-window test stubs and finishes immediately.
      if(ok===false&&attempt<CORNER_AVAIL_RETRY_MS.length){
        return new Promise(resolve=>setTimeout(()=>{
          probeCornerAvailable(attempt+1).then(resolve);
        },CORNER_AVAIL_RETRY_MS[attempt]));
      }
      finishCornerProbe(false);
    }).catch(()=>{
      finishCornerProbe(false);
    });
  }
  const cornerReady=probeCornerAvailable(0);
  function present(next,attempt=0){
    if(!cornerChecked){
      pendingCornerCard=next;
      corner=next;
      try{view?.render();}finally{syncTaskTokenLimitBusy();}
      return;
    }
    if(!cornerEnabled){
      if(corner){corner=null;syncTaskTokenLimitBusy();}
      return;
    }
    corner=next;
    try{view?.render();}finally{syncTaskTokenLimitBusy();}
    Promise.resolve(invoke("answer_publish",{card:next})).catch(()=>{
      if(corner!==next||!next)return;
      if(attempt<1){
        setTimeout(()=>{if(corner===next)present(next,attempt+1);},120);
        return;
      }
      console.warn("CornerAnswer publish failed after retry");
    });
  }
  function clearOutput(){
    taskReplyStreaming=false;
    lastOutput=null;dismissedOutput=null;underApproval=null;
    if(!corner||corner.kind!=="approval")clearChoices();
    if(corner?.kind==="surface")islandSurfaceStore.dismiss(corner.entry.surface.surfaceId);
    if(corner&&corner.kind!=="approval")present(null);
  }
  function showOutput(kind,text,question=false,note="",revision=answerRevision,explicitOptions=null,problemMeta=null){
    if((!cornerEnabled&&cornerChecked)||!text||activeConfirmId)return false;
    if(kind==="problem")clearChoices();
    if(corner?.kind==="surface"&&kind==="reply"){
      if(!editing&&!live)ready();
      return true;
    }
    const rawOpts=explicitOptions!==null?explicitOptions:(kind==="reply"&&choicesActive?choiceHandler.options:[]);
    const stripped=stripLegacyConfirmation(text,question||rawOpts.length>0,rawOpts);
    if(!stripped.text)return false;
    const options=kind==="reply"?stripped.options:[];
    question=question||options.length>0;
    const routing=kind==="problem"?resolveProblemRouting(problemMeta):null;
    const problemKind=routing?.problemKind;
    const settingsPane=routing?.settingsPane;
    const errorCode=routing?.errorCode;
    const problemState=problemKind==="raixis_signin"?raixisProblemState:undefined;
    if(dismissedOutput&&dismissedOutput.revision===revision&&dismissedOutput.kind===kind&&dismissedOutput.text===stripped.text)return true;
    const same=corner&&lastOutput?.revision===revision&&lastOutput.text===stripped.text&&lastOutput.kind===kind;
    if(same&&corner.question===question&&corner.note===note&&corner.problemKind===problemKind&&corner.settingsPane===settingsPane&&corner.problemState===problemState&&(corner.options||[]).join("\n")===options.join("\n"))return true;
    // Streaming reply on the same revision keeps stable card id + monotonic seq so CornerAnswer
    // updates text in-place without destroying scroll position or text selection.
    const sameStream=Boolean(corner&&kind==="reply"&&corner.kind==="reply"&&lastOutput?.revision===revision);
    dismissedOutput=null;
    lastOutput={revision,text:stripped.text,kind};
    const cardId=sameStream?corner.id:crypto.randomUUID();
    const seq=sameStream?(corner.seq||0)+1:1;
    present({kind,text:stripped.text,question,options,note,problemKind,problemState,settingsPane,errorCode,id:cardId,seq});
    if(!editing){
      if(live?.connected)view?.render();
      else ready();
    }
    return true;
  }
  function dismissOutput(){
    if(!corner||corner.kind==="approval")return;
    dismissedOutput={revision:lastOutput?.revision??answerRevision,kind:corner.kind,text:corner.text};
    if(corner.kind==="surface")islandSurfaceStore.dismiss(corner.entry.surface.surfaceId);
    else{present(null);clearChoices();}
  }
  async function declineActiveConfirm(id=activeConfirmId){
    if(!id||activeConfirmId!==id)return;
    resetEscape();
    clearConfirm(id);
    if(live?.connected)liveConfirmationNote=true;
    view?.render();
    try{await invoke("confirm_reply",{confirmId:id,approved:false});}
    catch{
      if(!activeConfirmId){
        bumpAnswerRevision();
        say("确认回传失败","请核对任务状态，不会自动重试","failure_visible");
      }
    }
  }
  listen("answer_action",({payload:m})=>{
    if(!corner||m.id!==corner.id)return;
    if(m.action==="decline"&&corner.kind==="approval"&&activeConfirmId){
      declineActiveConfirm(activeConfirmId);
      return;
    }
    if(m.action==="visible"&&corner.kind!=="surface"){
      stamp(corner.kind==="problem"?"failure_visible":"answer_visible",journalId,++paint);
      return;
    }
    if(activeConfirmId)return;
    if(m.action==="dismiss")dismissOutput();
    if(m.action==="settings"&&corner.kind==="problem")panel(corner.settingsPane||"settings");
    if(m.action==="privacy-settings"&&corner.kind==="problem"){dismissOutput();panel("privacy-settings");}
    if(m.action==="account-settings"&&corner.kind==="problem"){dismissOutput();panel("account-settings");}
    if(m.action==="login"&&corner.kind==="problem"){
      if(corner.problemKind==="raixis_signin"){
        try{localStorage.setItem(RAIXIS_AUTH_STATE_KEY,"signing_in");}catch{}
        syncSigninProblemState("signing_in");
      }else dismissOutput();
      panel("login-account");
    }
    if(m.action==="cancel-login"&&corner.kind==="problem"){
      if(corner.problemKind==="raixis_signin"){
        try{localStorage.removeItem(RAIXIS_AUTH_STATE_KEY);}catch{}
        syncSigninProblemState(undefined);
      }else dismissOutput();
      panel("cancel-login");
    }
    if(m.action==="refresh-account"&&corner.kind==="problem"){
      if(corner.problemKind!=="raixis_signin")dismissOutput();
      panel("refresh-account");
    }
    if(m.action==="reconnect"&&corner.kind==="problem"){
      dismissOutput();
      const cur=prefs();
      if(continuous(cur)&&!live&&!busy)liveCall(cur);
      else if(lastFailedTask&&!busy)submitTask(lastFailedTask,cur);
    }
    if(m.action==="retry"&&corner.kind==="problem"){
      const retryText=lastFailedTask;
      dismissOutput();
      if(retryText&&!busy)submitTask(retryText,prefs());
    }
    if(m.action==="feedback"&&corner.kind==="problem")panel("feedback");
    if(m.action==="choose"&&corner.kind==="reply"&&Number.isInteger(m.data)&&corner.options[m.data]&&corner.options[m.data]===choiceHandler?.options[m.data])
      choiceHandler?.pick(m.data);
    if(m.action==="surface"&&corner.kind==="surface"&&Number.isInteger(m.data)){
      const control=surfaceSlot.querySelectorAll("button")[m.data];
      if(control&&!control.disabled)control.onclick?.();
    }
  });
  listen("answer_escape",()=>{
    view?.hideMenu();
    if(activeConfirmId)declineActiveConfirm(activeConfirmId);
    else dismissOutput();
  });
  addEventListener("keydown",e=>{
    if(e.key==="Escape"&&!e.repeat&&activeConfirmId){
      e.stopImmediatePropagation?.();
      e.stopPropagation?.();
      declineActiveConfirm(activeConfirmId);
    }
  },true);
  addEventListener("beforeunload",()=>{
    lastTaskTokenLimitBusy="0";
    try{localStorage.setItem(TASK_TOKEN_LIMIT_BUSY_KEY,"0");}catch{}
  });
  const say=(title,note,stage="",question=false,problemMeta=null)=>{
    if(activeConfirmId)return; // Keep task progress from replacing the confirmation heading.
    if(stage==="answer_visible"&&showOutput("reply",note,question))return;
    if(stage==="failure_visible"){
      // The reading window shows only the message, unlike the two-line island.
      const message=title==="已停止"&&note&&!note.startsWith("已停止")?title+"："+note:note;
      if(showOutput("problem",message,false,"",answerRevision,null,problemMeta))return;
    }
    if(stage==="transcript_visible"&&corner?.kind!=="problem")clearOutput();
    ++paint;
    if(!view){
      const split=title.indexOf(" · ");
      heading.textContent=split<0?title:title.slice(0,split);
      if(split>=0){
        const detail=document.createElement("span");
        detail.textContent=title.slice(split);
        heading.append(detail);
      }
      caption.lastElementChild.textContent=note;
      caption.title=title+"　"+note;
    }else{
      view.status(title,note,stage);
    }
    if(stage&&note){
      visible(stage,caption.lastElementChild);
    }
  };
  let choicesActive=false, choiceGeneration=0;
  function clearChoices(){
    choicesActive=false;choiceHandler=null;
    choiceGeneration++;
  }
  function showChoices(options,{liveStream=""}={}){
    clearChoices();
    const cleaned=(Array.isArray(options)?options:[])
      .map(v=>String(v||"").trim())
      .filter(v=>v&&v.length<=64)
      .slice(0,4);
    if(cleaned.length===2&&cleaned[0]==="允许本次"&&cleaned[1]==="取消")return false;
    if(!cleaned.length)return false;
    const token=++choiceGeneration;
    let picked=false;
    const pick=async index=>{
        const opt=cleaned[index];
        if(!opt||picked||token!==choiceGeneration||activeConfirmId)return;
        picked=true;
        clearOutput();clearChoices();
        say("正在理解","","thinking");
        if(liveStream&&live?.connected){
          live.lastAnswer="";live.lastQuestion=false;live.replyRevision=0;live.replyDone=false;
          try{await invoke("live_text",{stream:liveStream,text:opt});}
          catch(e){bumpAnswerRevision();say("需要你处理",String(e),"failure_visible");}
        }else{
          await submitTask(opt,prefs(),{clearInput:false});
        }
    };
    choiceHandler={options:cleaned,pick};
    choicesActive=true;
    return true;
  }
  const surfaceSlot=$("surfaceSlot");
  const surfaceTimerUpdates=[];
  islandSurfaceStore=globalThis.StarDiveSurface?globalThis.StarDiveSurface.createStore({
    onAction(payload){
      Promise.resolve(invoke("ui_action",{
        surfaceId:payload.surface_id,
        action:payload.action,
        epoch:payload.epoch??null,
        context:payload.context??null,
      })).catch(()=>{});
    },
    onInsert(text){
      Promise.resolve(invoke("answer_insert",{text})).catch(()=>{});
    },
    onCopy(text){
      // A non-activating WebView cannot write the system clipboard directly.
      if(corner?.kind==="surface"){
        invoke("answer_copy_value",{id:corner.id,text}).catch(()=>{});
      }else navigator.clipboard?.writeText(text).catch(()=>{});
    },
    onTick(){
      // CornerAnswer ticks countdowns/stopwatches locally to avoid 10x/s IPC publish spam.
      if(!surfaceSlot?.hidden){
        for(const fn of surfaceTimerUpdates)fn();
      }
    },
    onChange(){renderIslandSurface();},
  }):null;
  function renderIslandSurface(){
    if(!surfaceSlot||!islandSurfaceStore)return;
    // Keep the surface in its store while the confirmation owns the island.
    if(activeConfirmId&&surfaceSlot.hidden)return;
    const entry=activeConfirmId?null:islandSurfaceStore.ephemeral;
    surfaceTimerUpdates.length=0;
    surfaceSlot.replaceChildren();
    if(!entry){
      if(corner?.kind==="surface")present(null);
      surfaceSlot.hidden=true;
      pill.classList?.toggle("has-surface",false);
      if(!cornerEnabled&&cornerChecked)Promise.resolve(invoke("island_resize",{height:82})).catch(()=>{});
      return;
    }
    clearChoices();
    surfaceSlot.appendChild(globalThis.StarDiveSurface.renderEntryDom(document,entry,islandSurfaceStore,{compact:false,timerUpdates:surfaceTimerUpdates}));
    if(cornerEnabled||!cornerChecked){
      surfaceSlot.hidden=true;
      present({kind:"surface",entry,id:crypto.randomUUID()});
      return;
    }
    surfaceSlot.hidden=false;
    pill.classList?.toggle("has-surface",true);
    view?.expand();
    requestAnimationFrame?.(()=>{
      if(surfaceSlot.hidden)return;
      const h=Math.max(150,Math.min(350,Math.ceil(pill.scrollHeight)+14));
      Promise.resolve(invoke("island_resize",{height:h})).catch(()=>{});
    });
  }
  function clearConfirm(matchId=""){
    if(matchId&&activeConfirmId&&activeConfirmId!==matchId)return;
    try{
      activeConfirmId="";
      activeConfirmVoice=false;
      if(confirmInputMode){
        edit(false);
      }
      if(corner?.kind==="approval"){
        present(underApproval?.kind==="surface"?null:underApproval);
        underApproval=null;
      }
      view?.render();
    }finally{
      syncTaskTokenLimitBusy();
    }
    if(islandSurfaceStore?.ephemeral&&surfaceSlot?.hidden)renderIslandSurface();
  }
  function showConfirm(m){
    const id=String(m?.confirmId||"").trim();
    const summary=String(m?.summary||"敏感操作").trim();
    if(!id)return;
    const budget=Math.min(m.remainingMs,m.expiresAtMs-Date.now());
    if(Number.isFinite(budget)&&budget<=0){
      clearConfirm();
      if(live?.connected)liveConfirmationNote=true;
      view?.render();
      Promise.resolve(invoke("confirm_reply",{confirmId:id,approved:false})).catch(()=>{});
      return;
    }
    clearChoices();
    clearConfirm();
    if(editing)edit(false);
    // Dialogue Consent (macOS CornerAnswer.swift + BuddyModel.swift 1:1 parity):
    // no click buttons, no scope prefix, localized question in CornerAnswer;
    // non-voice requests (typing tasks, Qwen mode, MCP, muted mic) open the dialogue text box.
    const en=globalThis.StarDiveI18n?.resolveLang?.(prefs().uiLanguage)==="en";
    const trimmedBase=summary.replace(/[.!。！]+$/,"");
    const question=/[?？]$/.test(summary)?summary:(en?trimmedBase+". Should I continue?":trimmedBase+"。确定要继续吗？");
    activeConfirmId=id;
    activeConfirmVoice=Boolean(m?.voice);
    if(cornerEnabled||!cornerChecked){
      underApproval=corner?.question?null:corner;
      present({kind:"approval",text:question,id:crypto.randomUUID()});
    }else if(!view){
      heading.textContent="等待确认";
      caption.lastElementChild.textContent=question;
    }
    if(!activeConfirmVoice){
      edit(true,{forConfirm:true});
    }else{
      view?.render();
    }
    syncTaskTokenLimitBusy();
    if(islandSurfaceStore?.ephemeral)renderIslandSurface();
  }
  const destination=p=>{
    const scope="单屏 "+(p.target==="pointer"?"鼠标所在屏":p.label);
    const mode=names[p.mode]+(!p.confirmRisky&&["drive","background"].includes(p.mode)?"直接执行":"");
    const provider=p.provider==="raixis"?"锐识网关":providers[p.provider]||"请选择模型服务";
    return [mode,provider,p.target?scope:"请选择共享范围"].join(" · ");
  };
  function ready(){
    const p=prefs();
    if(view){view.render();return;}
    const gateway=continuous(p);
    $("mic").title=gateway?"开始连续语音 · 锐识网关":"开始语音转写";
    say(gateway?"暂停聆听":"随时听候",destination(p));
  }
  async function liveCall(p){
    if(!continuous(p)||p.provider!=="raixis")return;
    edit(false);
    let gateway=true;
    if(!p.target){
      bumpAnswerRevision();
      say("需要你处理","请先在设置中选择共享范围。","failure_visible",false,{code:"needs_target",problemKind:"needs_target",settingsPane:"privacy-settings"});
      panel("privacy-settings");return;
    }
    clearOutput();
    listeningPaused=false;
    pausedByIdleSilence=false;
    liveConfirmationNote=false;
    lastTaskJournalId="";
    const gen=++generation, id=crypto.randomUUID(), sources=new Set();
    lastLiveStream=id;lastLiveGen=gen;
    startLog("session_start");
    const current=()=>gen===generation&&live===call;
    let submitted=false,silentQuitting=false;
    let reply="",receivedFinalAnswer=false,liveTerminalError=null;
    const mut_native = { active: false, hasRealStream: false, unlisten: null, stopping: null };
    let micProfile;
    let ctx, mic, signal, processor, connected=false, muted=false, idlePauseTimer=null, idleDeadlineAt=0, sustainedVoiceFrames=0, togglingMic=false, cursor=0, queued=0, tail=Promise.resolve();
    let audioWatchdog=null, lastAudioAt=0, audioStallWarned=false;
    const flush=()=>{for(const s of sources){s.onended=null;s.stop();s.disconnect();}sources.clear();cursor=0;};
    function stopAudioWatchdog(){
      if(audioWatchdog){if(typeof clearInterval==="function")clearInterval(audioWatchdog);audioWatchdog=null;}
      audioStallWarned=false;
    }
    function startAudioWatchdog(){
      stopAudioWatchdog();
      if(!mut_native.hasRealStream||typeof setInterval!=="function")return;
      lastAudioAt=Date.now();
      audioWatchdog=setInterval(()=>{
        if(!current()||!connected||muted||!mut_native.active)return stopAudioWatchdog();
        const age=Date.now()-lastAudioAt;
        if(age>=12000){
          stopAudioWatchdog();
          bumpAnswerRevision();
          say("需要你处理","麦克风音频长时间中断，请检查设备后重新连接。","failure_visible",false,{code:"audio",problemKind:"reconnect",settingsPane:"voice-settings"});
          panel("stop");
        }else if(age>=2000&&!audioStallWarned&&!call.working&&!call.planning){
          audioStallWarned=true;
          view?.status("正在聆听","正在等待音频…","waiting_audio");
        }
      },1000);
    }
    function clearIdlePauseTimer(){
      if(idlePauseTimer!==null){clearTimeout(idlePauseTimer);idlePauseTimer=null;}
    }
    function scheduleIdlePause(forceReset=false){
      if(forceReset){clearIdlePauseTimer();idleDeadlineAt=0;}
      const mins=normalizeIdlePauseMinutes(prefs().idlePauseMinutes);
      if(!current()||!connected||muted||editing||call.pendingAudio||call.planning||call.working||call.hearing||mins<=0){
        clearIdlePauseTimer();
        if(mins<=0||!connected||muted)idleDeadlineAt=0;
        return;
      }
      if(!forceReset&&idlePauseTimer!==null)return;
      const now=Date.now();
      const budgetMs=mins*60*1000;
      const delayMs=(!forceReset&&idleDeadlineAt>now)?Math.min(budgetMs,idleDeadlineAt-now):budgetMs;
      idleDeadlineAt=now+delayMs;
      idlePauseTimer=setTimeout(()=>{
        idlePauseTimer=null;
        idleDeadlineAt=0;
        if(current()&&connected&&!muted&&!call.planning&&!call.working&&!call.hearing){
          toggleMute({byIdleSilence:true});
        }
      },delayMs);
    }
    function noteMicLevel(rms){
      view?.volume(rms);
      if(Number.isFinite(rms)&&rms>=IDLE_SPEECH_RMS_THRESHOLD){
        sustainedVoiceFrames++;
        if(sustainedVoiceFrames>=IDLE_SPEECH_CONSECUTIVE_FRAMES){
          sustainedVoiceFrames=0;
          scheduleIdlePause(true);
        }
      }else{
        sustainedVoiceFrames=0;
      }
    }
    function syncMicButton(){
      if(live!==call)return;
      view?.render();
      $("mic").disabled=busy&&(!connected||!!call.pendingAudio);
      $("keyboard").disabled=(busy&&!connected)||Boolean(call.working||call.planning);
      $("mic").classList.toggle("listening",connected&&!muted&&!call.pendingAudio);
    }
    function stopMicCapture(silent=false){
      stopAudioWatchdog();
      sustainedVoiceFrames=0;
      mut_native.unlisten?.();mut_native.unlisten=null;
      mut_native.hasRealStream=false;
      if(mut_native.active){
        mut_native.active=false;
        // Pause and resume share a stream id. A late close must not stop the new capture.
        mut_native.stopping=Promise.resolve(invoke("native_mic_stop",{stream:id})).then(()=>true,()=>{
          if(!silent&&current())panel("stop");
          return false;
        });
      }
      if(processor){processor.onaudioprocess=null;processor.disconnect();processor=null;}
      if(mic){
        mic.getAudioTracks().forEach(t=>{t.onended=null;t.stop();});
        mic=null;
      }
      signal?.close();signal=null;
      // A cancelled permission request can finish after another call starts.
      if(!silent&&live===call)voiceSignal("idle");
    }
    async function attachMicCapture(){
      if(mut_native.stopping){
        const stopped=await mut_native.stopping;
        mut_native.stopping=null;
        if(!stopped||!current()||muted||!connected)return false;
      }
      if(!ctx||ctx.state==="closed"){
        ctx=new AudioContext({sampleRate:24000});
      }
      await ctx.resume();
      if(!current()||muted)return false;
      let deviceLabel=null;
      if(p.micDevice&&navigator.mediaDevices?.enumerateDevices){
        try{
          const found=(await navigator.mediaDevices.enumerateDevices()).find(d=>d.kind==="audioinput"&&d.deviceId===p.micDevice);
          if(found?.label)deviceLabel=found.label;
        }catch{}
      }
      if(!current()||muted)return false;
      const nativeInfo=await Promise.resolve(invoke("native_mic_start",{
        stream:id,
        deviceId:p.micDevice||null,
        deviceLabel,
        echoCancel:true,
      })).catch(()=>null);
      if(!current()||muted){
        if(nativeInfo?.ok)Promise.resolve(invoke("native_mic_stop",{stream:id})).catch(()=>{});
        return false;
      }
      if(nativeInfo?.ok===true){
        mut_native.active=true;
        mut_native.hasRealStream=Boolean(nativeInfo.mode);
        const key=await micProfileId(p.micDevice,deviceLabel,nativeInfo.deviceId);
        if(!current()||muted)return false;
        if(micProfile&&key!==micProfile)throw Error("麦克风已更换，请重新开启语音。");
        micProfile=key;
        mut_native.unlisten=await listen("native-mic",({payload:ev})=>{
          if(!current()||ev?.stream!==id)return;
          if(ev.kind==="level"&&connected&&!muted&&!call.pendingAudio){
            lastAudioAt=Date.now();
            if(audioStallWarned){audioStallWarned=false;view?.status("正在聆听","","listening");}
            voiceSignal("listening");
            noteMicLevel(ev.rms);
          }else if(ev.kind==="reconnecting"){
            view?.status("语音重连中","","reconnecting");
          }else if(ev.kind==="reconnected"){
            lastAudioAt=Date.now();
            audioStallWarned=false;
            if(connected&&!muted){voiceSignal("listening");view?.status("正在聆听","","listening");}
          }else if(ev.kind==="error"){
            if(current()&&!muted)panel("stop");
          }
        });
        if(!current()||muted){
          stopMicCapture();
          return false;
        }
        if(connected&&!call.pendingAudio){
          Promise.resolve(invoke("native_mic_gate",{stream:id,open:true})).catch(()=>{});
          voiceSignal("listening");
          startAudioWatchdog();
        }
        return true;
      }
      if(nativeInfo?.error==="device_not_found"&&p.micDevice){
        throw new DOMException("deviceId","OverconstrainedError");
      }
      const stream=await navigator.mediaDevices.getUserMedia(micOptions(p,true));
      if(!current()||muted){
        stream.getTracks().forEach(t=>t.stop());
        return false;
      }
      mic=stream;
      const key=await micProfileId(p.micDevice,mic.getAudioTracks()[0].label||deviceLabel);
      if(!current()||muted)return false;
      if(micProfile&&key!==micProfile)throw Error("麦克风已更换，请重新开启语音。");
      micProfile=key;
      signal=watchCapture(mic,()=>connected&&!muted&&!call.pendingAudio);
      mic.getAudioTracks()[0].onended=()=>{if(current()&&!muted)panel("stop");};
      const frame=new Int16Array(480);
      let filled=0;
      processor=ctx.createScriptProcessor(1024,1,1);
      const capture=processor;
      processor.onaudioprocess=e=>{
        if(!current()||!connected||muted||call.pendingAudio||processor!==capture)return;
        const samples=e.inputBuffer.getChannelData(0);
        let energy=0;
        for(let i=0;i<samples.length;i++)energy+=samples[i]*samples[i];
        if(samples.length)noteMicLevel(Math.sqrt(energy/samples.length));
        for(const sample of samples){
          frame[filled++]=Math.max(-32768,Math.min(32767,Math.round(sample*32768)));
          if(filled<frame.length)continue;
          filled=0;
          if(queued>=8){connected=false;panel("stop");return;}
          const pcm=btoa(String.fromCharCode(...new Uint8Array(frame.buffer)));
          queued++;
          tail=tail.then(()=>current()&&connected&&!muted&&processor===capture?invoke("live_pcm",{stream:id,pcm}):null)
            .catch(()=>{if(current()&&!muted&&processor===capture)panel("stop");}).finally(()=>queued--);
        }
      };
      const inputNode=ctx.createMediaStreamSource(mic);
      {
        const highPass=ctx.createBiquadFilter();
        highPass.type="highpass";highPass.frequency.value=100;highPass.Q.value=-3;
        inputNode.connect(highPass).connect(processor);
      }
      processor.connect(ctx.destination);
      if(connected)signal.update();
      return true;
    }
    async function toggleMute(opts={}){
      const byIdleSilence=Boolean(opts?.byIdleSilence);
      if(!current()||!connected||togglingMic||call.pendingAudio)return;
      togglingMic=true;
      try{
        if(!muted){
          clearIdlePauseTimer();
          muted=true;
          listeningPaused=true;
          pausedByIdleSilence=byIdleSilence;
          call.muted=true;
          call.pausedByIdleSilence=pausedByIdleSilence;
          call.pendingAudio="pause";
          stopMicCapture();
          syncMicButton();
          try{
            await invoke("live_audio",{stream:id,active:false,...(byIdleSilence?{idle:true}:{})});
          }catch(e){
            if(current()){
              call.pendingAudio=null;
              syncMicButton();
              bumpAnswerRevision();
              say("暂停收音失败",String(e),"failure_visible",false,{code:"audio",settingsPane:"voice-settings"});
              panel("stop");
            }
            return;
          }
          if(current()&&connected)view?.render();
        }else{
          muted=false;
          listeningPaused=false;
          pausedByIdleSilence=false;
          call.pendingAudio="resume";
          syncMicButton();
          voiceSignal("loading");
          const ok=await attachMicCapture();
          if(!ok||!current()){
            call.pendingAudio=null;
            muted=true;
            listeningPaused=true;
            call.muted=true;
            stopMicCapture();
            syncMicButton();
            return;
          }
          try{
            await invoke("live_audio",{stream:id,active:true});
          }catch(e){
            call.pendingAudio=null;
            muted=true;
            listeningPaused=true;
            call.muted=true;
            stopMicCapture();
            syncMicButton();
            if(current()){bumpAnswerRevision();say("恢复收音失败",String(e),"failure_visible",false,{code:"audio",settingsPane:"voice-settings"});}
            return;
          }
          // Only live.state(on=true) reopens capture after the server resumes.
          if(current()&&connected)view?.render();
        }
      }catch(e){
        clearIdlePauseTimer();
        call.pendingAudio=null;
        muted=true;
        listeningPaused=true;
        call.muted=true;
        stopMicCapture();
        syncMicButton();
        if(current()){bumpAnswerRevision();say("麦克风暂不可用",String(e),"failure_visible",false,{code:"audio",settingsPane:"voice-settings"});}
      }finally{
        togglingMic=false;
      }
    }
    function syncPlayback(){
      if(!current()||!connected||!call.nativePlayback)return;
      Promise.resolve(invoke("live_playback",{stream:id,enabled:prefs().read})).catch(()=>{
        if(current()&&connected)panel("stop");
      });
    }
    const call={id,close,gateway,toggleMute,syncPlayback,rescheduleIdlePause:()=>scheduleIdlePause(true),muted:false,pausedByIdleSilence:false};
    function close(finished=false,silent=false){
      try{
        clearIdlePauseTimer();
        connected=false;muted=false;
        if(activeLiveReceive===receive)activeLiveReceive=null;
        stopMicCapture(silent);
        if(live!==call)return;
        call.closing=true;call.connected=false;call.working=false;call.planning=false;call.hearing=false;call.muted=false;call.pausedByIdleSilence=false;call.pendingAudio=null;
        if(!silent&&(!finished||corner?.kind!=="reply"||!corner.options?.length))clearChoices();
        stopSpeech();reply="";flush();
        if(ctx&&ctx.state!=="closed")ctx.close();
        if(!silent)$("mic").classList.remove("listening");
      }finally{
        if(live===call){
          call.closing=true;call.connected=false;call.working=false;call.planning=false;call.hearing=false;call.muted=false;call.pausedByIdleSilence=false;call.pendingAudio=null;
          if(silent){live=null;}
          else if(!submitted||finished){live=null;state(false);}
          else{$("mic").disabled=true;}
        }
        if(!silent)syncTaskTokenLimitBusy();
      }
    }
    function finishGatewayTurn(turnState){
      if(live.problem){reply="";return;}
      live.working=false;
      scheduleIdlePause(true);
      if(turnState==="done"){clearChoices();if(live.lastAnswer)view?.completed?.();}
      if(turnState==="asked"&&live.lastAnswer)live.lastQuestion=true;
      if(live.lastAnswer&&!live.replyRevision)live.replyRevision=bumpAnswerRevision();
      if(live.lastAnswer&&live.replyRevision===answerRevision){
        const existingNote=corner?.kind==="reply"&&lastOutput?.revision===live.replyRevision?(corner.note||""):"";
        const isQ=Boolean(live.lastQuestion||turnState==="asked");
        if(!showOutput("reply",live.lastAnswer,isQ,existingNote,live.replyRevision)){
          say("回复",live.lastAnswer,"answer_visible",isQ);
        }
      }
      if(turnState==="done"||turnState==="asked"){live.replyDone=true;}
      view?.render();
      // Agent text may arrive before execution finishes. Consume it once at the turn boundary.
      const text=reply, cardId=corner?.id;reply="";
      if(connected&&text&&(turnState==="done"||turnState==="asked")){
        readReply(text,prefs(),error=>{if(error&&current()&&connected){
          if(!cornerEnabled)say("回复",text+" · "+error);
          else if(cardId&&corner?.id===cardId&&corner.kind==="reply"&&corner.text===text){
            showOutput("reply",text,corner.question,error);
          }
        }});
      }
    }
    function receive({payload:m}){
      if(!current()||m.stream!==id)return;
      try{
      if(m.kind==="route"){
        gateway=m.hosted!==true;
        live.gateway=gateway;
        live.nativePlayback=m.nativePlayback===true&&!official;
      }else if(m.kind==="state"){
        connected=m.on;
        live.connected=connected;
        const resumed=connected&&call.pendingAudio==="resume";
        if(resumed){
          muted=call.muted=false;
          listeningPaused=false;
          pausedByIdleSilence=call.pausedByIdleSilence=false;
        }
        call.pendingAudio=null;
        syncPlayback();
        if(mut_native.active)Promise.resolve(invoke("native_mic_gate",{stream:id,open:Boolean(connected&&!muted)})).catch(()=>{});
        syncMicButton();
        signal?.update();
        if(connected&&!muted){voiceSignal("listening");scheduleIdlePause(true);if(mut_native.active)startAudioWatchdog();view?.status("正在聆听","","listening");}
        else if(!connected){clearIdlePauseTimer();stopAudioWatchdog();voiceSignal("loading");stopSpeech();reply="";flush();view?.render();}
      }else if(m.kind==="audio_paused"){
        call.pendingAudio=null;
        if(m.taskActive===true)live.working=true;
        muted=Boolean(m.paused);
        listeningPaused=muted;
        if(!muted)pausedByIdleSilence=false;
        live.muted=muted;
        live.pausedByIdleSilence=pausedByIdleSilence;
        if(muted){clearIdlePauseTimer();stopMicCapture();}
        else {
          if(mut_native.active)Promise.resolve(invoke("native_mic_gate",{stream:id,open:Boolean(connected)})).catch(()=>{});
          signal?.update();
          scheduleIdlePause(true);
        }
        syncMicButton();
        if(m.error){
          const problemMeta={code:m.code||"audio",problemKind:m.problemKind,settingsPane:m.settingsPane||"voice-settings"};
          liveTerminalError={text:m.error,...problemMeta};
          bumpAnswerRevision();
          say("需要你处理",m.error,"failure_visible",false,problemMeta);
        }
        else view?.render();
      }else if(m.kind==="task"&&connected){
        if(!["active","done","stopped","failed"].includes(m.state))return;
        const active=m.state==="active";
        if(!active&&m.taskId!=null&&m.taskId!==live.taskId)return;
        live.taskId=active?m.taskId:null;
        live.planning=live.working=active;
        if(active){
          liveTerminalError=null;
          clearIdlePauseTimer();liveConfirmationNote=false;live.problem=false;live.hasReply=false;
          view?.status("正在执行","","working");
        }else{
          scheduleIdlePause(true);
          if(m.state==="stopped"||m.state==="failed"){
            reply="";live.lastAnswer="";clearChoices();stopSpeech();
            if(live.problem)view?.render();
            else view?.status("正在聆听","","listening");
          }else if(gateway){
            finishGatewayTurn(m.needs_input||Boolean(choiceHandler)?"asked":"done");
            view?.status("正在聆听","","listening");
          }else{
            if(m.state==="done"){
              live.hasReply=true;
              if(!m.needs_input){view?.markDone?.();view?.completed?.();}
            }
            view?.status("正在聆听","","listening");
          }
        }
      }else if(m.kind==="status"&&connected){
        if(m.label==="Working"){
          clearIdlePauseTimer();live.working=true;live.hasReply=false;live.problem=false;
          view?.status("正在执行","","working");
        }else if(m.label==="Thinking"){
          clearIdlePauseTimer();live.working=true;live.problem=false;
          view?.status("正在理解","","thinking");
        }else if(m.label==="Waiting for you"){
          view?.render();
        }else if(m.label==="Listening"){
          live.working=false;
          if(gateway&&!live.planning&&reply&&!live.problem)finishGatewayTurn(Boolean(choiceHandler)?"asked":"done");
          if(!live.planning){
            live.problem=false;
            scheduleIdlePause(true);
            view?.status("正在聆听","","listening");
          }else{
            view?.render();
          }
        }
      }else if(m.kind==="voice_error"){
        if(corner?.kind==="reply")showOutput("reply",corner.text,corner.question,m.text);
        else{bumpAnswerRevision();say("需要你处理",m.text,"failure_visible",false,{code:m.code||"audio",problemKind:m.problemKind,settingsPane:m.settingsPane||"voice-settings"});}
      }else if(m.kind==="turn_error"){
        // Terminal-only frontend feedback (#884): non-terminal errors stay silent on Island & Corner Answer.
        if(m.terminal!==true)return;
        const problemMeta={code:m.code,problemKind:m.problemKind,settingsPane:m.settingsPane};
        liveTerminalError={text:m.text||"",...problemMeta};
        clearChoices();
        stopSpeech();reply="";
        live.hearing=false;live.problem=true;live.lastAnswer="";
        scheduleIdlePause(true);
        bumpAnswerRevision();
        say("需要你处理",m.text,"failure_visible",false,problemMeta);
      }else if(m.kind==="turn"&&gateway){
        finishGatewayTurn(m.state);
      }else if(m.kind==="interrupted"){
        clearChoices();
        stopSpeech();reply="";
        scheduleIdlePause(true);
        flush();
        view?.render();
      }else if(m.kind==="user_turn"){
        liveTerminalError=null;
        clearOutput();
        clearChoices();
        liveConfirmationNote=false;
        stopSpeech();reply="";
        scheduleIdlePause(true);
        live.stale=false;live.lastAnswer="";live.lastQuestion=false;live.replyRevision=0;live.replyDone=false;live.hasReply=false;live.problem=false;
      }else if(m.kind==="transcript"){
        if(m.role==="user"){
          if(m.after_reply)return;
          scheduleIdlePause(true);
          if(m.final){
            liveTerminalError=null;
            clearOutput();
            clearChoices();
            liveConfirmationNote=false;
            stopSpeech();reply="";
            live.stale=false;live.lastAnswer="";live.lastQuestion=false;live.replyRevision=0;live.replyDone=false;live.hasReply=false;live.problem=false;
          }
          // Mac ADR 0002 parity: never overwrite the island pill with user transcripts.
          return;
        }
        if(live.problem&&live.planning)return;
        if(!live.planning)live.problem=false;
        // Agent reply (streaming partial or final): route strictly to CornerAnswer.
        scheduleIdlePause(true);
        live.hasReply=true;
        const isQ=Boolean(m.question);
        const stripped=stripLegacyConfirmation(m.text,isQ,m.options);
        if(!stripped.text)return;
        live.lastAnswer=stripped.text;
        live.lastQuestion=isQ;
        if(!live.replyRevision||live.replyDone){live.replyRevision=bumpAnswerRevision();live.replyDone=false;}
        if(m.final){
          live.replyDone=true;
          receivedFinalAnswer=true;
          if(gateway&&connected)reply=stripped.text;
          if(!isQ){
            view?.completed?.();
            if(!live.working&&!live.planning)view?.markDone?.();
          }
          if(isQ&&stripped.options.length)showChoices(stripped.options,{liveStream:id});
          else clearChoices();
        }
        showOutput("reply",stripped.text,isQ,"",live.replyRevision,m.final?stripped.options:[]);
        view?.render();
      }else if(m.kind==="audio"&&connected&&!gateway&&prefs().read){
        const bytes=Uint8Array.from(atob(m.pcm),c=>c.charCodeAt(0)), pcm=new Int16Array(bytes.buffer);
        const buffer=ctx.createBuffer(1,pcm.length,24000);
        buffer.copyToChannel(Float32Array.from(pcm,v=>v/32768),0);
        const s=ctx.createBufferSource();s.buffer=buffer;s.connect(ctx.destination);sources.add(s);
        s.onended=()=>{sources.delete(s);s.disconnect();};
        cursor=Math.max(cursor,ctx.currentTime+.025);s.start(cursor);cursor+=buffer.duration;
      }
      }finally{
        syncTaskTokenLimitBusy();
      }
    }
    live=call;state(true);panel("clear");stopSpeech();
    voiceSignal("loading");view?.status("正在连接，麦克风未开","","waking");
    try{
      if(!await attachMicCapture())return;
      await liveListenerReady;
      if(!current())return;
      activeLiveReceive=receive;
      submitted=true;
      const end=await request("live",{...p,micProfile,stream:id,journalId});
      lastLiveStream="";
      if(end?.app_quit){
        silentQuitting=true;
      }else if(current()){
        if(end?.stopped){
          listeningPaused=true;
          view?.render();
        }else if(end?.muted){
          listeningPaused=true;
          // The host joins all final answers in this call. Only publish an unshown current-turn
          // answer that has not been dismissed or superseded by a newer error/problem card.
          if(live?.lastAnswer){
            const rev=live.replyRevision;
            if((!rev||rev===answerRevision)&&(!rev||lastOutput?.revision!==rev)){
              const targetRev=rev||(live.replyRevision=bumpAnswerRevision());
              showOutput("reply",live.lastAnswer,Boolean(live.lastQuestion),"",targetRev);
            }
          }else if(!receivedFinalAnswer&&end?.text&&!live?.problem&&corner?.kind!=="problem"){
            const targetRev=bumpAnswerRevision();
            if(live)live.replyRevision=targetRev;
            showOutput("reply",end.text,false,"",targetRev);
          }
          view?.render();
        }else if(end?.limit&&end?.text){
          bumpAnswerRevision();
          say("需要你处理",end.text,"failure_visible");
        }else{
          view?.render();
        }
      }
    }catch(e){
      if(current()){
        const msg=String(e||"");
        // Clean user stop or double-Esc cancellation never pops a "Needs attention" card.
        if(msg==="已停止。"||msg==="已停止。已派发的操作结果待核对。"||msg==="已连续按两次 Esc 停止。"){
          listeningPaused=true;
          view?.render();
        }else if(liveTerminalError&&(
          liveTerminalError.text===msg
          || ["auth_expired","insufficient_credits","missing_key","raixis_signin","unauthorized","forbidden","another_stardive","owner_mismatch","capture_start","accessibility","screen_unavailable","needs_target","no_target"].includes(liveTerminalError.code)
        )){
          // Structured terminal `turn_error` (`raixis_signin`, `needs_target`, etc.) was already shown;
          // never clobber it with a generic `live_error`/`reconnect` fallback when `request("live")` rejects.
          view?.render();
        }else{
          bumpAnswerRevision();
          if(e?.name==="OverconstrainedError"&&p.micDevice&&!mic)
            say("需要你处理","所选麦克风不可用。请重新连接设备，或在设置 → "+voiceSectionTitle()+" → 语音中选择系统默认。","failure_visible",false,{code:"audio",settingsPane:"voice-settings"});
          else if(msg.startsWith("已停止："))say("已停止",msg.slice(4),"failure_visible",false,{code:"stopped",settingsPane:"settings"});
          else say("需要你处理",msg,"failure_visible",false,{code:"live_error",problemKind:"reconnect",settingsPane:"settings"});
        }
      }
    }
    finally{
      close(true,silentQuitting);
      if(submitted&&!silentQuitting)localStorage.setItem("raixisBalanceRefresh",String(Date.now()));
    }
  }
  addEventListener("storage",e=>{
    if(e.key===prefKey()&&live)live.rescheduleIdlePause?.();
  });
  addEventListener("pagehide",()=>{
    try{
      if(recording){generation++;recording.cancel();}
      if(live){generation++;live.close();panel("stop");}
      if(corner)present(null);
    }finally{
      lastTaskTokenLimitBusy="0";
      try{localStorage.setItem(TASK_TOKEN_LIMIT_BUSY_KEY,"0");}catch{}
    }
  });
  function edit(open,{forConfirm=false}={}){
    if(open&&!cornerEnabled)clearChoices();
    if(open&&(forConfirm||activeConfirmId)){
      if(!confirmInputMode){
        savedDraftBeforeConfirm=input.value||"";
        confirmInputMode=true;
        input.value="";
      }
      input.placeholder=confirmPromptPlaceholder();
    }else if(!open&&confirmInputMode){
      confirmInputMode=false;
      input.value=savedDraftBeforeConfirm;
      savedDraftBeforeConfirm="";
      input.placeholder=defaultPromptPlaceholder();
      input.setCustomValidity?.("");
    }else if(open){
      input.placeholder=defaultPromptPlaceholder();
    }
    editing=open?prefs():null;
    $("editor").hidden=input.hidden=!open; caption.hidden=open;
    if(open){const dest=$("destination");if(dest)dest.textContent=destination(editing);}
    if(!view){
      $("keyboard").innerHTML=svg(open?"M3 3l18 9-18 9 4-9zM7 12h14":"M2 5h20v14H2zM6 9h1m3 0h1m3 0h1m3 0h.1M6 12h1m3 0h1m3 0h1m3 0h.1M8 15h8");
      $("keyboard").title=open?"发送":"打开指令框";
    }
    live?.rescheduleIdlePause?.();
    view?.render();
    Promise.resolve(invoke("island_focus",{focusable:Boolean(open)}))
      .then(()=>{if(open&&editing)input.focus?.();})
      .catch(()=>{});
    if(open)input.focus?.();
  }
  function isTaskTokenLimitBusy(){
    return Boolean(
      recording
      || activeConfirmId
      || corner?.question
      || (live&&!live.closing)
      || (busy&&!live&&!cancellingTask)
    );
  }
  function syncTaskTokenLimitBusy(){
    const busyNow=isTaskTokenLimitBusy();
    const next=busyNow?"1":"0";
    if(lastTaskTokenLimitBusy!==next||isTaskTokenLimitBusyFlag()!==busyNow){
      lastTaskTokenLimitBusy=next;
      try{localStorage.setItem(TASK_TOKEN_LIMIT_BUSY_KEY,next);}catch{}
    }
    if(!busyNow&&pendingTaskTokenLimitRestart){
      pendingTaskTokenLimitRestart=false;
      if(!busy&&!live){if(editing)edit(false);ready();}
    }
  }
  syncTaskTokenLimitBusy();
  function publishActivity(){
    try{
      view?.render();
    }finally{
      const active=busy||!!recording;
      Promise.resolve(invoke("island_activity",{active})).catch(()=>{});
      try{localStorage.setItem("state",active?"处理中":"待命");}catch{}
      syncTaskTokenLimitBusy();
    }
  }
  function state(value){
    if(busy!==value)resetEscape();
    busy=value;$("mic").disabled=busy&&!live?.connected;
    $("keyboard").disabled=(busy&&!live?.connected)||Boolean(live?.working||live?.planning);
    publishActivity();
  }
  function openInput(){
    if(activeConfirmId){
      view?.wake?.();
      edit(!editing,{forConfirm:true});
      return;
    }
    if(live?.working||live?.planning||busy&&!live?.connected||recording)return;
    view?.wake?.();
    edit(true);
  }
  async function submitTask(text,p,{clearInput=false,originDraftId=""}={}){
    const cleaned=String(text||"").trim();
    if(!cleaned)return false;
    if(!p.provider||!p.target){
      input.value=cleaned;
      edit(false);
      bumpAnswerRevision();
      say(
        p.provider?"请选择共享范围":"请选择模型服务",
        p.provider?"请先在设置中选择共享范围，指令已保留。":"请先在设置中选择模型服务，指令已保留。",
        "failure_visible",
        false,
        p.provider
          ?{code:"needs_target",problemKind:"needs_target",settingsPane:"privacy-settings"}
          :{code:"missing_key",problemKind:"generic",settingsPane:"account-settings"}
      );
      panel(p.provider?"privacy-settings":"settings");
      return false;
    }
    const gen=++generation;
    cancellingTask=false;
    clearOutput();clearChoices();
    liveConfirmationNote=false;
    stopSpeech();input.blur?.();
    state(true);edit(false);say("正在理解","","thinking");panel("clear");
    let submitted=false,silentQuitting=false;
    taskProgressAnswer="";taskProgressRevision=0;taskTerminalError=null;lastTaskJournalId="";lastLiveStream="";
    try{
      startLog("submitted",originDraftId||draftId);draftId="";
      lastTaskJournalId=journalId;
      const model=effectiveModel(p), baseUrl=effectiveBaseUrl(p);
      const taskReq={...p,text:cleaned,journalId,...(model?{model}:{}),...(baseUrl?{baseUrl}:{})};
      submitted=true;
      const answer=await request("task",taskReq);
      lastTaskJournalId="";
      if(answer?.app_quit){
        silentQuitting=true;
        return true;
      }
      if(gen!==generation)return true;
      lastFailedTask="";
      if(answer?.stopped){
        if(continuous(p))listeningPaused=true;
        if(view)view.render();else say("已停止","可修改后再次提交");
        return false;
      }
      if(clearInput)input.value="";
      if(!answer?.needs_input&&p.provider==="raixis"&&answer?.completed!==false)view?.markDone?.();
      if(answer?.completed===true&&!answer.needs_input&&p.provider==="raixis")view?.completed?.();
      const stripped=stripLegacyConfirmation(answer?.text||"",Boolean(answer?.needs_input),answer?.options);
      const hasOptions=answer?.needs_input&&stripped.options.length>0;
      // A late task hint can only update a card posted for this request.
      const alreadySent=stripped.text===taskProgressAnswer;
      const currentReply=taskProgressRevision&&taskProgressRevision===answerRevision&&
        lastOutput?.revision===taskProgressRevision&&corner?.kind==="reply"&&
        corner.text===stripped.text&&!activeConfirmId;
      if(hasOptions&&(!alreadySent||currentReply))showChoices(stripped.options);
      if(stripped.text){
        if(!alreadySent){
          bumpAnswerRevision();
          say("回复",stripped.text,"answer_visible",Boolean(answer?.needs_input));
        }else if(answer?.needs_input===true&&currentReply){
          showOutput("reply",stripped.text,true,corner.note);
        }
        const cardId=!alreadySent||currentReply?corner?.id:null;
        readReply(stripped.text,prefs(),error=>{
          if(error&&gen===generation&&cornerEnabled&&cardId&&corner?.id===cardId&&
             corner.kind==="reply"&&corner.text===stripped.text){
            showOutput("reply",stripped.text,corner.question,error);
          }
        });
      }
      return true;
    }catch(e){
      const note=String(e||"");
      if(gen===generation&&(note==="已停止。"||note==="已停止。已派发的操作结果待核对。"||note==="已连续按两次 Esc 停止。")){
        if(continuous(p))listeningPaused=true;
        view?.render();
        return false;
      }
      if(gen===generation && note.startsWith("已尝试提交")){
        if(clearInput)input.value="";
        bumpAnswerRevision();
        say("需要你处理",note,"failure_visible");return true;
      }
      if(gen===generation){
        lastFailedTask=cleaned;
        if(taskTerminalError&&(taskTerminalError.text===note||(taskTerminalError.journalId&&taskTerminalError.journalId===journalId))){
          // Structured terminal error card was already published for this task; refresh retry CTA if applicable.
          if(taskTerminalError.problemKind==="retry"&&corner?.kind==="problem"&&corner.text===taskTerminalError.text){
            showOutput("problem",taskTerminalError.text,false,"",lastOutput?.revision??answerRevision,null,taskTerminalError);
          }
          return false;
        }
        bumpAnswerRevision();
      }
      if(gen===generation && note.startsWith("已停止："))say("已停止",note.slice(4),"failure_visible",false,{code:"stopped",problemKind:"retry",settingsPane:"settings"});
      else if(gen===generation)say("需要你处理",note,"failure_visible",false,{code:"task",problemKind:"retry",settingsPane:"settings"});
      return false;
    }
    finally{
      cancellingTask=false;
      if(!silentQuitting){
        state(false);
        if(submitted&&p.provider==="raixis")localStorage.setItem("raixisBalanceRefresh",String(Date.now()));
      }
    }
  }
  async function send(event){
    const text=input.value.trim(), p=prefs();
    if(!event?.isTrusted||event.repeat||event.isComposing||event.keyCode===229||!editing||!text||recording)return;
    if(activeConfirmId){
      const cid=activeConfirmId;
      try{
        const res=await invoke("confirm_text_reply",{confirmId:cid,text});
        if(res==="approved"||res==="declined"){
          input.value="";
        }else if(res==="unrecognized"&&activeConfirmId===cid){
          input.value="";
          input.setCustomValidity?.(confirmPromptPlaceholder());
          input.reportValidity?.();
        }
      }catch(e){
        if(activeConfirmId===cid){
          input.setCustomValidity?.(String(e||"确认提交失败"));
          input.reportValidity?.();
        }
      }
      return;
    }
    if(busy&&!live?.connected)return;
    if(["scope","target","provider","ollamaModel","mode","confirmRisky"].some(k=>editing[k]!==p[k])
      || effectiveModel(editing)!==effectiveModel(p) || effectiveBaseUrl(editing)!==effectiveBaseUrl(p)){
      edit(false);
      bumpAnswerRevision();
      say("设置已变化","设置已变化，请重新打开指令框（指令已保留）。","failure_visible");return;
    }
    if(live?.connected){
      if([...text].length>2000){
        const limitMsg=globalThis.StarDiveI18n?.t
          ?globalThis.StarDiveI18n.t("连续语音中每条指令最多 2000 字","Each live voice message is limited to 2000 characters",p.uiLanguage)
          :"连续语音中每条指令最多 2000 字";
        input.setCustomValidity(limitMsg);
        input.reportValidity();
        return;
      }
      const call=live;
      call.lastAnswer="";call.lastQuestion=false;call.replyRevision=0;call.replyDone=false;
      clearOutput();clearChoices();edit(false);
      try{
        await invoke("live_text",{stream:call.id,text});
        if(call===live&&input.value.trim()===text)input.value="";
      }catch(e){if(call===live){bumpAnswerRevision();say("需要你处理",String(e),"failure_visible");}}
      return;
    }
    await submitTask(text,p,{clearInput:true});
  }
  let taskProgressAnswer="", taskReplyStreaming=false,taskProgressRevision=0,taskTerminalError=null,lastTaskJournalId="";
  let activeLiveReceive=null,lastLiveStream="",lastLiveGen=0;
  const liveListenerReady=listen("live",ev=>{
    if(activeLiveReceive){activeLiveReceive(ev);return;}
    const m=ev?.payload;
    if(!m||m.kind!=="turn_error"||m.terminal!==true||!m.stream||m.stream!==lastLiveStream||generation!==lastLiveGen||generation===cancelledGeneration)return;
    const problemMeta={code:m.code,problemKind:m.problemKind,settingsPane:m.settingsPane};
    if(corner?.kind==="problem"){
      showOutput("problem",m.text||corner.text,false,"",lastOutput?.revision??answerRevision,null,problemMeta);
    }else if(!(dismissedOutput&&dismissedOutput.revision===answerRevision&&dismissedOutput.kind==="problem")){
      bumpAnswerRevision();
      say("需要你处理",m.text||"操作未完成","failure_visible",false,problemMeta);
    }
  });
  const currentEvent=m=>generation!==cancelledGeneration&&(!m?.journalId||m.journalId===journalId);
  listen("progress",({payload:m})=>{
    const lateTaskError=!busy&&!m?.idleUi&&m?.event==="error"&&m?.terminal===true&&Boolean(m?.journalId)&&m.journalId===lastTaskJournalId;
    if((!busy&&!m?.idleUi&&!lateTaskError)||!currentEvent(m))return;
    const lang=prefs().uiLanguage;
    const tr=(zh,en)=>globalThis.StarDiveI18n?.t?globalThis.StarDiveI18n.t(zh,en,lang):zh;
    const verbs={
      open:tr("打开应用","Open app"),click:tr("点击","Click"),type:tr("输入","Type"),
      press:tr("按键","Press key"),scroll:tr("滚动","Scroll"),move:tr("移动","Move"),
      inspect:tr("查看","Inspect"),drag:tr("拖动","Drag"),wait:tr("等待画面更新","Waiting for screen"),
      do:tr("执行操作","Running action"),done:tr("核对结果","Checking result"),
    };
    // Mac AppState.swift:2912-2927 parity: status updates NEVER clear CornerAnswer or ui.surface!
    if(m.event==="status"){
      if(m.text==="正在执行")view?.status("正在执行","","working");
      else if(m.text==="正在思考")view?.status("正在理解","","thinking");
      else if(m.text==="等你回答")view?.status("等你回答","","waiting");
      return;
    }
    if(m.event==="step"){
      clearChoices();
      if(live?.connected)live.working=true;
      syncTaskTokenLimitBusy();
      // Per #819 parity: never display in-flight failed single steps on the pill while the task continues.
      const rawStepText=String(m.text||"");
      if(m.ok===false||/^失败\s*·|^Failed\s*·/i.test(rawStepText)){
        view?.status("正在理解","","thinking");
        return;
      }
      const verb=String(m.verb||"").toLowerCase();
      say("正在执行",rawStepText||verbs[verb]||"","step");
      return;
    }
    if(m.event==="error"){
      // Terminal-only frontend feedback (#884): non-terminal errors stay silent on Island & Corner Answer.
      if(m.terminal!==true)return;
      taskReplyStreaming=false;
      const problemMeta={code:m.code,problemKind:m.problemKind,settingsPane:m.settingsPane};
      if(!m.idleUi&&m.journalId&&m.journalId===journalId){
        taskTerminalError={journalId:m.journalId,text:m.text||"操作未完成",...problemMeta};
      }
      if(lateTaskError){
        if(corner?.kind==="problem"){
          showOutput("problem",m.text||corner.text,false,"",lastOutput?.revision??answerRevision,null,problemMeta);
        }else if(!(dismissedOutput&&dismissedOutput.revision===answerRevision&&dismissedOutput.kind==="problem")){
          bumpAnswerRevision();
          say("需要你处理",m.text||"操作未完成","failure_visible",false,problemMeta);
        }
        return;
      }
      bumpAnswerRevision();
      say("需要你处理",m.text||"操作未完成","failure_visible",false,problemMeta);
      return;
    }
    if(m.event==="answer"){
      const isQ=Boolean(m.question);
      const stripped=stripLegacyConfirmation(m.text||"",isQ,m.options);
      if(!stripped.text)return;
      if(!taskReplyStreaming)bumpAnswerRevision();
      if(m.final!==false){
        taskProgressAnswer=stripped.text;
        taskProgressRevision=!m.idleUi&&m.journalId&&m.journalId===journalId?answerRevision:0;
        taskReplyStreaming=false;
      }else{
        taskReplyStreaming=true;
      }
      if(isQ&&stripped.options.length)showChoices(stripped.options);
      else if(m.final!==false)clearChoices();
      say("回复",stripped.text,"answer_visible",isQ);
      return;
    }
    say("正在执行",m.text||verbs[m.verb]||"","step");
  });
  listen("input",openInput);
  listen("setup-complete",()=>{
    if(busy||recording||editing||activeConfirmId||corner)return;
    listeningPaused=false;
    view?.wake?.();
    say("发出第一条指令","点麦克风说话，或点键盘打字");
  });
  listen("island-invoke",async ()=>{
    view?.wake?.();
    if(live?.connected||live||recording||busy)return;
    const cur=prefs();
    if(continuous(cur)&&cur.provider==="raixis"){
      try{await liveCall(cur);}
      catch{openInput();}
    }
  });
  listen("voice-toggle",async ()=>{
    if(live?.connected)return live.toggleMute();
    if(live){
      panel("stop");
      return;
    }
    if(recording){
      if(!recording.recorder){generation++;recording.cancel();ready();}
      else if(recording.recorder.state==="recording")recording.recorder.stop();
      return;
    }
    if(busy)return;
    clearChoices();
    stopSpeech();
    const cur=prefs();
    if(continuous(cur))await liveCall(cur);
    else await startSingleVoice();
  });
  listen("task-stop",()=>{
    if(live?.connected){
      live.working=false;
      live.planning=false;
      $("keyboard").disabled=false;
      view?.render();
    }
    syncTaskTokenLimitBusy();
  });
  listen("confirm_request",({payload:m})=>{if(currentEvent(m))showConfirm(m);});
  listen("confirm_dismiss",({payload:m})=>{
    const id=String(m?.confirmId||"");
    if(id&&id!==activeConfirmId)return;
    clearConfirm(id);
    if(m?.approved!==true&&live?.connected){
      liveConfirmationNote=true;
      view?.render();
    }
  });
  listen("ui_surface",({payload:m})=>{islandSurfaceStore?.apply(m);});
  listen("ui_surface_close",({payload:m})=>{islandSurfaceStore?.close(m);});
  listen("ui_surface_escape",()=>{dismissOutput();islandSurfaceStore?.handleEscapeStop();});
  listen("cancel",event=>{
    try{
      resetEscape();cancelledGeneration=++generation;lastTaskJournalId="";lastLiveStream="";clearOutput();clearChoices();clearConfirm();islandSurfaceStore?.handleEscapeStop();stopSpeech();
      listeningPaused=continuous(prefs());pausedByIdleSilence=false;liveConfirmationNote=false;
      if(busy&&!live)cancellingTask=true;
      live?.close();
      recording?.cancel();
      panel("clear");edit(false);
      if(typeof event?.payload==="string"&&event.payload.startsWith("已停止：")){bumpAnswerRevision();say("已停止",event.payload.slice(4),"failure_visible");}
      else if(!view){say("已停止","已执行的操作不会撤销，请核对结果");}
      else view.render();
    }finally{
      syncTaskTokenLimitBusy();
    }
  });
  addEventListener("storage",e=>{
    if(e.key===TASK_TOKEN_LIMIT_BUSY_KEY){
      if(isTaskTokenLimitBusy()&&(e.newValue!=="1"||!isTaskTokenLimitBusyFlag()))syncTaskTokenLimitBusy();
      return;
    }
    if(e.key!==prefKey())return;
    const before=prefs(e.oldValue),after=prefs(e.newValue);
    if(before.uiLanguage!==after.uiLanguage){
      globalThis.StarDiveI18n?.applyDocument?.(document,after.uiLanguage);
      if(islandSurfaceStore?.ephemeral&&!surfaceSlot.hidden)renderIslandSurface();
      view?.render?.();
    }
    if(before.overlayVisible!==after.overlayVisible){
      Promise.resolve(invoke("set_overlay_visible",{visible:!!after.overlayVisible})).catch(()=>{});
    }
    if(before.voiceShortcut!==after.voiceShortcut||before.taskShortcut!==after.taskShortcut){
      syncShortcutPair(after.voiceShortcut,after.taskShortcut);
    }
    if(!after.read)stopSpeech();
    if(before.read!==after.read)live?.syncPlayback?.();
    if(before.voiceShortcut!==after.voiceShortcut||before.taskShortcut!==after.taskShortcut)view?.render();
    const beforeOpts=sessionOptions(before), afterOpts=sessionOptions(after);
    if(e.newValue&&JSON.stringify(beforeOpts)===JSON.stringify(afterOpts))return;
    const {taskTokenLimit:_bLimit,taskTokenLimitExplicit:_bExplicit,...beforeOther}=beforeOpts;
    const {taskTokenLimit:_aLimit,taskTokenLimitExplicit:_aExplicit,...afterOther}=afterOpts;
    const onlyTokenLimitChanged=(beforeOpts.taskTokenLimit!==afterOpts.taskTokenLimit
      ||beforeOpts.taskTokenLimitExplicit!==afterOpts.taskTokenLimitExplicit)
      &&JSON.stringify(beforeOther)===JSON.stringify(afterOther);
    if(onlyTokenLimitChanged){
      if(isTaskTokenLimitBusy()){
        pendingTaskTokenLimitRestart=true;
        return;
      }
      pendingTaskTokenLimitRestart=false;
      if(!busy){if(editing)edit(false);ready();}
      return;
    }
    pendingTaskTokenLimitRestart=false;
    if(live){panel("stop");return;}
    if(!busy){if(editing)edit(false);ready();}
  });
  view=window.createIslandView?.({
    snapshot:()=>({p:prefs(),live,editing,busy,cancelling:cancellingTask,recording,approval:activeConfirmId,card:corner,
      pausedByIdleSilence,listeningPaused,liveConfirmationNote}),
    edit,send,submit:text=>submitTask(text,prefs()),pause:()=>live?.toggleMute(),
    stopTask:()=>panel("stop-task-only"),
    changeMode:mode=>{
      const cur=prefs();
      if(recording||cur.mode===mode)return;
      save({...cur,mode});
      if(live){panel("stop");return;}
      if(editing)edit(true);else ready();
    },
    close:()=>{
      const runningTask=Boolean(live?.working||live?.planning||(busy&&!live&&!recording));
      if(!runningTask&&!recording&&!activeConfirmId&&!(live?.connected&&!live.muted)){
        if(editing)edit(false);
        dismissOutput();
        view.dismiss(true);
      }
    }
  });
  addEventListener("storage",e=>{
    if(e.key===RAIXIS_AUTH_STATE_KEY){syncSigninProblemState(e.newValue);return;}
    if(e.key?.startsWith(prefKey()+"-"))view?.render();
  });
  input.addEventListener?.("input",()=>input.setCustomValidity(""));
  if(!view)$("more").onclick=()=>panel("settings");
  $("keyboard").onclick=e=>input.hidden?openInput():view?edit(false):send(e);
  input.onkeydown=e=>{if(e.isComposing)return;if(e.key==="Enter")send(e);if(e.key==="Escape"){e.stopPropagation?.();edit(false);}};
  $("mic").innerHTML=svg("M9 5a3 3 0 0 1 6 0v7a3 3 0 0 1-6 0zM5 11a7 7 0 0 0 14 0M12 18v4m-4 0h8");
  async function startSingleVoice(){
    clearOutput();edit(false);const gen=++generation, recordingPrefs=prefs();let stream,signal,timer;
    // getUserMedia cannot be aborted. Release the controls now and discard
    // late permission results without touching a newer recording.
    const take={cancel(){
      try{if(take.recorder?.state==="recording")take.recorder.stop();}
      finally{release();}
    }};
    recording=take;publishActivity();
    function release(){
      if(recording!==take)return;
      recording=null;publishActivity();clearTimeout(timer);
      if(signal)signal.close();else voiceSignal("idle");
      stream?.getTracks().forEach(t=>t.stop());
      $("mic").classList.remove("recording");
    }
    try{
      voiceSignal("loading");say("正在连接，麦克风未开","","waking");
      stream=await navigator.mediaDevices.getUserMedia(micOptions(recordingPrefs));
      if(recording!==take){stream.getTracks().forEach(t=>t.stop());return;}
      const parts=[], recorder=new MediaRecorder(stream);
      take.recorder=recorder;
      recorder.ondataavailable=e=>parts.push(e.data);
      recorder.onstop=async()=>{
        if(recording!==take)return;
        stamp("recording_stop");release();
        if(gen!==generation)return;
        const {speech,speechLanguage,asrModel}=recordingPrefs;
        if(speech!==prefs().speech||asrModel!==prefs().asrModel){bumpAnswerRevision();say("需要你处理","语音设置已变化，请重新录音。","failure_visible",false,{code:"audio",settingsPane:"voice-settings"});return;}
        state(true);say("正在理解","","thinking");
        let spokenText="", spokenDraftId="";
        try{
          const ctx=new OfflineAudioContext(1,1,24000);
          const data=await ctx.decodeAudioData(await new Blob(parts).arrayBuffer());
          const pcm=Int16Array.from(data.getChannelData(0).subarray(0,720000),v=>Math.max(-1,Math.min(1,v))*32767);
          let s="";const bytes=new Uint8Array(pcm.buffer);
          for(let i=0;i<bytes.length;i+=4096)s+=String.fromCharCode(...bytes.subarray(i,i+4096));
          if(gen!==generation)return;
          const model=effectiveModel(recordingPrefs),baseUrl=effectiveBaseUrl(recordingPrefs);
          const answer=await request("voice",{...recordingPrefs,pcm:btoa(s),speech,speechLanguage,asrModel,journalId,
            ...(model?{model}:{}),...(baseUrl?{baseUrl}:{})});
          if(gen===generation){
            spokenText=String(answer?.text||"").trim();
            spokenDraftId=journalId;
            if(spokenText)say("正在理解","","thinking");
          }
        }catch(e){if(gen===generation){bumpAnswerRevision();say("需要你处理",String(e),"failure_visible",false,{code:"audio",settingsPane:"voice-settings"});}}
        finally{state(false);}
        if(gen!==generation||!spokenText)return;
        const currentPrefs=prefs();
        if(["scope","target","provider","ollamaModel","mode","confirmRisky","speech","asrModel","speechLanguage"].some(k=>recordingPrefs[k]!==currentPrefs[k])
          || effectiveModel(recordingPrefs)!==effectiveModel(currentPrefs) || effectiveBaseUrl(recordingPrefs)!==effectiveBaseUrl(currentPrefs)){
          input.value=spokenText;
          bumpAnswerRevision();
          say("需要你处理","设置已变化，指令已保留，请确认后再试。","failure_visible");
          return;
        }
        await submitTask(spokenText,currentPrefs,{clearInput:false,originDraftId:spokenDraftId});
      };
      recorder.start();startLog("recording_start");signal=watchCapture(stream,()=>recorder.state==="recording");signal.update();
      timer=setTimeout(()=>{if(recorder.state==="recording")recorder.stop();},30000);
      $("mic").classList.add("recording");say("正在听","","listening");
    }catch(e){
      if(recording!==take)return;
      release();
      bumpAnswerRevision();
      say("需要你处理",e.name==="OverconstrainedError"?"所选麦克风不可用，请重新选择设备。":"无法录音，请检查系统麦克风权限。","failure_visible",false,{code:"audio",settingsPane:"voice-settings"});
    }
  }
  $("mic").onclick=async event=>{
    if(!event.isTrusted)return;
    if(live?.connected){
      await live.toggleMute();
      return;
    }
    if(recording){
      if(!recording.recorder){generation++;recording.cancel();ready();}
      else if(recording.recorder.state==="recording")recording.recorder.stop();
      return;
    }
    if(busy)return;
    clearChoices();
    stopSpeech();
    if(continuous(prefs()))return liveCall(prefs());
    await startSingleVoice();
  };
  Promise.resolve(invoke("set_overlay_visible",{visible:!!prefs().overlayVisible})).catch(()=>{});
  syncShortcutPair(prefs().voiceShortcut,prefs().taskShortcut);
  globalThis.StarDiveI18n?.applyDocument?.(document,prefs().uiLanguage);
  publishActivity();ready();edit(false);
}
invoke("official_build").then(value=>{
  official=value!==false;
  globalThis.__STARDIVE_PREF_KEY__=prefKey();
  if(!official)Object.assign(defaults,{provider:"ollama",ollamaModel:"qwen3-vl:4b-instruct",speech:"local"});
  if($("settings")){
    if(!official)verifyStoredEndpoints().then(()=>settings());
    else settings();
  }else{
    island();
  }
},()=>{
  try{localStorage.setItem(TASK_TOKEN_LIMIT_BUSY_KEY,"0");}catch{}
  // Without the edition we cannot safely select a preference store.
  if($("settings"))$("settings").textContent="无法识别应用版本，已暂停操作。请重启 StarDive。";
  else ($("caption").querySelector?.("strong")||$("caption").firstElementChild).textContent="无法识别应用版本，已暂停操作";
});
