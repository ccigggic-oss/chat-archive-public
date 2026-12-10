const state = {
  platform: "all",
  chatType: "all",
  convQuery: "",
  nonEmptyOnly: false,
  conversations: [],
  selectedConv: null,
  mode: "dashboard",
  dashboardRange: "12m",
  customDates: null,
  activityTab: "daily",
  dateHourPage: 0,
  excludeBots: localStorage.getItem("chat_archive_exclude_bots") === "true",
  theme: localStorage.getItem("chat_archive_theme") === "dark" ? "dark" : "light",
  dashboardData: null,
  viewRequest: 0,
  listRequest: 0,
  listOffset: 0,
  listLoading: false,
  listHasMore: false,
  labels: [],
  drilldown: null,
  periodBreakdown: null,
  breakdownReq: 0,
  msgTotal: 0,
  latestScroll: null,
  searchQuery: "",
  syncPollTimer: null,
};

const $ = (id) => document.getElementById(id);

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function highlightText(text, query) {
  const safe = escapeHtml(text);
  const q = (query || "").trim();
  if (!q) return safe;
  const terms = q.split(/\s+/).filter(Boolean).map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  if (!terms.length) return safe;
  const re = new RegExp(`(${terms.join("|")})`, "gi");
  return safe.replace(re, "<mark>$1</mark>");
}

function platformBadge(plat) {
  return plat === "feishu"
    ? '<span class="badge feishu">飞书</span>'
    : '<span class="badge dingtalk">钉钉</span>';
}

function typeLabel(t) {
  return t === "group" ? "群聊" : t === "p2p" ? "私聊" : "会话";
}

function shortTime(ts) {
  if (!ts) return "";
  return ts.slice(5, 16);
}

function formatSize(bytes) {
  const n = Number(bytes || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

function mediaUrl(localPath) {
  return "/media/" + String(localPath || "").split("/").map(encodeURIComponent).join("/");
}

let imageScale = 1;
let imageFitted = true;
let previousFocus;

function scaleImage(scale, point) {
  const img = $("lightbox-img"), stage = $("lightbox-stage");
  if (!img.naturalWidth || $("lightbox").hidden) return;
  const fit = Math.min(1, stage.offsetWidth / img.naturalWidth, stage.offsetHeight / img.naturalHeight);
  const minimum = Math.min(fit, 0.25);
  const before = img.getBoundingClientRect(), bounds = stage.getBoundingClientRect();
  const x = point?.clientX ?? bounds.left + stage.clientWidth / 2;
  const y = point?.clientY ?? bounds.top + stage.clientHeight / 2;
  const fraction = (p, start, size) => Math.max(0, Math.min(1, (p - start) / (size || 1)));
  const rx = fraction(x, before.left, before.width), ry = fraction(y, before.top, before.height);
  imageFitted = scale == null;
  imageScale = imageFitted ? fit : Math.max(minimum, Math.min(8, scale));
  img.style.width = img.naturalWidth * imageScale + "px";
  img.style.height = img.naturalHeight * imageScale + "px";
  const after = img.getBoundingClientRect();
  stage.scrollLeft += after.left + rx * after.width - x;
  stage.scrollTop += after.top + ry * after.height - y;
  stage.dataset.pan = String(stage.scrollWidth > stage.clientWidth || stage.scrollHeight > stage.clientHeight);
  $("zoom-value").textContent = Math.round(imageScale * 100) + "%";
  $("zoom-in").disabled = imageScale >= 8;
  $("zoom-out").disabled = imageScale <= minimum;
}

function bindImageZoom() {
  const stage = $("lightbox-stage");
  $("zoom-in").onclick = () => scaleImage(imageScale * 1.5);
  $("zoom-out").onclick = () => scaleImage(imageScale / 1.5);
  $("zoom-fit").onclick = () => scaleImage(null);
  stage.addEventListener("wheel", e => {
    e.preventDefault();
    scaleImage(imageScale * (e.deltaY < 0 ? 1.15 : 1 / 1.15), e);
  }, {passive: false});
  stage.ondblclick = e => scaleImage(imageFitted ? Math.max(1, imageScale * 2) : null, e);
  let drag;
  stage.onpointerdown = e => {
    if (e.pointerType !== "mouse" || e.button !== 0 || stage.dataset.pan !== "true") return;
    drag = {x:e.clientX, y:e.clientY, left:stage.scrollLeft, top:stage.scrollTop};
    stage.setPointerCapture(e.pointerId);
    stage.dataset.dragging = "true";
  };
  stage.onpointermove = e => {
    if (!drag) return;
    stage.scrollTo(drag.left + drag.x - e.clientX, drag.top + drag.y - e.clientY);
  };
  stage.onlostpointercapture = () => { drag = null; stage.dataset.dragging = "false"; };
  new ResizeObserver(() => {
    if (imageFitted && !$("lightbox").hidden) scaleImage(null);
  }).observe(stage);
}

function openLightbox(url, caption) {
  previousFocus = document.activeElement;
  imageFitted = true;
  $("zoom-value").textContent = "";
  $("lightbox-img").onload = () => scaleImage(null);
  $("lightbox-img").src = url;
  $("lightbox-caption").textContent = caption || "";
  $("lightbox-download").href = url;
  $("lightbox-download").setAttribute("download", caption || "image");
  $("lightbox").hidden = false;
  $("lightbox-close").focus();
}

function closeLightbox() {
  $("lightbox").hidden = true;
  $("lightbox-img").removeAttribute("src");
  previousFocus?.focus({preventScroll:true});
}

const attachmentLabels = {image: "图片", video: "视频", audio: "语音", file: "文件", folder: "文件夹", sticker: "表情"};

function messageText(text, platform, attachments = [], names = new Map(), preview = false, inlineImages) {
  // The platform formatter also uses markup for attachments. Keep examples in code literal.
  if (!preview && /[`~]/.test(text) && /[<[]/.test(text)) {
    let marker = "\uE000";
    while (text.includes(marker)) marker += "\uE000";
    const snippets = [];
    const hold = value => marker + (snippets.push(value) - 1) + marker;
    let fence = "";
    const protectedText = text.split("\n").map(line => {
      if (fence) {
        const close = line.trim();
        if (close.length >= fence.length && [...close].every(c => c === fence[0])) fence = "";
        return hold(line);
      }
      const opener = /^ {0,3}(`{3,}|~{3,})/.exec(line);
      if (opener) { fence = opener[1]; return hold(line); }
      return line.replace(/(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)/g, hold);
    }).join("\n");
    if (snippets.length) {
      const cleaned = cleanMessageText(protectedText, platform, attachments, names, preview, inlineImages);
      return cleaned.replace(new RegExp(marker + "(\\d+)" + marker, "g"), (_, index) => snippets[index]);
    }
  }
  return cleanMessageText(text, platform, attachments, names, preview, inlineImages);
}

function cleanMessageText(text, platform, attachments, names, preview, inlineImages) {
  const kinds = new Set(attachments.map(a => a.kind));
  function media(kind, name = "", key = "") {
    if (name && key) names.set(key, name);
    if (kind === "image" && inlineImages?.has(key)) {
      const url = inlineImages.get(key);
      return `![图片](<${url}>)`;
    }
    if (attachments.some(a => a.resource_key === key) || (!key && kinds.has(kind))) return "";
    return "[" + attachmentLabels[kind] + "]" + (name ? " " + name : "");
  }
  if (platform === "dingtalk") {
    const kindsByName = {图片:"image", 视频:"video", 语音:"audio", 音频:"audio", 文件:"file"};
    return text.replace(/\[(图片|视频|语音|音频|文件)(?:消息)?\]\((?:mediaId|fileId)=[^\s)]+(?:\)|$)/gi,
      (_, label) => media(kindsByName[label]))
      .replace(/(\[(?:文件|图片|视频|语音|音频)(?:消息)?\][^\n]*?)\s+fileId\s*[:=]\s*[A-Za-z0-9_+$@/=-]+/gi, "$1")
      .replace(/<\/?imageContent>/gi, "").trim();
  }
  if (platform !== "feishu") return text;

  // Sidebar excerpts may end in the middle of a generated tag.
  if (preview) text = text.replace(/<(img|image|file|video|audio|folder|card|at|clickable|todo|calendar_share)\b[^<>]*$/gi, "<$1/>");
  text = text.replace(/<(\/?)(img|image|file|video|audio|folder|card|at|clickable|todo|forwarded_messages|calendar_share|a)\b((?:"[^"]*"|'[^']*'|[^'"<>])*)>/gi,
    (original, closing, rawTag, attrs) => {
      const tag = rawTag.toLowerCase();
      const values = Object.fromEntries(Array.from(attrs.matchAll(/([\w-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')/g),
        m => [m[1], m[2] ?? m[3]]));
      if (closing) return "";
      const kind = tag === "img" ? "image" : tag;
      if (attachmentLabels[kind]) {
        const url = values.src || values.url;
        return url && safeMessageLink(url) ? url + " " : media(kind, values.name, values.key);
      }
      if (tag === "card") return values.title ? values.title + "\n" : "";
      if (tag === "at") return values.user_id === "all" ? "@所有人 " : "@";
      const link = values.href || values.url || values.lk_target_url;
      return link && safeMessageLink(link) ? link + " " : "";
    });
  return text.replace(/!\[(?:Image|图片)?\]\((img_[\w-]+)(?:\)|$)/gi, (_, key) => media("image", "", key))
    .replace(/\[Image:\s*(img_[\w-]+)(?:\]|$)/gi, (_, key) => media("image", "", key))
    .replace(/\[(File|Media|Video|Audio|Sticker):\s*((?:file|img)_[\w-]+)(?:\]|$)/gi,
      (_, type, key) => media(type.toLowerCase() === "media" ? "video" : type.toLowerCase(), "", key))
    .replace(/\[(File|Video|Media|Audio):\s*([^\]\n]*?)\s*\((file_[\w-]+)\)\]/gi,
      (_, type, name, key) => media(type.toLowerCase() === "media" ? "video" : type.toLowerCase(), name, key))
    .replace(/\((?:img_key|image_key|file_key):\s*(?:img_|file_)[\w-]+(?:\)|$)/gi, "")
    .replace(/\[Chat card:\s*oc_[\w-]+(?:\]|$)/gi, "[群名片]")
    .replace(/\[User card:\s*ou_[\w-]+(?:\]|$)/gi, "[个人名片]")
    .replace(/<\/?(?:p|br)\s*\/?>/gi, "\n").replace(/\n{3,}/g, "\n\n").trim();
}

function safeMessageLink(value) {
  try {
    const url = new URL(value.replace(/&amp;/gi, "&"));
    if (url.protocol === "mailto:" && url.pathname.includes("@")) return url.href;
    return ["https:", "http:", "dingtalk:", "lark:", "feishu:"].includes(url.protocol) && url.hostname ? url.href : "";
  } catch { return ""; }
}

// Render known inline expressions, keeping archive text and literal links intact.
const emojiGroups = [
  ["🤦", "捂脸哭 捂脸 Facepalm"], ["😂", "笑哭 LaughAndCry Joy"], ["👍", "赞 强 Like ThumbsUp"],
  ["👏", "鼓掌 Clap"], ["🙏", "感谢 双手合十 拜托 Thanks Pray"], ["🤝", "握手 Shake Handshake"],
  ["🫡", "抱拳 致敬 Salute"], ["👌", "OK"], ["🤣", "泪奔"], ["😭", "泣不成声 大哭 Cry"],
  ["😢", "流泪 Sob"], ["😊", "微笑 害羞 Smile Shy"], ["😁", "呲牙 憨笑 Grin"],
  ["😆", "大笑 Laugh"], ["🤭", "偷笑 傻笑"], ["😏", "坏笑 嘿嘿 Smirk"], ["😅", "尬笑 冷汗 流汗 一脸苦笑 Sweat"],
  ["🥱", "无聊"], ["😶", "发呆"], ["🫣", "捂眼睛 暗中观察"], ["🙄", "白眼"], ["🐶", "狗子 Doge"],
  ["🎆", "烟花"], ["💐", "送花花 Flower"], ["🌹", "送你小红花 Rose"], ["🤍", "送心"],
  ["🫰", "比心 FingerHeart"], ["💪", "加油 加油干 奋斗"], ["✌️", "胜利 Peace"], ["👊", "碰拳"],
  ["🩸", "流鼻血 BloodyNose"], ["🤯", "裂开"], ["🥷", "忍者"], ["💯", "100分"], ["🤙", "666"],
  ["😮‍💨", "叹气"], ["🌚", "新月脸"], ["🤔", "思考 Thinking"], ["😇", "无辜笑"],
  ["😲", "惊呆 惊讶 Wow"], ["🥺", "可怜"], ["😎", "酷 Cool"], ["🥳", "庆祝"],
  ["👋", "再见 打招呼 Wave"], ["🎉", "彩带 Tada"], ["🎂", "蛋糕 Cake"],
];
const inlineEmoji = new Map(emojiGroups.flatMap(([glyph, names]) => names.split(" ").map(name => [name.toLowerCase(), glyph])));

