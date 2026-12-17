import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const ROOT_DIR = path.resolve(__dirname, '../..');

/**
 * Minimal HTML5-like DOMParser & Element implementation for exercising
 * the DOMParser sanitization and streaming iframe-preservation code paths in Node.
 */
function createMiniDom() {
  const VOID_TAGS = new Set(['br', 'hr', 'img', 'input', 'meta', 'link', 'source', 'wbr']);

  function escapeAttr(val) {
    return String(val)
      .replace(/&/g, '&amp;')
      .replace(/"/g, '&quot;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
  }

  function escapeText(val) {
    return String(val)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
  }

  class MiniNode {
    constructor(nodeType) {
      this.nodeType = nodeType;
      this.childNodes = [];
      this.parentNode = null;
    }
    appendChild(child) {
      if (child.nodeType === 11) {
        for (const c of [...child.childNodes]) {
          this.appendChild(c);
        }
        return child;
      }
      if (child.parentNode) {
        const idx = child.parentNode.childNodes.indexOf(child);
        if (idx >= 0) child.parentNode.childNodes.splice(idx, 1);
      }
      child.parentNode = this;
      this.childNodes.push(child);
      return child;
    }
    replaceChild(newChild, oldChild) {
      const idx = this.childNodes.indexOf(oldChild);
      if (idx < 0) return oldChild;
      newChild.parentNode = this;
      oldChild.parentNode = null;
      this.childNodes[idx] = newChild;
      return oldChild;
    }
  }

  class MiniText extends MiniNode {
    constructor(val) {
      super(3);
      this.nodeValue = val;
    }
    get textContent() {
      return this.nodeValue;
    }
    serialize() {
      return escapeText(this.nodeValue);
    }
  }

  class MiniFragment extends MiniNode {
    constructor() {
      super(11);
    }
  }

  class MiniElement extends MiniNode {
    constructor(tagName) {
      super(1);
      this.tagName = tagName.toUpperCase();
      this._attrs = new Map();
      this.dataset = {};
      this.style = {};
      this.classList = {
        _set: new Set(),
        add: (...c) => c.forEach((x) => this.classList._set.add(x)),
        remove: (...c) => c.forEach((x) => this.classList._set.delete(x)),
        toggle: (x, f) => (f ? this.classList._set.add(x) : this.classList._set.delete(x)),
        contains: (x) => this.classList._set.has(x),
      };
    }
    get attributes() {
      return Array.from(this._attrs.entries()).map(([name, value]) => ({ name, value }));
    }
    setAttribute(name, value) {
      this._attrs.set(name, String(value));
      if (name === 'id') this.id = String(value);
      if (name === 'class') {
        this.className = String(value);
        this.classList._set = new Set(String(value).split(/\s+/).filter(Boolean));
      }
    }
    getAttribute(name) {
      return this._attrs.has(name) ? this._attrs.get(name) : null;
    }
    hasAttribute(name) {
      return this._attrs.has(name);
    }
    get id() {
      return this._attrs.get('id') || '';
    }
    set id(v) {
      this._attrs.set('id', String(v));
    }
    get className() {
      return this._attrs.get('class') || '';
    }
    set className(v) {
      this._attrs.set('class', String(v));
    }
    get textContent() {
      return this.childNodes.map((c) => c.textContent || '').join('');
    }
    set textContent(v) {
      this.childNodes = [new MiniText(String(v))];
    }
    get innerHTML() {
      return this.childNodes.map((c) => c.serialize()).join('');
    }
    set innerHTML(html) {
      const parsed = parseHtmlIntoElement(String(html), this.tagName);
      this.childNodes = parsed.childNodes.map((c) => {
        c.parentNode = this;
        return c;
      });
    }
    remove() {
      if (this.parentNode) {
        const idx = this.parentNode.childNodes.indexOf(this);
        if (idx >= 0) this.parentNode.childNodes.splice(idx, 1);
      }
    }
    insertAdjacentHTML(pos, html) {
      const parsed = parseHtmlIntoElement(html, 'div');
      if (pos === 'afterbegin') {
        for (let i = parsed.childNodes.length - 1; i >= 0; i--) {
          const c = parsed.childNodes[i];
          c.parentNode = this;
          this.childNodes.unshift(c);
        }
      } else if (pos === 'beforeend') {
        for (const c of [...parsed.childNodes]) {
          this.appendChild(c);
        }
      }
    }
    querySelectorAll(selector) {
      const results = [];
      const selectors = selector.split(',').map((s) => s.trim());
      const matches = (el) =>
        selectors.some((sel) => {
          if (sel.startsWith('.')) {
            return el.className.split(/\s+/).includes(sel.slice(1));
          }
          return el.tagName.toLowerCase() === sel.toLowerCase();
        });
      const walk = (node) => {
        for (const c of node.childNodes) {
          if (c.nodeType === 1) {
            if (matches(c)) results.push(c);
            walk(c);
          }
        }
      };
      walk(this);
      return results;
    }
    querySelector(selector) {
      return this.querySelectorAll(selector)[0] || null;
    }
    serialize() {
      const tag = this.tagName.toLowerCase();
      const attrsStr = Array.from(this._attrs.entries())
        .map(([k, v]) => ` ${k}="${escapeAttr(v)}"`)
        .join('');
      if (VOID_TAGS.has(tag)) {
        return `<${tag}${attrsStr}>`;
      }
      return `<${tag}${attrsStr}>${this.innerHTML}</${tag}>`;
    }
  }

  function decodeEntities(str) {
    return str
      .replace(/&quot;/g, '"')
      .replace(/&#0?39;/g, "'")
      .replace(/&lt;/g, '<')
      .replace(/&gt;/g, '>')
      .replace(/&amp;/g, '&');
  }

  function parseHtmlIntoElement(html, rootTag = 'body') {
    const root = new MiniElement(rootTag);
    const stack = [root];
    const tokenRe = /<!--[\s\S]*?-->|<\/?[a-zA-Z][a-zA-Z0-9-]*(?:\s+[^<>]*)?\/?>|[^<]+|</g;
    let match;
    while ((match = tokenRe.exec(html)) !== null) {
      const tok = match[0];
      const top = stack[stack.length - 1];
      if (tok.startsWith('<!--')) continue;
      if (tok.startsWith('</')) {
        const closeTag = tok.slice(2, -1).trim().toLowerCase();
        for (let i = stack.length - 1; i > 0; i--) {
          if (stack[i].tagName.toLowerCase() === closeTag) {
            stack.length = i;
            break;
          }
        }
        continue;
      }
      if (tok.startsWith('<') && tok.endsWith('>') && /^<[a-zA-Z]/.test(tok)) {
        const selfClose = tok.endsWith('/>');
        const inner = tok.slice(1, selfClose ? -2 : -1).trim();
        const spaceIdx = inner.search(/\s/);
        const tag = (spaceIdx === -1 ? inner : inner.slice(0, spaceIdx)).toLowerCase();
        const attrPart = spaceIdx === -1 ? '' : inner.slice(spaceIdx + 1);
        const el = new MiniElement(tag);
        const attrRe = /([a-zA-Z_:][a-zA-Z0-9_.:-]*)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+)))?/g;
        let am;
        while ((am = attrRe.exec(attrPart)) !== null) {
          const val = am[2] ?? am[3] ?? am[4] ?? '';
          el.setAttribute(am[1], decodeEntities(val));
        }
        top.appendChild(el);
        if (!selfClose && !VOID_TAGS.has(tag)) {
          stack.push(el);
        }
        continue;
      }
      top.appendChild(new MiniText(decodeEntities(tok)));
    }
    return root;
  }

  class MiniDOMParser {
    parseFromString(html) {
      const body = parseHtmlIntoElement(html, 'body');
      return {
        body,
        createElement: (tag) => new MiniElement(tag),
        createTextNode: (t) => new MiniText(t),
        createDocumentFragment: () => new MiniFragment(),
      };
    }
  }

  const document = {
    createElement: (tag) => new MiniElement(tag),
    addEventListener: () => {},
    getElementById: () => null,
    querySelectorAll: () => [],
  };

  return { DOMParser: MiniDOMParser, document, MiniElement };
}

