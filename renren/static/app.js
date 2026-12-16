"use strict";

// Server-side capabilities are authoritative; this page never receives provider keys.
const $ = selector => document.querySelector(selector);
const dialog = $("dialog"), panel = $("#panel"), creator = $("#creator");
const fields = ["story", "title", "style", "ratio"];
const formData = () => Object.fromEntries(fields.map(k => [k, $("#" + k).value]));
const workPath = id => "/api/works/" + encodeURIComponent(id);
const mediaPath = (item, kind) => workPath(item.id) + "/media/" + kind;
let info, session, toastTimer;
let page = 1, trash = false, fetchNumber = 0, pollTimer;
const pending = new Set();

function node(tag, text, cls) {
  const el = document.createElement(tag);
  if (text != null) el.textContent = text;
  if (cls) el.className = cls;
  return el;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS(svg.namespaceURI, "use");
  use.setAttribute("href", "#i-" + name);
  svg.setAttribute("aria-hidden", "true");
  svg.append(use);
  return svg;
}

function button(label, handler, cls) {
  const el = node("button", label, cls);
  el.type = "button";
  el.onclick = handler;
  return el;
}

function show(el, message) {
  el.textContent = message || "";
  el.hidden = !message;
}

function toast(message) {
  clearTimeout(toastTimer);
  show($("#toast"), message);
  toastTimer = setTimeout(() => show($("#toast")), 4200);
}

async function request(path, body, signal) {
  const response = await fetch(path, {
    mode: "same-origin", redirect: "error", cache: "no-store", signal,
    ...(body !== undefined && {
      method: "POST", headers: {"Content-Type": "application/json", "X-CSRF-Token": info.csrf},
      body: JSON.stringify(body)
    })
  });
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(data.error || "操作未完成，请重试。");
    error.safe = true;
    error.code = data.code;
    throw error;
  }
  return data;
}

function message(e, fallback = "暂时连不上本机工作室，请确认服务正在运行。") {
  return e.safe ? e.message : fallback;
}

function openDialog(title, type = "") {
  session = {busy: false};
  dialog.className = type;
  panel.replaceChildren();
  creator.hidden = type !== "editor";
  panel.hidden = !creator.hidden;
  $("#heading").textContent = title;
  show($("#action-error"));
  lock(false);
  if (!dialog.open) dialog.showModal();
  dialog.scrollTop = 0;
  $("#close").focus();
  return session;
}

function lock(value) {
  session.busy = value;
  $("#close").disabled = value;
  for (const control of panel.querySelectorAll("button")) control.disabled = value;
  $("#creator fieldset").disabled = value;
  $("#submit").disabled = value;
}

function closeDialog() {
  if (session?.busy) return;
  session = null;
  const video = panel.querySelector("video");
  if (video) {
    video.pause();
    video.removeAttribute("src");
    video.load();
  }
  dialog.close();
  panel.replaceChildren();
  creator.reset();
  $("#estimate").replaceChildren();
  show($("#form-error"));
  show($("#action-error"));
}

$("#close").onclick = closeDialog;
dialog.oncancel = event => { event.preventDefault(); closeDialog(); };

