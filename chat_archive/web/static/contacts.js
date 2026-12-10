/* Contact directory and persona profile views */

const contactState = {
  view: "list", // "list" | "profile"
  q: "",
  platform: "all",
  scope: "direct", // "direct" | "group_other" | "all"
  sort: "messages",
  items: [],
  scopeCounts: { direct: 0, group_other: 0, all: 0 },
  suggestions: [],
  suggestionsOpen: false,
  profileKey: "",
  profileRange: "all",
  profileScope: "direct",
  profileHeatYear: "12m",
  profileData: null,
};

function formatTenure(days) {
  const n = Number(days || 0);
  if (!n) return "—";
  if (n < 60) return `${n} 天`;
  const years = Math.floor(n / 365);
  const months = Math.floor((n % 365) / 30);
  if (years > 0 && months > 0) return `${years} 年 ${months} 个月`;
  if (years > 0) return `${years} 年`;
  return `${months} 个月`;
}

function formatMedianMinutes(stat) {
  if (!stat || stat.samples < 5 || stat.median_min === null || stat.median_min === undefined) {
    return "样本不足";
  }
  const m = Number(stat.median_min);
  if (m < 1) return "< 1 分钟";
  if (m < 60) return `${Math.round(m)} 分钟`;
  return `${(m / 60).toFixed(1)} 小时`;
}

function renderAvatarHtml(name, avatarPath, sizeClass = "") {
  const initials = (name || "?").slice(0, 2);
  const img = avatarPath
    ? `<img loading="lazy" decoding="async" src="${escapeHtml(mediaUrl(avatarPath))}" alt="" onerror="this.remove()">`
    : "";
  return `<div class="avatar ${sizeClass}" aria-hidden="true">${escapeHtml(initials)}${img}</div>`;
}

async function openContacts() {
  resetSearch();
  state.selectedConv = null;
  selectConversationRow(null);
  contactState.view = "list";
  const req = setMode("contacts");
  $("pane-title").textContent = "对接人画像";
  $("pane-meta").textContent = "加载对接人列表中...";
  $("pane-header-actions").innerHTML = "";
  $("content-scroll").innerHTML = '<div class="empty-hint">正在加载对接人列表…</div>';
  await loadContactsList(req);
}

async function loadContactsList(reqOverride = null) {
  const req = reqOverride || state.viewRequest;
  const params = new URLSearchParams({
    q: contactState.q,
    platform: contactState.platform,
    scope: contactState.scope,
    sort: contactState.sort,
  });
  try {
    const [listRes, sugRes] = await Promise.all([
      apiGet("/api/contacts?" + params),
      apiGet("/api/contacts/suggestions").catch(() => ({ items: [] })),
    ]);
    if (state.viewRequest !== req || state.mode !== "contacts") return;
    contactState.items = listRes.items || [];
    contactState.scopeCounts = listRes.counts || {
      direct: contactState.scope === "direct" ? contactState.items.length : 0,
      group_other: contactState.scope === "group_other" ? contactState.items.length : 0,
      all: contactState.items.length,
    };
    contactState.suggestions = sugRes.items || [];
    renderContactsList();
  } catch (err) {
    if (state.viewRequest !== req) return;
    $("content-scroll").innerHTML = `<div class="empty-hint">加载对接人失败: ${escapeHtml(err.message)} <button class="btn" id="retry-contacts">重试</button></div>`;
    $("retry-contacts").onclick = () => loadContactsList();
  }
}

function renderContactsList() {
  const items = contactState.items;
  const sugs = contactState.suggestions;
  const sc = contactState.scopeCounts || { direct: 0, group_other: 0, all: 0 };
  $("pane-title").textContent = "对接人画像";
  if (contactState.scope === "direct") {
    $("pane-meta").textContent = `共 ${count(sc.direct)} 位与我互动的对接人 · 另有 ${count(sc.group_other)} 位仅群内发言`;
  } else if (contactState.scope === "group_other") {
    $("pane-meta").textContent = `共 ${count(sc.group_other)} 位仅群内发言成员（与我无直接对话来回）`;
  } else {
    $("pane-meta").textContent = `共 ${count(sc.all)} 位共同会话活跃成员（与我互动 ${count(sc.direct)} · 群内其他 ${count(sc.group_other)}）`;
  }
  $("pane-header-actions").innerHTML = "";

  const sugBanner = sugs.length
    ? `<section class="contact-sug-box">
        <button type="button" class="contact-sug-toggle" id="contact-sug-toggle" aria-expanded="${contactState.suggestionsOpen}">
          <span>发现 <b>${sugs.length}</b> 组可能是跨平台同一人</span>
          <span class="muted">${contactState.suggestionsOpen ? "收起 ▲" : "展开查看 ▼"}</span>
        </button>
        <div class="contact-sug-list" id="contact-sug-list" ${contactState.suggestionsOpen ? "" : "hidden"}>
          ${sugs.map((s, idx) => {
            const chips = s.identities
              .map(i => `<span class="identity-chip">${platformBadge(i.platform)} ${escapeHtml(i.name)} <small>${count(i.messages)}</small></span>`)
              .join('<span class="muted">+</span>');
            return `<div class="contact-sug-row">
              <div class="contact-sug-idents">${chips}</div>
              <button type="button" class="btn primary small-btn" data-merge-sug="${idx}">合并为同一人</button>
            </div>`;
          }).join("")}
        </div>
      </section>`
    : "";

  const cardsHtml = items.length
    ? `<div class="contact-grid">${items.map(c => {
        const sub = [c.role, c.org].filter(Boolean).join(" · ");
        const tagsHtml = (c.tags || []).slice(0, 4).map(t => `<span class="contact-tag">${escapeHtml(t)}</span>`).join("");
        const platsHtml = (c.platforms || []).map(p => platformBadge(p)).join("");
        const lastShort = c.last_at ? c.last_at.slice(5, 10) : "—";
        const msgMeta = contactState.scope === "direct"
          ? `<span>互动 <b>${count(c.direct_messages)}</b>${c.group_other_messages > 0 ? ` <small class="muted">/ 共${count(c.messages)}</small>` : ""}</span>`
          : contactState.scope === "group_other"
            ? `<span>群内发言 <b>${count(c.messages)}</b></span>`
            : (c.has_direct
                ? `<span>互动 <b>${count(c.direct_messages)}</b> <small class="muted">/ 共${count(c.messages)}</small></span>`
                : `<span>群内发言 <b>${count(c.messages)}</b></span>`);
        return `<article class="contact-card" data-open-contact="${escapeHtml(c.key)}" tabindex="0" role="button">
          <div class="contact-card-top">
            ${renderAvatarHtml(c.name, c.avatar_path, "contact-avatar")}
            <div class="contact-card-head">
              <div class="contact-card-name"><strong>${escapeHtml(c.name)}</strong>${platsHtml}${c.has_p2p ? '<span class="badge type">私聊</span>' : ""}</div>
              ${sub ? `<div class="contact-card-sub">${escapeHtml(sub)}</div>` : ""}
              ${tagsHtml ? `<div class="contact-tags">${tagsHtml}</div>` : ""}
            </div>
          </div>
          <div class="contact-card-meta">
            ${msgMeta}
            <span>最近 ${escapeHtml(lastShort)}</span>
            <span>${count(c.conversations)} 个会话</span>
          </div>
        </article>`;
      }).join("")}</div>`
    : `<div class="empty-hint">${contactState.scope === "direct" ? "没有匹配的互动对接人，可切换到「群内其他」或「全部」查看" : "没有匹配的成员"}</div>`;

  const scopePills = [
    ["direct", "与我互动", sc.direct, "有私聊来回、群内互相引用/@或真正有对话来回的对接人"],
    ["group_other", "群内其他", sc.group_other, "仅在共同群里发言、与我无直接对话来回的群成员"],
    ["all", "全部", sc.all, "所有共同会话中的活跃成员"],
  ].map(([val, label, num, tip]) =>
    `<button type="button" class="pill ${contactState.scope === val ? "active" : ""}" data-clist-scope="${val}" title="${escapeHtml(tip)}">${label} <small>${count(num)}</small></button>`
  ).join("");

  $("content-scroll").innerHTML = `<div class="contacts-wrap">
    <div class="contacts-toolbar">
      <div class="pill-row" id="contact-scope-pills" role="tablist" aria-label="关系筛选">
        ${scopePills}
      </div>
      <input type="search" id="contact-search-input" placeholder="搜索姓名、部门、角色或标签..." value="${escapeHtml(contactState.q)}" autocomplete="off" />
      <div class="pill-row" id="contact-plat-pills">
        ${[["all","全部"],["feishu","飞书"],["dingtalk","钉钉"]].map(([p, label]) =>
          `<button type="button" class="pill ${contactState.platform === p ? "active" : ""}" data-cplat="${p}">${label}</button>`
        ).join("")}
      </div>
      <select id="contact-sort-select" aria-label="排序方式">
        <option value="messages" ${contactState.sort === "messages" ? "selected" : ""}>${contactState.scope === "direct" ? "按互动量" : "按发言量"}</option>
        <option value="recent" ${contactState.sort === "recent" ? "selected" : ""}>按最近联系</option>
        <option value="tenure" ${contactState.sort === "tenure" ? "selected" : ""}>按合作时长</option>
      </select>
    </div>
    ${sugBanner}
    ${cardsHtml}
  </div>`;
}