function loadMarkdownSandbox() {
  const { DOMParser, document } = createMiniDom();
  const sandbox = {
    window: null,
    document,
    DOMParser,
    addEventListener: () => {},
    API: { getActiveRoomId: () => null, getCurrentUser: () => null },
    localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
    requestAnimationFrame: (fn) => fn(),
    setTimeout,
    clearTimeout,
    console,
  };
  sandbox.window = sandbox;
  sandbox.global = sandbox;

  const utilsSrc = fs.readFileSync(path.join(ROOT_DIR, 'app/static/js/modules/utils.js'), 'utf8');
  const markdownSrc = fs.readFileSync(path.join(ROOT_DIR, 'app/static/js/modules/markdown.js'), 'utf8');

  vm.createContext(sandbox);
  vm.runInContext(utilsSrc, sandbox);
  vm.runInContext(markdownSrc, sandbox);
  return { sandbox, document };
}

test('renders inline/block HTML from LLM document answers instead of escaping tags', () => {
  const { sandbox } = loadMarkdownSandbox();
  const input = [
    '<div class="summary-box">',
    '<h4>Document Findings</h4>',
    '<p>Revenue grew <mark>**24% YoY**</mark> [1].</p>',
    '<details open><summary>Clause 4.2 Details</summary>Term is 36 months.<br>Auto-renewal applies.</details>',
    '<table><thead><tr><th>Metric</th><th>Value</th></tr></thead><tbody><tr><td>ARR</td><td>$12M</td></tr></tbody></table>',
    '</div>',
  ].join('\n');

  const html = sandbox.renderMarkdown(input, [{ filename: 'contract.pdf', page: 4 }]);
  assert.ok(!html.includes('&lt;div'), 'should not escape <div>');
  assert.ok(!html.includes('&lt;table'), 'should not escape <table>');
  assert.ok(!html.includes('&lt;details'), 'should not escape <details>');
  assert.ok(html.includes('<h4>Document Findings</h4>'));
  assert.ok(html.includes('<mark><strong>24% YoY</strong></mark>'));
  assert.ok(html.includes('<details open="">'));
  assert.ok(html.includes('data-cite-reg='));
  assert.ok(html.includes('<td>ARR</td>'));
});