// Sprite tiles follow the Feishu open platform emoji catalog, stored locally for offline use.
const feishuEmojiTiles = new Map((
  "ok thumbsup thanks muscle fingerheart applause fistbump jiayi done smile blush laugh smirk lol facepalm love wink proud " +
  "witty smart scowl thinking sob cry error nosepick haughty slap spitblood toasted glance dull innocentsmile joyful wow trick " +
  "yeah enough tears embarrassed kiss smooch drool obsessed money tease showoff comfort clap praise strive xblush silent wave " +
  "what frown shy dizzy lookdown chuckle wail crazy whimper hug blubber wronged husky shhh smug angry shocked terror " +
  "petrified skull sweat speechless sleep drowsy yawn sick puke betrayed headset eatingfood mememe sigh typing lemon get lgtm " +
  "onesecond vrheadset youarethebest salute shake highfive upperleft thumbsdown slight tongue eyesclosed roarforyou calf bear bull rainbowpuke rose heart " +
  "party beer cake gift cucumber drumstick pepper candiedhaws bubbletea coffee yes no okr checkmark crossmark minusone hundred awesomen " +
  "pin alarm loudspeaker trophy fire bomb music xmastree snowman xmashat fireworks 2022 redpacket luck firecracker stickyriceballs heartbroken poop " +
  "statusflashofinspiration 18x soccer basketball status_privatemessage generalinmeetingbusy statusreading statusinflight generalbusinesstrip generalworkfromhome statusenjoylife generaltravellingcar statusbus generalsun generalmoonrest"
).split(" ").map((key, i) => [key, i]));
const feishuEmojiAliases = new Map(Object.entries({
  捂脸: "facepalm", 笑哭: "lol", 赞: "thumbsup", 鼓掌: "applause", 抱拳: "salute",
  双手合十: "thanks", 比心: "fingerheart", 叹气: "sigh", 思考: "thinking", 碰拳: "fistbump",
  大笑: "laugh", 发呆: "dull", 微笑: "smile", 送心: "heart", 致敬: "salute",
  无辜笑: "innocentsmile", 送你小红花: "rose", 吐血: "spitblood", 坏笑: "smirk",
  泣不成声: "sob", 流泪: "tears", 震惊: "shocked", 加油: "muscle",
}));

// Name aliases from the DingTalk desktop client's default expression catalog.
const dingEmojiTiles = new Map((
  "微笑 smile|憨笑 wow|色 yum|发呆 dazed|老板 boss|流泪 sob|害羞 shy|闭嘴 silence|" +
  "睡 sleepy|大哭 cry|尴尬 awkward|发怒 steamed|调皮 tongueout|大笑 laugh|惊讶 scowl|流汗 sweat|" +
  "广播 shout|自信 self-confident|你强 awesome|怒吼 pumped|惊愕 what?!|疑问 question|ok|赞 like|" +
  "鼓掌 clap|握手 shake|偷笑 chuckle|无聊 bored|加油 youcandoit|快哭了 tearingup|吐 puke|晕 dizzy|" +
  "胜利 peace|摸摸 comfort|飞吻 blowkiss|跳舞 yay|傻笑 oops|鄙视 dislike|嘘 shhh|衰 grr|" +
  "思考 hmm…|亲亲 kiss|无奈 disappointed|感冒 pollution|对不起 sorry|再见 wave|投降 giveup|哼 grumpy|" +
  "欠扁 faceslap|拜托 please|可怜 aww…|舒服 relax|爱意 romantic|单挑 heyyou!|财迷 moneymoney|迷惑 puzzled|" +
  "委屈 worried|灵感 idea|天使 angel|鬼脸 sillyface|凄凉 phew|郁闷 tired|发烧 sick|坏笑 trick|" +
  "忍者 sneaky|算账 somuch|炸弹 uh-oh|邮件 mail|电话 phone|礼物 present|爱心 love|心碎 brokenheart|" +
  "嘴唇 lips|鲜花 rose|残花 wilted|出差 businesstrip|干杯 cheers|抱拳 salute|感谢 thanks|笑哭 laughandcry|" +
  "嘿嘿 smirk|捂脸哭 facepalm|抠鼻 nosepick|流鼻血 bloodynose|敲打 hammer|跪了 youwin|抱抱 hug|摊手 smugshrug|" +
  "呲牙 grin|吃瓜 eatingmelon|彩虹 rainbow|专注 concentrate|二哈 doggy|猫咪 kitty|红包 redpacket|狗子 puppy|" +
  "耶 yeah|可爱 lovely|捂眼睛 cannotlook|推眼镜 pushglasses|暗中观察 peep|脑暴 brainstorming|生日快乐 birthday|打招呼 hi|" +
  "送花花 flower|钉钉 dingtalk|100分 100|kpi|对勾 check|三多 sanduo|冷笑 distressed|开心 happy|" +
  "惊喜 surprised|回头 lookback|白眼 rolleyes|一团乱麻 overwhelmed|666|向左 left|向右 right|向上 up|" +
  "向下 down|来呀 come|一点点 alittle|捏住 pinch|比心 fingerheart|加油干 makeeffort|黑眼圈 darkcircle|恭喜 congrats|" +
  "费解 confuse|收到 rogerthat|快来 comeon|捧脸 holdface|忙疯了 crazybusy|等一等 wait|在吗 hello?|让人头大 hard|" +
  "举手 raisehand|开车 driving|抱大腿 follow|鞠躬 bow|选我 pickme|会议 meeting|承让 letmewin|撒花 celebration|" +
  "咖啡 coffee|奶茶 milktea|打叉 wrong|气泡 bubble|加一 plusone|钉子 staple|高铁 highspeedtrain|火箭 rocket|" +
  "文档 document|演示 presentation|表格 sheet|锦鲤 luckydog|福 luck|月饼 mooncake|鸡腿 chickenleg|休假 vacation|" +
  "火 hot"
).split("|").flatMap((names, tile) => names.split(" ").map(name => [name, tile])));

function emojiText(text, query = "", platform = "") {
  const tokens = /\[([^\[\]\n]{1,24})\]|:([A-Za-z][A-Za-z0-9_]{0,23}):/g;
  let html = "", end = 0;
  for (const match of text.matchAll(tokens)) {
    const key = (match[1] || match[2]).toLowerCase();
    const tile = platform === "feishu" ? feishuEmojiTiles.get(feishuEmojiAliases.get(key) || key)
      : platform === "dingtalk" ? dingEmojiTiles.get(key) : undefined;
    const glyph = inlineEmoji.get(key);
    if (tile === undefined && !glyph) continue;
    html += highlightText(text.slice(end, match.index), query);
    const label = escapeHtml(match[0]);
    const tileStyle = tile === undefined ? "" : ` style="background-position: -${tile % 16}em -${Math.floor(tile / 16)}em"`;
    const cls = tile === undefined ? "inline-emoji" : "inline-emoji " + platform + "-emoji";
    const icon = `<span class="${cls}" role="img" aria-label="${label}" title="${label}"${tileStyle}>${tile === undefined ? glyph : ""}</span>`;
    const hit = query.trim().split(/\s+/).some(term => term && match[0].toLowerCase().includes(term.toLowerCase()));
    html += hit ? '<mark>' + icon + '</mark>' : icon;
    end = match.index + match[0].length;
  }
  return html + highlightText(text.slice(end), query);
}

function linkedMessageText(text, query = "", platform = "", enableLinks = true) {
  const links = /!?\[([^\]\n]*)\]\(([^()\s]+(?:\([^()\s]*\)[^()\s]*)*)\)|(?:(?:https?|dingtalk|lark|feishu):\/\/|mailto:)[^\s<>"'，。；！？【】]+/gi;
  let html = "", end = 0;
  for (const match of text.matchAll(links)) {
    html += emojiText(text.slice(end, match.index), query, platform);
    let target = match[2] ?? match[0], tail = "";
    if (match[2] === undefined) {
      target = target.replace(/[.,;!?）】》、]+$/, "");
      while (target.endsWith(")") && target.split(")").length > target.split("(").length) target = target.slice(0, -1);
      tail = match[0].slice(target.length);
    }
    const href = safeMessageLink(target);
    const label = highlightText(match[1] ?? target, query);
    html += href && enableLinks ? '<a href="' + escapeHtml(href) + '" target="_blank" rel="noopener noreferrer">' + label + '</a>' : label;
    html += highlightText(tail, query);
    end = match.index + match[0].length;
  }
  return html + emojiText(text.slice(end), query, platform);
}

function quoteBlock(m) {
  const q = m.quote;
  if (!q) return "";
  const type = attachmentLabels[q.msg_type] || "原消息";
  const text = messageText(q.text || "", m.platform, [], new Map(), true) || (q.available ? "[" + type + "]" : "");
  const clean = messageText(q.text || "", m.platform, [], new Map(), true);
  const body = `<strong>${escapeHtml(q.sender || "引用消息")}</strong>
    <span class="quoted-text">${linkedMessageText(clean, "", m.platform, false)}</span>`;
  if (!q.available) return `<div class="quoted-message">${body}<small>原消息未归档</small></div>`;
  return `<button type="button" class="quoted-message quote-jump" title="跳到原消息"
    data-platform="${escapeHtml(m.platform)}" data-cid="${escapeHtml(q.conversation_id)}"
    data-name="${escapeHtml(q.conversation_name)}" data-type="${escapeHtml(q.chat_type)}"
    data-target="${escapeHtml(q.message_id)}">${body}<small>查看原消息 ↗</small></button>`;
}

function forwardedBlock(m) {
  const entries = m.forward_items || [];
  const attachments = m.attachments || [];
  const attached = new Set();
  const titleLine = (m.content || "").split("\n")[0].trim();
  const title = titleLine.endsWith("的聊天记录") ? titleLine : "合并转发的聊天记录";
  const body = entries.map(entry => {
    const media = attachments.filter(a => entry.keys.includes(a.resource_key));
    media.forEach(a => attached.add(a.id));
    const names = new Map();
    let text = messageText(entry.text || "", m.platform, media, names);
    if (media.length && media.some(a => text === "[文件] " + a.file_name)) text = "";
    return `<div class="forward-entry"><div class="forward-meta"><strong>${escapeHtml(entry.sender || "未知发送者")}</strong>
      <time>${escapeHtml(entry.time || "")}</time></div>${richMessageContent(text, m)}${renderAttachments(media, names)}</div>`;
  }).join("");
  const preview = m.forward_summary ? messageText(m.content.slice(title === titleLine ? title.length : 0).trim(), m.platform) : "";
  const original = m.forward_summary && m.platform === "feishu" && m.app_link && safeMessageLink(m.app_link)
    ? `<a href="${escapeHtml(safeMessageLink(m.app_link))}" target="_blank" rel="noopener noreferrer">在飞书中查看</a>` : "";
  return `<details class="forward-card"><summary><strong>${escapeHtml(title)}</strong>
    <small>${entries.length ? count(entries.length) + " 条已归档消息" : preview ? "仅归档摘要" : "未归档转发明细"}</small></summary>
    <div class="forward-list">${body || richMessageContent(preview, m)}${original}${renderAttachments(attachments.filter(a => !attached.has(a.id)))}</div></details>`;
}

function bindContextActions(container) {
  container.querySelectorAll(".quote-jump").forEach(button => {
    button.addEventListener("click", () => {
      const d = button.dataset;
      const current = state.mode === "conversation" && state.selectedConv?.platform === d.platform &&
        state.selectedConv.conversation_id === d.cid;
      const row = current && container.querySelector(`.msg-row[data-mid="${CSS.escape(d.target)}"]`);
      if (row) {
        state.latestScroll?.abort();
        container.querySelector(".msg-row.focused")?.classList.remove("focused");
        row.classList.add("focused");
        row.scrollIntoView({block:"center"});
        return;
      }
      const conv = state.conversations.find(c => c.platform === d.platform && c.conversation_id === d.cid) ||
        {platform:d.platform, conversation_id:d.cid, name:d.name, chat_type:d.type};
      openConversation(conv, {message_id:d.target});
    });
  });
  container.querySelectorAll(".att-image-card").forEach(button => {
    button.onclick = () => openLightbox(button.dataset.url, button.dataset.name);
  });
}

function renderMessageBody(m, query = "") {
  const quote = quoteBlock(m);
  const reactions = (m.reactions || []).map(({emoji, count, names}) => {
    const label = names.length === count ? names.join("、")
      : names.length ? names.join("、") + " 等 " + count + " 人" : count + " 人";
    return `<span class="reaction-chip">${emojiText("[" + emoji + "]", "", m.platform)} ${escapeHtml(label)}</span>`;
  }).join("");
  const footer = reactions ? `<div class="msg-reactions" aria-label="表情回应">${reactions}</div>` : "";
  if (m.forward_items?.length || m.forward_summary) return quote + forwardedBlock(m) + footer;
  const names = new Map();
  const onlySticker = m.platform === "feishu" && m.msg_type === "sticker" && m.content === "[Sticker]";
  const inlineImages = new Map(), imagesByUrl = new Map();
  if (m.platform === "feishu" && m.msg_type === "post") {
    for (const att of m.attachments || []) {
      if (att.kind !== "image" || !att.local_path || att.status !== "downloaded") continue;
      const url = location.origin + mediaUrl(att.local_path);
      inlineImages.set(att.resource_key, url);
      imagesByUrl.set(url, att);
    }
  }
  const renderedImages = new Set();
  const text = onlySticker
    ? (m.attachments?.length ? "" : "[自定义表情 · 未归档原图]")
    : messageText(m.content || "", m.platform, m.attachments, names, false, inlineImages);
  const body = richMessageContent(text, m, query, {imagesByUrl, renderedImages});
  const remaining = m.attachments?.filter(a => !renderedImages.has(a));
  return quote + body +
    (renderAttachments(remaining, names) || (!text ? '<div class="msg-content">(空内容)</div>' : "")) + footer;
}

