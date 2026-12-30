// Two WebViews, synthetic replies and a stub IPC transport. No account, microphone or clipboard.
const assert=require("node:assert/strict");
const path=require("node:path");
const {chromium}=require("playwright");
(async()=>{
  const browser=await chromium.launch({channel:process.platform==="win32"?"msedge":"chrome",headless:true});
  try{
    const context=await browser.newContext({reducedMotion:"reduce",viewport:{width:540,height:360},locale:"zh-CN"});
    await context.route("**/*",route=>{
      const u=new URL(route.request().url());
      if(u.hostname!=="island.invalid"||!/^\/(?:island|answer|app|i18n|surface|style|mark)\.(?:js|css|html|png)$/.test(u.pathname))return route.abort();
      return route.fulfill({path:path.resolve(__dirname,"../ui",u.pathname.slice(1))});
    });
    const errors=[];
    await context.addInitScript(()=>{
      window.handlers={};window.calls=[];window.card=null;
      window.__TAURI__={event:{listen:async(name,fn)=>{handlers[name]=fn;return ()=>{};}},core:{invoke:async(name,args)=>{
        calls.push({name,args});
        if(name==="official_build")return location.search!=="?oss";
        if(name==="answer_available")return true;
        if(name==="native_mic_start")return {ok:true};
        if(name==="answer_current")return card;
        if(name==="answer_event"&&args.action==="layout"&&window.refreshDuringLayout){
          window.refreshDuringLayout=false;
          await handlers.answer_changed();
        }
        if(name==="answer_publish")window.card=args.card;
        if(name==="request"&&args.req.op==="task"){
          window.task=args.req;
          return new Promise((r,j)=>{window.finish=r;window.failTask=j;});
        }
        if(name==="request"&&args.req.op==="live"){
          window.stream=args.req.stream;
          return new Promise((r,j)=>{window.finishLive=r;window.failLive=j;});
        }
      }}};
    });
    const island=await context.newPage(),answer=await context.newPage();
    for(const p of [island,answer]){
      p.setDefaultTimeout(4000);
      p.on("pageerror",e=>{console.error(e.message);errors.push(e.message);});
    }
    await island.clock.install();
    await island.goto("https://island.invalid/island.html");
    await answer.goto("https://island.invalid/answer.html");
    await answer.clock.install();
    await answer.mouse.move(528,350);
    const shoot=(p,name,sel)=>process.argv[2]&&p.locator(sel).screenshot({path:path.resolve(process.argv[2],name+".png"),omitBackground:true});
    const islandShot=name=>shoot(island,name,".pill");
    const send=(name,payload)=>island.evaluate(([name,payload])=>handlers[name]({payload}),[name,payload]);
    const action=async type=>{
      const a=await answer.evaluate(type=>calls.findLast(c=>c.name==="answer_event"&&c.args.action===type)?.args,type);
      assert(a,type);return a;
    };
    const display=async(kind,name)=>{
      const card=await island.evaluate(()=>card);
      assert.equal(card?.kind,kind);
      await answer.evaluate(c=>{window.card=c;return handlers.answer_changed();},card);
      const layout=await action("layout");
      assert.equal(layout.id,card.id);
      const r=await answer.locator("#card").boundingBox();
      assert.equal(r.width,kind==="problem"?456:kind==="surface"?486:380);
      assert.equal(r.height,layout.data);
      if(name)await shoot(answer,name,"#card");
      return card;
    };
    const progress=(event,text,extra={})=>send("progress",{idleUi:true,event,text,...extra});
    const shape=async(w,h)=>{
      const r=await island.locator(".pill").boundingBox();
      assert.deepEqual([r.x,r.y,r.width,r.height],[(540-w)/2,5,w,h]);
    };
    await island.waitForSelector("#keyboard");
    await shape(412,58);
    await islandShot("paused");
    const advance=ms=>island.clock.fastForward(ms);
    assert.equal(await island.locator("#islandHandle").count(),0,"Mac parity removes persistent compact handle");
    assert.equal(await island.locator("#confirmBar").count(),0,"Dialogue Consent removes #confirmBar from island DOM");
    assert.equal(await island.locator("#choices").count(),0,"Mac parity removes inline #choices from island DOM");
    const hideCalls=()=>island.evaluate(()=>calls.filter(c=>c.name==="panel"&&c.args?.action==="hide-island").length);
    await advance(6100);
    assert.equal(await hideCalls(),1,"idle unified island must hide native window after 6s (Mac parity)");
    await send("island-wake");
    await shape(412,58);
    await send("island-hover",true);
    await advance(13000);
    assert.equal(await hideCalls(),1,"hover must keep island visible");
    await send("island-hover",false);
    await advance(6100);
    assert.equal(await hideCalls(),2,"leaving hover re-arms 6s idle hide");
    await send("island-wake");
    await shape(412,58);
    // Tray toggle while an idle CornerAnswer card is open must clear card state AND hide the island.
    await progress("answer","托盘折叠前卡片");
    await display("reply");
    assert.equal(await island.evaluate(()=>card?.kind),"reply");
    await send("island-tray-toggle");
    // Explicit dismiss right after wake defers past native hide_island_window's 400 ms wake guard.
    await advance(450);
    assert.equal(await hideCalls(),3,"left-clicking tray icon while idle hides island");
    assert.equal(await island.evaluate(()=>card),null,"tray toggle must clear open CornerAnswer card");
    await answer.evaluate(()=>{window.card=null;return handlers.answer_changed();});
    assert.equal(await answer.isVisible("#card"),false,"tray toggle clears CornerAnswer card in answer webview");
    await send("island-wake");
    await advance(6100);
    assert.equal(await hideCalls(),4,"idle auto-hide remains functional after tray-toggling with an open card");
    await send("island-wake");
    assert.equal(await island.isVisible("#prompt"),false);
    assert.equal(await island.evaluate(()=>calls.some(c=>["native_mic_start","live_audio","request"].includes(c.name))),false);
    await send("input");
    await advance(13000);
    assert.equal(await island.isVisible("#prompt"),true);
    await island.press("#prompt","Escape");
    await send("island-moved",{custom:true});
    await island.click("#more");
    await island.waitForSelector("#islandMenu");
    assert.match(await island.locator("#islandMenu .selected").innerText(),/前台/);
    assert.match(await island.locator("#islandMenu").innerText(),/使用指南…/);
    assert.match(await island.locator("#islandMenu").innerText(),/恢复默认位置/);
    assert.doesNotMatch(await island.locator("#islandMenu").innerText(),/关闭最近一条标注/);
    if(process.argv[2])await island.screenshot({path:path.resolve(process.argv[2],"menu.png"),omitBackground:true});
    await island.locator("#islandMenu button").filter({hasText:"恢复默认位置"}).click();
    assert.equal(await island.evaluate(()=>calls.findLast(c=>c.name==="panel")?.args?.action),"reset-island-position");
    await island.click("#more");
    await island.waitForSelector("#islandMenu");
    await island.locator("#islandMenu button").filter({hasText:"后台"}).click();
    assert.equal(await island.evaluate(()=>JSON.parse(localStorage.prefs).mode),"background");
    await island.click("#keyboard");
    await island.fill("#prompt","把计划整理成三点");
    await shape(412,58);await islandShot("typing");
    // Mac #419 parity: island drag region and double-click reset are disabled during typing.
    assert.equal(await island.locator(".pill").getAttribute("data-drag-disabled"),"1");
    assert.equal(await island.locator("#voiceSignal").getAttribute("data-tauri-drag-region"),null);
    assert.equal(await island.locator("#caption").getAttribute("data-tauri-drag-region"),null);
    await island.press("#prompt","Enter");
    await island.waitForFunction(()=>window.task);
    assert.equal(await island.locator(".pill").getAttribute("data-drag-disabled"),"0");
    assert.notEqual(await island.locator("#caption").getAttribute("data-tauri-drag-region"),null);
    await progress("step","正在整理今天的计划");
    await shape(416,64);await islandShot("working");
    await advance(13000);await shape(416,64);
    await island.evaluate(()=>handlers.confirm_request({payload:{
      journalId:task.journalId,confirmId:"sample",summary:"允许本次操作吗？",scope:"示例应用",remainingMs:30000,expiresAtMs:Date.now()+30000
    }}));
    const approval=await display("approval","approval");
    const hidesBeforeApproval=await hideCalls();
    await advance(13000);assert.equal(await hideCalls(),hidesBeforeApproval);
    assert.equal(await answer.locator("button:visible").count(),0);
    assert.equal(await island.isVisible("#confirmBar"),false,"Dialogue Consent must not show #confirmBar click buttons");
    await send("answer_action",{id:approval.id,action:"choose",data:0});
    assert.equal(await island.evaluate(()=>card?.kind),"approval");
    // Escape on the read-only corner approval card emits "decline" -> confirm_reply(approved: false).
    await answer.keyboard.press("Escape");
    const decline=await action("decline");
    await send("answer_action",decline);
    assert.equal(await island.evaluate(()=>calls.findLast(c=>c.name==="confirm_reply")?.args?.approved),false);
    assert.equal(await island.evaluate(()=>card),null);
    const pendingQuestion="你想先查看哪一天的计划？";
    await send("progress",{journalId:await island.evaluate(()=>task.journalId),event:"answer",text:pendingQuestion});
    const early=await display("reply");
    assert.equal(early.question,false);
    await island.evaluate(text=>finish({text,needs_input:true,options:["今天","明天","本周"]}),pendingQuestion);
    await island.waitForFunction(()=>card?.question===true);
    const q=await display("reply","question");
    assert.equal(q.id,early.id);
    assert.equal(q.seq,early.seq+1);
    assert.deepEqual(q.options,["今天","明天","本周"]);
    assert.equal(q.question,true);
    await advance(13000);assert.equal(await hideCalls(),hidesBeforeApproval);
    await answer.clock.fastForward(15000);
    assert.equal(await answer.evaluate(()=>calls.some(c=>c.args?.action==="dismiss")),false);
    await answer.getByRole("button",{name:"今天"}).click();
    const pick=await action("choose");
    await send("answer_action",pick);await send("answer_action",pick);
    assert.equal(await island.evaluate(()=>task.text),"今天");
    assert.equal(await island.evaluate(()=>calls.filter(c=>c.args?.req?.op==="task").length),2);
    const reply="# 今天的计划\n- **上午**  核对产品原型，整理反馈。\n- **下午**  与团队确认下一版的修改范围。\n- **下班前**  把结论同步到任务记录。";
    await island.evaluate(text=>finish({text}),reply);
    await island.waitForFunction(()=>card?.text.startsWith("#"));
    // A repeated notification for this snapshot must not cancel the first paint.
    await answer.evaluate(()=>{window.refreshDuringLayout=true;});
    const a=await display("reply","reply");
    await answer.clock.runFor(80);
    assert.equal((await action("visible")).id,a.id);
    assert.equal(await island.innerText("#caption strong"),"暂停聆听");
    assert.equal(await island.isVisible("#choices"),false);
    assert.equal(await answer.locator("#reading .item").count(),3);
    // Deliver a duplicate snapshot before the language-triggered read resumes.
    assert.deepEqual(await answer.evaluate(async()=>{
      const key=window.__STARDIVE_PREF_KEY__,oldValue=localStorage.getItem(key);
      const localized=JSON.stringify({...JSON.parse(oldValue||"{}"),uiLanguage:"en"});
      const layouts=()=>calls.filter(c=>c.name==="answer_event"&&c.args.action==="layout").length;
      const from=layouts();
      try{
        localStorage.setItem(key,localized);
        dispatchEvent(new StorageEvent("storage",{key,oldValue,newValue:localized}));
        await handlers.answer_changed();
        return [document.documentElement.lang,document.querySelector("#copy").textContent,layouts()-from];
      }finally{
        if(oldValue===null)localStorage.removeItem(key);else localStorage.setItem(key,oldValue);
        dispatchEvent(new StorageEvent("storage",{key,oldValue:localized,newValue:oldValue}));
        await handlers.answer_changed();
      }
    }),["en","Copy",1]);
    await answer.click("#copy");
    assert.equal((await action("copy")).id,a.id);
    assert.equal(await answer.innerText("#copy"),"已复制");
    await answer.clock.fastForward(16000);
    assert.equal(await answer.evaluate(()=>calls.some(c=>c.args?.action==="dismiss")),false);
    // Hovering island pauses CornerAnswer 14s timeout (Mac parity); leaving both island & card arms dismissal.
    await island.mouse.move(0,0);
    await answer.mouse.move(528,350);
    // Release native hover as well. A synthetic storage event alone does not
    // update the shared flag that arm() checks before starting the timer.
    await send("island-hover",false);
    await answer.waitForFunction(()=>localStorage.getItem("island-hold-corner")==="0"&&!document.querySelector("#card").matches(":hover"));
    await answer.evaluate(()=>dispatchEvent(new StorageEvent("storage",{key:"island-hold-corner",newValue:"0"})));
    // Changing an unrelated preference must not replace the reply or restart its 14 s timeout.
    await answer.clock.fastForward(7000);
    assert.deepEqual(await answer.evaluate(()=>{
      const key=window.__STARDIVE_PREF_KEY__,oldValue=localStorage.getItem(key);
      const newValue=JSON.stringify({...JSON.parse(oldValue||"{}"),idlePauseMinutes:10});
      const reads=()=>calls.filter(c=>c.name==="answer_current").length;
      const before=reads(),first=document.querySelector("#reading").firstElementChild;
      dispatchEvent(new StorageEvent("storage",{key,oldValue,newValue}));
      return [reads()-before,first===document.querySelector("#reading").firstElementChild];
    }),[0,true]);
    await answer.clock.fastForward(7001);
    await send("answer_action",await action("dismiss"));
    assert.equal(await island.evaluate(()=>card),null);
    assert.equal(await island.evaluate(()=>calls.some(c=>c.args?.action==="stop")),false);
    await progress("answer","<img src=x onerror=alert(1)> [阅读](https://invalid.test)\n\n"+"一段可滚动的正文。".repeat(90));
    await display("reply");
    // Trailing BrainEvent::Label("Listening") -> progress(status) must NEVER wipe CornerAnswer!
    await progress("status","已就绪");
    assert.equal(await island.evaluate(()=>card?.kind),"reply","status progress must not clear CornerAnswer");
    assert.equal(await answer.locator("#reading a,#reading img").count(),0);
    assert.equal(await answer.locator("#reading").evaluate(e=>e.scrollHeight>e.clientHeight),true);
    // #884: Non-terminal error event stays completely silent and never overwrites active reply card.
    await progress("error","非致命重试警告",{terminal:false,code:"step_failed"});
    assert.equal(await island.evaluate(()=>card?.kind),"reply","non-terminal progress error must not replace reply");
    await progress("error","请先在设置中选择共享范围。",{terminal:true,code:"needs_target",problemKind:"needs_target",settingsPane:"privacy-settings"});
    const problem=await display("problem","problem");
    assert.equal(problem.problemKind,"needs_target");
    assert.match(await answer.locator("#actions button.primary").innerText(),/选择屏幕/);
    await island.click("#more");
    await island.waitForSelector("#islandMenu");
    assert.match(await island.locator("#islandMenu").innerText(),/复制诊断报告/);
    await island.click("#more");
    await send("answer_action",{action:"dismiss",id:a.id});
    assert.equal(await island.evaluate(()=>card.id),problem.id);
    await answer.click("#dismiss");
    await send("answer_action",await action("dismiss"));
    await progress("error","未登录锐识账号，请先登录后重试。",{terminal:true,code:"auth_expired",problemKind:"raixis_signin",settingsPane:"account-settings"});
    const signInProblem=await display("problem");
    assert.equal(signInProblem.problemKind,"raixis_signin");
    assert.equal(signInProblem.problemState,undefined);
    assert.equal(await answer.innerText("#attention"),"登录锐识账号");
    await answer.getByRole("button",{name:"登录锐识账号"}).click();
    await send("answer_action",await action("login"));
    assert.equal(await island.evaluate(()=>calls.findLast(c=>c.name==="panel")?.args?.action),"login-account");
    const signingInCard=await display("problem");
    assert.equal(signingInCard.id,signInProblem.id,"login transitions raixis_signin card in-place");
    assert.equal(signingInCard.problemState,"signing_in");
    await answer.getByRole("button",{name:"取消"}).waitFor();
    await island.evaluate(()=>{
      localStorage.setItem("raixis-auth-state","signin_failed");
      dispatchEvent(new StorageEvent("storage",{key:"raixis-auth-state",newValue:"signin_failed"}));
    });
    const failedSignInCard=await display("problem");
    assert.equal(failedSignInCard.problemState,"signin_failed");
    await answer.getByRole("button",{name:"重试登录锐识账号"}).waitFor();
    await answer.getByRole("button",{name:"刷新"}).click();
    await send("answer_action",await action("refresh-account"));
    assert.equal(await island.evaluate(()=>calls.findLast(c=>c.name==="panel")?.args?.action),"refresh-account");
    await island.evaluate(()=>{
      localStorage.removeItem("raixis-auth-state");
      dispatchEvent(new StorageEvent("storage",{key:"raixis-auth-state",oldValue:"signin_failed",newValue:"signed_in"}));
    });
    assert.equal(await island.evaluate(()=>card),null);
    await send("ui_surface",{surface_id:"sample-card",op:"upsert",placement:"island",lifecycle:"ephemeral",fallback_text:"提示",
      components:[{id:"root",type:"Text",text:"在右上角显示"}]});
    await display("surface","surface");
    assert.match(await answer.innerText("#reading"),/在右上角显示/);
    await send("answer_escape");
    assert.equal(await island.evaluate(()=>card),null);
    await island.click("#mic");
    await island.waitForFunction(()=>window.stream);
    const voice=m=>island.evaluate(m=>handlers.live({payload:{stream,...m}}),m);
    await voice({kind:"state",on:true});
    await islandShot("listening");
    await island.mouse.move(0,0);
    const hidesBeforeLive=await hideCalls();
    await advance(13000);
    await shape(412,58);
    assert.equal(await hideCalls(),hidesBeforeLive,"active unmuted live mic must never auto-hide island");
    await send("voice-toggle");
    assert.equal(await island.innerText("#caption strong"),"暂停聆听");
    assert.equal(await island.evaluate(()=>calls.findLast(c=>c.name==="live_audio").args.active),false);
    // P1-3: While pendingAudio is waiting on server acknowledgement with no active task, Stop must call panel("stop"), not no-op stop-task-only.
    assert.equal(await island.isVisible("#stop"),true);
    await island.click("#stop");
    assert.equal(await island.evaluate(()=>{
      const idx=calls.findLastIndex(c=>c.name==="panel");
      return idx>=0?calls.splice(idx,1)[0]?.args?.action:null;
    }),"stop");
    await island.mouse.move(0,0);
    await voice({kind:"audio_paused",paused:true,taskActive:true});
    assert.equal(await island.isVisible("#stop"),true);
    const hidesWhileTaskActive=await hideCalls();
    await advance(6100);
    assert.equal(await hideCalls(),hidesWhileTaskActive,"muted unified session with active task must not hide island");
    await voice({kind:"task",state:"done"});
    const hidesBeforeMute=await hideCalls();
    await advance(6100);
    assert.equal(await hideCalls(),hidesBeforeMute+1,"muted unified session hides island after 6s");
    await send("island-wake");
    assert.equal(await island.evaluate(()=>calls.findLast(c=>c.name==="live_audio").args.active),false);
    await send("voice-toggle");
    assert.equal(await island.evaluate(()=>calls.findLast(c=>c.name==="live_audio").args.active),true);
    await voice({kind:"state",on:true});
    await voice({kind:"status",label:"Listening"});
    // Wave 9: Streaming non-final agent transcript must route to CornerAnswer and NEVER print "星图锐识" on the island!
    await voice({kind:"transcript",role:"agent",text:"正在为你查看当前页面…",final:false});
    const streamChunk1=await display("reply");
    const layout1=(await action("layout")).data;
    const layoutCount1=await answer.evaluate(()=>calls.filter(c=>c.name==="answer_event"&&c.args.action==="layout").length);
    assert.equal(await island.innerText("#caption strong"),"正在聆听");
    assert.doesNotMatch(await island.innerText("#caption"),/星图锐识/);
    // Second streaming chunk on the SAME card id must re-emit layout with grown height (no 140px clip!).
    await voice({
      kind:"transcript",
      role:"agent",
      text:"已定位到目标区域：\n1. 第一项核对完成，内容详情较长用于测试多行流式高度自动撑开。\n2. 第二项核对完成，确保流式更新不会截断在默认高度。\n3. 第三项核对完成，请选择下一步操作。",
      final:true,
      question:true,
      options:["继续处理","先看看"],
    });
    const streamChunk2=await display("reply");
    assert.equal(streamChunk2.id,streamChunk1.id,"streaming reply must preserve card id in-place");
    const layoutCount2=await answer.evaluate(()=>calls.filter(c=>c.name==="answer_event"&&c.args.action==="layout").length);
    const layout2=(await action("layout")).data;
    assert.equal(layoutCount2,layoutCount1+1,"streaming same-id update must re-emit layout IPC");
    assert.ok(layout2>layout1,`expected streamed growth layout (${layout2}) > initial (${layout1})`);
    // User transcript must NEVER overwrite "正在聆听" on the island!
    await voice({kind:"transcript",role:"user",text:"帮我删掉这个文件",final:true});
    assert.equal(await island.innerText("#caption strong"),"正在聆听");
    // Legacy clickable authorization choices ["允许本次", "取消"] must be stripped (Mac Dialogue Consent parity)!
    await voice({kind:"transcript",role:"agent",text:"准备删除文件。确定要继续吗？\n可直接说「允许」或点击下方按钮确认。",final:true,question:true,options:["允许本次","取消"]});
    const strippedApproval=await display("reply");
    assert.deepEqual(strippedApproval.options,[]);
    assert.equal(strippedApproval.text,"准备删除文件。确定要继续吗？");
    assert.equal(await answer.locator("#actions button:visible").count(),0);
    // Live task Stop button stops ONLY the task (stop-task-only) without killing the open mic.
    await voice({kind:"task",state:"active"});
    await island.click("#stop");
    assert.equal(await island.evaluate(()=>calls.findLast(c=>c.name==="panel")?.args?.action),"stop-task-only");
    await send("task-stop");
    // Approval during active live session keeps pill at 412x58 ("正在聆听" / "等你回答") and strips scope prefix.
    await island.evaluate(()=>handlers.confirm_request({payload:{
      confirmId:"live-c1",summary:"删除测试文件。",scope:"记事本",remainingMs:30000,expiresAtMs:Date.now()+30000
    }}));
    await shape(412,58);
    assert.equal(await island.innerText("#caption strong"),"正在聆听");
    assert.equal(await island.innerText("#caption small"),"等你回答");
    const liveApproval=await display("approval");
    assert.equal(liveApproval.text,"删除测试文件。确定要继续吗？");
    await send("confirm_dismiss",{confirmId:"live-c1",expired:false,approved:true});
    assert.equal(await island.innerText("#caption strong"),"正在聆听");
    assert.doesNotMatch(await island.innerText("#caption"),/确认已结束|失效/);
    // An explicit follow-up takes precedence over a temporary card. Keep its timer running.
    {
      const sample=require("../../../protocol/client-contract/surface_question_cases.json").cases[0];
      const {timer,question}=sample;
      await send("ui_surface",timer);
      await voice({kind:"transcript",role:"agent",final:true,text:"已设置倒计时。"});
      const initial=await display("surface");
      await voice(question);
      const first=await display("reply");
      assert.equal(first.question,true);
      assert.deepEqual(first.options,question.options);
      await send("ui_surface",{surface_id:"days",op:"patch_data",data:{name:"第二组"}});
      await advance(300);
      assert.equal(await island.evaluate(()=>card.id),first.id);
      await send("answer_action",{id:first.id,action:"dismiss"});
      const restored=await display(sample.after_dismiss);
      assert.equal(restored.entry.surface.data.name,"第二组");
      assert.equal(restored.entry.countdowns.timer.deadline,initial.entry.countdowns.timer.deadline);
      await voice({kind:"turn",state:"asked"});
      assert.equal(await island.evaluate(()=>card.id),restored.id);
      await voice(question); // A new final answer may repeat the previous wording.
      const second=await display("reply");
      assert.notEqual(second.id,first.id);
      const count=()=>island.evaluate(()=>calls.filter(c=>c.name==="live_text").length);
      const before=await count();
      await send("answer_action",{id:first.id,action:"choose",data:0});
      assert.equal(await count(),before);
      await send("answer_action",{id:second.id,action:"choose",data:1});
      await send("answer_action",{id:second.id,action:"choose",data:1});
      assert.equal(await count(),before+1);
      assert.equal(await island.evaluate(()=>calls.findLast(c=>c.name==="live_text").args.text),"周日");
      await send("ui_surface",{surface_id:"days",op:"patch_data",data:{name:"迟到更新"}});
      assert.equal(await island.evaluate(()=>card),sample.after_answer_and_patch);
      // A later question cannot restore the previous turn's answered card.
      await voice({...question,text:"哪一组？",options:["甲组","乙组"]});
      const next=await display("reply");
      await send("answer_action",{id:next.id,action:"dismiss"});
      await send("ui_surface",{surface_id:"days",op:"patch_data",data:{name:"旧场次"}});
      assert.equal(await island.evaluate(()=>card),null);
      // A surface can arrive after the first task has entered its waiting state.
      await voice({kind:"task",state:"active",taskId:39});
      await voice(question);
      const prior=await display("reply");
      await voice({kind:"task",state:"done",taskId:39,needs_input:true});
      await send("ui_surface",timer);
      assert.equal(await island.evaluate(()=>card.id),prior.id);
      await voice({kind:"task",state:"active",taskId:40});
      await send("answer_action",{id:prior.id,action:"choose",data:0});
      assert.equal(await count(),before+1);
      assert.equal(await island.evaluate(()=>card),null);
      // Stop retires the question before a delayed action or task acknowledgement.
      await send("ui_surface",timer);
      await voice(question);
      const stopped=await display("reply");
      await send("task-stop");
      await send("answer_action",{id:stopped.id,action:"choose",data:1});
      await voice({kind:"task",state:"stopped"});
      await send("ui_surface",{surface_id:"days",op:"patch_data",data:{name:"已停止"}});
      assert.equal(await count(),before+1);
      assert.equal(await island.evaluate(()=>card),null);
      // A matching stop may arrive after done or use the equivalent string ID.
      await voice({kind:"task",state:"active",taskId:50});
      await send("ui_surface",timer);
      await voice(question);
      const waiting=await display("reply");
      await voice({kind:"task",state:"done",taskId:50,needs_input:true});
      await voice({kind:"task",state:"stopped",taskId:"050"});
      assert.equal(await island.evaluate(()=>card.id),waiting.id);
      await voice({kind:"task",state:"stopped",taskId:"50"});
      await send("answer_action",{id:waiting.id,action:"choose",data:0});
      assert.equal(await count(),before+1);
      assert.equal(await island.evaluate(()=>card),null);
      await send("ui_surface_close",{surface_id:"days"});
      await voice({kind:"task",state:"active",taskId:41});
      await send("ui_surface",timer);
      await voice(question);
      const old=await display("reply");
      await voice({kind:"task",state:"active",taskId:"41"});
      assert.equal(await island.evaluate(()=>card.id),old.id);
      await voice({kind:"task",state:"active",taskId:42});
      await send("ui_surface",{surface_id:"days",op:"patch_data",data:{name:"旧任务"}});
      await send("answer_action",{id:old.id,action:"choose",data:0});
      assert.equal(await count(),before+1);
      assert.equal(await island.evaluate(()=>card),null);
      await send("ui_surface_close",{surface_id:"days"});
      await voice({kind:"task",state:"done",taskId:42});
    }
    // Ordinary disambiguation options remain clickable in CornerAnswer.
    await voice({kind:"transcript",role:"agent",text:"要继续吗？",final:true,question:true,options:["继续","取消"]});
    await voice({kind:"turn",state:"asked"});
    await display("reply");
    await answer.getByRole("button",{name:"继续"}).click();
    await send("answer_action",await action("choose"));
    assert.equal(await island.evaluate(()=>calls.findLast(c=>c.name==="live_text").args.text),"继续");
    await island.click("#keyboard");
    await island.fill("#prompt","请补充说明");await island.click("#sendCommand");
    assert.equal(await island.evaluate(()=>calls.findLast(c=>c.name==="live_text").args.text),"请补充说明");
    await voice({kind:"transcript",role:"agent",text:"这是补充说明",final:true});
    await display("reply");
    await answer.click("#dismiss");await send("answer_action",await action("dismiss"));
    await voice({kind:"turn",state:"done"});
    assert.equal(await island.evaluate(()=>card),null);
    // #650: Dismissing a reply card and receiving the exact same text in a later turn must re-show a fresh corner card.
    await voice({kind:"transcript",role:"agent",text:"这是补充说明",final:true});
    const sameTextAgain=await display("reply");
    assert.equal(sameTextAgain.text,"这是补充说明");
    await answer.click("#dismiss");await send("answer_action",await action("dismiss"));
    assert.equal(await island.evaluate(()=>card),null);
    assert.equal(await island.evaluate(()=>calls.some(c=>c.args?.action==="stop")),false);
    // Regression: muted live idle-hide followed by live session end must still re-arm 6s idle hide once busy drops.
    await island.mouse.move(0,0);
    await send("voice-toggle");
    await voice({kind:"audio_paused",paused:true});
    const hidesBeforeEnd=await hideCalls();
    await advance(6100);
    assert.equal(await hideCalls(),hidesBeforeEnd+1);
    await island.evaluate(()=>window.finishLive?.({text:""}));
    await island.waitForFunction(()=>document.querySelector("#caption strong")?.textContent==="暂停聆听");
    await advance(6100);
    assert.equal(await hideCalls(),hidesBeforeEnd+2,"idle auto-hide re-arms when busy drops after muted live ends");
    // Completing the guide wakes an already hidden island without acquiring any device.
    const firstCalls=await island.evaluate(()=>{
      localStorage["prefs-setup-seen"]="1";localStorage["prefs-starters"]="1";
      localStorage.removeItem("prefs-starters-done");
      const count=calls.length;
      handlers["setup-complete"]({});
      return calls.slice(count).map(c=>c.name);
    });
    assert.equal(firstCalls.some(n=>["native_mic_start","live_audio","request"].includes(n)),false);
    await shape(468,98);
    assert.match(await island.innerText("#caption"),/第一条指令/);
    assert.equal(await island.innerText("#caption small"),"点麦克风说话，或点键盘打字");
    assert.match(await island.innerText("#starters"),/后台模式/);
    await islandShot("setup-suggestions");
    await island.getByRole("button",{name:"整理待办",exact:true}).click();
    await island.waitForFunction(()=>task.text.includes("待办清单"));
    assert.equal(await island.evaluate(()=>task.mode),"background");
    await island.evaluate(()=>finish({text:"请核对结果",completed:false}));
    await island.waitForFunction(()=>localStorage.state==="待命");
    assert.equal(await island.evaluate(()=>localStorage["prefs-starters-done"]),undefined);
    await send("answer_escape");
    await island.getByRole("button",{name:"收起新手建议"}).click();
    await send("setup-complete");
    assert.match(await island.innerText("#caption small"),/后台 · 点麦克风/);
    await islandShot("setup-no-suggestions");
    // P2-2: setup-complete in English mode must localize both headline and subtitle cleanly.
    const enSetupText=await island.evaluate(()=>{
      const oldValue=localStorage.prefs;
      const newValue=JSON.stringify({...JSON.parse(oldValue),uiLanguage:"en"});
      localStorage.prefs=newValue;
      dispatchEvent(new StorageEvent("storage",{key:"prefs",oldValue,newValue}));
      handlers["setup-complete"]({});
      const out=[document.querySelector("#caption strong").textContent,document.querySelector("#caption small").textContent];
      localStorage.prefs=oldValue;
      dispatchEvent(new StorageEvent("storage",{key:"prefs",oldValue:newValue,newValue:oldValue}));
      return out;
    });
    assert.deepEqual(enSetupText,["Try your first request","Background · Click mic to speak, or keyboard to type"]);
    // The host joins every answer from one call. A new turn without a reply must stay clear on idle mute.
    await island.goto("https://island.invalid/island.html");
    await island.click("#mic");
    await island.waitForFunction(()=>window.stream);
    await voice({kind:"state",on:true});
    await voice({kind:"transcript",role:"agent",final:true,text:"上一次的答复"});
    await display("reply");
    await voice({kind:"user_turn",active:false});
    assert.equal(await island.evaluate(()=>card),null);
    await voice({kind:"state",on:false});
    await island.evaluate(()=>finishLive({muted:true,text:"上一次的答复"}));
    await island.waitForFunction(()=>calls.findLast(c=>c.name==="island_activity")?.args?.active===false);
    assert.equal(await island.evaluate(()=>card),null,"mute replayed the previous turn");
    // With no final transcript in this call, its first reply may arrive only in the return value.
    await island.goto("https://island.invalid/island.html");
    await island.click("#mic");
    await island.waitForFunction(()=>window.stream);
    await voice({kind:"state",on:true});
    await voice({kind:"state",on:false});
    await island.evaluate(()=>finishLive({muted:true,text:"收尾才到的回复"}));
    await island.waitForFunction(()=>calls.findLast(c=>c.name==="island_activity")?.args?.active===false);
    assert.equal((await display("reply")).text,"收尾才到的回复");
    // The host returns the same text on mute without the transcript's question flag.
    await island.goto("https://island.invalid/island.html");
    await island.click("#mic");
    await island.waitForFunction(()=>window.stream);
    await voice({kind:"state",on:true});
    await voice({kind:"audio_paused",paused:true});
    await voice({kind:"transcript",role:"agent",final:true,question:true,options:["继续","稍后"],text:"要继续吗？"});
    const spokenQuestion=await display("reply");
    await voice({kind:"state",on:false});
    await island.evaluate(text=>finishLive({muted:true,text}),spokenQuestion.text);
    await island.waitForFunction(()=>calls.findLast(c=>c.name==="island_activity")?.args?.active===false);
    const afterMute=await display("reply");
    assert.equal(afterMute.id,spokenQuestion.id);
    assert.equal(afterMute.question,true);
    assert.deepEqual(afterMute.options,["继续","稍后"]);
    await answer.clock.fastForward(15000);
    assert.equal(await answer.evaluate(id=>calls.some(c=>c.args?.action==="dismiss"&&c.args.id===id),afterMute.id),false);
    await answer.getByRole("button",{name:"继续"}).click();
    await send("answer_action",await action("choose"));
    await island.waitForFunction(()=>calls.some(c=>c.name==="request"&&c.args?.req?.op==="task"&&c.args?.req?.text==="继续"));
    await island.evaluate(()=>finish({text:"已按选择继续"}));
    await island.waitForFunction(()=>card?.text==="已按选择继续");
    assert.equal((await display("reply")).text,"已按选择继续");
    // P1-1: Muting after a terminal turn_error must not overwrite the newer problem card with an earlier reply,
    // while non-terminal turn_error must stay completely silent and leave the reply intact.
    await island.goto("https://island.invalid/island.html");
    await island.click("#mic");
    await island.waitForFunction(()=>window.stream);
    await voice({kind:"state",on:true});
    await voice({kind:"transcript",role:"agent",final:true,text:"第一步已完成"});
    await display("reply");
    await voice({kind:"turn_error",terminal:false,code:"step_failed",text:"单步重试"});
    assert.equal(await island.evaluate(()=>card?.kind),"reply","non-terminal turn_error must stay silent");
    await voice({kind:"task",state:"active",taskId:"t-fail"});
    assert.equal(await island.isDisabled("#keyboard"),true,"active live task disables keyboard");
    await voice({kind:"turn_error",terminal:true,code:"auth_expired",problemKind:"raixis_signin",settingsPane:"account-settings",text:"登录已过期，请重新登录锐识账号。"});
    await voice({kind:"task",state:"failed",taskId:"t-fail"});
    assert.equal(await island.isDisabled("#keyboard"),false,"failed live task must clear working/planning and re-enable keyboard");
    const authProblemBeforeReject=await display("problem");
    assert.equal(authProblemBeforeReject.problemKind,"raixis_signin");
    await island.evaluate(()=>failLive("gateway closed 4401"));
    await island.waitForFunction(()=>calls.findLast(c=>c.name==="island_activity")?.args?.active===false);
    const authProblemAfterReject=await island.evaluate(()=>card);
    assert.equal(authProblemAfterReject?.kind,"problem");
    assert.equal(authProblemAfterReject?.problemKind,"raixis_signin","liveCall catch(e) must not clobber structured raixis_signin");
    assert.equal(authProblemAfterReject?.settingsPane,"account-settings");
    // Late progress error arriving after submitTask rejects (busy=false) upgrades fallback card in place.
    await island.goto("https://island.invalid/island.html");
    await island.click("#keyboard");
    await island.fill("#prompt","测试晚到结构化错误");
    await island.press("#prompt","Enter");
    await island.waitForFunction(()=>window.task?.text==="测试晚到结构化错误");
    const raceJournalId=await island.evaluate(()=>task.journalId);
    await island.evaluate(()=>failTask("无法继续捕获所选范围：display unavailable"));
    await island.waitForFunction(()=>calls.findLast(c=>c.name==="island_activity")?.args?.active===false);
    await send("progress",{journalId:raceJournalId,event:"error",terminal:true,code:"capture_start",problemKind:"needs_target",settingsPane:"privacy-settings",text:"无法继续捕获所选范围：display unavailable"});
    const upgradedProblem=await display("problem");
    assert.equal(upgradedProblem.problemKind,"needs_target","late structured progress error must upgrade fallback card");
    assert.equal(upgradedProblem.settingsPane,"privacy-settings");
    // P1-1: Muting after a terminal turn_error must not overwrite the newer problem card with an earlier reply.
    await island.goto("https://island.invalid/island.html");
    await island.click("#mic");
    await island.waitForFunction(()=>window.stream);
    await voice({kind:"state",on:true});
    await voice({kind:"transcript",role:"agent",final:true,text:"第一步已完成"});
    await display("reply");
    await voice({kind:"turn_error",terminal:true,code:"task",problemKind:"generic",settingsPane:"settings",text:"目标窗口已关闭"});
    const problemBeforeMute=await display("problem");
    await voice({kind:"state",on:false});
    await island.evaluate(()=>finishLive({muted:true,text:"第一步已完成"}));
    await island.waitForFunction(()=>calls.findLast(c=>c.name==="island_activity")?.args?.active===false);
    const problemAfterMute=await island.evaluate(()=>card);
    assert.equal(problemAfterMute?.kind,"problem");
    assert.equal(problemAfterMute?.id,problemBeforeMute.id);
    assert.equal(problemAfterMute?.text,"目标窗口已关闭");
    // P1-2a: Gateway turn=done followed by user dismiss must stay dismissed when muted call finishes.
    await island.goto("https://island.invalid/island.html");
    await island.click("#mic");
    await island.waitForFunction(()=>window.stream);
    await voice({kind:"route",hosted:false});
    await voice({kind:"state",on:true});
    await voice({kind:"transcript",role:"agent",final:true,text:"已关闭的网关答复"});
    await voice({kind:"turn",state:"done"});
    await display("reply");
    await answer.click("#dismiss");await send("answer_action",await action("dismiss"));
    assert.equal(await island.evaluate(()=>card),null);
    await voice({kind:"state",on:false});
    await island.evaluate(()=>finishLive({muted:true,text:"已关闭的网关答复"}));
    await island.waitForFunction(()=>calls.findLast(c=>c.name==="island_activity")?.args?.active===false);
    assert.equal(await island.evaluate(()=>card),null,"dismissed gateway reply must not resurrect on mute");
    // P1-2b: Gateway turn=asked question must retain question=true (and not auto-dismiss) on mute.
    await island.goto("https://island.invalid/island.html");
    await island.click("#mic");
    await island.waitForFunction(()=>window.stream);
    await voice({kind:"route",hosted:false});
    await voice({kind:"state",on:true});
    await voice({kind:"transcript",role:"agent",final:true,text:"请问选哪一项？"});
    await voice({kind:"turn",state:"asked"});
    const gwQuestion=await display("reply","question");
    assert.equal(gwQuestion.question,true);
    await voice({kind:"state",on:false});
    await island.evaluate(()=>finishLive({muted:true,text:"请问选哪一项？"}));
    await island.waitForFunction(()=>calls.findLast(c=>c.name==="island_activity")?.args?.active===false);
    const gwAfterMute=await island.evaluate(()=>card);
    assert.equal(gwAfterMute?.id,gwQuestion.id);
    assert.equal(gwAfterMute?.question,true);
    // P2-1: Muting must not wipe an attached voice_error note on the active reply card.
    await island.goto("https://island.invalid/island.html");
    await island.click("#mic");
    await island.waitForFunction(()=>window.stream);
    await voice({kind:"state",on:true});
    await voice({kind:"transcript",role:"agent",final:true,text:"保留附注的答复"});
    const notedBefore=await display("reply");
    await voice({kind:"voice_error",text:"语音播报暂不可用"});
    await island.waitForFunction(()=>card?.note==="语音播报暂不可用");
    await voice({kind:"state",on:false});
    await island.evaluate(()=>finishLive({muted:true,text:"保留附注的答复"}));
    await island.waitForFunction(()=>calls.findLast(c=>c.name==="island_activity")?.args?.active===false);
    const notedAfter=await island.evaluate(()=>card);
    assert.equal(notedAfter?.id,notedBefore.id);
    assert.equal(notedAfter?.note,"语音播报暂不可用");
    await island.goto("https://island.invalid/island.html?oss");
    await island.waitForSelector("#foldIsland");
    assert.match(await island.innerText("#caption strong"),/开始说话/);
    assert.doesNotMatch(await island.innerText("#caption strong"),/按住说话/);
    await island.mouse.move(0,0);
    const ossHides0=await hideCalls();
    await advance(6100);
    assert.equal(await hideCalls(),ossHides0,"non-unified mode waits 12s before idle hide");
    await advance(6100);
    assert.equal(await hideCalls(),ossHides0+1,"non-unified mode hides after 12s idle");
    await send("island-wake");
    await island.click("#foldIsland");
    await advance(450);
    assert.equal(await hideCalls(),ossHides0+2,"explicit fold button hides island");
    await send("input");
    assert.equal(await island.isVisible("#prompt"),true);
    // Boot-order race guard: if the first answer_available() returns explicit `false`
    // before the native answer window finishes creating, app.js must recover on retry
    // instead of permanently disabling CornerAnswer for the rest of the process.
    const racePage=await context.newPage();
    racePage.setDefaultTimeout(4000);
    racePage.on("pageerror",e=>{console.error(e.message);errors.push(e.message);});
    await racePage.addInitScript(()=>{
      window.raceAvail=0;
      const origInvoke=window.__TAURI__.core.invoke;
      window.__TAURI__.core.invoke=async(name,args)=>{
        if(name==="answer_available"){
          window.calls.push({name,args});
          window.raceAvail++;
          return window.raceAvail>=2;
        }
        return origInvoke(name,args);
      };
    });
    await racePage.clock.install();
    await racePage.goto("https://island.invalid/island.html");
    await racePage.waitForSelector("#keyboard");
    await racePage.clock.fastForward(400);
    await racePage.evaluate(()=>handlers.progress({payload:{idleUi:true,event:"answer",text:"启动竞态恢复测试"}}));
    await racePage.clock.fastForward(400);
    const raceCard=await racePage.evaluate(()=>card);
    assert.equal(raceCard?.kind,"reply","CornerAnswer must recover after initial answer_available===false");
    assert.equal(raceCard?.text,"启动竞态恢复测试");
    await racePage.close();
    // A cancellation can arrive before either the task or the reading-window probe finishes.
    for(const result of ["unavailable","ready","dismissed"]){
      const startup=await context.newPage();
      startup.setDefaultTimeout(4000);
      startup.on("pageerror",e=>errors.push(e.message));
      await startup.addInitScript(()=>{
        const invoke=window.__TAURI__.core.invoke;
        window.probes=0;
        window.__TAURI__.core.invoke=(name,args)=>{
          if(name!=="answer_available")return invoke(name,args);
          if(++window.probes>1)return Promise.resolve(false);
          return new Promise(resolve=>{window.resolveProbe=resolve;});
        };
      });
      await startup.clock.install();
      await startup.goto("https://island.invalid/island.html");
      await startup.evaluate(()=>handlers.input({}));
      await startup.fill("#prompt","synthetic");
      await startup.press("#prompt","Enter");
      await startup.waitForFunction(()=>window.task&&window.resolveProbe);
      const reason="已停止：权限较高，切回普通窗口后重新提交";
      await startup.evaluate(({result,reason})=>{
        handlers.cancel({payload:reason});
        if(result==="dismissed")handlers.ui_surface_escape({});
        resolveProbe(result==="ready");
      },{result,reason});
      await startup.clock.runFor(2600);
      assert.equal(await startup.evaluate(()=>probes),result==="ready"?1:6);
      assert.equal(await startup.isDisabled("#keyboard"),true);
      await startup.evaluate(()=>finish({text:"stale"}));
      await startup.waitForFunction(()=>!document.querySelector("#keyboard").disabled);
      const caption=await startup.innerText("#caption"),published=await startup.evaluate(()=>card);
      if(result==="unavailable")assert.match(caption,/已停止[\s\S]*权限较高/);
      else assert.doesNotMatch(caption,/权限较高/);
      if(result==="ready")assert.equal(published?.text,reason);
      else assert.equal(published,null);
      await startup.close();
    }
    assert.deepEqual(errors,[]);
    console.log("PASS Mac idle-hide lifecycle, wake, tray toggle, menu parity, problem routing, explicit fold and input wake");
    console.log("PASS island states, reply, approval, options, hover, timeout, safe rich text, surface and live typing");
  }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
