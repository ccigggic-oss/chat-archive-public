// markdown-it runs locally. Archived content can supply text and links, never HTML.
const messageMarkdown = markdownit({ html: false, breaks: true });
messageMarkdown.validateLink = value => Boolean(safeMessageLink(value));

messageMarkdown.renderer.rules.link_open = (tokens, i, options, env, renderer) => {
  env.inLink = true;
  tokens[i].attrSet("target", "_blank");
  tokens[i].attrSet("rel", "noopener noreferrer");
  return renderer.renderToken(tokens, i, options);
};
messageMarkdown.renderer.rules.link_close = (tokens, i, options, env) => {
  env.inLink = false;
  return "</a>";
};
messageMarkdown.renderer.rules.text = (tokens, i, options, env) => {
  const text = tokens[i].content;
  return env.inLink ? highlightText(text, env.query) : linkedMessageText(text, env.query, env.platform);
};
// Archived media has its own preview. A remote Markdown image is an explicit link.
messageMarkdown.renderer.rules.image = (tokens, i, options, env) => {
  const token = tokens[i];
  const href = safeMessageLink(token.attrGet("src"));
  const attachment = env.imagesByUrl?.get(href);
  if (attachment && !env.inLink) {
    env.renderedImages.add(attachment);
    return imageButton(mediaUrl(attachment.local_path), token.content || "图片");
  }
  const label = highlightText(token.content || "图片", env.query);
  return href && !env.inLink ? `<a href="${escapeHtml(href)}" target="_blank" rel="noopener noreferrer">${label}</a>` : label;
};

// Feishu serializes adjacent bold text runs as **a****b**, including runs ending in a space.
messageMarkdown.inline.ruler.before("emphasis", "feishu_bold_runs", (state, silent) => {
  if (!state.env.feishuPost || !state.src.startsWith("**", state.pos)) return false;
  const runs = /^\*\*([^*`\\\[\]\n]+(?:\*{4}[^*`\\\[\]\n]+)+)\*\*(?!\*)/.exec(state.src.slice(state.pos, state.posMax));
  if (!runs) return false;
  if (!silent) {
    state.push("strong_open", "strong", 1);
    state.push("text", "", 0).content = runs[1].split("****").join("");
    state.push("strong_close", "strong", -1);
  }
  state.pos += runs[0].length;
  return true;
});

function feishuPostBlocks(text) {
  let fence = "", listIndent = 0;
  return text.split("\n").map(line => {
    if (fence) {
      const close = line.trim();
      if (close.length >= fence.length && [...close].every(c => c === fence[0])) fence = "";
      return line;
    }
    const opening = /^ {0,3}(`{3,}|~{3,})/.exec(line);
    if (opening) { fence = opening[1]; return line; }
    if (/^\*\*(?!\*)[^\n]+\*\*\s*$/.test(line) && listIndent) {
      listIndent = 0;
      return "\n" + line;
    }
    const item = /^(\d+[.)] )/.exec(line);
    if (item) listIndent = item[1].length;
    else if (listIndent && /^  [-+*] /.test(line)) return " ".repeat(listIndent - 2) + line;
    else if (/^\S|^\s*$/.test(line)) listIndent = 0;
    return line;
  }).join("\n");
}

function richMessageContent(text, message, query = "", images = {}) {
  if (!text) return "";
  // Plain chat keeps its spacing. Only messages with Markdown syntax need block layout.
  const formatted = /[*`~_]|^ {0,3}(?:#{1,6}(?:\s|$)|>|[-+]\s|\d+[.)]\s|---+\s*$)|\]\(|^\s*\|/m.test(text);
  if (!formatted) return '<div class="msg-content">' + linkedMessageText(text, query, message.platform) + '</div>';
  const feishuPost = message.platform === "feishu" && message.msg_type === "post";
  const source = feishuPost ? feishuPostBlocks(text) : text;
  const env = { platform: message.platform, query, feishuPost, ...images };
  const tokens = messageMarkdown.parse(source, env);
  const hasMarkup = tokens.some(token => token.type === "inline"
    ? token.children.some(t => !["text", "softbreak"].includes(t.type))
    : !["paragraph_open", "paragraph_close"].includes(token.type));
  if (!hasMarkup) return '<div class="msg-content">' + linkedMessageText(text, query, message.platform) + '</div>';
  return '<div class="msg-content rich-text">' +
    messageMarkdown.renderer.render(tokens, messageMarkdown.options, env).trim() + '</div>';
}