function imageButton(url, name) {
  return `<button type="button" class="att-image-card" aria-label="查看大图" data-url="${escapeHtml(url)}" data-name="${escapeHtml(name)}">
    <img src="${escapeHtml(url)}" alt="${escapeHtml(name)}" loading="lazy" /></button>`;
}

function renderAttachments(attachments, names = new Map()) {
  if (!attachments || !attachments.length) return "";
  const blocks = [];
  const imgs = [];

  for (const att of attachments) {
    const filename = att.file_name || "";
    const generated = (att.resource_key && filename.startsWith(att.resource_key)) ||
      /^(?:(?:img|file)_v\d+_|[$@][A-Za-z0-9_-]{12})/.test(filename);
    const name = names.get(att.resource_key) || (!generated && filename) || attachmentLabels[att.kind] || "附件";
    if (att.status === "downloaded" && att.local_path) {
      const url = mediaUrl(att.local_path);
      const sizeStr = formatSize(att.size_bytes);
      if (att.kind === "image") {
        imgs.push(imageButton(url, name));
      } else if (att.kind === "video") {
        blocks.push(`
          <div class="att-video-card">
            <video controls preload="metadata" src="${escapeHtml(url)}"></video>
            <div class="att-meta">
              <span>${escapeHtml(name)} · ${escapeHtml(sizeStr)}</span>
              <a href="${escapeHtml(url)}" download="${escapeHtml(name)}" target="_blank" rel="noreferrer">下载视频</a>
            </div>
          </div>
        `);
      } else if (att.kind === "audio") {
        blocks.push(`
          <div class="att-audio-card">
            <audio controls preload="metadata" src="${escapeHtml(url)}"></audio>
            <div class="att-meta">
              <span>${escapeHtml(name)} · ${escapeHtml(sizeStr)}</span>
              <a href="${escapeHtml(url)}" download="${escapeHtml(name)}">下载语音</a>
            </div>
          </div>
        `);
      } else {
        const icon = att.resource_type === "fileId" ? "☁️" : "📎";
        blocks.push(`
          <a class="att-file-card" href="${escapeHtml(url)}" download="${escapeHtml(name)}" target="_blank" rel="noreferrer">
            <span class="att-file-icon">${icon}</span>
            <span class="att-file-info">
              <span class="att-file-name">${escapeHtml(name)}</span>
              <span class="att-file-size">${escapeHtml(sizeStr)}${att.resource_type === "fileId" ? " · 钉盘文件" : ""}</span>
            </span>
            <span class="att-file-dl">下载</span>
          </a>
        `);
      }
    } else {
      const stLabel =
        att.status === "pending"
          ? "待下载（点击顶部「补拉媒体」）"
          : att.status === "skipped"
          ? "已跳过"
          : "下载失败";
      const inDrive = att.platform === "dingtalk" && att.resource_type === "fileId" && att.id
        ? ` · <a href="/api/attachment/open?id=${encodeURIComponent(att.id)}" target="_blank" rel="noopener noreferrer">在钉盘打开</a>` : "";
      let reason = stLabel;
      if (att.status === "failed") {
        if (inDrive && /HTTP 403/.test(att.error || "")) reason = "钉盘拒绝下载";
        else if (/未找到精确匹配的源消息/.test(att.error || "")) reason = "未能读取附件所在的原消息";
      }
      blocks.push(
        `<div class="att-pending">${escapeHtml(name)} · ${escapeHtml(reason)}${inDrive}</div>`
      );
    }
  }

  let html = "";
  if (imgs.length) {
    html += `<div class="att-image-grid">${imgs.join("")}</div>`;
  }
  if (blocks.length) {
    html += blocks.join("");
  }
  return `<div class="msg-attachments">${html}</div>`;
}

function showToast(msg) {
  const el = $("toast");
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => { el.hidden = true; }, 3200);
}

async function apiGet(url) {
  const initial = url === initialDashboardUrl && initialDashboardResponse;
  if (initial) initialDashboardResponse = null;
  const res = (initial && await initial) || await fetch(url);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

let messageRendererReady;
function loadScript(src) {
  return new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = src;
    script.onload = resolve;
    script.onerror = () => { script.remove(); reject(new Error("加载消息组件失败")); };
    document.head.append(script);
  });
}

function loadMessageRenderer() {
  if (!messageRendererReady) {
    messageRendererReady = (async () => {
      if (typeof markdownit === "undefined") await loadScript("/static/vendor/markdown-it.min.js");
      await loadScript("/static/rich-text.js");
    })().catch(err => { messageRendererReady = null; throw err; });
  }
  return messageRendererReady;
}

async function loadMessagePage(url, request, retry) {
  try {
    const [data] = await Promise.all([apiGet(url), loadMessageRenderer()]);
    return data;
  } catch {
    if (state.viewRequest === request) {
      $("content-scroll").innerHTML = '<div class="empty-hint">消息加载失败 <button class="btn">重试</button></div>';
      $("content-scroll").querySelector("button").onclick = retry;
    }
    return null;
  }
}

async function apiPost(url, body) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  });
  return { status: res.status, data: await res.json() };
}

async function loadStats() {
  try {
    const data = await apiGet("/api/stats");
    const fs = data.by_platform.feishu;
    const dt = data.by_platform.dingtalk;
    const att = data.attachments || {};
    const attPart = att.total
      ? ` · 附件 ${att.downloaded}/${att.total} (${formatSize(att.total_bytes)})`
      : "";
    $("stats-summary").textContent =
      `共 ${data.total_conversations} 会话 · ${data.total_messages} 条消息（飞书 ${fs.messages} / 钉钉 ${dt.messages}）${attPart}`;
    if (data.sync && data.sync.running) {
      startSyncPolling();
    }
  } catch (err) {
    $("stats-summary").textContent = "统计加载失败";
  }
}

function renderLabels() {
  const select = $("label-filter");
  const value = select.value;
  const options = state.labels.filter(l => state.platform === "all" || l.platform === state.platform);
  select.replaceChildren(new Option("全部标签", ""), ...options.map(l => new Option(
    (l.platform === "feishu" ? "飞书 · " : "钉钉 · ") + l.name, l.platform + "/" + l.label_id)));
  if (options.some(l => l.platform + "/" + l.label_id === value)) select.value = value;
  select.hidden = !options.length;
}

async function loadLabels() {
  const data = await apiGet("/api/labels");
  state.labels = data.items;
  renderLabels();
}

const conversationPageSize = 50;

function loadConversations() {
  if (state.listRequest) $("conv-list").scrollTop = 0;
  state.listRequest++;
  state.listOffset = 0;
  state.conversations = [];
  state.listHasMore = true;
  state.listLoading = false;
  $("conv-list").innerHTML = '<div class="empty-hint">加载会话列表…</div>';
  return loadConversationPage();
}

async function loadConversationPage() {
  if (state.listLoading || !state.listHasMore) return;
  state.listLoading = true;
  const request = state.listRequest;
  const params = new URLSearchParams({
    platform: state.platform,
    chat_type: state.chatType,
    q: state.convQuery,
    label: $("label-filter").value,
    non_empty: state.nonEmptyOnly ? "1" : "0",
    limit: String(conversationPageSize),
    offset: String(state.listOffset),
  });
  const container = $("conv-list");
  const more = container.querySelector("[data-more]");
  if (more) more.disabled = true;
  try {
    const data = await apiGet(`/api/conversations?${params}`);
    if (request !== state.listRequest) return;
    if (!state.conversations.length) container.replaceChildren();
    more?.remove();
    // A sync may move a conversation between pages while the sidebar is open.
    const known = new Set(state.conversations.map(c => c.platform + "/" + c.conversation_id));
    const rows = data.items.filter(c => !known.has(c.platform + "/" + c.conversation_id));
    state.listOffset += data.items.length;
    state.conversations.push(...rows);
    container.insertAdjacentHTML("beforeend", rows.map(conversationRow).join(""));
    state.listHasMore = data.items.length === conversationPageSize;
    if (state.listHasMore) container.insertAdjacentHTML("beforeend", '<button class="btn" data-more>加载更多会话</button>');
    if (!state.conversations.length) container.innerHTML = '<div class="empty-hint">暂无匹配会话</div>';
  } catch (err) {
    if (request !== state.listRequest) return;
    more?.remove();
    container.querySelector(".empty-hint")?.remove();
    container.insertAdjacentHTML("beforeend", '<button class="btn" data-more>会话加载失败，重试</button>');
  } finally {
    if (request === state.listRequest) state.listLoading = false;
  }
}

const historyStatusText = {excluded: "已按设置排除", incomplete: "更早历史待确认", running: "正在补拉"};

function conversationMeta(conv) {
  return [typeLabel(conv.chat_type),
    "已归档 " + count(conv.message_count) + " 条消息", historyStatusText[conv.history_status]].filter(Boolean).join(" · ");
}

function conversationRow(c) {
  const active =
    state.selectedConv &&
    state.selectedConv.platform === c.platform &&
    state.selectedConv.conversation_id === c.conversation_id;
  const status = historyStatusText[c.history_status];
  const preview = messageText(c.last_message_preview || "", c.platform, [], new Map(), true) || status || typeLabel(c.chat_type);
  return `
    <div class="conv-item ${active ? "active" : ""}"
         data-platform="${escapeHtml(c.platform)}"
         data-cid="${escapeHtml(c.conversation_id)}">
      <div class="conv-top">
        ${platformBadge(c.platform)}
        <div class="conv-name" title="${escapeHtml(c.name)}">${escapeHtml(c.name)}</div>
        <div class="conv-time">${escapeHtml(shortTime(c.last_message_at))}</div>
      </div>
      ${(c.labels || []).map(label => `<span class="badge type">${escapeHtml(label)}</span>`).join(" ")}
      <div class="conv-bottom">
        <div class="conv-preview">${linkedMessageText(preview, "", c.platform, false)}</div>
        ${status && preview !== status ? `<span class="badge type">${status}</span>` : ""}
        <span class="badge count" title="已归档消息数">${c.message_count}</span>
      </div>
    </div>
  `;
}

function selectConversationRow(conv) {
  const container = $("conv-list");
  container.querySelector(".conv-item.active")?.classList.remove("active");
  if (conv) container.querySelector(
    `.conv-item[data-platform="${CSS.escape(conv.platform)}"][data-cid="${CSS.escape(conv.conversation_id)}"]`
  )?.classList.add("active");
}

function addPageButtons(params, data, navigate, older, newer) {
  const offset = Number(params.get("offset") || 0);
  const limit = Number(params.get("limit"));
  const actions = $("pane-header-actions");
  for (const [label, next] of [[newer, offset-limit], [older, offset+limit]]) {
    if (next < 0 || next >= data.total) continue;
    const button = document.createElement("button");
    button.className = "btn";
    button.textContent = label;
    button.onclick = () => {
      const page = new URLSearchParams(params);
      page.set("offset", String(next));
      page.set("snapshot_id", String(data.snapshot_id));
      navigate(page);
    };
    actions.append(button);
  }
}

async function openConversation(conv, focusMessage = null, page = null) {
  state.selectedConv = conv;
  const request = setMode("conversation");
  selectConversationRow(state.selectedConv);

  $("pane-title").innerHTML = `${platformBadge(conv.platform)} ${escapeHtml(conv.name)}`;
  $("pane-meta").textContent = conversationMeta(conv);
  $("pane-header-actions").innerHTML = conv.app_link
    ? `<a class="btn" href="${escapeHtml(conv.app_link)}" target="_blank" rel="noreferrer">在客户端打开</a>`
    : "";

  const content = $("content-scroll");
  content.innerHTML = '<div class="empty-hint">加载消息中...</div>';

  const params = page || new URLSearchParams({
    platform: conv.platform,
    conversation_id: conv.conversation_id,
    limit: "300",
    offset: "0",
    order: "desc",
  });
  const since = $("since-filter").value;
  const until = $("until-filter").value;
  if (focusMessage) params.set("around", focusMessage.message_id);
  else if (!page) {
    if (since) params.set("since", `${since} 00:00:00`);
    if (until) params.set("until", `${until} 23:59:59`);
  }
  const data = await loadMessagePage(`/api/messages?${params}`, request, () => openConversation(conv, focusMessage, page));
  if (!data || request !== state.viewRequest) return;
  params.delete("around");
  params.set("offset", String(data.offset || 0));
  if (data.conversation) {
    $("pane-meta").textContent = conversationMeta(data.conversation);
    if (!conv.app_link && data.conversation.app_link) {
      $("pane-header-actions").innerHTML = `<a class="btn" href="${escapeHtml(data.conversation.app_link)}" target="_blank" rel="noreferrer">在客户端打开</a>`;
    }
  }
  state.msgTotal = data.total || 0;
  addPageButtons(params, data, next => openConversation(conv, null, next), "更早的消息", "较新的消息");
  renderMessages(data.items.reverse(), focusMessage?.message_id, Boolean(focusMessage), Number(params.get("offset") || 0));
}