async function openContactProfile(key, range = null, scope = null) {
  if (!key) return;
  contactState.view = "profile";
  if (contactState.profileKey !== key) contactState.profileHeatYear = "12m";
  contactState.profileKey = key;
  if (range) contactState.profileRange = range;
  if (scope) contactState.profileScope = scope;
  const req = setMode("contacts");
  $("pane-title").textContent = "对接人画像";
  $("pane-meta").textContent = "加载画像数据中...";
  $("pane-header-actions").innerHTML = "";
  $("content-scroll").innerHTML = '<div class="empty-hint">正在分析该对接人的历史互动数据…</div>';

  const params = new URLSearchParams({ key, range: contactState.profileRange, scope: contactState.profileScope });
  try {
    let data = await apiGet("/api/contacts/profile?" + params);
    if (state.viewRequest !== req || state.mode !== "contacts") return;
    // If default "direct" scope has 0 messages (e.g. only seen in big groups), auto-fallback to "all"
    if (!scope && contactState.profileScope === "direct" && data.scope_counts && data.scope_counts.direct === 0 && data.scope_counts.all > 0) {
      contactState.profileScope = "all";
      const p2 = new URLSearchParams({ key, range: contactState.profileRange, scope: "all" });
      data = await apiGet("/api/contacts/profile?" + p2);
      if (state.viewRequest !== req || state.mode !== "contacts") return;
    }
    contactState.profileKey = data.key;
    contactState.profileData = data;
    renderContactProfile(data);
  } catch (err) {
    if (state.viewRequest !== req) return;
    $("content-scroll").innerHTML = `<div class="empty-hint">加载画像失败: ${escapeHtml(err.message)} <button class="btn" id="back-contacts-err">返回对接人列表</button></div>`;
    $("back-contacts-err").onclick = openContacts;
  }
}

function renderContactMonthlySvg(monthly) {
  if (!monthly || !monthly.length) return '<p class="muted">所选时段暂无月度互动数据</p>';
  const maxVal = Math.max(1, ...monthly.map(m => m.total));
  const chartH = 148, topPad = 12, bottomPad = 24, leftPad = 38, plotH = chartH - topPad - bottomPad;
  const step = Math.max(24, Math.min(48, Math.floor(540 / Math.max(1, monthly.length))));
  const svgW = leftPad + monthly.length * step + 10;

  const gridLines = [1, 0.5, 0].map(ratio => {
    const y = (topPad + plotH * (1 - ratio)).toFixed(1);
    const val = Math.round(maxVal * ratio);
    return `<line x1="${leftPad}" y1="${y}" x2="${svgW - 6}" y2="${y}" class="cmp-grid"/>
      <text x="${leftPad - 5}" y="${Number(y) + 3.5}" class="cmp-axis-text" text-anchor="end">${val ? compact(val) : "0"}</text>`;
  }).join("");

  const labelEvery = monthly.length > 16 ? 3 : monthly.length > 10 ? 2 : 1;
  const bars = monthly.map((m, i) => {
    const gx = leftPad + i * step;
    const barW = Math.min(18, Math.floor(step * 0.55));
    const bx = gx + (step - barW) / 2;
    const totalH = m.total ? Math.max(2, plotH * m.total / maxVal) : 0;
    const fsH = m.total ? totalH * (m.feishu / m.total) : 0;
    const dtH = totalH - fsH;
    const baseY = topPad + plotH;
    const showLabel = i % labelEvery === 0 || i === monthly.length - 1;
    const shortLabel = m.month.endsWith("-01") || i === 0 ? m.month.slice(2) : Number(m.month.slice(5)) + "月";
    const tip = `${m.month} · ${count(m.total)} 条\n飞书 ${count(m.feishu)} · 钉钉 ${count(m.dingtalk)}`;
    return `<g data-tip="${tip}" tabindex="0">
      <rect x="${gx}" y="${topPad}" width="${step}" height="${plotH + bottomPad}" fill="transparent"/>
      ${dtH > 0 ? `<rect class="cmp-bar-dt" x="${bx.toFixed(1)}" y="${(baseY - dtH).toFixed(1)}" width="${barW}" height="${dtH.toFixed(1)}" rx="2"/>` : ""}
      ${fsH > 0 ? `<rect class="cmp-bar-fs" x="${bx.toFixed(1)}" y="${(baseY - totalH).toFixed(1)}" width="${barW}" height="${fsH.toFixed(1)}" rx="2"/>` : ""}
      ${showLabel ? `<text x="${(gx + step / 2).toFixed(1)}" y="${chartH - 6}" class="cmp-axis-text" text-anchor="middle">${shortLabel}</text>` : ""}
    </g>`;
  }).join("");

  return `<div class="chart-overflow"><svg class="cmp-svg" viewBox="0 0 ${svgW} ${chartH}" style="min-width:${Math.min(svgW, 420)}px" aria-label="月度互动趋势">${gridLines}${bars}</svg></div>`;
}

