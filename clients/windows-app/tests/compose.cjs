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
    crypto:require("node:crypto"),URL,requestAnimationFrame(){},setTimeout(){},clearTimeout(){},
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
  assert.match(ids.destination.textContent,/锐识网关/);
  assert.doesNotMatch(ids.prompt.title,/proxy\.example/);
}
const expectedDestinations={
  ollama:/Ollama/,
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
for(const provider of [...Object.keys(expectedDestinations),"unavailable"]){
  const customModel=provider==="raixis"?"":`custom-${provider}`;
  const customBaseUrl=provider==="raixis"?"":"https://proxy.example.test:8443/private-path/v1?route=test";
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
  if(!customBaseUrl)continue;
  for(const description of [ids.destination.textContent,ids.prompt.title]){
    assert.match(description,/proxy\.example\.test:8443/);
    assert.doesNotMatch(description,/本机 Ollama|private-path|route=test/);
  }
}
{
  const locale={};
  vm.runInNewContext(readFileSync(require.resolve("../ui/i18n.js"),"utf8"),locale);
  const {ids}=island({...p,uiLanguage:"en",target:"pointer",provider:"ollama",
    providerBaseUrls:{ollama:"https://example.test:9443/private-path/v1?route=test"}},null,false,locale);
  ids.keyboard.onclick();
  assert.match(ids.destination.textContent,/Drive · Ollama \(example\.test:9443\) · Screen with pointer/);
  assert.ok(ids.prompt.title.startsWith(ids.destination.textContent));
  assert.doesNotMatch(ids.prompt.title,/Local Ollama|private-path|route=test|[\u4e00-\u9fff]/);
}
// Old source preferences for the removed gateway now select the default local service.
{
  const {ids,tasks}=island({...p,speech:"raixis-live"},null,false);
  ids.keyboard.onclick();
  assert.match(ids.destination.textContent,/本机 Ollama/);
  assert.match(ids.prompt.title,/本机 Ollama/);
  ids.prompt.value="仅测试";
  ids.prompt.onkeydown(enter);
  assert.equal(tasks.length,1);
  assert.equal(tasks[0].provider,"ollama");
  assert.equal(tasks[0].model,"qwen3-vl:4b-instruct");
  assert.equal(tasks[0].baseUrl,undefined);
  assert.equal(tasks[0].speech,"local");
}
{
  const {ids,tasks}=island({...p,provider:"ollama",providerBaseUrls:{ollama:"invalid address"}},null,false);
  ids.keyboard.onclick();
  assert.match(ids.destination.textContent,/请核对接口地址/);
  assert.doesNotMatch(ids.prompt.title,/本机 Ollama|invalid address/);
  assert.equal(tasks.length,0);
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
    vm.runInNewContext(src,{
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
      localStorage:{getItem:key=>key==="prefs"?JSON.stringify({...p,speech:"raixis-live"}):null,setItem(){}},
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
    });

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
          if(name==="native_mic_gate"){nativeCalls.push(["gate",payload.open]);return Promise.resolve();}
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
    assert.equal(nativeCalls.filter(([k,v])=>k==="gate"&&v).length,1);
    events.live({payload:{stream,kind:"state",on:true}});
    assert.equal(nativeCalls.filter(([k,v])=>k==="gate"&&v).length,2);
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
})().catch(error=>{console.error(error);process.exitCode=1});