function renderMessages(items, focusMessageId = null, historical = false, offset = 0) {
  const content = $("content-scroll");
  if (!items.length) {
    content.innerHTML = '<div class="empty-hint">该会话在当前条件下暂无归档消息。</div>';
    return;
  }

  let html = "";
  if (historical) {
    html = '<div class="empty-hint">正在查看原消息所在页</div>';
  } else if (state.msgTotal > items.length) {
    html = `<div class="empty-hint">按时间倒序第 ${count(offset + 1)}–${count(offset + items.length)} 条，共 ${count(state.msgTotal)} 条。</div>`;
  }
  let lastDay = "";
  for (const m of items) {
    const day = (m.created_at || "").slice(0, 10) || "未知日期";
    if (day !== lastDay) {
      lastDay = day;
      html += `<div class="date-divider"><span>${escapeHtml(day)}</span></div>`;
    }
    const initials = (m.sender_name || "?").slice(0, 2);
    const focused = focusMessageId && m.message_id === focusMessageId ? "focused" : "";
    html += `
      <div class="msg-row ${m.is_self ? "outgoing" : "incoming"} ${focused}" data-mid="${escapeHtml(m.message_id)}">
        <div class="avatar" aria-hidden="true">${escapeHtml(initials)}${m.avatar_path ? `<img loading="lazy" decoding="async" src="${escapeHtml(mediaUrl(m.avatar_path))}" alt="" onerror="this.remove()">` : ""}</div>
        <div class="msg-body">
          <div class="msg-header">
            <span class="msg-sender${m.sender_id && !m.is_self ? " clickable" : ""}"${m.sender_id && !m.is_self ? ` data-contact-key="${escapeHtml(m.platform + ":" + m.sender_id)}" title="查看对接人画像"` : ""}>${escapeHtml(m.sender_name || m.sender_id)}</span>
            <span class="msg-time">${escapeHtml(m.created_at)}</span>
          </div>
          <div class="msg-bubble">${renderMessageBody(m)}</div>
        </div>
      </div>
    `;
  }

  content.innerHTML = html;

  bindContextActions(content);

  if (focusMessageId) {
    const target = content.querySelector(`[data-mid="${CSS.escape(focusMessageId)}"]`);
    if (target) target.scrollIntoView({ behavior: "smooth", block: "center" });
  } else {
    const latest = content.lastElementChild;
    const scrollToLatest = () => latest.scrollIntoView({ block: "end" });
    scrollToLatest();
    // Thumbnails and video metadata can change the last message's height after render.
    const controller = new AbortController();
    state.latestScroll = controller;
    const options = { capture: true, passive: true, signal: controller.signal };
    content.addEventListener("load", scrollToLatest, options);
    content.addEventListener("loadedmetadata", scrollToLatest, options);
    for (const event of ["wheel", "pointerdown", "touchstart", "keydown"]) {
      window.addEventListener(event, () => controller.abort(), options);
    }
  }
}

async function runGlobalSearch(e, page = null) {
  if (e) e.preventDefault();
  const q = page ? page.get("q") : $("global-search").value.trim();
  const sender = $("sender-filter").value.trim();
  const since = $("since-filter").value;
  const until = $("until-filter").value;

  if (!page && !q && !sender && !since && !until) {
    if (state.selectedConv) openConversation(state.selectedConv);
    return;
  }

  const request = setMode("search");
  state.searchQuery = q;
  $("clear-search-btn").hidden = false;
  $("pane-title").textContent = q ? `全文搜索：「${q}」` : "条件筛选结果";
  $("pane-meta").textContent = "检索中...";
  $("pane-header-actions").innerHTML = "";
  $("content-scroll").innerHTML = '<div class="empty-hint">正在检索...</div>';

  const incAtt = $("search-attachments") ? $("search-attachments").checked : true;
  const params = page || new URLSearchParams({
    q,
    platform: state.drilldown?.platform || state.platform,
    limit: "100",
    attachments: incAtt ? "1" : "0",
  });
  if (!page && sender) params.set("sender", sender);
  if (!page && state.drilldown?.conversationId) params.set("conversation_id", state.drilldown.conversationId);
  const hour = state.drilldown?.hour;
  if (!page && since) params.set("since", `${since} ${hour ?? "00"}:00:00`);
  if (!page && until) params.set("until", `${until} ${hour ?? "23"}:59:59`);
  if (state.drilldown?.title) $("pane-title").textContent = state.drilldown.title;
  else if (hour != null) $("pane-title").textContent = `${since} · ${hour}:00–${hour}:59 的消息`;
  if (!page && state.drilldown?.excludeBots) params.set("exclude_bots", "1");
  if (sender && sender === state.drilldown?.sender) params.set("exact_sender", "1");
  if (state.drilldown?.fromDashboard) {
    const backBtn = document.createElement("button");
    backBtn.type = "button";
    backBtn.className = "btn";
    backBtn.textContent = "← 返回概览拆解";
    backBtn.onclick = () => {
      resetSearch();
      loadDashboard();
    };
    $("pane-header-actions").appendChild(backBtn);
  }
  const data = await loadMessagePage(`/api/search?${params}`, request, () => runGlobalSearch(null, page));
  if (!data || request !== state.viewRequest) return;
  const items = data.items || [];
  const offset = Number(params.get("offset") || 0);
  $("pane-meta").textContent = items.length
    ? `共命中 ${count(data.total)} 条，当前为第 ${count(offset + 1)}–${count(offset + items.length)} 条`
    : "共命中 0 条";
  addPageButtons(params, data, next => runGlobalSearch(null, next), "下一页结果", "上一页结果");

  if (!items.length) {
    $("content-scroll").innerHTML = '<div class="empty-hint">没有找到匹配的消息。</div>';
    return;
  }

  $("content-scroll").innerHTML = items
    .map(
      (m) => `
      <div class="search-card"
           data-platform="${escapeHtml(m.platform)}"
           data-cid="${escapeHtml(m.conversation_id)}"
           data-cname="${escapeHtml(m.conversation_name)}"
           data-ctype="${escapeHtml(m.chat_type)}"
           data-mid="${escapeHtml(m.message_id)}">
        <div class="search-card-top">
          ${platformBadge(m.platform)}
          <span class="search-card-conv">${escapeHtml(m.conversation_name)}</span>
          <span class="badge type${m.sender_id ? " clickable" : ""}"${m.sender_id ? ` data-contact-key="${escapeHtml(m.platform + ":" + m.sender_id)}" title="查看对接人画像"` : ""}>${escapeHtml(m.sender_name)}</span>
          <span class="search-card-time">${escapeHtml(m.created_at)}</span>
        </div>
        ${renderMessageBody(m, q)}
        ${renderAttachmentHits(m.attachment_hits, q)}
      </div>
    `
    )
    .join("");

  bindContextActions($("content-scroll"));
  $("content-scroll").querySelectorAll(".search-card").forEach((card, index) => {
    card.addEventListener("click", (event) => {
      if (event.target.closest("a, button, details")) return;
      const conv = state.conversations.find(
        (c) => c.platform === card.dataset.platform && c.conversation_id === card.dataset.cid
      ) || {
        platform: card.dataset.platform,
        conversation_id: card.dataset.cid,
        name: card.dataset.cname,
        chat_type: card.dataset.ctype,
        message_count: 0,
      };
      openConversation(conv, items[index]);
    });
  });
}

function setSyncButtonsDisabled(disabled) {
  $("sync-btn").disabled = disabled;
  $("sync-menu-btn").disabled = disabled;
  if (disabled) closeSyncMenu();
}

function closeSyncMenu() {
  const menu = $("sync-menu");
  if (!menu || menu.hidden) return;
  menu.hidden = true;
  $("sync-menu-btn").setAttribute("aria-expanded", "false");
}

function toggleSyncMenu() {
  const menu = $("sync-menu");
  const opening = menu.hidden;
  const currentItem = $("sync-current-item");
  const hasCurrent = state.mode === "conversation" && Boolean(state.selectedConv);
  currentItem.hidden = !hasCurrent;
  if (hasCurrent) {
    const convName = state.selectedConv.name || state.selectedConv.conversation_id;
    currentItem.title = convName;
  }
  menu.hidden = !opening;
  $("sync-menu-btn").setAttribute("aria-expanded", String(opening));
}

async function triggerSync(options = {}) {
  const scope = options.scope || "platform";
  const body = { mode: "incremental" };
  let label = "全部";
  if (scope === "current" && state.mode === "conversation" && state.selectedConv) {
    body.platform = state.selectedConv.platform;
    body.chat_id = state.selectedConv.conversation_id;
    label = "当前会话";
  } else {
    body.platform = options.platform || "all";
    label = body.platform === "feishu" ? "飞书" : body.platform === "dingtalk" ? "钉钉" : "全部";
  }

  closeSyncMenu();
  setSyncButtonsDisabled(true);
  try {
    const { status } = await apiPost("/api/sync", body);
    if (status === 409) {
      showToast("已有同步任务正在运行中...");
    } else {
      showToast(`已启动${label}增量同步任务`);
    }
    startSyncPolling();
  } catch (err) {
    showToast(`启动同步失败: ${err.message}`);
    setSyncButtonsDisabled(false);
  }
}

async function triggerSyncMedia() {
  $("sync-media-btn").disabled = true;
  try {
    const body = { platform: state.platform };
    if (state.mode === "conversation" && state.selectedConv) {
      body.platform = state.selectedConv.platform;
      body.chat_id = state.selectedConv.conversation_id;
      body.retry_failed = true;
    }
    const { status } = await apiPost("/api/sync-media", body);
    if (status === 409) {
      showToast("已有同步任务正在运行中...");
    } else {
      showToast("已启动媒体附件下载任务");
    }
    startSyncPolling();
  } catch (err) {
    showToast(`启动媒体下载失败: ${err.message}`);
    $("sync-media-btn").disabled = false;
  }
}

function startSyncPolling() {
  const banner = $("sync-banner");
  banner.hidden = false;
  setSyncButtonsDisabled(true);
  $("sync-media-btn").disabled = true;
  clearInterval(state.syncPollTimer);

  const poll = async () => {
    try {
      const st = await apiGet("/api/sync/status");
      const lastLog = (st.logs && st.logs[st.logs.length - 1]) || "同步中...";
      $("sync-banner-text").textContent = lastLog;
      if (!st.running) {
        clearInterval(state.syncPollTimer);
        state.syncPollTimer = null;
        setSyncButtonsDisabled(false);
        $("sync-media-btn").disabled = false;
        setTimeout(() => { banner.hidden = true; }, 2500);
        const results = Array.isArray(st.last_result) ? st.last_result : [];
        const incomplete = st.last_error || results.some(
          r => (r.status && r.status !== "success") || (r.errors || []).length);
        showToast(incomplete ? "同步结束，部分记录仍待补拉" : "同步完成，已刷新列表");
        await Promise.all([loadStats(), loadLabels()]);
        await loadConversations();
        if (state.mode === "dashboard") loadDashboard();
        if (state.mode === "conversation" && state.selectedConv) {
          openConversation(state.selectedConv);
        }
      }
    } catch (_) {
      clearInterval(state.syncPollTimer);
      setSyncButtonsDisabled(false);
      $("sync-media-btn").disabled = false;
    }
  };
  poll();
  state.syncPollTimer = setInterval(poll, 1800);
}

async function triggerExport() {
  const body = { platform: state.platform };
  if (state.mode === "conversation" && state.selectedConv) {
    body.platform = state.selectedConv.platform;
    body.conversation_id = state.selectedConv.conversation_id;
  }
  const { data } = await apiPost("/api/export", body);
  showToast(`已导出 ${data.conversations_exported} 个会话 (${data.messages_exported} 条消息) 到 ${data.output_dir}`);
}

const number = new Intl.NumberFormat("zh-CN");
const count = (n) => number.format(n);
const compact = (n) => n >= 10000 ? (n / 10000).toFixed(1).replace(/\.0$/, "") + "万" : count(n);
const percent = (n, total) => total ? (100 * n / total).toFixed(1) + "%" : "0%";
const weekday = (day) => (new Date(day + "T00:00:00Z").getUTCDay() + 6) % 7;

function setTheme(theme) {
  state.theme = theme;
  document.documentElement.dataset.theme = theme;
  const label = theme === "dark" ? "浅色" : "深色";
  $("theme-btn").textContent = label;
  $("theme-btn").setAttribute("aria-label", "切换" + label + "主题");
}

function setMode(mode) {
  state.latestScroll?.abort();
  state.latestScroll = null;
  state.mode = mode;
  $("dashboard-btn").setAttribute("aria-pressed", String(mode === "dashboard"));
  if ($("contacts-btn")) $("contacts-btn").setAttribute("aria-pressed", String(mode === "contacts"));
  $("chart-tip").hidden = true;
  return ++state.viewRequest;
}

function resetSearch() {
  $("search-form").reset();
  state.drilldown = null;
  $("clear-search-btn").hidden = true;
}

function goDashboard() {
  resetSearch();
  state.selectedConv = null;
  selectConversationRow(state.selectedConv);
  loadDashboard();
}

async function loadDashboard() {
  const scrollTop = state.dashboardData && state.mode === "dashboard" ? $("content-scroll").scrollTop : 0;
  const request = setMode("dashboard");
  $("pane-title").textContent = "活动概览";
  $("pane-meta").textContent = "";
  $("pane-header-actions").replaceChildren();
  $("content-scroll").innerHTML = '<div class="empty-hint">正在加载活动看板…</div>';
  const params = new URLSearchParams({platform: state.platform, range: state.dashboardRange,
    exclude_bots: state.excludeBots ? "1" : "0"});
  if (!["hourly", "date-hour"].includes(state.activityTab)) params.set("detail", "summary");
  if (state.dashboardRange === "custom") {
    params.set("since", state.customDates.since);
    params.set("until", state.customDates.until);
  }
  try {
    const data = await apiGet("/api/dashboard?" + params);
    if (request !== state.viewRequest) return;
    if (state.dashboardData?.activity.start_date !== data.activity.start_date ||
        state.dashboardData?.activity.end_date !== data.activity.end_date) state.dateHourPage = 0;
    state.dashboardData = data;
    renderDashboard();
    if (scrollTop) $("content-scroll").scrollTop = scrollTop;
  } catch (err) {
    if (request !== state.viewRequest) return;
    $("content-scroll").innerHTML = '<div class="empty-hint">看板加载失败 <button class="btn" id="retry-dashboard">重试</button></div>';
    $("retry-dashboard").onclick = loadDashboard;
  }
}