// List: each new request supersedes older requests. Only the visible page is kept.
async function refresh(reset = false) {
  clearTimeout(pollTimer);
  const number = ++fetchNumber;
  if (reset) {
    $("#loading").hidden = false;
    $("#empty").hidden = true;
    $("#grid").replaceChildren();
    $("#tools").append($("#create"));
    $("#prev").disabled = $("#next").disabled = true;
  }
  // Only list reads have a deadline. Never cancel or re-send a production POST.
  const controller = new AbortController();
  const deadline = setTimeout(() => controller.abort(), 8000);
  try {
    const result = await request("/api/works?page=" + page + "&size=12&trash=" + Number(trash),
                                 undefined, controller.signal);
    if (number !== fetchNumber) return;
    $("#warning").hidden = true;
    page = result.page;
    const count = Math.max(1, Math.ceil(result.total / result.size));
    $("#page").textContent = page + " / " + count;
    $("#total").textContent = "共 " + result.total + " 部";
    $("#prev").disabled = page <= 1;
    $("#next").disabled = page >= count;
    $("#empty").hidden = !!result.total;
    $("#empty h2").textContent = trash ? "回收站是空的" : "从一个故事开始";
    $("#empty p").textContent = trash ? "移到这里的作品可以还原，不会自动删除。" :
      "写下主要情节，让故事停在你想要的那一刻。";
    const buttonHome = $(!trash && !result.total ? "#invite" : "#tools");
    if ($("#create").parentElement !== buttonHome) buttonHome.append($("#create"));
    const grid = $("#grid");
    const checked = new Date().toTimeString().slice(0, 8);
    const old = new Map(Array.from(grid.children, el => [el.dataset.id, el]));
    result.items.forEach((item, index) => {
      const signature = JSON.stringify([trash, item, pending.has(item.id)]);
      let el = old.get(item.id);
      if (el?.signature !== signature) {
        const focusAction = el?.contains(document.activeElement) ? document.activeElement.dataset.action : null;
        const fresh = card(item);
        fresh.signature = signature;
        el?.replaceWith(fresh);
        if (focusAction) fresh.querySelector('[data-action="' + focusAction + '"]')?.focus({preventScroll:true});
        el = fresh;
      }
      if (el !== grid.children[index]) grid.insertBefore(el, grid.children[index] || null);
      // Update just the local sync clock on unchanged cards, preserving keyboard focus.
      el.syncStatus?.(checked);
      old.delete(item.id);
    });
    old.forEach(el => el.remove());
    const active = result.items.some(item => ["working", "deleting"].includes(item.state));
    pollTimer = setTimeout(() => refresh(), active ? 1800 : 12500);
  } catch (e) {
    if (number !== fetchNumber) return;
    for (const el of $("#grid").children) el.syncStatus?.(null);
    $("#warning span").textContent = message(e);
    $("#warning").hidden = false;
    pollTimer = setTimeout(() => refresh(), 12500);
  } finally {
    clearTimeout(deadline);
    if (number === fetchNumber) $("#loading").hidden = true;
  }
}

function navigate(bin, target = 1) {
  page = target;
  trash = bin;
  $("#library").setAttribute("aria-pressed", String(!trash));
  $("#trash").setAttribute("aria-pressed", String(trash));
  window.scrollTo(0, 0);
  refresh(true);
}

$("#library").onclick = () => navigate(false);
$("#trash").onclick = () => navigate(true);
$("#prev").onclick = () => navigate(trash, page - 1);
$("#next").onclick = () => navigate(trash, page + 1);
$("#reload").onclick = () => info ? refresh() : bootstrap();
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && info) refresh();
});

const actionNames = {
  pause:"暂停", resume:"继续", cancel:"取消制作", play:"播放", revise:"继续，查看新方案",
  trash:"移入回收站", restore:"还原", purge:"彻底删除", download:"下载视频", srt:"下载字幕"
};

