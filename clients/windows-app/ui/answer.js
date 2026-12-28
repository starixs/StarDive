// One non-activating view of the current session. No reply history or network access.
(()=>{
  "use strict";
  const {core:{invoke},event:{listen}}=window.__TAURI__;
  const $=id=>document.getElementById(id);
  const card=$("card"),body=$("reading"),actions=$("actions"),copy=$("copy");
  let current=null,version=0,timeout,feedback;
  const emit=(action,data=null,id=current?.id)=>invoke("answer_event",{id,action,data});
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
  function action(label,event,data){
    const b=node("button",label);b.title=label;
    b.onclick=e=>{if(e.isTrusted)emit(event,data).catch(()=>{});};
    actions.append(b);
  }
  function dismiss(){
    if(current&&current.kind!=="approval")emit("dismiss").catch(()=>{});
  }
  function arm(){
    clearTimeout(timeout);
    if(current?.kind==="reply"&&!current.question&&!card.matches(":hover"))
      timeout=setTimeout(dismiss,14000);
  }
  card.onpointerenter=()=>clearTimeout(timeout);
  card.onpointerleave=arm;
  $("dismiss").onclick=e=>{if(e.isTrusted)dismiss();};
  addEventListener("keydown",e=>{if(e.key==="Escape"&&!e.repeat)dismiss();});
  copy.onclick=async e=>{
    if(!e.isTrusted||current?.kind!=="reply")return;
    const id=current.id,ok=await emit("copy").then(()=>true,()=>false);
    if(current?.id!==id)return;
    copy.lastElementChild.textContent=ok?"已复制":"复制失败";
    copy.classList.toggle("copied",ok);
    copy.title=ok?"已复制":"复制失败";
    clearTimeout(feedback);feedback=setTimeout(resetCopy,1800);
  };
  function resetCopy(){copy.title="复制";copy.classList.remove("copied");copy.lastElementChild.textContent="复制";}
  actions.onwheel=e=>{if(Math.abs(e.deltaY)>Math.abs(e.deltaX))actions.scrollLeft+=e.deltaY;};
  async function update(){
    const request=++version;
    const next=await invoke("answer_current");
    if(request!==version||next?.id===current?.id)return;
    clearTimeout(timeout);clearTimeout(feedback);resetCopy();
    const scroll=next?.entry&&current?.entry?.surface.surfaceId===next.entry.surface.surfaceId?body.scrollTop:0;
    current=next;
    body.replaceChildren();actions.replaceChildren();card.hidden=!next;
    if(!next)return;
    const {kind,text,question,options=[],entry,id}=next;
    card.dataset.kind=kind;
    card.style.maxWidth="none";
    $("wordmark").hidden=kind==="problem";
    $("attention").hidden=kind!=="problem";
    $("waiting").hidden=kind!=="approval"&&!question;
    $("note").textContent=next.note||"";
    copy.hidden=kind!=="reply";
    $("dismiss").hidden=kind==="approval";
    if(kind==="surface"){
      // Only the corresponding control index goes back to the session owner.
      const surface=window.StarDiveSurface.renderEntryDom(document,entry,{}, {compact:false});
      surface.querySelectorAll("button").forEach((b,i)=>{
        b.onclick=e=>{if(e.isTrusted)emit("surface",i,id).catch(()=>{});};
      });
      body.append(surface);
    }else if(kind==="reply"){
      read(text);
      options.forEach((opt,i)=>action(opt,"choose",i));
    }else{
      body.textContent=text;
      if(kind==="problem"){
        action("查看设置","settings");
        action("反馈此问题","feedback");
      }
    }
    actions.hidden=!actions.childElementCount;
    const extra=kind==="reply"&&options.length?40:0;
    const [low,high,chrome]=kind==="surface"?[172,340,124]:kind==="problem"?[116,198,130]:[116+extra,268+extra,84+extra];
    body.style.flex="none";
    const height=Math.min(high,Math.max(low,Math.ceil(body.getBoundingClientRect().height)-parseFloat(getComputedStyle(body).paddingBottom)+chrome));
    body.style.flex="";
    card.style.height=height+"px";
    body.scrollTop=scroll;
    await emit("layout",height,id);
    if(current?.id!==id)return;
    card.style.maxWidth="";
    arm();
    requestAnimationFrame(()=>requestAnimationFrame(()=>{
      if(current?.id===id)emit("visible",null,id).catch(()=>{});
    }));
  }
  // Startup and a visibility change can race the first publication. Always
  // re-read the owner snapshot instead of replaying a stale event payload.
  const refresh=()=>update().catch(()=>{});
  document.addEventListener("visibilitychange",()=>{if(!document.hidden)refresh();});
  listen("answer_changed",refresh).then(refresh);
})();
