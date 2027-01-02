// Offline island exercise. The synthetic stream is silent and the Tauri transport is a stub.
const {chromium}=require("playwright");
const path=require("node:path"),assert=require("node:assert/strict");
(async()=>{
 const browser=await chromium.launch({channel:process.platform==="win32"?"msedge":"chrome",headless:true});
 try{
  for(const [isOfficial,provider,speech] of [[true,"raixis","seed"],[true,"ark","raixis-live"],
      [true,"raixis","raixis-live"],[true,"ark","seed"]]){
   const page=await browser.newPage({viewport:{width:540,height:82},reducedMotion:"no-preference",locale:"zh-CN"});
   const errors=[];
   page.on("pageerror",e=>errors.push(e.message));
   await page.route("**/*",route=>{
    const u=new URL(route.request().url());
    if(u.hostname!=="island.invalid"||!["/island.html","/i18n.js","/surface.js","/island.js","/app.js","/style.css","/mark.png"].includes(u.pathname))return route.abort();
    return route.fulfill({path:path.resolve(__dirname,"../ui",u.pathname.slice(1))});
   });
   await page.addInitScript(({isOfficial,provider,speech})=>{
    localStorage.state="处理中";
    const key=isOfficial?"prefs":"prefs-oss";
    localStorage[key]=JSON.stringify({provider,speech,asrModel:"qwen3-asr:1.7b",mode:"drive",micDevice:"mock-mic",speechLanguage:"zh"});
    window.captures=0;window.liveRequests=0;window.handlers={};window.panels=[];
    window.lines=[];window.stops=0;window.voiceQueries=0;
    window.SpeechSynthesisUtterance=class{constructor(text){this.text=text;}};
    Object.defineProperty(window,"speechSynthesis",{value:{
     getVoices(){
       if(++window.voiceQueries===1)return [];
       return [{voiceURI:"cloud",default:true,localService:false},
         {voiceURI:"local",lang:"zh-CN",localService:true}];
     },
     speak:line=>lines.push([line.text,line.voice.voiceURI,line.rate]),cancel:()=>stops++
    }});
    navigator.mediaDevices.getUserMedia=async options=>{
     if(window.missingMic)throw new DOMException("deviceId","OverconstrainedError");
     if(window.holdMic)return new Promise(resolve=>window.grantMic=resolve);
     window.audioSource=options.audio.deviceId?.exact;
     window.captures++;
     const stream=new AudioContext().createMediaStreamDestination().stream;
     window.track=stream.getAudioTracks()[0];
     return stream;
    };
    window.__TAURI__={event:{listen(name,fn){handlers[name]=fn;return ()=>{};}},core:{invoke:async(name,args)=>{
     if(name==="island_activity")return window.islandActive=args.active;
     if(name==="official_build")return isOfficial;
     if(name==="confirmation_default")return true;
     if(name==="set_overlay_visible"){(window.overlayCalls??=[]).push(Boolean(args.visible));return Boolean(args.visible);}
     if(name==="set_voice_shortcut"){(window.shortcutCalls??=[]).push(String(args.spec??""));return String(args.spec??"");}
     if(name==="island_shape"){window.bounds=args.bounds;window.radius=args.radius;}
     if(name==="panel")panels.push(args.action);
     if(name==="live_playback")(window.playback??=[]).push(args.enabled);
     if(name==="native_mic_start"&&window.enableNativeMic)return {ok:true};
     if(name==="native_mic_stop"||name==="native_mic_gate")return null;
     if(name==="request"&&args.req.op==="live"){
      window.liveRequests++;window.req=args.req;
      return new Promise(resolve=>window.finishLive=resolve);
     }
    }}};
   },{isOfficial,provider,speech});
   await page.goto("https://island.invalid/island.html");
   const pill=page.locator(".pill");
   await page.locator("#mic").waitFor({state:"visible"});
   assert.equal(await page.evaluate(()=>voiceQueries),isOfficial?0:1,"warm local voices only in the edition that can read replies");
   assert.equal(await pill.evaluate(el=>el.offsetHeight),58);
   const checkShape=async expected=>{
     await page.waitForFunction(expected=>window.bounds?.every((v,i)=>
       Math.abs(v*(i%2?innerHeight:innerWidth)-expected[i])<0.05),expected);
   };
   await checkShape([64,5,476,63]);
   assert.deepEqual(await page.evaluate(()=>[islandActive,localStorage.state]),[false,"待命"]);
   assert.equal(await page.evaluate(()=>Math.round(radius*innerHeight)),28);
   const surface=()=>page.locator("#islandSurface").evaluate(canvas=>{
     const ctx=canvas.getContext("2d"),y=Math.round(canvas.height*23/82);
     const row=ctx.getImageData(0,y,canvas.width,1).data;
     const alpha=Array.from(row).filter((_,i)=>i%4===3);
     return [alpha[0],alpha[Math.floor(canvas.width/2)],alpha.some(a=>a>0&&a<255)];
   });
   assert.deepEqual(await surface(),[0,255,true]);
   const signal=()=>page.getAttribute("#voiceSignal","data-phase");
   assert.equal(await signal(),"idle");
   assert.equal(await page.locator("#wave i").count(),5);
   assert.equal(await page.innerText("#caption strong"),"暂停聆听");
   await pill.hover();
   await checkShape([64,5,476,63]);
   if(!isOfficial){
    await page.evaluate(()=>window.holdMic=true);
    await page.click("#mic",{timeout:4000});
    await page.waitForFunction(()=>!!window.grantMic);
    await page.evaluate(()=>{handlers.cancel();window.holdMic=false;});
    assert.equal(await page.isEnabled("#keyboard"),true,"Stop must not wait for microphone permission");
    assert.equal(await page.isEnabled("#mic"),true);
    assert.equal(await page.evaluate(()=>localStorage.state),"待命");
   }
   if(isOfficial&&provider==="raixis"&&speech==="raixis-live"){
    await page.evaluate(()=>{window.missingMic=true;window.req=null;});
    await page.click("#mic",{timeout:4000});
    await page.waitForFunction(()=>document.querySelector("#caption").title.includes("系统默认"));
    assert.equal(await page.evaluate(()=>window.req),null);
    assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).micDevice),"mock-mic");
    await page.evaluate(()=>window.missingMic=false);
    await page.evaluate(()=>handlers.cancel());
    // Let the failed attempt release the button and finish its hover transition before the next click.
    await page.waitForFunction(()=>{
      const mic=document.querySelector("#mic");
      return !mic.disabled&&!mic.getAnimations().some(animation=>animation.playState==="running");
    });
   }
   await page.click("#mic",{timeout:4000});
    await page.waitForFunction(()=>window.req,null,{timeout:4000});
    assert.equal(await page.evaluate(()=>window.audioSource),"mock-mic");
    assert.equal(await page.evaluate(()=>islandActive),true);
    assert.equal(await page.evaluate(()=>"micDevice" in req),false);
    assert.equal(await page.evaluate(()=>req.read),false);
    assert.equal(await page.evaluate(()=>req.speechLanguage),isOfficial?"":"zh");
    assert.deepEqual(await page.evaluate(()=>[req.provider,req.speech,captures]),["raixis","raixis-live",1]);
    assert.equal(await signal(),"loading");
    await page.mouse.move(0,0);
    await page.waitForFunction(()=>document.querySelector(".pill").offsetHeight===58);
    const frame=()=>page.locator("#voiceSignal canvas").evaluate(el=>el.toDataURL());
    await page.waitForFunction(first=>document.querySelector("#voiceSignal canvas").toDataURL()!==first,
      await frame(),{timeout:1500});
    await page.evaluate(()=>handlers.live({payload:{stream:req.stream,kind:"state",on:true}}));
    if(!isOfficial){
     // Grant the cancelled permission while its replacement is listening.
     await page.evaluate(()=>{
      const late=new AudioContext().createMediaStreamDestination().stream;
      window.lateTrack=late.getAudioTracks()[0];
      grantMic(late);
     });
     await page.waitForFunction(()=>lateTrack.readyState==="ended");
     assert.deepEqual(await page.evaluate(()=>[liveRequests,track.readyState,localStorage.state]),[1,"live","处理中"]);
     assert.equal(await page.evaluate(()=>localStorage.getItem("raixisBalanceRefresh")),null);
     assert.equal(await page.isEnabled("#keyboard"),true);
    }
    assert.equal(await signal(),"listening");
    assert.equal(await page.locator("#wave").evaluate(el=>getComputedStyle(el).color),"rgb(20, 199, 255)");
    assert.equal(await page.innerText("#caption strong"),"正在聆听");
    await pill.hover();
    await page.waitForFunction(()=>document.querySelector(".pill").offsetHeight===58);
    assert.match(await page.innerText("#caption"),/直接说出指令即可/);
    {
     const native=m=>page.evaluate(m=>handlers.live({payload:{stream:req.stream,...m}}),m);
     await native({kind:"route",hosted:false});
     await native({kind:"task",state:"active",taskId:7});
     await native({kind:"status",label:"Working"});
     assert.equal(await page.isVisible("#stop"),true);
     assert.equal(await page.isVisible("#keyboard"),false);
     await native({kind:"task",state:"done",taskId:6});
     assert.equal(await page.isVisible("#stop"),true,"earlier task cannot hide Stop");
     await native({kind:"status",label:"Listening"});
     assert.equal(await page.isVisible("#stop"),true,"voice-channel Listening must not clear active taskId planning state");
     assert.equal(await page.isVisible("#keyboard"),false,"keyboard stays hidden while taskId 7 is still planning");
     await native({kind:"task",state:"done",taskId:7});
     await native({kind:"status",label:"Listening"});
     assert.equal(await page.isVisible("#stop"),false);
     // Wave 9 Mac parity: island stays on canonical Mac states ("正在执行" / "正在理解" / "正在聆听")
     // and NEVER leaks legacy captions ("可插话", "星图锐识", "任务已提交", "正在复查", "判断意图", "本句已结束").
     for(const verb of ["wait","do"]){
       await page.evaluate(verb=>handlers.progress({payload:{event:"step",verb}}),verb);
       const cap=await page.innerText("#caption");
       assert.match(cap,/正在执行/);
       assert.doesNotMatch(cap,/可插话/);
     }
     await page.evaluate((key)=>{
      window.output=options=>{
       const oldValue=localStorage[key];
       localStorage[key]=JSON.stringify({...JSON.parse(oldValue),...options});
       dispatchEvent(new StorageEvent("storage",{key,oldValue,newValue:localStorage[key]}));
      };
      window.report=(kind,data)=>handlers.live({payload:{stream:req.stream,kind,...data}});
      output({read:true,voiceName:"local",voiceRate:1.3});
      report("transcript",{role:"agent",final:false,text:"未确认"});
      report("turn",{state:"done"});
      report("task",{state:"active",taskId:22});
      report("transcript",{role:"agent",final:true,text:"已完成"});
     },isOfficial?"prefs":"prefs-oss");
     assert.doesNotMatch(await page.innerText("#caption"),/星图锐识/);
     assert.deepEqual(await page.evaluate(()=>lines),[]);
     await page.evaluate(()=>{
       report("task",{state:"done",taskId:22,needs_input:false});
       report("status",{label:"Listening"});
       report("task",{state:"done",taskId:22});
     });
     assert.deepEqual(await page.evaluate(()=>lines),isOfficial?[]:[["已完成","local",1.3]]);
     await page.evaluate(()=>{
      report("interrupted");
      report("transcript",{role:"agent",final:true,text:"过期回复"});
      report("turn_error",{terminal:true,code:"timeout",problemKind:"reconnect",settingsPane:"settings",text:"超时"});
      report("turn",{state:"done"});
      output({voiceRate:0.8});
      report("task",{state:"active",taskId:23});
      report("transcript",{role:"agent",final:true,text:"请补充",question:true});
      report("task",{state:"done",taskId:23,needs_input:true});
      output({read:false});
      report("transcript",{role:"agent",final:true,text:"只显示文字"});
      report("turn",{state:"done"});
     });
     assert.deepEqual(await page.evaluate(()=>[lines,stops,panels.includes("stop")]),
       [isOfficial?[]:[["已完成","local",1.3],["请补充","local",.8]],isOfficial?0:2,false]);
     await page.evaluate(()=>{
      report("route",{hosted:true});
      report("transcript",{role:"user",final:true,text:"一段话"});
     });
     assert.equal(await page.innerText("#caption strong"),"正在聆听");
     assert.doesNotMatch(await page.innerText("#caption"),/判断意图|星图锐识/);
     await page.evaluate(()=>{
      report("task",{state:"active"});
     });
     assert.equal(await page.innerText("#caption strong"),"正在执行");
     assert.doesNotMatch(await page.innerText("#caption"),/任务已提交/);
     await page.evaluate(()=>handlers.progress({payload:{event:"step",verb:"click"}}));
     assert.match(await page.innerText("#caption"),/正在执行/);
     await page.evaluate(()=>report("task",{state:"done"}));
     assert.equal(await page.innerText("#caption strong"),"正在聆听");
     assert.doesNotMatch(await page.innerText("#caption"),/任务已完成/);
     await page.evaluate(()=>{
      report("task",{state:"active"});
      report("turn_error",{terminal:true,code:"task",problemKind:"generic",settingsPane:"settings",text:"当前画面无法核对"});
      report("task",{state:"stopped"});
     });
     assert.match(await page.innerText("#caption"),/当前画面无法核对/);
     await page.evaluate(()=>report("status",{label:"Listening"}));
    }
   await page.mouse.move(0,0);
   await page.waitForFunction(()=>document.querySelector(".pill").offsetHeight===58);
   await checkShape([64,5,476,63]);
   assert.equal(await page.locator("#caption strong").isVisible(),true);
   assert.equal(await page.locator("#caption small").isVisible(),true);
   assert.equal(await page.locator("#stop").isVisible(),false);
   assert.equal(await signal(),"listening");
   // Stop with an outstanding approval. Neither a delayed confirmation
   // nor a progress callback may replace the stopped state.
   await page.evaluate(()=>{
     window.oldJournal=req.journalId;
     window.oldCard={journalId:oldJournal,confirmId:"42",summary:"模拟确认",scope:"测试窗口",
       remainingMs:30000,expiresAtMs:Date.now()+30000};
     handlers.confirm_request({payload:oldCard});
   });
   assert.equal(await page.locator("#confirmBar").count(),0);
   assert.equal(await page.textContent("#caption strong"),"正在聆听");
   assert.equal(await page.textContent("#caption small"),"等你回答");
   await page.evaluate(()=>{
     handlers.cancel();
     handlers.confirm_request({payload:oldCard});
     handlers.progress({payload:{event:"answer",text:"过期回调"}});
     handlers.live({payload:{stream:req.stream,kind:"state",on:true}});
   });
   assert.equal(await page.locator("#confirmBar").count(),0);
   assert.equal(await page.textContent("#caption strong"),"暂停聆听");
   assert.equal(await page.evaluate(()=>track.readyState),"ended");
   assert.equal(await signal(),"idle");
   assert.equal(await page.isDisabled("#mic"),true,"A submitted call still owns the native session");
   await page.evaluate(()=>finishLive());
   await page.waitForFunction(()=>!document.querySelector("#mic").disabled);
   assert.equal(await page.evaluate(()=>localStorage.state),"待命");
   assert.equal(await page.evaluate(()=>islandActive),false);
   // The native bridge can wake a click-through window without a DOM mousemove.
   await page.evaluate(()=>handlers["island-hover"]({payload:true}));
   await checkShape([64,5,476,63]);
   await page.evaluate(()=>handlers["island-hover"]({payload:false}));
   await checkShape([64,5,476,63]);
   assert.deepEqual(await surface(),[0,255,true]);
   // Overlay visibility and voice shortcut updates sync without interrupting an active live session.
   assert.deepEqual(await page.evaluate(()=>window.overlayCalls),[false]);
   assert.deepEqual(await page.evaluate(()=>window.shortcutCalls),["LeftShift+Z"]);
   await page.evaluate(()=>{
     output({read:true});
     window.req=null;
     handlers["voice-toggle"]();
   });
   await page.waitForFunction(()=>window.req,null,{timeout:4000});
   assert.equal(await page.evaluate(()=>req.read),!isOfficial);
   await page.evaluate(()=>{
     if(!oldJournal||req.journalId===oldJournal||Date.now()>=oldCard.expiresAtMs)throw Error("invalid stale-card fixture");
     handlers.confirm_request({payload:oldCard});
   });
   assert.equal(await page.locator("#confirmBar").count(),0);
   await page.evaluate((key)=>{
     const oldValue=localStorage[key];
     localStorage[key]=JSON.stringify({...JSON.parse(oldValue),overlayVisible:true,voiceShortcut:"Ctrl+Alt+V"});
     dispatchEvent(new StorageEvent("storage",{key,oldValue,newValue:localStorage[key]}));
   },isOfficial?"prefs":"prefs-oss");
   await page.waitForFunction(expectOverlay=>window.overlayCalls.at(-1)===expectOverlay&&window.shortcutCalls.at(-1)==="Ctrl+Alt+V",!isOfficial);
   assert.equal(await page.evaluate(()=>panels.includes("stop")),false,"overlayVisible and voiceShortcut must not stop an active live call");
   await page.evaluate(()=>handlers["voice-toggle"]());
   assert.equal(await page.evaluate(()=>panels.includes("stop")),true,"second voice-toggle must stop active live call");
   await page.evaluate(()=>{handlers.cancel();finishLive();});
   await page.waitForFunction(()=>!document.querySelector("#mic").disabled);
   await page.evaluate(()=>{window.req=null;handlers["voice-toggle"]();});
   await page.waitForFunction(()=>!!window.req);
   await page.evaluate(()=>{
     report("route",{hosted:true,nativePlayback:true});
     report("state",{on:true});
     output({read:false});
   });
   assert.deepEqual(await page.evaluate(()=>window.playback||[]),isOfficial?[]:[true,false]);
   await page.evaluate(()=>{handlers.cancel();finishLive();});
   await page.waitForFunction(()=>!document.querySelector("#mic").disabled);
  // A double Escape consumes both presses. A cancellation also clears
  // a lone first press so a fresh call cannot be stopped by one Escape.
  const sequence=await page.evaluate(()=>{
    const start=panels.length;
    const press=()=>dispatchEvent(new KeyboardEvent("keydown",{key:"Escape"}));
    press();press();press();
    handlers.cancel();
    press();press();
    return panels.slice(start).filter(x=>x==="stop"||x==="dismiss-ink");
  });
  assert.deepEqual(sequence,["dismiss-ink","stop","dismiss-ink","dismiss-ink","stop"]);
   assert.deepEqual(errors,[]);
   console.log("PASS",provider,speech,"->","raixis-live");
   await page.close();
  }
  // [C-7] Dedicated native-mic regression: ambient rms=0.02 noise must NOT infinitely extend
  // the idle pause deadline, whereas sustained loud speech (rms>=0.08) and backend events DO.
  {
   const page=await browser.newPage({viewport:{width:540,height:82},reducedMotion:"no-preference",locale:"zh-CN"});
   const errors=[];
   page.on("pageerror",e=>errors.push(e.message));
   await page.route("**/*",route=>{
    const u=new URL(route.request().url());
    if(u.hostname!=="island.invalid"||!["/island.html","/i18n.js","/surface.js","/island.js","/app.js","/style.css","/mark.png"].includes(u.pathname))return route.abort();
    return route.fulfill({path:path.resolve(__dirname,"../ui",u.pathname.slice(1))});
   });
   await page.addInitScript(()=>{
    localStorage.prefs=JSON.stringify({provider:"raixis",speech:"raixis-live",mode:"drive",speechLanguage:"zh"});
    window.handlers={};
    window.__TAURI__={event:{listen(name,fn){handlers[name]=fn;return ()=>{};}},core:{invoke:async(name,args)=>{
     if(name==="official_build"||name==="confirmation_default")return true;
     if(name==="native_mic_start")return {ok:true};
     if(name==="native_mic_stop"||name==="native_mic_gate"||name==="island_activity"||name==="island_shape"||name==="set_overlay_visible"||name==="set_voice_shortcut")return null;
     if(name==="request"&&args.req.op==="live"){window.req=args.req;return new Promise(resolve=>window.finishLive=resolve);}
    }}};
   });
   await page.goto("https://island.invalid/island.html");
   await page.locator(".pill").hover();
   await page.waitForFunction(()=>document.querySelector(".pill").offsetHeight===58);
   await page.click("#mic",{timeout:4000});
   await page.waitForFunction(()=>window.req&&typeof handlers["native-mic"]==="function",null,{timeout:4000});
   await page.evaluate(()=>handlers.live({payload:{stream:req.stream,kind:"state",on:true}}));
   const timers=await page.evaluate(()=>{
    const realSetTimeout=window.setTimeout.bind(window);
    const scheduled=[];
    window.setTimeout=(fn,ms,...rest)=>{
     if(ms>=50000)scheduled.push(ms);
     return realSetTimeout(fn,ms,...rest);
    };
    try{
     for(let i=0;i<20;i++)handlers["native-mic"]({payload:{stream:req.stream,kind:"level",rms:0.02}});
     const afterNoise=scheduled.length;
     for(let i=0;i<5;i++)handlers["native-mic"]({payload:{stream:req.stream,kind:"level",rms:0.12}});
     const afterLoud=scheduled.length;
     handlers.live({payload:{stream:req.stream,kind:"transcript",role:"user",final:false,text:"你好"}});
     const afterBackend=scheduled.length;
     return {afterNoise,afterLoud,afterBackend};
    }finally{
     window.setTimeout=realSetTimeout;
    }
   });
   assert.equal(timers.afterNoise,0,"ambient rms=0.02 noise must not infinitely extend idle pause timeout");
   assert.ok(timers.afterLoud>=1,"sustained high-RMS speech should reset idle pause timer");
   assert.ok(timers.afterBackend>timers.afterLoud,"backend transcript activity should reset idle pause timer");
   await page.evaluate(()=>{handlers.cancel();finishLive();});
   assert.deepEqual(errors,[]);
   console.log("PASS idle pause resists ambient noise and resets on sustained speech or backend events");
   await page.close();
  }
  {
   const page=await browser.newPage({viewport:{width:540,height:82},reducedMotion:"no-preference",locale:"zh-CN"});
   const errors=[];
   page.on("pageerror",e=>errors.push(e.message));
   await page.route("**/*",route=>{
    const u=new URL(route.request().url());
    if(u.hostname!=="island.invalid"||!["/island.html","/i18n.js","/surface.js","/island.js","/app.js","/style.css","/mark.png"].includes(u.pathname))return route.abort();
    return route.fulfill({path:path.resolve(__dirname,"../ui",u.pathname.slice(1))});
   });
   await page.addInitScript(()=>{
    localStorage.prefs=JSON.stringify({provider:"raixis",speech:"raixis-live",mode:"drive",speechLanguage:"zh"});
    window.handlers={};window.panels=[];window.activities=[];window.micStops=0;
    window.__TAURI__={event:{listen(name,fn){handlers[name]=fn;return ()=>{};}},core:{invoke:async(name,args)=>{
     if(name==="official_build"||name==="confirmation_default")return true;
     if(name==="native_mic_start")return {ok:true};
     if(name==="native_mic_stop"){window.micStops++;return null;}
     if(name==="island_activity"){window.activities.push(args.active);return null;}
     if(name==="panel"){window.panels.push(args.action);return null;}
     if(name==="native_mic_gate"||name==="island_shape"||name==="set_overlay_visible"||name==="set_voice_shortcut")return null;
     if(name==="request"&&args.req.op==="live"){window.req=args.req;return new Promise(resolve=>window.finishLive=resolve);}
    }}};
   });
   await page.goto("https://island.invalid/island.html");
   await page.locator(".pill").hover();
   await page.waitForFunction(()=>document.querySelector(".pill").offsetHeight===58);
   await page.click("#mic",{timeout:4000});
   await page.waitForFunction(()=>window.req,null,{timeout:4000});
   await page.evaluate(()=>handlers.live({payload:{stream:req.stream,kind:"state",on:true}}));
   const snap=await page.evaluate(async()=>{
    localStorage.removeItem("raixisBalanceRefresh");
    const panelsBefore=window.panels.length;
    const activitiesBefore=window.activities.length;
    window.finishLive({text:"",app_quit:true});
    await new Promise(r=>setTimeout(r,30));
    return {
     refresh:localStorage.getItem("raixisBalanceRefresh"),
     panelsAfter:window.panels.slice(panelsBefore),
     activitiesAfter:window.activities.slice(activitiesBefore),
     micStops:window.micStops,
    };
   });
   assert.equal(snap.refresh,null,"live app_quit must not trigger raixisBalanceRefresh");
   assert.equal(snap.panelsAfter.includes("stop"),false,"live app_quit must not emit panel('stop')");
   assert.equal(snap.activitiesAfter.includes(false),false,"live app_quit must not reset island_activity to idle");
   assert.ok(snap.micStops>=1,"live app_quit must stop native microphone capture cleanly");
   assert.deepEqual(errors,[]);
   console.log("PASS liveCall silent app_quit stops mic without panel stop, idle render, or balance refresh");
   await page.close();
  }
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
