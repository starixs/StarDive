/* Usage: node webview.cjs <staged directory> <empty test profile> <evidence dir>.
 * Only connects to the WebView2 instance started by this test. No task submission. */
const {chromium}=require("playwright");
const fs=require("node:fs"), path=require("node:path"),net=require("node:net");
const {spawn}=require("node:child_process"),assert=require("node:assert/strict");
const [stage,profile,evidence]=process.argv.slice(2).map(p=>path.resolve(p));
const sleep=ms=>new Promise(done=>setTimeout(done,ms));
(async()=>{
  fs.mkdirSync(profile);
  fs.mkdirSync(evidence,{recursive:true});
  const socket=net.createServer();
  await new Promise(resolve=>socket.listen(0,"127.0.0.1",resolve));
  const port=socket.address().port;
  await new Promise(resolve=>socket.close(resolve));
  const proc=spawn(path.join(stage,"StarDiveDesktop.exe"),[],{cwd:stage,windowsHide:true,env:{
    ...process.env, LOCALAPPDATA:profile,WEBVIEW2_USER_DATA_FOLDER:path.join(profile,"wv"),
    WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS:"--remote-debugging-address=127.0.0.1 --remote-debugging-port="+port
  }});
  let browser, settings;
  try{
    for(let i=0;i<65;i++){
      if(proc.exitCode!==null)throw new Error("desktop exited "+proc.exitCode);
      await sleep(200);
      try{
        const ep=await (await fetch("http://127.0.0.1:"+port+"/json/version")).json();
        browser=await chromium.connectOverCDP(ep.webSocketDebuggerUrl,{timeout:2500});break;
      }catch{}
    }
    assert.ok(browser,"WebView2 did not open");
    let island,answer;
    for(let i=0;i<40;i++){
      await sleep(200);
      const pages=browser.contexts()[0].pages().filter(p=>/^https?:\/\/tauri.localhost\//.test(p.url()));
      settings=pages.find(p=>p.url().endsWith("/")||p.url().endsWith("/index.html"));
      island=pages.find(p=>p.url().endsWith("/island.html"));
      answer=pages.find(p=>p.url().endsWith("/answer.html"));
      if(settings&&island&&answer)break;
    }
    assert.ok(island&&settings&&answer,"Missing WebViews");
    const errors=[];
    for(const p of [settings,island]){
      p.setDefaultTimeout(5000);p.on("pageerror",e=>errors.push(e.message));
      if(p===island)await p.locator(".pill").hover();
      await p.waitForSelector(p===island?"#keyboard":"#stop");
    }
    answer.on("pageerror",e=>errors.push(e.message));
    answer.on("console",m=>{if(m.type()==="error")console.error("Answer console",m.text());});
    answer.setDefaultTimeout(12000);
    const publish=card=>island.evaluate(card=>window.__TAURI__.core.invoke("answer_publish",{card}),card);
    assert.ok(await island.evaluate(()=>window.__TAURI__.core.invoke("answer_available")));
    assert.ok(await answer.evaluate(()=>window.__TAURI__.core.invoke("panel",{action:"settings"}).then(()=>false,()=>true)));
    assert.ok(await settings.evaluate(()=>window.__TAURI__.core.invoke("answer_current").then(()=>false,()=>true)));
    await publish({id:"sample",kind:"reply",text:"## 今日计划\n- 核对窗口尺寸\n- 检查小岛与回复小窗的联动",options:[]});
    // A hidden WebView may throttle animation frames until the native layout command shows it.
    await answer.waitForFunction(()=>document.querySelector("#reading .item")&&Math.abs(innerWidth-380)<=1&&innerHeight>120,
      null,{polling:100}).catch(async error=>{
        console.error("Answer layout",await answer.evaluate(async()=>[innerWidth,innerHeight,document.readyState,document.visibilityState,document.querySelector("#card")?.outerHTML.slice(0,100),await window.__TAURI__.core.invoke("answer_current"),performance.getEntriesByType("resource").map(r=>r.name)]),errors);
        throw error;
      });
    await answer.screenshot({path:path.join(evidence,"native-reply.png"),omitBackground:true});
    await publish({id:"readonly",kind:"approval",text:"是否允许本次操作？"});
    await answer.waitForFunction(()=>document.querySelector("#card").dataset.kind==="approval");
    assert.equal(await answer.locator("button:visible").count(),0);
    for(const [id,action] of [["sample","dismiss"],["readonly","choose"]]){
      assert.ok(await answer.evaluate(({id,action})=>window.__TAURI__.core.invoke("answer_event",{id,action,data:0}).then(()=>false,()=>true),{id,action}));
    }
    await publish(null);
    await answer.waitForSelector("#card",{state:"hidden"});
    for(let i=0;i<3;i++){
      const text="再次打开 "+i;
      await publish({id:"repeat-"+i,kind:"problem",text});
      await answer.waitForFunction(text=>document.querySelector("#reading").textContent===text&&Math.abs(innerWidth-456)<=1,text,{polling:100});
      await publish(null);
      await answer.waitForSelector("#card",{state:"hidden"});
    }
    await island.waitForFunction(()=>!document.querySelector(".pill").getAnimations().length,null,{polling:100});
    assert.ok(await island.locator("#caption strong").evaluate(el=>el.scrollWidth<=el.clientWidth),"shortcut clipped");
    await island.screenshot({path:path.join(evidence,"native-island.png"),omitBackground:true});
    assert.deepEqual(errors,[]);
    console.log("PASS WebView2 island, reply window, approval, stale events and permissions");
    if(process.argv.includes("--overlays-only")){
      await island.mouse.move(0,0);
      await island.waitForFunction(()=>document.visibilityState==="hidden"||document.querySelector("#islandStage")?.classList.contains("hiding"),null,{timeout:18000});
      await island.evaluate(()=>window.__TAURI__.core.invoke("panel",{action:"wake-island"}));
      await island.waitForSelector("#keyboard");
      assert.equal(await island.isVisible("#editor"),false);
      assert.equal(await island.getAttribute("#voiceSignal","data-phase"),"idle");
      assert.deepEqual(errors,[]);
      console.log("PASS WebView2 Mac idle-hide and wake without microphone");
      return;
    }
    await settings.waitForSelector("#modes button");
    await settings.waitForSelector("#onboardingModal[open]");
    await settings.screenshot({path:path.join(evidence,"setup.png")});
    await settings.click("#obClose");
    await settings.screenshot({path:path.join(evidence,"settings.png")});
    await island.screenshot({path:path.join(evidence,"island.png"),omitBackground:true});
    const click=(p,s)=>p.locator(s).evaluate(b=>b.click());
    await click(settings,'#uiLanguage [data-lang="zh-Hans"]'); // Later checks match Chinese UI text.
    const official=await settings.evaluate(()=>window.__TAURI__.core.invoke("official_build"));
    const checkModel=async(provider,model)=>{
      assert.equal(await settings.getAttribute(`[data-provider="${provider}"]`,"aria-pressed"),"true");
      assert.ok(model);
      assert.equal((await settings.textContent("#modelSummary")).replace(/\s*〉$/,""),model);
    };
    if(official)assert.match(await settings.textContent("#modelSummary"),/锐识|未登录|积分/);
    else await checkModel("ollama",await settings.inputValue("#ollamaModel"));
    await click(settings,'button[data-jump="2"]');
    if(official){
      assert.equal(await settings.locator("[data-provider]").count(),0);
      assert.equal(await settings.evaluate(()=>window.__TAURI__.core.invoke("request",{req:{op:"ark_status"}})
        .then(()=>false,()=>true)),true);
      await settings.waitForSelector("#raixisPanel");
      await settings.screenshot({path:path.join(evidence,"raixis.png")});
    }else{
      await click(settings,'[data-provider="ark"]');
      await settings.waitForFunction(()=>document.querySelector("#keyNote").textContent.includes("尚未保存"));
      assert.equal(await settings.isDisabled("#keyVerify"),true);
      await settings.screenshot({path:path.join(evidence,"ark.png")});
      assert.equal(await settings.getAttribute("#providerKey","type"),"password");
      const fixture="synthetic-test-ark-key";
      await settings.fill("#providerKey",fixture);
      await click(settings,"#keySave");
      await settings.waitForFunction(()=>document.querySelector("#keyNote").textContent.includes("已在本机加密保存"));
      assert.equal(await settings.isEnabled("#keyVerify"),true);
      await settings.screenshot({path:path.join(evidence,"saved.png")});
      await settings.fill("#providerKey","masked****key");
      assert.equal(await settings.isDisabled("#keyVerify"),true);
      await click(settings,"#keySave");
      await settings.waitForFunction(()=>document.querySelector("#keyNote").textContent.includes("遮挡"));
      assert.equal(await settings.isEnabled("#keyVerify"),true);
      assert.equal(await settings.inputValue("#providerKey"),"");
      assert.equal(await settings.evaluate(key=>JSON.stringify(localStorage).includes(key),fixture),false);
      const file=path.join(profile,"StarDive","Service",".stardive","ark_key.bin");
      const encrypted=fs.readFileSync(file);
      assert.ok(!encrypted.includes(fixture));
      const provider=()=>island.evaluate(()=>JSON.parse(localStorage["prefs-oss"]).provider);
      assert.equal(await provider(),"ark");
      for(const op of ["ark_status","deepseek_status"]){
        assert.equal(await island.evaluate(op=>window.__TAURI__.core.invoke("request",{req:{op}})
          .then(()=>false,()=>true),op),true);
      }
      await settings.reload();
      await settings.waitForSelector("#modes button");
      await checkModel("ark",await settings.getAttribute("#providerModel","placeholder"));
      await click(settings,'button[data-jump="2"]');
      await settings.waitForFunction(()=>document.querySelector("#keyNote").textContent.includes("已在本机加密保存"));
      await settings.fill("#providerKey","discard-this-draft");
      await click(settings,'#tabs button:last-child');
      assert.equal(await settings.inputValue("#providerKey"),"");
      assert.equal(await settings.isVisible("#gatewayVoice"),false);
      await settings.screenshot({path:path.join(evidence,"speech.png")});
      await click(settings,'#tabs button:first-child');
      // Returning to this tab disables provider buttons until the key status refreshes.
      await settings.click('[data-provider="deepseek"]');
      await settings.waitForFunction(()=>document.querySelector("#keyNote").textContent.includes("尚未保存"));
      assert.ok(fs.readFileSync(file).equals(encrypted));
      assert.equal(await provider(),"deepseek");
      assert.equal(await settings.locator('[data-provider="raixis"]').count(),0);
    }
    await click(settings,'nav button:first-child');
    console.log("PASS edition-specific providers, settings-only access and island sync");
    await click(settings,'button[data-mode="drive"]');
    await click(settings,'nav button[data-page="2"]');
    await click(settings,'#tabs button:last-child');
    await settings.waitForSelector("#confirmRisky");
    assert.equal(await settings.isChecked("#confirmRisky"),true);
    await click(settings,'#confirmRisky');
    assert.equal(await settings.isChecked("#confirmRisky"),false);
    await click(settings,'nav button:first-child');
    await click(settings,'button[data-mode="drive"]');
    await click(settings,'nav button[data-page="2"]');
    await click(settings,'#tabs button:last-child');
    await settings.waitForSelector("#confirmRisky");
    assert.equal(await settings.isChecked("#confirmRisky"),false);
    await click(settings,'#tabs button:first-child');
    await settings.waitForFunction(()=>document.querySelector("#target").options.length>=3);
    assert.equal(await settings.locator("#scopes").count(),0);
    await settings.selectOption("#target","");
    await click(island,"#keyboard");
    assert.equal(await settings.inputValue("#target"),"");
    await island.locator("#prompt").fill("Sample 007");
    await island.locator("#prompt").press("Enter");
    await answer.waitForFunction(()=>document.querySelector("#reading").textContent.includes("选择共享范围"));
    await click(island,"#keyboard");
    await island.waitForSelector("#prompt");
    assert.equal(await island.inputValue("#prompt"),"Sample 007");
    await click(island,"#stop");
    await island.waitForSelector("#editor",{state:"hidden"});
    await island.waitForFunction(()=>["暂停聆听","开始说话","点麦克风说话"].some(t=>document.querySelector("#caption strong").textContent.includes(t))||document.querySelector("#caption strong").textContent==="");
    await click(settings,'nav button:first-child');
    await click(settings,'button[data-mode="background"]');
    await island.waitForFunction(()=>document.querySelector("#more").title.includes("后台"));
    assert.deepEqual(errors,[]);
    console.log("WebView2 passed: settings, drive gate, screens/apps IPC, shared preferences, draft, stop");
  }finally{
    if(settings)await settings.evaluate(()=>window.__TAURI__.core.invoke("panel",{action:"quit"})).catch(()=>{});
    if(browser)await browser.close().catch(()=>{});
    await sleep(1000);
    if(proc.exitCode===null)proc.kill();
  }
})().catch(e=>{console.error(e.message);process.exitCode=1;});