function renderDashboard() {
  const d = state.dashboardData, k = d.kpi, a = d.activity;
  const period = ({all: "全部历史", "12m": "近 12 个月", custom: a.start_date + " 至 " + a.end_date})[state.dashboardRange] || state.dashboardRange + " 年";
  $("pane-meta").textContent = a.start_date + " 至 " + a.end_date;
  const metrics = [
    ["累计消息数", compact(k.total_messages), "全历史 " + count(k.total_messages) + " 条 · 飞书 " + count(k.feishu_messages) + " · 钉钉 " + count(k.dingtalk_messages)],
    ["单日消息峰值", count(k.peak_day_count), k.peak_day_date || "所选时段暂无消息"],
    ["媒体归档体积", formatSize(k.media_bytes), "全历史已下载 " + count(k.media_downloaded) + " / " + count(k.media_total)],
    ["最长连续天数", k.longest_streak_days + " 天", "全历史最长连续活跃天数"],
    ["当前连续天数", k.current_streak_days + " 天", "截至今天，今天暂无消息时从昨天起算"],
  ];
  const convRows = d.top_conversations.map((c, i) => `
    <button class="rank-row" data-conv="${i}">
      <span class="rank-num">${i + 1}</span><span class="rank-main">
      <span class="rank-title">${platformBadge(c.platform)} <strong>${escapeHtml(c.name)}</strong></span>
      <span class="rank-track"><i style="width:${percent(c.message_count, d.top_conversations[0].message_count)}"></i></span></span>
      <span class="rank-value">${count(c.message_count)}<small>${escapeHtml(shortTime(c.last_message_at))}</small></span>
    </button>`).join("");
  const b = d.platform_breakdown, total = b.feishu.messages + b.dingtalk.messages;
  const unknownType = total - (b.by_chat_type.group || 0) - (b.by_chat_type.p2p || 0);
  const media = Object.fromEntries(d.attachments_by_kind.map(item => [item.kind, item]));
  const pending = d.attachments_by_kind.reduce((n, item) => n + item.pending, 0);
  const senderRows = d.top_senders.map((s, i) => `<button class="sender-chip" data-sender="${i}">${escapeHtml(s.sender_name)} <b>${count(s.count)}</b></button>`).join("");
  const mediaRows = Object.entries({image:"图片", video:"视频", audio:"语音", file:"文件"}).map(([kind,label]) =>
    `<span>${label} <b>${count(media[kind]?.total || 0)}</b></span>`).join("");
  $("content-scroll").innerHTML = `<div class="dashboard-wrap">
    <section class="kpi-strip" aria-label="归档指标">${metrics.map(([label,value,tip]) =>
      `<div class="kpi-cell" tabindex="0" data-tip="${escapeHtml(tip)}"><strong>${value}</strong><span>${label}</span></div>`).join("")}</section>
    <section><div class="section-heading"><h3>精选洞察</h3><small>${period}</small></div>
    <div class="insight-grid"><article class="insight-card"><h4>最活跃会话 <small>Top 6</small></h4>
    <div class="rank-list">${convRows || '<p class="muted">所选时段暂无会话</p>'}</div></article>
    <article class="insight-card distribution"><h4>平台分布</h4>
    <div class="split-bar"><i style="width:${percent(b.feishu.messages,total)}"></i><i style="width:${percent(b.dingtalk.messages,total)}"></i></div>
    <div class="split-labels">${[["feishu","飞书"],["dingtalk","钉钉"]].map(([p,label]) =>
      `<span>${label} <b>${percent(b[p].messages,total)}</b><small>${count(b[p].messages)} 条 · ${count(b[p].conversations)} 个会话</small></span>`).join("")}</div>
    <div class="chat-mix">群聊 ${percent(b.by_chat_type.group || 0,total)} · 私聊 ${percent(b.by_chat_type.p2p || 0,total)}${unknownType ? " · 未标明 " + percent(unknownType,total) : ""}</div>
    <h4>活跃发送人 <small>Top 5</small></h4><div class="sender-list">${senderRows || '<span class="muted">暂无发送人</span>'}</div>
    <h4>附件构成 <small>全历史</small></h4><div class="media-kinds">${mediaRows}</div>
    <div class="download-line"><progress value="${k.media_downloaded}" max="${k.media_total || 1}"></progress>
    <small>已下载 ${count(k.media_downloaded)} / ${count(k.media_total)}</small>
    ${pending ? '<button class="link-btn" id="dashboard-media">去补拉</button>' : ""}</div>
    <small id="extract-line" class="extract-line"></small></article></div></section>
    <section><div class="section-heading activity-heading"><h3>消息活动</h3>
    <select aria-label="活动时间范围" id="dashboard-range"><option value="12m">近 12 个月</option><option value="all">全部历史</option><option value="custom">自选日期</option>
    ${[...new Set([...d.available_years, ...(/^\d{4}$/.test(state.dashboardRange) ? [state.dashboardRange] : [])])].sort().reverse().map(y => `<option value="${y}">${y} 年</option>`).join("")}</select>
    <label class="bot-toggle"><input id="dashboard-bots" type="checkbox" ${state.excludeBots ? "checked" : ""}>排除机器人/通知群</label>
    <div class="activity-tabs" aria-label="消息活动视图">${[["daily","每天"],["weekly","每周"],["monthly","按月对比"],["yearly","按年对比"],["cumulative","累计总量"],["hourly","时段分布"],["date-hour","日期 × 小时"]].map(([tab,label]) =>
      `<button data-tab="${tab}">${label}</button>`).join("")}</div></div>
    ${state.dashboardRange === "custom" ? `<form id="activity-dates" class="activity-dates">
      <label>开始日期 <input type="date" name="since" value="${a.start_date}" required></label>
      <label>结束日期 <input type="date" name="until" value="${a.end_date}" required></label>
      <button class="btn" type="submit">应用</button></form>` : ""}
    <div class="heatmap-card" id="activity-chart"></div>
    <div class="period-breakdown" id="period-breakdown" hidden></div></section></div>`;
  $("dashboard-range").value = state.dashboardRange;
  renderActivity();
  if (state.periodBreakdown) renderPeriodBreakdown(state.periodBreakdown);
  loadExtractStatusLine();
}

function renderAttachmentHits(hits, query) {
  if (!hits || !hits.length) return "";
  return `<div class="att-hits">${hits.map(h => {
    const kindLabel = h.kind === "image" ? "图片文字" : "文件内容";
    const fname = h.file_name || (h.local_path ? h.local_path.split("/").pop() : `附件 #${h.id}`);
    return `<div class="att-hit">
      <span class="att-hit-kind">${kindLabel}</span>
      <strong class="att-hit-name">${escapeHtml(fname)}</strong>
      <span class="att-hit-snippet">${highlightText(h.snippet || "", query)}</span>
      <button type="button" class="link-btn" data-att-text="${h.id}">查看全文</button>
    </div>`;
  }).join("")}</div>`;
}

async function openAttachmentTextDialog(attId) {
  const dlg = $("text-dialog");
  if (!dlg) return;
  try {
    const data = await apiGet(`/api/attachment/text?id=${encodeURIComponent(attId)}`);
    const fname = data.file_name || (data.local_path ? data.local_path.split("/").pop() : `附件 #${data.id}`);
    $("text-dialog-title").textContent = fname;
    $("text-dialog-kind").textContent = data.kind === "image" ? "图片文字" : "文件内容";
    $("text-dialog-body").innerHTML = highlightText(data.text || "（无识别文本）", state.searchQuery || "");
    const openLink = $("text-dialog-open");
    if (data.local_path) {
      openLink.href = mediaUrl(data.local_path);
      openLink.hidden = false;
    } else {
      openLink.hidden = true;
    }
    $("text-dialog-copy").onclick = async () => {
      try {
        await navigator.clipboard.writeText(data.text || "");
        showToast("已复制到剪贴板");
      } catch {
        showToast("复制失败，请手动选择文本");
      }
    };
    $("text-dialog-close").onclick = () => dlg.close();
    if (!dlg.open) dlg.showModal();
  } catch (err) {
    showToast(`读取附件全文失败: ${err.message}`);
  }
}

async function loadExtractStatusLine() {
  const el = $("extract-line");
  if (!el) return;
  try {
    const st = await apiGet("/api/extract/status");
    const t = st.total || {};
    const processed = (t.done || 0) + (t.empty || 0) + (t.skipped || 0) + (t.failed || 0);
    if (t.eligible) {
      el.textContent = `文字识别 已处理 ${count(processed)} / ${count(t.eligible)} · 可检索 ${count(t.done || 0)}`;
    }
  } catch (_) {}
}

function renderActivity() {
  const d = state.dashboardData, a = d.activity;
  $("activity-chart").innerHTML = state.activityTab === "daily" ? renderDailyHeatmap(a)
    : state.activityTab === "date-hour" ? renderDateHours(a)
    : state.activityTab === "hourly" ? renderHourlyChart(a)
    : state.activityTab === "weekly" ? renderWeeklyChart(a)
    : state.activityTab === "monthly" ? renderMonthlyComparison(d)
    : state.activityTab === "yearly" ? renderYearlyComparison(d)
    : renderCumulativeChart(a);
  document.querySelectorAll("[data-tab]").forEach(btn =>
    btn.setAttribute("aria-pressed", String(btn.dataset.tab === state.activityTab)));
  $("chart-tip").hidden = true;
}

function formatSignedCount(n) {
  return (n > 0 ? "+" : n < 0 ? "−" : "") + count(Math.abs(n));
}

function formatDeltaText(stat) {
  if (!stat || stat.pct === null || stat.pct === undefined) {
    return stat && stat.delta > 0 ? `+${count(stat.delta)} 条` : "无上期数据";
  }
  const sign = stat.pct > 0 ? "+" : "";
  return `${sign}${stat.pct.toFixed(1)}% (${formatSignedCount(stat.delta)})`;
}

function renderDeltaPill(stat, compactMode = false) {
  if (!stat || stat.pct === null || stat.pct === undefined) {
    return `<span class="delta-pill flat">—</span>${!compactMode && stat && stat.delta > 0 ? `<small class="delta-sub">+${count(stat.delta)}</small>` : ""}`;
  }
  const cls = stat.pct > 0 ? "up" : stat.pct < 0 ? "down" : "flat";
  const arrow = stat.pct > 0 ? "▲ " : stat.pct < 0 ? "▼ " : "";
  const sign = stat.pct > 0 ? "+" : "";
  const sub = compactMode ? "" : `<small class="delta-sub">${formatSignedCount(stat.delta)}</small>`;
  return `<span class="delta-pill ${cls}">${arrow}${sign}${stat.pct.toFixed(1)}%</span>${sub}`;
}

