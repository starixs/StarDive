// IslandMark, RosePath and VoiceprintWaveMath from the Mac client.
function islandMotion(mark,wave){
  const ctx=mark.getContext("2d");
  // StarixsEmblem in SeedMark.swift, normalized to a 100-unit square.
  const seed=new Path2D("M46.41 2.39C18.94 6.39 0.89 36.7 10.16 63.3C10.95 65.52 11.1 65.48 15.05 61.58C20.34 56.39 20.5 56.11 19.7 53.65C17.22 45.73 19.74 32.48 25.39 24.07C40.99 0.83 71.56 0.39 89.24 23.11C90.76 25.04 89.86 23.18 87.96 20.37C78.72 6.85 62.89 0 46.41 2.39ZM76.54 23.18C75.74 25.95 74.22 27.74 71.67 29.03C69.6 30.02 69.07 30.71 70.32 30.71C72.68 30.71 75.62 33.9 76.82 37.71C77.07 38.47 77.73 38.54 77.73 37.81C77.73 35.8 80.7 32.24 83.36 31.07C85.24 30.23 85.4 29.83 83.98 29.51C81.54 28.99 78.35 25.52 77.87 22.87C77.52 21.09 77.14 21.2 76.54 23.18ZM53.68 21.96C48.95 22.94 39.67 25.36 39.67 25.56C39.67 25.74 40.6 25.88 41.76 25.88C45.21 25.88 47.17 27.05 46.77 28.89C46.59 29.72 39.47 40.03 26.04 58.91C21.92 64.68 17.88 69 15.22 70.49C13.35 71.54 13.35 71.5 15.67 75.2C18.43 79.67 17.99 79.42 21.76 78.14C30.58 75.06 30.99 74.58 50.22 46.28C52.47 42.97 55.92 37.96 57.87 35.18C63.95 26.5 64.3 25.74 62.99 23.84C61.77 22.1 57.25 21.2 53.68 21.96ZM91.05 38.95C87.72 41.66 77.41 49.36 74.79 51.13C67.93 55.72 67.21 55.35 60.95 43.59C59.66 41.23 59.91 41.09 56.39 46.17C50.04 55.38 50.43 53.72 53.68 58.94C59.87 68.81 64.27 68.31 81.15 55.86C83.94 53.79 84.02 53.79 83.75 56.55C83.32 60.68 81.98 65.25 79.8 69.64C69.07 91.46 46.31 97.89 25.28 85.03C21.95 83 22.1 83.78 25.55 86.66C38.87 97.75 55.04 100 69.93 92.84C88.07 84.13 99.11 61.74 94.87 42.14C93.67 36.59 93.81 36.7 91.05 38.95Z");
  const reduced=matchMedia("(prefers-reduced-motion:reduce)");
  const envelope=[.58,.86,1,.86,.58],offsets=[0,1.15,2.35,3.55,4.75];
  const heights=xs=>xs.forEach((h,i)=>wave.children[i].style.height=Math.max(3,14*h)+"px");
  heights([.30,.56,.72,.50,.28]);
  let signal,active=false,frame,last=0,start=0,level=0;
  function draw(ms){
    if(ms-last<33){frame=requestAnimationFrame(draw);return;}
    last=ms;
    const t=(ms-start)/1000,quiet=reduced.matches;
    if(active){
      heights(quiet?[.42,.78,.96,.72,.4]:offsets.map((p,i)=>{
        const a=.5+.5*Math.sin(t*4.6+p),b=.5+.5*Math.sin(t*7.3-p*.7);
        return Math.min(1,.28+level*.2+(.24+level*.48)*(a*.72+b*.28)*envelope[i]);
      }));
    }
    ctx.setTransform(mark.width/64,0,0,mark.height/64,0,0);
    ctx.clearRect(0,0,64,64);
    ctx.fillStyle=ctx.strokeStyle="white";
    ctx.lineCap=ctx.lineJoin="round";
    const terminal=signal==="done"||signal==="error";
    if(signal==="idle"){
      ctx.translate(6,6);ctx.scale(.52,.52);ctx.fill(seed);
    }else if(terminal){
      const ok=signal==="done",progress=quiet?1:Math.min(1,t/.42);
      ctx.lineWidth=4.8;
      ctx.setLineDash([progress*47,50]);
      ctx.stroke(new Path2D(ok?"M17 33L27 43L47 22":"M21 21L43 43M43 21L21 43"));
      ctx.setLineDash([]);
    }else{
      const [k,speed,trail]=signal==="working"?[5,96,.22]:signal==="thinking"?[3,60,.28]:signal==="waiting"?[2,26,.42]:[0,60,.28];
      const span=k%2?Math.PI:2*Math.PI;
      const point=u=>{
        const a=span*u,r=k?26*Math.cos(k*a):19.5+2.2*Math.cos(2*a-.65);
        return [32+r*Math.sin(a),32-r*Math.cos(a)];
      };
      if(k===5){ctx.translate(32,32);ctx.rotate(quiet?0:t*.9);ctx.translate(-32,-32);}
      ctx.globalAlpha=k===2?.096:.16;
      ctx.lineWidth=2.8;
      ctx.beginPath();
      for(let i=0;i<=200;i++)ctx.lineTo(...point(i/200));
      ctx.stroke();
      const head=(quiet ? .4 : t)*speed/(k===5?273:k===3?174:k===2?252:124);
      for(let i=1;i<=36;i++){
        const u=i/36,a=head-trail*(1-u);
        ctx.globalAlpha=u**1.6;
        ctx.lineWidth=5.2*u**1.1;
        ctx.beginPath();ctx.moveTo(...point(a-trail/36));ctx.lineTo(...point(a));ctx.stroke();
      }
      ctx.globalAlpha=1;
    }
    if(!quiet&&(active||signal!=="idle"&&(!terminal||t<.45)))frame=requestAnimationFrame(draw);
  }
  function update(next,on){
    if(next===signal&&active===on)return;
    active=on;signal=next;wave.dataset.active=String(active);
    cancelAnimationFrame(frame);
    start=performance.now();last=-100;draw(start);
  }
  reduced.onchange=()=>{const next=signal;signal=null;update(next,active);};
  return {update,volume:rms=>{level=Math.max(0,Math.min(1,(Number(rms)||0)*5));}};
}