test('strips XSS payloads while preserving safe HTML formatting and links', () => {
  const { sandbox } = loadMarkdownSandbox();
  const malicious = [
    'Answer <script>alert(1)</script>',
    '<style>body { display: none; }</style>',
    '<img src="x" onerror="alert(2)">',
    '<div onclick="evil()" onerror="alert(2)" style="color: #10b981; background: url(javascript:alert(3))">Safe text</div>',
    '<a href="javascript:alert(4)">Bad link</a>',
    '<a href="https://docs.example.com/my_file_v2">Good link</a>',
  ].join('\n\n');

  const html = sandbox.renderMarkdown(malicious, []);
  assert.ok(!html.includes('<script'));
  assert.ok(!html.includes('alert(1)'));
  assert.ok(!html.includes('<style'));
  assert.ok(!html.includes('<img'));
  assert.ok(!/<[^>]*\bon(error|click)\b/i.test(html), 'must strip all on* attributes from HTML elements');
  assert.ok(!html.includes('javascript:'));
  assert.ok(html.includes('style="color: #10b981"'));
  assert.ok(html.includes('href="https://docs.example.com/my_file_v2"'));
  assert.ok(html.includes('rel="noopener noreferrer"'));
  assert.ok(!html.includes('<em>file</em>'), 'must not mangle underscores inside URL');
});

test('escapes unknown type/XML tags and math comparisons without swallowing prose', () => {
  const { sandbox } = loadMarkdownSandbox();
  const input = 'Return type is List<String> when x < 5 and <retrieved_context> is checked.\n\nNext paragraph.';
  const html = sandbox.renderMarkdown(input, []);
  assert.ok(html.includes('List&lt;String&gt;'));
  assert.ok(html.includes('x &lt; 5'));
  assert.ok(html.includes('&lt;retrieved_context&gt;'));
  assert.ok(html.includes('<p>Next paragraph.</p>'));
});

