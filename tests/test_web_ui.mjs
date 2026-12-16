// Run with: node tests/test_web_ui.mjs. Offline unit tests for the shipped JS.
// This small DOM double controls event order and delayed responses, not layout.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
import {randomUUID} from "node:crypto";
const app = readFileSync(new URL("../renren/static/app.js", import.meta.url), "utf8");
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.value = ""; this.dataset = {}; this.options = []; }
  get textContent() { return this.text + this.children.map(c => c.textContent).join(""); }
  set textContent(s) { this.text = s; this.children = []; }
  text = "";
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren() { this.children = []; }
  setAttribute(key, value) { this[key] = value; }
  insertBefore(el) { this.children.push(el); }
  contains() { return false; }
  replaceWith(el) {
    const cards = get("#grid").children;
    cards[cards.indexOf(this)] = el;
  }
  querySelectorAll() { return []; }
  querySelector() { return null; }
  showModal() { this.open = true; }
  close() { this.open = false; }
  scrollIntoView() {}
  reset() { setForm({story:"",title:"",style:"自动",ratio:"9:16"}); }
  focus() {}
}
const table = new Map();
function get(key) {
  if (!table.has(key)) table.set(key, new Element());
  return table.get(key);
}
function setForm(obj) { for (const k of Object.keys(obj)) get("#"+k).value = obj[k]; }
const requests = [];
let list = () => Promise.resolve({items:[],page:1,total:0,size:12});
let publicInfo = {csrf:"test",mode:"mock"};
function fetch(path, config) {
  const body = config.body && JSON.parse(config.body);
  const send = data => ({ok:true, json:() => data});
  if (path === "/api/info") return Promise.resolve(send(publicInfo));
  if (path.startsWith("/api/works?")) return list(config.signal).then(send);
  if (path === "/api/invalidate") return Promise.resolve(send(body));
  return new Promise((resolve,reject) => requests.push({path,body,reply:data=>resolve(send(data)),reject}));
}
const document = {querySelector:get, createElement:tag=>new Element(tag), createElementNS:(_,tag)=>new Element(tag), addEventListener() {}};
let deadline;
const ctx = vm.createContext({document,AbortController,window:{scrollTo(){}},crypto:{randomUUID},fetch,
                                 setTimeout(fn, ms){ if (ms === 8000) deadline = fn; },clearTimeout(){}});
vm.runInContext(app,ctx);
await new Promise(resolve=>setImmediate(resolve));
const submit = () => get("#creator").onsubmit({preventDefault(){}});
function edit(key,value) { get("#"+key).value = value; get("#creator").oninput(); }
function respond(req, id) {
  req.reply({estimate_id:id,revision:req.body.revision,style:"自动采用的风格",low_ms:7500,high_ms:9100});
}
async function estimate(id) {
  const promise = submit();
  const req = requests.shift();
  assert.equal(req.path,"/api/estimate");
  respond(req,id);
  await promise;
  assert.equal(get("#submit").textContent,"确认");
}
get("#create").onclick();
edit("story","甲");
const late = submit(), early = requests.shift();
edit("story","乙");
assert.equal(get("#submit").disabled,false);
await estimate("new");
respond(early,"old"); await late;
assert.match(get("#estimate").textContent,/自动采用的风格/);
for (const [key,val] of Object.entries({story:"丙",title:"另一个标题",style:"温情写实",ratio:"16:9"})) {
  const original = get("#"+key).value;
  edit(key,val);
  assert.equal(get("#estimate").hidden,true);
  assert.equal(get("#submit").textContent,"预估");
  edit(key,original);
  assert.equal(get("#estimate").hidden,true);
  await estimate("after:"+key);
}
edit("style","温情写实"); await estimate("manual");
assert.doesNotMatch(get("#estimate").textContent,/自动采用的风格/);
const first = submit(), token = requests.shift();
await submit(); assert.equal(requests.length,0);
token.reject(new Error("lost response")); await first;
const second = submit(), retry = requests.shift();
assert.equal(retry.path,"/api/confirm");
assert.deepEqual(retry.body, token.body);
assert.equal(retry.body.estimate_id,"manual");
retry.reply({id:"work"}); await second;
assert.equal(get("dialog").open,false);
const proposal = vm.runInContext('proposal({id:"work",actions:["revise","cancel"]})',ctx);
const revision = requests.shift();
assert.equal(revision.path,"/api/works/work/revise");
revision.reply({draft:"rev-original",revision:7,estimate_id:"revision",form:retry.body.form,
  options:["适当延长"],actual_ms:11500,low_ms:11000,high_ms:13000,reason:"时间超出原估计。"});