function renderRhythmHeatmap(rhythm) {
  const mat = rhythm.matrix || [];
  const allVals = mat.flat().filter(v => v > 0).sort((a, b) => a - b);
  const q = p => allVals.length ? allVals[Math.min(allVals.length - 1, Math.floor(allVals.length * p))] : 0;
  const th = [q(0.25), q(0.5), q(0.75), q(0.9)];
  const wdNames = ["一", "二", "三", "四", "五", "六", "日"];

  const rowsHtml = wdNames.map((wd, rIdx) => {
    const row = mat[rIdx] || Array(24).fill(0);
    const cells = row.map((v, hr) => {
      const lv = v ? Math.max(1, th.filter(t => v >= t).length) : 0;
      const hh = String(hr).padStart(2, "0");
      const tip = `周${wd} ${hh}:00–${hh}:59 · ${count(v)} 条`;
      return `<span class="hm-cell lv-${lv}" data-tip="${tip}"></span>`;
    }).join("");
    return `<div class="rhythm-row"><span class="rhythm-wd">${wd}</span>${cells}</div>`;
  }).join("");

  const hourAxis = `<div class="rhythm-hours"><span></span>${[0, 3, 6, 9, 12, 15, 18, 21].map(h =>
    `<span style="grid-column:${h + 2} / span 3">${String(h).padStart(2, "0")}</span>`
  ).join("")}</div>`;

  const top3 = (rhythm.top3_hours || []).map(h => `${String(h).padStart(2, "0")}:00`).join(" / ") || "暂无";
  const onlineSpan = (rhythm.typical_first_hour !== null && rhythm.typical_last_hour !== null)
    ? `通常 ${String(rhythm.typical_first_hour).padStart(2, "0")}:00 上线 · ${String(rhythm.typical_last_hour).padStart(2, "0")}:00 下线`
    : "作息样本不足";

  return `<div class="rhythm-chips">
      <span class="contact-tag">最佳联系：${escapeHtml(top3)}</span>
      <span class="contact-tag">晚间占比 ${(rhythm.evening_ratio * 100).toFixed(1)}%</span>
      <span class="contact-tag">周末占比 ${(rhythm.weekend_ratio * 100).toFixed(1)}%</span>
      <span class="contact-tag">${escapeHtml(onlineSpan)}</span>
    </div>
    <div class="rhythm-grid">${rowsHtml}${hourAxis}</div>`;
}

function renderContactCalendarHeatmap(p) {
  const dailyMap = p.daily_counts || {};
  const allDays = Object.keys(dailyMap).sort();
  if (!allDays.length) return "";

  const years = [...new Set(allDays.map(d => d.slice(0, 4)))].sort().reverse();
  let mode = contactState.profileHeatYear || "12m";
  if (mode !== "12m" && !years.includes(mode)) mode = "12m";

  const today = new Date();
  const fmt = dt => `${dt.getFullYear()}-${String(dt.getMonth() + 1).padStart(2, "0")}-${String(dt.getDate()).padStart(2, "0")}`;
  let startDt, endDt;
  if (mode === "12m") {
    endDt = new Date(today.getFullYear(), today.getMonth(), today.getDate());
    startDt = new Date(endDt);
    startDt.setDate(startDt.getDate() - 364);
    // Align start to Monday
    const back = (startDt.getDay() + 6) % 7;
    startDt.setDate(startDt.getDate() - back);
  } else {
    const y = Number(mode);
    startDt = new Date(y, 0, 1);
    endDt = new Date(y, 11, 31);
  }

  const days = [];
  const positive = [];
  let activeDays = 0, peakDay = "", peakCount = 0, longestStreak = 0, curStreak = 0;
  for (let cur = new Date(startDt); cur <= endDt; cur.setDate(cur.getDate() + 1)) {
    const iso = fmt(cur);
    const pair = dailyMap[iso] || [0, 0];
    const total = pair[0] + pair[1];
    days.push({ date: iso, fs: pair[0], dt: pair[1], total });
    if (total > 0) {
      positive.push(total);
      activeDays++;
      curStreak++;
      if (curStreak > longestStreak) longestStreak = curStreak;
      if (total > peakCount) { peakCount = total; peakDay = iso; }
    } else {
      curStreak = 0;
    }
  }

  positive.sort((a, b) => a - b);
  const th = [0.25, 0.5, 0.75, 0.9].map(q => positive.length ? positive[Math.min(positive.length - 1, Math.ceil(positive.length * q) - 1)] : 0);

  const offset = (startDt.getDay() + 6) % 7; // Mon=0..Sun=6
  const cols = Math.ceil((days.length + offset) / 7);
  const cells = [];
  const labels = [];
  let lastLabel = -4;
  for (let idx = 0; idx < cols * 7; idx++) {
    const d = days[idx - offset];
    const col = Math.floor(idx / 7);
    if (!d) {
      cells.push('<span class="hm-cell outside"></span>');
      continue;
    }
    if ((idx === offset || d.date.endsWith("-01")) && col - lastLabel >= 3 && col < cols - 1) {
      const mNum = Number(d.date.slice(5, 7));
      labels.push(`<span style="grid-column:${col + 1}">${mNum === 1 ? d.date.slice(0, 4) + "年" : mNum + "月"}</span>`);
      lastLabel = col;
    }
    const lv = d.total ? Math.max(1, th.filter(t => d.total >= t).length) : 0;
    const tip = `${d.date} · ${count(d.total)} 条消息\n飞书 ${count(d.fs)} · 钉钉 ${count(d.dt)}`;
    cells.push(d.total
      ? `<button type="button" class="hm-cell lv-${lv}" data-cday="${d.date}" data-tip="${tip}" aria-label="${tip}"></button>`
      : `<span class="hm-cell lv-0" data-tip="${tip}"></span>`
    );
  }

  const yearTabs = [
    `<button type="button" class="pill small ${mode === "12m" ? "active" : ""}" data-cheat-year="12m">近12月</button>`,
    ...years.slice(0, 5).map(y =>
      `<button type="button" class="pill small ${mode === y ? "active" : ""}" data-cheat-year="${y}">${y}</button>`
    ),
  ].join("");

  return `<section class="insight-card contact-cal-card" id="contact-cal-card">
    <div class="contact-cal-head">
      <div class="contact-cal-title">
        <h4>沟通日历</h4>
        <small>活跃 <b>${activeDays}</b> 天 · 最长连续 <b>${longestStreak}</b> 天${peakCount ? ` · 峰值 ${peakDay} (${count(peakCount)} 条)` : ""}</small>
      </div>
      <div class="contact-cal-controls">
        <div class="pill-row">${yearTabs}</div>
        <div class="heat-legend compact-legend">少 ${[0,1,2,3,4].map(n => `<i class="hm-cell lv-${n}"></i>`).join("")} 多</div>
      </div>
    </div>
    <div class="chart-overflow">
      <div class="contact-cal-layout" style="--cols:${cols}">
        <div class="weekdays"><span>一</span><span>三</span><span>五</span><span>日</span></div>
        <div class="heatmap-grid contact-cal-grid">${cells.join("")}</div>
        <div class="month-labels">${labels.join("")}</div>
      </div>
    </div>
  </section>`;
}

