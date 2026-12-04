// Turning agent text into markup: Markdown, inline code, file-path highlighting, entry leads.
// Pure functions: strings in, HTML strings out.

export function renderListBlock(lines, i, maxDepth) {
  var isList = function(l) { return /^\s*([-*+]|\d+[.)])\s+/.test(l); };
  var listIndent = function(l) { return (l.match(/^(\s*)/) || ['', ''])[1].replace(/\t/g, '  ').length; };
  var entries = [];
  for (; i < lines.length; i++) {
    var l = lines[i];
    if (!l || !l.trim()) break;
    if (isList(l)) {
      entries.push({ indent: listIndent(l), ordered: /^\s*\d/.test(l), text: l.replace(/^\s*([-*+]|\d+[.)])\s+/, '') });
    } else if (/^\s{2,}\S/.test(l) && entries.length) {
      entries[entries.length - 1].text += ' ' + l.trim();
    } else {
      break;
    }
  }
  function build(idx, minIndent, depth) {
    var ordered = entries[idx].ordered;
    var tag = ordered ? 'ol' : 'ul';
    var html = '<' + tag + '>';
    while (idx < entries.length) {
      var e = entries[idx];
      if (e.indent < minIndent) break;
      html += '<li>' + renderInline(e.text);
      idx++;
      while (idx < entries.length && entries[idx].indent > e.indent && depth < maxDepth) {
        var sub = build(idx, entries[idx].indent, depth + 1);
        html += sub.html;
        idx = sub.nextIdx;
      }
      html += '</li>';
    }
    return { html: html + '</' + tag + '>', nextIdx: idx };
  }
  return { html: entries.length ? build(0, entries[0].indent, 1).html : '', nextIdx: i };
}