function card(item) {
  const el = node("article", null, "card" + (item.state === "failed" ? " failed" : ""));
  el.dataset.id = item.id;
  const frame = node("div", null, "frame");
  el.append(frame);
  if (item.thumbnail) {
    const img = node("img");
    img.alt = "";
    img.loading = "lazy";
    img.onerror = () => img.remove();
    img.src = mediaPath(item, "thumb");
    frame.append(img);
  }
  const allowed = k => item.actions.includes(k);
  const center = !trash && ["play", "pause", "revise", "resume", "cancel"].find(allowed);
  function control(action, position) {
    const file = ["download", "srt"].includes(action);
    const b = file ? node("a") : button(null, () => perform(item, action));
    b.className = "icon " + position;
    b.dataset.action = action;
    b.title = actionNames[action];
    b.setAttribute("aria-label", b.title);
    b.append(icon(action === "purge" ? "trash" : action));
    if (file) {
      b.href = mediaPath(item, action);
      b.download = "";
    } else b.disabled = pending.has(item.id);
    return b;
  }
  if (center) frame.append(control(center, "center"));
  else if (!item.thumbnail) frame.append(icon("film"));
  for (const [side, keys] of [["left", trash ? ["restore"] : ["download","srt"]],
                             ["right", trash ? ["purge"] : ["trash"]]]) {
    const corner = node("div", null, "corner " + side);
    for (const key of keys.filter(allowed)) corner.append(control(key, ""));
    frame.append(corner);
  }
  const caption = button(item.title, () => details(item), "caption");
  caption.dataset.action = "detail";
  caption.title = item.title;
  el.append(caption);
  if (!trash && item.state !== "done") {
    const status = node("div", null, "activity");
    const summary = [item.activity, item.stage].filter(Boolean).join(" · ");
    const label = node("span", summary);
    status.append(label);
    el.append(status);
    if (item.state === "working") {
      const clock = node("time");
      clock.title = "上次从本机工作室获取状态的时间";
      status.append(clock);
      const progress = node("progress");
      progress.max = 100;
      if (Number.isFinite(item.progress)) progress.value = Math.max(0, Math.min(99, item.progress));
      progress.title = "按制作阶段估算，等待期间不会自动增加";
      progress.setAttribute("aria-label", "制作阶段进度");
      el.append(progress);
      el.syncStatus = checked => {
        status.className = checked ? "activity active" : "activity stale";
        label.textContent = checked ? summary : "暂时无法更新进度";
        if (checked) clock.textContent = checked + " 刷新";
        progress.hidden = !checked;
        progress.setAttribute("aria-valuetext", label.textContent);
      };
    }
  }
  return el;
}

function range(data) {
  return data.low_ms && data.high_ms ? data.low_ms/1000 + "–" + data.high_ms/1000 + " 秒" : "待预估";
}

function describe(pairs) {
  const dl = node("dl");
  for (const [key, value] of pairs) {
    if (value != null && value !== "") dl.append(node("dt",key), node("dd",value));
  }
  panel.append(dl);
}

async function details(item) {
  const current = openDialog(item.title);
  panel.append(node("p", "正在读取作品…"));
  try {
    const d = await request(workPath(item.id));
    if (session !== current) return;
    panel.replaceChildren();
    describe([["故事", d.story], ["视觉风格", d.style], ["画面比例", d.ratio],
              [d.duration_ms ? "成片时长" : "预计时长", d.duration_ms ? d.duration_ms/1000 + " 秒" : range(d)],
              ["当前状态", d.status]]);
    if (d.message) panel.append(node("p", d.message, "note"));
  } catch (e) {
    if (session === current) show(panel, message(e));
  }
}

function play(item) {
  const current = openDialog(item.title, "player");
  const video = node("video");
  video.controls = video.playsInline = video.autoplay = true;
  video.setAttribute("aria-label", item.title);
  video.onerror = () => {
    if (session === current) show($("#action-error"), "暂时无法播放，请检查作品文件或尝试下载。");
  };
  panel.append(video);
  video.src = mediaPath(item, "video");
  video.focus();
}

const prompts = {
  resume:["继续制作？","已完成的部分会尽量复用。"],
  cancel:["取消制作？","不再启动新步骤。已发出的请求可能仍会完成和计费。"],
  trash:["移入回收站？","之后仍可还原这部作品。"],
  purge:["彻底删除这部作品？","删除后无法还原。"]
};

function perform(item, action) {
  if (action === "play") return play(item);
  if (action === "revise") return proposal(item);
  if (action === "pause" || action === "restore") return change(item, action);
  const afterReview = action === "resume" && item.resume_scope === "timing_review_and_make";
  const [heading, text] = afterReview
    ? ["复审通过后继续制作？","会复用已有分镜，用新版规则独立复审一次。通过后直接继续制作，可能产生费用。"]
    : prompts[action];
  const current = openDialog(heading);
  panel.append(node("p", item.title), node("p", text));
  const footer = node("footer");
  if (action === "resume" && item.actions.includes("cancel")) {
    footer.append(button("取消制作", () => perform(item, "cancel")));
  }
  const ok = button(afterReview ? "复审并继续制作" : actionNames[action],
                    () => change(item, action, current, afterReview ? "timing_review_and_make" : undefined),
                    action === "purge" ? "destructive" : "primary");
  ok.id = "confirm-action";
  footer.append(ok);
  panel.append(footer);
}