function renderAiAnalysisCard(p) {
  const notice = '<p id="ai-data-notice" class="muted ai-empty-hint"><strong>数据外发提示</strong>　点击分析会将联系人姓名、会话名称、互动统计和最多 160 条聊天摘录发送到配置的 AI 服务（默认 OpenAI）。分析结果保存在本地。</p>';
  const rec = p.analysis;
  const r = rec && rec.result ? rec.result : null;
  if (!r || !r.summary) {
    return `<section class="insight-card ai-card" id="ai-analysis-card">
      <div class="ai-card-head">
        <div>
          <h4>AI 智能分析 <small>沟通内容构成 · 核心议题 · 性格画像 · 对接攻略</small></h4>
        </div>
        <button type="button" class="btn primary" id="run-ai-analysis" aria-describedby="ai-data-notice">✨ 生成 AI 分析</button>
      </div>
      ${notice}
    </section>`;
  }

  const mixColors = ["#4285f4", "#14b8a6", "#f59e0b", "#8b5cf6", "#ec4899", "#64748b", "#0ea5e9"];
  const mix = Array.isArray(r.content_mix) ? r.content_mix : [];
  const mixTotal = mix.reduce((s, m) => s + (Number(m.pct) || 0), 0) || 100;
  const mixBar = mix.length
    ? `<div class="ai-mix-section">
        <div class="ai-sub-title">沟通内容构成</div>
        <div class="split-bar ai-mix-bar">${mix.map((m, i) =>
          `<i style="width:${(Number(m.pct) / mixTotal * 100).toFixed(1)}%;background:${mixColors[i % mixColors.length]}" title="${escapeHtml(m.category)} ${m.pct}%"></i>`
        ).join("")}</div>
        <div class="ai-mix-list">${mix.map((m, i) =>
          `<div class="ai-mix-item">
            <span class="ai-mix-label"><i class="swatch" style="background:${mixColors[i % mixColors.length]}"></i><strong>${escapeHtml(m.category)}</strong> <b>${m.pct}%</b></span>
            ${m.note ? `<small>${escapeHtml(m.note)}</small>` : ""}
          </div>`
        ).join("")}</div>
      </div>`
    : "";

  const pers = r.personality || {};
  const traits = Array.isArray(pers.traits) ? pers.traits : [];
  const persHtml = (traits.length || pers.style_summary)
    ? `<div class="ai-personality-box">
        <div class="ai-sub-title">性格与沟通特质</div>
        ${traits.length ? `<div class="ai-trait-row">${traits.map(t => `<span class="ai-trait-pill">${escapeHtml(t)}</span>`).join("")}</div>` : ""}
        ${pers.style_summary ? `<p class="ai-pers-text">${escapeHtml(pers.style_summary)}</p>` : ""}
        ${pers.working_rhythm ? `<p class="ai-pers-sub">${escapeHtml(pers.working_rhythm)}</p>` : ""}
      </div>`
    : "";

  const topics = Array.isArray(r.topics) ? r.topics : [];
  const topicsHtml = topics.length
    ? `<div class="ai-topics-section">
        <div class="ai-sub-title">主要讨论议题</div>
        <div class="ai-topics-grid">${topics.map(t => {
          const heatCls = t.heat === "核心高频" ? "hot" : t.heat === "阶段专项" ? "mid" : "low";
          const kws = (t.keywords || []).slice(0, 4).map(kw =>
            `<button type="button" class="ai-topic-kw" data-kw-term="${escapeHtml(kw)}">${escapeHtml(kw)}</button>`
          ).join("");
          return `<div class="ai-topic-card">
            <div class="ai-topic-top">
              <strong>${escapeHtml(t.title || "")}</strong>
              <div class="ai-topic-badges">
                ${t.category ? `<span class="contact-tag">${escapeHtml(t.category)}</span>` : ""}
                ${t.heat ? `<span class="ai-heat ${heatCls}">${escapeHtml(t.heat)}</span>` : ""}
              </div>
            </div>
            ${t.period ? `<div class="ai-topic-period">${escapeHtml(t.period)}</div>` : ""}
            <p class="ai-topic-detail">${escapeHtml(t.detail || "")}</p>
            ${kws ? `<div class="ai-topic-kws">${kws}</div>` : ""}
          </div>`;
        }).join("")}</div>
      </div>`
    : "";

  const tips = Array.isArray(r.communication_tips) ? r.communication_tips : [];
  const tipsHtml = (r.recent_focus || tips.length)
    ? `<div class="ai-bottom-grid">
        ${r.recent_focus ? `<div class="ai-callout"><div class="ai-sub-title">近期关注焦点</div><p>${escapeHtml(r.recent_focus)}</p></div>` : ""}
        ${tips.length ? `<div class="ai-callout"><div class="ai-sub-title">对接建议</div><ul>${tips.map(t => `<li>${escapeHtml(t)}</li>`).join("")}</ul></div>` : ""}
      </div>`
    : "";

  return `<section class="insight-card ai-card" id="ai-analysis-card">
    <div class="ai-card-head">
      <div>
        <h4>AI 智能分析 <small>${escapeHtml(rec.model)} · 抽样 ${count(rec.sample_count)} 条 · ${escapeHtml(shortTime(rec.created_at))}</small></h4>
      </div>
      <button type="button" class="btn small-btn" id="run-ai-analysis" aria-describedby="ai-data-notice">重新分析</button>
    </div>
    ${notice}
    <p class="ai-summary-lead">${escapeHtml(r.summary)}</p>
    <div class="ai-top-grid">${mixBar}${persHtml}</div>
    ${topicsHtml}
    ${tipsHtml}
  </section>`;
}