await proposal;
assert.match(get("#panel").textContent,/11.5 秒/);
get("#panel").children.at(-1).children.find(b=>b.textContent==="返回修改").onclick();
edit("title","重新修改"); await estimate("edited");
const final = submit(), original = requests.shift();
assert.equal(original.path,"/api/works/work/reconfirm");
assert.equal(original.body.draft,"rev-original");
assert.equal(original.body.revision,8);
assert.equal(original.body.estimate_id,"edited");
original.reply({id:"work",state:"working"}); await final;
assert.equal(requests.length,0);
console.log("Passed: late estimate, 4 fields, A-to-B-to-A, style, duplicate/uncertain confirm, original-work revision.");

for (const [mode, video_service, flag, expected] of [
  ["mock","APIMart",true,false],
  ["live","火山方舟",true,false],
  ["live","APIMart",undefined,false],
  ["live","APIMart",false,false],
  ["live","APIMart","true",false],
  ["live","APIMart",true,true],
]) {
  publicInfo = {csrf:"test",mode,video_service,apimart_temporary_image_upload:flag};
  await vm.runInContext("bootstrap()",ctx);
  get("#create").onclick();
  const notice = get("#disclosure");
  assert.equal(notice.hidden,mode === "mock");
  assert.equal(notice.textContent.includes("单张虚构首帧图"),expected);
  if (expected) {
    assert.match(notice.textContent,/知道链接的人都可在 3 天内打开图片/);
    assert.match(notice.textContent,/删除本机作品不会删除 APIMart 上的副本/);
    assert.match(notice.textContent,/超过免费额度可能收费/);
  }
  assert.doesNotMatch(notice.textContent,/https?:/);
  assert.equal(get("#submit").textContent,"预估");
  get("#close").onclick();
}
console.log("Passed: pre-confirmation upload disclosure only for explicitly enabled live APIMart.");


// The displayed clock tracks successful list reads, not provider progress.
const refresh = () => vm.runInContext("refresh()",ctx);
const item = {id:"work",title:"门把上的手",state:"working",activity:"排队中",progress:null,actions:["pause"]};
const listing = async () => ({items:[item],page:1,total:1,size:12});
list = listing;
await refresh();
const currentCard = () => get("#grid").children[0];
const bar = () => currentCard().children.find(el => el.tag === "progress");
assert.match(currentCard().textContent,/排队中/);
assert.equal(bar().value,"");
Object.assign(item, {activity:"等待结果",stage:"生成镜头",progress:64});
await refresh();
const waiting = currentCard();
assert.match(waiting.textContent,/等待结果 · 生成镜头.*[0-9:]{8} 刷新/);
assert.equal(bar().value,64);
assert.equal(bar()["aria-valuetext"],"等待结果 · 生成镜头");
const previousTime = waiting.children.at(-2).children.at(-1).textContent;
list = signal => new Promise((resolve,reject) => signal.addEventListener("abort",reject));
const stalled = refresh();
deadline();
await stalled;
assert.equal(get("#warning").hidden,false);
assert.match(waiting.textContent,/暂时无法更新进度/);
assert.doesNotMatch(waiting.textContent,/等待结果/);
assert.ok(waiting.textContent.includes(previousTime));
assert.equal(bar().hidden,true);
list = listing;
await refresh();
assert.equal(currentCard(),waiting);
assert.match(waiting.textContent,/等待结果 · 生成镜头/);
assert.equal(bar().hidden,false);
assert.equal(bar().value,64);
for (const [state,activity] of [["paused","已暂停"],["failed","制作中断"],["blocked","等待处理"],["done",""]]) {
  Object.assign(item,{state,activity,stage:null,actions:[]});
  await refresh();
  assert.ok(currentCard().textContent.includes(activity));
  assert.equal(bar(),undefined);
  assert.doesNotMatch(currentCard().textContent,/刷新/);
}
console.log("Passed: queued, stage, wait, deadline, reconnect without fake progress, pause, failure, blocked, done.");

for (const scoped of [false,true]) {
  const special = scoped ? ',resume_scope:"timing_review_and_make"' : '';
  vm.runInContext('perform({id:"work",title:"旧作品",actions:["resume"]' + special + '},"resume")',ctx);
  const panel = get("#panel");
  assert.equal(panel.textContent.includes("可能产生费用"),scoped);
  const confirmation = panel.children.at(-1).children.find(b=>b.id==="confirm-action");
  assert.equal(confirmation.textContent,scoped ? "复审并继续制作" : "继续");
  const pendingResume = confirmation.onclick();
  const req = requests.shift();
  assert.equal(req.path,"/api/works/work/resume");
  assert.deepEqual(req.body,scoped ? {resume_scope:"timing_review_and_make"} : {});
  req.reply({id:"work",state:"working"});
  await pendingResume;
}
console.log("Passed: old work re-review explicitly authorizes production only on the new confirmation.");
