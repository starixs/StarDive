// Local island event loop only. No native requests, accounts or desktop access.
const {readFileSync}=require("node:fs");
const vm=require("node:vm");
const assert=require("node:assert/strict");
const src=readFileSync(require.resolve("../ui/app.js"),"utf8");
function island(prefs,reply,official=true,media={}){
  const events={}, ids={}, tasks=[], focusCalls=[], panels=[];
  const getElementById=id=>id==="settings"?null:(ids[id]??={
    value:"",firstElementChild:{},lastElementChild:{},focus(){},closest(){return {dataset:{}};},
    dataset:{},setAttribute(){},classList:{add(){},remove(){}}
  });
  const tauri={
    core:{invoke(name,payload){
      if(name==="official_build")return {then(fn){fn(official);}};
      if(name==="journal_ui")return Promise.resolve(true);
      if(name==="island_focus"){focusCalls.push(payload.focusable);return Promise.resolve();}
      if(name==="panel"){panels.push(payload.action);return Promise.resolve();}
      if(name==="request"){
        tasks.push(payload.req);
        return reply ? reply() : new Promise(()=>{});
      }
    }},
    event:{listen(name,fn){events[name]=fn;}}
  };
  vm.runInNewContext(src,{
    crypto:require("node:crypto"),requestAnimationFrame(){},setTimeout(){},clearTimeout(){},
    window:{__TAURI__:tauri},document:{getElementById},addEventListener(name,fn){events[name]=fn;},...media,
    localStorage:{getItem:key=>key===(official?"prefs":"prefs-oss")?JSON.stringify(prefs):null,setItem(){}}
  });
  return {events,ids,tasks,focusCalls,panels};
}
const p={drive:true,mode:"drive",scope:"screen",label:"显示器 1",target:"screen-1",provider:"raixis"};
const enter={key:"Enter",isTrusted:true};
// Legacy single-app preferences auto-migrate to single-screen pointer scope.
{
  const {ids,tasks}=island({mode:"drive",scope:"app",label:"Sample",target:"123,456",provider:"raixis"});
  ids.keyboard.onclick();
  ids.prompt.value="测试迁移";
  ids.prompt.onkeydown(enter);
  assert.equal(tasks.length,1);
  assert.equal(tasks[0].scope,"screen");
  assert.equal(tasks[0].target,"pointer");
  assert.match(ids.destination.textContent,/单屏 鼠标所在屏/);
}
for(const provider of ["ollama","openai-compatible","ark","deepseek","bailian","openai","anthropic","gemini","openrouter","unavailable"]){
  const {ids,tasks}=island({...p,provider,providerModels:{[provider]:"custom-m"},providerBaseUrls:{[provider]:"https://proxy.example.test/v1"}});
  ids.keyboard.onclick();
  ids.prompt.value="仅测试";
  ids.prompt.onkeydown(enter);
  assert.equal(tasks.length,1);
  assert.equal(tasks[0].provider,"raixis");
  assert.equal(tasks[0].model,undefined);
  assert.equal(tasks[0].baseUrl,undefined);
  assert.equal(tasks[0].text,"仅测试");
}
const expectedDestinations={
  ollama:/本机 Ollama/,
  "openai-compatible":/自定义（OpenAI 兼容）/,
  ark:/火山方舟/,
  deepseek:/DeepSeek/,
  bailian:/千问/,
  openai:/OpenAI/,
  anthropic:/Anthropic/,
  gemini:/Gemini/,
  openrouter:/OpenRouter/,
  raixis:/锐识/
};
for(const provider of ["ollama","openai-compatible","ark","deepseek","bailian","openai","anthropic","gemini","openrouter","raixis","unavailable"]){
  const customModel=provider==="raixis"?"":`custom-${provider}`;
  const customBaseUrl=provider==="raixis"?"":"https://proxy.example.test/v1";
  const {ids,tasks}=island(
    {
      ...p,
      provider,
      speech:"raixis-live",
      providerModels:customModel?{[provider]:customModel}:{},
      providerBaseUrls:customBaseUrl?{[provider]:customBaseUrl}:{}
    },
    null,provider==="raixis"
  );
  ids.keyboard.onclick();
  ids.prompt.value="仅测试";
  ids.prompt.onkeydown(enter);
  if(provider==="unavailable"){assert.equal(tasks.length,0);continue;}
  assert.equal(tasks.length,1);
  assert.equal(tasks[0].provider,provider);
  assert.equal(tasks[0].speech,provider==="raixis"?"raixis-live":"local");
  assert.equal(tasks[0].model,provider==="raixis"?undefined:customModel);
  assert.equal(tasks[0].baseUrl,provider==="raixis"?undefined:customBaseUrl);
  assert.match(ids.destination.textContent,expectedDestinations[provider]);
}
// Changing custom model or baseUrl while editor is open invalidates submission.
{
  let stored={...p,provider:"openai-compatible",providerModels:{"openai-compatible":"m1"},providerBaseUrls:{"openai-compatible":"http://127.0.0.1:8000/v1"}};
  const events={}, ids={}, tasks=[];
  const getElementById=id=>id==="settings"?null:(ids[id]??={
    value:"",firstElementChild:{},lastElementChild:{},focus(){},closest(){return {dataset:{}};},
    dataset:{},setAttribute(){},classList:{add(){},remove(){}}
  });
  vm.runInNewContext(src,{
    crypto:require("node:crypto"),requestAnimationFrame(){},setTimeout(){},clearTimeout(){},
    window:{__TAURI__:{
      core:{invoke(name,payload){
        if(name==="official_build")return {then(fn){fn(false);}};
        if(name==="journal_ui")return Promise.resolve(true);
        if(name==="island_focus")return Promise.resolve();
        if(name==="request"){tasks.push(payload.req);return new Promise(()=>{});}
      }},
      event:{listen(name,fn){events[name]=fn;}}
    }},
    document:{getElementById},addEventListener(name,fn){events[name]=fn;},
    localStorage:{getItem:key=>key==="prefs-oss"?JSON.stringify(stored):null,setItem(){}}
  });
  ids.keyboard.onclick();
  ids.prompt.value="变更后不应发送";
  stored={...stored,providerBaseUrls:{"openai-compatible":"https://other.example.test/v1"}};
  ids.prompt.onkeydown(enter);
  assert.equal(tasks.length,0,"changing baseUrl while editing must cancel send");
  assert.equal(ids.caption.firstElementChild.textContent,"设置已变化");
}
for(const path of ["keyboard","shortcut"]){
  const {events,ids,tasks,focusCalls}=island(p);
  assert.equal(ids.caption.onclick,undefined,"clicking status caption must not open text editor (Mac parity)");
  assert.equal(tasks.length,0);
  assert.deepEqual(focusCalls,[false]);
  if(path==="shortcut")events.input({});else ids[path].onclick();
  events.input({});
  assert.equal(tasks.length,0,"opening the editor must not launch a task or a permission dialog");
  assert.equal(ids.prompt.hidden,false);
  assert.equal(focusCalls.at(-1),true,"opening the editor must allow island focus");
  assert.match(ids.destination.textContent,/锐识网关.*显示器 1/);
  ids.prompt.onkeydown(enter);
  assert.equal(tasks.length,0);
  assert.equal(focusCalls.at(-1),true,"blank Enter keeps editor open");
  ids.prompt.value="查看样例";
  ids.prompt.onkeydown({...enter,isComposing:true});
  ids.prompt.onkeydown({...enter,repeat:true});
  ids.prompt.onkeydown({...enter,isTrusted:false});
  assert.equal(tasks.length,0);
  ids.prompt.onkeydown(enter);
  ids.prompt.onkeydown(enter);
  assert.equal(tasks.length,1);
  assert.equal(focusCalls.at(-1),false,"submitting a task restores non-activating island state");
  assert.equal(tasks[0].compose,undefined);
  assert.equal(tasks[0].text,"查看样例");
  assert.equal(tasks[0].target,p.target);
  assert.equal(tasks[0].provider,p.provider);
  assert.equal(tasks[0].confirmRisky,true);
  assert.equal(tasks[0].confirmTimeout,3);
}
for(const [config,expected] of [
  [p,true],[{...p,confirmRisky:true},true],[{...p,confirmRisky:false},true],
  [{...p,confirmRisky:"false"},true],[{...p,confirmRisky:false,confirmReviewed:true},false]
]){
  const sample=island(config);
  sample.ids.keyboard.onclick();
  sample.ids.prompt.value="Sample";
  sample.ids.prompt.onkeydown(enter);
  assert.equal(sample.tasks[0].confirmRisky,expected);
}
for(const seconds of [1,3,5,10]){
  const sample=island({...p,confirmTimeout:seconds});
  sample.ids.keyboard.onclick();
  sample.ids.prompt.value="Sample";
  sample.ids.prompt.onkeydown(enter);
  assert.equal(sample.tasks[0].confirmTimeout,seconds);
}
console.log("PASS safe defaults, reviewed preference and task timeouts");
for(const patch of [{mode:"background"},{target:""}]){
  const {ids,tasks}=island({...p,...patch});
  ids.keyboard.onclick();
  assert.equal(tasks.length,0);
  assert.equal(ids.prompt.hidden,false);
}
const {ids,tasks,panels}=island(p);
ids.prompt.value="retained";
ids.keyboard.onclick();
ids.prompt.onkeydown({key:"Enter",isComposing:true});
assert.equal(tasks.length,0);
ids.keyboard.onclick({isTrusted:true});
assert.equal(tasks[0].compose,undefined);
assert.equal(tasks[0].text,"retained");
ids.more.onclick();
assert.equal(panels.at(-1),"settings");
for(const mode of ["drive","background"]){
  const run=island({...p,mode});
  run.ids.keyboard.onclick();
  run.ids.prompt.value="test";
  run.ids.prompt.onkeydown({key:"Escape"});
  run.ids.prompt.onkeydown(enter);
  assert.equal(run.tasks.length,0);
  run.ids.keyboard.onclick();
  run.ids.prompt.onkeydown(enter);
  assert.equal(run.tasks.length,1);
  assert.equal(run.tasks[0].mode,mode);
}
// Legacy persisted modes normalize to drive (foreground default).
for(const legacy of ["dry-run","guide"]){
  const run=island({...p,mode:legacy});
  run.ids.keyboard.onclick();
  run.ids.prompt.value="legacy";
  run.ids.prompt.onkeydown(enter);
  assert.equal(run.tasks[0].mode,"drive");
}
console.log("PASS keyboard, caption, shortcut, duplicate prevention, provider and target, other modes, retained draft and IME");
(async()=>{
  for(const mode of ["drive","background"]){
    const note="已停止：权限较高，切回普通窗口后重新提交";
    const {ids,tasks}=island({...p,mode},()=>Promise.reject(note),true);
    ids.keyboard.onclick();
    ids.prompt.value="synthetic";
    ids.prompt.onkeydown(enter);
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(ids.caption.firstElementChild.textContent,"已停止");
    assert.equal(ids.caption.lastElementChild.textContent,note.slice(4));
    assert.equal(tasks.length,1);
  }
  // Resolve microphone acquisition explicitly. A cancelled request may still
  // return a live track after the next recording has started.
  const pending=[], started=[];
  const media={
    navigator:{mediaDevices:{getUserMedia:()=>new Promise((resolve,reject)=>pending.push({resolve,reject}))}},
    MediaRecorder:class{
      start(){this.state="recording";started.push(this);}
      stop(){this.state="inactive";this.stopped=Promise.resolve().then(()=>this.onstop());}
    },
    Blob,btoa,OfflineAudioContext:class{async decodeAudioData(){return {getChannelData:()=>Float32Array.of(.5)};}}
  };
  function microphone(){
    const track={readyState:"live",enabled:true,addEventListener(){},removeEventListener(){},
      stop(){this.readyState="ended";}};
    return {track,getTracks:()=>[track],getAudioTracks:()=>[track]};
  }
  const sample=island({...p,speech:"local"},async()=>{
    return sample.tasks.at(-1)?.op==="voice"?{text:"样例"}:{text:"任务完成"};
  },false,media);
  const click=()=>sample.ids.mic.onclick({isTrusted:true});
  const first=click();
  await click();
  const late=microphone();
  pending.shift().resolve(late);
  await first;
  assert.equal(late.track.readyState,"ended");
  assert.equal(started.length,0);
  const hidden=click(), orphan=microphone();
  sample.events.pagehide();
  pending.shift().resolve(orphan);
  await hidden;
  assert.equal(orphan.track.readyState,"ended");
  assert.equal(started.length,0);
  const second=click();
  sample.events.cancel();
  sample.events.input();
  assert.equal(sample.ids.prompt.hidden,false,"Stop releases the editor before permission resolves");
  const third=click(), active=microphone();
  pending.pop().resolve(active);
  await third;
  pending.shift().reject(new Error("old request"));
  await second;
  assert.equal(sample.ids.voiceSignal.dataset.phase,"listening");
  assert.equal(sample.ids.caption.firstElementChild.textContent,"正在听");
  sample.events.cancel();
  assert.equal(active.track.readyState,"ended");
  assert.equal(sample.tasks.length,0);
  const last=click();
  pending.shift().resolve(microphone());
  await last;
  await started[0].stopped;
  assert.equal(sample.ids.voiceSignal.dataset.phase,"listening");
  await click();
  await started[1].stopped;
  assert.deepEqual(sample.tasks.map(t=>t.op),["voice","task"]);
  assert.equal(sample.tasks[0].speech,"local");
  assert.equal(sample.tasks[0].asrModel,"sensevoice:small");
  assert.equal(sample.tasks[1].text,"样例");
  assert.equal(sample.ids.prompt.hidden,true,"voice dictation executes directly without pausing in the text editor");
  console.log("PASS pending microphone cancellation, stale permission result and direct voice execution");

  // Both the shortcut and the island keep local preferences on single-shot ASR.
  for(const [provider,speech] of [["ollama","local"],["raixis","local"],["raixis","local-live"],["raixis","whisper-local"]]){
    const startedRec=[];
    const toggleMedia={
      navigator:{mediaDevices:{getUserMedia:async()=>microphone()}},
      MediaRecorder:class{
        start(){this.state="recording";startedRec.push(this);}
        stop(){this.state="inactive";this.stopped=Promise.resolve().then(()=>this.onstop());}
      },
      Blob,btoa,OfflineAudioContext:class{async decodeAudioData(){return {getChannelData:()=>Float32Array.of(.5)};}}
    };
    const oss=island({...p,provider,ollamaModel:"qwen3-vl:4b-instruct",speech},async()=>{
      return oss.tasks.at(-1)?.op==="voice"?{text:"单次快捷键指令"}:{text:"完成"};
    },false,toggleMedia);
    await oss.events["voice-toggle"]();
    assert.equal(startedRec.length,1,"first voice-toggle must start single-shot MediaRecorder");
    assert.equal(oss.tasks.length,0,"local transcription must not invoke Live");
    await oss.events["voice-toggle"]();
    await startedRec[0].stopped;
    assert.deepEqual(oss.tasks.map(t=>t.op),["voice","task"]);
    assert.equal(oss.tasks[0].speech,speech==="local-live"?"local":speech);
    assert.equal(oss.tasks[1].text,"单次快捷键指令");
  }
  console.log("PASS local voice-toggle stays single-shot, including legacy local-live");
  // P2-1: Task-only stop ({stopped: true}) must retain the user's typed draft in #prompt.
  {
    const {ids,tasks}=island({...p,scope:"screen",label:"显示器 1"},()=>Promise.resolve({stopped:true}));
    ids.keyboard.onclick();
    ids.prompt.value="保留未完成的草稿指令";
    ids.prompt.onkeydown(enter);
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(tasks.length,1);
    assert.equal(ids.prompt.value,"保留未完成的草稿指令","stopped task must preserve typed draft");
  }
  for(const [title,reply] of [
    ["回复",()=>Promise.resolve({text:"任务结束"})],
    ["需要你处理",()=>Promise.reject("已尝试提交，未核实新增消息。")]
  ]){
    const {ids,tasks}=island({...p,scope:"screen",label:"显示器 1"},reply);
    ids.keyboard.onclick();
    ids.prompt.value="按要求完成样例";
    ids.prompt.onkeydown(enter);
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(ids.caption.firstElementChild.textContent,title);
    assert.equal(ids.prompt.value,"");
    ids.keyboard.onclick();
    ids.prompt.onkeydown(enter);
    assert.equal(tasks.length,1);
  }
  console.log("PASS screen send receipt and uncertainty, both clear submitted task, no replay");

  // Disambiguation options: non-live click, untrusted click guard, duplicate guard, and live voice-first clear.
  {
    const makeEl=()=>{
      const classes=new Set();
      const children=[];
      const el={
        value:"",hidden:false,textContent:"",title:"",type:"",children,
        firstElementChild:{textContent:"",append(){}},lastElementChild:{textContent:""},
        focus(){},blur(){},dataset:{},setAttribute(){},
        classList:{
          add(c){classes.add(c);},remove(c){classes.delete(c);},
          toggle(c,force){const on=force===undefined?!classes.has(c):Boolean(force);if(on)classes.add(c);else classes.delete(c);return on;},
          contains(c){return classes.has(c);}
        },
        replaceChildren(...nodes){children.length=0;children.push(...nodes);},
        append(...nodes){children.push(...nodes);}
      };
      return el;
    };
    const events={}, ids={}, tasks=[], liveTexts=[], liveAudio=[], panelCalls=[], publishedCards=[];
    const pill=makeEl();
    const getElementById=id=>id==="settings"?null:(ids[id]??=(()=>{const e=makeEl();e.closest=()=>pill;return e;})());
    let nextReply=()=>Promise.resolve({text:"要操作哪个页面？",needs_input:true,options:["微信","<img src=x onerror=1>"]});
    const openedMics=[], pcmFrames=[];
    let capture;
    let liveUiLanguage="zh-Hans";
    const i18nSrcForLive=readFileSync(require.resolve("../ui/i18n.js"),"utf8");
    const liveVmCtx={
      crypto:require("node:crypto"),requestAnimationFrame(){},setTimeout(){},clearTimeout(){},
      window:{__TAURI__:{
        core:{invoke(name,payload){
          if(name==="official_build")return {then(fn){fn(true);}};
          if(name==="answer_available")return true;
          if(name==="answer_publish"){publishedCards.push(payload.card);return Promise.resolve();}
          if(name==="journal_ui")return Promise.resolve(true);
          if(name==="island_focus")return Promise.resolve();
          if(name==="live_text"){liveTexts.push(payload);return Promise.resolve();}
          if(name==="live_pcm"){pcmFrames.push(Buffer.from(payload.pcm,"base64"));return Promise.resolve();}
          if(name==="live_audio"){liveAudio.push(payload);return Promise.resolve();}
          if(name==="panel"){panelCalls.push(payload);return Promise.resolve();}
          if(name==="request"){tasks.push(payload.req);return nextReply(payload.req);}
        }},
        event:{listen(name,fn){events[name]=fn;return Promise.resolve(()=>{});}}
      }},
      document:{getElementById,createElement:()=>makeEl()},
      addEventListener(name,fn){events[name]=fn;},
      localStorage:{
        getItem:key=>key==="prefs"?JSON.stringify({...p,speech:"raixis-live",uiLanguage:liveUiLanguage}):null,
        setItem(){},removeItem(){}
      },
      AudioContext:class{
        constructor(){this.state="running";this.destination={};}
        async resume(){}
        close(){this.state="closed";}
        createScriptProcessor(){capture={connect(){},disconnect(){}};return capture;}
        createMediaStreamSource(){return {connect(){return {connect(){}};}};}
        createBiquadFilter(){return {frequency:{},Q:{},connect(){}};}
      },
      navigator:{mediaDevices:{getUserMedia:async()=>{const m=microphone();openedMics.push(m);return m;}}},
      btoa
    };
    liveVmCtx.globalThis=liveVmCtx;
    vm.runInNewContext(i18nSrcForLive,liveVmCtx);
    vm.runInNewContext(src,liveVmCtx);

    // Non-live question with options routes to CornerAnswer (answer_publish) and runs once on answer_action choose.
    ids.keyboard.onclick();
    ids.prompt.value="帮我发消息";
    ids.prompt.onkeydown(enter);
    await new Promise(resolve=>setImmediate(resolve));
    const qCard=publishedCards.at(-1);
    assert.equal(qCard?.kind,"reply");
    assert.equal(JSON.stringify(qCard?.options),JSON.stringify(["微信","<img src=x onerror=1>"]));
    nextReply=()=>Promise.resolve({text:"已在微信完成"});
    await events.answer_action({payload:{id:"wrong-id",action:"choose",data:0}});
    assert.equal(tasks.length,1,"mismatched card id must be ignored");
    await events.answer_action({payload:{id:qCard.id,action:"choose",data:0}});
    await events.answer_action({payload:{id:qCard.id,action:"choose",data:0}});
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(tasks.length,2,"duplicate choice must submit only once");
    assert.equal(tasks[1].text,"微信");

    // Continuous live voice: question publishes choices to CornerAnswer, choose calls live_text, user_turn / final user speech clears choices.
    nextReply=()=>new Promise(()=>{});
    ids.mic.onclick({isTrusted:true});
    await new Promise(resolve=>setImmediate(resolve));
    const liveStream=tasks.at(-1).stream;
    events.live({payload:{stream:liveStream,kind:"state",on:true}});
    // Fifteen 1,024-sample callbacks contain exactly 32 packets of 480 samples.
    const feed=async samples=>{
      capture.onaudioprocess({inputBuffer:{getChannelData:()=>samples}});
      await new Promise(resolve=>setImmediate(resolve));
    };
    const expected=Buffer.alloc(15*1024*2);
    for(let block=0;block<15;block++){
      const samples=Float32Array.from({length:1024},(_,i)=>(block*1024+i-8192)/32768);
      samples.forEach((v,i)=>expected.writeInt16LE(v*32768,(block*1024+i)*2));
      await feed(samples);
    }
    assert.equal(pcmFrames.length,32,"20 ms packets must carry every sample");
    assert.ok(pcmFrames.every(frame=>frame.length===960));
    assert.deepEqual(Buffer.concat(pcmFrames),expected);
    await feed(new Float32Array(1024).fill(.25)); // leaves 64 samples in the current capture
    // Legacy clickable authorization options ["允许本次", "取消"] must be stripped (Mac Dialogue Consent parity).
    events.live({payload:{stream:liveStream,kind:"transcript",role:"agent",final:true,text:"准备删除文件。确定要继续吗？\n可直接说「允许」或点击下方按钮确认。",question:true,options:["允许本次","取消"]}});
    assert.equal(JSON.stringify(publishedCards.at(-1)?.options),"[]","legacy confirmation options must be stripped");
    assert.equal(publishedCards.at(-1)?.text,"准备删除文件。确定要继续吗？");
    // Ordinary disambiguation options remain selectable via answer_action.
    events.live({payload:{stream:liveStream,kind:"transcript",role:"agent",final:true,text:"要删哪个窗口的草稿？",question:true,options:["微信","浏览器"]}});
    events.live({payload:{stream:liveStream,kind:"turn",state:"asked"}});
    const liveQCard=publishedCards.at(-1);
    assert.equal(JSON.stringify(liveQCard?.options),JSON.stringify(["微信","浏览器"]),"turn.asked must preserve visible choices");
    await events.answer_action({payload:{id:liveQCard.id,action:"choose",data:1}});
    assert.equal(JSON.stringify(liveTexts),JSON.stringify([{stream:liveStream,text:"浏览器"}]));
    assert.equal(publishedCards.at(-1),null);

    // Voice-first reply immediately clears choices when user speaks or native user_turn starts.
    events.live({payload:{stream:liveStream,kind:"transcript",role:"agent",final:true,text:"选哪一项？",question:true,options:["第一项","第二项"]}});
    const clearCard1=publishedCards.at(-1);
    assert.equal(JSON.stringify(clearCard1?.options),JSON.stringify(["第一项","第二项"]));
    events.live({payload:{stream:liveStream,kind:"transcript",role:"user",final:true,text:"第一项"}});
    assert.equal(publishedCards.at(-1),null);
    await events.answer_action({payload:{id:clearCard1.id,action:"choose",data:0}});
    assert.equal(liveTexts.length,1,"cleared choice card must not submit after user speech");

    events.live({payload:{stream:liveStream,kind:"transcript",role:"agent",final:true,text:"再选哪一项？",question:true,options:["甲","乙"]}});
    const clearCard2=publishedCards.at(-1);
    assert.equal(JSON.stringify(clearCard2?.options),JSON.stringify(["甲","乙"]));
    events.live({payload:{stream:liveStream,kind:"user_turn"}});
    assert.equal(publishedCards.at(-1),null);
    await events.answer_action({payload:{id:clearCard2.id,action:"choose",data:0}});
    assert.equal(liveTexts.length,1,"cleared choice card must not submit after user_turn");

    // Clicking mic during a connected live call mutes/unmutes hardware audio without calling panel("stop").
    assert.equal(ids.mic.disabled,false,"mic must stay clickable during connected live session to mute");
    assert.equal(ids.keyboard.disabled,false,"keyboard must stay enabled during idle connected live session");
    ids.keyboard.onclick();
    ids.prompt.value="连续语音打字补充";
    await ids.prompt.onkeydown(enter);
    assert.equal(
      JSON.stringify(liveTexts.at(-1)),
      JSON.stringify({stream:liveStream,text:"连续语音打字补充"}),
      "keyboard send during live must invoke live_text"
    );
    // R-PROD-09: live_text supports up to 2000 chars (matching brain MAX_TYPE_CHARS = 2000) and blocks >2000 chars.
    let validityMsg="";
    ids.prompt.setCustomValidity=msg=>{validityMsg=msg;};
    ids.prompt.reportValidity=()=>{};
    const longValid="长".repeat(2000);
    ids.keyboard.onclick();
    ids.prompt.value=longValid;
    await ids.prompt.onkeydown(enter);
    assert.equal(liveTexts.at(-1)?.text,longValid,"2000-char live_text must succeed");
    const countBeforeTooLong=liveTexts.length;
    ids.keyboard.onclick();
    ids.prompt.value="超".repeat(2001);
    await ids.prompt.onkeydown(enter);
    assert.equal(liveTexts.length,countBeforeTooLong,"2001-char live_text must be rejected");
    assert.equal(validityMsg,"连续语音中每条指令最多 2000 字");
    // P2-3: English uiLanguage localizes the 2000-char live_text validity message.
    liveUiLanguage="en";
    validityMsg="";
    ids.keyboard.onclick();
    ids.prompt.value="x".repeat(2001);
    await ids.prompt.onkeydown(enter);
    assert.equal(liveTexts.length,countBeforeTooLong,"2001-char English live_text must be rejected");
    assert.equal(validityMsg,"Each live voice message is limited to 2000 characters");
    liveUiLanguage="zh-Hans";

    // R-PROD-16: CornerAnswer raixis_signin problemState lifecycle (signing_in -> signin_failed -> cancel -> signed_in).
    events.live({payload:{stream:liveStream,kind:"turn_error",terminal:true,code:"auth_expired",problemKind:"raixis_signin",settingsPane:"account-settings",text:"锐识账号未登录或登录已过期，请重新登录锐识账号。"}});
    const signinCard0=publishedCards.at(-1);
    assert.equal(signinCard0?.kind,"problem");
    assert.equal(signinCard0?.problemKind,"raixis_signin");
    assert.equal(signinCard0?.problemState,undefined);
    await events.answer_action({payload:{id:signinCard0.id,action:"login"}});
    assert.equal(panelCalls.at(-1)?.action,"login-account");
    const signinCard1=publishedCards.at(-1);
    assert.equal(signinCard1?.id,signinCard0.id,"login must update raixis_signin card in-place instead of dismissing");
    assert.equal(signinCard1?.problemState,"signing_in");
    assert.equal(signinCard1?.seq,(signinCard0.seq||1)+1);
    events.storage?.({key:"raixis-auth-state",newValue:"signin_failed"});
    const signinCard2=publishedCards.at(-1);
    assert.equal(signinCard2?.id,signinCard0.id);
    assert.equal(signinCard2?.problemState,"signin_failed");
    await events.answer_action({payload:{id:signinCard0.id,action:"refresh-account"}});
    assert.equal(panelCalls.at(-1)?.action,"refresh-account");
    await events.answer_action({payload:{id:signinCard0.id,action:"login"}});
    assert.equal(publishedCards.at(-1)?.problemState,"signing_in");
    await events.answer_action({payload:{id:signinCard0.id,action:"cancel-login"}});
    assert.equal(panelCalls.at(-1)?.action,"cancel-login");
    assert.equal(publishedCards.at(-1)?.problemState,undefined);
    events.storage?.({key:"raixis-auth-state",newValue:"signed_in"});
    assert.equal(publishedCards.at(-1),null,"completing sign-in dismisses active raixis_signin problem card");
    // Decoupled task-stop shortcut stops task state without closing connected live session.
    events["task-stop"]?.({});
    assert.equal(ids.mic.disabled,false,"task-stop must keep live session and mic intact");
    assert.equal(ids.keyboard.disabled,false,"task-stop must re-enable inline keyboard");
    const stopsBeforeMute=panelCalls.filter(x=>x?.action==="stop").length;
    await ids.mic.onclick({isTrusted:true});
    assert.equal(openedMics[0].track.readyState,"ended","hardware mic track stopped on mute");
    assert.equal(JSON.stringify(liveAudio),JSON.stringify([{stream:liveStream,active:false}]));
    assert.equal(panelCalls.filter(x=>x?.action==="stop").length,stopsBeforeMute,"muting must not trigger panel stop");
    assert.equal(ids.voiceSignal.dataset.phase,"idle");
    // A successful IPC send is not a pause acknowledgement. Do not reopen the mic early.
    await ids.mic.onclick({isTrusted:true});
    assert.equal(openedMics.length,1);
    events.live({payload:{stream:liveStream,kind:"audio_paused",paused:true,taskActive:true}});
    // Unmuting re-acquires microphone and sends live_audio active=true.
    await ids.mic.onclick({isTrusted:true});
    assert.equal(openedMics.length,2,"unmuting opens fresh mic track");
    const beforeResume=pcmFrames.length;
    await feed(new Float32Array(1024).fill(.25));
    assert.equal(pcmFrames.length,beforeResume,"no PCM before resume acknowledgement");
    events.live({payload:{stream:liveStream,kind:"state",on:true}});
    await feed(new Float32Array(1024));
    assert.equal(pcmFrames.length,beforeResume+2);
    assert.deepEqual(pcmFrames[beforeResume],Buffer.alloc(960),"no old samples after mute");
    assert.equal(JSON.stringify(liveAudio),JSON.stringify([{stream:liveStream,active:false},{stream:liveStream,active:true}]));
    // Backend audio_paused(paused: true, error) stops hardware mic track and shows error without cancelling live.
    events.live({payload:{stream:liveStream,kind:"audio_paused",paused:true,error:"恢复收音失败，当前任务继续执行。"}});
    assert.equal(openedMics[1].track.readyState,"ended","backend audio_paused(true) must stop hardware mic track");
    assert.equal(ids.voiceSignal.dataset.phase,"idle");
    // Step progress shows clean Mac copy ("正在执行" + step verb), never legacy "执行中 · 麦克风已关".
    events.progress({payload:{event:"step",verb:"click"}});
    assert.equal(ids.caption.firstElementChild.textContent,"正在执行");
    assert.equal(ids.caption.lastElementChild.textContent,"点击");
  }
  // Native WASAPI path: mute calls native_mic_stop without panel("stop"), unmute re-starts native mic & gate.
  {
    const makeEl=()=>{
      const classes=new Set();
      const children=[];
      const el={
        value:"",hidden:false,textContent:"",title:"",type:"",children,
        firstElementChild:{textContent:"",append(){}},lastElementChild:{textContent:""},
        focus(){},blur(){},dataset:{},setAttribute(){},
        classList:{
          add(c){classes.add(c);},remove(c){classes.delete(c);},
          toggle(c,force){const on=force===undefined?!classes.has(c):Boolean(force);if(on)classes.add(c);else classes.delete(c);return on;},
          contains(c){return classes.has(c);}
        },
        replaceChildren(...nodes){children.length=0;children.push(...nodes);},
        append(...nodes){children.push(...nodes);}
      };
      return el;
    };
    const events={}, ids={}, tasks=[], nativeCalls=[], liveAudio=[], timers=new Map();
    const pill=makeEl();
    const getElementById=id=>id==="settings"?null:(ids[id]??=(()=>{const e=makeEl();e.closest=()=>pill;return e;})());
    vm.runInNewContext(src,{
      crypto:require("node:crypto"),requestAnimationFrame(){},
      setTimeout(fn,ms){timers.set(fn,ms);return fn;},clearTimeout(fn){timers.delete(fn);},
      window:{__TAURI__:{
        core:{invoke(name,payload){
          if(name==="official_build")return {then(fn){fn(true);}};
          if(name==="journal_ui")return Promise.resolve(true);
          if(name==="island_focus")return Promise.resolve();
          if(name==="native_mic_start"){nativeCalls.push(["start",payload.stream]);return Promise.resolve({ok:true});}
          if(name==="native_mic_stop"){nativeCalls.push(["stop",payload.stream]);return Promise.resolve();}
          if(name==="live_audio"){liveAudio.push(payload);return Promise.resolve();}
          if(name==="request"){tasks.push(payload.req);return new Promise(()=>{});}
        }},
        event:{listen(name,fn){events[name]=fn;return Promise.resolve(()=>{});}}
      }},
      document:{getElementById,createElement:()=>makeEl()},
      addEventListener(name,fn){events[name]=fn;},
      localStorage:{getItem:key=>key==="prefs"?JSON.stringify({...p,speech:"raixis-live"}):null,setItem(){}},
      AudioContext:class{
        constructor(){this.state="running";this.destination={};}
        async resume(){}
        close(){this.state="closed";}
      },
      navigator:{mediaDevices:{}},
      btoa
    });
    ids.mic.onclick({isTrusted:true});
    await new Promise(resolve=>setImmediate(resolve));
    const stream=tasks.at(-1).stream;
    events.live({payload:{stream,kind:"state",on:true}});
    assert.ok(ids.mic.classList.contains("listening"));
    events["native-mic"]({payload:{stream,kind:"level",rms:0.03}});
    assert.equal(ids.voiceSignal.dataset.phase,"listening","speech must keep the microphone visible");
    await ids.mic.onclick({isTrusted:true});
    assert.equal(ids.voiceSignal.dataset.phase,"idle");
    assert.ok(!ids.mic.classList.contains("listening"));
    assert.ok(nativeCalls.some(([k,v])=>k==="stop"&&v===stream),"mute must stop native WASAPI mic");
    assert.equal(JSON.stringify(liveAudio),JSON.stringify([{stream,active:false}]));
    await ids.mic.onclick({isTrusted:true});
    assert.equal(nativeCalls.filter(([k])=>k==="start").length,1,"wait for native pause state");
    events.live({payload:{stream,kind:"audio_paused",paused:true,taskActive:true}});
    await ids.mic.onclick({isTrusted:true});
    assert.equal(nativeCalls.filter(([k])=>k==="start").length,2,"unmute must restart native WASAPI mic");
    events.live({payload:{stream,kind:"state",on:true}});
    events.live({payload:{stream,kind:"status",label:"Listening"}});
    assert.equal(JSON.stringify(liveAudio),JSON.stringify([{stream,active:false},{stream,active:true}]));
    const idleTimers=[...timers].filter(([,ms])=>ms===5*60*1000);
    assert.equal(idleTimers.length,1,"resume must arm exactly one idle timer");
    idleTimers[0][0]();
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(liveAudio.at(-1).active,false,"idle timeout must mute the resident session");
    assert.equal(liveAudio.at(-1).idle,true,"idle timeout must discard unfinished speech");
    assert.equal(nativeCalls.filter(([k])=>k==="stop").length,2);
    assert.equal(tasks.length,1,"idle pause must preserve the live session");
  }
  console.log("PASS disambiguation options & live audio mute/unmute decoupling");

  // Island sensitive-action confirmation bar: isTrusted guard, single-use reply, dismiss, cancel, and fail-closed timeout.
  {
    const makeEl=()=>{
      const classes=new Set();
      const children=[];
      return {
        value:"",hidden:false,textContent:"",title:"",type:"",children,
        firstElementChild:{textContent:"",append(){}},lastElementChild:{textContent:""},
        focus(){},blur(){},dataset:{},setAttribute(){},
        classList:{
          add(c){classes.add(c);},remove(c){classes.delete(c);},
          toggle(c,force){const on=force===undefined?!classes.has(c):Boolean(force);if(on)classes.add(c);else classes.delete(c);return on;},
          contains(c){return classes.has(c);}
        },
        replaceChildren(...nodes){children.length=0;children.push(...nodes);},
        append(...nodes){children.push(...nodes);}
      };
    };
    const events={}, ids={}, replies=[], intervals=[];
    let now=10000;
    const timing=ms=>({remainingMs:ms,expiresAtMs:now+ms});
    const pill=makeEl();
    const getElementById=id=>id==="settings"?null:(ids[id]??=(()=>{const e=makeEl();e.closest=()=>pill;return e;})());
    vm.runInNewContext(src,{
      crypto:require("node:crypto"),requestAnimationFrame(){},setTimeout(){},clearTimeout(){},
      performance:{now:()=>now},Date:{now:()=>now},
      setInterval(fn){const h={fn,cleared:false};intervals.push(h);return h;},
      clearInterval(h){if(h)h.cleared=true;},
      window:{__TAURI__:{
        core:{invoke(name,payload){
          if(name==="official_build")return {then(fn){fn(true);}};
          if(name==="journal_ui")return Promise.resolve(true);
          if(name==="island_focus")return Promise.resolve();
          if(name==="confirm_reply"){replies.push(payload);return Promise.resolve();}
          if(name==="panel")return Promise.resolve();
        }},
        event:{listen(name,fn){events[name]=fn;return Promise.resolve(()=>{});}}
      }},
      document:{getElementById,createElement:()=>makeEl()},
      addEventListener(name,fn){events[name]=fn;},
      localStorage:{getItem:()=>null,setItem(){}},
      navigator:{mediaDevices:{}},
      btoa
    });

    // 1. Show confirm: Dialogue Consent removes #confirmBar completely (never touches or populates it),
    // shows "等待确认" on the black island, and allows Escape decline (approved: false) only.
    events.confirm_request({payload:{confirmId:"c-1",summary:"点击删除按钮",scope:"仅 Notepad",...timing(3000)}});
    assert.equal(ids.confirmBar,undefined,"Dialogue Consent must not reference #confirmBar at all");
    assert.equal(pill.classList.contains("has-confirm"),false);
    assert.equal(intervals.length,0,"Dialogue Consent must not run a visible countdown timer");
    assert.equal(ids.caption.firstElementChild.textContent,"等待确认");
    // Pressing Escape on the island declines once with approved: false.
    await events.keydown({key:"Escape",repeat:false});
    await events.keydown({key:"Escape",repeat:false});
    assert.equal(JSON.stringify(replies),JSON.stringify([{confirmId:"c-1",approved:false}]));

    // 2. Already-expired request fails closed immediately with approved=false.
    const delayed=timing(1000);
    now+=1100;
    events.confirm_request({payload:{confirmId:"delayed",summary:"发送",...delayed}});
    assert.equal(ids.confirmBar,undefined);
    assert.equal(JSON.stringify(replies.at(-1)),JSON.stringify({confirmId:"delayed",approved:false}));

    // 3. Backend dismiss, mismatched dismiss id, local-card Esc decline, and Stop/cancel.
    events.confirm_request({payload:{confirmId:"c-3",summary:"高风险命令",...timing(10000)}});
    events.confirm_dismiss({payload:{confirmId:"other"}});
    assert.equal(ids.caption.firstElementChild.textContent,"等待确认","mismatched dismiss id must not clear active prompt");
    events.confirm_dismiss({payload:{confirmId:"c-3",expired:true,approved:false}});
    const countAfterDismiss=replies.length;
    await events.keydown({key:"Escape",repeat:false});
    assert.equal(replies.length,countAfterDismiss,"dismissed confirmation must not respond to subsequent Escape");
    assert.equal(ids.confirmBar,undefined);

    events.confirm_request({payload:{confirmId:"local-c5",summary:"高风险按键",...timing(30000)}});
    assert.equal(ids.confirmBar,undefined);
    await events.answer_escape({});
    assert.equal(JSON.stringify(replies.at(-1)),JSON.stringify({confirmId:"local-c5",approved:false}));

    events.confirm_request({payload:{confirmId:"c-4",summary:"另一高风险命令",...timing(10000)}});
    events.cancel();
    assert.equal(ids.confirmBar,undefined);
    const countAfterStop=replies.length;
    events.confirm_request({payload:{confirmId:"local-stale",summary:"已停止的任务",...timing(30000)}});
    assert.equal(ids.confirmBar,undefined);
    assert.equal(replies.length,countAfterStop);
  }
  console.log("PASS island dialogue consent, no click buttons, Esc decline, fail-closed expiry, dismiss and cancel");

  // R-PROD-11: Non-unified voiceShortcut ready caption uses tap-to-toggle copy ("开始说话" / "Press "), never "按住说话" / "Hold ".
  {
    const i18nSrc=readFileSync(require.resolve("../ui/i18n.js"),"utf8");
    const islandSrc=readFileSync(require.resolve("../ui/island.js"),"utf8");
    const makeDomEl=(tag="div")=>{
      const classes=new Set(), attrs=new Map(), props=new Map(), children=[];
      let text="";
      const el={
        tagName:tag.toUpperCase(),nodeType:1,hidden:false,disabled:false,value:"",title:"",innerHTML:"",
        dataset:{},
        style:{setProperty(k,v){props.set(k,v);},removeProperty(k){props.delete(k);},getPropertyValue(k){return props.get(k)||"";}},
        classList:{
          add(c){classes.add(c);},remove(c){classes.delete(c);},
          toggle(c,force){const on=force===undefined?!classes.has(c):Boolean(force);if(on)classes.add(c);else classes.delete(c);return on;},
          contains(c){return classes.has(c);}
        },
        setAttribute(k,v){attrs.set(k,String(v));},getAttribute(k){return attrs.get(k)||null;},hasAttribute(k){return attrs.has(k);},
        addEventListener(){},removeEventListener(){},matches:()=>false,contains:()=>false,
        getBoundingClientRect:()=>({width:56,height:24,left:0,top:0,right:56,bottom:24}),
        replaceChildren(...nodes){children.length=0;text="";el.append(...nodes);},
        append(...nodes){
          for(const n of nodes){
            if(typeof n==="string"){children.push({nodeType:3,nodeValue:n,textContent:n});}
            else{children.push(n);}
          }
        },
        get childNodes(){return children;},
        get children(){return children.filter(c=>c.nodeType===1);},
        get firstElementChild(){return children.find(c=>c.nodeType===1)||null;},
        get lastElementChild(){for(let i=children.length-1;i>=0;i--)if(children[i].nodeType===1)return children[i];return null;},
        get textContent(){return children.length?children.map(c=>c.nodeType===3?c.nodeValue:c.textContent).join(""):text;},
        set textContent(v){children.length=0;text=String(v??"");},
        querySelector(sel){if(sel==="strong")return el._strong||null;if(sel==="span")return el._span||null;return null;},
        querySelectorAll(){return [];}
      };
      return el;
    };
    const pill=makeDomEl("div"), voiceSig=makeDomEl("span"), canvas=makeDomEl("canvas");
    canvas.getContext=()=>new Proxy({},{get:()=>()=>{}});
    voiceSig.append(canvas);voiceSig.parentElement=pill;
    const caption=makeDomEl("div"), strong=makeDomEl("strong"), small=makeDomEl("small");
    caption._strong=strong;caption.append(strong,small);
    const starters=makeDomEl("div");starters.hidden=true;
    const byId={
      voiceSignal:voiceSig,islandStage:pill,islandMenu:makeDomEl("div"),wave:makeDomEl("span"),
      mic:makeDomEl("button"),keyboard:makeDomEl("button"),more:makeDomEl("button"),
      prompt:makeDomEl("input"),sendCommand:makeDomEl("button"),stop:makeDomEl("button"),
      starters,caption,foldIsland:makeDomEl("button")
    };
    byId.islandMenu.hidden=true;
    let curLang="zh-Hans";
    const trayCalls=[];
    const ctx={
      globalThis:null,window:null,
      Path2D:class{},
      $:id=>byId[id]||(byId[id]=makeDomEl()),
      svg:p=>`<svg>${p}</svg>`,
      prefKey:()=>"prefs-oss",
      continuous:p=>p.provider==="raixis"&&p.speech==="raixis-live",
      SHORTCUT_KEY_NAMES:{Z:"Z",X:"X",K:"K"},
      invoke:(name,payload)=>{if(name==="sync_tray_state")trayCalls.push(payload.state);return Promise.resolve();},
      panel:()=>Promise.resolve(),
      listen:()=>Promise.resolve(()=>{}),
      matchMedia:()=>({matches:true}),
      localStorage:{getItem:()=>null,setItem(){}},
      addEventListener(){},
      requestAnimationFrame(){},cancelAnimationFrame(){},
      setTimeout(){return 1;},clearTimeout(){},
      performance:{now:()=>0},
      document:{createElement:t=>makeDomEl(t),addEventListener(){},documentElement:{lang:"zh-CN"},body:null}
    };
    ctx.globalThis=ctx;ctx.window=ctx;
    vm.runInNewContext(i18nSrc,ctx);
    vm.runInNewContext(islandSrc,ctx);
    assert.equal(ctx.StarDiveI18n.translateText("开始说话","en"),"Press to talk");
    let snapState={
      p:{provider:"ollama",speech:"local",mode:"drive",voiceShortcut:"LeftShift+Z",taskShortcut:"LeftShift+X",uiLanguage:curLang},
      live:null,editing:null,busy:false,cancelling:false,recording:null,approval:"",card:null,
      pausedByIdleSilence:false,listeningPaused:false,liveConfirmationNote:false
    };
    const view=ctx.createIslandView({
      snapshot:()=>({...snapState,p:{...snapState.p,uiLanguage:curLang}}),
      edit(){},send(){},submit(){},pause(){},stopTask(){},changeMode(){},close(){}
    });
    view.render();
    assert.equal(strong.textContent,"左Shift+Z 开始说话");
    assert.equal(caption.title,"左Shift+Z 开始说话");
    assert.doesNotMatch(strong.textContent,/按住说话|⇧/);
    curLang="en";
    view.render();
    assert.equal(strong.textContent,"Press Left Shift+Z");
    assert.equal(caption.title,"Press Left Shift+Z");
    assert.doesNotMatch(strong.textContent,/Hold|⇧/i);

    // Windows island unified captions, hover tooltips (#caption/#mic/#stop), and tray tooltips use 左Shift+Z / Left Shift+Z (never ⇧).
    curLang="zh-Hans";
    snapState={
      p:{provider:"raixis",speech:"raixis-live",mode:"drive",voiceShortcut:"LeftShift+Z",taskShortcut:"LeftShift+X",uiLanguage:"zh-Hans"},
      live:null,editing:null,busy:false,cancelling:false,recording:null,approval:"",card:null,
      pausedByIdleSilence:false,listeningPaused:true,liveConfirmationNote:false
    };
    view.render();
    assert.equal(small.textContent,"已静音省 Token · 左Shift+Z 或点麦恢复");
    assert.equal(caption.title,"暂停聆听　已静音省 Token · 左Shift+Z 或点麦恢复");
    assert.equal(byId.mic.title,"恢复收音，开启麦克风（也可按 左Shift+Z 恢复）");
    assert.equal(byId.stop.title,"仅停止当前任务（左Shift+X），不影响静音状态（连按两次 Esc 可结束本轮）");
    assert.doesNotMatch(caption.title+byId.mic.title+byId.stop.title,/⇧/);

    snapState.pausedByIdleSilence=true;
    view.render();
    assert.equal(small.textContent,"静默超时已静音 · 左Shift+Z 或点麦恢复");
    assert.equal(caption.title,"暂停聆听　静默超时已静音 · 左Shift+Z 或点麦恢复");

    snapState.pausedByIdleSilence=false;
    snapState.live={connected:true,muted:false,working:true,planning:false};
    view.render();
    assert.equal(byId.mic.title,"暂停收音（左Shift+Z），不影响正在执行的任务（点右侧停止按钮（左Shift+X）可终止任务）");
    assert.equal(trayCalls.at(-1).tooltip,"StarDive · 正在聆听（左Shift+Z 静音）");

    snapState.live={connected:true,muted:true,working:true,planning:false};
    view.render();
    assert.equal(byId.mic.title,"恢复收音（也可按 左Shift+Z），不影响正在执行的任务");
    assert.equal(trayCalls.at(-1).tooltip,"StarDive · 正在执行（左Shift+X 停止）");

    curLang="en";
    snapState.live=null;
    view.render();
    assert.equal(small.textContent,"Muted · Left Shift+Z or click mic");
    assert.equal(caption.title,"Listening paused　Muted · Left Shift+Z or click mic");
    assert.equal(byId.mic.title,"Unmute microphone (or press Left Shift+Z)");
    assert.equal(byId.stop.title,"Stop current task only (Left Shift+X) without changing mic mute (press Esc twice to end turn)");
    assert.doesNotMatch(caption.title+byId.mic.title+byId.stop.title,/⇧/);

    curLang="zh-Hans";
    snapState.p={...snapState.p,voiceShortcut:"Ctrl+LeftShift+K"};
    view.render();
    assert.equal(small.textContent,"已静音省 Token · Ctrl + 左Shift + K 或点麦恢复");
  }
  console.log("PASS tap-to-toggle voiceShortcut ready copy and 2000-char live_text + problemState");

  // P1-1: settings() clears stale persisted "signing_in" on startup and lets "login" preempt an in-flight "whoami".
  {
    const store=new Map([
      ["prefs",JSON.stringify({...p,speech:"raixis-live"})],
      ["prefs-setup-seen","1"],
      ["raixis-auth-state","signing_in"]
    ]);
    const events={}, ids={}, reqOps=[], pendingWhoami=[], pendingLogin=[], pendingLogout=[];
    const makeSettingsEl=(id="")=>{
      const classes=new Set(), children=[], options=[];
      const el={
        id,tagName:"DIV",nodeType:1,hidden:false,disabled:false,checked:false,open:false,
        value:"",textContent:"",title:"",placeholder:"",innerHTML:"",type:"button",
        dataset:{},style:{setProperty(){},removeProperty(){}},
        options,selectedOptions:[{text:""}],
        content:{cloneNode:()=>makeSettingsEl()},
        classList:{
          add(c){classes.add(c);},remove(c){classes.delete(c);},
          toggle(c,force){const on=force===undefined?!classes.has(c):Boolean(force);if(on)classes.add(c);else classes.delete(c);return on;},
          contains(c){return classes.has(c);}
        },
        add(opt){options.push(opt);},
        append(...nodes){children.push(...nodes);},
        replaceChildren(...nodes){children.length=0;children.push(...nodes);},
        replaceWith(){},remove(){},cloneNode:()=>makeSettingsEl(),
        showModal(){el.open=true;},close(){el.open=false;},
        focus(){},blur(){},click(){el.onclick?.({isTrusted:true,preventDefault(){}});},
        scrollIntoView(){},insertAdjacentHTML(){},
        setAttribute(){},getAttribute(){return null;},hasAttribute(){return false;},removeAttribute(){},
        setCustomValidity(){},reportValidity(){},
        addEventListener(){},removeEventListener(){},
        closest:()=>makeSettingsEl(),
        querySelector:()=>makeSettingsEl(),
        querySelectorAll:()=>[],
        get children(){return children;},
        get childNodes(){return children;},
        get firstElementChild(){return children[0]||makeSettingsEl();},
        get lastElementChild(){return children.at(-1)||makeSettingsEl();}
      };
      return el;
    };
    const getElementById=id=>(ids[id]??=makeSettingsEl(id));
    const navBtns=["通用","账号与语音","隐私与安全","关于"].map(t=>{const b=makeSettingsEl("nav");b.textContent=t;return b;});
    const settingsCtx={
      crypto:require("node:crypto"),
      Option:class{constructor(text,value){this.text=text;this.value=value;}},
      EventTarget,
      SpeechSynthesisUtterance:class{constructor(t){this.text=t;}},
      speechSynthesis:Object.assign(new EventTarget(),{getVoices:()=>[],speak(){},cancel(){}}),
      requestAnimationFrame(){},setTimeout(){return 1;},clearTimeout(){},setInterval(){return 1;},clearInterval(){},
      navigator:{
        language:"zh-CN",
        mediaDevices:{enumerateDevices:async()=>[],getUserMedia:async()=>{throw new Error("offline");}},
        clipboard:{writeText:async()=>{}}
      },
      localStorage:{
        getItem:k=>store.has(k)?store.get(k):null,
        setItem:(k,v)=>store.set(k,String(v)),
        removeItem:k=>store.delete(k)
      },
      addEventListener(name,fn){events[name]=fn;},
      document:{
        hidden:false,
        documentElement:{lang:"zh-CN",dataset:{}},
        body:makeSettingsEl("body"),
        getElementById,
        createElement:tag=>makeSettingsEl(tag),
        querySelector:()=>makeSettingsEl(),
        querySelectorAll:sel=>sel==="nav button"?navBtns:[],
        addEventListener(){}
      },
      window:null,globalThis:null
    };
    settingsCtx.window={
      addEventListener(name,fn){events["win:"+name]=fn;},
      __TAURI__:{
        core:{invoke(name,payload={}){
          if(name==="official_build")return {then(fn){fn(true);}};
          if(name==="panel"||name==="set_overlay_visible"||name==="set_voice_shortcut"||name==="set_task_shortcut"||name==="set_voice_shortcut_suspended"||name==="launch_at_login"||name==="native_mic_devices")
            return Promise.resolve(true);
          if(name==="island_activity")return Promise.resolve(false);
          if(name==="request"){
            const op=payload.req?.op;
            reqOps.push(op);
            if(op==="whoami")return new Promise((resolve,reject)=>pendingWhoami.push({resolve,reject}));
            if(op==="login")return new Promise((resolve,reject)=>pendingLogin.push({resolve,reject}));
            if(op==="logout")return new Promise((resolve,reject)=>pendingLogout.push({resolve,reject}));
            if(op==="screens")return Promise.resolve([{key:"one",label:"显示器 1",pointer:true}]);
            if(op==="apps")return Promise.resolve([]);
            if(op==="version_info")return Promise.resolve({version:"0.0.30",bundled_version:"0.0.30"});
            if(op==="voice_profile")return Promise.resolve({enrolled:false,enabled:false,broken:false,migrated:false,modelReady:false});
            if(op==="mic_profile")return Promise.resolve({sensitivity_mode:"auto",calibrated:false});
            if(op==="memory")return Promise.resolve({enabled:true,preferences:[],tasks:[]});
            return Promise.resolve({});
          }
          return Promise.resolve(null);
        }},
        event:{listen(name,fn){events[name]=fn;return Promise.resolve(()=>{});}}
      }
    };
    settingsCtx.globalThis=settingsCtx;
    vm.runInNewContext(src,settingsCtx);
    await new Promise(resolve=>setImmediate(resolve));

    // 1. Stale persisted "signing_in" must be cleared at settings() startup before whoami finishes.
    assert.equal(store.get("raixis-auth-state"),undefined,"startup must clear stale signing_in state");
    assert.equal(pendingWhoami.length,1,"startup launches initial whoami");

    // 2. CornerAnswer "login-account" arriving while initial whoami is still in-flight must preempt whoami immediately.
    events["login-account"]();
    assert.equal(pendingLogin.length,1,"login must preempt in-flight whoami immediately");
    assert.equal(store.get("raixis-auth-state"),"signing_in");
    assert.equal(ids.cancelLogin.hidden,false,"cancelLogin button must stay visible during preempting login");

    // Stale whoami finishing while login is in flight must be ignored completely.
    pendingWhoami[0].resolve({signed:false,expired:true});
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(store.get("raixis-auth-state"),"signing_in","stale whoami must not clobber active login state");
    assert.equal(ids.cancelLogin.hidden,false,"stale whoami finally must not hide cancelLogin");
    assert.equal(ids.accountNote.textContent,"请在浏览器中完成登录授权…");

    // Completing login transitions state cleanly to "signed_in".
    pendingLogin[0].resolve({signed:true,name:"测试用户",credits:88,debt:0,realtime:true,qwenRealtime:true});
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(store.get("raixis-auth-state"),"signed_in");
    assert.equal(ids.cancelLogin.hidden,true);
    assert.equal(ids.profile.textContent,"测试用户 · 88 积分");

    // 3. If login cannot start because logout is in flight, pre-set "signing_in" is cleared so CornerAnswer never wedges.
    ids.logout.onclick();
    assert.equal(pendingLogout.length,1);
    store.set("raixis-auth-state","signing_in");
    events["login-account"]();
    assert.equal(pendingLogin.length,1,"login must not start during active logout");
    assert.equal(store.get("raixis-auth-state"),undefined,"blocked login must clear signing_in state");
    pendingLogout[0].resolve({signed:false});
    await new Promise(resolve=>setImmediate(resolve));
  }
  console.log("PASS settings startup stale signing_in cleanup and login preempting whoami");

  // External MCP control toggle defaults off (omitted), rejects non-bool, and passes true when explicitly enabled.
  {
    const def=island(p);
    def.ids.keyboard.onclick();
    def.ids.prompt.value="检查默认 MCP 关闭";
    def.ids.prompt.onkeydown(enter);
    assert.equal(def.tasks.length,1);
    assert.equal(def.tasks[0].externalControl,undefined);

    const nonBool=island({...p,externalControl:"true"});
    nonBool.ids.keyboard.onclick();
    nonBool.ids.prompt.value="检查非布尔值";
    nonBool.ids.prompt.onkeydown(enter);
    assert.equal(nonBool.tasks.length,1);
    assert.equal(nonBool.tasks[0].externalControl,undefined);

    const enabled=island({...p,externalControl:true});
    enabled.ids.keyboard.onclick();
    enabled.ids.prompt.value="检查显式开启 MCP";
    enabled.ids.prompt.onkeydown(enter);
    assert.equal(enabled.tasks.length,1);
    assert.equal(enabled.tasks[0].externalControl,true);
  }
  console.log("PASS external MCP control preference normalization");

  // Silent self-quit (app_quit: true) skips markDone, completed, state(false), raixisBalanceRefresh, and error/reply UI.
  {
    const events={}, ids={}, tasks=[], activities=[], storageWrites=[], markDones=[], completes=[], renders=[];
    const getElementById=id=>id==="settings"?null:(ids[id]??={
      value:"",firstElementChild:{},lastElementChild:{},focus(){},closest(){return {dataset:{}};},
      dataset:{},setAttribute(){},classList:{add(){},remove(){}}
    });
    let resolveTask;
    const tauri={
      core:{invoke(name,payload){
        if(name==="official_build")return {then(fn){fn(true);}};
        if(name==="journal_ui")return Promise.resolve(true);
        if(name==="island_focus")return Promise.resolve();
        if(name==="island_activity"){activities.push(payload.active);return Promise.resolve();}
        if(name==="panel")return Promise.resolve();
        if(name==="request"){
          tasks.push(payload.req);
          return new Promise(r=>{resolveTask=r;});
        }
      }},
      event:{listen(name,fn){events[name]=fn;}}
    };
    const ctx={
      crypto:require("node:crypto"),requestAnimationFrame(){},setTimeout(){},clearTimeout(){},
      window:{__TAURI__:tauri},document:{getElementById},addEventListener(name,fn){events[name]=fn;},
      localStorage:{
        getItem:key=>key==="prefs"?JSON.stringify(p):null,
        setItem(key,val){storageWrites.push([key,val]);}
      },
      islandView(){
        return {
          render(){renders.push("render");},
          status(){},
          volume(){},
          wake(){},
          markDone(){markDones.push(true);},
          completed(){completes.push(true);}
        };
      }
    };
    ctx.window.islandView=ctx.islandView;
    vm.runInNewContext(src,ctx);
    ids.keyboard.onclick();
    ids.prompt.value="确定";
    ids.prompt.onkeydown(enter);
    assert.equal(tasks.length,1);
    const writesBefore=storageWrites.length;
    const activitiesBefore=activities.length;
    const rendersBefore=renders.length;
    resolveTask({text:"",needs_input:false,completed:false,app_quit:true});
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(markDones.length,0,"app_quit must not trigger Done checkmark");
    assert.equal(completes.length,0,"app_quit must not increment starter completed count");
    assert.equal(
      storageWrites.slice(writesBefore).some(([k])=>k==="raixisBalanceRefresh"),
      false,
      "app_quit must not trigger raixisBalanceRefresh"
    );
    assert.equal(
      activities.slice(activitiesBefore).some(a=>a===false),
      false,
      "app_quit must not reset island_activity to idle"
    );
    assert.equal(renders.length,rendersBefore,"app_quit must not re-render island");
  }
  console.log("PASS silent app_quit suppresses markDone, completed, state(false), and raixisBalanceRefresh");

  // Official edition voice-reply switch: prefs.read persists, sessionOptions forwards read=true/false for live,
  // mid-call toggle invokes live_playback without stopping live, and official edition never calls speechSynthesis.
  {
    const spokenLines=[];
    const playbackCalls=[];
    const liveReqs=[];
    const events={}, storageListeners=[];
    const ids={};
    const makeEl=()=>{
      const classes=new Set(), children=[];
      return {
        value:"",hidden:false,disabled:false,textContent:"",title:"",type:"",children,
        firstElementChild:{textContent:"",append(){}},lastElementChild:{textContent:""},
        focus(){},blur(){},dataset:{},setAttribute(){},appendChild(n){children.push(n);},
        classList:{
          add(c){classes.add(c);},remove(c){classes.delete(c);},
          toggle(c,force){const on=force===undefined?!classes.has(c):Boolean(force);if(on)classes.add(c);else classes.delete(c);return on;},
          contains(c){return classes.has(c);}
        },
        replaceChildren(...nodes){children.length=0;children.push(...nodes);},
        append(...nodes){children.push(...nodes);}
      };
    };
    const pill=makeEl();
    const getElementById=id=>id==="settings"?null:(ids[id]??=(()=>{const e=makeEl();e.closest=()=>pill;return e;})());
    let savedPrefs=JSON.stringify({...p,provider:"raixis",speech:"raixis-live",mode:"drive",read:true});
    const tauri={
      core:{invoke(name,payload){
        if(name==="official_build")return {then(fn){fn(true);}};
        if(name==="journal_ui")return Promise.resolve(true);
        if(name==="answer_available")return true;
        if(name==="native_mic_start")return Promise.resolve({ok:true,deviceLabel:"mock"});
        if(name==="native_mic_stop")return Promise.resolve();
        if(name==="island_focus"||name==="island_activity"||name==="panel"||name==="live_audio"||name==="set_overlay_visible"||name==="set_voice_shortcut"||name==="set_task_shortcut")return Promise.resolve();
        if(name==="live_playback"){playbackCalls.push(payload.enabled);return Promise.resolve();}
        if(name==="request"){
          if(payload.req?.op==="live"){
            liveReqs.push(payload.req);
            return new Promise(()=>{});
          }
          if(payload.req?.op==="task")return Promise.resolve({text:"纯文字任务回复",needs_input:false,completed:true});
          return Promise.resolve({});
        }
      }},
      event:{listen(name,fn){events[name]=fn;return Promise.resolve(()=>{});}}
    };
    const ctx={
      crypto:require("node:crypto"),requestAnimationFrame(){},setTimeout(){},clearTimeout(){},
      SpeechSynthesisUtterance:class{constructor(t){this.text=t;}},
      AudioContext:class{
        constructor(){this.state="running";this.destination={};}
        async resume(){}
        close(){this.state="closed";}
        createScriptProcessor(){return {connect(){},disconnect(){}};}
        createMediaStreamSource(){return {connect(){return {connect(){}};}};}
        createBiquadFilter(){return {frequency:{},Q:{},connect(){}};}
      },
      btoa,
      window:{__TAURI__:tauri,speechSynthesis:{getVoices(){return [{name:"Zh",voiceURI:"zh",lang:"zh-CN",localService:true,default:true}];},speak(u){spokenLines.push(u.text);},cancel(){}}},
      document:{getElementById,createElement:()=>({id:"",hidden:false,textContent:"",dataset:{},setAttribute(){},classList:{add(){},remove(){},toggle(){}},appendChild(){},replaceChildren(){}})},
      addEventListener(name,fn){if(name==="storage")storageListeners.push(fn);else events[name]=fn;},
      localStorage:{getItem:key=>key==="prefs"?savedPrefs:null,setItem(k,v){if(k==="prefs")savedPrefs=v;},removeItem(){}},
      navigator:{mediaDevices:{async getUserMedia(){const t={readyState:"live",enabled:true,stop(){this.readyState="ended";}};return {getTracks(){return [t];},getAudioTracks(){return [t];}};}}}
    };
    ctx.globalThis=ctx;
    vm.runInNewContext(src,ctx);
    // 1. Official build preserves user-enabled read=true and forwards it in live sessionOptions.
    assert.equal(ctx.prefs().read,true,"official prefs must preserve user-enabled read=true");
    assert.equal(ctx.sessionOptions(ctx.prefs(),"live").read,true,"live sessionOptions must forward read=true in official build");
    // 2. Official build never invokes browser speechSynthesis even when read=true.
    ctx.readReply("测试朗读",ctx.prefs(),()=>{});
    assert.deepEqual(spokenLines,[],"official build must never invoke browser speechSynthesis");
    // 3. Toggling read=false persists and forwards read=false.
    savedPrefs=JSON.stringify({...p,provider:"raixis",speech:"raixis-live",mode:"drive",read:false});
    assert.equal(ctx.prefs().read,false);
    assert.equal(ctx.sessionOptions(ctx.prefs(),"live").read,false);
    // 4. Mid-call nativePlayback in official build calls live_playback on toggle.
    savedPrefs=JSON.stringify({...p,provider:"raixis",speech:"raixis-live",mode:"drive",read:true});
    ids.mic.onclick({isTrusted:true});
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(liveReqs.length,1);
    assert.equal(liveReqs[0].read,true);
    const stream=liveReqs[0].stream;
    events.live({payload:{stream,kind:"route",hosted:true,nativePlayback:true}});
    events.live({payload:{stream,kind:"state",on:true}});
    const oldValue=savedPrefs;
    savedPrefs=JSON.stringify({...p,provider:"raixis",speech:"raixis-live",mode:"drive",read:false});
    storageListeners.forEach(fn=>fn({key:"prefs",oldValue,newValue:savedPrefs}));
    assert.deepEqual(playbackCalls,[true,false],"official live session must sync live_playback on connect and mid-call toggle");
  }
  console.log("PASS official voice-reply switch persists, negotiates read, syncs live_playback, and blocks speechSynthesis");
})().catch(error=>{console.error(error);process.exitCode=1});