async function change(item, action, current, resumeScope) {
  if (pending.has(item.id)) return;
  pending.add(item.id);
  if (current) lock(true);
  try {
    const body = action === "purge" ? {confirm:true} : resumeScope ? {resume_scope:resumeScope} : {};
    const result = await request(workPath(item.id) + "/" + action, body);
    if (current === session && current) { lock(false); closeDialog(); }
    const notices = {
      trash:"已移入回收站", purge:result.state === "deleted" ? "已彻底删除" : "正在清理，作品已不能还原",
      pause:"已暂停", cancel:"已取消制作", restore:"已还原",
      resume:result.state === "working" ? "已继续制作" : "请查看作品状态，确认后再继续"
    };
    toast(notices[action]);
  } catch (e) {
    if (current && current === session) show($("#action-error"), message(e));
    else toast(message(e));
  } finally {
    if (current && current === session) lock(false);
    pending.delete(item.id);
    refresh();
  }
}

// A production revision stays bound to the original work, even after returning to editing.
async function proposal(item) {
  const current = openDialog("重新确认制作方案");
  panel.append(node("p","正在读取新方案…"));
  try {
    const data = await request(workPath(item.id) + "/revise", {});
    if (session !== current) return;
    if (!data.estimate_id) return edit(item, data);
    panel.replaceChildren();
    panel.append(node("p", data.reason));
    describe([["作品", data.title], ["故事", data.form.story], ["视觉风格", data.style],
      ["画面比例", data.form.ratio], ["实际时长", data.actual_ms == null ? null : data.actual_ms/1000 + " 秒"],
      ["新预计时长", range(data)]]);
    const options = node("ul");
    for (const option of data.options) options.append(node("li", option));
    panel.append(options);
    if (info.mode === "live") panel.append(node("p", $("#disclosure").textContent, "note"));
    const footer = node("footer");
    if (item.actions.includes("cancel")) footer.append(button("取消制作", () => perform(item,"cancel")));
    footer.append(button("返回修改", () => edit(item, data)),
                  button("确认", () => confirmWork(current), "primary"));
    panel.append(footer);
    Object.assign(current, {item, draft:data.draft, revision:data.revision, estimate:data, form:data.form});
  } catch (e) {
    if (session === current) show(panel,message(e));
  }
}

function edit(item, data) {
  const current = openDialog(item ? "修改作品" : "创建作品", "editor");
  creator.reset();
  for (const opt of $("#style").querySelectorAll("[data-extra]")) opt.remove();
  if (data) {
    if (!Array.from($("#style").options).some(o => o.value === data.form.style)) {
      const extra = node("option", data.form.style);
      extra.dataset.extra = "true";
      $("#style").append(extra);
    }
    for (const key of fields) $("#" + key).value = data.form[key];
  }
  Object.assign(current, {
    item, draft:data?.draft || crypto.randomUUID(), revision:data?.revision ?? 0,
    estimate:data?.estimate_id ? data : null, hasRequest:!!data, form:formData()
  });
  renderEstimate(current);
  $("#story").focus();
}

$("#create").onclick = () => edit();

function renderEstimate(current) {
  const estimate = $("#estimate"), data = current.estimate;
  show($("#form-error"));
  estimate.replaceChildren();
  estimate.hidden = !data;
  $("#submit").disabled = false;
  $("#submit").textContent = data ? "确认" : "预估";
  if (!data) return;
  function fact(name,value) {
    const div = node("div");
    div.append(node("span",name),node("strong",value));
    estimate.append(div);
  }
  fact("预计成片时长",range(data));
  if (current.form.style === "自动") fact("视觉风格", data.style);
}