function renderMonthlyComparison(d) {
  const cmp = d.comparisons;
  if (!cmp || !cmp.monthly.length) return '<p class="muted">所选时段暂无月度数据</p>';
  const months = cmp.monthly;
  const cur = cmp.summary.current_month;
  const lfm = cmp.summary.last_full_month;
  const avgMonthly = Math.round(months.reduce((s, m) => s + m.total, 0) / months.length);
  const peak = months.reduce((best, m) => (m.total > best.total ? m : best), months[0]);

  const cards = `<div class="cmp-summary-grid">
    <div class="cmp-card">
      <div class="cmp-card-head">
        <span>本月至今 · ${cur.month}</span>
        ${cur.is_partial ? `<span class="cmp-tag">1–${cur.cutoff_day}日同口径</span>` : '<span class="cmp-tag">完整月</span>'}
      </div>
      <strong class="cmp-card-val">${count(cur.total)}</strong>
      <div class="cmp-card-deltas">
        <span><small>环比</small>${renderDeltaPill(cur.mom, true)}</span>
        <span><small>同比</small>${renderDeltaPill(cur.yoy, true)}</span>
      </div>
    </div>
    <div class="cmp-card">
      <div class="cmp-card-head">
        <span>上月完整 · ${lfm.month}</span>
        <span class="cmp-tag">完整月</span>
      </div>
      <strong class="cmp-card-val">${count(lfm.total)}</strong>
      <div class="cmp-card-deltas">
        <span><small>环比</small>${renderDeltaPill(lfm.mom, true)}</span>
        <span><small>同比</small>${renderDeltaPill(lfm.yoy, true)}</span>
      </div>
    </div>
    <div class="cmp-card">
      <div class="cmp-card-head">
        <span>所选时段月均</span>
        <span class="cmp-tag">共 ${months.length} 个月</span>
      </div>
      <strong class="cmp-card-val">${count(avgMonthly)}</strong>
      <div class="cmp-card-foot">峰值 <b>${peak.month}</b> · ${count(peak.total)} 条</div>
    </div>
  </div>`;

  // Stacked monthly bar chart with YoY ghost comparison bar
  const maxVal = Math.max(1, ...months.map(m => Math.max(m.total, m.yoy.prev_total || 0)));
  const chartH = 160, topPad = 14, bottomPad = 24, leftPad = 44, plotH = chartH - topPad - bottomPad;
  const step = Math.max(36, Math.min(60, Math.floor(760 / Math.max(1, months.length))));
  const svgW = leftPad + months.length * step + 12;

  const gridLines = [1, 0.5, 0].map(ratio => {
    const y = (topPad + plotH * (1 - ratio)).toFixed(1);
    const val = Math.round(maxVal * ratio);
    return `<line x1="${leftPad}" y1="${y}" x2="${svgW - 8}" y2="${y}" class="cmp-grid"/>
      <text x="${leftPad - 6}" y="${Number(y) + 3.5}" class="cmp-axis-text" text-anchor="end">${val ? compact(val) : "0"}</text>`;
  }).join("");

  const labelEvery = months.length > 24 ? Math.ceil(months.length / 12) : months.length > 15 ? 2 : 1;
  const barGroups = months.map((m, i) => {
    const gx = leftPad + i * step;
    const barW = Math.min(20, Math.floor(step * 0.44));
    const ghostW = Math.max(6, Math.floor(barW * 0.58));
    const center = gx + step / 2;
    const prevVal = m.yoy.prev_total || 0;
    const prevH = prevVal ? Math.max(2, plotH * prevVal / maxVal) : 0;
    const totalH = m.total ? Math.max(2, plotH * m.total / maxVal) : 0;
    const fsH = m.total ? totalH * (m.feishu / m.total) : 0;
    const dtH = totalH - fsH;
    const baseY = topPad + plotH;
    const bx = center - barW / 2 + (prevVal ? ghostW * 0.25 : 0);
    const px = bx - ghostW - 2;
    const showLabel = i % labelEvery === 0 || i === months.length - 1;
    const shortLabel = m.month.endsWith("-01") || i === 0 ? m.month.slice(2) : Number(m.month.slice(5)) + "月";
    const sameTag = m.is_partial ? ` (1–${m.cutoff_day}日同口径)` : "";
    const tip = `${m.month}${sameTag} · ${count(m.total)} 条\n飞书 ${count(m.feishu)} · 钉钉 ${count(m.dingtalk)}\n环比：${formatDeltaText(m.mom)}\n同比：${formatDeltaText(m.yoy)}\n日均 ${m.daily_avg} 条 · 活跃 ${m.active_days} 天`;
    return `<g class="cmp-bar-group" data-period-start="${m.start_date}" data-period-end="${m.end_date}" tabindex="0" role="button" aria-label="${tip}" data-tip="${tip}">
      <rect x="${gx}" y="${topPad}" width="${step}" height="${plotH + bottomPad}" fill="transparent"/>
      ${prevH ? `<rect class="cmp-bar-yoy" x="${px.toFixed(1)}" y="${(baseY - prevH).toFixed(1)}" width="${ghostW}" height="${prevH.toFixed(1)}" rx="2.5"/>` : ""}
      ${dtH > 0 ? `<rect class="cmp-bar-dt" x="${bx.toFixed(1)}" y="${(baseY - dtH).toFixed(1)}" width="${barW}" height="${dtH.toFixed(1)}" rx="2"/>` : ""}
      ${fsH > 0 ? `<rect class="cmp-bar-fs" x="${bx.toFixed(1)}" y="${(baseY - totalH).toFixed(1)}" width="${barW}" height="${fsH.toFixed(1)}" rx="2"/>` : ""}
      ${m.is_partial && totalH ? `<rect class="cmp-bar-partial" x="${bx.toFixed(1)}" y="${(baseY - totalH).toFixed(1)}" width="${barW}" height="${totalH.toFixed(1)}" rx="2"/>` : ""}
      ${showLabel ? `<text x="${center.toFixed(1)}" y="${chartH - 6}" class="cmp-axis-text" text-anchor="middle">${shortLabel}</text>` : ""}
    </g>`;
  }).join("");

  const maxRow = Math.max(1, ...months.map(m => m.total));
  const tableRows = [...months].reverse().map(m => {
    const fsW = (m.feishu / maxRow * 100).toFixed(1);
    const dtW = (m.dingtalk / maxRow * 100).toFixed(1);
    return `<tr class="cmp-row" data-period-start="${m.start_date}" data-period-end="${m.end_date}" tabindex="0">
      <td class="cmp-period-cell"><strong>${m.month}</strong>${m.is_partial ? `<span class="cmp-mini-tag" title="截至 ${m.end_date}，环比与同比均按 1–${m.cutoff_day} 日同口径计算">MTD</span>` : ""}</td>
      <td class="cmp-total-cell"><div class="cmp-total-num">${count(m.total)}</div>
        <div class="cmp-micro-bar"><i class="fs" style="width:${fsW}%"></i><i class="dt" style="width:${dtW}%"></i></div></td>
      <td class="cmp-split-cell"><span>${count(m.feishu)}</span><span class="muted"> / </span><span>${count(m.dingtalk)}</span></td>
      <td class="cmp-num-cell">${m.daily_avg}</td>
      <td class="cmp-delta-cell">${renderDeltaPill(m.mom)}</td>
      <td class="cmp-delta-cell">${renderDeltaPill(m.yoy)}</td>
    </tr>`;
  }).join("");

  return `${cards}
    <div class="cmp-chart-head">
      <div><b>月度消息趋势与去年同期对比</b><small>点击柱子或表格行，先看当月对话人与会话拆解，再逐个下钻明细</small></div>
      <div class="cmp-legend">
        <span><i class="swatch fs"></i>飞书</span>
        <span><i class="swatch dt"></i>钉钉</span>
        <span><i class="swatch yoy"></i>去年同期</span>
      </div>
    </div>
    <div class="chart-overflow">
      <svg class="cmp-svg" viewBox="0 0 ${svgW} ${chartH}" style="min-width:${Math.min(svgW, 560)}px" aria-label="月度消息对比图">
        ${gridLines}${barGroups}
      </svg>
    </div>
    <div class="cmp-table-wrap">
      <table class="cmp-table" aria-label="月度环比与同比明细">
        <thead><tr>
          <th>月份</th><th>总消息数</th><th>飞书 / 钉钉</th><th>日均</th><th>环比 (较上月)</th><th>同比 (较去年同月)</th>
        </tr></thead>
        <tbody>${tableRows}</tbody>
      </table>
    </div>`;
}

function renderYearlyComparison(d) {
  const cmp = d.comparisons;
  if (!cmp || !cmp.yearly.length) return '<p class="muted">暂无年度归档数据</p>';
  const years = cmp.yearly;
  const cur = cmp.summary.current_year || years.at(-1);
  const peak = years.reduce((best, y) => (y.total > best.total ? y : best), years[0]);
  const allTotal = years.reduce((s, y) => s + y.total, 0);
  const prevFull = cur.yoy?.prev_full_total || 0;
  const vsPrevFullPct = prevFull > 0 ? Math.min(100, (cur.total / prevFull * 100)) : 0;

  const cards = `<div class="cmp-summary-grid">
    <div class="cmp-card">
      <div class="cmp-card-head">
        <span>${cur.year} 年至今</span>
        ${cur.is_partial ? `<span class="cmp-tag">截至 ${cur.as_of.slice(5)} 同口径</span>` : '<span class="cmp-tag">全年</span>'}
      </div>
      <strong class="cmp-card-val">${count(cur.total)}</strong>
      <div class="cmp-card-deltas">
        <span><small>${cur.is_partial ? "同期同比" : "年度同比"}</small>${renderDeltaPill(cur.yoy, true)}</span>
      </div>
      ${cur.is_partial && prevFull > 0 ? `<div class="cmp-ytd-bar" title="对比去年全年 ${count(prevFull)} 条">
        <div class="cmp-ytd-track"><i style="width:${vsPrevFullPct.toFixed(1)}%"></i></div>
        <small>达去年全年 ${(cur.total / prevFull * 100).toFixed(1)}%</small>
      </div>` : ""}
    </div>
    <div class="cmp-card">
      <div class="cmp-card-head">
        <span>历史峰值年份</span>
        <span class="cmp-tag">${peak.year} 年</span>
      </div>
      <strong class="cmp-card-val">${count(peak.total)}</strong>
      <div class="cmp-card-foot">月均 <b>${count(Math.round(peak.monthly_avg))}</b> 条 · 活跃 ${peak.active_days} 天</div>
    </div>
    <div class="cmp-card">
      <div class="cmp-card-head">
        <span>归档跨度</span>
        <span class="cmp-tag">${years[0].year} – ${years.at(-1).year}</span>
      </div>
      <strong class="cmp-card-val">${years.length} 年</strong>
      <div class="cmp-card-foot">累计 <b>${count(allTotal)}</b> 条消息</div>
    </div>
  </div>`;

  // Multi-year 1-12 month overlay chart (up to 3 most recent active years)
  const overlayYears = [...years].filter(y => y.total > 0).slice(-3).reverse();
  const colors = ["#3370ff", "#14b8a6", "#94a3b8"];
  const maxMonthVal = Math.max(1, ...overlayYears.flatMap(y => y.months));
  const svgW = 740, svgH = 178, topPad = 14, bottomPad = 26, leftPad = 46, rightPad = 16;
  const plotW = svgW - leftPad - rightPad, plotH = svgH - topPad - bottomPad;
  const xOf = mIdx => leftPad + (plotW * mIdx / 11);
  const yOf = val => topPad + plotH * (1 - val / maxMonthVal);

  const gridLines = [1, 0.5, 0].map(ratio => {
    const y = (topPad + plotH * (1 - ratio)).toFixed(1);
    const val = Math.round(maxMonthVal * ratio);
    return `<line x1="${leftPad}" y1="${y}" x2="${svgW - rightPad}" y2="${y}" class="cmp-grid"/>
      <text x="${leftPad - 6}" y="${Number(y) + 3.5}" class="cmp-axis-text" text-anchor="end">${val ? compact(val) : "0"}</text>`;
  }).join("");

  const currentMonthLimit = Number(cmp.as_of.slice(5, 7));
  const seriesSvg = overlayYears.map((yr, idx) => {
    const color = colors[idx];
    const limit = yr.is_partial ? currentMonthLimit : 12;
    const pts = yr.months.slice(0, limit).map((v, mIdx) => [xOf(mIdx), yOf(v)]);
    if (!pts.length) return "";
    const linePath = pts.map(([x, y], i) => `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
    const areaPath = idx === 0 && pts.length > 1
      ? `<path d="${linePath} L${pts.at(-1)[0].toFixed(1)},${(topPad + plotH).toFixed(1)} L${pts[0][0].toFixed(1)},${(topPad + plotH).toFixed(1)} Z" fill="url(#yoy-area)"/>`
      : "";
    const dash = idx === 2 ? ' stroke-dasharray="4 3"' : "";
    const width = idx === 0 ? 2.4 : idx === 1 ? 1.8 : 1.4;
    const dots = pts.map(([x, y], mIdx) =>
      `<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${idx === 0 ? 3.2 : 2.3}" fill="${color}" class="cmp-dot" ${yr.is_partial && mIdx === limit - 1 ? 'stroke="var(--surface)" stroke-width="1.5"' : ""}/>`
    ).join("");
    return `${areaPath}<path d="${linePath}" fill="none" stroke="${color}" stroke-width="${width}"${dash} stroke-linejoin="round" stroke-linecap="round"/>${dots}`;
  }).join("");

  const monthHitCols = Array.from({length: 12}, (_, mIdx) => {
    const cx = xOf(mIdx);
    const colW = plotW / 11;
    const lines = [`${mIdx + 1}月 跨年同期对比`];
    overlayYears.forEach((yr, idx) => {
      if (yr.is_partial && mIdx + 1 > currentMonthLimit) return;
      const val = yr.months[mIdx];
      let suffix = "";
      if (idx === 0 && overlayYears[1]) {
        const prev = overlayYears[1].months[mIdx];
        if (prev > 0) {
          const pct = ((val - prev) / prev * 100).toFixed(1);
          suffix = ` (${val >= prev ? "+" : ""}${pct}%)`;
        }
      }
      lines.push(`${yr.year}年：${count(val)} 条${suffix}`);
    });
    const tip = lines.join("\n");
    return `<g data-tip="${tip}" tabindex="0">
      <rect x="${(cx - colW / 2).toFixed(1)}" y="${topPad}" width="${colW.toFixed(1)}" height="${plotH + bottomPad}" fill="transparent"/>
      <text x="${cx.toFixed(1)}" y="${svgH - 7}" class="cmp-axis-text" text-anchor="middle">${mIdx + 1}月</text>
    </g>`;
  }).join("");

  const legendHtml = overlayYears.map((yr, idx) =>
    `<span><i class="swatch" style="background:${colors[idx]}"></i>${yr.year} 年${yr.is_partial ? " (至今)" : ""}</span>`
  ).join("");

  const maxYearTotal = Math.max(1, ...years.map(y => y.total));
  const tableRows = [...years].reverse().map(y => {
    const fsW = (y.feishu / maxYearTotal * 100).toFixed(1);
    const dtW = (y.dingtalk / maxYearTotal * 100).toFixed(1);
    const yoyTip = y.is_partial && y.yoy.prev_full_total
      ? `去年同期 (01-01 至 ${y.as_of.slice(5)})：${count(y.yoy.prev_total)} 条\n去年全年：${count(y.yoy.prev_full_total)} 条`
      : "";
    return `<tr class="cmp-row" data-period-start="${y.start_date}" data-period-end="${y.end_date}" tabindex="0">
      <td class="cmp-period-cell"><strong>${y.year} 年</strong>${y.is_partial ? '<span class="cmp-mini-tag" title="本年同比按截至今日同口径计算">YTD</span>' : ""}</td>
      <td class="cmp-total-cell"><div class="cmp-total-num">${count(y.total)}</div>
        <div class="cmp-micro-bar"><i class="fs" style="width:${fsW}%"></i><i class="dt" style="width:${dtW}%"></i></div></td>
      <td class="cmp-split-cell"><span>${count(y.feishu)}</span><span class="muted"> / </span><span>${count(y.dingtalk)}</span></td>
      <td class="cmp-num-cell">${y.active_days} 天</td>
      <td class="cmp-num-cell">${count(Math.round(y.monthly_avg))}</td>
      <td class="cmp-delta-cell" ${yoyTip ? `data-tip="${yoyTip}"` : ""}>${renderDeltaPill(y.yoy)}</td>
    </tr>`;
  }).join("");

  return `${cards}
    <div class="cmp-chart-head">
      <div><b>1–12 月跨年同期趋势对比</b><small>近 ${overlayYears.length} 年同月走势叠加 · 悬停查看各年同期数值</small></div>
      <div class="cmp-legend">${legendHtml}</div>
    </div>
    <div class="chart-overflow">
      <svg class="cmp-svg" viewBox="0 0 ${svgW} ${svgH}" style="min-width:520px" aria-label="1至12月跨年同期趋势图">
        <defs><linearGradient id="yoy-area" x2="0" y2="1">
          <stop offset="0%" stop-color="#3370ff" stop-opacity=".20"/>
          <stop offset="100%" stop-color="#3370ff" stop-opacity="0"/>
        </linearGradient></defs>
        ${gridLines}${seriesSvg}${monthHitCols}
      </svg>
    </div>
    <div class="cmp-table-wrap">
      <table class="cmp-table" aria-label="年度同比明细">
        <thead><tr>
          <th>年份</th><th>总消息数</th><th>飞书 / 钉钉</th><th>活跃天数</th><th>月均</th><th>年度同比</th>
        </tr></thead>
        <tbody>${tableRows}</tbody>
      </table>
    </div>`;
}

