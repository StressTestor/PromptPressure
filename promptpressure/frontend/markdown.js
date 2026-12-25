// Small Markdown renderer for model output. It builds DOM nodes and never
// parses HTML, so whatever a model writes stays text.
window.renderMarkdown = (() => {
  "use strict";

  // Groups: code, bold, strike, emphasis, link, bare URL, inline TeX.
  const INLINE = /(`+)([\s\S]*?[^`])\1(?!`)|\*\*(?=\S)([\s\S]*?\S)\*\*|__(?=\S)([\s\S]*?\S)__|~~(?=\S)([\s\S]*?\S)~~|\*(?=[^\s*])([^*]*?[^\s*])\*(?!\*)|(?<![\w])_(?=[^\s_])([^_]*?[^\s_])_(?![\w])|!?\[([^\]]*)\]\(\s*<?([^\s)>]+)>?(?:\s+"[^"]*")?\s*\)|(https?:\/\/[^\s<>()]+[^\s<>().,;:!?'"])|\\\((.+?)\\\)/g;
  const FENCE = /^ {0,3}(`{3,}|~{3,})\s*([^\s`]*)/;
  const HEADING = /^ {0,3}(#{1,6})\s+(.*?)\s*#*$/;
  const RULE = /^ {0,3}([-*_])(?:\s*\1){2,}\s*$/;
  const ITEM = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
  const DIVIDER = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/;

  function el(tag, children) {
    const node = document.createElement(tag);
    if (children !== undefined) node.append(...[].concat(children));
    return node;
  }

  function link(href, label) {
    if (!/^(https?:|mailto:)/i.test(href)) return document.createTextNode(label || href);
    const node = el("a", label || href);
    node.href = href;
    node.target = "_blank";
    node.rel = "noopener noreferrer";
    return node;
  }

  // TeX is shown as source: a typesetter would outweigh the rest of the app.
  function math(tex, block) {
    const node = el("span", tex);
    node.className = block ? "math block" : "math";
    return node;
  }

  function inline(text, depth = 0) {
    const out = [];
    let last = 0;
    if (depth > 6) return [text];
    for (const m of text.matchAll(INLINE)) {
      if (m.index > last) out.push(text.slice(last, m.index));
      last = m.index + m[0].length;
      const strong = m[3] ?? m[4];
      const em = m[6] ?? m[7];
      if (m[2] !== undefined) out.push(el("code", m[2]));
      else if (strong !== undefined) out.push(el("strong", inline(strong, depth + 1)));
      else if (m[5] !== undefined) out.push(el("s", inline(m[5], depth + 1)));
      else if (em !== undefined) out.push(el("em", inline(em, depth + 1)));
      else if (m[9] !== undefined) out.push(link(m[9], m[8]));
      else if (m[10] !== undefined) out.push(link(m[10], m[10]));
      else out.push(math(m[11].trim()));
    }
    if (last < text.length) out.push(text.slice(last));
    return out;
  }

  function lines(text) {
    const out = [];
    text.split("\n").forEach((line, i) => {
      if (i) out.push(el("br"));
      out.push(...inline(line.trim()));
    });
    return out;
  }

  const cells = (row) =>
    row.trim().replace(/^\||\|$/g, "").split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, "|"));

  function codeBlock(code, language) {
    const pre = el("pre", el("code", code));
    const wrap = el("div", pre);
    wrap.className = "code";
    if (language) wrap.dataset.language = language;
    return wrap;
  }

  function list(rows, start) {
    const first = ITEM.exec(rows[start]);
    const base = first[1].length;
    const ordered = /\d/.test(first[2]);
    const node = el(ordered ? "ol" : "ul");
    if (ordered && parseInt(first[2], 10) !== 1) node.start = parseInt(first[2], 10);
    let i = start;
    while (i < rows.length) {
      const item = ITEM.exec(rows[i]);
      if (!item || item[1].length < base || /\d/.test(item[2]) !== ordered) break;
      const width = rows[i].length - item[3].length;
      const body = [item[3]];
      i += 1;
      while (i < rows.length) {
        const row = rows[i];
        const indent = row.length - row.trimStart().length;
        if (!row.trim()) {
          const next = rows[i + 1];
          if (next === undefined || next.length - next.trimStart().length <= base || !next.trim()) break;
          body.push("");
        } else if (indent > base) body.push(row.slice(Math.min(indent, width)));
        else if (ITEM.test(row) || HEADING.test(row) || FENCE.test(row) || RULE.test(row)) break;
        else body.push(row);
        i += 1;
      }
      const li = el("li");
      const tight = body.every((row, n) => n === 0 || ITEM.test(row) || row.trim());
      const children = blocks(body);
      for (const child of children) {
        if (tight && child.tagName === "P") li.append(...child.childNodes);
        else li.append(child);
      }
      node.append(li);
      let next = i;
      while (next < rows.length && !rows[next].trim()) next += 1;
      if (next > i && next < rows.length && ITEM.test(rows[next])) i = next;
    }
    return [node, i];
  }

  function blocks(rows) {
    const out = [];
    let i = 0;
    while (i < rows.length) {
      const row = rows[i];
      if (!row.trim()) { i += 1; continue; }
      const fence = FENCE.exec(row);
      if (fence) {
        const code = [];
        const close = new RegExp(`^ {0,3}\\${fence[1][0]}{${fence[1].length},}\\s*$`);
        i += 1;
        while (i < rows.length && !close.test(rows[i])) code.push(rows[i++]);
        i += 1;
        out.push(codeBlock(code.join("\n"), fence[2]));
        continue;
      }
      const heading = HEADING.exec(row);
      if (heading) {
        // Conversation titles own h2, so a reply's headings start at h3.
        out.push(el(`h${Math.min(6, heading[1].length + 2)}`, inline(heading[2])));
        i += 1;
        continue;
      }
      if (RULE.test(row)) { out.push(el("hr")); i += 1; continue; }
      const tex = /^\s*(\\\[|\$\$)(.*)$/.exec(row);
      if (tex) {
        const close = tex[1] === "$$" ? "$$" : "\\]";
        const body = [];
        let rest = tex[2];
        i += 1;
        while (!rest.includes(close) && i < rows.length) { body.push(rest); rest = rows[i++]; }
        body.push(rest.split(close)[0]);
        out.push(math(body.join("\n").trim(), true));
        continue;
      }
      if (/^\s*>/.test(row)) {
        const quote = [];
        while (i < rows.length && /^\s*>/.test(rows[i])) quote.push(rows[i++].replace(/^\s*> ?/, ""));
        out.push(el("blockquote", blocks(quote)));
        continue;
      }
      if (row.includes("|") && i + 1 < rows.length && rows[i + 1].includes("-") && DIVIDER.test(rows[i + 1])) {
        const head = cells(row);
        const body = [];
        i += 2;
        while (i < rows.length && rows[i].includes("|") && rows[i].trim()) body.push(cells(rows[i++]));
        const table = el("table", [
          el("thead", el("tr", head.map((c) => el("th", inline(c))))),
          el("tbody", body.map((r) => el("tr", head.map((_, n) => el("td", inline(r[n] ?? "")))))),
        ]);
        const wrap = el("div", table);
        wrap.className = "table";
        out.push(wrap);
        continue;
      }
      if (ITEM.test(row)) {
        const [node, next] = list(rows, i);
        out.push(node);
        i = next;
        continue;
      }
      const paragraph = [];
      while (
        i < rows.length && rows[i].trim() && !FENCE.test(rows[i]) && !HEADING.test(rows[i]) &&
        !(paragraph.length && /^\s*(\\\[|\$\$)/.test(rows[i])) &&
        !/^\s*>/.test(rows[i]) && !(paragraph.length && (ITEM.test(rows[i]) || RULE.test(rows[i])))
      ) paragraph.push(rows[i++]);
      out.push(el("p", lines(paragraph.join("\n"))));
    }
    return out;
  }

  return (text) => blocks(String(text).replace(/\r\n?/g, "\n").replace(/\t/g, "    ").split("\n"));
})();