function edited() {
  const current = session;
  if (!current || creator.hidden || current.busy) return;
  const form = formData();
  if (fields.every(k => current.form[k] === form[k])) return;
  current.revision++;
  current.estimate = null;
  current.form = form;
  renderEstimate(current);
  // Only the first edit after an estimate can invalidate it. Later revisions travel
  // with their new estimate, without one SQLite transaction per keystroke.
  if (current.hasRequest) {
    current.hasRequest = false;
    const revision = current.revision;
    request("/api/invalidate", {draft:current.draft,revision}).catch(e => {
      if (current === session && !current.estimate && !current.hasRequest) {
        show($("#form-error"),message(e,"未能同步修改，请保持连接并重新预估。"));
      }
    });
  }
}
creator.oninput = creator.onchange = edited;

creator.onsubmit = async event => {
  event.preventDefault();
  const current = session;
  if (!current || current.busy || $("#submit").disabled || creator.hidden) return;
  edited();
  if (current.estimate) return confirmWork(current);
  if (!current.form.story.trim()) {
    show($("#form-error"),"请填写故事的主要情节和结束位置。");
    $("#story").focus();
    return;
  }
  const {draft,revision,form} = current;
  current.hasRequest = true;
  show($("#form-error"));
  $("#submit").disabled = true;
  $("#submit").textContent = "正在预估…";
  try {
    const data = await request("/api/estimate", {draft,revision,form});
    if (session !== current || current.revision !== revision) return;
    if (!data.estimate_id || data.revision !== revision || !data.low_ms || !data.high_ms || !data.style) {
      show($("#form-error"), "未获得当前表单的完整预估，请重新预估。");
    } else {
      current.estimate = data;
      renderEstimate(current);
    }
  } catch (e) {
    if (session === current && current.revision === revision) show($("#form-error"),message(e));
  } finally {
    if (session === current && current.revision === revision) {
      $("#submit").disabled = false;
      $("#submit").textContent = current.estimate ? "确认" : "预估";
      $("#submit").scrollIntoView({block:"nearest"});
    }
  }
};

async function confirmWork(current) {
  if (session !== current || current.busy || !current.estimate) return;
  const {item,draft,revision,form,estimate} = current;
  const endpoint = item ? workPath(item.id) + "/reconfirm" : "/api/confirm";
  const output = $(creator.hidden ? "#action-error" : "#form-error");
  show(output);
  lock(true);
  try {
    await request(endpoint, {draft,revision,form,estimate_id:estimate.estimate_id});
    lock(false);
    closeDialog();
    navigate(false);
    toast(item ? "已确认修改" : "已开始制作");
  } catch (e) {
    lock(false);
    if (e.code === "stale" && !creator.hidden) {
      current.estimate = null;
      current.revision++;
      renderEstimate(current);
    }
    // Network uncertainty never creates a second draft or confirmation token.
    show(output, message(e,"还未确认结果。可再次点击确认，不会重复制作。"));
  }
}

async function bootstrap() {
  try {
    info = await request("/api/info");
    const mock = info.mode === "mock";
    show($("#mode"), mock ? "模拟演示，不是模型生成的成片" : "真实制作 · 服务可能收费");
    let disclosure = mock ? "" :
      "预估时将故事发给 OpenAI。确认后，故事、虚构角色参考和必要媒体将按需发送给 OpenAI、豆包语音及" + info.video_service + "，可能产生费用。";
    if (info.mode === "live" && info.video_service === "APIMart" &&
        info.apimart_temporary_image_upload === true) {
      disclosure += " 制作时，系统生成的单张虚构首帧图可能上传到 APIMart。知道链接的人都可在 3 天内打开图片。删除本机作品不会删除 APIMart 上的副本；超过免费额度可能收费。";
    }
    show($("#disclosure"), disclosure);
    $("#create").disabled = false;
    refresh();
  } catch (e) {
    $("#loading").hidden = true;
    $("#warning span").textContent = message(e);
    $("#warning").hidden = false;
  }
}

bootstrap();