function renderContactProfile(p) {
  const ov = p.overview;
  const note = p.note || {};
  const sub = [note.role, note.org].filter(Boolean).join(" · ");
  const tags = note.tags_list || [];
  $("pane-title").textContent = p.name;
  $("pane-meta").textContent = ov.first_at
    ? `首次互动 ${ov.first_at.slice(0, 10)} · 最近 ${ov.last_at.slice(0, 10)}`
    : "对接人画像";
  $("pane-header-actions").innerHTML = "";

  const identChips = (p.identities || []).map(i => `
    <span class="identity-chip">
      ${platformBadge(i.platform)}
      <span>${escapeHtml(i.name)}</span>
      <small>${count(i.messages)}</small>
      ${p.identities.length > 1 ? `<button type="button" class="chip-unmerge" data-unmerge-plat="${escapeHtml(i.platform)}" data-unmerge-sid="${escapeHtml(i.sender_id)}" title="拆分此平台账号">拆分</button>` : ""}
    </span>
  `).join("");

  const kpis = [
    ["TA 的消息", count(ov.messages), `飞书 ${count(ov.feishu)} · 钉钉 ${count(ov.dingtalk)} · 活跃 ${ov.active_days} 天`],
    ["合作时长", formatTenure(ov.tenure_days), `${ov.first_at.slice(0, 10) || "—"} 至 ${ov.last_at.slice(0, 10) || "—"}`],
    ["共同会话", count(ov.conversations), "所选时段内共同参与的会话数"],
    ["TA 回我中位", formatMedianMinutes(p.responsiveness.ta_replies_me), `有效样本 ${p.responsiveness.ta_replies_me.samples} 次`],
    ["我回 TA 中位", formatMedianMinutes(p.responsiveness.me_replies_ta), `有效样本 ${p.responsiveness.me_replies_ta.samples} 次`],
  ];

  // Responsiveness card
  const respRow = (label, stat) => {
    const ok = stat && stat.samples >= 5;
    const w5 = ok && stat.within5_ratio !== null ? (stat.within5_ratio * 100).toFixed(1) : null;
    return `<div class="resp-row">
      <div class="resp-head"><span>${label}</span><b>${formatMedianMinutes(stat)}</b></div>
      <div class="resp-bar-track"><i style="width:${w5 !== null ? w5 : 0}%"></i></div>
      <div class="resp-sub">${ok ? `5 分钟内回复 ${w5}% · P75 ${stat.p75_min} 分钟 · 样本 ${stat.samples}` : `样本不足 (${stat ? stat.samples : 0} 次，需至少 5 次私聊/回复交互)`}</div>
    </div>`;
  };
  const init = p.responsiveness.initiation || { ta_started: 0, me_started: 0 };
  const initTotal = init.ta_started + init.me_started;
  const initHtml = initTotal > 0
    ? `<div class="init-box">
        <div class="resp-head"><span>私聊发起主动性</span><small>共 ${initTotal} 轮对话</small></div>
        <div class="split-bar"><i style="width:${percent(init.ta_started, initTotal)}"></i><i style="width:${percent(init.me_started, initTotal)}"></i></div>
        <div class="split-labels"><span>TA 发起 <b>${percent(init.ta_started, initTotal)}</b> (${init.ta_started})</span><span>我发起 <b>${percent(init.me_started, initTotal)}</b> (${init.me_started})</span></div>
      </div>`
    : '<p class="muted">暂无私聊对话轮次数据</p>';

  // Style card
  const st = p.style;
  const mm = st.media_mix || {};
  const mmTotal = (mm.text || 0) + (mm.image || 0) + (mm.file || 0) + (mm.audio || 0) + (mm.video || 0);
  const mediaColors = { text: "#4285f4", image: "#14b8a6", file: "#f59e0b", audio: "#a855f7", video: "#ec4899" };
  const mediaLabels = { text: "文字", image: "图片", file: "文件", audio: "语音", video: "视频" };
  const mediaSegs = Object.keys(mediaLabels)
    .filter(k => (mm[k] || 0) > 0)
    .map(k => `<i style="width:${(mm[k] / Math.max(1, mmTotal) * 100).toFixed(1)}%;background:${mediaColors[k]}" title="${mediaLabels[k]} ${count(mm[k])}"></i>`)
    .join("");
  const mediaLegend = Object.keys(mediaLabels)
    .map(k => `<span><i class="swatch" style="background:${mediaColors[k]}"></i>${mediaLabels[k]} <b>${count(mm[k] || 0)}</b></span>`)
    .join("");

  // Keywords & catchphrases card
  const kws = p.keywords || [];
  const maxScore = kws.length ? Math.max(...kws.map(k => k.score)) : 1;
  const kwHtml = kws.length
    ? `<div class="kw-cloud">${kws.map(k => {
        const ratio = k.score / (maxScore || 1);
        const tier = ratio >= 0.65 ? "tier-1" : ratio >= 0.35 ? "tier-2" : "tier-3";
        return `<button type="button" class="kw-chip ${tier}" data-kw-term="${escapeHtml(k.term)}" title="出现 ${k.count} 次">${escapeHtml(k.term)} <small>${k.count}</small></button>`;
      }).join("")}</div>`
    : '<p class="muted">暂无显著特征关键词</p>';

  const catchHtml = (p.catchphrases || []).length
    ? `<div class="catch-list">${p.catchphrases.map(c =>
        `<span class="contact-tag">${escapeHtml(c.text)} <b>×${c.count}</b></span>`
      ).join("")}</div>`
    : '<p class="muted">暂无高频短语</p>';

  // Shared conversations card
  const shared = p.shared_conversations || [];
  const maxShared = shared.length ? Math.max(1, shared[0].ta_messages) : 1;
  const sharedHtml = shared.length
    ? `<div class="rank-list">${shared.map((c, idx) => `
        <button type="button" class="rank-row" data-shared-conv="${idx}">
          <span class="rank-num">${idx + 1}</span>
          <span class="rank-main">
            <span class="rank-title">${platformBadge(c.platform)} <strong>${escapeHtml(c.name)}</strong> <span class="badge type">${typeLabel(c.chat_type)}</span></span>
            <span class="rank-track"><i style="width:${percent(c.ta_messages, maxShared)}"></i></span>
          </span>
          <span class="rank-value">TA ${count(c.ta_messages)} / 我 ${count(c.my_messages)}<small>${escapeHtml(shortTime(c.last_at))}</small></span>
        </button>`).join("")}</div>`
    : '<p class="muted">暂无共同会话</p>';

  const sc = p.scope_counts || { all: ov.messages, direct: ov.messages, direct_p2p: 0, direct_group: 0, group_other: 0 };
  const scopeMeta = p.scope === "direct"
    ? `与我直接互动（私聊 ${count(sc.direct_p2p)} + 群内来回交流 ${count(sc.direct_group)}）`
    : p.scope === "group_other"
      ? "仅统计 TA 在群里与我无直接来回的发言（看 TA 其他业务）"
      : "TA 在所有共同会话（私聊 + 全部群聊）的发言全貌";

  $("content-scroll").innerHTML = `<div class="contacts-wrap">
    <div class="contact-profile-nav">
      <button type="button" class="btn" id="back-to-contacts">← 全部对接人</button>
      <div class="contact-scope-bar">
        <div class="pill-row" role="tablist" aria-label="统计口径">
          <button type="button" class="pill ${p.scope === "direct" ? "active" : ""}" data-cscope="direct" title="双向私聊 + 群内互相引用 / @与回复 / 真正有来回的对话（已排除欢迎、点赞等单方撞窗）">与我互动 <small>${count(sc.direct)}</small></button>
          <button type="button" class="pill ${p.scope === "group_other" ? "active" : ""}" data-cscope="group_other" title="群里 TA 与其他人沟通、与我无直接关联的发言">群内其他 <small>${count(sc.group_other)}</small></button>
          <button type="button" class="pill ${p.scope === "all" ? "active" : ""}" data-cscope="all" title="TA 在所有共同会话的全部发言">全部发言 <small>${count(sc.all)}</small></button>
        </div>
        <select id="contact-range-select" aria-label="统计时间范围">
          <option value="all" ${p.range === "all" ? "selected" : ""}>全部历史</option>
          <option value="12m" ${p.range === "12m" ? "selected" : ""}>近 12 个月</option>
          <option value="90d" ${p.range === "90d" ? "selected" : ""}>近 90 天</option>
        </select>
      </div>
    </div>
    <div class="scope-hint-bar">${escapeHtml(scopeMeta)}</div>

    <section class="contact-hero">
      <div class="contact-hero-left">
        ${renderAvatarHtml(p.name, p.avatar_path, "contact-avatar-lg")}
        <div class="contact-hero-info">
          <h2>${escapeHtml(p.name)}</h2>
          ${sub ? `<div class="contact-hero-sub">${escapeHtml(sub)}</div>` : ""}
          <div class="contact-idents-row">${identChips}</div>
          ${tags.length ? `<div class="contact-tags">${tags.map(t => `<span class="contact-tag">${escapeHtml(t)}</span>`).join("")}</div>` : ""}
        </div>
      </div>
      <div class="contact-hero-actions">
        <button type="button" class="btn" id="open-merge-dialog">合并其他账号</button>
        <button type="button" class="btn" id="scroll-contact-note">编辑备注</button>
        <button type="button" class="btn primary" id="search-contact-msgs">搜索 TA 的消息</button>
      </div>
    </section>

    <section class="kpi-strip" aria-label="对接人核心指标">
      ${kpis.map(([label, val, tip]) => `<div class="kpi-cell" tabindex="0" data-tip="${escapeHtml(tip)}"><strong>${escapeHtml(val)}</strong><span>${label}</span></div>`).join("")}
    </section>

    ${renderAiAnalysisCard(p)}

    ${renderContactCalendarHeatmap(p)}

    <div class="insight-grid">
      <article class="insight-card">
        <h4>月度互动趋势 <small>近 24 个月</small></h4>
        ${renderContactMonthlySvg(p.monthly)}
      </article>
      <article class="insight-card">
        <h4>作息热力图 <small>周一至周日 × 24 小时</small></h4>
        ${renderRhythmHeatmap(p.rhythm)}
      </article>
      <article class="insight-card">
        <h4>响应与主动性</h4>
        ${respRow("TA 回复我", p.responsiveness.ta_replies_me)}
        ${respRow("我回复 TA", p.responsiveness.me_replies_ta)}
        ${initHtml}
      </article>
      <article class="insight-card">
        <h4>沟通风格</h4>
        <div class="style-stats">
          <div><span>平均字数</span><strong>${st.avg_chars} 字</strong><small>中位 ${st.median_chars} 字</small></div>
          <div><span>连发习惯</span><strong>${st.avg_burst} 条/轮</strong><small>≥3 连发 ${(st.burst3_ratio * 100).toFixed(1)}%</small></div>
          <div><span>提问占比</span><strong>${(st.question_ratio * 100).toFixed(1)}%</strong><small>含问号或吗/呢</small></div>
        </div>
        <h4 class="sub-h4">媒介偏好</h4>
        <div class="split-bar">${mediaSegs || '<i style="width:100%;background:var(--soft)"></i>'}</div>
        <div class="cmp-legend" style="margin-top:8px">${mediaLegend}</div>
      </article>
      <article class="insight-card">
        <h4>业务关键词 <small>TF-IDF 特征词 · 点击搜索</small></h4>
        ${kwHtml}
        <h4 class="sub-h4">高频口头禅</h4>
        ${catchHtml}
      </article>
      <article class="insight-card">
        <h4>共同会话 <small>Top 10</small></h4>
        ${sharedHtml}
      </article>
    </div>

    <section class="insight-card contact-note-card" id="contact-note-section">
      <h4>对接人备注</h4>
      <form id="contact-note-form" class="contact-note-form">
        <div class="note-fields-grid">
          <label>显示名 <input type="text" name="display_name" value="${escapeHtml(note.display_name || "")}" placeholder="${escapeHtml(p.name)}" /></label>
          <label>角色 / 职位 <input type="text" name="role" value="${escapeHtml(note.role || "")}" placeholder="如：采购负责人 / 产品经理" /></label>
          <label>公司 / 部门 <input type="text" name="org" value="${escapeHtml(note.org || "")}" placeholder="如：示例公司 / 研发部" /></label>
          <label>标签（逗号分隔） <input type="text" name="tags" value="${escapeHtml(note.tags || "")}" placeholder="如：核心接口人, 财务, 决策者" /></label>
        </div>
        <label class="note-textarea-label">备注 <textarea name="note" rows="3" placeholder="记录对接偏好、汇报关系、注意事项等...">${escapeHtml(note.note || "")}</textarea></label>
        <div class="note-form-actions">
          ${note.updated_at ? `<small class="muted">上次保存：${escapeHtml(note.updated_at)}</small>` : "<span></span>"}
          <button type="submit" class="btn primary">保存备注</button>
        </div>
      </form>
    </section>
  </div>`;
}