// Markdown Parser for ref files & docs: block-aware + rich inline token highlighting
export function renderMarkdown(md) {
  if (!md || !md.trim()) return '<div class="text-[var(--text-faint)] italic">Empty file</div>';
  var lines = md.replace(/\r\n?/g, '\n').split('\n');
  var out = [], i = 0;
  var isList = function(l) { return /^\s*([-*+]|\d+[.)])\s+/.test(l); };
  var isTable = function(l) { return /^\s*\|.*\|\s*$/.test(l); };
  var isHr = function(l) { return /^\s*(?:---+|\*\*\*+)\s*$/.test(l); };
  var isBlockStart = function(l) {
    return !l || !l.trim() || /^\s*```/.test(l) || /^#{1,6}\s/.test(l) || isList(l) || isTable(l) || /^\s*>/.test(l) || isHr(l);
  };
  var isImplicitHeading = function(idx) {
    var l = lines[idx];
    if (!l || /^\s/.test(l) || isBlockStart(l)) return false;
    var t = l.trim();
    if (t.length < 2 || t.length > 88 || /[.;,!?]$/.test(t)) return false;
    var prevBlank = idx === 0 || !lines[idx - 1].trim();
    var next = lines[idx + 1];
    var nextIsSectionBody = !next || !next.trim() || isList(next) || isTable(next) || /^\s*```/.test(next);
    return prevBlank && nextIsSectionBody;
  };
  while (i < lines.length) {
    var line = lines[i];
    if (!line.trim()) { i++; continue; }
    if (/^\s*```/.test(line)) {
      var lang = (line.match(/^\s*```([A-Za-z0-9_-]*)/) || [])[1] || '';
      var code = [];
      for (i++; i < lines.length && !/^\s*```/.test(lines[i]); i++) code.push(lines[i]);
      i++;
      var rendered = highlightLines(code.join('\n'), lang).join('\n');
      out.push('<pre><code>' + rendered + '</code></pre>');
    } else if (isHr(line)) {
      out.push('<hr>');
      i++;
    } else if (/^#{1,6}\s/.test(line)) {
      var lvl = Math.min(3, (line.match(/^#+/) || ['#'])[0].length);
      out.push('<h' + lvl + '>' + renderInline(line.replace(/^#+\s*/, '').trim()) + '</h' + lvl + '>');
      i++;
    } else if (isImplicitHeading(i)) {
      out.push('<h2>' + renderInline(line.trim().replace(/:$/, '')) + '</h2>');
      i++;
    } else if (isList(line)) {
      var listRes = renderListBlock(lines, i, 3);
      out.push(listRes.html);
      i = listRes.nextIdx;
    } else if (isTable(line)) {
      var rows = [];
      for (; i < lines.length && isTable(lines[i]); i++) rows.push(lines[i].trim().replace(/^\||\|$/g, '').split('|').map(function(c) { return c.trim(); }));
      var hasHead = rows.length > 1 && rows[1].every(function(c) { return /^:?-+:?$/.test(c); });
      var tbl = '<table>';
      rows.forEach(function(r, ri) {
        if (hasHead && ri === 1) return;
        var td = hasHead && ri === 0 ? 'th' : 'td';
        tbl += '<tr>' + r.map(function(c) { return '<' + td + '>' + renderInline(c) + '</' + td + '>'; }).join('') + '</tr>';
      });
      out.push(tbl + '</table>');
    } else if (/^\s*>/.test(line)) {
      var q = [];
      for (; i < lines.length && /^\s*>/.test(lines[i]); i++) q.push(lines[i].replace(/^\s*>\s?/, ''));
      out.push('<blockquote>' + renderInline(q.join(' ')) + '</blockquote>');
    } else {
      var para = [];
      for (; i < lines.length && !isBlockStart(lines[i]) && !isImplicitHeading(i); i++) para.push(lines[i].trim());
      out.push('<p>' + renderInline(para.join(' ')) + '</p>');
    }
  }
  return '<div class="prose-minimal">' + out.join('') + '</div>';
}

// Highlight a whole file, then split it into lines: a token spanning lines
// (a docstring, say) is closed at each line end and reopened on the next.
export function highlightLines(code, lang) {
  var plain = function() { return code.split('\n').map(escapeHtml); };
  if (!window.hljs || !lang || lang === 'plaintext' || !hljs.getLanguage(lang)) return plain();
  var html;
  try { html = hljs.highlight(code, { language: lang, ignoreIllegals: true }).value; } catch (e) { return plain(); }
  var open = [];
  return html.split('\n').map(function(line) {
    var out = open.join('') + line;
    line.replace(/<span[^>]*>|<\/span>/g, function(tag) { if (tag[1] === '/') open.pop(); else open.push(tag); return tag; });
    return out + '</span>'.repeat(open.length);
  });
}

export function renderCode(code, lang, targetLine) {
  if (!code) return '<div class="text-[var(--text-faint)] italic">Empty file</div>';
  var lines = highlightLines(code.replace(/\n$/, ''), lang);
  var gutter = String(lines.length).length;
  return (
    '<div class="font-mono text-xs leading-relaxed overflow-x-auto">' +
    lines.map(function(line, idx) {
      return (
        '<div id="code-L' + (idx + 1) + '" class="code-line flex items-baseline px-1 rounded' + (idx + 1 === targetLine ? ' is-target' : '') + '">' +
          '<span class="text-right pr-3 select-none text-[var(--text-faint)] text-[10px] flex-shrink-0" style="min-width:' + (gutter + 2) + 'ch">' + (idx + 1) + '</span>' +
          '<span class="text-[var(--text-main)] flex-1 whitespace-pre">' + (line || ' ') + '</span>' +
        '</div>'
      );
    }).join('') +
    '</div>'
  );
}

export function escapeHtml(t) {
  return (t || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

export function escapeAttr(t) {
  return escapeHtml(t).replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

// An entry's summary is Markdown: the first line (or first sentence, for a
// single line) is the headline; the rest elaborates. Mirrors core.headline().
export function splitSummary(text) {
  text = (text || '').trim();
  var nl = text.indexOf('\n');
  var first = (nl === -1 ? text : text.slice(0, nl)).trim().replace(/^#+\s*/, '');
  if (nl === -1) {
    var m = /(?<!\be\.g|\bi\.e)[.!?](?=\s|$)/i.exec(first);
    if (m) first = first.slice(0, m.index + 1);
  }
  return { head: first, full: text, hasMore: text.replace(/^#+\s*/, '') !== first };
}

// Auto-highlight code tokens agents write without backticks (file paths, git repos, URLs,
// endpoints, IPs/ports, env vars, key=value pairs, *.py/*.yaml, fn(), snake_case, --flags) plus subtitles.
export const AUTO_CODE_RE = /(^|[\s([,=;])((?:~?\/[A-Za-z0-9_.-]+)+(?:\/(?:\.[A-Za-z0-9_.-]+|&lt;[A-Za-z0-9_.-]+&gt;))?\/?(?<![.:])|(?:(?:refs|blast|tests|docs|instances|src|pkg|lib|bin|scripts|config|systemd|etc|var|opt|usr|home)\/[A-Za-z0-9_./-]+|[A-Za-z0-9_.-]+\/&lt;[A-Za-z0-9_.-]+&gt;|(?:[A-Za-z0-9_.-]+\/)+[A-Za-z0-9_.-]+\.(?:py|js|ts|tsx|jsx|json|jsonl|ya?ml|toml|md|sh|sql|go|rs|html|css|c|h|cpp|rb|java|db|sock|conf|ini|service|lock|env))(?::\d+(?:-\d+)?)?(?<![.:])|\b[A-Za-z0-9_-]+\.(?:py|js|ts|tsx|jsx|json|jsonl|ya?ml|toml|md|sh|sql|go|rs|html|css|c|h|cpp|rb|java|db|sock|conf|ini|service|lock|env)\b(?::\d+(?:-\d+)?)?|\.[a-z][a-z0-9_.-]*|\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\(\)|\b(?!(?:e\.g|i\.e)\b)[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_.]*\b|\b_?[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b|--[a-z0-9][a-z0-9-]*|\$[A-Z_][A-Z0-9_]*)/g;

// English words that follow "branch"/"tag"/"user"/… in prose ("branch against", "tag CLI"): not values.
const PLAIN_WORD_RE = /^(?:a|an|the|and|or|but|not|only|also|then|than|that|this|these|those|it|its|is|are|was|were|be|been|to|for|from|with|without|on|in|of|at|as|by|if|so|via|into|onto|against|over|under|per|can|will|should|must|may|has|have|had|does|do|did|name|names|value|values|instead|cli|api|ui|id|ids|field|fields|which|who|where|when|while|after|before|about|again|already|always|never|here|there|too|very|just|still)$/i;

export function renderInline(t) {
  var slots = [];
  function stash(html) {
    slots.push(html);
    return '\u0000#' + (slots.length - 1) + '#\u0000';
  }
  function leadTag(label) {
    var warn = /^(?:Blocker|Warning|Error|Precondition|Risk|Caveat)\b/i.test(label);
    return '<strong class="hl-lead' + (warn ? ' is-warn' : '') + '">' + label + '</strong>';
  }
  function codeTokenHtml(c) {
    if (/^(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+\/[A-Za-z0-9_./:{}-]+$/.test(c)) {
      return '<code class="hl-endpoint">' + c + '</code>';
    }
    if (/^(?:(?:\d{1,3}\.){3}\d{1,3}(?::(?:\d+|&lt;[a-z]+&gt;)|\/\d{1,2})?|(?:\d+:)?localhost:\d+)$/.test(c)) {
      return '<code class="hl-net">' + c + '</code>';
    }
    if (/^[A-Z][A-Z0-9]*(?:_[A-Z0-9*]+)+(?:=[^\s]+)?$/.test(c)) {
      return '<code class="hl-env">' + c + '</code>';
    }
    if (/^@[A-Za-z0-9_][A-Za-z0-9_-]{1,31}$/.test(c)) {
      return '<code class="hl-handle">' + c + '</code>';
    }
    var kv = c.match(/^([a-zA-Z][a-zA-Z0-9_-]{0,20})\s*=\s*(.+)$/);
    if (kv) {
      return '<span class="hl-kv"><span class="hl-k">' + kv[1] + '</span><span class="hl-eq">=</span><span class="hl-v">' + kv[2] + '</span></span>';
    }
    if (/^--[a-z0-9][a-z0-9-]*$/.test(c)) return '<code class="hl-flag">' + c + '</code>';
    return '<code>' + c + '</code>';
  }
  t = escapeHtml(t).replace(/`([^`]+)`/g, function(_, c) { return stash(codeTokenHtml(c)); });
  // Protect leading option labels like "a/b:" or "c:" before path/code regexes run
  t = t.replace(/^([a-z](?:\/[a-z])?:)(?=\s)/i, function(_, lbl) { return stash(leadTag(lbl.toLowerCase())); });
  t = t.replace(/([.;]\s+)([a-z](?:\/[a-z])?:)(?=\s)/g, function(_, pre, lbl) { return pre + stash(leadTag(lbl)); });
  t = t.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, function(_, label, url) {
    return stash('<a href="' + url + '" target="_blank" rel="noopener">' + label + '</a>');
  });
  t = t.replace(/\b([A-Z][A-Z0-9]*(?:_[A-Z0-9*]+)+)(?:=([^\s,;)\u0000]+(?<![.,;:!?]))|\b)/g, function(_, k, v) {
    return stash('<code class="hl-env">' + k + (v !== undefined ? '=' + v : '') + '</code>');
  });
  t = t.replace(/\bhttps?:\/\/[^\s<>)"']+(?<![.,;:!?])/g, function(url) {
    return stash('<a href="' + url + '" target="_blank" rel="noopener">' + url + '</a>');
  });
  t = t.replace(/\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(\/[A-Za-z0-9_./:{}-]+)/g, function(_, m, p) {
    return stash('<code class="hl-endpoint">' + m + ' ' + p + '</code>');
  });
  t = t.replace(/\b((?:\d{1,3}\.){3}\d{1,3}(?::(?:\d+|&lt;[a-z]+&gt;)|\/\d{1,2})?|(?:\d+:)?localhost:\d+)\b/g, function(addr) {
    return stash('<code class="hl-net">' + addr + '</code>');
  });
  t = t.replace(/(^|[\s([,=])(@[A-Za-z0-9_][A-Za-z0-9_-]{1,31})\b/g, function(_, pre, h) {
    return pre + stash('<code class="hl-handle">' + h + '</code>');
  });
  // Slash-separated tool lists like Read/Grep/Glob or Bash/Write/Edit
  t = t.replace(/\b((?:Read|Write|Edit|Grep|Glob|Bash|MultiEdit)(?:\/(?:Read|Write|Edit|Grep|Glob|Bash|MultiEdit))+)\b/g, function(list) {
    return stash(list.split('/').map(function(x) { return '<code>' + x + '</code>'; }).join('/'));
  });
  // Common CLI commands written inline without backticks
  t = t.replace(/\b(blast\s+wrap\s+--\s+claude(?:\s+-p)?|claude\s+(?:-p|setup-token)|blast-wrap-claude)\b/g, function(cmd) {
    return stash('<code>' + cmd + '</code>');
  });
  t = t.replace(AUTO_CODE_RE, function(_, pre, tok) {
    return pre + stash(/^--[a-z0-9]/.test(tok) ? '<code class="hl-flag">' + tok + '</code>' : '<code>' + tok + '</code>');
  });
  t = t.replace(/\b([a-zA-Z][a-zA-Z0-9_-]{1,20})\s*=\s*(\u0000#\d+#\u0000|[A-Za-z0-9_./:@-]+(?:\s+\u0000#\d+#\u0000)?)/g, function(_, k, v) {
    return stash('<span class="hl-kv"><span class="hl-k">' + k + '</span><span class="hl-eq">=</span><span class="hl-v">' + v + '</span></span>');
  });
  t = t.replace(/\b(git repo|branch|compose dir|network|tag|context|gateway|ssh alias|user|cwd)\s+(\u0000#\d+#\u0000|bot-mgr-&lt;[a-z]+&gt;|[A-Za-z0-9_.-]+)(?=[,;.:\s)]|$)/g, function(m, k, v) {
    if (PLAIN_WORD_RE.test(v)) return m;
    var valHtml = /^\u0000#/.test(v) ? v : stash('<code>' + v + '</code>');
    return '<span class="hl-k">' + k + '</span> ' + valHtml;
  });
  t = t.replace(/^\*\*([^*]{1,48}:)\*\*(?=\s)/, function(_, lbl) { return leadTag(lbl); })
       .replace(/^\*\*([^*]{1,48})\*\*:(?=\s)/, function(_, lbl) { return leadTag(lbl + ':'); })
       .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
       .replace(/(^|[^*\w:\/])\*([^*\s()][^*()]*?)\*(?![\w*)\/])/g, '$1<em>$2</em>')
       .replace(/^([A-Z][A-Za-z0-9 /_-]{1,36}:)(?=\s)/, function(_, lbl) { return leadTag(lbl); })
       .replace(/([.;]\s+)([A-Z][A-Za-z0-9 /_-]{1,32}:)(?=\s)/g, function(_, pre, lbl) { return pre + leadTag(lbl); })
       .replace(/\b(lines?\s+\d+(?:[\u2013-]\d+)?)\b/gi, '<span class="hl-loc">$1</span>');
  while (/\u0000#\d+#\u0000/.test(t)) {
    t = t.replace(/\u0000#(\d+)#\u0000/g, function(_, i) { return slots[+i]; });
  }
  return t;
}

// A message's summary is {title, points} (docs/design/work-item-forms.md §4): the title is the one-line
// headline the compact views show, the points the list the expanded views add under it.
export function summaryTitle(s) { return s && typeof s === 'object' ? String(s.title || '').trim() : ''; }
export function summaryPoints(s) {
  return s && typeof s === 'object' && Array.isArray(s.points) ? s.points.map(function(p) { return String(p).trim(); }).filter(Boolean) : [];
}
// A verdict word alone says nothing as a card's main line
var GENERIC_TITLE = /^(pass(ed)?|done|ok(ay)?|success|completed?|通过|完成|已完成|成功)[\s.!。！]*$/i;
export function isGenericTitle(t) { return GENERIC_TITLE.test(String(t || '').trim()); }
// A record's summary as a card draws it: { title: the main line, points: the rest }. A first point that repeats
// the title is dropped; a generic title ("Pass", "Done") gives way to the first point.
export function headline(summary) {
  var title = cleanLead(summaryTitle(summary)), points = summaryPoints(summary);
  var norm = function(s) { return String(s || '').toLowerCase().replace(/[\s*_`:.–—…-]+/g, ' ').trim(); };
  var nt = norm(title);
  if (points.length && nt && (norm(points[0]).startsWith(nt) || nt.startsWith(norm(points[0])))) points = points.slice(1);
  if (points.length && isGenericTitle(title) && points[0].charAt(0) !== '>') { title = cleanLead(points[0]); points = points.slice(1); }
  return { title: title, points: points };
}
// The summary as Markdown: the title, then one "- point" line per point ('' for none). A quote line
// ("> ...", a reply quoting a file) stays one, so the quote reads back as written (core.common.summary_text).
export function summaryText(s) {
  var t = summaryTitle(s);
  return t ? [t].concat(summaryPoints(s).map(function(p) { return p.charAt(0) === '>' ? p : '- ' + p; })).join('\n') : '';
}

// Typed refs (docs/design/projects.md §4.8): {type, value, relation?}; readers switch on the type.
export function refValue(r) { return r && typeof r === 'object' ? String(r.value || '') : ''; }
export function refsOfType(refs, type) {
  return (refs || []).filter(function(r) { return r && typeof r === 'object' && r.type === type && r.value; })
    .map(function(r) { return String(r.value); });
}
export function hasRef(refs, value) { return (refs || []).some(function(r) { return refValue(r) === value; }); }

// Block-level Markdown for entry summaries and form fields: paragraphs, headings,
// nested lists, horizontal rules, fenced code, quotes and pipe tables. Everything is escaped first.
export function renderRich(md) {
  var lines = String(md || '').replace(/\r\n?/g, '\n').split('\n');
  var out = [], i = 0;
  var isList = function(l) { return /^\s*([-*+]|\d+[.)])\s+/.test(l); };
  var isTable = function(l) { return /^\s*\|.*\|\s*$/.test(l); };
  var isHr = function(l) { return /^\s*(?:---+|\*\*\*+)\s*$/.test(l); };
  var isClause = function(l) { return /^(?:[a-z](?:\/[a-z])?:|[A-Z][A-Za-z0-9 /_-]{1,36}:|\([a-z0-9]\))\s/.test((l || '').trim()); };
  while (i < lines.length) {
    var line = lines[i];
    if (!line.trim()) { i++; continue; }
    if (/^\s*```/.test(line)) {
      var lang = (line.match(/^\s*```([A-Za-z0-9_-]*)/) || [])[1] || '';
      var code = [];
      for (i++; i < lines.length && !/^\s*```/.test(lines[i]); i++) code.push(lines[i]);
      i++;
      out.push('<pre><code>' + highlightLines(code.join('\n'), lang).join('\n') + '</code></pre>');
    } else if (isHr(line)) {
      out.push('<hr>');
      i++;
    } else if (/^#{1,6}\s/.test(line)) {
      var hl = Math.min(4, (line.match(/^#+/) || ['#'])[0].length);
      out.push('<h' + hl + ' class="rich-h rich-h' + hl + '">' + renderInline(line.replace(/^#+\s*/, '').trim()) + '</h' + hl + '>');
      i++;
    } else if (isList(line)) {
      var listRes = renderListBlock(lines, i, 3);
      out.push(listRes.html);
      i = listRes.nextIdx;
    } else if (isTable(line)) {
      var rows = [];
      for (; i < lines.length && isTable(lines[i]); i++) rows.push(lines[i].trim().replace(/^\||\|$/g, '').split('|').map(function(c) { return c.trim(); }));
      var hasHead = rows.length > 1 && rows[1].every(function(c) { return /^:?-+:?$/.test(c); });
      var html = '<div class="rich-table"><table>';
      rows.forEach(function(r, ri) {
        if (hasHead && ri === 1) return;
        var td = hasHead && ri === 0 ? 'th' : 'td';
        html += '<tr>' + r.map(function(c) { return '<' + td + '>' + renderInline(c) + '</' + td + '>'; }).join('') + '</tr>';
      });
      out.push(html + '</table></div>');
    } else if (/^\s*>/.test(line)) {
      var q = [];
      for (; i < lines.length && /^\s*>/.test(lines[i]); i++) q.push(lines[i].replace(/^\s*>\s?/, ''));
      out.push('<blockquote>' + renderInline(q.join(' ')) + '</blockquote>');
    } else {
      var para = [lines[i++].trim()];
      for (; i < lines.length && lines[i].trim() && !/^\s*```/.test(lines[i]) && !/^#{1,6}\s/.test(lines[i])
             && !isHr(lines[i]) && !isList(lines[i]) && !isTable(lines[i]) && !/^\s*>/.test(lines[i]) && !isClause(lines[i]); i++) {
        para.push(lines[i].trim());
      }
      out.push('<p>' + renderInline(para.join(' ')) + '</p>');
    }
  }
  return '<div class="rich">' + out.join('') + '</div>';
}

// Agents often open with what the header already says ("CHALLENGE …",
// "Turn 2 spike: …", "Task t_… RESOLVED: …"); the stream drops that lead-in.
export const LEAD_INS = [
  /^(?:CHALLENGE|ENDORSEMENT|CRITIQUE)\b[\s:\-\u2013\u2014]*/,
  /^(?:challenge|endorsement|endorse|critique)\s*:\s*/i,
  /^Turn\s+\d+\s+(?:spike|(?:counter-)?proposal|critique|(?:peer\s+)?review|fix(?:es)?)(?:\s+result)?\s*[:\-\u2013\u2014]\s*/i,
  /^Task\s+t_\w+\s+(?:RESOLVED|ABANDONED|BUDGET_LIMITED)\b(?:\s+at\s+\d+\/\d+)?\s*[:.\-\u2013\u2014]\s*/i,
];

export function cleanLead(text) {
  var t = text;
  for (var pass = 0; pass < 3; pass++) {
    var before = t;
    LEAD_INS.forEach(function(re) { t = t.replace(re, ''); });
    if (t === before) break;
  }
  if (!t.trim() || /^[a-z0-9_./-]+[:.)]/.test(t.trim())) return t.trim() || text;
  return t.charAt(0).toUpperCase() + t.slice(1);
}

// Long messages show their first lines; "Show more" opens them in place
// The headline (first line, or first sentence of a one-line text) runs into the rest
// as one paragraph; it keeps its own line only when it is a Markdown heading or the
// rest opens with a list, table, quote or code block.
export function renderLead(text) {
  text = String(text || '');
  var head = text, rest = '', isHeading = false;
  var nl = text.indexOf('\n');
  if (nl !== -1) {
    isHeading = /^#+\s/.test(text);
    head = text.slice(0, nl).replace(/^#+\s*/, '').trim();
    rest = text.slice(nl + 1).trim();
    // a summary's points (or any list under the headline): the headline stays the lead, the list follows
    if (!isHeading && /^(?:[-*+]|\d+[.)])\s/.test(rest)) {
      return '<div class="rich"><p><span class="lead">' + renderInline(head) + '</span></p></div>' + renderRich(rest);
    }
    if (!isHeading && /^(?:[a-z](?:\/[a-z])?:|[A-Z][A-Za-z0-9 /_-]{1,36}:|\([a-z0-9]\))\s/.test(rest)) {
      return renderRich(text);
    }
  } else {
    var m = /[.!?](?=\s)/.exec(text);
    if (m) { head = text.slice(0, m.index + 1); rest = text.slice(m.index + 1).trim(); }
  }
  var lead = '<span class="lead">' + renderInline(head) + '</span>';
  if (!rest) return '<div class="rich"><p>' + lead + '</p></div>';
  var body = renderRich(rest);
  if (!isHeading && body.indexOf('<div class="rich"><p>') === 0) {
    // A title-style headline gets a period so it doesn't run into the next sentence
    if (!/[.!?:;\u2026)]$/.test(head) || /\)$/.test(head)) lead = lead.replace(/<\/span>$/, '.</span>');
    return body.replace('<div class="rich"><p>', '<div class="rich"><p>' + lead + ' ');
  }
  return '<div class="rich"><p>' + lead + '</p></div>' + body;
}