test('routes un-fenced <!DOCTYPE html> documents to browser-preview-container', () => {
  const { sandbox } = loadMarkdownSandbox();
  const input = 'Here is the visual report:\n\n<!DOCTYPE html><html><body><h1>Report</h1></body></html>\n\nSummary complete.';
  const html = sandbox.renderMarkdown(input, [], { messageId: 'msg_test_1' });
  assert.ok(html.includes('browser-preview-container'));
  assert.ok(html.includes('id="code-block-msg_test_1-1"'));
  assert.ok(html.includes('<p>Summary complete.</p>'));
});

test('keeps XML fenced blocks as syntax-highlighted code instead of browser iframe', () => {
  const { sandbox } = loadMarkdownSandbox();
  const input = '```xml\n<config name="rag">\n  <timeout>30</timeout>\n</config>\n```';
  const html = sandbox.renderMarkdown(input, [], { messageId: 'msg_xml' });
  assert.ok(!html.includes('browser-preview-container'));
  assert.ok(html.includes('language-xml'));
  assert.ok(html.includes('<span class="html-tag">&lt;config</span>'));
});

test('preserves deterministic blockId and active iframe DOM across streaming ticks', () => {
  const { sandbox, document } = loadMarkdownSandbox();
  const container = document.createElement('div');
  const messageId = 'msg_stream_99';

  sandbox.renderStreaming(container, '```html\n<div class="card">Hel', {
    isStreaming: true,
    messageId,
  });
  const firstIframe = container.querySelector('.browser-preview-iframe');
  assert.ok(firstIframe, 'iframe created during stream');
  assert.equal(firstIframe.id, 'code-block-msg_stream_99-1-iframe');

  sandbox.renderStreaming(container, '```html\n<div class="card">Hello World</div>\n```', {
    isStreaming: true,
    messageId,
  });
  const secondIframe = container.querySelector('.browser-preview-iframe');
  assert.strictEqual(secondIframe, firstIframe, 'iframe DOM element should be preserved across stream ticks');
});

test('single-pass highlightSyntax avoids nested span corruption in Python and JS', () => {
  const { sandbox } = loadMarkdownSandbox();
  const pyInput = "```python\nclass DocParser:\n    # class comment with 'quotes'\n    def run(self, x='hello'):\n        return 42\n```";
  const pyHtml = sandbox.renderMarkdown(pyInput, []);
  assert.ok(!pyHtml.includes('<span <span'), 'no nested broken span tags');
  assert.ok(!pyHtml.includes('&#<span'), 'no corrupted HTML entity &#039;');
  assert.ok(pyHtml.includes('<span class="token-keyword">class</span>'));
  assert.ok(pyHtml.includes('<span class="token-comment"># class comment'));
  assert.ok(pyHtml.includes('<span class="token-string">&#039;hello&#039;</span>'));

  const jsInput = "```javascript\nclass Widget {\n  // class comment\n  render() { return 'ok'; }\n}\nconst emails = document.body.innerHTML.match(/[\\w.-]+@[\\w.-]+\\.[\\w-]{2,6}/g);\nconsole.log(emails); // Output: Array of matched email addresses\n```";
  const jsHtml = sandbox.renderMarkdown(jsInput, []);
  assert.ok(!jsHtml.includes('<span <span'));
  assert.ok(!jsHtml.includes('class="token-comment">&gt;') && !jsHtml.includes('); class="token-comment">'));
  assert.ok(jsHtml.includes('<span class="token-keyword">class</span>'));
  assert.ok(jsHtml.includes('<span class="token-comment">// Output: Array of matched email addresses</span>'));
});

test('renders markdown tables with inline formatting/citations, nested lists, and preserves snake_case', () => {
  const { sandbox } = loadMarkdownSandbox();
  const input = [
    'Field `document_id` and identifier my_doc_id stay intact.',
    '',
    '| Section | Summary |',
    '| :--- | :--- |',
    '| **Overview** | Revenue is `$5M`<br>See clause [1] |',
    '',
    '- Parent item',
    '  - Nested item',
  ].join('\n');

  const html = sandbox.renderMarkdown(input, [{ filename: 'annual.pdf', page: 2 }]);
  assert.ok(html.includes('<code>document_id</code>'));
  assert.ok(html.includes('my_doc_id'));
  assert.ok(!html.includes('<em>doc</em>'), 'snake_case must not become <em>');
  assert.ok(html.includes('<th>Section</th>'));
  assert.ok(html.includes('<td><strong>Overview</strong></td>'));
  assert.ok(html.includes('<code>$5M</code><br>See clause <span class="inline-citation"'));
  assert.ok(html.includes('<li>Parent item<ul><li>Nested item</li></ul></li>'));
});