let mergeAllContacts = [];

async function openMergeContactDialog() {
  const p = contactState.profileData;
  const dlg = $("merge-contact-dialog");
  if (!p || !dlg) return;
  $("merge-dialog-title").textContent = `合并其他账号到「${p.name}」`;
  $("merge-dialog-sub").textContent = "合并后双平台数据将汇总，随时可拆分";
  $("merge-search-input").value = "";
  $("merge-candidate-list").innerHTML = '<div class="empty-hint">加载联系人列表...</div>';
  if (!dlg.open) dlg.showModal();
  $("merge-search-input").focus();

  try {
    const res = await apiGet("/api/contacts?sort=messages&scope=all");
    mergeAllContacts = (res.items || []).filter(c => c.key !== p.key);
    renderMergeCandidates("");
  } catch (err) {
    $("merge-candidate-list").innerHTML = `<div class="empty-hint">加载失败: ${escapeHtml(err.message)}</div>`;
  }
}

function renderMergeCandidates(query) {
  const q = (query || "").trim().toLowerCase();
  const listEl = $("merge-candidate-list");
  if (!listEl) return;
  const matched = q
    ? mergeAllContacts.filter(c => {
        const hay = [c.name, c.role, c.org, ...(c.tags || []), ...(c.identities || []).map(i => i.name + " " + i.sender_id)]
          .join(" ")
          .toLowerCase();
        return hay.includes(q);
      })
    : mergeAllContacts;

  if (!matched.length) {
    listEl.innerHTML = '<div class="empty-hint">没有匹配的账号</div>';
    return;
  }

  listEl.innerHTML = matched.slice(0, 40).map(c => {
    const plats = (c.platforms || []).map(pl => platformBadge(pl)).join("");
    const idNames = (c.identities || []).map(i => i.name).join(" / ");
    return `<div class="merge-cand-row">
      <div class="merge-cand-info">
        ${renderAvatarHtml(c.name, c.avatar_path, "contact-avatar")}
        <div class="merge-cand-meta">
          <div class="merge-cand-name"><strong>${escapeHtml(c.name)}</strong>${plats}</div>
          <small class="muted">${escapeHtml(idNames)} · ${count(c.messages)} 条消息</small>
        </div>
      </div>
      <button type="button" class="btn primary small-btn" data-confirm-merge="${escapeHtml(c.key)}" data-confirm-name="${escapeHtml(c.name)}">合并到此人</button>
    </div>`;
  }).join("");
}