// Render from the session owned by app.js. No microphone or task is started by rendering.
function createIslandView({snapshot,edit,send,submit,changeMode,pause,close}){
  const pill=$("voiceSignal").parentElement,menu=$("islandMenu"),wave=$("wave");
  const motion=islandMotion($("voiceSignal").firstElementChild,wave);
  const mic=$("mic"),keyboard=$("keyboard"),more=$("more"),prompt=$("prompt"),go=$("sendCommand");
  const starters=$("starters"),suggestions=[
    "帮我总结当前屏幕里的重点内容，并用三点列出",
    "帮我把当前窗口里的主要信息整理成待办清单，先给我看结果",
    "帮我检查当前屏幕里这段文字，给出更清晰简练的改写建议"
  ];
  const starterKey=prefKey()+"-starters";
  const taskCount=()=>Number(localStorage.getItem(starterKey+"-done")||0);
  starters.querySelectorAll("button").forEach((b,i)=>{
    b.title=suggestions[i]||"收起新手建议";
    b.onclick=e=>{
      if(!e.isTrusted)return;
      if(!suggestions[i]){localStorage.setItem(starterKey+"-closed","1");render();return;}
      if(!starters.hidden)submit(suggestions[i]);
    };
  });
  function eligible(p){
    return p.provider==="raixis"&&localStorage.getItem(prefKey()+"-setup-seen")==="1"
      &&localStorage.getItem(starterKey)==="1"&&!localStorage.getItem(starterKey+"-closed")&&taskCount()<3;
  }
  const resize=height=>invoke("island_resize",{height}).catch(()=>{});
  let lastHeight=82,leave,idleTimer,doneTimer,lastCardId,done=false,hovering=false;
  function size(){
    const height=menu.hidden?(starters.hidden||!handle.hidden?82:110):472;
    if(lastHeight!==height){lastHeight=height;resize(height);}
  }
  function hideMenu(){
    clearTimeout(leave);menu.hidden=true;more.setAttribute("aria-expanded","false");size();
    armDismiss();
  }
  function openMenu(){
    if(!menu.hidden){hideMenu();return;}
    clearTimeout(idleTimer);
    const {p,live,busy,recording,card}=snapshot();
    menu.replaceChildren();
    const divider=()=>menu.append(document.createElement("hr"));
    function item(label,path,action,disabled=false,cls=""){
      const b=document.createElement("button"),span=document.createElement("span");
      b.setAttribute("role","menuitem");b.className=cls;b.disabled=disabled;
      b.innerHTML=svg(path);span.textContent=label;b.append(span);b.title=label;
      b.onclick=e=>{if(e.isTrusted){hideMenu();action();}};
      menu.append(b);
    }
    for(const mode of ["drive","background"]){
      item(names[mode],mode==="drive"?"M4 3l16 9-7 1-3 7z":"M3 4h18v13H3zM8 21h8M12 17v4",
        ()=>changeMode(mode),busy||!!recording,p.mode===mode?"selected":"");
    }
    divider();
    item("共享一个屏幕："+(p.target==="pointer"?"鼠标所在屏":(p.label||"选择屏幕")),"M3 4h18v16H3zM3 9h18",()=>panel("privacy-settings"));
    divider();
    if(live?.connected&&!live.muted)item("暂停聆听","M3 3l18 18M9 4a3 3 0 0 1 6 0v6M5 11a7 7 0 0 0 10 6M12 18v4",pause);
    if(card?.kind==="reply"){
      item("放入草稿","M3 21l5-1L21 7l-4-4L4 16z",()=>{prompt.value=card.text;edit(true);},!!prompt.value||card.text.length>2000);
      item("插入到先前的输入框","M4 5h16M4 12h8M4 19h8M18 12v9m-4-4h8",
        ()=>invoke("answer_insert",{text:card.text}).catch(()=>edit(true)),busy||card.text.length>2000);
    }
    if(card?.kind==="problem")item("反馈此问题","M12 6v7m0 4v.1M12 2a10 10 0 1 0 .1 0",()=>panel("feedback"));
    item(official?"账号与语音…":"模型与语音…","M4 10v4m5-9v14m5-17v20m5-13v6",()=>panel("voice-settings"));
    item("关闭最近一条标注","M8 4L3 9l5 5M3 9h10a6 6 0 0 1 0 12",()=>panel("dismiss-latest"));
    divider();
    item("任务记录","M12 2a10 10 0 1 0 .1 0M12 6v6l4 2",()=>panel("history"));
    item("设置…","M3 7h18M3 17h18M8 4v6m8 4v6",()=>panel("general-settings"));
    if(!busy&&!recording)item("收起小岛","M5 5l14 14M19 5 5 19",close);
    divider();
    item("退出 StarDive","M12 2v10M7 5a9 9 0 1 0 10 0",()=>panel("quit"),false,"quit");
    const rect=more.getBoundingClientRect();
    menu.style.left=Math.max(6,rect.right-268)+"px";
    menu.style.top=Math.round(rect.bottom+21)+"px";
    menu.hidden=false;more.setAttribute("aria-expanded","true");size();
  }
  more.onclick=openMenu;
  $("foldIsland").onclick=close;
  go.onclick=send;
  prompt.oninput=()=>{go.disabled=!prompt.value.trim();};
  document.addEventListener("pointerdown",e=>{
    if(!menu.hidden&&!menu.contains(e.target)&&!more.contains(e.target))hideMenu();
  });
  const handle=$("islandHandle");
  let hoverDelay;
  function canShrink({busy,recording,editing,card,approval,live}){
    return menu.hidden&&!recording&&!editing&&!card&&!approval&&!live?.pendingAudio&&
      !pill.matches(".has-choices,.has-surface,.has-confirm")&&
      (!busy||live?.connected&&live.muted&&!live.working&&!live.planning&&!live.hearing);
  }
  function setCompact(compact){
    if(compact===!handle.hidden)return;
    clearTimeout(hoverDelay);
    clearTimeout(idleTimer);
    handle.hidden=!compact;
    pill.toggleAttribute("data-compact",compact);
    size();
  }
  function collapse(){
    if(canShrink(snapshot()))setCompact(true);
  }
  function expand(){
    setCompact(false);
    armDismiss();
  }
  // The native hit test also wakes a click-through WebView with no DOM mousemove.
  function hover(inside){
    if(hovering===inside)return;
    hovering=inside;
    clearTimeout(hoverDelay);
    clearTimeout(leave);
    if(inside&&!handle.hidden)hoverDelay=setTimeout(expand,140);
    if(!inside&&!menu.hidden)leave=setTimeout(hideMenu,450);
    armDismiss();
  }
  listen("island-hover",({payload:inside})=>hover(inside));
  pill.addEventListener("pointerenter",e=>{if(e.pointerType==="mouse")hover(true);});
  pill.addEventListener("pointerleave",()=>hover(false));
  handle.onpointerdown=()=>clearTimeout(hoverDelay);
  handle.onclick=expand;
  addEventListener("keydown",e=>{
    if(!menu.hidden&&e.key==="Escape"){e.stopImmediatePropagation();hideMenu();}
  },true);
  function armDismiss(){
    clearTimeout(idleTimer);
    const state=snapshot();
    if(!canShrink(state)){
      setCompact(false);
      return;
    }
    if(hovering||!handle.hidden)return;
    idleTimer=setTimeout(()=>{if(!hovering)collapse();},continuous(state.p)?6000:12000);
  }
  const head=$("caption").querySelector("strong"),sub=$("caption").lastElementChild;
  let title="",detail="",stage="";
  function render(){
    const {p,busy,recording,live,editing,approval,card}=snapshot();
    armDismiss();
    if(card?.id!==lastCardId){
      lastCardId=card?.id;
      clearTimeout(doneTimer);
      done=card?.kind==="reply"&&!card.question;
      if(done)doneTimer=setTimeout(()=>{done=false;render();},960);
    }
    const unified=continuous(p),connected=!!live?.connected,muted=!!live?.muted;
    const task=!!approval||!!live?.working||!!live?.planning||busy&&!live&&!recording&&!card;
    const active=connected&&!muted&&$("voiceSignal").dataset.phase==="listening";
    const phase=editing?(unified?"typing":"draft"):task?"task":unified?"listening":recording?"single":"ready";
    if(pill.dataset.phase!==phase||approval)hideMenu();
    pill.dataset.phase=phase;
    pill.style.removeProperty("--ready-width");
    const idle=!busy&&!recording&&!approval;
    const showStarters=idle&&!card&&eligible(p);
    if(showStarters)starters.querySelector("span").textContent=names[p.mode]+"模式";
    if(starters.hidden===showStarters){starters.hidden=!showStarters;size();}
    keyboard.hidden=!!recording||!!task||phase==="draft";
    keyboard.disabled=busy&&!connected;
    keyboard.title=editing?"返回聆听状态（Esc）":"打字";
    keyboard.setAttribute("aria-label",keyboard.title);
    keyboard.innerHTML=svg("M2 5h20v14H2zM5 9h.2m3 0h.2m3 0h.2m3 0h.2m3 0h.2M5 12h.2m3 0h.2m3 0h.2m3 0h.2m3 0h.2M8 15h8");
    more.hidden=!!task||!!recording;
    if(unified){delete more.dataset.mode;more.innerHTML=svg("M4 12h.1M12 12h.1M20 12h.1");}
    else{more.dataset.mode=p.mode;more.innerHTML=names[p.mode]+svg("M4 9l8 8 8-8");}
    more.title=names[p.mode]+" · 更多操作";
    $("foldIsland").hidden=unified||!idle;
    $("stop").hidden=!(task||recording||live&&!connected||live?.pendingAudio);
    mic.hidden=!!approval||task&&!connected||!!live&&!connected||!!editing&&!unified;
    mic.dataset.style=unified?(connected&&!muted?"on":"off"):"plain";
    mic.innerHTML=recording?svg("M12 2a10 10 0 1 0 .1 0M9 9h6v6H9z"):
      svg(unified&&(!connected||muted)?"M2 2l20 20M9 5a3 3 0 0 1 6 0v7M5 11a7 7 0 0 0 12 5M12 18v4m-4 0h8":"M9 5a3 3 0 0 1 6 0v7a3 3 0 0 1-6 0zM5 11a7 7 0 0 0 14 0M12 18v4m-4 0h8");
    if(unified&&!live)mic.title="恢复收音，开启麦克风";
    mic.setAttribute("aria-label",mic.title);
    go.disabled=!prompt.value.trim();
    const paused=unified&&(idle||muted)&&!task;
    const resting=title==="连续语音"||title==="随时听候"||title==="已暂停聆听"||title==="静默超时已静音";
    if(!approval){
      if(title==="发出第一条指令"){
        sub.textContent=(showStarters?"":names[p.mode]+" · ")+detail;
        $("caption").title=title+"　"+sub.textContent;
      }else if(paused&&resting){
        head.textContent="暂停聆听";
        const prefix=live?.pausedByIdleSilence?"静默超时已静音":"已静音省 Token";
        sub.textContent=p.voiceShortcut?prefix+" · "+voiceShortcutDisplay(p.voiceShortcut)+" 或点麦恢复":"点麦克风恢复聆听";
      }else if(!unified&&idle&&resting){
        head.textContent="";sub.textContent="";
        if(p.voiceShortcut){
          const key=document.createElement("kbd");
          key.textContent=voiceShortcutDisplay(p.voiceShortcut).replace("左 Shift","左⇧").replaceAll(" + ","");
          head.append(key," 说一句话");
          pill.style.setProperty("--ready-width",Math.min(500,Math.max(368,Math.ceil(237+key.getBoundingClientRect().width+26+62)))+"px");
        }else head.textContent="点麦克风说话";
      }else if(task&&!live&&(stage==="action_visible"||title==="正在准备"||title==="语音转写")){
        head.textContent=stage==="action_visible"?"正在执行":"正在理解";sub.textContent=detail;
      }else if(title.startsWith("正在聆听")){
        head.textContent="正在聆听";sub.textContent=p.speaker==="session"?"请先独自说一句完整指令":"直接说出指令即可";
      }else if(title==="正在加载语音"){
        head.textContent="正在连接，麦克风未开";sub.textContent="";
      }
      if(resting||title.startsWith("正在聆听"))$("caption").title=head.textContent+"　"+sub.textContent;
    }
    if(connected&&!muted&&title.startsWith("正在聆听")){
      if(card?.question)sub.textContent="等你回答";
      else if(done)sub.textContent="已完成";
    }
    wave.hidden=!unified||!!approval||!!editing||!!live&&!connected;
    const signal=approval||card?.question?"waiting":card?.kind==="problem"?"error":done?"done":
      task?(stage==="action_visible"||live?.working?"working":"thinking"):live&&!connected?"waiting":
      active||recording?"listening":"idle";
    motion.update(signal,active);
  }
  return {render,volume:motion.volume,hideMenu,collapse,expand,
    status(name,note,kind){
      title=name;detail=note;stage=kind;render();
    },
    completed(){localStorage.setItem(starterKey+"-done",String(taskCount()+1));render();}
  };
}
