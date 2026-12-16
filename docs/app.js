// Kilat Docs Interactive Controls & Syntax Highlighter
(() => {
  const KEYWORDS = {
    python: new Set([
      'False', 'None', 'True', 'and', 'as', 'assert', 'async', 'await',
      'break', 'class', 'continue', 'def', 'del', 'elif', 'else', 'except',
      'finally', 'for', 'from', 'global', 'if', 'import', 'in', 'is',
      'lambda', 'nonlocal', 'not', 'or', 'pass', 'raise', 'return', 'try',
      'while', 'with', 'yield', 'match', 'case', 'self',
    ]),
    go: new Set([
      'break', 'case', 'chan', 'const', 'continue', 'default', 'defer',
      'else', 'fallthrough', 'for', 'func', 'go', 'goto', 'if', 'import',
      'interface', 'map', 'package', 'range', 'return', 'select', 'struct',
      'switch', 'type', 'var', 'true', 'false', 'nil', 'iota',
    ]),
    rust: new Set([
      'as', 'async', 'await', 'break', 'const', 'continue', 'crate', 'dyn',
      'else', 'enum', 'extern', 'false', 'fn', 'for', 'if', 'impl', 'in',
      'let', 'loop', 'match', 'mod', 'move', 'mut', 'pub', 'ref', 'return',
      'self', 'Self', 'static', 'struct', 'super', 'trait', 'true', 'type',
      'unsafe', 'use', 'where', 'while',
    ]),
    ts: new Set([
      'as', 'async', 'await', 'break', 'case', 'catch', 'class', 'const',
      'continue', 'default', 'delete', 'do', 'else', 'enum', 'export',
      'extends', 'false', 'finally', 'for', 'from', 'function', 'if',
      'implements', 'import', 'in', 'instanceof', 'interface', 'let', 'new',
      'null', 'of', 'private', 'protected', 'public', 'readonly', 'return',
      'static', 'super', 'switch', 'this', 'throw', 'true', 'try', 'type',
      'typeof', 'undefined', 'var', 'void', 'while', 'yield',
    ]),
    bash: new Set([
      'if', 'then', 'else', 'elif', 'fi', 'for', 'do', 'done', 'case',
      'esac', 'while', 'in', 'function', 'export', 'local', 'return',
      'pip', 'uv', 'python', 'pytest', 'granian', 'curl', 'git',
    ]),
  };

  const TYPES = {
    python: new Set([
      'int', 'str', 'float', 'bool', 'bytes', 'list', 'dict', 'tuple',
      'set', 'frozenset', 'object', 'Exception', 'Any', 'Optional',
      'List', 'Dict', 'Tuple', 'Union', 'Callable', 'AsyncIterator',
    ]),
    go: new Set([
      'string', 'int', 'int8', 'int16', 'int32', 'int64', 'uint', 'uint8',
      'uint16', 'uint32', 'uint64', 'float32', 'float64', 'bool', 'byte',
      'rune', 'error', 'any',
    ]),
    rust: new Set([
      'i8', 'i16', 'i32', 'i64', 'i128', 'isize', 'u8', 'u16', 'u32',
      'u64', 'u128', 'usize', 'f32', 'f64', 'bool', 'char', 'str',
      'String', 'Vec', 'Option', 'Result', 'Box', 'Arc', 'Rc',
    ]),
    ts: new Set([
      'string', 'number', 'boolean', 'any', 'unknown', 'never', 'void',
      'object', 'Promise', 'Record', 'Array', 'Map', 'Set',
    ]),
    bash: new Set([]),
  };

  function escapeHtml(str) {
    return str
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
  }

  function highlightCode(code, lang) {
    const norm = (lang || 'text').toLowerCase();
    if (norm === 'text' || !KEYWORDS[norm]) {
      return escapeHtml(code);
    }

    const kwSet = KEYWORDS[norm];
    const typeSet = TYPES[norm];

    let pattern;
    if (norm === 'python') {
      pattern = /(#[^\n]*)|((?:[fFrRbBuU]{0,2})(?:"""[\s\S]*?"""|'''[\s\S]*?'''|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'))|(@[A-Za-z_][A-Za-z0-9_.]*)|(\b(?:0[xX][0-9a-fA-F_]+|0[bB][01_]+|0[oO][0-7_]+|\d[\d_]*(?:\.[\d_]+)?(?:[eE][+-]?\d+)?)\b)|(\b[A-Za-z_][A-Za-z0-9_]*\b)|(->|==|!=|<=|>=|\*\*|\/\/|[+\-*/%=<>!&|^~]+)/g;
    } else if (norm === 'bash') {
      pattern = /(#[^\n]*)|("(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')|((?:^|\s)--?[A-Za-z0-9_-]+)|(\b\d+(?:\.\d+)?\b)|(\b[A-Za-z_][A-Za-z0-9_-]*\b)|(&&|\|\||[|><=]+)/gm;
    } else {
      pattern = /(\/\/[^\n]*|\/\*[\s\S]*?\*\/)|(`[\s\S]*?`|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')|(#\[[\s\S]*?\]|@[A-Za-z_][A-Za-z0-9_.]*)|(\b(?:0[xX][0-9a-fA-F_]+|0[bB][01_]+|\d[\d_]*(?:\.[\d_]+)?(?:[eE][+-]?\d+)?)\b)|(\b[A-Za-z_][A-Za-z0-9_]*\b)|(->|=>|::|:=|===|!==|==|!=|<=|>=|&&|\|\||[+\-*/%=<>!&|^~]+)/g;
    }

    let out = '';
    let lastIndex = 0;
    let match;

    while ((match = pattern.exec(code)) !== null) {
      if (match.index > lastIndex) {
        out += escapeHtml(code.slice(lastIndex, match.index));
      }

      const [full, cmt, str, attr, num, ident, op] = match;
      if (cmt) {
        out += `<span class="tok-cmt">${escapeHtml(cmt)}</span>`;
      } else if (str) {
        out += `<span class="tok-str">${escapeHtml(str)}</span>`;
      } else if (attr) {
        if (norm === 'bash') {
          const lead = attr.match(/^\s*/)[0];
          const flag = attr.slice(lead.length);
          out += `${escapeHtml(lead)}<span class="tok-attr">${escapeHtml(flag)}</span>`;
        } else {
          out += `<span class="tok-attr">${escapeHtml(attr)}</span>`;
        }
      } else if (num) {
        out += `<span class="tok-num">${escapeHtml(num)}</span>`;
      } else if (ident) {
        if (kwSet.has(ident)) {
          out += `<span class="tok-kw">${escapeHtml(ident)}</span>`;
        } else if (typeSet.has(ident) || (/^[A-Z][A-Za-z0-9_]*$/.test(ident) && ident !== ident.toUpperCase())) {
          out += `<span class="tok-type">${escapeHtml(ident)}</span>`;
        } else {
          const nextChar = code[pattern.lastIndex];
          if (nextChar === '(') {
            out += `<span class="tok-fn">${escapeHtml(ident)}</span>`;
          } else {
            out += escapeHtml(ident);
          }
        }
      } else if (op) {
        out += `<span class="tok-op">${escapeHtml(op)}</span>`;
      } else {
        out += escapeHtml(full);
      }

      lastIndex = pattern.lastIndex;
    }

    if (lastIndex < code.length) {
      out += escapeHtml(code.slice(lastIndex));
    }

    return out;
  }

  function detectLanguage(pre) {
    const explicit = pre.getAttribute('data-lang');
    if (explicit) return explicit.trim().toLowerCase();

    const wrap = pre.closest('.code-wrap');
    const labelEl = wrap ? wrap.querySelector('.code-head span') : null;
    const label = (labelEl ? labelEl.textContent : '').trim().toLowerCase();

    if (label.endsWith('.py') || label.includes('python')) return 'python';
    if (label.endsWith('.go') || label.includes('golang')) return 'go';
    if (label.endsWith('.rs') || label.includes('rust')) return 'rust';
    if (/\.(ts|tsx|js|jsx|mjs)\b/.test(label) || label.includes('typescript')) return 'ts';
    if (label.includes('terminal') || label.endsWith('.sh') || label.includes('bash') || label.includes('zsh')) return 'bash';
    if (label.includes('layout') || label.includes('text')) return 'text';
    return 'text';
  }

  document.addEventListener('DOMContentLoaded', () => {
    // Syntax highlighting
    document.querySelectorAll('pre').forEach((pre) => {
      const lang = detectLanguage(pre);
      if (lang === 'text') return;
      const raw = pre.textContent;
      pre.innerHTML = highlightCode(raw, lang);
    });

    // Copy buttons
    document.querySelectorAll('[data-copy]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const targetId = btn.getAttribute('data-copy');
        const el = targetId === 'prev' ? btn.previousElementSibling : document.getElementById(targetId);
        const text = el ? el.textContent.trim() : '';
        try {
          await navigator.clipboard.writeText(text);
          const orig = btn.textContent;
          btn.textContent = 'COPIED';
          btn.classList.add('copied');
          setTimeout(() => { btn.textContent = orig; btn.classList.remove('copied'); }, 1400);
        } catch {}
      });
    });

    // Tab groups
    document.querySelectorAll('[data-tabs]').forEach((group) => {
      const buttons = group.querySelectorAll('.tab-btn');
      const panels = group.querySelectorAll('.tab-panel');
      buttons.forEach((btn, idx) => {
        btn.addEventListener('click', () => {
          buttons.forEach((b) => b.classList.remove('active'));
          panels.forEach((p) => p.classList.remove('active'));
          btn.classList.add('active');
          if (panels[idx]) panels[idx].classList.add('active');
        });
      });
    });

    // Docs sidebar scrollspy
    const sidebarLinks = Array.from(document.querySelectorAll('.docs-sidebar a[href^="#"]'));
    const sections = sidebarLinks
      .map((a) => document.querySelector(a.getAttribute('href')))
      .filter(Boolean);

    if (sidebarLinks.length && sections.length) {
      const setActive = (id) => {
        sidebarLinks.forEach((a) => {
          a.classList.toggle('active', a.getAttribute('href') === `#${id}`);
        });
      };

      const updateOnScroll = () => {
        const offset = 120;
        let current = sections[0].id;
        for (const sec of sections) {
          if (sec.getBoundingClientRect().top <= offset) {
            current = sec.id;
          }
        }
        setActive(current);
      };

      window.addEventListener('scroll', updateOnScroll, { passive: true });
      sidebarLinks.forEach((a) => {
        a.addEventListener('click', () => {
          const href = a.getAttribute('href');
          if (href && href.startsWith('#')) setActive(href.slice(1));
        });
      });
      updateOnScroll();
    }
  });
})();