test('finalizeStreaming renders visualization, guardrail banner, and app request card', () => {
  const { sandbox, document } = loadMarkdownSandbox();
  const row = document.createElement('div');
  row.className = 'message-row assistant';
  row.dataset.messageId = 'msg_fin_1';
  row.innerHTML = `
    <div class="message-avatar">⚡</div>
    <div class="message-content-wrapper">
      <div class="streaming-status"><span class="status-text">Streaming</span></div>
      <div class="message-bubble streaming-bubble">
        <div class="bubble-markdown streaming-markdown" data-message-id="msg_fin_1"></div>
        <span class="streaming-cursor"></span>
      </div>
    </div>
  `;

  sandbox.finalizeStreaming(row, {
    content: '### Application Blueprint\n\n<p>Chart ready [1].</p>',
    citations: [{ filename: 'spec.pdf', page: 1, relevance_score: 0.92 }],
    meta: {
      response_type: 'app_creation',
      is_app_creation: true,
      suggested_app_name: 'Audit Portal',
      visualization: { success: true, image_base64: 'data:image/png;base64,AAA', code: 'print(1)' },
    },
    timestamp: '2026-12-13T18:00:00Z',
  });

  assert.ok(row.querySelector('.visualization-card'), 'visualization card rendered');
  assert.ok(row.querySelector('.app-request-card'), 'app request card rendered');
  assert.ok(row.querySelector('.citations-section'), 'citations rendered');
  assert.ok(!row.querySelector('.streaming-cursor'), 'cursor removed');
});

test('renders citation line ranges, section, matched_quote, and unverified badge when grounding fails', () => {
  const { sandbox } = loadMarkdownSandbox();
  const cits = [
    {
      filename: 'math_helpers.md',
      page: 1,
      start_line: 12,
      end_line: 18,
      section: 'Addition Helper',
      matched_quote: 'function add(a, b) { return a + b; }',
      excerpt: 'function add(a, b) ...',
      relevance_score: 0.88,
    },
  ];
  const html = sandbox.generateCitationsHtml(cits, 'how does add work', {
    generation_grounded: false,
    response_type: 'unverified',
  });
  assert.ok(html.includes('p.1 • L.12-18'), 'line range shown on citation pill');
  assert.ok(html.includes('§ Addition Helper'), 'section heading shown');
  assert.ok(html.includes('function add(a, b) { return a + b; }'), 'matched_quote shown');
  assert.ok(html.includes('REVIEW EVIDENCE'), 'unverified header shown');

  const cls = sandbox.classifyResponse('Some hallucinated output', { generation_grounded: false }, cits);
  assert.equal(cls.badgeText, 'UNVERIFIED / REVIEW EVIDENCE');
});

test('incremental streaming caches multi-paragraph chunks and avoids citation registry leaks', () => {
  const { sandbox, document } = loadMarkdownSandbox();
  const container = document.createElement('div');
  const messageId = 'msg_inc_stream_1';
  const citations = [{ filename: 'guide.pdf', page: 3 }];

  const p1 = 'First paragraph with **bold** text and reference [1].\n\n';
  const p2 = 'Second paragraph with `inline_code` and `more_code` across a fairly long sentence so total text exceeds threshold for incremental chunk caching.\n\n';
  const p3 = 'Third paragraph being streamed right now';

  const partial = p1 + p2 + p3;
  sandbox.renderStreaming(container, partial, {
    isStreaming: true,
    citations,
    messageId,
  });

  const fullDone = p1 + p2 + p3 + '!';
  sandbox.renderStreaming(container, fullDone, {
    isStreaming: true,
    citations,
    messageId,
  });

  const expected = sandbox.renderMarkdown(fullDone, citations, { isStreaming: true, messageId });
  assert.equal(container.innerHTML, expected);
  assert.ok(sandbox.__citationsRegistry[`cite_${messageId}`], 'should use deterministic message citation registry key');
});
