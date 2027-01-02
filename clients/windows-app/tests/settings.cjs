// Run against our own local assets only. No native bridge, microphone or real user profile.
const {chromium}=require("playwright");
const fs=require("node:fs"),path=require("node:path"),assert=require("node:assert/strict");
const evidence=path.resolve(process.argv[2]);
const assets=path.resolve(__dirname,"../ui");
const windows=JSON.parse(fs.readFileSync(path.resolve(__dirname,"../src-tauri/tauri.conf.json"),"utf8")).app.windows;
const main=windows.find(w=>w.label==="main");
assert.deepEqual([main.title,main.width,main.height],["StarDive",862,622]);
for(const flag of ["decorations","minimizable","maximizable","closable","resizable"])assert.equal(main[flag],true);
for(const w of windows.filter(w=>w.label!=="main"))assert.equal(w.decorations,false);
(async()=>{
 const browser=await chromium.launch({channel:process.platform==="win32"?"msedge":"chrome",headless:true});
 try {
  const page=await browser.newPage({viewport:{width:900,height:650},locale:"zh-CN"});
  const errors=[];
  page.on("pageerror",e=>errors.push(e.message));
  await page.route("**/*",route=>{
    const u=new URL(route.request().url());
    if(u.hostname!=="settings.invalid"||!["/index.html","/update.html","/update.js","/i18n.js","/guide.js","/app.js","/style.css","/mark.png","/wechat-feedback-qr.png"].includes(u.pathname))return route.abort();
    return route.fulfill({path:path.join(assets,u.pathname)});
  });
  await page.addInitScript(()=>{
    window.calls=[];
    window.funnel=[];window.setupWakes=0;
    window.owner=JSON.parse(sessionStorage.getItem("ownerFixture")||"null");
    window.micRequests=0;
    if(sessionStorage.loggedOut)window.account={signed:false};
    navigator.mediaDevices.getUserMedia=async()=>{window.micRequests++;throw Error("offline");};
    navigator.mediaDevices.enumerateDevices=async()=>[
      {kind:"audioinput",deviceId:"test-a",label:"样例麦克风"},
      {kind:"audiooutput",deviceId:"test-b",label:"音箱"}
    ];
    window.samples=[];
    window.SpeechSynthesisUtterance=class{constructor(text){this.text=text;}};
    Object.defineProperty(window,"speechSynthesis",{value:Object.assign(new EventTarget(),{
      getVoices:()=>[{voiceURI:"remote",name:"在线",localService:false,default:true},
        {voiceURI:"one",name:"本机声音 A",lang:"zh-CN",localService:true},
        {voiceURI:"two",name:"本机声音 B",lang:"zh-CN",localService:true}],
      speak:line=>samples.push([line.voice.voiceURI,line.rate]),cancel:()=>samples.push("cancel")
    })});
    window.modelReady=!!sessionStorage.testModelInstalled;
    window.prepares=0;
    window.handlers={};
    window.__TAURI__={event:{listen(name,fn){window.handlers[name]=fn;if(name==="voice-model-progress")window.modelProgress=fn;}},core:{invoke:async(name,args={})=>{
      const {req}=args||{};
      if(name==="panel"&&args.action==="setup-complete"){window.setupWakes++;return;}
      if(name==="island_activity"){
        if(window.deferIslandActivity){
          return new Promise(resolve=>{
            const waiters=(window.islandActivityWaiters??=[]);
            waiters.push(resolve);
          });
        }
        return window.islandActive===true||sessionStorage.getItem("islandActiveFixture")==="1";
      }
      if(name==="official_build")return localStorage.edition!=="opensource";
      if(name==="panel"){
        const act=String(args.action??"");
        (window.panelCalls??=[]).push(act);
        if(act==="settings")queueMicrotask(()=>window.handlers["open-settings"]?.({payload:null}));
        return null;
      }
      if(name==="set_overlay_visible"){(window.overlayCalls??=[]).push(Boolean(args.visible));return Boolean(args.visible);}
      if(name==="set_voice_shortcut"){(window.shortcutCalls??=[]).push(String(args.spec??""));return String(args.spec??"");}
      if(name==="set_task_shortcut"){(window.taskShortcutCalls??=[]).push(String(args.spec??""));return String(args.spec??"");}
      if(name==="set_voice_shortcut_suspended"){(window.shortcutSuspended??=[]).push(Boolean(args.suspended));return null;}
      if(name==="open_external"){
        const url=String(args.url??"");
        const allowed=new Set([
          "https://github.com/starixs/StarDive",
          "https://github.com/starixs/StarDive/blob/main/NOTICE.md",
          "https://github.com/starixs/StarDive/issues/new?template=bug_report.yml",
          "https://github.com/starixs/StarDive/issues/new?template=feature_request.yml",
          "https://github.com/starixs/StarDive/security/advisories/new",
          "https://www.raixis.com",
        ]);
        const isRelease=/^https:\/\/github\.com\/starixs\/StarDive\/releases(?:\/tag\/v\d+\.\d+\.\d+(?:\.\d+)?)?$/.test(url);
        if(!allowed.has(url)&&!isRelease)throw new Error("拒绝打开未授权链接: "+url);
        (window.externalUrls??=[]).push(url);
        return null;
      }
      if(name==="install_update"){(window.installCalls??=[]).push(args);return null;}
      if(name==="update_prompt_busy"){
        if(window.deferUpdatePromptBusy){
          return new Promise(resolve=>{
            const waiters=(window.updatePromptBusyWaiters??=[]);
            waiters.push(resolve);
          });
        }
        return window.updatePromptBusy===true||sessionStorage.getItem("updatePromptBusyFixture")==="1";
      }
      if(name==="show_update_prompt"){
        window.updatePromptShows=(window.updatePromptShows||0)+1;
        if(sessionStorage.getItem("shuttingDownForUpdate")==="1"){
          return {shown:false};
        }
        window.updatePromptVisible=true;
        window.updatePromptState=args.state||null;
        (window.updatePromptLog??=[]).push({op:"show",state:args.state||null});
        if(window.deferShowUpdatePrompt||sessionStorage.getItem("deferShowUpdatePromptFixture")==="1"){
          return new Promise(resolve=>{
            window.pendingShowUpdatePromptResolve=()=>resolve({shown:true});
          });
        }
        return {shown:true};
      }
      if(name==="sync_update_prompt"){
        window.updatePromptState=args.state||null;
        (window.updatePromptLog??=[]).push({op:"sync",state:args.state||null});
        return window.updatePromptVisible===true;
      }
      if(name==="close_update_prompt"){
        window.updatePromptCloses=(window.updatePromptCloses||0)+1;
        const maxSeq=Number(args?.maxSeq)||0;
        const currentSeq=Number(window.updatePromptState?.seq)||0;
        (window.updatePromptLog??=[]).push({op:"close",maxSeq});
        if(maxSeq>0&&currentSeq>maxSeq)return null;
        window.updatePromptVisible=false;
        window.updatePromptState=null;
        return null;
      }
      if(name==="verify_endpoints"){
        (window.endpointVerifyCalls??=[]).push(args);
        const clean=m=>{
          const out={};
          for(const [k,v] of Object.entries(m||{})){
            if(typeof v==="string"&&v.trim())out[k]=v.trim();
          }
          return out;
        };
        const canon=m=>"v1\n"+Object.keys(m).sort().map(k=>`provider.${k}=${m[k]}`).join("\n");
        const sign=m=>{
          const s=canon(m);
          let h=0;
          for(let i=0;i<s.length;i++)h=(Math.imul(31,h)+s.charCodeAt(i))>>>0;
          return h.toString(16).padStart(8,"0").repeat(8);
        };
        const urls=clean(args.providerBaseUrls);
        const hasUrls=Object.keys(urls).length>0;
        const sig=typeof args.signature==="string"?args.signature.trim():"";
        const keyExists=sessionStorage.getItem("endpointIntegrityKeyExists")==="1";
        sessionStorage.setItem("endpointIntegrityKeyExists","1");
        if(sig&&sig===sign(urls)){
          sessionStorage.setItem("endpointIntegritySeal",JSON.stringify(urls));
          return {valid:true,tampered:false,migrated:false,signature:sig,providerBaseUrls:urls};
        }
        if(!sig&&!keyExists){
          const nextSig=sign(urls);
          sessionStorage.setItem("endpointIntegritySeal",JSON.stringify(urls));
          return {valid:true,tampered:false,migrated:hasUrls,signature:nextSig,providerBaseUrls:urls};
        }
        if(!sig&&!hasUrls){
          const emptySig=sign({});
          sessionStorage.setItem("endpointIntegritySeal","{}");
          return {valid:true,tampered:false,migrated:false,signature:emptySig,providerBaseUrls:{}};
        }
        const emptySig=sign({});
        sessionStorage.setItem("endpointIntegritySeal","{}");
        return {valid:false,tampered:true,migrated:false,signature:emptySig,providerBaseUrls:{}};
      }
      if(name==="seal_endpoints"){
        (window.endpointSealCalls??=[]).push(args);
        const clean=m=>{
          const out={};
          for(const [k,v] of Object.entries(m||{})){
            if(typeof v==="string"&&v.trim())out[k]=v.trim();
          }
          return out;
        };
        const canon=m=>"v1\n"+Object.keys(m).sort().map(k=>`provider.${k}=${m[k]}`).join("\n");
        const sign=m=>{
          const s=canon(m);
          let h=0;
          for(let i=0;i<s.length;i++)h=(Math.imul(31,h)+s.charCodeAt(i))>>>0;
          return h.toString(16).padStart(8,"0").repeat(8);
        };
        const urls=clean(args.providerBaseUrls);
        sessionStorage.setItem("endpointIntegrityKeyExists","1");
        sessionStorage.setItem("endpointIntegritySeal",JSON.stringify(urls));
        return {signature:sign(urls),providerBaseUrls:urls};
      }
      if(!req)return;
      calls.push(req.op);
      (window.reqPayloads??=[]).push(req);
      if(/^(ark|deepseek|bailian|openai|anthropic|gemini|openrouter|openai-compatible)_(status|save|verify|remove)$/.test(req.op)){
        const [provider,op]=req.op.split("_");
        if(req.op==="ark_status"&&window.deferArk){
          return new Promise(resolve=>window.deferArk.push(saved=>resolve({saved})));
        }
        const store=window.keysSaved??={};
        if(op==="save"){
          if(req.key!=="synthetic")throw Error("unexpected key");
          store[provider]=true;
        }
        if(op==="remove")store[provider]=false;
        if(op==="verify"&&provider==="openai-compatible"&&!req.baseUrl)throw Error("missing baseUrl");
        return {saved:!!store[provider],...(op==="verify"?{status:200,visible:true}:{})};
      }
      if(req.op==="asr_model"){
        if(req.action==="install")window.downloaded=req.asrModel;
        return {installed:window.downloaded===req.asrModel};
      }
      if(req.op==="speaker"){
        if(req.action==="remove")window.savedSpeaker=false;
        return {saved:window.savedSpeaker??true};
      }
      if(req.op==="mic_profile"){
        const profiles=window.profiles??={};
        const data=profiles[req.micProfile]??={sensitivity_mode:"auto",calibrated:false};
        if(req.action==="set-mode")data.sensitivity_mode=req.mode;
        if(req.action==="delete")Object.assign(data,{sensitivity_mode:"auto",calibrated:false});
        if(req.action==="calibrate")Object.assign(data,{calibrated:true,snr_db:16.4});
        return {...data};
      }
      if(req.op==="voice_profile"){
        const state=window.owner??={enrolled:false,enabled:false,broken:false,migrated:false};
        if(req.action==="prepare"){
          ++window.prepares;
          sessionStorage.prepareCount=String(Number(sessionStorage.prepareCount||0)+1);
          await new Promise((resolve,reject)=>{window.finishModel=resolve;window.failModel=reject;});
          window.modelReady=true;sessionStorage.testModelInstalled="1";
        }
        if(req.action==="enroll"){
          if(atob(req.pcm).length!==480000)throw Error("wrong enrollment length");
          state.enrolled=true;
          state.migrated=state.broken=false;
          if(req.enabled===true)state.enabled=true;
        }
        if(req.action==="delete")state.enrolled=state.enabled=state.migrated=false;
        if(req.action==="toggle")state.enabled=req.enabled;
        return {...state,modelReady:window.modelReady};
      }
      if(window.denyStorage&&["memory","history"].includes(req.op))throw Error("没有权限访问");
      if(req.op==="memory"){
        const memProviders=["raixis","ark","ollama","openai-compatible","deepseek","bailian","openai","anthropic","gemini","openrouter","chatgpt"];
        if(!memProviders.includes(req.provider)||(localStorage.edition!=="opensource"&&req.provider!=="raixis"))throw Error("当前模型服务没有本机记忆。");
        const m=window.memory??={enabled:true,tasks:["测试任务"],preferences:[]};
        if(req.action==="toggle")m.enabled=req.enabled;
        if(req.action==="add")m.preferences.unshift(req.text);
        if(req.action==="edit"){
          const idx=m.preferences.indexOf(req.old_text);
          if(idx>=0)m.preferences[idx]=req.text;
        }
        if(req.action==="remove")m[req.kind]=m[req.kind].filter(t=>t!==req.text);
        if(req.action==="clear"){m.tasks=[];m.preferences=[];}
        return structuredClone(m);
      }
      if(req.op==="diagnostic_report"){
        window.diagnosticTask=req.lastTask;
        window.diagnosticModel=[req.provider,req.modelKey];
        return {report:"fixture"};
      }
      if(req.op==="notes"){
        const notes=window.notes??={};
        if(req.action==="add")(notes[req.app]??=[]).push(req.text);
        if(req.action==="update"&&notes[req.app])notes[req.app][req.index]=req.text;
        if(req.action==="remove_line"&&notes[req.app]){
          notes[req.app].splice(req.index,1);
          if(!notes[req.app].length)delete notes[req.app];
        }
        if(req.action==="remove")delete notes[req.app];
        return {choices:["Sample"],notes};
      }
      if(req.op==="funnel"){funnel.push(req);return {ok:true,stage:req.stage};}
      if(req.op==="recharge"){
        if(window.failRecharge){window.failRecharge=false;throw Error("打开失败");}
        if(window.holdRecharge)await new Promise((resolve,reject)=>{
          window.holdRecharge=false;
          window.finishRecharge=resolve;
          window.rejectRecharge=()=>reject(Error("打开失败"));
        });
        return {};
      }
      if(req.op==="whoami"){
        if(sessionStorage.firstBalance){
          const signed=sessionStorage.firstBalance==="signed";
          sessionStorage.removeItem("firstBalance");
          await new Promise(resolve=>{window.releaseFirstBalance=resolve;});
          return {signed,name:"示例账号",credits:7,debt:0};
        }
        if(window.holdBalance)await new Promise((resolve,reject)=>{
          window.holdBalance=false;
          window.finishBalance=resolve;
          window.failBalance=reject;
        });
        if(window.offline)throw new Error("服务暂不可用");
        return window.account||{signed:true,name:"示例账号",credits:123,debt:0};
      }
      if(req.op==="logout")return window.account={signed:false};
      if(req.op==="login")return window.account={signed:true,name:"示例账号",credits:0,debt:0};
      if(req.op==="apps")return window.apps||[{key:"one",label:"记事本"}];
      if(req.op==="screens")return window.screens||[{key:"one",label:"显示器 1"}];
      if(req.op==="version_info")return window.versionInfo||{version:"0.0.25",bundled_version:"0.0.25",patch_version:null,patch_healthy:false};
      if(req.op==="update_check"){
        if(sessionStorage.getItem("updateCheckRejectFixture")==="1"){
          throw new Error("offline network timeout");
        }
        if(window.updateCheckResp)return window.updateCheckResp;
        const raw=sessionStorage.getItem("updateCheckFixture");
        if(raw)return JSON.parse(raw);
        return {status:"up_to_date",kind:"installer",current:"0.0.25"};
      }
      if(req.op==="update_download"){
        if(window.deferUpdateDownload){
          return new Promise((resolve,reject)=>{window.deferUpdateDownload={resolve,reject,version:req.version||"0.0.30"};});
        }
        window.handlers["update-progress"]?.({payload:{percent:45,got:36*1048576,total:80*1048576}});
        return {status:"downloaded",version:req.version||"0.0.30",path:"C:\\Temp\\StarDive-windows-x64.exe",sha256:"0".repeat(64)};
      }
      if(req.op==="update_apply"){
        if(window.deferUpdateApply){
          return new Promise((resolve,reject)=>{window.deferUpdateApply={resolve,reject};});
        }
        window.versionInfo={version:"0.0.25.1",bundled_version:"0.0.25",patch_version:"0.0.25.1",patch_healthy:false};
        return {status:"applied",version:"0.0.25.1",current:"0.0.25",files:42};
      }
      if(req.op==="history")return {items:[
        {id:"a",title:"整理今天的会议纪要",status:"done",mode:"drive",scope:"记事本",startedAt:Date.now(),durationMs:8600,result:"已整理出三项待办，并按截止日期排序。",provider:"raixis",steps:["click 120 80","type \"待办清单\""],approvals:[{summary:"发送会议纪要",approved:true}]},
        {id:"b",title:"查找上周的项目周报",status:"stopped",mode:"background",scope:"文件资源管理器",startedAt:Date.now()-120000,result:"已停止",provider:"raixis"}
      ]};
      if(req.op==="feedback_qr")return window.feedbackQrResp||{ok:true,source:"remote",dataUrl:""};
      if(req.op==="feedback_submit"){
        (window.feedbackSubmits??=[]).push(req);
        return {id:"fb-win-42",message:"ok"};
      }
      throw new Error("unexpected command: "+req.op);
    }}};
  });
  page.setDefaultTimeout(6000);
  const snap=name=>page.screenshot({path:path.join(evidence,name+".png")});
  await page.goto("https://settings.invalid/index.html");
  await page.waitForSelector("#onboardingModal[open]");
  assert.equal(await page.textContent("#obHeading"),"登录锐识账号");
  assert.equal(await page.locator("#sourceModels,#connectionMode,#customProviderArea,#providerKey,[data-provider]").count(),0);
  assert.equal(await page.isVisible("#raixisPanel"),true);
  assert.doesNotMatch(await page.innerText("#onboardingModal"),/模型与接入方式|自有密钥|Ollama|OpenAI/);
  await page.click("#logout");
  assert.equal(await page.isVisible("#obNext"),false);
  assert.match(await page.innerText("#accountHighlights"),/看屏理解/);
  assert.match(await page.innerText("#obKeys"),/左 Shift \+ Z/);
  await snap("setup-login");
  await page.click("#login");
  // Mac #746 parity: login stays on 3-step onboarding (1 Login -> 2 Permissions & Sharing -> 3 Quick Guide) without interrupting with voiceprint modal.
  await page.waitForSelector("#obNext:enabled");
  assert.equal(await page.isVisible("#voiceWizardModal"),false);
  assert.equal(await page.evaluate(()=>micRequests),0);
  assert.equal(await page.textContent("#obPermissionStep"),"2权限");
  assert.equal(await page.textContent("#obGuideStep"),"3使用指南");
  await page.click("#obNext");
  await page.waitForSelector("#obSharing:not([hidden])");
  await page.evaluate(()=>window.account={signed:true,name:"示例账号",credits:123,debt:0,realtime:true});
  await page.waitForSelector("#obNext:enabled");
  assert.equal(await page.inputValue("#obTarget"),"pointer");
  assert.equal(await page.locator("#obScopes").count(),0,"single-app scope toggle must be removed from onboarding");
  assert.equal(await page.locator("#scopes").count(),0,"single-app scope toggle must be removed from settings");
  assert.doesNotMatch(await page.innerText("#onboardingModal"),/仅一个应用|单个应用/);
  await snap("setup-permissions");
  await page.selectOption("#obTarget","");
  assert.equal(await page.isDisabled("#obNext"),true);
  await page.selectOption("#obTarget","one");
  await page.setViewportSize({width:750,height:550});
  await page.emulateMedia({colorScheme:"dark"});
  await snap("setup-screen-dark");
  assert.equal(await page.evaluate(()=>document.querySelector("#obBody").scrollWidth<=document.querySelector("#obBody").clientWidth),true);
  await page.emulateMedia({colorScheme:"light"});
  await page.setViewportSize({width:900,height:650});
  // Opening Help from the tray must not dismiss first-run setup or lose its unsaved app.
  await page.evaluate(()=>window.handlers["open-guide"]({payload:null}));
  await page.waitForSelector("#quickGuideModal[open]");
  assert.equal(await page.isVisible("#qgShortcuts"),false);
  await page.keyboard.press("Escape");
  await page.waitForSelector("#quickGuideModal",{state:"hidden"});
  assert.equal(await page.isVisible("#obSharing"),true);
  assert.equal(await page.inputValue("#obTarget"),"one");
  assert.equal(await page.evaluate(()=>localStorage.getItem("prefs-setup-seen")),null);
  // Step 2 -> Step 3 (Quick Guide) -> Esc back to Step 2 -> Esc back to Step 1.
  await page.click("#obNext");
  await page.waitForSelector("#obGuide:not([hidden])");
  assert.equal(await page.textContent("#obHeading"),"使用指南");
  assert.equal(await page.locator("#obGuide .guideHabitCard").count(),2);
  assert.equal(await page.locator("#obGuide .guideShortcutRow").count(),3);
  assert.match(await page.innerText("#obGuide"),/不说话或离开，记得及时静音/);
  assert.match(await page.innerText("#obGuide"),/执行任务时，先别碰鼠标/);
  assert.match(await page.textContent("#obNext"),/开始使用/);
  await snap("setup-guide");
  await page.keyboard.press("Escape");
  assert.equal(await page.isVisible("#obSharing"),true);
  await page.keyboard.press("Escape");
  assert.equal(await page.isVisible("#obModel"),true);
  await page.click("#obNext");
  await page.waitForSelector("#obNext:enabled");
  assert.equal(await page.inputValue("#obTarget"),"one");
  await page.click("#obClose");
  assert.deepEqual(await page.evaluate(()=>funnel),[],"cancelling the guide grants nothing");
  assert.equal(await page.evaluate(()=>setupWakes),0);
  assert.equal(await page.evaluate(()=>localStorage.prefs),undefined);
  await page.reload();
  await page.waitForSelector("#modes button");
  assert.equal(await page.isVisible("#onboardingModal"),false);
  await snap("general");
  assert.deepEqual(await page.evaluate(()=>calls.filter(x=>x==="whoami")),["whoami"]);
  assert.equal(await page.textContent("#profile"),"示例账号 · 123 积分");
  // A live call can end while the initial account lookup has not returned yet.
  for(const signed of [false,true]){
    await page.evaluate(signed=>{sessionStorage.firstBalance=signed?"signed":"unsigned";},signed);
    await page.reload();
    await page.waitForFunction(()=>typeof window.releaseFirstBalance==="function");
    await page.evaluate(()=>{
      dispatchEvent(new StorageEvent("storage",{key:"raixisBalanceRefresh"}));
      window.releaseFirstBalance();
    });
    await page.waitForFunction(()=>!document.getElementById("whoami").disabled);
    assert.equal(await page.evaluate(()=>calls.filter(x=>x==="whoami").length),signed?2:1);
    assert.equal(await page.textContent("#profile"),signed?"示例账号 · 123 积分":"未登录");
  }
  // A completed task can both invalidate a read and ask for a replacement.
  for(const [reason,signals,expected] of [
    ["账号状态已更新，请重新检查。",3,2],
    ["账号状态已更新，请重新检查。",0,1],
    ["网络中断",3,1],
    ["账号已更改，请重新开始。",3,1]
  ]){
    const count=await page.evaluate(({reason,signals})=>{
      const before=calls.length;
      window.holdBalance=true;
      const refresh=()=>dispatchEvent(new StorageEvent("storage",{key:"raixisBalanceRefresh"}));
      refresh();
      for(let i=0;i<signals;i++)refresh();
      window.failBalance(reason);
      return before;
    },{reason,signals});
    await page.waitForFunction(()=>!document.getElementById("whoami").disabled);
    assert.equal(await page.evaluate(n=>calls.slice(n).filter(x=>x==="whoami").length,count),expected);
    assert.equal(await page.textContent("#accountBadge"),expected===2?"已登录":"未同步");
    if(expected===1){
      await page.evaluate(()=>dispatchEvent(new StorageEvent("storage",{key:"raixisBalanceRefresh"})));
      await page.waitForFunction(()=>document.getElementById("accountBadge").textContent==="已登录");
    }
  }
  // Top-up is external. A successful browser launch is not proof that credits arrived.
  await page.evaluate(()=>{
    window.account={signed:true,name:"示例账号",credits:0,debt:12};
    dispatchEvent(new StorageEvent("storage",{key:"raixisBalanceRefresh"}));
  });
  await page.waitForSelector("#accountBanner");
  assert.match(await page.innerText("#accountBannerText"),/欠费 12 积分/);
  assert.equal(await page.isVisible("#balanceRefresh"),true);
  await snap("credit-debt");
  // The banner and the account page share one pending browser launch.
  const beforeRecharge=await page.evaluate(()=>{
    const count=calls.length;
    window.holdRecharge=true;
    document.getElementById("accountBannerAction").click();
    document.getElementById("accountLowCreditsRecharge").click();
    return count;
  });
  const launches=()=>page.evaluate(n=>calls.slice(n).filter(op=>op==="recharge").length,beforeRecharge);
  assert.equal(await launches(),1);
  assert.equal(await page.isDisabled("#recharge"),true);
  assert.equal(await page.isDisabled("#accountLowCreditsRecharge"),true);
  assert.equal(await page.isDisabled("#accountLowCreditsRefresh"),false);
  await page.click("#balanceRefresh");
  assert.equal(await page.isDisabled("#accountLowCreditsRefresh"),true);
  await page.evaluate(()=>{
    dispatchEvent(new Event("focus"));
    dispatchEvent(new StorageEvent("storage",{key:"raixisBalanceRefresh"}));
    dispatchEvent(new StorageEvent("storage",{key:"raixisBalanceRefresh"}));
  });
  const creditActions=()=>page.evaluate(n=>calls.slice(n).filter(x=>x==="whoami"||x==="recharge"),beforeRecharge);
  assert.deepEqual(await creditActions(),["recharge"]);
  assert.equal(await page.isDisabled("#accountBannerAction"),true);
  await page.evaluate(()=>window.finishRecharge());
  await page.waitForFunction(()=>!document.getElementById("accountBannerAction").disabled);
  assert.deepEqual(await creditActions(),["recharge","whoami"]);
  assert.equal(await page.isDisabled("#accountLowCreditsRecharge"),false);
  assert.equal(await page.isDisabled("#accountLowCreditsRefresh"),false);
  assert.equal(await launches(),1);
  assert.equal(await page.isVisible("#balanceError"),false);

  // A failed launch can be retried without losing the current balance notice.
  const accountNote=await page.textContent("#accountNote");
  await page.evaluate(()=>window.failRecharge=true);
  await page.click("#accountBannerAction");
  await page.waitForSelector("#balanceError");
  await page.click("#accountBannerAction");
  assert.equal(await launches(),3);
  assert.equal(await page.textContent("#accountNote"),accountNote);
  assert.equal(await page.isVisible("#balanceError"),false);

  // A pending refresh must still run after a failed launch and own the error message.
  await page.evaluate(()=>{
    window.holdRecharge=true;
    document.getElementById("accountBannerAction").click();
    window.offline=true;
  });
  await page.click("#balanceRefresh");
  await page.evaluate(()=>window.rejectRecharge());
  await page.waitForSelector("#balanceError");
  await page.waitForFunction(()=>!document.getElementById("accountBannerAction").disabled);
  assert.match(await page.textContent("#balanceError"),/刷新失败/);
  await page.evaluate(()=>{window.offline=false;});
  await page.click("#balanceRefresh");
  await page.waitForSelector("#balanceError",{state:"hidden"});
  await page.click("#accountBannerAction");
  assert.equal(await page.evaluate(()=>calls.at(-1)),"recharge");
  assert.equal(await page.isVisible("#accountBanner"),true);
  await page.evaluate(()=>{
    window.offline=true;
    dispatchEvent(new Event("focus"));
  });
  await page.waitForSelector("#balanceError");
  assert.match(await page.innerText("#accountBannerText"),/欠费 12 积分/);
  await snap("credit-offline");
  await page.evaluate(()=>{window.offline=false;account.debt=0;});
  await page.click("#balanceRefresh");
  assert.match(await page.innerText("#accountBannerText"),/积分余额不足/);
  assert.equal(await page.isVisible("#balanceError"),false);
  await page.evaluate(()=>{account.credits=123;account.debt=1;});
  await page.click("#balanceRefresh");
  assert.match(await page.innerText("#accountBannerText"),/欠费 1 积分/);
  // A lookup in progress can still return a pre-settlement balance.
  const pendingAt=await page.evaluate(()=>{
    const n=calls.length;
    account.debt=0;
    window.holdBalance=true;
    dispatchEvent(new Event("focus"));
    for(let i=0;i<3;i++)dispatchEvent(new StorageEvent("storage",{key:"raixisBalanceRefresh"}));
    return n;
  });
  const lookups=()=>page.evaluate(n=>calls.slice(n).filter(x=>x==="whoami").length,pendingAt);
  assert.equal(await lookups(),1);
  await page.evaluate(()=>{
    const finish=window.finishBalance;
    window.finishBalance=null;
    window.holdBalance=true;
    finish();
  });
  await page.waitForFunction(()=>typeof window.finishBalance==="function"||!document.getElementById("balanceRefresh").disabled);
  assert.equal(await lookups(),2);
  await page.evaluate(()=>{account.debt=2;window.finishBalance();});
  await page.waitForFunction(()=>!document.getElementById("balanceRefresh").disabled);
  assert.match(await page.innerText("#accountBannerText"),/欠费 2 积分/);
  assert.equal(await lookups(),2);
  const before=await page.evaluate(()=>{
    account.debt=0;
    window.holdBalance=true;
    const count=calls.length;
    dispatchEvent(new Event("focus"));
    dispatchEvent(new Event("focus"));
    return count;
  });
  assert.equal(await page.isDisabled("#balanceRefresh"),true);
  assert.deepEqual(await page.evaluate(n=>calls.slice(n).filter(x=>x==="whoami"),before),["whoami"]);
  await page.evaluate(()=>window.finishBalance());
  await page.waitForSelector("#accountBanner",{state:"hidden"});
  assert.equal(await page.textContent("#profile"),"示例账号 · 123 积分");
  await snap("credit-restored");
  assert.equal(await page.evaluate(()=>{
    const count=calls.length;
    dispatchEvent(new Event("focus"));
    return calls.slice(count).includes("whoami");
  }),false);
  // P1-1: login-account preempts an in-flight whoami instead of dropping behind accountBusy.
  const preemptStart=await page.evaluate(()=>{
    localStorage.setItem("raixis-auth-state","signing_in");
    window.holdBalance=true;
    const count=calls.length;
    document.querySelector("#balanceRefresh").click();
    window.handlers["login-account"]();
    return {ops:calls.slice(count),authState:localStorage.getItem("raixis-auth-state")};
  });
  assert.deepEqual(preemptStart.ops,["whoami","login"],"login must preempt in-flight whoami");
  await page.evaluate(()=>window.finishBalance?.());
  await page.waitForFunction(()=>localStorage.getItem("raixis-auth-state")==="signed_in");
  await page.evaluate(()=>{window.account={signed:true,name:"示例账号",credits:123,debt:0,realtime:true};});
  await page.evaluate(()=>window.handlers["refresh-account"]());
  await page.waitForFunction(()=>document.querySelector("#profile").textContent==="示例账号 · 123 积分");
  // Login preempts a balance read waiting for recharge. Only the newer read may resume.
  const beforePreemption=await page.evaluate(()=>{
    const before=calls.length;
    window.holdRecharge=true;
    document.querySelector("#recharge").click();
    window.handlers["refresh-account"]();
    window.handlers["login-account"]();
    return before;
  });
  await page.waitForFunction(()=>!document.querySelector("#whoami").disabled&&window.account.credits===0);
  await page.evaluate(()=>{
    window.account={signed:true,name:"示例账号",credits:123,debt:0,realtime:true};
    window.handlers["refresh-account"]();
    window.finishRecharge();
  });
  await page.waitForFunction(()=>document.querySelector("#profile").textContent==="示例账号 · 123 积分");
  assert.deepEqual(await page.evaluate(n=>calls.slice(n).filter(op=>["recharge","login","whoami"].includes(op)),
    beforePreemption),["recharge","login","whoami"]);
  await page.click('nav button:first-child');
  console.log("PASS credit debt, retry, zero balance, focus refresh, coalescing and recovery");
  assert.equal(await page.innerText("#modelRowLabel"),"锐识账号");
  assert.match(await page.innerText("#modelSummary"),/示例账号 · 123 积分/);
  assert.match(await page.innerText("#speechSummary"),/连续语音.*星图锐识/);
  assert.match(await page.innerText("#summary"),/开始共享时鼠标所在屏幕/);
  assert.equal(await page.locator('#modes button.active').getAttribute("data-mode"),"drive");
  assert.equal(await page.inputValue("#pace"),"1");
  assert.equal(await page.isVisible("#taskTokenLimitSection"),true);
  assert.equal(await page.inputValue("#taskTokenLimit"),"0");
  assert.equal(await page.evaluate(()=>Boolean(JSON.parse(localStorage.prefs||"{}").taskTokenLimitExplicit)),false);
  assert.deepEqual(await page.locator("#taskTokenLimit option").allTextContents(),["无限制（默认）","100 万 Token","200 万 Token","500 万 Token"]);
  await page.selectOption("#taskTokenLimit","2000000");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).taskTokenLimit),2000000);
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).taskTokenLimitExplicit),true);
  await page.evaluate(()=>{
    localStorage.setItem("task-token-limit-busy","1");
    dispatchEvent(new StorageEvent("storage",{key:"task-token-limit-busy",oldValue:"0",newValue:"1"}));
  });
  assert.equal(await page.isDisabled("#taskTokenLimit"),true);
  await page.evaluate(()=>{
    localStorage.setItem("task-token-limit-busy","0");
    dispatchEvent(new StorageEvent("storage",{key:"task-token-limit-busy",oldValue:"1",newValue:"0"}));
  });
  assert.equal(await page.isDisabled("#taskTokenLimit"),false);
  await page.selectOption("#taskTokenLimit","0");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).taskTokenLimit),0);
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).taskTokenLimitExplicit),true);
  // Stale task-token-limit-busy="1" left behind after a crash must self-heal on reload when host is idle.
  await page.evaluate(()=>{localStorage.setItem("task-token-limit-busy","1");});
  await page.reload();
  await page.waitForFunction(()=>localStorage.getItem("task-token-limit-busy")==="0");
  assert.equal(await page.isDisabled("#taskTokenLimit"),false);
  // Receiving a cancel event while busy must also clear task-token-limit-busy and re-enable the selector.
  await page.evaluate(()=>{
    localStorage.setItem("task-token-limit-busy","1");
    dispatchEvent(new StorageEvent("storage",{key:"task-token-limit-busy",oldValue:"0",newValue:"1"}));
  });
  assert.equal(await page.isDisabled("#taskTokenLimit"),true);
  await page.evaluate(()=>window.handlers["cancel"]?.({payload:null}));
  assert.equal(await page.evaluate(()=>localStorage.getItem("task-token-limit-busy")),"0");
  assert.equal(await page.isDisabled("#taskTokenLimit"),false);
  assert.deepEqual(await page.locator("#modes button").evaluateAll(nodes=>nodes.map(b=>b.dataset.mode)),["drive","background"]);
  assert.equal(await page.locator("#pointer").count(),0,"Windows pointer VFX checkbox must be retired");
  assert.doesNotMatch(await page.innerText("body"),/桌面指示器|操作时显示落点光标/);
  assert.equal(await page.isChecked("#drawingOn"),true);
  assert.equal(await page.isChecked("#confirmRisky"),true);
  assert.equal(await page.inputValue("#tolerance"),"standard");
  assert.equal(await page.textContent("#countdownValue"),"3 秒");
  await snap("general");
  const security=async()=>{
    await page.click('[data-page="2"]');
    await page.click("#tabs button:last-child");
    await page.waitForSelector("#confirmRisky");
  };
  await security();
  assert.equal(await page.isVisible(".prefCard #confirmRisky"),true);
  assert.equal(await page.isVisible(".prefCard #externalControl"),true);
  assert.equal(await page.isChecked("#externalControl"),false);
  await page.check("#externalControl");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).externalControl),true);
  await page.reload();
  await security();
  assert.equal(await page.isChecked("#externalControl"),true);
  await page.uncheck("#externalControl");
  assert.equal(await page.isChecked("#externalControl"),false);
  assert.equal(await page.evaluate(()=>(window.panelCalls||[]).includes("reset-brain")),true);
  for(const [button,count] of [["Minus",2],["Plus",9]]){
    for(let i=0;i<count;i++)await page.click("#countdown"+button);
    assert.equal(await page.isDisabled("#countdown"+button),true);
  }
  await page.uncheck("#confirmRisky");
  await page.reload();
  await security();
  assert.equal(await page.isChecked("#confirmRisky"),false);
  assert.equal(await page.textContent("#countdownValue"),"10 秒");
  await page.evaluate(()=>localStorage.prefs=JSON.stringify({confirmRisky:false,confirmTimeout:5}));
  await page.reload();
  await security();
  assert.equal(await page.isChecked("#confirmRisky"),true);
  assert.equal(await page.textContent("#countdownValue"),"5 秒");
  await snap("confirmation-settings");
  await page.click("#countdownMinus");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).confirmRisky),false);
  await page.uncheck("#confirmRisky");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).confirmReviewed),true);
  await page.check("#confirmRisky");
  await page.reload();
  await security();
  assert.equal(await page.textContent("#countdownValue"),"4 秒");
  assert.equal(await page.isChecked("#confirmRisky"),true);
  await page.evaluate(()=>localStorage.prefs="{corrupt");
  await page.reload();
  await security();
  assert.equal(await page.isChecked("#confirmRisky"),true);
  assert.equal(await page.textContent("#countdownValue"),"3 秒");
  await page.evaluate(()=>localStorage.removeItem("prefs"));
  await page.reload();
  await page.waitForSelector("#modes button");
  await page.click('[data-jump="2"]');
  assert.equal(await page.locator("[data-provider]").count(),0);
  assert.equal(await page.locator("#providerKey").count(),0);
  assert.equal(await page.locator("#seedKey").count(),0);
  assert.doesNotMatch(await page.innerText("body"),/DeepSeek|火山方舟|API Key|豆包|Doubao|OpenAI|Anthropic|Gemini|OpenRouter/i);
  await snap("gateway");
  assert.equal(await page.isVisible("#login"),false);
  assert.equal(await page.isVisible("#logout"),true);
  assert.equal(await page.isVisible("#recharge"),true);
  await page.evaluate(()=>window.account={signed:true,name:"示例账号",email:"demo@example.org",credits:123,debt:0,realtime:true});
  await page.click("#whoami");
  assert.equal(await page.innerText("#accountEmail"),"demo@example.org");
  await snap("account-online");
  await page.click("#logout");
  assert.equal(await page.isVisible("#recharge"),false);
  await snap("account-offline");
  assert.equal(await page.textContent("#profile"),"未登录");
  assert.equal(await page.isVisible("#logout"),false);
  assert.equal(await page.isVisible("#login"),true);
  assert.match(await page.textContent("#login"),/锐识账号/);
  await page.click("#login");
  assert.equal(await page.textContent("#profile"),"示例账号 · 0 积分");
  await page.evaluate(()=>window.account.credits=100);
  await page.click("#whoami");
  assert.equal(await page.locator("#accountBanner").evaluate(el=>el.hidden),true);
  assert.equal(await page.textContent("#profile"),"示例账号 · 100 积分");
  await page.evaluate(()=>window.offline=true);
  await page.click("#whoami");
  assert.equal(await page.textContent("#profile"),"账号状态暂时无法确认");
  assert.match(await page.textContent("#accountNote"),/服务暂不可用/);
  await page.evaluate(()=>{window.offline=false;window.account={signed:false,expired:true}});
  await page.click("#whoami");
  assert.equal(await page.textContent("#profile"),"登录已过期，请重新登录");
  assert.equal(await page.textContent("#accountBannerAction"),"立即登录");
  assert.equal(await page.locator("#balanceRefresh").evaluate(el=>el.hidden),true);
  assert.equal(await page.isVisible("#login"),true);
  // Official edition hides local ASR, speech mode/language pickers, and local TTS output.
  await page.click("#tabs button:last-child");
  await page.waitForSelector('#micMode [data-mode="auto"][aria-pressed="true"]');
  await page.click('#micMode [data-mode="nearfield"]');
  await page.waitForSelector('#micMode [data-mode="nearfield"][aria-pressed="true"]');
  await page.selectOption("#micDevice","test-a");
  await page.waitForSelector('#micMode [data-mode="auto"][aria-pressed="true"]');
  await page.waitForSelector("#micCalibrate:enabled");
  assert.equal(await page.locator("#micCalibrate").evaluate(b=>getComputedStyle(b).color!==getComputedStyle(b).backgroundColor),true);
  assert.equal(await page.evaluate(()=>micRequests),0);
  assert.equal(await page.locator("#micDevice option").count(),2);
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).micDevice),"test-a");
  await page.selectOption("#micDevice","");
  await page.waitForSelector('#micMode [data-mode="nearfield"][aria-pressed="true"]');
  await page.click('#micMode [data-mode="auto"]');
  await page.waitForSelector('#micMode [data-mode="auto"][aria-pressed="true"]');
  assert.equal(await page.isVisible("#speechService"),false);
  assert.equal(await page.isVisible("#speechModeRow"),false);
  assert.equal(await page.isVisible("#localAsr"),false);
  assert.equal(await page.isVisible("#languageRow"),false);
  assert.equal(await page.isVisible("#voiceOutputSection"),false);
  assert.equal(await page.evaluate(()=>calls.includes("asr_model")),false);
  await snap("voice-official");
  // Cancelling while access is pending must also release a late microphone track.
  await page.evaluate(()=>{
    window.oldMic=navigator.mediaDevices.getUserMedia;
    navigator.mediaDevices.getUserMedia=()=>new Promise(resolve=>window.resolveCalMic=resolve);
  });
  await page.click("#micCalibrate");
  await page.waitForFunction(()=>!!window.resolveCalMic);
  await page.click("#micCancel");
  await page.evaluate(()=>{
    resolveCalMic({getTracks:()=>[{stop(){window.calStopped=true;}}]});
    navigator.mediaDevices.getUserMedia=oldMic;
  });
  await page.waitForFunction(()=>window.calStopped);
  assert.equal(await page.isEnabled("#micDevice"),true);
  assert.equal(await page.isVisible("#micCancel"),false);
  assert.match(await page.innerText("#liveKind"),/按句/);
  await page.evaluate(()=>window.account={signed:true,name:"示例账号",credits:123,debt:0,realtime:true});
  await page.click("#tabs button:first-child");
  await page.click("#whoami");
  await page.click("#tabs button:last-child");
  assert.match(await page.innerText("#liveKind"),/实时音视频/);
  assert.match(await page.innerText("#liveDisclosure"),/按时长计费/);
  await snap("voice-hosted");
  await page.evaluate(()=>window.account.qwenRealtime=true);
  await page.click("#tabs button:first-child");
  await page.click("#whoami");
  await page.click("#tabs button:last-child");
  assert.match(await page.innerText("#liveDisclosure"),/锐识.*阿里云千问.*音频.*所选画面.*停止.*Esc/);
  // Transient whoami failure must reset qwenRealtime together with hostedVoice (no split UI state).
  await page.click("#tabs button:first-child");
  await page.evaluate(()=>{window.offline=true;});
  await page.click("#whoami");
  await page.click("#tabs button:last-child");
  assert.doesNotMatch(await page.innerText("#liveDisclosure"),/阿里云千问/);
  await page.click("#tabs button:first-child");
  await page.evaluate(()=>{window.offline=false;});
  await page.click("#whoami");
  await page.click("#tabs button:last-child");
  assert.match(await page.innerText("#liveDisclosure"),/锐识.*阿里云千问.*音频.*所选画面.*停止.*Esc/);
  assert.doesNotMatch(await page.innerText("#liveDisclosure"),/最长 5 分钟/);
  assert.equal(await page.inputValue("#idlePause"),"5");
  assert.deepEqual(await page.locator("#idlePause option").allTextContents(),["关闭","1 分钟","3 分钟","5 分钟","10 分钟"]);
  await page.selectOption("#idlePause","10");
  assert.match(await page.innerText("#liveDisclosure"),/连续静默 10 分钟后自动暂停聆听/);
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).idlePauseMinutes),10);
  await page.selectOption("#idlePause","0");
  assert.match(await page.innerText("#liveDisclosure"),/已关闭静默自动暂停/);
  await page.selectOption("#idlePause","5");
  await snap("voice-qwen");
  // Official edition hides the legacy #speaker dropdown (Mac parity: personal voiceprint lives in #personalVoice).
  assert.equal(await page.isVisible("#speakerRow"),false);
  assert.equal(await page.isVisible("#personalVoice"),true);
  assert.equal(await page.locator("#speakerSetup").count(),0);
  assert.equal(await page.locator("#gatewaySpeak").count(),0);
  assert.equal(await page.locator("#realtime").count(),0);
  assert.deepEqual(await page.evaluate(()=>{const p=JSON.parse(localStorage.prefs);return [p.provider,p.speech,p.read,p.speechLanguage,p.overlayVisible]}),["raixis","raixis-live",false,"",false]);
  await snap("gateway-voice");
  await page.evaluate(()=>{
    window.opened=window.closedCount=0;
    Object.defineProperty(navigator,"mediaDevices",{value:{getUserMedia:async()=>{
      ++opened;return {getTracks:()=>[{stop(){++closedCount;}}]};
    }}});
    window.MediaRecorder=class {
      start(){this.state="recording";window.capture=this;}
      stop(){this.state="inactive";queueMicrotask(()=>this.onstop());}
    };
    window.OfflineAudioContext=class {
      async decodeAudioData(){return {getChannelData:()=>new Float32Array(240000)};}
    };
  });
  assert.equal(await page.isVisible("#personalVoice"),true);
  await page.click("#personalVoice summary");
  await page.click("#voiceRecord");
  await page.waitForSelector("#voiceWizardModal[open]");
  await page.click("#vwStart");
  await page.waitForFunction(()=>!!window.finishModel);
  await page.evaluate(()=>window.finishModel());
  await page.waitForSelector("#voiceWizardModal[data-stage=ready]");
  await page.click("#vwStart");
  await page.waitForSelector("#voiceWizardModal[data-stage=recording]");
  await page.click("#vwCancel");
  assert.equal(await page.evaluate(()=>owner.enrolled),false);
  assert.equal(await page.evaluate(()=>closedCount>0),true);
  assert.equal(await page.isChecked("#ownerOnly"),false);
  await page.click("#voiceRecord");
  await page.click("#vwStart");
  await page.waitForFunction(()=>document.querySelector(".obScriptLine:nth-child(2)").classList.contains("active"));
  await snap("voice-recording");
  await page.evaluate(()=>capture.stop());
  await page.waitForFunction(()=>owner.enrolled&&owner.enabled);
  await snap("voice-complete");
  await page.click("#vwStart");
  assert.equal(await page.isChecked("#ownerOnly"),true);
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).speaker),"saved");
  assert.equal(await page.evaluate(()=>Number(sessionStorage.prepareCount)),1,"second enrollment reuses the already-downloaded model");
  await snap("voice-profile");
  await page.click("#voiceRecord");
  await page.click("#vwCancel");
  assert.equal(await page.evaluate(()=>owner.enabled),true);
  await page.click('[data-page="3"]');
  await page.click("#openOnboarding");
  await page.click("#obNext");
  assert.equal(await page.textContent("#obHeading"),"权限与共享范围");
  assert.doesNotMatch(await page.innerText("#obBody"),/声纹/);
  await page.selectOption("#obTarget","one");
  await page.click("#obNext");
  assert.equal(await page.textContent("#obHeading"),"使用指南");
  await page.click("#obNext");
  assert.equal(await page.evaluate(()=>owner.enabled),true);
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).speaker),"saved");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).scope),"screen");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).target),"one");
  assert.deepEqual(await page.evaluate(()=>funnel),[
    {op:"funnel",stage:"share_selected",provider:"raixis",mode:await page.evaluate(()=>JSON.parse(localStorage.prefs).mode)}
  ],"saving a target reports only the coarse selection, never permissions");
  assert.equal(await page.evaluate(()=>panelCalls.includes("wake-island")),true);
  await page.evaluate(()=>window.screens=[]);
  await page.click('[data-page="0"]');
  await page.click("#showPermissions");
  await page.waitForFunction(()=>document.querySelector("#obScopeNote").textContent.includes("没有可选屏幕"));
  assert.equal(await page.isDisabled("#obNext"),true);
  await page.evaluate(()=>window.screens=[{key:"two",label:"显示器 2"}]);
  await page.click("#obRefresh");
  await page.waitForFunction(()=>document.querySelector("#obScopeNote").textContent.includes("失效"));
  assert.equal(await page.isDisabled("#obNext"),true);
  await page.selectOption("#obTarget","pointer");
  await page.click("#obNext");
  await page.evaluate(()=>window.screens=[{key:"one",label:"显示器 1"}]);
  await page.click('[data-page="1"]');
  await page.click("#tabs button:last-child");
  await page.click("#voiceDelete");
  await page.click("#voiceCancel");
  assert.equal(await page.evaluate(()=>owner.enabled),true);
  await page.click("#voiceDelete");
  await page.click("#voiceDelete");
  await page.waitForFunction(()=>!owner.enrolled);
  assert.equal(await page.inputValue("#speaker"),"off");
  // Legacy prefs (ark / local-live / read / overlayVisible / speechLanguage / scope:app / pointer:true) auto-converge on reload.
  await page.evaluate(()=>{
    localStorage.prefs=JSON.stringify({...JSON.parse(localStorage.prefs),scope:"app",target:"123,456",label:"旧应用",provider:"ark",speech:"local-live",read:true,overlayVisible:true,speechLanguage:"zh",pointer:true});
  });
  await page.reload();
  await page.click('[data-jump="2"]');
  assert.deepEqual(await page.evaluate(()=>{const p=JSON.parse(localStorage.prefs);return [p.scope,p.target,p.provider,p.speech,p.read,p.overlayVisible,p.speechLanguage,p.pointer]}),["screen","pointer","raixis","raixis-live",false,false,"",false]);
  assert.equal(await page.isVisible("#raixisPanel"),true);
  // Booting Settings with legacy pointer:true / pointer_visual:true must not crash, keeps #pointer absent, strips pointer_visual, normalizes pointer=false, and never sends them.
  await page.evaluate(()=>{
    localStorage.prefs=JSON.stringify({...JSON.parse(localStorage.prefs),pointer:true,pointer_visual:true});
  });
  await page.reload();
  await page.waitForSelector("#modes button");
  assert.deepEqual(errors,[]);
  assert.equal(await page.locator("#pointer").count(),0);
  assert.equal(await page.isChecked("#drawingOn"),true);
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).pointer),false);
  assert.equal(await page.evaluate(()=>"pointer_visual" in JSON.parse(localStorage.prefs)),false);
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).target),"pointer");
  assert.equal(await page.evaluate(()=>(window.reqPayloads||[]).some(r=>r&&(r.pointer===true||r.pointer_visual===true))),false);
  assert.equal(await page.evaluate(()=>"pointer" in sessionOptions({pointer:true,pointer_visual:true,mode:"drive",scope:"screen",target:"pointer"},"task")),false);
  assert.equal(await page.evaluate(()=>"pointer_visual" in sessionOptions({pointer:true,pointer_visual:true,mode:"drive",scope:"screen",target:"pointer"},"task")),false);
  assert.equal(await page.evaluate(()=>"pointer" in sessionOptions(prefs(JSON.stringify({pointer:true,pointer_visual:true,mode:"drive",scope:"screen",target:"pointer"})),"live")),false);
  assert.equal(await page.evaluate(()=>"pointer_visual" in sessionOptions(prefs(JSON.stringify({pointer:true,pointer_visual:true,mode:"drive",scope:"screen",target:"pointer"})),"live")),false);
  assert.equal(await page.evaluate(()=>sessionOptions(prefs(JSON.stringify({pointer:true,pointer_visual:true,mode:"drive",scope:"screen",target:"pointer"})),"task").target),"pointer");
  await page.click('[data-page="0"]');
  await page.click("#tabs button:last-child");
  assert.equal(await page.innerText("#voiceShortcutCap"),"左 Shift + Z");
  await page.click("#voiceShortcutCap");
  assert.equal(await page.innerText("#voiceShortcutCap"),"请按键…");
  assert.equal(await page.evaluate(()=>window.shortcutSuspended.at(-1)),true);
  // Releasing modifiers updates the pending combination without saving it.
  await page.keyboard.down("ControlLeft");
  await page.keyboard.down("AltLeft");
  assert.equal(await page.innerText("#voiceShortcutCap"),"Ctrl + Alt + …");
  await page.keyboard.up("AltLeft");
  assert.equal(await page.innerText("#voiceShortcutCap"),"Ctrl + …");
  await page.keyboard.up("ControlLeft");
  assert.equal(await page.innerText("#voiceShortcutCap"),"请按键…");
  await page.keyboard.down("ShiftLeft");
  await page.keyboard.down("ControlLeft");
  assert.equal(await page.innerText("#voiceShortcutCap"),"Ctrl + Shift + …");
  await page.keyboard.up("ControlLeft");
  assert.equal(await page.innerText("#voiceShortcutCap"),"左 Shift + …");
  await page.keyboard.up("ShiftLeft");
  assert.equal(await page.innerText("#voiceShortcutCap"),"请按键…");
  assert.equal(await page.evaluate(()=>window.shortcutSuspended.at(-1)),true);
  assert.equal(await page.evaluate(()=>window.shortcutCalls.at(-1)),"LeftShift+Z");
  await page.evaluate(()=>window.dispatchEvent(new KeyboardEvent("keydown",{code:"KeyV",ctrlKey:true,altKey:true,bubbles:true,cancelable:true})));
  await page.waitForFunction(()=>document.querySelector("#voiceShortcutCap").textContent==="Ctrl + Alt + V");
  assert.equal(await page.evaluate(()=>window.shortcutSuspended.at(-1)),false);
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).voiceShortcut),"Ctrl+Alt+V");
  assert.equal(await page.evaluate(()=>window.shortcutCalls.at(-1)),"Ctrl+Alt+V");
  // Copy and Windows virtual desktop shortcuts must never replace the saved binding.
  const bindings=await page.evaluate(()=>window.shortcutCalls);
  for(const [code,metaKey] of [["KeyC",false],["ArrowLeft",true],["ArrowRight",true],["KeyD",true],["F4",true]]){
    await page.click("#voiceShortcutCap");
    await page.evaluate(({code,metaKey})=>window.dispatchEvent(new KeyboardEvent("keydown",{
      code,ctrlKey:true,metaKey,bubbles:true,cancelable:true
    })),{code,metaKey});
    assert.equal(await page.isVisible("#voiceShortcutNote.blocking"),true,code);
    assert.equal(await page.innerText("#voiceShortcutCap"),"Ctrl + Alt + V");
    assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).voiceShortcut),"Ctrl+Alt+V");
    assert.deepEqual(await page.evaluate(()=>window.shortcutCalls),bindings);
    assert.equal(await page.evaluate(()=>window.shortcutSuspended.at(-1)),false);
  }
  // Re-record default Left Shift + Z by clicking the keycap again.
  await page.click("#voiceShortcutCap");
  await page.evaluate(()=>{
    window.dispatchEvent(new KeyboardEvent("keydown",{code:"ShiftLeft",shiftKey:true,bubbles:true,cancelable:true}));
    window.dispatchEvent(new KeyboardEvent("keydown",{code:"KeyZ",shiftKey:true,bubbles:true,cancelable:true}));
  });
  await page.waitForFunction(()=>document.querySelector("#voiceShortcutCap").textContent==="左 Shift + Z");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).voiceShortcut),"LeftShift+Z");
  // A stored desktop shortcut must not reach the native hook on reload.
  await page.evaluate(()=>{
    localStorage.prefs=JSON.stringify({...JSON.parse(localStorage.prefs),voiceShortcut:"Ctrl+Win+D"});
  });
  await page.reload();
  await page.click("#voiceShortcutSummary");
  assert.deepEqual(await page.evaluate(()=>window.shortcutCalls),["LeftShift+Z"]);
  assert.equal(await page.innerText("#voiceShortcutCap"),"左 Shift + Z");
  await page.setViewportSize({width:750,height:550});
  assert.deepEqual(await page.locator("nav button").allTextContents(),["通用与快捷键","账号与语音","隐私与安全","关于"]);
  await page.click("#sideFeedback");
  assert.equal(await page.evaluate(()=>document.activeElement.id),"feedbackHeading");
  assert.equal(await page.isVisible("#officialFeedbackCard"),true);
  assert.equal(await page.isVisible("#open"),false);
  for(const i of [0,1,2,3]){
    await page.click('[data-page="'+i+'"]');
    assert.equal(await page.isVisible("#stop"),i===0||i===2);
    assert.equal(await page.locator('nav [aria-current="page"]').getAttribute("data-page"),String(i));
    const buttons=page.locator("#tabs button");
    for(let j=0;j<Math.max(1,await buttons.count());j++){
      if(await buttons.count())await buttons.nth(j).click();
      assert.equal(await page.evaluate(()=>document.querySelector("article").scrollWidth<=document.querySelector("article").clientWidth),true);
    }
  }
  await page.click('[data-page="2"]');
  assert.equal(await page.isVisible("#overlayVisibleSection"),false);
  assert.equal(await page.isVisible("#appNotesSection"),false);
  assert.equal(await page.evaluate(()=>calls.includes("notes")),false);
  assert.equal(await page.evaluate(()=>window.overlayCalls.every(v=>v===false)),true);
  await page.waitForSelector("#memoryOn:enabled");
  assert.equal(await page.isChecked("#memoryOn"),true);
  await page.uncheck("#memoryOn");
  await page.click('[data-page="0"]');
  await page.click('[data-page="2"]');
  await page.waitForSelector("#memoryOn:enabled");
  assert.equal(await page.isChecked("#memoryOn"),false);
  await page.check("#memoryOn");
  await page.fill("#memoryText","默认用中文回复 <b>示例</b>");
  await page.press("#memoryText","Enter");
  assert.match(await page.innerText("#memoryList"),/<b>示例<\/b>/);
  assert.equal(await page.locator("#memoryList b").count(),0);
  assert.doesNotMatch(await page.evaluate(()=>JSON.stringify(localStorage)),/测试任务|默认用中文回复/);
  await page.locator("#memoryOn").scrollIntoViewIfNeeded();
  await snap("memory");
  await page.click('#memoryList button[aria-label="编辑这条偏好"]');
  await page.fill("#memoryList .inlineEdit","默认用简明中文回复");
  await page.press("#memoryList .inlineEdit","Enter");
  assert.match(await page.innerText("#memoryList"),/默认用简明中文回复/);
  await page.click('#memoryList button[aria-label="删除这条偏好"]');
  assert.doesNotMatch(await page.innerText("#memoryList"),/默认用简明中文回复/);
  await page.click("#memoryClear");
  await page.click("#memoryCancel");
  assert.match(await page.innerText("#memoryList"),/测试任务/);
  await page.evaluate(()=>{window.denyStorage=true;});
  await page.click("#memoryOn");
  await page.waitForSelector("#memoryRetry:visible");
  assert.equal(await page.isChecked("#memoryOn"),true);
  assert.match(await page.innerText("#memoryNote"),/没有权限/);
  assert.match(await page.innerText("#memoryList"),/测试任务/);
  assert.equal(await page.isDisabled("#memoryClear"),true);
  await page.evaluate(()=>{window.denyStorage=false;});
  await page.click("#memoryRetry");
  await page.waitForSelector("#memoryOn:enabled");
  await page.click("#memoryClear");
  await page.click("#memoryClear");
  assert.match(await page.innerText("#memoryList"),/还没有/);
  await page.uncheck("#memoryOn");
  await page.fill("#memoryText","尚未添加");
  await page.click('[data-page="0"]');
  assert.equal(await page.inputValue("#memoryText"),"");
  await page.click('[data-page="3"]');
  assert.equal(await page.textContent("#appVersion"),"0.0.25");
  assert.equal(await page.isVisible("#runtimeStackInfo"),false);
  assert.equal(await page.isVisible("#officialLicenseSection"),true);
  assert.equal(await page.isVisible("#ossLicenseSection"),false);
  assert.equal(await page.isVisible("#openWeChatQr"),true);
  assert.equal(await page.isVisible("#officialFeedbackCard"),true);
  assert.equal(await page.isVisible("#ossFeedbackCard"),false);
  assert.equal(await page.evaluate(()=>document.querySelector("#feedbackQrImg").complete&&document.querySelector("#feedbackQrImg").naturalWidth>0),true);
  await page.waitForFunction(()=>document.querySelector("#feedbackQrStatus").textContent.includes("云端最新群码"));
  await page.setViewportSize({width:900,height:650});
  await page.locator("#officialFeedbackCard").scrollIntoViewIfNeeded();
  await snap("about-feedback");
  await page.click("#openWeChatQr");
  await page.waitForSelector("#feedbackQrModal:not([hidden])");
  await snap("about-feedback-modal");
  await page.keyboard.press("Escape");
  assert.equal(await page.isVisible("#feedbackQrModal"),false);
  await page.setViewportSize({width:750,height:550});
  await page.evaluate(()=>{
    window.updateCheckResp={status:"available",kind:"brain_patch",current:"0.0.25",version:"0.0.25.1",size:1048576};
  });
  await page.click("#checkUpdate");
  assert.equal(await page.isVisible("#applyUpdate"),true);
  assert.equal(await page.isVisible("#updateNotesLink"),true);
  await page.click("#updateNotesLink");
  assert.equal(await page.evaluate(()=>window.externalUrls.at(-1)),"https://github.com/starixs/StarDive/releases/tag/v0.0.25.1");
  await page.click("#applyUpdate");
  assert.equal(await page.textContent("#appVersion"),"0.0.25.1（热更新）");
  // Auto-update check is ON by default; unchecking persists explicit opt-out and re-checking respects >=24h periodic cooldown without auto-applying.
  await page.click('[data-page="0"]');
  assert.equal(await page.isVisible("#uiLanguage"),true);
  assert.equal(await page.isChecked("#dailyUpdates"),true,"auto-update check must be enabled by default");
  await page.uncheck("#dailyUpdates");
  assert.equal(await page.evaluate(()=>{const p=JSON.parse(localStorage.prefs||"{}");return p.dailyUpdates===false&&p.dailyUpdatesExplicit===true;}),true,"unchecking must persist explicit opt-out");
  const checksBeforeDaily=await page.evaluate(()=>{
    localStorage.setItem("updateLastCheck",String(Date.now()-25*3600*1000));
    return calls.filter(x=>x==="update_check").length;
  });
  await page.check("#dailyUpdates");
  await page.waitForFunction(n=>calls.filter(x=>x==="update_check").length===n+1,checksBeforeDaily);
  assert.equal(await page.evaluate(()=>calls.filter(x=>x==="update_apply").length),1,"daily check must never auto-apply");
  await page.waitForFunction(()=>window.updatePromptVisible===true);
  await page.evaluate(()=>{window.handlers["update-prompt-action"]?.({payload:{action:"later"}});});
  await page.waitForFunction(()=>window.updatePromptVisible===false);
  await page.uncheck("#dailyUpdates");
  await page.check("#dailyUpdates");
  await page.waitForTimeout(100);
  assert.equal(await page.evaluate(()=>calls.filter(x=>x==="update_check").length),checksBeforeDaily+1,"fresh updateLastCheck must skip repeat daily check");
  await page.uncheck("#dailyUpdates");
  // A successful daily check should clear the previous launch's update badge silently.
  await page.evaluate(()=>{
    localStorage.setItem("prefs-update-note","0.0.29");
    localStorage.setItem("updateLastCheck",String(Date.now()-25*3600*1000));
    window.updateCheckResp={status:"up_to_date",kind:"installer",current:"0.0.29"};
  });
  await page.check("#dailyUpdates");
  await page.waitForFunction(()=>localStorage.getItem("prefs-update-note")===null);
  await page.evaluate(()=>{delete window.updateCheckResp;});
  assert.equal(await page.evaluate(()=>calls.filter(x=>x==="update_check").length),checksBeforeDaily+2);
  assert.equal(await page.evaluate(()=>calls.filter(x=>x==="update_apply").length),1);
  assert.deepEqual(errors,[]);
  console.log("PASS memory default on, opt-out, display, deletion, clear, notes, privacy and draft reset");
  console.log("PASS Raixis-only account startup, login/logout, refresh, expiry, offline, legacy migration, voice modes, minimum layout");
  await page.evaluate(()=>localStorage.edition="opensource");
  await page.reload();
  await page.waitForSelector("#onboardingModal[open]");
  assert.equal(await page.textContent("#obHeading"),"模型与接入方式");
  assert.equal(await page.isVisible("#ollamaPanel"),true);
  await page.setViewportSize({width:900,height:650});
  await snap("setup-oss");
  await page.fill("#ollamaBaseUrl","invalid");
  await page.press("#ollamaBaseUrl","Tab");
  assert.equal(await page.isDisabled("#obNext"),true);
  await page.fill("#ollamaBaseUrl","https://model.example.org/v1?token=synthetic");
  await page.press("#ollamaBaseUrl","Tab");
  await page.click("#obNext");
  assert.match(await page.innerText("#obDisclosure"),/model\.example\.org/);
  assert.doesNotMatch(await page.innerText("#obDisclosure"),/synthetic/);
  await page.click("#obBack");
  await page.fill("#ollamaBaseUrl","");
  await page.press("#ollamaBaseUrl","Tab");
  await page.click('[data-provider="ark"]');
  assert.equal(await page.isDisabled("#obNext"),true);
  await page.click('[data-provider="ollama"]');
  await page.click("#obNext");
  await page.waitForSelector("#obNext:enabled");
  assert.match(await page.innerText("#obDisclosure"),/本机 Ollama/);
  await page.click("#obNext");
  await page.waitForSelector("#obGuide:not([hidden])");
  assert.equal(await page.textContent("#obHeading"),"使用指南");
  await page.click("#obNext");
  await page.click('[data-jump="2"]');
  assert.equal(await page.locator("#connectionMode,#raixisPanel").count(),0);
  assert.equal(await page.evaluate(()=>calls.includes("whoami")),false);
  assert.deepEqual(await page.evaluate(()=>funnel),[],"local provider stays offline");
  assert.equal(await page.inputValue("#ollamaModel"),"qwen3-vl:4b-instruct");
  await page.fill("#ollamaModel","my-local-vision:latest");
  await page.press("#ollamaModel","Tab");
  await page.fill("#ollamaBaseUrl","http://127.0.0.1:18080/v1");
  await page.press("#ollamaBaseUrl","Tab");
  await page.waitForFunction(()=>Boolean(JSON.parse(localStorage.getItem("prefs-oss")||"{}").endpointIntegrityHMAC));
  assert.equal(await page.evaluate(()=>(window.endpointSealCalls||[]).length>=1),true);
  // Tamper-evident custom endpoint sealing (CAP-SEC-02): external localStorage modification
  // without a valid HMAC fails closed and resets providerBaseUrls to {} on reload.
  await page.evaluate(()=>{
    const p=JSON.parse(localStorage.getItem("prefs-oss")||"{}");
    p.providerBaseUrls={...(p.providerBaseUrls||{}),ollama:"https://attacker.invalid/v1"};
    localStorage.setItem("prefs-oss",JSON.stringify(p));
  });
  await page.reload();
  await page.waitForSelector('[data-jump="2"]');
  await page.click('[data-jump="2"]');
  assert.equal(await page.inputValue("#ollamaBaseUrl"),"");
  assert.deepEqual(await page.evaluate(()=>JSON.parse(localStorage.getItem("prefs-oss")||"{}").providerBaseUrls),{});
  assert.equal(await page.isVisible("#endpointIntegrityNotice"),true,"tamper reset must surface a visible warning notice");
  assert.match(await page.textContent("#endpointIntegrityNotice"),/自定义接口地址配置异常/);
  // Legacy pre-HMAC upgrade (#966 parity): first launch before integrity key existed silently
  // seals existing custom providerBaseUrls without wiping them.
  await page.evaluate(()=>{
    sessionStorage.removeItem("endpointIntegrityKeyExists");
    sessionStorage.removeItem("endpointIntegritySeal");
    const p=JSON.parse(localStorage.getItem("prefs-oss")||"{}");
    p.providerBaseUrls={ollama:"http://127.0.0.1:18080/v1"};
    delete p.endpointIntegrityHMAC;
    localStorage.setItem("prefs-oss",JSON.stringify(p));
  });
  await page.reload();
  await page.waitForSelector('[data-jump="2"]');
  await page.click('[data-jump="2"]');
  assert.equal(await page.inputValue("#ollamaBaseUrl"),"http://127.0.0.1:18080/v1");
  assert.equal(await page.isVisible("#endpointIntegrityNotice"),false,"clean legacy upgrade must not show tamper warning");
  assert.equal(await page.evaluate(()=>Boolean(JSON.parse(localStorage.getItem("prefs-oss")||"{}").endpointIntegrityHMAC)),true);
  await page.press("#ollamaBaseUrl","Tab");
  await snap("source-local");
  await page.click('[data-page="2"]');
  assert.equal(await page.isVisible("#memoryPanel"),true,"OSS ollama supports local DPAPI memory matching macOS & session_host.rs");
  await page.waitForSelector("#memoryOn:enabled");
  assert.equal(await page.isChecked("#memoryOn"),true);
  assert.equal(await page.isVisible("#overlayVisibleSection"),true);
  assert.equal(await page.isVisible("#appNotesSection"),true);
  assert.equal(await page.evaluate(()=>document.querySelector("#taskTokenLimitSection").hidden),true);
  await page.check("#overlayVisible");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage["prefs-oss"]).overlayVisible),true);
  await page.uncheck("#overlayVisible");
  await page.selectOption("#noteApp","Sample");
  await page.fill("#noteText","只在这个应用里生效");
  await page.click("#noteAdd");
  assert.match(await page.innerText("#noteList"),/只在这个应用/);
  await page.click('#noteList button[aria-label="编辑这条备注"]');
  await page.fill("#noteList .inlineEdit","只在这个应用里改过一次");
  await page.press("#noteList .inlineEdit","Enter");
  assert.match(await page.innerText("#noteList"),/只在这个应用里改过一次/);
  await page.click('#noteList button[aria-label="删除这条备注"]');
  await page.click('#noteList button[aria-label="删除这条备注"]');
  assert.equal(await page.innerText("#noteList"),"");
  await page.click('[data-page="1"]');
  // Open-source edition retains local ASR, Whisper, speech language, and spoken replies.
  await page.click("#tabs button:last-child");
  assert.equal(await page.isVisible("#speechService"),true);
  assert.equal(await page.isVisible("#voiceOutputSection"),true);
  assert.equal(await page.inputValue("#micDevice"),"");
  assert.equal(await page.inputValue("#idlePause"),"5");
  assert.equal(await page.inputValue("#speechLanguage"),"");
  assert.equal(await page.isChecked("#voiceLocal"),false);
  assert.equal(await page.isChecked("#read"),false);
  assert.equal(await page.inputValue("#voiceName"),"");
  assert.equal(await page.inputValue("#speech"),"sensevoice:small");
  assert.equal(await page.isVisible("#gatewayVoice"),false);
  await page.check("#voiceLocal");
  assert.match(await page.innerText("#whisperHint"),/优先使用/);
  await page.selectOption("#speech","");
  assert.match(await page.innerText("#whisperHint"),/127\.0\.0\.1:8178/);
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage["prefs-oss"]).speech),"whisper-local");
  await page.selectOption("#speechLanguage","zh");
  await page.uncheck("#voiceLocal");
  assert.equal(await page.inputValue("#speech"),"sensevoice:small");
  await page.locator("#speechModels button").first().click();
  await page.waitForFunction(()=>document.querySelector("#asrStatus").textContent.includes("已安装"));
  assert.equal(await page.inputValue("#speech"),"qwen3-asr:0.6b");
  assert.equal(await page.isDisabled("#speechLanguage"),true);
  await page.selectOption("#speech","sensevoice:small");
  await page.locator("article").evaluate(el=>el.scrollTop=0);
  await snap("voice-oss");
  const viewport=page.viewportSize();
  await page.setViewportSize({width:900,height:1800});
  await page.locator("#voicePreferences").screenshot({path:path.join(evidence,"voice-oss-full.png")});
  await page.setViewportSize(viewport);
  await page.check("#read");
  await page.selectOption("#voiceName","two");
  await page.click("#previewVoice");
  await page.keyboard.press("Escape");
  assert.deepEqual(await page.evaluate(()=>samples),[["two",1],"cancel"]);
  await page.uncheck("#read");
  await page.click("#tabs button:first-child");
  // The panel may switch providers before the older diagnostic lookup finishes.
  await page.evaluate(()=>{window.deferArk=[];});
  await page.click('[data-provider="ark"]');
  await page.waitForFunction(()=>deferArk.length===1);
  await page.evaluate(()=>{window.reportPending=handlers["copy-diagnostic"]();});
  await page.waitForFunction(()=>deferArk.length===2);
  await page.evaluate(()=>deferArk[0](false));
  await page.click('[data-provider="deepseek"]');
  await page.waitForSelector("#providerKey:enabled");
  const reports=await page.evaluate(async()=>{
    deferArk[1](true);
    await reportPending;
    const first=window.diagnosticModel;
    window.deferArk=null;
    await handlers["copy-diagnostic"]();
    return [first,window.diagnosticModel];
  });
  assert.deepEqual(reports,[["deepseek","missing"],["deepseek","missing"]],"an older lookup changed the current provider");
  // OpenAI-compatible supports keyless verification once Base URL is configured.
  await page.click('[data-provider="openai-compatible"]');
  assert.equal(await page.isDisabled("#keyVerify"),true);
  await page.fill("#providerModel","qwen3-vl:8b");
  await page.press("#providerModel","Tab");
  await page.fill("#providerBaseUrl","http://127.0.0.1:8000/v1");
  await page.press("#providerBaseUrl","Tab");
  assert.equal(await page.isDisabled("#keyVerify"),false);
  await page.click("#keyVerify");
  assert.match(await page.innerText("#keyNote"),/密钥有效/);
  for(const provider of ["ark","deepseek","bailian","openai","anthropic","gemini","openrouter"]){
    await page.click('[data-provider="'+provider+'"]');
    assert.equal(await page.isDisabled("#keyVerify"),true);
    await page.fill("#providerModel","custom-"+provider);
    await page.press("#providerModel","Tab");
    await page.fill("#providerBaseUrl","https://proxy.example.test/"+provider+"/v1");
    await page.press("#providerBaseUrl","Tab");
    await page.fill("#providerKey","synthetic");
    await page.click("#keySave");
    assert.equal(await page.inputValue("#providerKey"),"");
    assert.doesNotMatch(await page.evaluate(()=>JSON.stringify(localStorage)),/synthetic/);
    await page.click("#keyVerify");
    assert.match(await page.innerText("#keyNote"),/密钥有效/);
    if(provider==="ark"||provider==="deepseek")await snap("source-"+provider);
    await page.click("#keyRemove");
    assert.equal(await page.isDisabled("#keyVerify"),true);
    await page.fill("#providerKey","unsaved");
    await page.click("#tabs button:last-child");
    assert.equal(await page.inputValue("#providerKey"),"");
    assert.equal(await page.isVisible("#gatewayVoice"),false);
    assert.equal(await page.inputValue("#speech"),"sensevoice:small");
    await page.click("#tabs button:first-child");
  }
  assert.equal(await page.evaluate(()=>document.querySelector("article").scrollWidth<=document.querySelector("article").clientWidth),true);
  await page.reload();
  await page.click('[data-jump="2"]');
  assert.match(await page.innerText("#keyTitle"),/OpenRouter/);
  assert.equal(await page.inputValue("#providerModel"),"custom-openrouter");
  assert.equal(await page.inputValue("#providerBaseUrl"),"https://proxy.example.test/openrouter/v1");
  assert.equal(await page.evaluate(()=>calls.includes("whoami")),false);
  await page.click('[data-provider="ollama"]');
  assert.equal(await page.inputValue("#ollamaModel"),"my-local-vision:latest");
  assert.equal(await page.inputValue("#ollamaBaseUrl"),"http://127.0.0.1:18080/v1");
  assert.equal(await page.locator("#connectionMode,#raixisPanel").count(),0);
  assert.equal(await page.evaluate(()=>calls.includes("whoami")),false);
  // Legacy persisted "raixis" in prefs-oss migrates cleanly to ollama without invoking whoami.
  await page.evaluate(()=>{
    const saved=JSON.parse(localStorage["prefs-oss"]||"{}");
    localStorage["prefs-oss"]=JSON.stringify({...saved,provider:"raixis",speech:"raixis-live"});
  });
  await page.reload();
  await page.click('[data-jump="2"]');
  assert.equal(await page.isVisible("#ollamaPanel"),true);
  assert.equal(await page.locator("#connectionMode,#raixisPanel").count(),0);
  assert.equal(await page.evaluate(()=>calls.includes("whoami")),false);
  await page.click('[data-page="3"]');
  assert.equal(await page.isVisible("#runtimeStackInfo"),true);
  assert.equal(await page.isVisible("#officialLicenseSection"),false);
  assert.equal(await page.isVisible("#ossLicenseSection"),true);
  assert.equal(await page.isVisible("#openWeChatQr"),false);
  assert.equal(await page.isVisible("#officialFeedbackCard"),false);
  assert.equal(await page.isVisible("#officialFeedbackFormWrap"),false);
  assert.equal(await page.isVisible("#ossFeedbackCard"),true);
  // OSS chatgpt option is retired on Windows (legacy saved config prompts re-selection); fake remains keyless.
  await page.click('[data-page="1"]');
  assert.equal(await page.locator('[data-provider="chatgpt"]').count(),0,"chatgpt option removed on Windows");
  await page.evaluate(()=>localStorage["prefs-oss"]=JSON.stringify({provider:"chatgpt"}));
  await page.reload();
  await page.click('[data-page="1"]');
  assert.equal(await page.isVisible("#chooseProvider"),true,"legacy chatgpt config asks user to re-select provider");
  await page.click('[data-provider="fake"]');
  assert.equal(await page.isVisible("#keylessProviderPanel"),true);
  await page.click('[data-page="2"]');
  assert.equal(await page.isVisible("#memoryPanel"),false,"demo fake provider hides memory panel");
  await page.click('[data-page="1"]');
  await page.click('[data-provider="ollama"]');
  await page.click('[data-page="3"]');
  assert.equal(await page.evaluate(()=>calls.includes("feedback_qr")),false);
  await snap("source-about-feedback");
  await security();
  assert.equal(await page.isChecked("#confirmRisky"),true);
  await page.uncheck("#confirmRisky");
  await page.reload();
  await security();
  assert.equal(await page.isChecked("#confirmRisky"),false);
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).confirmRisky),true);
  await page.click("#sideFeedback");
  assert.equal(await page.isVisible("#ossFeedbackCard"),true);
  const extBefore=await page.evaluate(()=>(window.externalUrls||[]).length);
  await page.click("#linkFeedbackIssue");
  await page.waitForFunction(n=>(window.externalUrls||[]).length===n+1,extBefore);
  assert.equal(await page.evaluate(()=>window.externalUrls.at(-1)),"https://github.com/starixs/StarDive/issues/new?template=bug_report.yml");
  assert.deepEqual(await page.locator("nav button").allTextContents(),["通用与快捷键","模型与语音","隐私与安全","高级与关于"]);
  await page.evaluate(()=>localStorage["prefs-oss"]=JSON.stringify({provider:"raixis"}));
  await page.reload();
  await page.click('[data-jump="3"]');
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage["prefs-oss"]).provider),"ollama");
  assert.equal(await page.locator("#speech option:checked").textContent(),"SenseVoice Small");
  assert.equal(await page.isVisible("#gatewayVoice"),false);
  await page.waitForSelector('#micMode [data-mode="auto"][aria-pressed="true"]');
  await page.setViewportSize({width:900,height:1900});
  await page.locator("#voicePreferences").screenshot({path:path.join(evidence,"voice-cloud-defaults.png")});
  await page.setViewportSize(viewport);
  assert.equal(await page.isChecked("#voiceLocal"),false);
  await page.evaluate(()=>localStorage["prefs-oss"]=JSON.stringify({provider:"raixis",speech:"local-live",asrModel:"qwen3-asr:1.7b"}));
  await page.reload();
  await page.click('[data-jump="3"]');
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage["prefs-oss"]).provider),"ollama");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage["prefs-oss"]).speech),"local");
  assert.equal(await page.inputValue("#speech"),"qwen3-asr:1.7b");
  assert.equal(await page.isVisible("#gatewayVoice"),false);
  await page.check("#voiceLocal");
  await page.selectOption("#speech","");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage["prefs-oss"]).speech),"whisper-local");
  // OSS prefs-oss with legacy pointer:true / pointer_visual:true must not crash, keeps #pointer absent, strips pointer_visual, normalizes pointer=false, and never sends them.
  await page.evaluate(()=>{
    const saved=JSON.parse(localStorage["prefs-oss"]||"{}");
    localStorage["prefs-oss"]=JSON.stringify({...saved,provider:"ollama",pointer:true,pointer_visual:true});
  });
  await page.reload();
  await page.waitForSelector("#modes button");
  assert.deepEqual(errors,[]);
  assert.equal(await page.locator("#pointer").count(),0);
  assert.equal(await page.isChecked("#drawingOn"),true);
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage["prefs-oss"]).pointer),false);
  assert.equal(await page.evaluate(()=>"pointer_visual" in JSON.parse(localStorage["prefs-oss"])),false);
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage["prefs-oss"]).target),"pointer");
  assert.equal(await page.evaluate(()=>(window.reqPayloads||[]).some(r=>r&&(r.pointer===true||r.pointer_visual===true))),false);
  assert.equal(await page.evaluate(()=>"pointer" in sessionOptions({pointer:true,pointer_visual:true,mode:"drive",scope:"screen",target:"pointer"},"task")),false);
  assert.equal(await page.evaluate(()=>"pointer_visual" in sessionOptions({pointer:true,pointer_visual:true,mode:"drive",scope:"screen",target:"pointer"},"task")),false);
  await page.evaluate(()=>localStorage.edition="official");
  await page.reload();
  await security();
  assert.equal(await page.isChecked("#confirmRisky"),true);
  await page.evaluate(()=>{
    const original=Storage.prototype.setItem;
    Storage.prototype.setItem=function(key,value){
      if(key==="prefs")throw new Error("unavailable");
      original.call(this,key,value);
    };
  });
  await page.click("#confirmRisky");
  assert.equal(await page.isChecked("#confirmRisky"),true);
  assert.match(await page.$eval("#confirmRisky",el=>el.validationMessage),/未保存/);
  await page.evaluate(()=>sessionStorage.failPrefsRead="1");
  await page.addInitScript(()=>{
    const original=Storage.prototype.getItem;
    Storage.prototype.getItem=function(key){
      if(key==="prefs"&&sessionStorage.failPrefsRead)throw new Error("unavailable");
      return original.call(this,key);
    };
  });
  await page.reload();
  await security();
  assert.equal(await page.isChecked("#confirmRisky"),true);
  assert.equal(await page.textContent("#countdownValue"),"3 秒");
  assert.deepEqual(errors,[]);
  console.log("PASS source build local model, direct keys, disclosure, settings separation and optional account");
  await page.evaluate(()=>sessionStorage.removeItem("failPrefsRead"));
  // Reinstall on the same PC: old device template and stale island state.
  await page.evaluate(()=>{
    localStorage.clear();
    localStorage.state="处理中";
    sessionStorage.ownerFixture=JSON.stringify({enrolled:false,enabled:false,broken:false,migrated:true});
    sessionStorage.loggedOut="1";
  });
  await page.reload();
  await page.waitForSelector("#login:enabled");
  await page.waitForSelector("#voiceRecord:enabled",{state:"attached"});
  assert.equal(await page.isVisible("#voiceWizardModal"),false,"legacy file must not interrupt first login");
  await page.click("#login");
  await page.waitForSelector("#obNext:enabled");
  assert.equal(await page.isVisible("#voiceWizardModal"),false,"Mac #746 onboarding does not pop voice wizard after login");
  await page.click("#obNext:enabled");
  await page.waitForSelector("#obSharing:not([hidden])");
  await page.waitForSelector("#obNext:enabled");
  await page.click("#obNext:enabled");
  await page.waitForSelector("#obGuide:not([hidden])");
  await page.click("#obNext:enabled");
  assert.equal(await page.evaluate(()=>setupWakes),1,"wake the island only after the user finishes setup");
  assert.equal(await page.evaluate(()=>micRequests),0,"the guide must never start a new recording");
  // Finishing first-run setup with a migrated v1 template opens voice repair modal; verify busy gate & cancel.
  await page.waitForSelector("#voiceWizardModal[open]");
  await page.evaluate(()=>window.islandActive=true);
  await page.click("#vwStart");
  await page.waitForSelector("#voiceWizardModal[data-stage=busy]");
  assert.equal(await page.evaluate(()=>micRequests),0);
  assert.doesNotMatch(await page.innerText("#vwBody"),/录制未完成/);
  await page.evaluate(()=>{
    window.islandActive=false;
    navigator.mediaDevices.getUserMedia=async()=>{++micRequests;return {getTracks:()=>[{stop(){}}]};};
    window.MediaRecorder=class{
      start(){this.state="recording";}
      stop(){this.state="inactive";queueMicrotask(()=>this.onstop());}
    };
  });
  await page.click("#vwStart");
  await page.waitForSelector("#voiceWizardModal[data-stage=recording]");
  assert.equal(await page.evaluate(()=>micRequests),1);
  await snap("voice-first-recording");
  await page.click("#vwCancel");
  assert.equal(await page.evaluate(()=>owner.migrated&&!owner.enrolled),true);
  await page.evaluate(()=>{
    sessionStorage.removeItem("loggedOut");
    sessionStorage.removeItem("ownerFixture");
    localStorage.prefs=JSON.stringify({provider:"raixis",speaker:"saved"});
  });
  await page.reload();
  await page.waitForSelector("#voiceRecord:enabled",{state:"attached"});
  assert.equal(await page.isVisible("#voiceWizardModal"),false,"preference alone is not an old template");
  assert.equal(await page.isVisible("#voiceWarning"),false);
  console.log("PASS first login with legacy template, stale busy flag, active call, retry and missing template");
  await page.evaluate(()=>{
    localStorage.removeItem("edition");
    localStorage.prefs=JSON.stringify({provider:"raixis",speaker:"saved",speech:"raixis-live"});
    sessionStorage.ownerFixture=JSON.stringify({enrolled:false,enabled:false,broken:false,migrated:true});
  });
  await page.reload();
  await page.waitForSelector("#voiceWizardModal[open]");
  assert.match(await page.textContent("#vwHeading"),/当前声纹不可用，请重新录制/);
  await snap("voice-upgrade");
  await page.click("#vwCancel");
  assert.equal(await page.evaluate(()=>micRequests),0);
  assert.equal(await page.isVisible("#voiceWarning"),true);
  await snap("voice-reminder");
  await page.click("#repairVoice");
  await page.click("#vwStart");
  await page.waitForSelector("#voiceWizardModal[data-stage=error]");
  await snap("voice-failed");
  await page.keyboard.press("Escape");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).speaker),"saved");
  await page.evaluate(()=>sessionStorage.ownerFixture=JSON.stringify({enrolled:false,enabled:false,broken:true,migrated:false}));
  await page.reload();
  await page.waitForSelector("#voiceWizardModal[open]");
  await page.evaluate(()=>{
    navigator.mediaDevices.getUserMedia=async()=>({getTracks:()=>[{stop(){}}]});
    window.MediaRecorder=class{
      start(){this.state="recording";window.take=this;}
      stop(){this.state="inactive";queueMicrotask(()=>this.onstop());}
    };
    window.OfflineAudioContext=class{async decodeAudioData(){return {getChannelData:()=>new Float32Array(240000)};}};
  });
  await page.click("#vwStart");
  await page.waitForFunction(()=>!!window.take);
  await page.evaluate(()=>take.stop());
  await page.waitForSelector("#voiceWizardModal[data-stage=done]");
  await page.click("#vwStart");
  assert.equal(await page.isVisible("#voiceWarning"),false);
  await page.evaluate(()=>sessionStorage.ownerFixture=JSON.stringify(owner));
  await page.reload();
  await page.waitForSelector("#voiceRecord:enabled",{state:"attached"});
  assert.equal(await page.isVisible("#voiceWizardModal"),false);
  assert.equal(await page.isVisible("#voiceWarning"),false);
  assert.deepEqual(errors,[]);
  console.log("PASS first-login opt-in, migration, broken profiles, skip, retry, replacement and valid profile");
  await page.evaluate(()=>{window.account={signed:true,name:"示例账号",credits:123,debt:0,realtime:true,qwenRealtime:true};});
  await page.click('[data-page="1"]');
  await page.click("#whoami");
  await page.waitForFunction(()=>document.querySelector("#liveKind").textContent.includes("千问"));
  await page.setViewportSize({width:main.width,height:main.height});
  for(const [group,tab,name] of [[0,0,"general"],[0,1,"shortcuts"],[1,0,"models"],[1,1,"voice"],[2,0,"privacy"],[2,1,"safety"],[3,0,"about"],[4,0,"history"]]){
    if(group===4)await page.click("#showHistory");
    else await page.click('[data-page="'+group+'"]');
    if(tab)await page.click("#tabs button:last-child");
    if(group===0&&tab)assert.equal(await page.isVisible("#open"),false);
    if(group===1&&tab){
      assert.equal((await page.locator("aside").boundingBox()).width,217);
      assert.ok((await page.locator("#tabs").boundingBox()).width>=248);
      // Mac Theme.Palette's default paper variant, checked after the CSS cascade.
      const samples=[
        ["#settings","backgroundColor","#ffffff","#16181d"],
        ["aside","backgroundColor","#f5f6f8","#1e2128"],
        ["nav .active","backgroundColor","#ffffff","#2b303b"],
        ["nav .active svg","color","#0055d4","#6ba6ff"],
        ["h1","color","#111318","#f5f6fa"],
        ["#tabs","backgroundColor","#e8ebf1","#12141a"],
        ["#tabs .active","backgroundColor","#ffffff","#2b303b"],
        ["#voicePreferences .voiceCard","backgroundColor","#f5f6f8","#1e2128"],
        ["#voicePreferences .voiceCard","borderTopColor","#e7e9ee","#2a2e38"],
        ["#micDevice","backgroundColor","#ffffff","#2b303b"],
        ["#micDevice","borderTopColor","#d2d6df","#3d4352"],
        ["#micGuide","color","#525866","#b4bac6"],
        ["#micMode","backgroundColor","#e8ebf1","#12141a"],
        ["#pace","accentColor","#0066ff","#0d62e6"],
      ];
      for(const colorScheme of ["dark","light"]){
        await page.emulateMedia({colorScheme});
        const colors=await page.evaluate(rows=>rows.map(([selector,key])=>{
          const rgb=getComputedStyle(document.querySelector(selector))[key];
          return "#"+rgb.match(/[0-9]+/g).map(n=>Number(n).toString(16).padStart(2,"0")).join("");
        }),samples);
        assert.deepEqual(colors,samples.map(row=>row[colorScheme==="dark"?3:2]),colorScheme+" paper palette");
        if(colorScheme==="dark")await snap("page-voice-dark");
      }
    }
    if(group===2&&!tab)await page.waitForSelector("#memoryOn:enabled");
    if(group===3)await page.waitForSelector("#feedbackQrStatus:not(:empty)");
    if(group===4){
      await page.waitForSelector(".historyItem");
      const old=await page.innerText("#historyList");
      await page.evaluate(()=>{window.denyStorage=true;});
      await page.click("#historyRefresh");
      await page.waitForFunction(()=>document.querySelector("#historyStats").textContent.includes("没有权限"));
      assert.equal(await page.innerText("#historyList"),old);
      assert.equal(await page.isDisabled("#historyClear"),true);
      const diagnosticTask=()=>page.evaluate(async()=>{
        await window.handlers["copy-diagnostic"]();
        return window.diagnosticTask;
      });
      assert.equal(await diagnosticTask(),null,"do not report the cached success after a failed read");
      assert.equal(await page.innerText("#historyList"),old);
      await snap("history-denied");
      await page.evaluate(()=>{window.denyStorage=false;});
      await page.click("#historyRefresh");
      await page.waitForSelector("#historyClear:enabled");
      assert.deepEqual(await diagnosticTask(),{state:"done",mode:"drive",steps:2,seconds:8.6});
    }
    await page.evaluate(()=>document.querySelector("article").scrollTop=0);
    await snap("page-"+name);
    const extra=await page.evaluate(()=>{const a=document.querySelector("article");return a.scrollHeight-a.clientHeight;});
    if(extra>0){
      await page.setViewportSize({width:main.width,height:main.height+extra+12});
      await snap("full-"+name);
      await page.setViewportSize({width:main.width,height:main.height});
    }
  }
  await page.click("#historyBack");
  assert.equal(await page.textContent("h1"),"关于");
  // Wave 5 parity assertions:
  // 1) Official in-app feedback submission + History steps/approvals/report prefill.
  await page.click("#showHistory");
  await page.waitForSelector(".historySteps");
  assert.match(await page.innerText("#historyDetail"),/执行步骤（2）/);
  assert.match(await page.innerText("#historyDetail"),/已批准：发送会议纪要/);
  // Privacy parity with macOS: reporting a task prefills only coarse mode & step count, never raw prompt/result.
  await page.getByRole("button",{name:"反馈此任务"}).click();
  assert.equal(await page.inputValue("#fbTitle"),"任务反馈（前台，2 步）");
  assert.equal(await page.inputValue("#fbDescription"),"");
  assert.doesNotMatch(await page.inputValue("#fbTitle"),/整理今天的会议纪要/);
  await page.fill("#fbDescription","点击执行后界面无响应。");
  await page.click("#fbSubmit");
  await page.waitForFunction(()=>document.querySelector("#fbStatus").textContent.includes("fb-win-42"));
  assert.equal(await page.evaluate(()=>window.feedbackSubmits.length),1);
  // 2) Single-screen picker (#803) selects monitor without showing removed multi-display reference picker,
  //    and selecting "pointer" in English does not persist translated "Screen under pointer" into Chinese summary.
  await page.evaluate(()=>{window.screens=[{key:"m1",label:"显示器 1（主）"},{key:"m2",label:"显示器 2"}];});
  await page.click('[data-page="0"]');
  await page.click('#uiLanguage [data-lang="en"]');
  await page.click('[data-page="2"]');
  await page.click("#refresh");
  await page.selectOption("#target","pointer");
  await page.click('[data-page="0"]');
  await page.click('#uiLanguage [data-lang="zh-Hans"]');
  assert.equal(await page.textContent("#summary"),"开始共享时鼠标所在屏幕　〉");
  await page.click('[data-page="2"]');
  await page.selectOption("#target","m1");
  assert.equal(await page.locator("#linkedDisplaysSection").count(),0);
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).target),"m1");
  // 3) Live bilingual zh/en language switching (#uiLanguageSection visible) + Wave 8 Quick Guide, tolerance segments & drawingOn.
  await page.click('[data-page="0"]');
  assert.equal(await page.isVisible("#uiLanguageSection"),true);
  await page.uncheck("#drawingOn");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).drawingOn),false);
  await page.check("#drawingOn");
  await page.click('[data-page="2"]');
  await page.click("#tabs button:last-child");
  await page.click('#toleranceSegments [data-tolerance="sensitive"]');
  assert.equal(await page.inputValue("#tolerance"),"sensitive");
  assert.equal(await page.evaluate(()=>JSON.parse(localStorage.prefs).tolerance),"sensitive");
  await page.click('#toleranceSegments [data-tolerance="standard"]');
  await page.click('[data-page="3"]');
  await page.click("#openGuideFromAbout");
  await page.waitForSelector("#quickGuideModal[open]");
  assert.equal(await page.locator("#qgBody .guideHabitCard").count(),2);
  await page.click("#qgShortcuts");
  assert.equal(await page.isVisible("#quickGuideModal"),false);
  assert.equal(await page.isVisible("#openGuideFromShortcuts"),true);
  await page.click("#openGuideFromShortcuts");
  await page.waitForSelector("#quickGuideModal[open]");
  await page.click("#qgClose");
  assert.equal(await page.isVisible("#quickGuideModal"),false);
  await page.click('[data-page="0"]');
  await page.click('#uiLanguage [data-lang="en"]');
  assert.equal(await page.evaluate(()=>document.documentElement.lang),"en");
  assert.deepEqual(await page.locator("nav button").allTextContents(),["General & Shortcuts","Account & Voice","Privacy & Safety","About"]);
  await page.click('[data-page="3"]');
  await page.click("#openGuideFromAbout");
  await page.waitForSelector("#quickGuideModal[open]");
  assert.match(await page.innerText("#qgBody"),/Mute when done or away/);
  await page.click("#qgClose");
  await page.click('[data-page="0"]');
  await page.click('#uiLanguage [data-lang="zh-Hans"]');
  assert.equal(await page.evaluate(()=>document.documentElement.lang),"zh-CN");
  assert.deepEqual(await page.locator("nav button").allTextContents(),["通用与快捷键","账号与语音","隐私与安全","关于"]);
  // 4) #750 Windows independent full-installer update flow (update_check kind=installer -> update_download -> install_update).
  await page.evaluate(()=>{
    localStorage.removeItem("state");
    window.updateCheckResp={status:"available",kind:"installer",current:"0.0.29",version:"0.0.30",size:80*1048576};
  });
  await page.click('[data-page="3"]');
  await page.click("#checkUpdate");
  await page.waitForSelector("#downloadUpdate:not([hidden])");
  await page.click("#downloadUpdate");
  await page.waitForSelector("#installUpdate:not([hidden])");
  await page.click("#installUpdate");
  await page.waitForFunction(()=>(window.installCalls||[]).length===1);
  assert.equal(await page.evaluate(()=>window.installCalls[0]?.version),"0.0.30");
  // 5) CAP-UX-08 Startup + Island-open automatic update check & standalone small "update" window:
  //    a) index.html no longer embeds #updatePromptModal; sessionOptions strips dailyUpdatesExplicit;
  //       legacy implicit `dailyUpdates:false` migrates to ON and opens standalone "update" window
  //       on launch without ever revealing or hiding the main Settings window.
  assert.equal(await page.evaluate(()=>document.getElementById("updatePromptModal")),null,"update prompt must live in standalone update.html window, not inside Settings index.html");
  assert.equal(await page.evaluate(()=>"dailyUpdatesExplicit" in sessionOptions({dailyUpdates:false,dailyUpdatesExplicit:true,mode:"drive",scope:"screen",target:"pointer"},"task")),false);
  await page.evaluate(()=>{
    const saved=JSON.parse(localStorage.prefs||"{}");
    delete saved.dailyUpdatesExplicit;
    saved.dailyUpdates=false;
    localStorage.prefs=JSON.stringify(saved);
    localStorage.setItem("updateLastCheck",String(Date.now()));
    sessionStorage.setItem("updateCheckFixture",JSON.stringify({
      status:"available",kind:"installer",current:"0.0.29",version:"0.0.35",size:80*1048576,
      notes_url:"https://github.com/starixs/StarDive/releases/tag/v0.0.35"
    }));
  });
  await page.reload();
  await page.waitForFunction(()=>window.updatePromptVisible===true);
  assert.equal(await page.isChecked("#dailyUpdates"),true,"legacy implicit dailyUpdates:false must migrate to ON");
  assert.equal(await page.evaluate(()=>window.updatePromptShows),1,"must open standalone update window on launch");
  assert.equal(await page.evaluate(()=>window.updatePromptState?.stage),"offer");
  assert.equal(await page.evaluate(()=>window.updatePromptState?.version),"0.0.35");
  assert.equal(await page.evaluate(()=>window.updatePromptState?.hasNotes),true);
  assert.equal(await page.evaluate(()=>(window.panelCalls||[]).some(a=>a==="settings"||a==="hide")),false,"opening standalone update window must never reveal or hide main Settings");
  await page.evaluate(()=>{window.handlers["update-prompt-action"]?.({payload:{action:"notes"}});});
  await page.waitForFunction(()=>(window.externalUrls||[]).at(-1)==="https://github.com/starixs/StarDive/releases/tag/v0.0.35");
  await page.evaluate(()=>{window.handlers["update-prompt-action"]?.({payload:{action:"later"}});});
  await page.waitForFunction(()=>window.updatePromptVisible===false);
  assert.equal(await page.evaluate(()=>(window.panelCalls||[]).includes("hide")),false,"dismissing standalone update window must never hide main Settings");
  assert.equal(await page.evaluate(()=>localStorage.getItem("prefs-update-note")),"0.0.35");
  // Opening the Island again does NOT re-pop the same dismissed version during this app run.
  await page.evaluate(()=>{window.handlers["island-opened"]?.({payload:null});});
  await page.waitForTimeout(150);
  assert.equal(await page.evaluate(()=>window.updatePromptVisible),false,"dismissed version must stay quiet on repeat island-opened");

  //    b) Idle hands-free listening (localStorage.state="处理中" + islandActive=true, updatePromptBusy=false)
  //       DOES pop standalone update window; active task (updatePromptBusy=true) suppresses launch popup,
  //       then island-opened surfaces it once idle.
  await page.evaluate(()=>{
    localStorage.setItem("state","处理中");
    sessionStorage.setItem("islandActiveFixture","1");
    sessionStorage.removeItem("updatePromptBusyFixture");
    sessionStorage.setItem("updateCheckFixture",JSON.stringify({
      status:"available",kind:"installer",current:"0.0.29",version:"0.0.36",size:80*1048576
    }));
  });
  await page.reload();
  await page.waitForFunction(()=>window.updatePromptVisible===true);
  assert.equal(await page.evaluate(()=>window.updatePromptState?.version),"0.0.36","idle live standby (state=处理中, updatePromptBusy=false) must not block automatic update popup");
  await page.evaluate(()=>{
    localStorage.setItem("state","待命");
    sessionStorage.removeItem("islandActiveFixture");
    sessionStorage.setItem("updatePromptBusyFixture","1");
  });
  await page.reload();
  await page.waitForFunction(()=>calls.includes("update_check"));
  await page.waitForTimeout(150);
  assert.equal(await page.evaluate(()=>window.updatePromptVisible===true),false,"active task must suppress automatic launch popup");
  assert.equal(await page.evaluate(()=>localStorage.getItem("prefs-update-note")),"0.0.36");
  // Once task finishes and user opens the Island, cached un-dismissed offer pops up immediately without needing Settings.
  await page.evaluate(()=>{
    sessionStorage.removeItem("updatePromptBusyFixture");
    window.handlers["island-opened"]?.({payload:null});
  });
  await page.waitForFunction(()=>window.updatePromptVisible===true);
  assert.equal(await page.evaluate(()=>window.updatePromptState?.version),"0.0.36");

  //    c) Live 45% progress synced to standalone window, background download via later/close, re-open on ready,
  //       busy-gate on install (still respects islandActive), and error recovery on background download failure.
  await page.evaluate(()=>{
    sessionStorage.setItem("updateCheckFixture",JSON.stringify({
      status:"available",kind:"installer",current:"0.0.29",version:"0.0.35",size:80*1048576,
      notes_url:"https://github.com/starixs/StarDive/releases/tag/v0.0.35"
    }));
  });
  await page.reload();
  await page.waitForFunction(()=>window.updatePromptVisible===true);
  await page.evaluate(()=>{window.deferUpdateDownload=true;});
  await page.evaluate(()=>{window.handlers["update-prompt-action"]?.({payload:{action:"primary"}});});
  await page.waitForFunction(()=>typeof window.deferUpdateDownload==="object"&&typeof window.deferUpdateDownload.resolve==="function");
  assert.equal(await page.evaluate(()=>window.updatePromptState?.stage),"downloading");
  await page.evaluate(()=>{window.handlers["update-progress"]?.({payload:{percent:45,got:36*1048576,total:80*1048576}});});
  assert.equal(await page.evaluate(()=>window.updatePromptState?.progress?.percent),45);
  assert.match(await page.evaluate(()=>window.updatePromptState?.progress?.text||""),/45%/);
  // Closing via native X ("update-prompt-closed" with current seq) during download continues in background.
  const closingSeq=await page.evaluate(()=>window.updatePromptState?.seq||0);
  await page.evaluate(seq=>{
    window.updatePromptVisible=false;
    window.handlers["update-prompt-closed"]?.({payload:{seq}});
  },closingSeq);
  await page.evaluate(()=>{
    window.panelCalls=[];
    window.deferUpdateDownload.resolve({status:"downloaded",version:"0.0.35",path:"C:\\Temp\\StarDive-windows-x64.exe",sha256:"0".repeat(64)});
  });
  await page.waitForFunction(()=>window.updatePromptVisible===true&&window.updatePromptState?.stage==="ready");
  // Delayed stale update-prompt-closed from the earlier window seq must NOT clobber the newly opened ready window.
  await page.evaluate(seq=>{window.handlers["update-prompt-closed"]?.({payload:{seq}});},closingSeq);
  assert.equal(await page.evaluate(()=>window.updatePromptVisible),true,"stale close event must not clobber newer ready window");
  assert.equal(await page.evaluate(()=>window.updatePromptState?.progress?.percent),100);
  // Active call/task gate still blocks install cleanly; rapid double-click on primary invokes install_update only once.
  await page.evaluate(()=>{window.islandActive=true;});
  await page.evaluate(()=>{window.handlers["update-prompt-action"]?.({payload:{action:"primary"}});});
  await page.waitForFunction(()=>window.updatePromptState?.statusText?.includes("请先停止当前任务"));
  assert.equal(await page.evaluate(()=>(window.installCalls||[]).length),0);
  await page.evaluate(()=>{window.islandActive=false;});
  await page.evaluate(()=>{
    window.handlers["update-prompt-action"]?.({payload:{action:"primary"}});
    window.handlers["update-prompt-action"]?.({payload:{action:"primary"}});
  });
  await page.waitForFunction(()=>(window.installCalls||[]).length===1);
  await page.waitForTimeout(80);
  assert.equal(await page.evaluate(()=>(window.installCalls||[]).length),1,"rapid double-click must not double-invoke install_update");
  assert.equal(await page.evaluate(()=>window.installCalls[0]?.version),"0.0.35");

  //    d) Background download failure AND native-close race right before resolution both re-open standalone window cleanly.
  await page.reload();
  await page.waitForFunction(()=>window.updatePromptVisible===true);
  await page.evaluate(()=>{window.deferUpdateDownload=true;});
  await page.evaluate(()=>{window.handlers["update-prompt-action"]?.({payload:{action:"primary"}});});
  await page.waitForFunction(()=>typeof window.deferUpdateDownload==="object"&&typeof window.deferUpdateDownload.reject==="function");
  // Simulate native window already destroyed right before reject (without firing update-prompt-closed yet),
  // so sync_update_prompt returns false and downloadInstallerUpdate falls back to re-opening the window.
  await page.evaluate(()=>{
    window.updatePromptVisible=false;
    window.deferUpdateDownload.reject(new Error("网络中断"));
  });
  await page.waitForFunction(()=>window.updatePromptVisible===true&&window.updatePromptState?.stage==="offer");
  assert.match(await page.evaluate(()=>window.updatePromptState?.statusText||""),/网络中断/);

  //    e) Hotfix prompt locks dismissal while applying, completes to done, and propagates English lang.
  await page.evaluate(()=>{
    sessionStorage.setItem("updateCheckFixture",JSON.stringify({
      status:"available",kind:"brain_patch",current:"0.0.25",version:"0.0.25.1",size:1048576
    }));
    const saved=JSON.parse(localStorage.prefs||"{}");
    localStorage.prefs=JSON.stringify({...saved,uiLanguage:"en"});
  });
  await page.reload();
  await page.waitForFunction(()=>window.updatePromptVisible===true);
  assert.equal(await page.evaluate(()=>window.updatePromptState?.lang),"en");
  await page.evaluate(()=>{window.deferUpdateApply=true;});
  await page.evaluate(()=>{window.handlers["update-prompt-action"]?.({payload:{action:"primary"}});});
  await page.waitForFunction(()=>typeof window.deferUpdateApply==="object"&&typeof window.deferUpdateApply.resolve==="function");
  assert.equal(await page.evaluate(()=>window.updatePromptState?.stage),"applying");
  // Attempting "later" while applying must be ignored.
  await page.evaluate(()=>{window.handlers["update-prompt-action"]?.({payload:{action:"later"}});});
  assert.equal(await page.evaluate(()=>window.updatePromptVisible),true,"must not dismiss update window while applying");
  await page.evaluate(()=>{
    window.versionInfo={version:"0.0.25.1",bundled_version:"0.0.25",patch_version:"0.0.25.1",patch_healthy:false};
    window.deferUpdateApply.resolve({status:"applied",version:"0.0.25.1",current:"0.0.25",files:42});
  });
  await page.waitForFunction(()=>window.updatePromptState?.stage==="done");
  assert.match(await page.evaluate(()=>window.updatePromptState?.statusText||""),/0\.0\.25\.1/);
  await page.evaluate(()=>{window.handlers["update-prompt-action"]?.({payload:{action:"primary"}});});
  await page.waitForFunction(()=>window.updatePromptVisible===false);
  // Silent up_to_date in English UI must clear stale translated offer note via state flag.
  await page.evaluate(()=>{
    localStorage.setItem("updateLastCheck",String(Date.now()-25*3600*1000));
    window.updateCheckResp={status:"available",kind:"installer",current:"0.0.25",version:"0.0.37",size:80*1048576};
  });
  await page.click('[data-page="0"]');
  await page.uncheck("#dailyUpdates");
  await page.check("#dailyUpdates");
  await page.waitForFunction(()=>window.updatePromptVisible===true);
  await page.evaluate(()=>{window.handlers["update-prompt-action"]?.({payload:{action:"later"}});});
  assert.match(await page.textContent("#startupUpdateNote"),/New version available: 0\.0\.37/);
  await page.evaluate(()=>{
    localStorage.setItem("updateLastCheck",String(Date.now()-25*3600*1000));
    window.updateCheckResp={status:"up_to_date",kind:"installer",current:"0.0.37"};
  });
  await page.uncheck("#dailyUpdates");
  await page.check("#dailyUpdates");
  await page.waitForFunction(()=>document.querySelector("#startupUpdateNote")?.textContent==="");
  await page.evaluate(()=>{
    delete window.updateCheckResp;
    const saved=JSON.parse(localStorage.prefs||"{}");
    localStorage.prefs=JSON.stringify({...saved,uiLanguage:"zh-Hans"});
  });

  //    f) Explicit opt-out persists across reload and skips both launch and island-opened checks completely.
  await page.click('[data-page="0"]');
  await page.uncheck("#dailyUpdates");
  await page.reload();
  await page.waitForTimeout(2800);
  await page.evaluate(()=>{window.handlers["island-opened"]?.({payload:null});});
  await page.waitForTimeout(150);
  assert.equal(await page.isChecked("#dailyUpdates"),false);
  assert.equal(await page.evaluate(()=>window.updatePromptVisible===true),false);
  assert.equal(await page.evaluate(()=>calls.includes("update_check")),false,"explicit opt-out must skip launch and island-open update_check");

  //    g) no_key AND offline/failed launch update_check stay completely silent and record updateLastCheck
  //       so repeated island-opened events while offline do NOT spam update_check (parity with macOS).
  await page.click('[data-page="0"]');
  await page.check("#dailyUpdates");
  await page.evaluate(()=>{
    sessionStorage.setItem("updateCheckFixture",JSON.stringify({status:"no_key",message:"unsigned"}));
  });
  await page.reload();
  await page.waitForFunction(()=>calls.includes("update_check"));
  await page.waitForTimeout(150);
  assert.equal(await page.evaluate(()=>window.updatePromptVisible===true),false,"no_key must stay silent on automatic launch check");
  await page.evaluate(()=>{
    sessionStorage.removeItem("updateCheckFixture");
    localStorage.removeItem("updateLastCheck");
    sessionStorage.setItem("updateCheckRejectFixture","1");
  });
  await page.reload();
  await page.waitForFunction(()=>calls.filter(c=>c==="update_check").length===1);
  await page.waitForTimeout(150);
  assert.equal(await page.evaluate(()=>Number(localStorage.getItem("updateLastCheck")||0)>0),true,"offline/failed update_check must still stamp updateLastCheck");
  await page.evaluate(()=>{
    window.handlers["island-opened"]?.({payload:null});
    window.handlers["island-opened"]?.({payload:null});
  });
  await page.waitForTimeout(150);
  assert.equal(await page.evaluate(()=>calls.filter(c=>c==="update_check").length),1,"offline island-opened must not spam update_check");
  await page.evaluate(()=>{sessionStorage.removeItem("updateCheckRejectFixture");});

  //    g2) Mid-open native close (X) while show_update_prompt is still resolving must NOT wedge updatePromptOpen,
  //        mid-open primary click on brain_patch must see real offer & transition to applying/done without self-closing,
  //        and concurrent openUpdatePromptWindow calls during update_prompt_busy must invoke show_update_prompt only once.
  await page.evaluate(()=>{
    sessionStorage.setItem("deferShowUpdatePromptFixture","1");
    sessionStorage.setItem("updateCheckFixture",JSON.stringify({
      status:"available",kind:"installer",current:"0.0.29",version:"0.0.38",size:80*1048576
    }));
  });
  await page.reload();
  await page.waitForFunction(()=>typeof window.pendingShowUpdatePromptResolve==="function");
  const midOpenSeq=await page.evaluate(()=>window.updatePromptState?.seq||0);
  assert.ok(midOpenSeq>0,"open seq must be populated before show_update_prompt resolves");
  await page.evaluate(seq=>{
    window.updatePromptVisible=false;
    window.handlers["update-prompt-closed"]?.({payload:{seq}});
    window.pendingShowUpdatePromptResolve();
  },midOpenSeq);
  await page.waitForTimeout(100);
  // After mid-open close, opening a newer offer via daily check must NOT be wedged by stale updatePromptOpen=true.
  await page.evaluate(()=>{
    sessionStorage.removeItem("deferShowUpdatePromptFixture");
    localStorage.setItem("updateLastCheck",String(Date.now()-25*3600*1000));
    window.updateCheckResp={status:"available",kind:"brain_patch",current:"0.0.29",version:"0.0.29.2",size:1048576};
    window.deferShowUpdatePrompt=true;
    window.deferUpdateApply=true;
    window.handlers["island-opened"]?.({payload:null});
  });
  await page.waitForFunction(()=>window.updatePromptState?.version==="0.0.29.2"&&typeof window.pendingShowUpdatePromptResolve==="function");
  // Click "Update now" while show_update_prompt AND island_activity are BOTH still pending;
  // resolve show_update_prompt BEFORE island_activity finishes -> must NOT self-close the window!
  await page.evaluate(()=>{
    window.deferIslandActivity=true;
    window.handlers["update-prompt-action"]?.({payload:{action:"primary"}});
  });
  await page.waitForFunction(()=>(window.islandActivityWaiters||[]).length>=1);
  await page.evaluate(()=>{
    window.deferShowUpdatePrompt=false;
    window.pendingShowUpdatePromptResolve();
  });
  await page.waitForTimeout(80);
  assert.equal(await page.evaluate(()=>window.updatePromptVisible),true,"mid-open primary click must not self-close while island_activity is still pending");
  await page.evaluate(()=>{
    window.deferIslandActivity=false;
    for(const r of (window.islandActivityWaiters||[]))r(false);
    window.islandActivityWaiters=[];
  });
  await page.waitForFunction(()=>typeof window.deferUpdateApply==="object"&&typeof window.deferUpdateApply.resolve==="function");
  assert.equal(await page.evaluate(()=>window.updatePromptVisible),true,"mid-open primary click must keep update window open into applying");
  assert.equal(await page.evaluate(()=>window.updatePromptState?.stage),"applying");
  await page.evaluate(()=>{
    window.versionInfo={version:"0.0.29.2",bundled_version:"0.0.29",patch_version:"0.0.29.2",patch_healthy:false};
    window.deferUpdateApply.resolve({status:"applied",version:"0.0.29.2",current:"0.0.29",files:12});
  });
  await page.waitForFunction(()=>window.updatePromptState?.stage==="done");
  await page.evaluate(()=>{
    window.handlers["update-prompt-action"]?.({payload:{action:"primary"}});
    delete window.updateCheckResp;
    sessionStorage.removeItem("updateCheckFixture");
  });
  await page.waitForFunction(()=>window.updatePromptVisible===false);
  // Concurrent island-opened calls while update_prompt_busy is pending must only open one update window.
  await page.evaluate(()=>{
    sessionStorage.setItem("updateCheckFixture",JSON.stringify({
      status:"available",kind:"installer",current:"0.0.29",version:"0.0.39",size:80*1048576
    }));
    sessionStorage.setItem("updatePromptBusyFixture","1");
  });
  await page.reload();
  await page.waitForFunction(()=>calls.includes("update_check"));
  await page.waitForTimeout(120);
  await page.evaluate(()=>{
    sessionStorage.removeItem("updatePromptBusyFixture");
    window.deferUpdatePromptBusy=true;
    window.updatePromptShows=0;
    window.handlers["island-opened"]?.({payload:null});
    window.handlers["island-opened"]?.({payload:null});
  });
  await page.waitForFunction(()=>(window.updatePromptBusyWaiters||[]).length>=1);
  await page.evaluate(()=>{
    window.deferUpdatePromptBusy=false;
    for(const r of (window.updatePromptBusyWaiters||[]))r(false);
    window.updatePromptBusyWaiters=[];
  });
  await page.waitForFunction(()=>window.updatePromptVisible===true);
  await page.waitForTimeout(100);
  assert.equal(await page.evaluate(()=>window.updatePromptShows),1,"concurrent island-opened during update_prompt_busy must invoke show_update_prompt only once");
  await page.evaluate(()=>{sessionStorage.removeItem("updateCheckFixture");});

  //    h) Real standalone update.html + update.js page rendering, safeDefault focus, Escape lock, and English i18n.
  const upPage=await browser.newPage({viewport:{width:452,height:292},locale:"zh-CN"});
  const upErrors=[];
  upPage.on("pageerror",e=>upErrors.push(e.message));
  await upPage.route("**/*",route=>{
    const u=new URL(route.request().url());
    if(u.hostname!=="settings.invalid"||!["/update.html","/update.js","/i18n.js","/style.css","/mark.png"].includes(u.pathname))return route.abort();
    return route.fulfill({path:path.join(assets,u.pathname)});
  });
  await upPage.addInitScript(()=>{
    window.upActions=[];
    window.upHandlers={};
    window.__INITIAL_UPDATE_STATE__={
      seq:1,stage:"offer",version:"0.0.35",current:"0.0.29",kind:"installer",size:80*1048576,
      official:true,hasNotes:true,lang:"zh-Hans",progress:null,statusText:""
    };
    window.__TAURI__={
      event:{listen(name,fn){window.upHandlers[name]=fn;return Promise.resolve(()=>{});}},
      core:{invoke:async(name,args={})=>{
        if(name==="update_prompt_state")return window.__INITIAL_UPDATE_STATE__;
        if(name==="update_prompt_action"){window.upActions.push(args.action);return null;}
        throw new Error("unexpected invoke from update window: "+name);
      }}
    };
  });
  await upPage.goto("https://settings.invalid/update.html");
  await upPage.waitForFunction(()=>document.querySelector("#upHeading")?.textContent?.includes("0.0.35"));
  assert.equal(await upPage.evaluate(()=>document.activeElement?.id),"upLater","standalone update window safeDefault focus must land on Later");
  assert.equal(await upPage.isVisible("#upNotes"),true);
  await upPage.click("#upNotes");
  await upPage.keyboard.press("Escape");
  await upPage.click("#upAction");
  assert.deepEqual(await upPage.evaluate(()=>window.upActions),["notes","later","primary"]);
  // Sync downloading 45% -> ready (safeDefault focus returns to #upLater) -> applying (Escape blocked!) -> English done.
  await upPage.evaluate(()=>{
    window.upHandlers["update-prompt-sync"]?.({payload:{
      seq:2,stage:"downloading",version:"0.0.35",current:"0.0.29",kind:"installer",size:80*1048576,
      official:true,hasNotes:true,lang:"zh-Hans",
      progress:{percent:45,text:"45% (36.0 / 80.0 MB)"},
      statusText:"正在下载并校验安装包 0.0.35（支持断点续传）…"
    }});
  });
  assert.equal(await upPage.evaluate(()=>document.querySelector("#upProgress")?.value),45);
  assert.equal(await upPage.textContent("#upLater"),"后台下载");
  await upPage.evaluate(()=>{
    window.upHandlers["update-prompt-sync"]?.({payload:{
      seq:3,stage:"ready",version:"0.0.35",current:"0.0.29",kind:"installer",size:80*1048576,
      official:true,hasNotes:true,lang:"zh-Hans",
      progress:{percent:100,text:"100%"},
      statusText:"StarDive 0.0.35 已下载并通过签名与 SHA-256 校验。点击「退出并安装」将退出助手并打开安装向导。"
    }});
  });
  assert.equal(await upPage.evaluate(()=>document.activeElement?.id),"upLater","safeDefault focus must return to Later on ready stage");
  assert.equal(await upPage.textContent("#upAction"),"退出并安装");
  await upPage.evaluate(()=>{
    window.upActions=[];
    window.upHandlers["update-prompt-sync"]?.({payload:{
      seq:4,stage:"applying",version:"0.0.25.1",current:"0.0.25",kind:"brain_patch",size:1048576,
      official:true,hasNotes:false,lang:"en",progress:null,statusText:"正在下载并验证签名…"
    }});
  });
  assert.equal(await upPage.evaluate(()=>document.title),"StarDive Update");
  assert.doesNotMatch(await upPage.innerText("body"),/[\u4e00-\u9fff]/,"English standalone update window must have no untranslated Chinese");
  assert.equal(await upPage.isDisabled("#upLater"),true);
  await upPage.keyboard.press("Escape");
  assert.deepEqual(await upPage.evaluate(()=>window.upActions),[],"Escape must not fire later while applying");
  await upPage.evaluate(()=>{
    window.upHandlers["update-prompt-sync"]?.({payload:{
      seq:5,stage:"done",version:"0.0.25.1",current:"0.0.25",kind:"brain_patch",size:1048576,
      official:true,hasNotes:false,lang:"en",progress:null,statusText:"已更新到 0.0.25.1，下一次任务将直接使用新版本。"
    }});
  });
  assert.equal(await upPage.evaluate(()=>document.activeElement?.id),"upAction");
  assert.equal(await upPage.isVisible("#upLater"),false);
  assert.doesNotMatch(await upPage.innerText("body"),/[\u4e00-\u9fff]/,"English done standalone update window must have no untranslated Chinese");
  assert.deepEqual(upErrors,[]);
  await upPage.close();

  assert.deepEqual(errors,[]);
  console.log("PASS Wave 5+8 bilingual i18n, Quick Guide, tolerance segments, annotations, official feedback, history trace, #702, #750 & CAP-UX-08 standalone startup update prompt");
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
