// Offline Edge/WebView assets, synthetic cards and a stub Tauri bridge only.
// Dialogue Consent (macOS parity): no #confirmBar click approval buttons or countdown;
// read-only approval state on black island, Esc declines with approved=false, backend dismiss restores surfaces.
const {chromium}=require("playwright");
const path=require("node:path"),assert=require("node:assert/strict");
(async()=>{
  const browser=await chromium.launch({channel:process.platform==="win32"?"msedge":"chrome",headless:true});
  try{
    const page=await browser.newPage({viewport:{width:540,height:82},locale:"zh-CN"});
    const errors=[];
    page.on("pageerror",e=>errors.push(e.message));
    await page.route("**/*",route=>{
      const u=new URL(route.request().url());
      if(u.hostname!=="island.invalid"||!["/island.html","/i18n.js","/surface.js","/island.js","/app.js","/style.css","/mark.png"].includes(u.pathname))return route.abort();
      return route.fulfill({path:path.resolve(__dirname,"../ui",u.pathname.slice(1))});
    });
    await page.addInitScript(()=>{
      window.handlers={};
      window.decisions=[];
      window.__TAURI__={event:{listen(name,fn){handlers[name]=fn;}},core:{invoke:async(name,args)=>{
        if(name==="official_build"){
          if(location.search==="?offline")throw new Error("IPC unavailable");
          return true;
        }
        if(name==="panel"&&args?.action==="dismiss-ink"){
          // Mirror native main.rs:1194 echoing dismiss-ink back as answer_escape.
          handlers.answer_escape?.({payload:null});
        }
        if(name==="request"&&args.req.op==="task"){
          window.taskId=args.req.journalId;
          return new Promise(resolve=>window.finishTask=resolve);
        }
        if(name==="confirm_reply"){
          if(args.approved)throw new Error("UI approval forbidden");
          if(args.confirmId==="fail")throw new Error("no connection");
          decisions.push(args);
        }
      }}};
    });
    await page.goto("https://island.invalid/island.html");
    const showCard=(confirmId,ms)=>page.evaluate(({confirmId,ms})=>handlers.confirm_request({
      payload:{journalId:window.taskId,confirmId,summary:"删除样例文件？",scope:"测试应用",remainingMs:ms,expiresAtMs:Date.now()+ms}
    }),{confirmId,ms});
    await page.evaluate(()=>handlers.input());
    await page.fill("#prompt","测试任务");
    await page.press("#prompt","Enter");
    const surface=label=>page.evaluate(label=>handlers.ui_surface({payload:{
      surface_id:"sample-card",op:"upsert",placement:"island",lifecycle:"ephemeral",fallback_text:label,
      components:[{id:"root",type:"Text",text:label}]
    }}),label);
    await surface("原始提示");
    assert.equal(await page.isVisible("#surfaceSlot"),true);
    await showCard("sample",30000);
    await surface("更新后的提示");
    assert.equal(await page.isVisible("#surfaceSlot"),false);
    await page.evaluate(()=>handlers.progress({payload:{event:"status",text:"等待操作确认"}}));
    // No #confirmBar click buttons or countdown timer under Dialogue Consent.
    assert.equal(await page.isVisible("#confirmBar"),false);
    assert.equal(await page.locator("#confirmBar button").count(),0);
    assert.equal(await page.textContent("#caption strong"),"等待确认");
    assert.equal(await page.textContent("#caption small"),"等你回答");
    if(process.argv[2])await page.screenshot({path:path.resolve(process.argv[2],"confirmation-card.png")});
    // Pressing Escape on the island declines (approved: false) and restores the deferred ephemeral surface.
    await page.keyboard.press("Escape");
    assert.deepEqual(await page.evaluate(()=>decisions),[{confirmId:"sample",approved:false}]);
    assert.match(await page.innerText("#surfaceSlot"),/更新后的提示/);
    await page.evaluate(()=>handlers.ui_surface_close({payload:{surface_id:"sample-card"}}));
    assert.equal(await page.isVisible("#surfaceSlot"),false);
    // Already-expired request fails closed immediately without displaying confirmation state.
    await showCard("expired-now",0);
    assert.deepEqual(await page.evaluate(()=>decisions.at(-1)),{confirmId:"expired-now",approved:false});
    // Cancel clears active confirmation and rejects late events for the stopped task.
    await showCard("cancel",10000);
    await page.evaluate(()=>handlers.cancel());
    assert.equal(await page.isVisible("#confirmBar"),false);
    await showCard("late",5000);
    assert.equal(await page.textContent("#caption strong"),"暂停聆听");
    const stoppedId=await page.evaluate(()=>{
      localStorage.removeItem("raixisBalanceRefresh");
      finishTask({text:"已停止"});
      return taskId;
    });
    await page.waitForFunction(()=>!document.querySelector("#keyboard").disabled);
    assert.ok(await page.evaluate(()=>Boolean(localStorage.getItem("raixisBalanceRefresh"))),"submitTask should trigger raixisBalanceRefresh");
    // IPC failure on decline surfaces clear error without retry; next card recovers cleanly.
    await page.evaluate(()=>handlers.input());
    await page.fill("#prompt","重启后的模拟任务");
    await page.press("#prompt","Enter");
    await page.waitForFunction(old=>window.taskId&&window.taskId!==old,stoppedId);
    await showCard("fail",5000);
    await page.keyboard.press("Escape");
    await page.waitForFunction(()=>document.querySelector("#caption strong").textContent==="确认回传失败");
    assert.equal(await page.evaluate(()=>decisions.length),2);
    await showCard("recover",5000);
    assert.equal(await page.textContent("#caption strong"),"等待确认");
    await page.evaluate(()=>handlers.answer_escape({}));
    assert.deepEqual(await page.evaluate(()=>decisions.at(-1)),{confirmId:"recover",approved:false});
    await page.goto("https://island.invalid/island.html?offline");
    assert.match(await page.textContent("#caption strong"),/已暂停操作/);
    assert.equal(await page.evaluate(()=>!!handlers.confirm_request),false);
    assert.deepEqual(errors,[]);
    console.log("PASS island dialogue consent, no click buttons, Esc decline, stop, IPC failure and unknown edition");
  }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