const dateHourPageSize = 14;
function renderDateHours(a) {
  const end = a.daily.length - state.dateHourPage * dateHourPageSize;
  const start = Math.max(0, end - dateHourPageSize);
  const days = a.daily.slice(start, end).reverse();
  const headings = a.hourly.map(h => `<th scope="col">${String(h.hour).padStart(2, "0")}</th>`).join("");
  const rows = days.map(d => {
    const counts = a.date_hours[d.date] || {};
    const cells = a.hourly.map(({hour}) => {
      const [fs, dt] = counts[hour] || [0, 0];
      const total = fs + dt;
      const hh = String(hour).padStart(2, "0");
      const tip = `${d.date} ${hh}:00–${hh}:59 · ${count(total)} 条\n飞书 ${count(fs)} · 钉钉 ${count(dt)}`;
      if (!total) return `<td><span class="hm-cell lv-0" data-tip="${tip}" aria-label="${tip}">·</span></td>`;
      const level = total >= 100 ? 4 : total >= 30 ? 3 : total >= 10 ? 2 : 1;
      return `<td><button class="hm-cell lv-${level}" data-day="${d.date}" data-hour="${hh}"
        data-tip="${tip}" aria-label="${tip}">${count(total)}</button></td>`;
    }).join("");
    return `<tr><th scope="row">${d.date}</th>${cells}<td class="day-total">${count(d.total)}</td></tr>`;
  }).join("");
  const peak = a.peak_hour;
  const hh = peak && String(peak.hour).padStart(2, "0");
  return `<div class="hour-summary"><b>日期 × 小时</b><small>北京时间</small>
    ${peak ? `<button class="link-btn" data-day="${peak.date}" data-hour="${hh}">所选范围高峰 · ${peak.date} ${hh}:00–${hh}:59 · ${count(peak.total)} 条</button>`
      : '<small>所选日期暂无消息</small>'}</div>
    <div class="chart-overflow"><table class="date-hours" aria-label="每天各小时消息数"><thead><tr><th scope="col">日期</th>
    ${headings}<th scope="col">合计</th></tr></thead><tbody>${rows}</tbody></table></div>
    ${a.daily.length > dateHourPageSize ? `<div class="date-hour-pages"><button class="btn" data-hour-page="1" ${start === 0 ? "disabled" : ""}>更早日期</button>
    <span>${days.at(-1).date} 至 ${days[0].date}</span>
    <button class="btn" data-hour-page="-1" ${state.dateHourPage === 0 ? "disabled" : ""}>较新日期</button></div>` : ""}`;
}

function renderHourlyChart(a) {
  const total = a.cumulative.at(-1).total;
  const max = Math.max(...a.hourly.map(h => h.total));
  const label = hour => String(hour).padStart(2, "0") + ":00";
  const peaks = a.hourly.filter(h => h.total === max).map(h => label(h.hour));
  const bars = a.hourly.map(h => {
    const tip = `${label(h.hour)}–${label(h.hour + 1)} · ${count(h.total)} 条消息\n飞书 ${count(h.feishu)} · 钉钉 ${count(h.dingtalk)}`;
    return `<div class="hour-column" tabindex="0" data-tip="${tip}" aria-label="${tip}">
      <span class="hour-track"><i style="height:${100 * h.total / (max || 1)}%"></i></span>
      <small>${String(h.hour).padStart(2, "0")}</small></div>`;
  }).join("");
  return `<div class="hour-summary"><b>共 ${count(total)} 条消息</b><small>${total
    ? `高峰 ${peaks.join("、")} · 每小时 ${count(max)} 条` : "所选日期暂无消息"}</small></div>
    <div class="chart-overflow"><div class="hour-bars" aria-label="按归档时间统计的每小时消息数">${bars}</div></div>`;
}

function renderDailyHeatmap(a) {
  const offset = weekday(a.start_date), cols = a.weekly.length;
  const cells = [], labels = [];
  // Prefer the first full month when its label would overlap a partial first week.
  const firstMonthStart = a.daily.findIndex(d => d.date.endsWith("-01"));
  const showFirst = firstMonthStart < 0 || Math.floor((firstMonthStart + offset) / 7) >= 3;
  let lastLabel = -4;
  for (let index = 0; index < cols * 7; index++) {
    const d = a.daily[index - offset], col = Math.floor(index / 7);
    if (!d) {
      cells.push('<span class="hm-cell outside"></span>');
      continue;
    }
    const day = d.date;
    if (((day === a.start_date && showFirst) || day.endsWith("-01")) && col - lastLabel >= 3 && col < cols - 1) {
      labels.push(`<span style="grid-column:${col+1}">${cols > 55 && day.slice(5,7) === "01" ? day.slice(0,4) + "年" : Number(day.slice(5,7)) + "月"}</span>`);
      lastLabel = col;
    }
    const level = d.total ? a.thresholds.filter(n => d.total >= n).length : 0;
    const tip = `${day} · ${count(d.total)} 条消息\n飞书 ${count(d.feishu)} · 钉钉 ${count(d.dingtalk)}`;
    cells.push(`<button class="hm-cell lv-${level}" data-tip="${tip}" aria-label="${tip}"
      ${d.total ? `data-day="${day}"` : 'tabindex="-1" aria-disabled="true"'}></button>`);
  }
  return `<div class="chart-overflow"><div class="heat-layout" style="--cols:${cols};min-width:${Math.max(570,cols*10+20)}px">
    <div class="weekdays"><span>一</span><span>三</span><span>五</span><span>日</span></div>
    <div class="heatmap-grid">${cells.join("")}</div>
    <div class="month-labels">${labels.join("")}</div></div></div>
    <div class="heat-legend">少 ${[0,1,2,3,4].map(n=>`<i class="hm-cell lv-${n}"></i>`).join("")} 多</div>`;
}

function chartFrame(a, graphic) {
  return `<div class="chart-overflow">${graphic}</div><div class="chart-dates"><span>${a.start_date}</span><span>${a.end_date}</span></div>`;
}

function renderWeeklyChart(a) {
  const max = Math.max(1, ...a.weekly.map(w => w.total));
  const bars = a.weekly.map((w, i) => {
    const height = 116 * w.total / max;
    const level = w.total ? Math.ceil(height / 29) : 0;
    const since = w.week_start < a.start_date ? a.start_date : w.week_start;
    const until = w.week_end > a.end_date ? a.end_date : w.week_end;
    const tip = `${since} 至 ${until} · ${count(w.total)} 条消息`;
    return `<g data-week="${i}" tabindex="0" role="button" aria-label="${tip}" data-tip="${tip}">
      <rect x="${i*14}" width="14" height="120" fill="transparent"/>
      <rect class="lv-${level}" x="${i*14+2}" y="${119-height}" width="10" height="${Math.max(1,height)}" rx="2"/></g>`;
  }).join("");
  return chartFrame(a, `<svg class="activity-svg" viewBox="0 0 ${a.weekly.length*14} 120" preserveAspectRatio="none" aria-label="每周消息数">${bars}</svg>`);
}

function renderCumulativeChart(a) {
  const series = a.cumulative, max = series.at(-1).total || 1;
  const points = series.map((d,i) => [720*i/Math.max(1, series.length-1), 118-114*d.total/max]);
  let path = `M ${points[0].join(" ")}`;
  for (let i = 1; i < points.length; i++) {
    const [x,y] = points[i], [prevX,prevY] = points[i-1], mid = (prevX+x)/2;
    path += ` C${mid},${prevY} ${mid},${y} ${x},${y}`;
  }
  return chartFrame(a, `<svg id="cumulative-svg" class="activity-svg" viewBox="0 0 720 120" preserveAspectRatio="none" aria-label="累计消息数 ${count(series.at(-1).total)}">
    <defs><linearGradient id="area-blue" x2="0" y2="1"><stop stop-color="var(--line)" stop-opacity=".4"/><stop offset="1" stop-color="var(--line)" stop-opacity=".03"/></linearGradient></defs>
    <path d="${path} V120 H0 Z" fill="url(#area-blue)"/><path d="${path}" fill="none" stroke="var(--line)" stroke-width="2" vector-effect="non-scaling-stroke"/>
    <g id="crosshair" visibility="hidden"><path d="M0 0 V120" stroke="var(--muted)" stroke-dasharray="3 3"/><circle r="3" fill="var(--line)"/></g></svg>`);
}

function showChartTip(target, x, y) {
  const tip = $("chart-tip"), svg = target.closest("#cumulative-svg");
  if (svg) {
    const rect = svg.getBoundingClientRect(), series = state.dashboardData.activity.cumulative;
    const index = Math.max(0,Math.min(series.length-1,Math.round((x-rect.left)/rect.width*(series.length-1))));
    const d = series[index], hair = $("crosshair");
    hair.setAttribute("visibility","visible");
    hair.setAttribute("transform", `translate(${720*index/Math.max(1, series.length-1)} 0)`);
    hair.querySelector("circle").setAttribute("cy",118-114*d.total/(series.at(-1).total || 1));
    tip.textContent = d.date + " · 累计 " + count(d.total) + " 条消息";
  } else {
    const text = target.closest("[data-tip]")?.dataset.tip;
    if (!text) return hideChartTip();
    tip.textContent = text;
  }
  tip.hidden = false;
  tip.style.left = Math.max(4, Math.min(innerWidth-tip.offsetWidth-6, x+12)) + "px";
  tip.style.top = Math.max(4, Math.min(innerHeight-tip.offsetHeight-6, y+16)) + "px";
}

function hideChartTip() {
  $("chart-tip").hidden = true;
  $("crosshair")?.setAttribute("visibility","hidden");
}

function drillSearch(since, until, sender = "", hour = null, extra = {}) {
  resetSearch();
  state.drilldown = {
    sender,
    hour,
    excludeBots: state.excludeBots,
    conversationId: extra.conversationId || "",
    platform: extra.platform || "",
    title: extra.title || "",
    fromDashboard: Boolean(extra.fromDashboard),
  };
  $("sender-filter").value = sender;
  $("since-filter").value = since;
  $("until-filter").value = until;
  runGlobalSearch();
}

function formatBreakdownLabel(since, until, hour = null) {
  if (since === until) {
    return hour != null ? `${since} ${String(hour).padStart(2, "0")}:00` : since;
  }
  if (since.slice(0, 7) === until.slice(0, 7) && since.endsWith("-01")) {
    return since.slice(0, 7);
  }
  if (since.endsWith("-01-01") && until.endsWith("-12-31") && since.slice(0, 4) === until.slice(0, 4)) {
    return `${since.slice(0, 4)} 年`;
  }
  return `${since} 至 ${until}`;
}

