// Local island assets, mocked Tauri and synthetic audio only.
const {chromium}=require("playwright");
const path=require("node:path"),assert=require("node:assert/strict");
(async()=>{
 const browser=await chromium.launch({channel:process.platform==="win32"?"msedge":"chrome",headless:true,args:["--disable-background-networking"]});
 const failures=[];
 try{
  for(const scenario of ["off","progress","late","cleanup","cause","cancelStart","turn","finish","cancelEnd","network","restart","micFailure","cycles"]){
   const page=await browser.newPage({viewport:{width:540,height:82}});
   const errors=[];
   page.on("pageerror",e=>errors.push(e.name));
   page.setDefaultTimeout(7000);
   await page.route("**/*",r=>{
    const u=new URL(r.request().url());
    if(u.hostname!=="island.invalid"||!["/island.html","/app.js","/surface.js","/style.css","/mark.png"].includes(u.pathname))return r.abort();
    return r.fulfill({path:path.resolve(process.env.ISLAND_UI||path.join(__dirname,"../ui"),u.pathname.slice(1))});
   });
   await page.addInitScript(scenario=>{
    localStorage.prefs=JSON.stringify({mode:"drive",provider:"raixis",speech:"raixis-live",scope:"app",target:"123,456",label:"Fixture"});
    const subs=new Map();
    window.emit=(name,payload)=>[...(subs.get(name)||[])].forEach(f=>f({payload}));
    window.liveEvent=data=>emit("live",{stream:req.stream,...data});
    window.getStatus=()=>({phase:document.querySelector("#voiceSignal").dataset.phase,busy:localStorage.state,
     enabled:!document.querySelector("#keyboard").disabled,active:window.active,opened,closed,requests,
     listeners:["native-mic","live"].reduce((n,k)=>n+(subs.get(k)?.size||0),0)});
    window.opened=window.closedCount=window.requests=0;
    let closed=0;
    window.__TAURI__={event:{listen(name,fn){
     if(!subs.has(name))subs.set(name,new Set());
     subs.get(name).add(fn);
     return ()=>{subs.get(name).delete(fn);if(scenario==="cleanup"&&name==="live")throw Error("synthetic");};
    }},core:{invoke:async(name,args)=>{
      if(name==="official_build"||name==="confirmation_default")return true;
      if(name==="island_activity")window.active=args.active;
      if(name==="native_mic_start"){
       if(scenario==="micFailure"&&!window.attempted){
        window.attempted=true;
        return {ok:false,cancelled:true};
       }
       opened++;
       if((scenario==="late"&&opened===2)||scenario==="cancelStart")await new Promise(r=>window.grant=r);
       return {ok:true};
      }
      if(name==="native_mic_stop")closed++;
      if(name==="request"&&args.req.op==="live"){
       window.req=args.req;requests++;
       return new Promise((resolve,reject)=>{window.finish=resolve;window.rejectRun=reject;});
      }
    }}};
   },scenario);
   await page.goto("https://island.invalid/island.html");
   await page.locator(".pill").hover();
   const click=()=>page.click("#mic");
   const snap=()=>page.evaluate(()=>getStatus());
   const wait=()=>page.waitForFunction(()=>!!window.req);
   const ready=async()=>{await click();await wait();await page.evaluate(()=>liveEvent({kind:"state",on:true}));};
   try{
    if(scenario==="progress"){
     await click();await wait();
     const captions=await page.evaluate(()=>{
      const note=()=>document.querySelector("#caption small").textContent;
      const status={journalId:req.journalId,event:"status",text:"正在启动语音"};
      const step={event:"step",verb:"wait"};
      const report=payload=>{emit("progress",payload);return note();};
      const starting=report(status);
      liveEvent({kind:"state",on:true});
      liveEvent({kind:"audio_paused",paused:true});
      const paused=report(step);
      liveEvent({kind:"state",on:false});
      const ending=note();
      return [starting,paused,ending,report(status),report(step),
       report({journalId:req.journalId,event:"answer",text:"任务答复"}),
       report({journalId:req.journalId,event:"error",text:"最终错误"})];
     });
     assert.deepEqual(captions,["正在启动语音","等待画面更新","正在结束本次共享",
      "正在结束本次共享","正在结束本次共享","任务答复","最终错误"]);
     await page.evaluate(()=>finish({}));
    }else if(scenario==="cancelStart"){
     await click();await page.waitForFunction(()=>!!window.grant);
     await page.evaluate(()=>{emit("cancel");grant();});
    }else if(scenario==="micFailure"){
     await click();
     await page.waitForFunction(()=>window.attempted&&getStatus().enabled);
     assert.equal((await snap()).requests,0);
     await ready();await page.evaluate(()=>finish({}));
    }else if(scenario==="restart"){
     await ready();
     await page.evaluate(()=>{
      window.old=req;window.resolveOld=finish;
      liveEvent({kind:"finished",error:"实时连接已断开"});
      delete window.req;
     });
     await page.waitForFunction(()=>getStatus().enabled);
     await ready();
     await page.evaluate(()=>{
      emit("cancel",{journalId:old.journalId});
      emit("live",{stream:old.stream,kind:"finished",result:{}});
      resolveOld({});
     });
     assert.equal((await snap()).phase,"listening");
     assert.equal((await snap()).requests,2);
     await page.evaluate(()=>finish({}));
    }else if(scenario==="cycles"){
     const times=[];
     for(let i=0;i<Number(process.env.CYCLES||30);i++){
      await ready();
      assert.equal((await snap()).phase,"listening");
      const dt=await page.evaluate(async i=>{
       const start=performance.now();
       if(i%2)emit("cancel");else liveEvent({kind:"state",on:false});
       finish({});delete window.req;
       await new Promise(r=>queueMicrotask(()=>queueMicrotask(r)));
       return performance.now()-start;
      },i);
      times.push(dt);
      const row=await snap();
      assert.equal(row.closed,i+1);assert.equal(row.listeners,0);assert(row.enabled&&!row.active);
     }
     console.log("cycles",times.length,"median_ms",times.sort((a,b)=>a-b)[Math.floor(times.length/2)]);
    }else{
     await ready();
     if(scenario==="off"){
      await page.evaluate(()=>liveEvent({kind:"state",on:false}));
      const s=await snap();console.log("off interim",s);
      assert(s.phase==="idle"&&s.closed===1&&!s.enabled);
      assert.equal(await page.locator("#voiceSignal").getAttribute("aria-label"),"麦克风未收音");
      assert.match(await page.locator("#caption").innerText(),/正在结束本次共享/);
      assert(await page.locator("#caption").isVisible());
      await page.evaluate(()=>{liveEvent({kind:"state",on:true});});
      assert.equal((await snap()).phase,"idle");
      await page.evaluate(()=>finish({}));
     }else if(scenario==="late"){
      await click();await click();await page.waitForFunction(()=>!!window.grant);
      await page.evaluate(()=>finish({}));await page.evaluate(()=>grant());
     }else if(scenario==="cause"){
      await page.evaluate(()=>{emit("cancel","已停止：权限未知，切回普通窗口后重新提交");emit("cancel");finish({});});
      assert.match(await page.locator("#caption").innerText(),/权限未知/);
     }else if(scenario==="turn"){
      await page.evaluate(()=>{liveEvent({kind:"turn",state:"done"});liveEvent({kind:"turn_error",text:"fixture"});});
      assert.equal((await snap()).phase,"listening");assert((await snap()).active);
      await page.evaluate(()=>finish({}));
     }else if(scenario==="finish"||scenario==="cancelEnd"){
      await page.evaluate(cancel=>{
       if(cancel)emit("cancel");
       liveEvent({kind:"finished",result:{}});
      },scenario==="cancelEnd");
     }else if(scenario==="network")await page.evaluate(()=>rejectRun("实时连接已断开"));
     else await page.evaluate(()=>finish({}));
    }
    let s=await snap();
    console.log(scenario,JSON.stringify(s),errors);
    assert(s.phase==="idle"&&s.enabled&&!s.active&&s.busy==="待命"&&s.listeners===0&&s.opened===s.closed);
    assert.equal(s.requests,scenario==="cancelStart"?0:scenario==="restart"?2:scenario==="cycles"?Number(process.env.CYCLES||30):1);
    assert.deepEqual(errors,[]);
   }catch(e){failures.push(scenario);console.log("FAIL",scenario,e.message.slice(0,170),await snap());}
   await page.close();
  }
 }finally{await browser.close();}
 assert.deepEqual(failures,[]);
})().catch(e=>{console.error(e);process.exitCode=1;});