function bindContacts() {
  const btn = $("contacts-btn");
  if (btn) btn.addEventListener("click", openContacts);

  const mergeDlg = $("merge-contact-dialog");
  if (mergeDlg) {
    $("merge-dialog-close").addEventListener("click", () => mergeDlg.close());
    $("merge-search-input").addEventListener("input", (e) => renderMergeCandidates(e.target.value));
    $("merge-candidate-list").addEventListener("click", async (e) => {
      const mBtn = e.target.closest("[data-confirm-merge]");
      if (!mBtn || !contactState.profileData) return;
      const sourceKey = mBtn.dataset.confirmMerge;
      const sourceName = mBtn.dataset.confirmName || sourceKey;
      const targetKey = contactState.profileData.key;
      const targetName = contactState.profileData.name;
      mBtn.disabled = true;
      mBtn.textContent = "合并中...";
      try {
        const { status, data } = await apiPost("/api/contacts/merge", {
          target_key: targetKey,
          source_key: sourceKey,
        });
        if (status >= 400) throw new Error(data.error || `HTTP ${status}`);
        mergeDlg.close();
        showToast(`已将「${sourceName}」合并到「${targetName}」`);
        await openContactProfile(targetKey);
      } catch (err) {
        showToast(`合并失败: ${err.message}`);
        mBtn.disabled = false;
        mBtn.textContent = "合并到此人";
      }
    });
  }

  const content = $("content-scroll");
  let searchDebounce = null;

  content.addEventListener("input", (e) => {
    if (state.mode !== "contacts") return;
    if (e.target.id === "contact-search-input") {
      contactState.q = e.target.value;
      clearTimeout(searchDebounce);
      searchDebounce = setTimeout(() => loadContactsList(), 220);
    }
  });

  content.addEventListener("change", (e) => {
    if (state.mode !== "contacts") return;
    if (e.target.id === "contact-sort-select") {
      contactState.sort = e.target.value;
      loadContactsList();
    } else if (e.target.id === "contact-range-select") {
      openContactProfile(contactState.profileKey, e.target.value);
    }
  });

  content.addEventListener("submit", async (e) => {
    if (state.mode !== "contacts" || e.target.id !== "contact-note-form") return;
    e.preventDefault();
    const fd = new FormData(e.target);
    const body = {
      key: contactState.profileKey,
      display_name: fd.get("display_name") || "",
      role: fd.get("role") || "",
      org: fd.get("org") || "",
      tags: fd.get("tags") || "",
      note: fd.get("note") || "",
    };
    try {
      const { status } = await apiPost("/api/contacts/note", body);
      if (status >= 400) throw new Error(`HTTP ${status}`);
      showToast("已保存");
      await openContactProfile(contactState.profileKey);
    } catch (err) {
      showToast(`保存失败: ${err.message}`);
    }
  });

  // Global delegated click for clickable sender names in messages / search cards + contacts view actions
  content.addEventListener("click", async (e) => {
    const senderTrigger = e.target.closest("[data-contact-key]");
    if (senderTrigger) {
      e.stopPropagation();
      const key = senderTrigger.dataset.contactKey;
      if (key) openContactProfile(key);
      return;
    }

    if (state.mode !== "contacts") return;

    const clistScope = e.target.closest("[data-clist-scope]");
    if (clistScope) {
      contactState.scope = clistScope.dataset.clistScope;
      loadContactsList();
      return;
    }

    const cplat = e.target.closest("[data-cplat]");
    if (cplat) {
      contactState.platform = cplat.dataset.cplat;
      loadContactsList();
      return;
    }

    if (e.target.closest("#contact-sug-toggle")) {
      contactState.suggestionsOpen = !contactState.suggestionsOpen;
      renderContactsList();
      return;
    }

    const mergeSugBtn = e.target.closest("[data-merge-sug]");
    if (mergeSugBtn) {
      const idx = Number(mergeSugBtn.dataset.mergeSug);
      const sug = contactState.suggestions[idx];
      if (!sug || sug.identities.length < 2) return;
      const target = sug.identities[0];
      const targetKey = `${target.platform}:${target.sender_id}`;
      mergeSugBtn.disabled = true;
      try {
        for (let i = 1; i < sug.identities.length; i++) {
          const src = sug.identities[i];
          await apiPost("/api/contacts/merge", {
            target_key: targetKey,
            source_key: src.contact_key || `${src.platform}:${src.sender_id}`,
          });
        }
        showToast(`已合并「${sug.name}」的跨平台账号`);
        await loadContactsList();
      } catch (err) {
        showToast(`合并失败: ${err.message}`);
        mergeSugBtn.disabled = false;
      }
      return;
    }

    const card = e.target.closest("[data-open-contact]");
    if (card) {
      if (contactState.scope === "group_other") {
        openContactProfile(card.dataset.openContact, null, "group_other");
      } else {
        contactState.profileScope = "direct";
        openContactProfile(card.dataset.openContact);
      }
      return;
    }

    const cscope = e.target.closest("[data-cscope]");
    if (cscope) {
      openContactProfile(contactState.profileKey, null, cscope.dataset.cscope);
      return;
    }

    const heatYearBtn = e.target.closest("[data-cheat-year]");
    if (heatYearBtn && contactState.profileData) {
      contactState.profileHeatYear = heatYearBtn.dataset.cheatYear;
      const card = $("contact-cal-card");
      if (card) card.outerHTML = renderContactCalendarHeatmap(contactState.profileData);
      return;
    }

    const cdayBtn = e.target.closest("[data-cday]");
    if (cdayBtn && contactState.profileData) {
      const p = contactState.profileData;
      const searchName = (p.identities && p.identities[0]?.name) || p.name;
      const day = cdayBtn.dataset.cday;
      drillSearch(day, day, searchName);
      return;
    }

    if (e.target.closest("#run-ai-analysis")) {
      const btn = $("run-ai-analysis");
      const p = contactState.profileData;
      if (!btn || !p) return;
      btn.disabled = true;
      btn.textContent = "分析中（约 10–25 秒）…";
      try {
        const { status, data } = await apiPost("/api/contacts/analyze", {
          key: p.key,
          range: p.range,
          scope: p.scope,
        });
        if (status >= 400) throw new Error(data.error || `HTTP ${status}`);
        p.analysis = data.analysis;
        renderContactProfile(p);
        showToast("AI 智能分析已生成并缓存");
      } catch (err) {
        showToast(`AI 分析失败: ${err.message}`);
        btn.disabled = false;
        btn.textContent = "重新分析";
      }
      return;
    }

    if (e.target.closest("#back-to-contacts")) {
      openContacts();
      return;
    }

    if (e.target.closest("#open-merge-dialog")) {
      openMergeContactDialog();
      return;
    }

    if (e.target.closest("#scroll-contact-note")) {
      $("contact-note-section")?.scrollIntoView({ behavior: "smooth" });
      return;
    }

    if (e.target.closest("#search-contact-msgs")) {
      const p = contactState.profileData;
      if (!p) return;
      const searchName = (p.identities && p.identities[0]?.name) || p.name;
      resetSearch();
      $("sender-filter").value = searchName;
      runGlobalSearch();
      return;
    }

    const unmergeBtn = e.target.closest("[data-unmerge-plat]");
    if (unmergeBtn) {
      const plat = unmergeBtn.dataset.unmergePlat;
      const sid = unmergeBtn.dataset.unmergeSid;
      try {
        await apiPost("/api/contacts/unmerge", { platform: plat, sender_id: sid });
        showToast("已拆分该账号");
        await openContacts();
      } catch (err) {
        showToast(`拆分失败: ${err.message}`);
      }
      return;
    }

    const kwBtn = e.target.closest("[data-kw-term]");
    if (kwBtn) {
      const p = contactState.profileData;
      const searchName = (p && p.identities && p.identities[0]?.name) || (p ? p.name : "");
      resetSearch();
      $("global-search").value = kwBtn.dataset.kwTerm;
      $("sender-filter").value = searchName;
      runGlobalSearch();
      return;
    }

    const sharedBtn = e.target.closest("[data-shared-conv]");
    if (sharedBtn && contactState.profileData) {
      const c = contactState.profileData.shared_conversations[Number(sharedBtn.dataset.sharedConv)];
      if (c) {
        openConversation({
          platform: c.platform,
          conversation_id: c.conversation_id,
          name: c.name,
          chat_type: c.chat_type,
          message_count: c.ta_messages,
        });
      }
    }
  });

  content.addEventListener("keydown", (e) => {
    if (state.mode !== "contacts") return;
    if (e.target.matches("[data-open-contact]") && (e.key === "Enter" || e.key === " ")) {
      e.preventDefault();
      openContactProfile(e.target.dataset.openContact);
    }
  });

  content.addEventListener("pointermove", (e) => {
    if (state.mode === "contacts") showChartTip(e.target, e.clientX, e.clientY);
  });
  content.addEventListener("pointerleave", () => {
    if (state.mode === "contacts") hideChartTip();
  });
}

bindContacts();
