// One non-activating view of the current session. No reply history or network access.
(()=>{
  "use strict";
  const {core:{invoke},event:{listen}}=window.__TAURI__;
  const $=id=>document.getElementById(id);
  const card=$("card"),body=$("reading"),fade=$("readingFade"),actions=$("actions"),copy=$("copy");
  let current=null,version=0,rendered=0,visibleId=null,timeout,feedback,surfaceTick=null,surfaceUpdates=[];
  function stopSurfaceTick(){
    if(surfaceTick){clearInterval(surfaceTick);surfaceTick=null;}
    surfaceUpdates=[];
  }
  const emit=(action,data=null,id=current?.id)=>invoke("answer_event",{id,action,data});
  let answerPrefKey="prefs";
  globalThis.__STARDIVE_PREF_KEY__=answerPrefKey;
  function currentLangPref(){
    try{
      const raw=localStorage.getItem(answerPrefKey)||localStorage.getItem("prefs")||localStorage.getItem("prefs-oss")||"{}";
      return JSON.parse(raw)?.uiLanguage||"system";
    }catch{return "system";}
  }
  const tr=(zh,en)=>globalThis.StarDiveI18n?.t?globalThis.StarDiveI18n.t(zh,en,currentLangPref()):zh;
  function node(tag,text,cls){
    const el=document.createElement(tag);
    if(text!=null)el.textContent=text;
    if(cls)el.className=cls;
    return el;
  }
  // The model may format text but cannot supply HTML or clickable links.
  function inline(el,text){
    const tokens=/`([^`]+)`|\*\*([^*]+)\*\*|__([^_]+)__|\*([^*]+)\*|_([^_]+)_|!?\[([^\]]+)\]\([^)]*\)|<(https?:\/\/[^>]+)>/g;
    let start=0;
    for(const m of text.matchAll(tokens)){
      el.append(text.slice(start,m.index));
      if(m[1])el.append(node("code",m[1]));
      else if(m[2]||m[3])el.append(node("strong",m[2]||m[3]));
      else if(m[4]||m[5])el.append(node("em",m[4]||m[5]));
      else el.append(m[6]||m[7]);
      start=m.index+m[0].length;
    }
    el.append(text.slice(start));
  }
  // Same block grammar as FreefallCore.AnswerBlock.
  function read(text){
    let code=null,paragraph=[];
    const flush=()=>{
      if(!paragraph.length)return;
      const p=node("div");inline(p,paragraph.join(" "));body.append(p);paragraph=[];
    };
    for(const raw of text.replaceAll("\r\n","\n").split("\n")){
      const line=raw.trim();
      if(line.startsWith("```")){
        if(code){body.append(node("pre",code.join("\n")));code=null;}
        else{flush();code=[];}
        continue;
      }
      if(code){code.push(raw);continue;}
      const item=/^(#{1,3}|[-*•]|(\d{1,3})[.)])\s+(.+)$/.exec(line);
      if(line&&!item&&line!=="---"&&line!=="***"){paragraph.push(line);continue;}
      flush();
      if(!line)continue;
      if(!item){body.append(node("hr"));continue;}
      if(item[1][0]==="#"){
        const heading=node("div",null,"heading level"+item[1].length);
        inline(heading,item[3]);body.append(heading);
      }else{
        const row=node("div",null,"item"),label=node("span");
        inline(label,item[3]);
        row.append(node("span",item[2]?Number(item[2])+".":"•",item[2]?"marker number":"marker"),label);
        body.append(row);
      }
    }
    if(code)body.append(node("pre",code.join("\n")));
    flush();
  }
  function renderOutline(outline){
    if(outline.title)body.append(node("div",outline.title,"outlineTitle"));
    const items=Array.isArray(outline.items)?outline.items:[];
    items.forEach((line,idx)=>{
      const row=node("div",null,"outlineRow");
      row.style.animationDelay=(idx*45)+"ms";
      row.append(node("span",null,"outlineDot"),node("span",String(line)));
      body.append(row);
    });
  }
  function syncFade(){
    if(!fade)return;
    const show=current?.kind==="reply"&&!(current.options?.length)&&body.scrollHeight>body.clientHeight+4
      &&body.scrollTop+body.clientHeight<body.scrollHeight-4;
    fade.hidden=!show;
  }
  body.addEventListener("scroll",syncFade,{passive:true});
  function action(label,event,data,cls=""){
    const b=node("button",label,cls);b.title=label;
    b.onclick=e=>{if(e.isTrusted)emit(event,data).catch(()=>{});};
    actions.append(b);
  }
  function dismiss(){
    if(current&&current.kind!=="approval")emit("dismiss").catch(()=>{});
  }
  function islandHoldingCorner(){
    try{return localStorage.getItem("island-hold-corner")==="1";}catch{return false;}
  }
  function arm(){
    clearTimeout(timeout);
    if(current?.kind==="reply"&&!current.question&&!card.matches(":hover")&&!islandHoldingCorner())
      timeout=setTimeout(dismiss,14000);
  }
  addEventListener("resize",syncFade);
  card.onpointerenter=()=>clearTimeout(timeout);
  card.onpointerleave=arm;
  $("dismiss").onclick=e=>{if(e.isTrusted)dismiss();};
  addEventListener("keydown",e=>{
    if(e.key==="Escape"&&!e.repeat){
      if(current?.kind==="approval")emit("decline").catch(()=>{});
      else dismiss();
    }
  });
  copy.onclick=async e=>{
    if(!e.isTrusted||current?.kind!=="reply")return;
    const id=current.id,ok=await emit("copy").then(()=>true,()=>false);
    if(current?.id!==id)return;
    const label=ok?tr("已复制","Copied"):tr("复制失败","Copy failed");
    copy.lastElementChild.textContent=label;
    copy.classList.toggle("copied",ok);
    copy.title=label;
    clearTimeout(feedback);feedback=setTimeout(resetCopy,1800);
  };
  function resetCopy(){
    const label=tr("复制","Copy");
    copy.title=label;copy.classList.remove("copied");copy.lastElementChild.textContent=label;
  }
  actions.onwheel=e=>{if(Math.abs(e.deltaY)>Math.abs(e.deltaX))actions.scrollLeft+=e.deltaY;};
  let needsLayout=false;
  async function update(force=false){
    // A later same-sequence read must still apply a pending language change.
    needsLayout ||= force;
    const request=++version;
    const next=await invoke("answer_current");
    const sameId=Boolean(next&&current&&next.id===current.id);
    const sameSeq=sameId&&(next.seq??0)===(current.seq??0);
    if(request!==version||(!needsLayout&&((!next&&!current)||sameSeq)))return;
    needsLayout=false;
    // An identical snapshot may arrive while layout or the first paint is pending.
    // Only a replacement render should retire those callbacks.
    rendered=request;
    clearTimeout(timeout);clearTimeout(feedback);resetCopy();stopSurfaceTick();
    const keepScroll=sameId||(next?.entry&&current?.entry?.surface.surfaceId===next.entry.surface.surfaceId);
    const scroll=keepScroll?body.scrollTop:0;
    const hadSelection=sameId&&Boolean(window.getSelection?.()?.toString?.());
    current=next;
    body.replaceChildren();actions.replaceChildren();card.hidden=!next;
    if(fade)fade.hidden=true;
    if(!next){visibleId=null;return;}
    const {kind,text,question,options=[],entry,id,outline,problemKind,problemState}=next;
    card.dataset.kind=kind;
    card.style.maxWidth="none";
    card.style.maxHeight="none";
    $("wordmark").hidden=kind==="problem";
    $("attention").hidden=kind!=="problem";
    if(kind==="problem"){
      $("attention").textContent=problemKind==="raixis_signin"
        ?tr("登录锐识账号","Sign in to Raixis")
        :tr("需要你处理","Needs attention");
    }
    $("waiting").hidden=kind!=="approval"&&!question;
    $("waiting").textContent=tr("等你回答","Waiting for your answer");
    $("note").textContent=next.note||"";
    $("note").hidden=!next.note;
    copy.hidden=kind!=="reply";
    $("dismiss").hidden=kind==="approval";
    if(kind==="surface"){
      // Only the corresponding control index goes back to the session owner.
      surfaceUpdates=[];
      const surface=window.StarDiveSurface.renderEntryDom(document,entry,{},{compact:false,timerUpdates:surfaceUpdates});
      surface.querySelectorAll("button").forEach((b,i)=>{
        const isKvCopy=Boolean(b.closest(".sf-kv-actions")&&b.classList.contains("sf-btn-secondary"));
        b.onclick=e=>{
          if(!e.isTrusted)return;
          if(isKvCopy){
            clearTimeout(b._copyTimer);
            b.textContent=tr("已复制","Copied");
            b._copyTimer=setTimeout(()=>{if(b.isConnected)b.textContent=tr("复制","Copy");},1200);
          }
          emit("surface",i,id).catch(()=>{});
        };
      });
      body.append(surface);
      if(surfaceUpdates.length){
        surfaceTick=setInterval(()=>{
          if(current?.id!==id||!current.entry)return stopSurfaceTick();
          const now=Date.now()/1000;
          let active=false;
          for(const cd of Object.values(current.entry.countdowns||{})){
            if(!cd.isPaused&&!cd.isFinished&&cd.deadline!=null){
              const rem=cd.deadline-now;
              if(rem<=0){cd.remaining=0;cd.isFinished=true;cd.deadline=null;}
              else{cd.remaining=rem;active=true;}
            }
          }
          for(const sw of Object.values(current.entry.stopwatches||{})){
            if(!sw.isPaused&&sw.startedAt!=null){
              sw.elapsed=Math.max(0,now-sw.startedAt);
              active=true;
            }
          }
          for(const fn of surfaceUpdates)fn();
          if(!active)stopSurfaceTick();
        },200);
      }
    }else if(kind==="reply"){
      if(outline&&Array.isArray(outline.items))renderOutline(outline);
      else read(text);
      options.forEach((opt,i)=>action(opt,"choose",i));
    }else{
      body.textContent=text;
      if(kind==="problem"){
        // CornerAnswer.swift problem action routing (1:1 parity).
        if(problemKind==="raixis_signin"){
          if(problemState==="signing_in"){
            action(tr("取消","Cancel"),"cancel-login");
            action(tr("账号设置","Account settings"),"account-settings");
          }else if(problemState==="signin_failed"){
            action(tr("重试登录锐识账号","Retry Raixis sign-in"),"login",null,"primary");
            action(tr("刷新","Refresh"),"refresh-account");
            action(tr("账号设置","Account settings"),"account-settings");
          }else{
            action(tr("登录锐识账号","Sign in with Raixis"),"login",null,"primary");
            action(tr("账号设置","Account settings"),"account-settings");
          }
        }else{
          if(problemKind==="needs_target"){
            action(tr("选择屏幕…","Choose screen…"),"privacy-settings",null,"primary");
          }else if(problemKind==="reconnect"){
            action(tr("重新连接","Reconnect"),"reconnect",null,"primary");
          }else if(problemKind==="retry"){
            action(tr("重试上次指令","Retry request"),"retry",null,"primary");
          }
          action(tr("查看设置","Settings"),"settings");
          action(tr("反馈此问题","Report issue"),"feedback",null,"trailing");
        }
      }
    }
    actions.hidden=!actions.childElementCount;
    const extra=kind==="reply"&&options.length?40:0;
    const [low,high,chrome]=kind==="surface"?[172,340,124]:kind==="problem"?[116,198,130]:[116+extra,268+extra,84+extra];
    body.style.flex="none";
    const padBottom=parseFloat(getComputedStyle(body).paddingBottom)||0;
    const measured=Math.ceil(Math.max(body.scrollHeight,body.getBoundingClientRect().height))-padBottom+chrome;
    const height=Math.round(Math.min(high,Math.max(low,Number.isFinite(measured)?measured:low)));
    body.style.flex="";
    card.style.height=height+"px";
    body.scrollTop=scroll;
    syncFade();
    // Always sync measured height back to native answer.rs because answer_publish resets
    // omitted height to the kind default on every in-place streaming update (`sameId === true`).
    await emit("layout",height,id);
    if(request!==rendered||current?.id!==id)return;
    card.style.maxWidth="";
    card.style.maxHeight="";
    if(hadSelection)body.scrollTop=scroll;
    syncFade();
    arm();
    if(visibleId!==id){
      requestAnimationFrame(()=>requestAnimationFrame(()=>{
        if(request===rendered&&current?.id===id){
          visibleId=id;
          syncFade();
          emit("visible",null,id).catch(()=>{});
        }
      }));
    }
  }
  // Startup and a visibility change can race the first publication. Always
  // re-read the owner snapshot instead of replaying a stale event payload.
  const refresh=(force=false)=>update(force).catch(()=>{});
  let appliedLang=null;
  function syncAnswerLanguage(){
    const pref=currentLangPref();
    const lang=globalThis.StarDiveI18n?.resolveLang?.(pref)||pref;
    if(lang===appliedLang)return false;
    appliedLang=lang;
    globalThis.StarDiveI18n?.applyDocument?.(document,pref);
    resetCopy();
    return true;
  }
  Promise.resolve(invoke("official_build")).then(isOff=>{
    const nextKey=isOff===false?"prefs-oss":"prefs";
    answerPrefKey=nextKey;
    globalThis.__STARDIVE_PREF_KEY__=answerPrefKey;
    if(syncAnswerLanguage()&&current)refresh(true);
  }).catch(()=>{syncAnswerLanguage();});
  syncAnswerLanguage();
  addEventListener("storage",e=>{
    if(e.key===answerPrefKey&&syncAnswerLanguage())refresh(true);
    else if(e.key==="island-hold-corner"){
      if(e.newValue==="1")clearTimeout(timeout);
      else arm();
    }
  });
  document.addEventListener("visibilitychange",()=>{if(!document.hidden)refresh(false);});
  listen("answer_changed",()=>refresh(false)).then(()=>refresh(false));
})();