async function openPeriodBreakdown(since, until, hour = null) {
  const box = $("period-breakdown");
  if (!box) {
    drillSearch(since, until, "", hour);
    return;
  }
  const label = formatBreakdownLabel(since, until, hour);
  box.hidden = false;
  box.innerHTML = `<div class="bd-head"><div><strong>${escapeHtml(label)} 对话拆解</strong> <span class="muted">加载中…</span></div>
    <button type="button" class="btn small-btn" id="close-period-breakdown">收起</button></div>`;
  box.scrollIntoView({ behavior: "smooth", block: "nearest" });

  const params = new URLSearchParams({
    since,
    until,
    platform: state.platform,
    exclude_bots: state.excludeBots ? "1" : "0",
  });
  if (hour != null) params.set("hour", String(hour));
  const reqId = ++state.breakdownReq;
  try {
    const data = await apiGet(`/api/dashboard/breakdown?${params}`);
    if (reqId !== state.breakdownReq || state.mode !== "dashboard") return;
    data.label = label;
    state.periodBreakdown = data;
    renderPeriodBreakdown(data);
  } catch (err) {
    if (reqId !== state.breakdownReq) return;
    box.innerHTML = `<div class="bd-head"><strong>${escapeHtml(label)} 拆解失败</strong>
      <button type="button" class="btn small-btn" id="close-period-breakdown">收起</button></div>
      <p class="muted">${escapeHtml(err.message)}</p>`;
  }
}

function renderPeriodBreakdown(bd) {
  const box = $("period-breakdown");
  if (!box || !bd) return;
  box.hidden = false;
  const people = bd.people || [];
  const convs = bd.conversations || [];
  const maxP = people.length ? Math.max(1, people[0].messages) : 1;
  const maxC = convs.length ? Math.max(1, convs[0].messages) : 1;

  const peopleHtml = people.length
    ? `<div class="rank-list">${people.map((p, idx) => {
        const plats = (p.platforms || []).map(pl => platformBadge(pl)).join("");
        const subParts = [];
        if (p.p2p_messages > 0) subParts.push(`私聊 ${count(p.p2p_messages)}`);
        if (p.group_messages > 0) subParts.push(`群内 ${count(p.group_messages)}`);
        if (p.role) subParts.push(p.role);
        return `<div class="bd-row">
          <button type="button" class="rank-row bd-main-btn" data-bd-person="${idx}" title="点击查看 ${escapeHtml(bd.label)} 与 ${escapeHtml(p.name)} 的对话明细">
            <span class="rank-num">${idx + 1}</span>
            <span class="rank-main">
              <span class="rank-title">${plats}<strong>${escapeHtml(p.name)}</strong>${p.p2p_messages > 0 ? '<span class="badge type">私聊</span>' : ""}</span>
              <span class="rank-track"><i style="width:${percent(p.messages, maxP)}"></i></span>
            </span>
            <span class="rank-value">${count(p.messages)} 条<small>${escapeHtml(subParts.join(" · "))}</small></span>
          </button>
          <button type="button" class="link-btn bd-profile-btn" data-bd-profile="${escapeHtml(p.key)}" title="查看 TA 的完整对接人画像">画像</button>
        </div>`;
      }).join("")}</div>`
    : '<p class="muted">该时段暂无活跃对话人</p>';

  const convsHtml = convs.length
    ? `<div class="rank-list">${convs.map((c, idx) => `
        <button type="button" class="rank-row" data-bd-conv="${idx}" title="点击查看 ${escapeHtml(bd.label)} 该会话的消息明细">
          <span class="rank-num">${idx + 1}</span>
          <span class="rank-main">
            <span class="rank-title">${platformBadge(c.platform)} <strong>${escapeHtml(c.name)}</strong> <span class="badge type">${typeLabel(c.chat_type)}</span></span>
            <span class="rank-track"><i style="width:${percent(c.messages, maxC)}"></i></span>
          </span>
          <span class="rank-value">${count(c.messages)} 条<small>${c.participants ? `${count(c.participants)} 人参与` : ""}</small></span>
        </button>`).join("")}</div>`
    : '<p class="muted">该时段暂无活跃会话</p>';

  box.innerHTML = `
    <div class="bd-head">
      <div class="bd-title-wrap">
        <strong>${escapeHtml(bd.label)} 对话拆解</strong>
        <span class="bd-summary">共 <b>${count(bd.total_messages)}</b> 条消息（飞书 ${count(bd.feishu_messages)} · 钉钉 ${count(bd.dingtalk_messages)}） · <b>${count(bd.unique_people)}</b> 位对话人 · <b>${count(bd.unique_conversations)}</b> 个会话</span>
      </div>
      <div class="bd-actions">
        <button type="button" class="btn small-btn" id="bd-view-all">查看该时段全部明细 →</button>
        <button type="button" class="btn small-btn" id="close-period-breakdown">收起</button>
      </div>
    </div>
    <div class="bd-grid">
      <div class="bd-col">
        <h4>主要对话的人 <small>Top ${people.length} · 点击下钻 TA 的当期消息</small></h4>
        ${peopleHtml}
      </div>
      <div class="bd-col">
        <h4>主要活跃会话 <small>Top ${convs.length} · 点击下钻该会话当期消息</small></h4>
        ${convsHtml}
      </div>
    </div>`;
}

function bindDashboard() {
  const content = $("content-scroll");
  $("brand-home").onclick = $("dashboard-btn").onclick = goDashboard;
  $("theme-btn").onclick = () => {
    setTheme(state.theme === "light" ? "dark" : "light");
    localStorage.setItem("chat_archive_theme",state.theme);
  };
  content.addEventListener("change", ({target}) => {
    if (target.id === "dashboard-range") {
      state.dashboardRange = target.value;
      state.periodBreakdown = null;
      if (target.value === "custom" && !state.customDates) {
        const a = state.dashboardData.activity;
        state.customDates = {since: a.start_date, until: a.end_date};
      }
    }
    else if (target.id === "dashboard-bots") {
      state.excludeBots = target.checked;
      state.periodBreakdown = null;
      localStorage.setItem("chat_archive_exclude_bots", String(target.checked));
    } else return;
    loadDashboard();
  });
  content.addEventListener("input", ({target}) => {
    if (target.form?.id === "activity-dates") target.form.elements.until.setCustomValidity("");
  });
  content.addEventListener("submit", e => {
    if (e.target.id !== "activity-dates") return;
    e.preventDefault();
    const {since, until} = e.target.elements;
    until.setCustomValidity(until.value < since.value ? "结束日期不能早于开始日期" :
      (until.valueAsNumber - since.valueAsNumber) / 86400000 > 36600 ? "请选择 36600 天以内的范围" : "");
    if (!e.target.reportValidity()) return;
    state.customDates = {since: since.value, until: until.value};
    loadDashboard();
  });
  content.addEventListener("click", ({target}) => {
    if (state.mode !== "dashboard") return;
    const el = target.closest("button,[data-week],[data-period-start]");
    if (!el) return;
    const {tab,conv,sender,day,week,hour,hourPage,periodStart,periodEnd} = el.dataset, d = state.dashboardData;
    if (tab) {
      state.activityTab = tab;
      if (["hourly", "date-hour"].includes(tab) && !d.activity.hourly) loadDashboard();
      else renderActivity();
    }
    else if (hourPage !== undefined) {
      state.dateHourPage += Number(hourPage);
      renderActivity();
    }
    else if (conv !== undefined) { resetSearch(); openConversation(d.top_conversations[conv]); }
    else if (sender !== undefined) drillSearch(d.activity.start_date,d.activity.end_date,d.top_senders[sender].sender_name,null,{fromDashboard:true,title:`${d.activity.start_date} 至 ${d.activity.end_date} · ${d.top_senders[sender].sender_name}`});
    else if (el.id === "close-period-breakdown") {
      state.periodBreakdown = null;
      const box = $("period-breakdown");
      if (box) box.hidden = true;
    }
    else if (el.id === "bd-view-all" && state.periodBreakdown) {
      const bd = state.periodBreakdown;
      drillSearch(bd.since, bd.until, "", bd.hour, {
        fromDashboard: true,
        title: `${bd.label} · 全部消息`,
      });
    }
    else if (el.dataset.bdProfile) {
      if (typeof openContactProfile === "function") openContactProfile(el.dataset.bdProfile);
    }
    else if (el.dataset.bdPerson !== undefined && state.periodBreakdown) {
      const bd = state.periodBreakdown;
      const p = bd.people[Number(el.dataset.bdPerson)];
      if (p) {
        drillSearch(bd.since, bd.until, p.search_name, bd.hour, {
          fromDashboard: true,
          title: `${bd.label} · ${p.name}`,
        });
      }
    }
    else if (el.dataset.bdConv !== undefined && state.periodBreakdown) {
      const bd = state.periodBreakdown;
      const c = bd.conversations[Number(el.dataset.bdConv)];
      if (c) {
        drillSearch(bd.since, bd.until, "", bd.hour, {
          conversationId: c.conversation_id,
          platform: c.platform,
          fromDashboard: true,
          title: `${bd.label} · ${c.name}`,
        });
      }
    }
    else if (day) openPeriodBreakdown(day, day, hour != null ? Number(hour) : null);
    else if (periodStart && periodEnd) openPeriodBreakdown(periodStart, periodEnd);
    else if (week !== undefined) {
      const w = d.activity.weekly[week];
      openPeriodBreakdown(
        w.week_start < d.activity.start_date ? d.activity.start_date : w.week_start,
        w.week_end > d.activity.end_date ? d.activity.end_date : w.week_end
      );
    } else if (el.id === "dashboard-media" && !$("sync-media-btn").disabled) triggerSyncMedia();
  });
  content.addEventListener("keydown", e => {
    if (e.target.matches("[data-week],[data-period-start]") && ["Enter"," "].includes(e.key)) {
      e.preventDefault(); e.target.dispatchEvent(new MouseEvent("click",{bubbles:true}));
    }
  });
  content.addEventListener("pointermove", e => {
    if (state.mode === "dashboard") showChartTip(e.target,e.clientX,e.clientY);
  });
  content.addEventListener("focusin", e => {
    if (!e.target.matches("[data-tip]")) return;
    const r = e.target.getBoundingClientRect();
    showChartTip(e.target,r.left,r.bottom);
  });
  for (const event of ["pointerleave","focusout","scroll"]) content.addEventListener(event,hideChartTip);
}

function bindEvents() {
  const list = $("conv-list");
  list.addEventListener("click", ({target}) => {
    if (target.closest("[data-more]")) return void loadConversationPage();
    const row = target.closest(".conv-item");
    if (!row) return;
    const conv = state.conversations.find(c => c.platform === row.dataset.platform && c.conversation_id === row.dataset.cid);
    if (conv) openConversation(conv);
  });
  list.addEventListener("scroll", () => {
    if (list.scrollHeight - list.scrollTop - list.clientHeight < 160) loadConversationPage();
  }, {passive: true});

  $("conv-filter").addEventListener("input", (e) => {
    state.convQuery = e.target.value.trim();
    loadConversations();
  });

  $("platform-pills").querySelectorAll(".pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      $("platform-pills").querySelectorAll(".pill").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.platform = btn.dataset.platform;
      renderLabels();
      if (state.mode === "dashboard") loadDashboard();
      loadConversations();
    });
  });

  $("type-pills").querySelectorAll(".pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      $("type-pills").querySelectorAll(".pill").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.chatType = btn.dataset.type;
      loadConversations();
    });
  });

  $("label-filter").addEventListener("change", loadConversations);
  $("non-empty-only").addEventListener("change", (e) => {
    state.nonEmptyOnly = e.target.checked;
    loadConversations();
  });

  $("search-form").addEventListener("submit", e => { state.drilldown = null; runGlobalSearch(e); });
  $("clear-search-btn").addEventListener("click", () => {
    resetSearch();
    if (state.selectedConv) openConversation(state.selectedConv);
    else goDashboard();
  });

  $("content-scroll").addEventListener("click", (e) => {
    const attBtn = e.target.closest("[data-att-text]");
    if (attBtn) {
      e.stopPropagation();
      openAttachmentTextDialog(attBtn.dataset.attText);
    }
  });
  $("sync-btn").addEventListener("click", () => triggerSync({ platform: "all" }));
  $("sync-menu-btn").addEventListener("click", (e) => {
    e.stopPropagation();
    toggleSyncMenu();
  });
  $("sync-menu").addEventListener("click", (e) => {
    const item = e.target.closest(".sync-menu-item");
    if (!item) return;
    if (item.dataset.syncScope === "current") {
      triggerSync({ scope: "current" });
    } else if (item.dataset.syncPlatform) {
      triggerSync({ platform: item.dataset.syncPlatform });
    }
  });
  document.addEventListener("click", (e) => {
    if (!e.target.closest("#sync-split")) closeSyncMenu();
  });
  $("sync-media-btn").addEventListener("click", triggerSyncMedia);
  $("export-btn").addEventListener("click", triggerExport);

  bindImageZoom();
  $("lightbox-backdrop").addEventListener("click", closeLightbox);
  $("lightbox-close").addEventListener("click", closeLightbox);
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeSyncMenu();
    if ($("lightbox").hidden) return;
    if (e.key === "Escape") closeLightbox();
    if (e.key === "Tab") {
      const controls = $("lightbox").querySelectorAll("button:not(:disabled), a[href]");
      const first = controls[0], last = controls[controls.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    }
    if (e.key === "+" || e.key === "=") scaleImage(imageScale * 1.5);
    if (e.key === "-") scaleImage(imageScale / 1.5);
    if (e.key === "Tab") {
      const controls = $("lightbox").querySelectorAll("button:not(:disabled), a[href]");
      const first = controls[0], last = controls[controls.length - 1];
      if (document.activeElement === (e.shiftKey ? first : last)) {
        e.preventDefault();
        (e.shiftKey ? last : first).focus();
      }
    }
  });
}

setTheme(state.theme);
bindDashboard();
bindEvents();
loadLabels().catch(() => {});
loadDashboard();
loadStats();
loadConversations();
