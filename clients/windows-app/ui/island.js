// 1:1 port of macOS IslandMark.swift, RosePath.swift, IslandMotion.swift,
// VoiceprintWaveMath, and AgentIsland.swift / IslandPanel.swift lifecycle.
function islandMotion(mark,wave){
  const ctx=mark.getContext("2d");
  const SEED_SVG="M46.41 2.39C18.94 6.39 0.89 36.7 10.16 63.3C10.95 65.52 11.1 65.48 15.05 61.58C20.34 56.39 20.5 56.11 19.7 53.65C17.22 45.73 19.74 32.48 25.39 24.07C40.99 0.83 71.56 0.39 89.24 23.11C90.76 25.04 89.86 23.18 87.96 20.37C78.72 6.85 62.89 0 46.41 2.39ZM76.54 23.18C75.74 25.95 74.22 27.74 71.67 29.03C69.6 30.02 69.07 30.71 70.32 30.71C72.68 30.71 75.62 33.9 76.82 37.71C77.07 38.47 77.73 38.54 77.73 37.81C77.73 35.8 80.7 32.24 83.36 31.07C85.24 30.23 85.4 29.83 83.98 29.51C81.54 28.99 78.35 25.52 77.87 22.87C77.52 21.09 77.14 21.2 76.54 23.18ZM53.68 21.96C48.95 22.94 39.67 25.36 39.67 25.56C39.67 25.74 40.6 25.88 41.76 25.88C45.21 25.88 47.17 27.05 46.77 28.89C46.59 29.72 39.47 40.03 26.04 58.91C21.92 64.68 17.88 69 15.22 70.49C13.35 71.54 13.35 71.5 15.67 75.2C18.43 79.67 17.99 79.42 21.76 78.14C30.58 75.06 30.99 74.58 50.22 46.28C52.47 42.97 55.92 37.96 57.87 35.18C63.95 26.5 64.3 25.74 62.99 23.84C61.77 22.1 57.25 21.2 53.68 21.96ZM91.05 38.95C87.72 41.66 77.41 49.36 74.79 51.13C67.93 55.72 67.21 55.35 60.95 43.59C59.66 41.23 59.91 41.09 56.39 46.17C50.04 55.38 50.43 53.72 53.68 58.94C59.87 68.81 64.27 68.31 81.15 55.86C83.94 53.79 84.02 53.79 83.75 56.55C83.32 60.68 81.98 65.25 79.8 69.64C69.07 91.46 46.31 97.89 25.28 85.03C21.95 83 22.1 83.78 25.55 86.66C38.87 97.75 55.04 100 69.93 92.84C88.07 84.13 99.11 61.74 94.87 42.14C93.67 36.59 93.81 36.7 91.05 38.95Z";
  const seedPath2D=new Path2D(SEED_SVG);
  const POINT_COUNT=240;
  const CENTER=[32,32];
  const MOTION={
    thinking:{speed:60,spin:0,trail:0.28,guide:1,petals:3},
    working:{speed:96,spin:0.9,trail:0.22,guide:1,petals:5},
    waiting:{speed:26,spin:0,trail:0.42,guide:0.6,petals:2},
    listening:{speed:38,spin:0,trail:0.32,guide:1,petals:1},
    guideWidth:2.8,
    guideTone:0.16,
    headWidth:5.2,
    fadePower:1.6,
    widthPower:1.1,
    morph:0.52,
    fadeOut:0.24,
    write:0.42,
    markWidth:4.8,
    shake:1.6,
    particleCount:36
  };
  const blend=(a,b,t)=>[a[0]+(b[0]-a[0])*t,a[1]+(b[1]-a[1])*t];
  function resample(samples,count=POINT_COUNT){
    const dists=[0];
    for(let i=0;i<samples.length;i++){
      const a=samples[i],b=samples[(i+1)%samples.length];
      dists.push(dists[i]+Math.hypot(b[0]-a[0],b[1]-a[1]));
    }
    const total=Math.max(1e-9,dists[samples.length]);
    const pts=[];
    let idx=0;
    for(let i=0;i<count;i++){
      const target=i/count*total;
      while(idx+1<samples.length&&dists[idx+1]<=target)idx++;
      const t=(target-dists[idx])/Math.max(1e-9,dists[idx+1]-dists[idx]);
      pts.push(blend(samples[idx],samples[(idx+1)%samples.length],t));
    }
    return {points:pts,length:total};
  }
  // Flatten StarixsEmblem cubics once into 240 arc-length points (exact RosePath.seed).
  const seedLap=(()=>{
    const contours=[];
    let cur=[];
    const to64=(x,y)=>[6+0.52*x,6+0.52*y];
    for(const m of SEED_SVG.matchAll(/([MCZ])([^MCZ]*)/g)){
      const cmd=m[1],nums=m[2].trim()?m[2].trim().split(/[\s,]+/).map(Number):[];
      if(cmd==="M"){
        if(cur.length>1)contours.push(cur);
        cur=[to64(nums[0],nums[1])];
      }else if(cmd==="C"){
        for(let i=0;i+5<nums.length;i+=6){
          const a=cur[cur.length-1]||CENTER;
          const c1=to64(nums[i],nums[i+1]),c2=to64(nums[i+2],nums[i+3]),p=to64(nums[i+4],nums[i+5]);
          for(let s=1;s<=24;s++){
            const t=s/24,mid=blend(c1,c2,t);
            cur.push(blend(blend(blend(a,c1,t),mid,t),blend(mid,blend(c2,p,t),t),t));
          }
        }
      }else if(cmd==="Z"){
        if(cur.length>1)contours.push(cur);
        cur=[];
      }
    }
    if(cur.length>1)contours.push(cur);
    const pts=[];
    contours.forEach((c,index)=>{
      const n=Math.floor((index+1)*POINT_COUNT/contours.length)-Math.floor(index*POINT_COUNT/contours.length);
      pts.push(...resample(c,n).points);
    });
    let len=0;
    for(let i=0;i<pts.length;i++){
      const a=pts[i],b=pts[(i+1)%pts.length];
      len+=Math.hypot(b[0]-a[0],b[1]-a[1]);
    }
    return {points:pts,length:Math.max(1e-9,len)};
  })();
  const curveCache={};
  function roseCurve(sig){
    const key=sig==="waking"?"listening":sig;
    if(curveCache[key])return curveCache[key];
    const phase=MOTION[key]||MOTION.waiting;
    const isListen=key==="listening";
    const k=phase.petals;
    const span=!isListen&&k%2===1?Math.PI:2*Math.PI;
    const raw=[];
    for(let i=0;i<1440;i++){
      const t=span*i/1440;
      const r=isListen?19.5+2.2*Math.cos(2*t-0.65):26*Math.cos(k*t);
      raw.push([32+r*Math.sin(t),32-r*Math.cos(t)]);
    }
    return (curveCache[key]=resample(raw,POINT_COUNT));
  }
  // RoseInk: opaque #11171b -> #ffffff 64-tone LUT (exact IslandMark.swift).
  const palette=(()=>{
    const bg=[17,23,27],fg=[255,255,255],out=[];
    for(let i=0;i<=64;i++){
      const k=i/64;
      out.push(`rgb(${Math.round(bg[0]+(fg[0]-bg[0])*k)},${Math.round(bg[1]+(fg[1]-bg[1])*k)},${Math.round(bg[2]+(fg[2]-bg[2])*k)})`);
    }
    return out;
  })();
  const tone=v=>palette[Math.min(64,Math.max(0,Math.round(v*64)))];

  // RoseClock state (exact RosePath.swift).
  const clock={
    last:null,changed:0,appeared:0,
    source:seedLap.points.map(p=>[p[0],p[1]]),
    target:seedLap,
    signal:"idle",
    speed:0,spin:0,angle:0,elapsed:0,guide:0,trail:0,amplitude:0,
    leaving:null,oldProgress:0,oldOpacity:0,startInk:0,
    cur:{
      points:seedLap.points.map(p=>[p[0],p[1]]),
      head:0,angle:0,ink:0,guide:1,trail:0,pulse:0,scatter:0,seedOpacity:1,
      mark:null,written:0,markOpacity:0,shake:0
    }
  };
  const isTerminal=s=>s==="done"||s==="error";
  function positionAt(pts,frac){
    const norm=((frac%1)+1)%1*pts.length;
    const i=Math.floor(norm);
    return blend(pts[i%pts.length],pts[(i+1)%pts.length],norm-i);
  }
  function stepClock(next,time,levelBars,still){
    const first=clock.last===null;
    const dt=Math.min(1/15,Math.max(0,time-(clock.last??time)));
    clock.last=time;
    if(first)clock.appeared=time;
    const c=clock.cur;
    if(next==="idle"){
      if(first||still){
        clock.signal="idle";
        clock.source=seedLap.points.map(p=>[p[0],p[1]]);
        clock.target=seedLap;
        clock.angle=clock.speed=clock.spin=clock.guide=clock.trail=clock.amplitude=0;
        c.points=seedLap.points.map(p=>[p[0],p[1]]);
        c.seedOpacity=1;c.ink=0;c.guide=0;c.trail=0;c.angle=0;
        c.mark=null;c.markOpacity=0;c.scatter=0;c.pulse=0;c.shake=0;
        return c;
      }
      if(clock.signal!=="idle"){
        clock.changed=time;
        clock.startInk=c.ink;
        clock.leaving=c.mark;
        clock.oldProgress=c.written;
        clock.oldOpacity=c.markOpacity;
        clock.source=c.points.map(p=>[p[0],p[1]]);
        clock.target=seedLap;
        clock.angle=((clock.angle%(2*Math.PI))+3*Math.PI)%(2*Math.PI)-Math.PI;
        clock.signal="idle";
      }
      const age=Math.max(0,time-clock.changed);
      const progress=Math.min(1,age/Math.max(0.01,MOTION.morph));
      // True time-reversal of idle -> active (`u` goes 1 -> 0).
      const u=Math.max(0,1-progress);
      const t=progress*progress*progress;
      const fadeWindow=Math.max(0.01,Math.min(0.24,MOTION.morph*0.5));
      c.ink=clock.startInk*Math.min(1,(u*MOTION.morph)/fadeWindow);
      c.seedOpacity=Math.max(0,1-u*2.6);
      c.mark=clock.leaving;
      c.written=clock.oldProgress;
      c.markOpacity=clock.oldOpacity*Math.max(0,1-age/0.16);
      c.guide=clock.guide;
      c.trail=clock.trail*u;
      c.scatter=progress>=1?0:Math.sin(Math.PI*u)*5;
      c.pulse=0;c.shake=0;
      if(progress>=1){
        clock.angle=clock.speed=clock.spin=clock.trail=clock.amplitude=0;
        c.points=seedLap.points.map(p=>[p[0],p[1]]);
        c.angle=0;
      }else{
        const lap=Math.max(1e-9,clock.target?.length||seedLap.length);
        c.head=(c.head+clock.speed*u*dt/lap)%1;
        for(let i=0;i<POINT_COUNT;i++)c.points[i]=blend(clock.source[i],seedLap.points[i],t);
        c.angle=clock.angle*u;
      }
      return c;
    }
    if(first||clock.signal!==next){
      const fromIdle=!first&&clock.signal==="idle";
      if(fromIdle){
        clock.appeared=time;
        clock.source=c.points.map(p=>[p[0],p[1]]);
        clock.startInk=c.ink;
      }else{
        clock.startInk=c.ink;
        if(!isTerminal(next))clock.source=c.points.map(p=>[p[0],p[1]]);
      }
      clock.changed=time;
      clock.leaving=c.mark;
      clock.oldProgress=c.written;
      clock.oldOpacity=c.markOpacity;
      if(!isTerminal(next))clock.target=roseCurve(next);
      clock.signal=next;
    }
    const reveal=clock.appeared+0.11;
    const age=still?10:Math.max(0,time-(isTerminal(next)?clock.changed:Math.max(clock.changed,reveal)));
    const entrance=still?1:Math.min(1,Math.max(0,time-reveal)/MOTION.morph);
    c.seedOpacity=isTerminal(next)?0:Math.max(0,1-entrance*2.6);
    const ph=MOTION[next==="waking"?"listening":next]||MOTION.waiting;
    const gain=still||first?1:Math.min(1,dt*(next==="error"?16:next==="done"?4:7));
    clock.speed+=((isTerminal(next)?0:ph.speed)-clock.speed)*gain;
    clock.spin+=((isTerminal(next)?0:ph.spin)-clock.spin)*gain;
    clock.guide+=(ph.guide-clock.guide)*gain;
    clock.trail+=(ph.trail-clock.trail)*gain;
    const volume=next==="listening"?Math.min(5,Math.max(0,levelBars||0))/5:0;
    clock.amplitude+=(volume-clock.amplitude)*Math.min(1,dt*15);
    c.shake=0;
    if(isTerminal(next)){
      c.ink=clock.startInk*Math.max(0,1-age/MOTION.fadeOut);
      c.mark=next;
      c.markOpacity=1;
      c.written=Math.min(1,Math.max(0,(age-0.14)/MOTION.write));
      const ts=age-0.14-MOTION.write;
      if(next==="error"&&!still&&ts>=0&&ts<0.58){
        c.shake=MOTION.shake*Math.sin(14*Math.PI*ts)*Math.exp(-7*ts);
      }
      return c;
    }
    const target=clock.target;
    if(!target)return c;
    const t=1-Math.pow(1-Math.min(1,age/MOTION.morph),3);
    c.ink=clock.startInk+(1-clock.startInk)*Math.min(1,age/0.24);
    c.mark=clock.leaving;
    c.written=clock.oldProgress;
    c.markOpacity=clock.oldOpacity*Math.max(0,1-age/0.16);
    c.guide=clock.guide;
    c.trail=clock.trail;
    c.scatter=entrance>=1?0:Math.sin(Math.PI*entrance)*5;
    if(still){
      clock.angle=0;clock.elapsed=0;c.head=0.12;
    }else{
      clock.angle+=clock.spin*dt;
      clock.elapsed+=dt;
      c.head=(c.head+clock.speed*dt/target.length)%1;
    }
    c.pulse=still?0:clock.amplitude;
    for(let i=0;i<target.points.length;i++){
      let p=target.points[i];
      if(next==="listening"&&!still){
        const theta=i*2*Math.PI/POINT_COUNT;
        const w=Math.sin(theta*5-clock.elapsed*5)*2.1;
        const r=Math.min(26/21.7,1+0.035*Math.sin(clock.elapsed*2.7)+clock.amplitude*(1.9+w)/22);
        p=blend(CENTER,p,r);
      }
      c.points[i]=blend(clock.source[i],p,t);
    }
    c.angle=clock.angle;
    return c;
  }
  function drawRoseLap(c){
    const floorTone=c.guide*MOTION.guideTone;
    ctx.strokeStyle=tone(floorTone);
    ctx.lineWidth=MOTION.guideWidth;
    ctx.lineJoin="round";
    ctx.beginPath();
    c.points.forEach((p,i)=>i?ctx.lineTo(p[0],p[1]):ctx.moveTo(p[0],p[1]));
    ctx.closePath();
    ctx.stroke();
    // 36 golden-angle orbital particles (exact IslandMark.swift).
    const count=MOTION.particleCount;
    for(let i=0;i<count;i++){
      let p=positionAt(c.points,i/count);
      const phi=i*2.399963+c.head*Math.PI*2;
      const lift=c.scatter+c.pulse*1.65;
      p=[p[0]+lift*Math.cos(phi),p[1]+lift*Math.sin(phi)];
      const dist=Math.hypot(p[0]-32,p[1]-32);
      if(dist>28)p=blend(CENTER,p,28/dist);
      const radius=1.22+0.42*Math.cos(2*phi)+c.pulse*0.24+c.scatter*0.14;
      ctx.fillStyle=tone(floorTone+c.guide*(0.22+0.13*Math.cos(phi)+c.scatter*0.09));
      ctx.beginPath();
      ctx.arc(p[0],p[1],radius,0,Math.PI*2);
      ctx.fill();
    }
    if(c.trail>0.002){
      const segments=Math.max(1,Math.min(48,Math.ceil(c.trail*72)));
      let prev=positionAt(c.points,c.head-c.trail);
      ctx.lineCap="round";
      for(let i=1;i<=segments;i++){
        const u=i/segments;
        const nxt=positionAt(c.points,c.head-c.trail*(1-u));
        ctx.strokeStyle=tone(floorTone+(1-floorTone)*Math.pow(u,MOTION.fadePower));
        ctx.lineWidth=MOTION.guideWidth+(MOTION.headWidth-MOTION.guideWidth)*Math.pow(u,MOTION.widthPower);
        ctx.beginPath();ctx.moveTo(prev[0],prev[1]);ctx.lineTo(nxt[0],nxt[1]);ctx.stroke();
        prev=nxt;
      }
    }
  }
  function drawRoseFrame(c){
    ctx.setTransform(mark.width/64,0,0,mark.height/64,0,0);
    ctx.clearRect(0,0,64,64);
    ctx.lineCap=ctx.lineJoin="round";
    if(c.seedOpacity>0){
      ctx.save();
      ctx.globalAlpha=c.seedOpacity;
      ctx.fillStyle=tone(1);
      ctx.translate(6,6);ctx.scale(0.52,0.52);ctx.fill(seedPath2D);
      ctx.restore();
    }
    if(c.ink>0){
      ctx.save();
      ctx.globalAlpha=c.ink;
      ctx.translate(32,32);ctx.rotate(c.angle);ctx.translate(-32,-32);
      drawRoseLap(c);
      ctx.restore();
    }
    if(c.mark&&c.markOpacity>0&&c.written>0){
      ctx.save();
      ctx.translate(c.shake,0);
      ctx.globalAlpha=c.markOpacity;
      ctx.strokeStyle=tone(1);
      ctx.lineWidth=MOTION.markWidth;
      if(c.mark==="done"){
        const totalLen=44.5;
        ctx.setLineDash([c.written*totalLen,totalLen+10]);
        ctx.stroke(new Path2D("M17 33L27 43L47 22"));
      }else{
        // Sequential two-stroke X draw (1:1 Mac IslandMark.swift).
        const strokeLen=31.2;
        const first=Math.min(1,c.written*2);
        ctx.setLineDash([first*strokeLen,strokeLen+10]);
        ctx.stroke(new Path2D("M21 21L43 43"));
        if(c.written>0.5){
          const second=Math.min(1,(c.written-0.5)*2);
          ctx.setLineDash([second*strokeLen,strokeLen+10]);
          ctx.stroke(new Path2D("M43 21L21 43"));
        }
      }
      ctx.setLineDash([]);
      ctx.restore();
    }
  }

  // VoiceprintWaveMath with exact pause-moment height freeze (AgentIsland.swift:662-699).
  const reduced=matchMedia("(prefers-reduced-motion:reduce)");
  const PAUSED_HEIGHTS=[0.30,0.56,0.72,0.50,0.28];
  const envelope=[0.58,0.86,1,0.86,0.58],offsets=[0,1.15,2.35,3.55,4.75];
  let lastHeights=PAUSED_HEIGHTS.slice();
  let frozenHeights=null;
  const applyBars=xs=>xs.forEach((h,i)=>{if(wave.children[i])wave.children[i].style.height=Math.max(3,14*h)+"px";});
  applyBars(PAUSED_HEIGHTS);

  let signal=null,active=false,frame,lastWave=0,settleTimer,settled=false,level=0;
  function draw(ms){
    const t=ms/1000,quiet=reduced.matches;
    if(active&&(quiet||ms-lastWave>=33)){
      lastWave=ms;
      const bars=quiet?[0.42,0.78,0.96,0.72,0.40]:offsets.map((p,i)=>{
        const a=0.5+0.5*Math.sin(t*4.6+p),b=0.5+0.5*Math.sin(t*7.3-p*0.7);
        return Math.min(1,0.28+level*0.2+(0.24+level*0.48)*(a*0.72+b*0.28)*envelope[i]);
      });
      lastHeights=bars;
      applyBars(bars);
    }else if(!active){
      applyBars(frozenHeights||PAUSED_HEIGHTS);
    }
    const sample=stepClock(signal,t,level*5,quiet);
    drawRoseFrame(sample);
    const settles=signal==="idle"||isTerminal(signal);
    if(!quiet&&(active||!(settled&&settles))){
      frame=requestAnimationFrame(draw);
    }
  }
  function update(next,on){
    const prevActive=active;
    if(next===signal&&active===on)return;
    active=on;
    if(prevActive&&!on){
      // Freeze exact heights from the pause moment while fading to gray.
      frozenHeights=lastHeights.slice();
    }else if(on){
      frozenHeights=null;
    }
    signal=next;
    wave.dataset.active=String(active);
    clearTimeout(settleTimer);
    settled=false;
    if(!reduced.matches){
      if(signal==="idle"){
        settleTimer=setTimeout(()=>{settled=true;},Math.round((MOTION.morph+0.08)*1000));
      }else if(isTerminal(signal)){
        const hold=Math.max(MOTION.fadeOut,0.14+MOTION.write+(signal==="error"?0.62:0.06));
        settleTimer=setTimeout(()=>{settled=true;},Math.round(hold*1000));
      }
    }
    cancelAnimationFrame(frame);
    lastWave=-100;
    draw(performance.now());
  }
  reduced.onchange=()=>{const next=signal;signal="";update(next,active);};
  return {update,volume:rms=>{level=Math.max(0,Math.min(1,(Number(rms)||0)*5));}};
}

// Render from the session owned by app.js. No microphone or task is started by rendering.
function createIslandView({snapshot,edit,send,submit,changeMode,pause,stopTask,close}){
  const pill=$("voiceSignal").parentElement,stageEl=$("islandStage")||pill,menu=$("islandMenu"),wave=$("wave");
  const motion=islandMotion($("voiceSignal").firstElementChild,wave);
  const mic=$("mic"),keyboard=$("keyboard"),more=$("more"),prompt=$("prompt"),go=$("sendCommand"),stopBtn=$("stop");
  const starters=$("starters");
  const starterDefs=[
    {
      zhTitle:"看懂当前屏幕",enTitle:"Summarize screen",
      zhPrompt:"帮我总结当前屏幕里的重点内容，并用三点列出",
      enPrompt:"Summarize the key points on my current screen in three bullets"
    },
    {
      zhTitle:"整理待办",enTitle:"Extract to-dos",
      zhPrompt:"帮我把当前窗口里的主要信息整理成待办清单，先给我看结果",
      enPrompt:"Turn the main details in the current window into a to-do checklist and show me first"
    },
    {
      zhTitle:"润色这段文字",enTitle:"Polish text",
      zhPrompt:"帮我检查当前屏幕里这段文字，给出更清晰简练的改写建议",
      enPrompt:"Review the text on my current screen and suggest a clearer, tighter rewrite"
    }
  ];
  const starterKey=prefKey()+"-starters";
  const taskCount=()=>Number(localStorage.getItem(starterKey+"-done")||0);
  const reduced=matchMedia("(prefers-reduced-motion:reduce)");
  const isEn=()=>globalThis.StarDiveI18n?.resolveLang?.(snapshot().p.uiLanguage)==="en";
  const tr=(zh,en)=>isEn()?en:zh;
  function compactKey(spec){
    if(!spec)return "";
    const en=isEn();
    const parts=spec.split("+").map(part=>part==="LeftShift"?(en?"Left Shift":"左Shift"):(SHORTCUT_KEY_NAMES[part]||part));
    return spec.startsWith("LeftShift+")&&parts.length===2?parts.join("+"):parts.join(" + ");
  }
  function syncStarterLabels(mode="drive"){
    const labelSpan=starters.querySelector("span");
    if(labelSpan)labelSpan.textContent=mode==="background"?tr("后台模式","Background mode"):tr("前台模式","Drive mode");
    const btns=starters.querySelectorAll("button");
    btns.forEach((b,i)=>{
      const def=starterDefs[i];
      if(def){
        b.textContent=isEn()?def.enTitle:def.zhTitle;
        b.title=isEn()?def.enPrompt:def.zhPrompt;
      }else{
        b.title=tr("不再显示新手建议","Don't show starter suggestions");
        b.setAttribute("aria-label",tr("收起新手建议","Dismiss starter suggestions"));
      }
    });
  }
  starters.querySelectorAll("button").forEach((b,i)=>{
    b.onclick=e=>{
      if(!e.isTrusted)return;
      const def=starterDefs[i];
      if(!def){localStorage.setItem(starterKey+"-closed","1");render();return;}
      if(!starters.hidden)submit(isEn()?def.enPrompt:def.zhPrompt);
    };
  });
  function eligible(p,state){
    return p.provider==="raixis"&&!state.listeningPaused&&localStorage.getItem(prefKey()+"-setup-seen")==="1"
      &&localStorage.getItem(starterKey)==="1"&&!localStorage.getItem(starterKey+"-closed")&&taskCount()<3;
  }
  const resize=height=>invoke("island_resize",{height}).catch(()=>{});
  let lastHeight=82,idleTimer,hideAnimTimer,revealTimer,doneTimer,lastCardId,done=false,hovering=false;
  let hiddenByIdle=false,customPosition=false,lastTrayKey="";
  function syncCornerHold(){
    try{localStorage.setItem("island-hold-corner",hovering||!menu.hidden?"1":"0");}catch{}
  }
  syncCornerHold();
  addEventListener("pagehide",()=>{try{localStorage.setItem("island-hold-corner","0");}catch{}});
  function size(){
    // Starters pill (104px + 10px pad + 14px drop shadow) requires 128px window height so nothing clips.
    const height=menu.hidden?(starters.hidden?82:128):520;
    if(lastHeight!==height){lastHeight=height;resize(height);}
  }
  function hideMenu(){
    menu.hidden=true;more.setAttribute("aria-expanded","false");size();
    syncCornerHold();
    armDismiss();
  }
  function openMenu(){
    if(!menu.hidden){hideMenu();return;}
    clearTimeout(idleTimer);clearTimeout(hideAnimTimer);
    stageEl.classList.remove("hiding");
    const {p,live,busy,recording,approval,card}=snapshot();
    const runningTask=Boolean(live?.working||live?.planning||(busy&&!live&&!recording));
    menu.replaceChildren();
    const divider=()=>menu.append(document.createElement("hr"));
    function item(label,path,action,disabled=false,cls="",detail=""){
      const b=document.createElement("button");
      b.setAttribute("role","menuitem");b.className=cls;b.disabled=disabled;
      b.innerHTML=svg(path);
      if(detail){
        const col=document.createElement("span");col.className="menu-col";
        const main=document.createElement("span");main.className="menu-title";main.textContent=label;
        const subEl=document.createElement("small");subEl.className="menu-detail";subEl.textContent=detail;
        col.append(main,subEl);b.append(col);
      }else{
        const span=document.createElement("span");span.textContent=label;b.append(span);
      }
      b.title=detail?`${label} — ${detail}`:label;
      b.onclick=e=>{if(e.isTrusted){hideMenu();action();}};
      menu.append(b);
    }
    const modeNotes={
      drive:tr("使用实际键鼠，你可以随时移动鼠标接管。","Uses real input. Move the pointer to take over."),
      background:tr("在所选屏幕内后台操作，鼠标留给你。","Acts in the background on the selected screen without moving your pointer.")
    };
    const modeLabels={drive:tr("前台","Drive"),background:tr("后台","Background")};
    for(const mode of ["drive","background"]){
      item(modeLabels[mode],mode==="drive"?"M4 3l16 9-7 1-3 7z":"M3 4h18v13H3zM8 21h8M12 17v4",
        ()=>changeMode(mode),!!recording||runningTask,p.mode===mode?"selected":"",modeNotes[mode]);
    }
    divider();
    const scopeTarget=p.target==="pointer"?tr("鼠标所在屏","Screen with pointer"):(p.label||tr("选择屏幕","Choose screen"));
    item(tr("共享一个屏幕：","Shared screen: ")+scopeTarget,"M3 4h18v16H3zM3 9h18",()=>panel("privacy-settings"));
    divider();
    if(live?.connected&&!live.muted)item(tr("暂停聆听","Pause listening"),"M3 3l18 18M9 4a3 3 0 0 1 6 0v6M5 11a7 7 0 0 0 10 6M12 18v4",pause);
    if(card?.kind==="reply"){
      item(tr("放入草稿","Edit as a draft"),"M3 21l5-1L21 7l-4-4L4 16z",()=>{prompt.value=card.text;edit(true);},!!prompt.value||card.text.length>2000);
      item(tr("插入到先前的输入框","Insert into previous field"),"M4 5h16M4 12h8M4 19h8M18 12v9m-4-4h8",
        ()=>invoke("answer_insert",{text:card.text}).catch(()=>edit(true)),runningTask||card.text.length>2000);
    }
    if(card?.kind==="problem"){
      item(tr("反馈此问题","Report issue"),"M12 6v7m0 4v.1M12 2a10 10 0 1 0 .1 0",()=>panel("feedback"));
      item(tr("复制诊断报告","Copy diagnostic report"),"M8 8h13v13H8zM15 5V4a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h1",()=>panel("copy-diagnostic"));
    }
    // Mac AgentIsland.swift:577-583 opens Account / Models pane (.models = page 2).
    item(official?tr("账号与语音…","Account & voice…"):tr("模型与语音…","Model & voice…"),
      official?"M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M15 9a3 3 0 1 1-6 0 3 3 0 1 1 6 0M6 18q6-8 12 0":"M4 10v4m5-9v14m5-17v20m5-13v6",
      ()=>panel("account-settings"));
    if(localStorage.getItem(prefKey()+"-update-note")){
      item(tr("查看更新","View update"),"M12 3v12m-5-5 5 5 5-5M4 20h16",()=>panel("check-update"));
    }
    divider();
    item(tr("任务记录","History"),"M12 2a10 10 0 1 0 .1 0M12 6v6l4 2",()=>panel("history"));
    item(tr("使用指南…","Quick Guide…"),"M4 19.5A2.5 2.5 0 0 1 6.5 17H20M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z",()=>panel("guide"));
    item(tr("设置…","Settings…"),"M3 7h18M3 17h18M8 4v6m8 4v6",()=>panel("general-settings"));
    if(customPosition){
      item(tr("恢复默认位置","Reset position"),"M3 12a9 9 0 1 0 3-6.7L3 8m0-5v5h5",()=>panel("reset-island-position"));
    }
    if(!runningTask&&!recording&&!approval&&!(live?.connected&&!live.muted)){
      item(tr("收起小岛","Dismiss island"),"M5 5l14 14M19 5 5 19",close);
    }
    divider();
    item(tr("退出 StarDive","Quit StarDive"),"M12 2v10M7 5a9 9 0 1 0 10 0",()=>panel("quit"),false,"quit");
    const rect=more.getBoundingClientRect();
    menu.style.left=Math.max(6,rect.right-276)+"px";
    menu.style.top=Math.round(rect.bottom+21)+"px";
    menu.hidden=false;more.setAttribute("aria-expanded","true");size();
    syncCornerHold();
  }
  more.onclick=openMenu;
  $("foldIsland").onclick=close;
  stopBtn.onclick=()=>{
    const st=snapshot();
    const hasLiveTask=Boolean(st.live?.working||st.live?.planning||st.approval);
    if(st.live?.connected&&hasLiveTask&&stopTask)stopTask();
    else panel("stop");
  };
  go.onclick=send;
  prompt.oninput=()=>{go.disabled=!prompt.value.trim();};
  document.addEventListener("pointerdown",e=>{
    if(!menu.hidden&&!menu.contains(e.target)&&!more.contains(e.target))hideMenu();
  });
  const dragRegions=[
    $("voiceSignal"),
    $("caption"),
    $("caption")?.querySelector(".headline"),
    $("caption")?.querySelector("strong"),
    $("caption")?.querySelector("small"),
  ].filter(Boolean);
  let dragDisabled=false;
  function syncDragEnabled(disabled){
    dragDisabled=Boolean(disabled);
    pill.dataset.dragDisabled=dragDisabled?"1":"0";
    for(const el of dragRegions){
      if(dragDisabled)el.removeAttribute("data-tauri-drag-region");
      else el.setAttribute("data-tauri-drag-region","");
    }
  }
  syncDragEnabled(false);
  // Double-click drag region to snap back to top-center (Mac #419); disabled during typing.
  for(const dragEl of [$("voiceSignal"),$("caption")]){
    dragEl?.addEventListener("dblclick",e=>{
      const st=snapshot();
      if(!e.isTrusted||dragDisabled||st.editing||pill.dataset.phase==="typing"||pill.dataset.phase==="draft")return;
      panel("reset-island-position");
    });
    dragEl?.addEventListener("mousedown",e=>{
      const st=snapshot();
      if(dragDisabled||st.editing||pill.dataset.phase==="typing"||pill.dataset.phase==="draft"){
        e.stopPropagation();
      }
    },true);
  }
  // Mac IslandPanel.swift lifecycle: idle fades out and hides native window completely.
  let lastWakeAt=0, wasBusy=false;
  function canHide({busy,recording,editing,card,approval,live}){
    return menu.hidden&&!recording&&!editing&&!card&&!approval&&!live?.pendingAudio&&
      !pill.matches(".has-surface")&&
      (!busy||(live?.connected&&live.muted&&!live.working&&!live.planning&&!live.hearing));
  }
  function dismiss(force=false){
    if(!force&&!canHide(snapshot()))return;
    clearTimeout(idleTimer);
    clearTimeout(hideAnimTimer);
    clearTimeout(revealTimer);
    stageEl.classList.remove("revealing");
    const finish=()=>{
      if(!force&&(!canHide(snapshot())||hovering))return;
      hiddenByIdle=true;
      hovering=false;
      syncCornerHold();
      stageEl.classList.remove("hiding");
      panel("hide-island").catch(()=>{});
    };
    const minWait=lastWakeAt?Math.max(0,420-(Date.now()-lastWakeAt)):0;
    if(reduced.matches&&minWait===0){
      finish();
      return;
    }
    stageEl.classList.add("hiding");
    hideAnimTimer=setTimeout(finish,Math.max(reduced.matches?0:140,minWait));
  }
  function wake(){
    lastWakeAt=Date.now();
    clearTimeout(hideAnimTimer);
    clearTimeout(idleTimer);
    stageEl.classList.remove("hiding");
    if(hiddenByIdle&&!reduced.matches){
      hiddenByIdle=false;
      stageEl.classList.remove("revealing");
      void stageEl.offsetWidth;
      stageEl.classList.add("revealing");
      clearTimeout(revealTimer);
      revealTimer=setTimeout(()=>stageEl.classList.remove("revealing"),320);
    }else{
      hiddenByIdle=false;
    }
    armDismiss();
  }
  function hover(inside){
    if(inside&&hiddenByIdle)hiddenByIdle=false;
    if(hovering===inside)return;
    hovering=inside;
    if(inside&&stageEl.classList.contains("hiding")){
      clearTimeout(hideAnimTimer);
      stageEl.classList.remove("hiding");
    }
    syncCornerHold();
    armDismiss();
  }
  listen("island-hover",({payload:inside})=>hover(inside));
  listen("island-wake",()=>{wake();render();});
  listen("island-moved",({payload})=>{customPosition=Boolean(payload?.custom);});
  listen("island-tray-toggle",()=>{
    if(!menu.hidden)hideMenu();
    const st=snapshot();
    const runningTask=Boolean(st.live?.working||st.live?.planning||(st.busy&&!st.live&&!st.recording));
    if(!st.approval&&!st.recording&&!st.editing&&!runningTask&&!(st.live?.connected&&!st.live.muted))close();
    else wake();
  });
  pill.addEventListener("pointerenter",e=>{if(e.pointerType==="mouse")hover(true);});
  pill.addEventListener("pointerleave",()=>hover(false));
  addEventListener("keydown",e=>{
    if(!menu.hidden&&e.key==="Escape"){e.stopImmediatePropagation();hideMenu();}
  },true);
  function armDismiss(){
    clearTimeout(idleTimer);
    const state=snapshot();
    if(!canHide(state)){
      clearTimeout(hideAnimTimer);
      stageEl.classList.remove("hiding");
      hiddenByIdle=false;
      return;
    }
    if(hovering||hiddenByIdle)return;
    idleTimer=setTimeout(()=>{if(!hovering)dismiss(false);},continuous(state.p)?6000:12000);
  }
  function syncTray(state,unified,runningTask){
    const lang=globalThis.StarDiveI18n?.resolveLang?.(state.p.uiLanguage)||"zh-Hans";
    const liveOn=Boolean(state.live?.connected);
    const muted=Boolean(state.live?.muted);
    const activeWork=Boolean(runningTask||state.recording||state.approval);
    const pausedUnified=Boolean(unified&&state.listeningPaused&&!liveOn);
    const updateAvailable=Boolean(localStorage.getItem(prefKey()+"-update-note"));
    const vk=compactKey(state.p.voiceShortcut), tk=compactKey(state.p.taskShortcut);
    const tooltip=liveOn&&!muted
      ?tr("StarDive · 正在聆听"+(vk?"（"+vk+" 静音）":""),"StarDive · Listening"+(vk?" ("+vk+" to mute)":""))
      :activeWork
      ?tr("StarDive · 正在执行"+(tk?"（"+tk+" 停止）":""),"StarDive · Working"+(tk?" ("+tk+" to stop)":""))
      :tr("StarDive · 待命（点图标唤起小岛）","StarDive · Ready (click to show island)");
    const key=JSON.stringify([lang,liveOn,muted,activeWork,pausedUnified,updateAvailable,tooltip]);
    if(key===lastTrayKey)return;
    lastTrayKey=key;
    invoke("sync_tray_state",{state:{lang,live:liveOn,muted,busy:activeWork,pausedUnified,updateAvailable,tooltip}}).catch(()=>{});
  }
  const head=$("caption").querySelector("strong"),sub=$("caption").lastElementChild;
  let title="",detail="",stage="";
  function render({preserveIdle=false}={}){
    const state=snapshot();
    const {p,busy,recording,live,editing,approval,card}=state;
    if(wasBusy&&!busy)hiddenByIdle=false;
    wasBusy=Boolean(busy);
    if(!preserveIdle)armDismiss();
    if(card?.id!==lastCardId){
      lastCardId=card?.id;
    }
    const unified=continuous(p),connected=!!live?.connected,muted=!!live?.muted;
    const connecting=Boolean(live&&!connected&&!live.closing);
    // Task state does NOT clear merely because a reply card appeared mid-task.
    const runningTask=Boolean(live?.working||live?.planning||(busy&&!state.cancelling&&!live&&!recording));
    const approvalOnLive=Boolean(approval&&connected);
    const task=runningTask||(Boolean(approval)&&!connected);
    const active=connected&&!muted&&$("voiceSignal").dataset.phase==="listening";
    // Mac AgentIsland.swift: during approval in live mode, pill stays in .listening (412x58).
    const phase=editing?(unified?"typing":"draft"):approvalOnLive?"listening":task?"task":unified?"listening":recording?"single":"ready";
    if(pill.dataset.phase!==phase)hideMenu();
    pill.dataset.phase=phase;
    syncDragEnabled(Boolean(editing||phase==="typing"||phase==="draft"));
    pill.style.removeProperty("--ready-width");
    const idle=!busy&&!recording&&!approval;
    const showStarters=idle&&!card&&eligible(p,state);
    if(showStarters)syncStarterLabels(p.mode);
    if(starters.hidden===showStarters){starters.hidden=!showStarters;size();}
    keyboard.hidden=!!recording||(!!runningTask&&!approval)||connecting||phase==="draft";
    keyboard.disabled=!approval&&((busy&&!connected)||Boolean(live?.working||live?.planning));
    keyboard.title=editing?tr("返回聆听状态（Esc）","Return to listening (Esc)"):tr("打字","Type instead");
    keyboard.setAttribute("aria-label",keyboard.title);
    keyboard.innerHTML=svg("M2 5h20v14H2zM5 9h.2m3 0h.2m3 0h.2m3 0h.2m3 0h.2M5 12h.2m3 0h.2m3 0h.2m3 0h.2m3 0h.2M8 15h8");
    more.hidden=!!runningTask||!!recording||connecting;
    const modeLabel=p.mode==="drive"?tr("前台","Drive"):tr("后台","Background");
    if(unified){delete more.dataset.mode;more.innerHTML=svg("M4 12h.1M12 12h.1M20 12h.1");}
    else{more.dataset.mode=p.mode;more.innerHTML=modeLabel+svg("M4 9l8 8 8-8");}
    more.title=modeLabel+tr(" · 更多操作"," · More actions");
    $("foldIsland").hidden=unified||!idle;
    const showStop=Boolean(runningTask||recording||connecting||approval||live?.pendingAudio);
    stopBtn.hidden=!showStop;
    const tk=compactKey(p.taskShortcut), vk=compactKey(p.voiceShortcut);
    stopBtn.title=tr(
      "仅停止当前任务"+(tk?"（"+tk+"）":"")+"，不影响静音状态（连按两次 Esc 可结束本轮）",
      "Stop current task only"+(tk?" ("+tk+")":"")+" without changing mic mute (press Esc twice to end turn)"
    );
    stopBtn.setAttribute("aria-label",tr("停止任务","Stop task"));
    // Mac AgentIsland.swift:319-332: keep unmute button visible alongside stop button during typed tasks in unified mode.
    mic.hidden=connecting||(!!editing&&!unified)||(!unified&&(!!runningTask||!!approval));
    mic.dataset.style=unified?(connected&&!muted?"on":"off"):"plain";
    mic.innerHTML=recording?svg("M12 2a10 10 0 1 0 .1 0M9 9h6v6H9z"):
      svg(unified&&(!connected||muted)?"M2 2l20 20M9 5a3 3 0 0 1 6 0v7M5 11a7 7 0 0 0 12 5M12 18v4m-4 0h8":"M9 5a3 3 0 0 1 6 0v7a3 3 0 0 1-6 0zM5 11a7 7 0 0 0 14 0M12 18v4m-4 0h8");
    // The host owns the pause/resume acknowledgement. The mic is disabled until then.
    const pendingAudio=unified&&connected?live.pendingAudio:null;
    const micHint=pendingAudio==="pause"?tr("正在暂停收音","Muting microphone"):
      pendingAudio==="resume"?tr("正在恢复收音","Resuming microphone"):"";
    if(micHint){
      mic.title=micHint;
      mic.setAttribute("aria-label",micHint);
    }else if(unified){
      if(connected&&!muted){
        mic.title=runningTask
          ?tr("暂停收音"+(vk?"（"+vk+"）":"")+"，不影响正在执行的任务（点右侧停止按钮"+(tk?"（"+tk+"）":"")+"可终止任务）",
              "Mute microphone"+(vk?" ("+vk+")":"")+"; the running task keeps going (click Stop"+(tk?" ("+tk+")":"")+" to end the task)")
          :tr("暂停收音"+(vk?"（"+vk+"）":"")+"，不说话时静音可省 Token",
              "Mute microphone"+(vk?" ("+vk+")":"")+" while silent");
        mic.setAttribute("aria-label",tr("静音麦克风","Mute microphone"));
      }else{
        mic.title=runningTask
          ?tr("恢复收音"+(vk?"（也可按 "+vk+"）":"")+"，不影响正在执行的任务",
              "Unmute microphone to resume voice input"+(vk?" (or press "+vk+")":"")+"; the running task keeps going")
          :tr("恢复收音，开启麦克风"+(vk?"（也可按 "+vk+" 恢复）":""),
              "Unmute microphone"+(vk?" (or press "+vk+")":""));
        mic.setAttribute("aria-label",tr("取消静音","Unmute microphone"));
      }
    }else{
      mic.title=recording?tr("说完直接执行","Finish speaking and run"):tr("说一句话","Talk");
      mic.setAttribute("aria-label",mic.title);
    }
    go.disabled=!prompt.value.trim();

    // Canonical macOS AgentIsland.swift headline & subtitle state machine.
    // Never renders legacy captions or brand names ("星图锐识") over the pill.
    // Per #819 parity, in-flight non-stopping step failures never flash an error
    // indicator on the pill; only terminal errors (CornerAnswer problem card) do.
    const signal=approval||card?.question||stage==="waiting"?"waiting"
      :card?.kind==="problem"?"error"
      :runningTask?(stage==="thinking"?"thinking":(stage==="step"||stage==="working"||live?.working?"working":"thinking"))
      :done?"done"
      :connecting||stage==="reconnecting"||stage==="waiting_audio"?"waking"
      :active||recording?"listening"
      :"idle";

    if(title==="发出第一条指令"&&idle&&!connected&&!recording){
      head.textContent=tr("发出第一条指令","Try your first request");
      const promptHint=!detail||detail==="点麦克风说话，或点键盘打字"
        ?tr("点麦克风说话，或点键盘打字","Click mic to speak, or keyboard to type")
        :detail;
      sub.textContent=(showStarters?"":modeLabel+" · ")+promptHint;
    }else if(title==="无法识别应用版本，已暂停操作"){
      head.textContent=title;sub.textContent="";
    }else if(connecting){
      head.textContent=stage==="voice_connecting"
        ?tr("正在连接语音","Starting voice")
        :tr("正在连接，麦克风未开","Connecting · Mic off");
      sub.textContent="";
    }else if(stage==="reconnecting"&&connected&&!muted){
      head.textContent=tr("语音重连中","Reconnecting voice");
      sub.textContent=tr("正在恢复麦克风连接…","Restoring microphone connection…");
    }else if(stage==="waiting_audio"&&connected&&!muted){
      head.textContent=tr("正在聆听","Listening");
      sub.textContent=tr("正在等待音频…","Waiting for audio…");
    }else if(approvalOnLive){
      head.textContent=tr("正在聆听","Listening");
      sub.textContent=tr("等你回答","Waiting for your answer");
    }else if(approval){
      head.textContent=tr("等待确认","Waiting for confirmation");
      sub.textContent=tr("等你回答","Waiting for your answer");
    }else if(!card&&stage==="failure_visible"&&title){
      // Fallback only when CornerAnswer window is unavailable (e.g. single-page unit tests).
      head.textContent=title;sub.textContent=detail||"";
    }else if(runningTask){
      if(stage==="waiting"){
        head.textContent=tr("等你回答","Waiting for your answer");
        sub.textContent=detail||"";
      }else{
        head.textContent=signal==="working"?tr("正在执行","Working"):tr("正在理解","Processing");
        sub.textContent=stage==="step"&&detail?detail:"";
      }
    }else if(recording){
      head.textContent=tr("正在听","Listening");
      sub.textContent="";
    }else if(connected&&!muted){
      head.textContent=tr("正在聆听","Listening");
      if(card?.question)sub.textContent=tr("等你回答","Waiting for your answer");
      else if(done)sub.textContent=tr("已完成","Done");
      else if(state.liveConfirmationNote)sub.textContent=tr("上一步未获确认","Step not confirmed");
      else sub.textContent=tr("直接说出指令即可","Just speak your request");
    }else if(unified){
      head.textContent=tr("暂停聆听","Listening paused");
      const bySilence=Boolean(live?.pausedByIdleSilence||state.pausedByIdleSilence);
      if(micHint&&!editing&&!card?.question&&card?.kind!=="problem"&&!live.hearing&&!live.problem){
        sub.textContent=micHint;
      }else if(bySilence){
        sub.textContent=vk
          ?tr("静默超时已静音 · "+vk+" 或点麦恢复","Muted after silence · "+vk+" or click mic")
          :tr("静默超时已静音 · 点麦克风恢复","Muted after silence · Click mic to unmute");
      }else{
        sub.textContent=vk
          ?tr("已静音省 Token · "+vk+" 或点麦恢复","Muted · "+vk+" or click mic")
          :tr("点麦克风恢复聆听","Click mic to resume");
      }
    }else{
      head.textContent="";sub.textContent="";
      if(vk){
        const keyEl=document.createElement("kbd");
        keyEl.textContent=vk;
        if(isEn())head.append("Press ",keyEl);
        else head.append(keyEl," 开始说话");
        pill.style.setProperty("--ready-width",Math.min(500,Math.max(368,Math.ceil(237+keyEl.getBoundingClientRect().width+26+62)))+"px");
      }else{
        head.textContent=tr("点麦克风说话","Click mic to talk");
      }
    }
    $("caption").title=head.textContent+(sub.textContent?"　"+sub.textContent:"");
    // Mac AgentIsland.swift:276-278: show VoiceprintWave (dimmed when connecting/paused) whenever unified & not typing.
    wave.hidden=!unified||!!editing;
    motion.update(signal,active);
    syncTray(state,unified,runningTask);
  }
  return {render,volume:motion.volume,hideMenu,collapse:()=>dismiss(true),dismiss,expand:wake,wake,
    status(name,note,kind){
      // Retire in-flight single-step failure UI feedback (#819 parity): keep logs/history
      // intact while smoothly returning an active task pill to thinking without flashing error.
      if(kind==="failed_step"){
        if(stage==="working"||stage==="step"){stage="thinking";detail="";}
        render();
        return;
      }
      if(kind==="thinking"||kind==="working"||kind==="step"||kind==="waking"||kind==="listening"){
        clearTimeout(doneTimer);
        done=false;
      }
      title=name;detail=note;stage=kind;render();
    },
    markDone(){
      clearTimeout(doneTimer);
      done=true;
      render();
      // Clearing the cosmetic completion mark is not a new user activity.
      doneTimer=setTimeout(()=>{done=false;render({preserveIdle:true});},960);
    },
    completed(){localStorage.setItem(starterKey+"-done",String(taskCount()+1));render();}
  };
}
