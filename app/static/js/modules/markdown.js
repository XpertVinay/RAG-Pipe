/**
 * Rich Markdown Parsing, Response Classifier & Assistant Message Rendering
 */
(function (global) {
  'use strict';

  global.RAG = global.RAG || {};
  const RAG = global.RAG;

  // Cache for non-streaming rendered content & streaming completed blocks/chunks
  const markdownCache = new Map();
  const streamingBlockCache = new Map();
  const streamChunkCache = new Map();
  const lastIframeContent = new Map();
  const iframeUpdateTimeouts = new Map();
  let streamRaf = null;
  let latestStreamJob = null;

  function cacheSetBounded(map, key, value, maxSize = 250) {
    if (map.size >= maxSize) {
      const oldestKey = map.keys().next().value;
      map.delete(oldestKey);
    }
    map.set(key, value);
  }

  // Active tab state for interactive preview blocks
  window.__activePreviewTabs = window.__activePreviewTabs || {};

  // Delegated click & keyboard handler for inline citations (avoids inline onclick stripped by HTML sanitizer)
  if (typeof document !== 'undefined' && !window.__ragCitationDelegated) {
    window.__ragCitationDelegated = true;
    document.addEventListener('click', (e) => {
      const citeEl = e.target.closest ? e.target.closest('.inline-citation[data-cite-reg]') : null;
      if (citeEl && typeof global.openEvidenceModal === 'function') {
        const regKey = citeEl.getAttribute('data-cite-reg');
        const idx = parseInt(citeEl.getAttribute('data-cite-idx') || '0', 10);
        if (regKey) global.openEvidenceModal(regKey, idx);
      }
    });
    document.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter' && e.key !== ' ') return;
      const citeEl = e.target.closest ? e.target.closest('.inline-citation[data-cite-reg]') : null;
      if (citeEl && typeof global.openEvidenceModal === 'function') {
        e.preventDefault();
        const regKey = citeEl.getAttribute('data-cite-reg');
        const idx = parseInt(citeEl.getAttribute('data-cite-idx') || '0', 10);
        if (regKey) global.openEvidenceModal(regKey, idx);
      }
    });
  }

  // Listen for safe iframe auto-resize postMessages from sandboxed browser previews
  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function' && !window.__ragPreviewResizeListener) {
    window.__ragPreviewResizeListener = true;
    window.addEventListener('message', (e) => {
      const data = e.data;
      if (!data || data.type !== 'rag-preview-resize' || typeof data.blockId !== 'string') return;
      const iframe = document.getElementById(`${data.blockId}-iframe`);
      if (!iframe || iframe.contentWindow !== e.source) return;
      const h = Number(data.height);
      if (!Number.isFinite(h) || h <= 0) return;
      const clamped = Math.min(Math.max(Math.ceil(h) + 18, 140), 620);
      iframe.style.height = `${clamped}px`;
    });
  }

  /**
   * Compute a fast deterministic hash string for stable block IDs
   */
  function hashString(str = '') {
    let hash = 2166136261;
    for (let i = 0; i < str.length; i++) {
      hash ^= str.charCodeAt(i);
      hash = (hash * 16777619) >>> 0;
    }
    return hash.toString(36);
  }

  /**
   * Normalize language strings and select the appropriate specific renderer
   * Handles compound/pipe delimiters like ```bash|```python|```html or ```bash|python|html
   */
  function normalizeLanguage(langStr = '') {
    const raw = String(langStr || '').trim().toLowerCase();
    // Clean backticks, pipes, slashes, spaces
    const cleaned = raw.replace(/^[`\s|]+|[`\s|]+$/g, '');

    // 1. Browser Previewable Languages (HTML, XHTML, SVG) - keep XML separate as source code
    if (
      cleaned === 'xml' ||
      (cleaned.includes('xml') && !cleaned.includes('xhtml') && !cleaned.includes('html'))
    ) {
      return {
        lang: 'xml',
        displayName: 'XML',
        renderer: 'xml',
        langColor: '#f59e0b',
        icon: '🏷️',
      };
    }

    if (cleaned.includes('html') || cleaned.includes('htm') || cleaned.includes('xhtml') || cleaned.includes('svg')) {
      return {
        lang: 'html',
        displayName: 'HTML (Browser Preview)',
        renderer: 'browser_preview',
        langColor: '#38bdf8',
        icon: '🌐',
      };
    }

    // 2. Terminal / Shell Commands (Bash, Sh, Zsh, Shell)
    if (
      cleaned.includes('bash') ||
      cleaned.includes('shell') ||
      cleaned.includes('zsh') ||
      cleaned.includes('sh') ||
      cleaned.includes('terminal') ||
      cleaned.includes('console') ||
      cleaned.includes('cmd') ||
      cleaned.includes('powershell')
    ) {
      return {
        lang: 'bash',
        displayName: 'Bash / Terminal',
        renderer: 'terminal',
        langColor: '#10b981',
        icon: '⚡',
      };
    }

    // 3. Python Execution Block
    if (cleaned.includes('python') || cleaned.includes('py')) {
      return {
        lang: 'python',
        displayName: 'Python 3',
        renderer: 'python',
        langColor: '#818cf8',
        icon: '🐍',
      };
    }

    // 4. JSON
    if (cleaned.includes('json')) {
      return {
        lang: 'json',
        displayName: 'JSON',
        renderer: 'json',
        langColor: '#fb923c',
        icon: '{ }',
      };
    }

    // 5. JavaScript / TypeScript
    if (cleaned.includes('javascript') || cleaned.includes('js') || cleaned.includes('jsx')) {
      return {
        lang: 'javascript',
        displayName: 'JavaScript',
        renderer: 'javascript',
        langColor: '#facc15',
        icon: '⚡',
      };
    }
    if (cleaned.includes('typescript') || cleaned.includes('ts') || cleaned.includes('tsx')) {
      return {
        lang: 'typescript',
        displayName: 'TypeScript',
        renderer: 'javascript',
        langColor: '#60a5fa',
        icon: '🔷',
      };
    }

    // 6. CSS
    if (cleaned.includes('css') || cleaned.includes('scss') || cleaned.includes('less')) {
      return {
        lang: 'css',
        displayName: 'CSS',
        renderer: 'css',
        langColor: '#38bdf8',
        icon: '🎨',
      };
    }

    // 7. SQL
    if (cleaned.includes('sql')) {
      return {
        lang: 'sql',
        displayName: 'SQL',
        renderer: 'sql',
        langColor: '#a78bfa',
        icon: '🗄️',
      };
    }

    return {
      lang: cleaned || 'plaintext',
      displayName: (cleaned || 'Code').toUpperCase(),
      renderer: 'generic',
      langColor: 'var(--accent-primary)',
      icon: '📄',
    };
  }

  /**
   * Fast, single-pass regex syntax highlighter (avoids corrupting injected <span> tags or &#039; entities)
   */
  function highlightSyntax(rawCode = '', renderer = 'generic') {
    const escaped = RAG.utils.escapeHtml(rawCode);

    if (renderer === 'terminal') {
      const lines = escaped.split('\n');
      return lines
        .map((line) => {
          const trimmed = line.trim();
          if (trimmed.startsWith('#')) {
            return `<span class="terminal-comment">${line}</span>`;
          }
          if (trimmed.length > 0) {
            return `<span class="terminal-prompt">$</span> <span class="terminal-cmd">${line}</span>`;
          }
          return line;
        })
        .join('\n');
    }

    if (renderer === 'python') {
      const pyRegex =
        /(&quot;&quot;&quot;[\s\S]*?&quot;&quot;&quot;|&#0?39;&#0?39;&#0?39;[\s\S]*?&#0?39;&#0?39;&#0?39;|&quot;(?:\\.|[^&\n]|&(?!quot;))*?&quot;|&#0?39;(?:\\.|[^&\n]|&(?!#0?39;))*?&#0?39;)|(&(?:amp|lt|gt|quot|#0?39);)|(#[^\n]*)|(@[a-zA-Z0-9_.]+)|\b(def|class|return|import|from|as|if|elif|else|while|for|in|try|except|finally|with|async|await|yield|pass|break|continue|lambda|and|or|not|is|None|True|False)\b|\b(print|len|range|str|int|float|list|dict|set|tuple|bool|super|type|open|enumerate|zip|map|filter)\b|\b(\d+(?:\.\d+)?)\b/g;
      return escaped.replace(pyRegex, (m, str, entity, comment, decorator, kw, builtin, num) => {
        if (entity) return entity;
        if (str) return `<span class="token-string">${str}</span>`;
        if (comment) return `<span class="token-comment">${comment}</span>`;
        if (decorator) return `<span class="token-decorator">${decorator}</span>`;
        if (kw) return `<span class="token-keyword">${kw}</span>`;
        if (builtin) return `<span class="token-builtin">${builtin}</span>`;
        if (num) return `<span class="token-number">${num}</span>`;
        return m;
      });
    }

    if (renderer === 'browser_preview' || renderer === 'html' || renderer === 'xml') {
      const htmlRegex =
        /(&lt;!--[\s\S]*?--&gt;)|(&lt;\/?[a-zA-Z0-9\-:]+)|([a-zA-Z\-:]+)=(&quot;[\s\S]*?&quot;|&#0?39;[\s\S]*?&#0?39;)/g;
      return escaped.replace(htmlRegex, (m, comment, tag, attrName, attrVal) => {
        if (comment) return `<span class="html-comment">${comment}</span>`;
        if (tag) return `<span class="html-tag">${tag}</span>`;
        if (attrName && attrVal) return `<span class="html-attr">${attrName}</span>=<span class="html-val">${attrVal}</span>`;
        return m;
      });
    }

    if (renderer === 'javascript') {
      const jsRegex =
        /(\/\/[^\n]*|\/\*[\s\S]*?\*\/)|(&quot;(?:\\.|[^&\n]|&(?!quot;))*?&quot;|&#0?39;(?:\\.|[^&\n]|&(?!#0?39;))*?&#0?39;|`[\s\S]*?`)|(&(?:amp|lt|gt|quot|#0?39);)|\b(const|let|var|function|return|import|export|from|default|class|extends|new|if|else|for|while|do|switch|case|break|continue|try|catch|finally|throw|async|await|yield|typeof|instanceof|void|null|undefined|true|false)\b|\b(\d+(?:\.\d+)?)\b/g;
      return escaped.replace(jsRegex, (m, comment, str, entity, kw, num) => {
        if (entity) return entity;
        if (comment) return `<span class="token-comment">${comment}</span>`;
        if (str) return `<span class="token-string">${str}</span>`;
        if (kw) return `<span class="token-keyword">${kw}</span>`;
        if (num) return `<span class="token-number">${num}</span>`;
        return m;
      });
    }

    return escaped;
  }

  /**
   * Build safe height-reporting script for sandboxed iframe previews
   */
  function buildResizeReporterScript(blockId) {
    if (!blockId) return '';
    return `<script>(function(){var id=${JSON.stringify(blockId)};function r(){if(!window.parent)return;var h=Math.max(document.documentElement?document.documentElement.scrollHeight:0,document.body?document.body.scrollHeight:0);if(h>0)window.parent.postMessage({type:'rag-preview-resize',blockId:id,height:h},'*');}window.addEventListener('load',r);if(typeof ResizeObserver!=='undefined'){try{new ResizeObserver(r).observe(document.documentElement);}catch(e){}}setTimeout(r,60);})();<\/script>`;
  }

  /**
   * Build complete sandbox iframe document with modern default styling
   */
  function buildIframeDocument(code = '', blockId = '') {
    const trimmed = (code || '').trim();
    const resizeScript = buildResizeReporterScript(blockId);

    if (trimmed.toLowerCase().includes('<html') || trimmed.toLowerCase().includes('<!doctype')) {
      if (!resizeScript) return trimmed;
      if (/<\/body>/i.test(trimmed)) {
        return trimmed.replace(/<\/body>/i, `${resizeScript}</body>`);
      }
      if (/<\/html>/i.test(trimmed)) {
        return trimmed.replace(/<\/html>/i, `${resizeScript}</html>`);
      }
      return `${trimmed}\n${resizeScript}`;
    }

    return `<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      margin: 16px;
      color: #1e293b;
      background: #ffffff;
      line-height: 1.55;
      font-size: 14px;
    }
    * { box-sizing: border-box; }
    table { border-collapse: collapse; width: 100%; margin: 10px 0; }
    th, td { border: 1px solid #cbd5e1; padding: 8px 10px; text-align: left; }
    th { background: #f1f5f9; font-weight: 600; }
  </style>
</head>
<body>
  ${trimmed}
  ${resizeScript}
</body>
</html>`;
  }

  /**
   * Update iframe preview safely without unnecessary reloads
   */
  function updateIframePreview(iframe, code, force = false) {
    if (!iframe) return;
    const blockId = iframe.id ? iframe.id.replace(/-iframe$/, '') : '';
    const currentHash = (iframe.id || 'preview') + '::' + code;
    if (!force && lastIframeContent.get(iframe.id) === currentHash) {
      return;
    }
    lastIframeContent.set(iframe.id, currentHash);
    iframe.srcdoc = buildIframeDocument(code, blockId);
  }

  /**
   * Initialize all browser preview iframes in a container
   */
  function initBrowserPreviewIframes(containerEl, debounce = false) {
    if (!containerEl) return;
    const hasIframeHint = containerEl.getElementsByClassName
      ? containerEl.getElementsByClassName('browser-preview-iframe').length > 0
      : true;
    if (!hasIframeHint) return;
    const iframes = containerEl.querySelectorAll('.browser-preview-iframe');
    if (!iframes.length) return;

    const doUpdate = () => {
      iframes.forEach((iframe) => {
        const blockId = iframe.id.replace('-iframe', '');
        const blockEl = document.getElementById(blockId);
        if (!blockEl) return;
        const codeEl = blockEl.querySelector('.browser-code-viewport code') || blockEl.querySelector('code');
        if (codeEl) {
          updateIframePreview(iframe, codeEl.textContent);
        }
      });
    };

    if (debounce) {
      const key = containerEl.dataset?.messageId || 'default';
      const prevTimer = iframeUpdateTimeouts.get(key);
      if (prevTimer) clearTimeout(prevTimer);
      iframeUpdateTimeouts.set(key, setTimeout(doUpdate, 120));
    } else {
      doUpdate();
    }
  }

  /**
   * Toggle between Browser Preview and Source Code viewports
   */
  function togglePreviewTab(btn, blockId, tab) {
    window.__activePreviewTabs = window.__activePreviewTabs || {};
    window.__activePreviewTabs[blockId] = tab;

    const container = document.getElementById(blockId);
    if (!container) return;

    const previewView = container.querySelector('.browser-preview-viewport');
    const codeView = container.querySelector('.browser-code-viewport');
    const addressBar = container.querySelector('.browser-address-bar');
    const allTabBtns = container.querySelectorAll('.preview-tab-btn');

    allTabBtns.forEach((b) => {
      b.classList.toggle('active', b.dataset.tab === tab);
    });

    if (tab === 'preview') {
      if (previewView) previewView.style.display = 'block';
      if (addressBar) addressBar.style.display = 'flex';
      if (codeView) codeView.style.display = 'none';
      const iframe = container.querySelector('.browser-preview-iframe');
      const codeEl = container.querySelector('.browser-code-viewport code');
      if (iframe && codeEl) {
        updateIframePreview(iframe, codeEl.textContent, true);
      }
    } else {
      if (previewView) previewView.style.display = 'none';
      if (addressBar) addressBar.style.display = 'none';
      if (codeView) codeView.style.display = 'block';
    }
  }

  /**
   * Open live preview in a standalone browser window/tab
   */
  function openInNewTab(blockId) {
    const container = document.getElementById(blockId);
    if (!container) return;
    const codeEl = container.querySelector('.browser-code-viewport code') || container.querySelector('code');
    if (!codeEl) return;
    const html = codeEl.textContent || '';
    const fullHtml = buildIframeDocument(html);
    const blob = new Blob([fullHtml], { type: 'text/html' });
    const url = URL.createObjectURL(blob);
    window.open(url, '_blank');
  }

  /**
   * Force refresh of a specific browser preview iframe
   */
  function refreshPreview(blockId) {
    const container = document.getElementById(blockId);
    if (!container) return;
    const iframe = container.querySelector('.browser-preview-iframe');
    const codeEl = container.querySelector('.browser-code-viewport code') || container.querySelector('code');
    if (iframe && codeEl) {
      updateIframePreview(iframe, codeEl.textContent, true);
    }
  }

  /**
   * Render a specific code block HTML according to its specialized renderer
   */
  function renderCodeBlockHtml(block, options = {}) {
    const { langInfo, code, isStreaming, blockId } = block;
    const activeTab = window.__activePreviewTabs?.[blockId] || 'preview';
    const highlighted = highlightSyntax(code, langInfo.renderer);
    const streamCursorHtml = isStreaming ? '<span class="streaming-cursor"></span>' : '';

    // SPECIFIC RENDERER 1: Browser Preview for HTML
    if (langInfo.renderer === 'browser_preview') {
      return `
        <div class="code-block-container browser-preview-container" id="${blockId}">
          <div class="code-block-header browser-preview-header">
            <div class="preview-header-left">
              <div class="window-controls">
                <span class="win-dot dot-red"></span>
                <span class="win-dot dot-yellow"></span>
                <span class="win-dot dot-green"></span>
              </div>
              <div class="preview-title-badge">
                <span class="preview-icon">🌐</span>
                <span class="preview-lang-text">HTML — BROWSER PREVIEW</span>
              </div>
              ${isStreaming ? '<span class="live-stream-badge"><span class="live-dot"></span> LIVE RENDERING</span>' : '<span class="live-stream-badge compiled"><span class="live-dot-static"></span> PREVIEW READY</span>'}
            </div>
            <div class="preview-header-actions">
              <div class="preview-tab-pills" role="tablist">
                <button type="button" class="preview-tab-btn ${activeTab === 'preview' ? 'active' : ''}" data-tab="preview" onclick="window.togglePreviewTab(this, '${blockId}', 'preview')" title="Switch to rendered browser view">
                  <span>🖥️ Browser Preview</span>
                </button>
                <button type="button" class="preview-tab-btn ${activeTab === 'code' ? 'active' : ''}" data-tab="code" onclick="window.togglePreviewTab(this, '${blockId}', 'code')" title="Switch to HTML source code view">
                  <span>&lt;/&gt; HTML Source</span>
                </button>
              </div>
              <button type="button" class="code-action-btn" onclick="window.openInNewTab('${blockId}')" title="Open preview in new browser window">
                <span>↗️ Popout</span>
              </button>
              <button type="button" class="code-copy-btn" onclick="window.copyCode(this, '${blockId}')" title="Copy HTML code">
                <span class="copy-icon">📋</span>
                <span class="copy-label">Copy</span>
              </button>
            </div>
          </div>

          <!-- Browser Address Mockup -->
          <div class="browser-address-bar" style="${activeTab === 'code' ? 'display: none;' : ''}">
            <div class="browser-nav-icons">
              <button type="button" class="nav-btn" title="Back" disabled>‹</button>
              <button type="button" class="nav-btn" title="Forward" disabled>›</button>
              <button type="button" class="nav-btn nav-reload" onclick="window.refreshPreview('${blockId}')" title="Reload preview">↻</button>
            </div>
            <div class="browser-url-pill">
              <span class="url-lock">🔒</span>
              <span class="url-text">preview://localhost:3000/index.html</span>
            </div>
            <div class="browser-viewport-badge">Live DOM Sandbox</div>
          </div>

          <!-- Tab 1: Live Browser Preview -->
          <div class="browser-preview-viewport" id="${blockId}-preview" style="${activeTab === 'code' ? 'display: none;' : ''}">
            <iframe class="browser-preview-iframe" id="${blockId}-iframe" sandbox="allow-scripts allow-modals" loading="lazy" title="Live HTML Preview"></iframe>
          </div>

          <!-- Tab 2: Monospace HTML Code -->
          <div class="browser-code-viewport" id="${blockId}-code" style="${activeTab === 'preview' ? 'display: none;' : ''}">
            <pre><code class="language-html">${highlighted}${streamCursorHtml}</code></pre>
          </div>
        </div>
      `;
    }

    // SPECIFIC RENDERER 2: Terminal / Bash Commands
    if (langInfo.renderer === 'terminal') {
      return `
        <div class="code-block-container terminal-block-container" id="${blockId}">
          <div class="code-block-header terminal-header">
            <div class="terminal-header-left">
              <div class="window-controls">
                <span class="win-dot dot-red"></span>
                <span class="win-dot dot-yellow"></span>
                <span class="win-dot dot-green"></span>
              </div>
              <div class="terminal-title-badge">
                <span class="terminal-icon">⚡</span>
                <span class="terminal-lang-text">BASH / TERMINAL</span>
              </div>
              ${isStreaming ? '<span class="live-stream-badge terminal-stream"><span class="live-dot"></span> STREAMING</span>' : ''}
            </div>
            <div class="terminal-header-actions">
              <button type="button" class="code-copy-btn" onclick="window.copyCode(this, '${blockId}')" title="Copy command snippet">
                <span class="copy-icon">📋</span>
                <span class="copy-label">Copy</span>
              </button>
            </div>
          </div>
          <pre class="terminal-pre"><code class="language-bash terminal-code">${highlighted}${streamCursorHtml}</code></pre>
        </div>
      `;
    }

    // SPECIFIC RENDERER 3: Python Script Block
    if (langInfo.renderer === 'python') {
      return `
        <div class="code-block-container python-block-container" id="${blockId}">
          <div class="code-block-header python-header">
            <div class="python-header-left">
              <div class="window-controls">
                <span class="win-dot dot-red"></span>
                <span class="win-dot dot-yellow"></span>
                <span class="win-dot dot-green"></span>
              </div>
              <div class="python-title-badge">
                <span class="python-icon">🐍</span>
                <span class="python-lang-text">PYTHON 3</span>
              </div>
              ${isStreaming ? '<span class="live-stream-badge python-stream"><span class="live-dot"></span> RUNNING</span>' : ''}
            </div>
            <div class="python-header-actions">
              <button type="button" class="code-copy-btn" onclick="window.copyCode(this, '${blockId}')" title="Copy python script">
                <span class="copy-icon">📋</span>
                <span class="copy-label">Copy</span>
              </button>
            </div>
          </div>
          <pre class="python-pre"><code class="language-python">${highlighted}${streamCursorHtml}</code></pre>
        </div>
      `;
    }

    // Standard / Generic Code Block
    return `
      <div class="code-block-container standard-code-container" id="${blockId}">
        <div class="code-block-header standard-code-header">
          <div class="code-header-left">
            <div class="window-controls">
              <span class="win-dot dot-red"></span>
              <span class="win-dot dot-yellow"></span>
              <span class="win-dot dot-green"></span>
            </div>
            <span class="code-lang-label">
              <span class="lang-color-dot" style="background:${langInfo.langColor || 'var(--accent-primary)'};"></span>
              ${RAG.utils.escapeHtml(langInfo.displayName)}
            </span>
            ${isStreaming ? '<span class="live-stream-badge"><span class="live-dot"></span> STREAMING</span>' : ''}
          </div>
          <div class="code-header-actions">
            <button type="button" class="code-copy-btn" onclick="window.copyCode(this, '${blockId}')" title="Copy code snippet">
              <span class="copy-icon">📋</span>
              <span class="copy-label">Copy</span>
            </button>
          </div>
        </div>
        <pre><code class="language-${RAG.utils.escapeHtml(langInfo.lang)}">${highlighted}${streamCursorHtml}</code></pre>
      </div>
    `;
  }

  /**
   * Split raw text into alternating markdown text and code/HTML preview blocks.
   * Handles fenced blocks (``` or ~~~), un-fenced full HTML documents (<!DOCTYPE html> / <html>),
   * and actively open blocks during streaming using deterministic block IDs.
   */
  function parseContentBlocks(rawText = '', isStreamingActive = false, messageId = '') {
    const blocks = [];
    let pos = 0;
    const len = rawText.length;
    let blockCounter = 0;
    const stablePrefix = messageId
      ? String(messageId).replace(/[^a-zA-Z0-9_-]/g, '')
      : `m_${hashString(rawText.slice(0, 120) + ':' + len)}`;

    function pushMarkdownOrRawHtml(segment, segIsStreaming) {
      if (!segment) return;
      let segPos = 0;
      const segLen = segment.length;

      while (segPos < segLen) {
        const sub = segment.slice(segPos);
        const htmlStartMatch = sub.match(/(?:^|\n)[ \t]*(<!DOCTYPE\s+html\b[^>]*>|<html(?:\s[^>]*)?>)/i);
        if (!htmlStartMatch) {
          blocks.push({ type: 'markdown', content: sub });
          break;
        }

        const relIdx = htmlStartMatch.index;
        const nlOffset = htmlStartMatch[0].startsWith('\n') ? 1 : 0;
        const actualStart = segPos + relIdx + nlOffset;

        if (actualStart > segPos) {
          const before = segment.slice(segPos, actualStart);
          if (before) blocks.push({ type: 'markdown', content: before });
        }

        const fromHtml = segment.slice(actualStart);
        const htmlEndMatch = fromHtml.match(/<\/html\s*>/i);

        if (htmlEndMatch) {
          const endIdx = htmlEndMatch.index + htmlEndMatch[0].length;
          const htmlCode = fromHtml.slice(0, endIdx);
          blockCounter++;
          blocks.push({
            type: 'code',
            langInfo: normalizeLanguage('html'),
            code: htmlCode,
            isStreaming: false,
            blockId: `code-block-${stablePrefix}-${blockCounter}`,
          });
          segPos = actualStart + endIdx;
        } else if (segIsStreaming || /<!DOCTYPE\s+html/i.test(fromHtml) || /<body\b|<head\b|<style\b/i.test(fromHtml)) {
          blockCounter++;
          blocks.push({
            type: 'code',
            langInfo: normalizeLanguage('html'),
            code: fromHtml,
            isStreaming: segIsStreaming,
            blockId: `code-block-${stablePrefix}-${blockCounter}`,
          });
          segPos = segLen;
        } else {
          blocks.push({ type: 'markdown', content: fromHtml });
          segPos = segLen;
        }
      }
    }

    while (pos < len) {
      const rest = rawText.slice(pos);
      const openRegex = /(?:^|\n)([ \t]*)(`{3,}|~{3,})([a-zA-Z0-9_\-#+|.`]*)[ \t]*(?:\r?\n|$)/;
      let openMatch = rest.match(openRegex);

      if (!openMatch) {
        const looseOpenRegex = /([ \t]*)(`{3,}|~{3,})([a-zA-Z0-9_\-#+|.`]*)[ \t]*(?:\r?\n|$)/;
        const looseMatch = rest.match(looseOpenRegex);
        if (looseMatch && looseMatch.index === 0) {
          openMatch = looseMatch;
        }
      }

      if (!openMatch) {
        pushMarkdownOrRawHtml(rest, isStreamingActive);
        break;
      }

      const matchRelativeIdx = openMatch.index;
      const leadingNewlineOffset = openMatch[0].startsWith('\n') ? 1 : 0;
      const actualOpenIdx = pos + matchRelativeIdx + leadingNewlineOffset;

      if (actualOpenIdx > pos) {
        const textBefore = rawText.slice(pos, actualOpenIdx);
        pushMarkdownOrRawHtml(textBefore, false);
      }

      const indentStr = openMatch[1] || '';
      const fenceChar = openMatch[2][0];
      const fenceLen = openMatch[2].length;
      const rawLang = openMatch[3] || '';
      const langInfo = normalizeLanguage(rawLang);
      const codeStartPos = pos + matchRelativeIdx + openMatch[0].length;
      blockCounter++;
      const blockId = `code-block-${stablePrefix}-${blockCounter}`;

      const restCode = rawText.slice(codeStartPos);
      const closeRegex = new RegExp(`(?:^|\\n)[ \\t]*${fenceChar}{${fenceLen},}[a-zA-Z0-9_\\-#+|.\`]*[ \\t]*(?:\\r?\\n|$)`);
      const closeMatch = restCode.match(closeRegex);

      if (closeMatch) {
        const codeEndRelativeIdx = closeMatch.index + (closeMatch[0].startsWith('\n') ? 1 : 0);
        let code = restCode.slice(0, codeEndRelativeIdx);

        if (indentStr.length > 0) {
          const indentRegex = new RegExp(`^[ \\t]{1,${indentStr.length}}`, 'gm');
          code = code.replace(indentRegex, '');
        }

        blocks.push({
          type: 'code',
          langInfo,
          code,
          isStreaming: false,
          blockId,
        });
        pos = codeStartPos + closeMatch.index + closeMatch[0].length;
      } else {
        let code = restCode;
        if (indentStr.length > 0) {
          const indentRegex = new RegExp(`^[ \\t]{1,${indentStr.length}}`, 'gm');
          code = code.replace(indentRegex, '');
        }

        blocks.push({
          type: 'code',
          langInfo,
          code,
          isStreaming: isStreamingActive,
          blockId,
        });
        pos = len;
      }
    }

    return blocks;
  }

  const ALLOWED_HTML_TAGS = new Set([
    'div', 'span', 'p', 'br', 'hr',
    'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
    'strong', 'b', 'em', 'i', 'u', 's', 'del', 'ins', 'mark', 'small', 'sup', 'sub', 'kbd',
    'code', 'pre', 'blockquote',
    'ul', 'ol', 'li', 'dl', 'dt', 'dd',
    'table', 'caption', 'thead', 'tbody', 'tfoot', 'tr', 'th', 'td',
    'details', 'summary', 'a', 'figure', 'figcaption',
  ]);

  const STRIP_HTML_TAGS = new Set([
    'script', 'style', 'iframe', 'frame', 'frameset', 'object', 'embed', 'applet',
    'form', 'input', 'textarea', 'select', 'option', 'button',
    'link', 'meta', 'base', 'noscript', 'template',
  ]);

  const BLOCK_CONTAINER_TAGS = new Set([
    'table', 'details', 'div', 'ul', 'ol', 'dl', 'blockquote', 'figure',
  ]);

  const ALLOWED_HTML_ATTRS = new Set([
    'class', 'title', 'colspan', 'rowspan', 'align', 'open', 'value',
    'href', 'target', 'rel', 'style', 'role', 'tabindex', 'aria-label',
    'data-cite-reg', 'data-cite-idx',
  ]);

  const ALLOWED_CSS_PROPS = new Set([
    'color', 'background', 'background-color',
    'border', 'border-top', 'border-right', 'border-bottom', 'border-left', 'border-color', 'border-radius',
    'padding', 'padding-top', 'padding-right', 'padding-bottom', 'padding-left',
    'margin', 'margin-top', 'margin-right', 'margin-bottom', 'margin-left',
    'font-weight', 'font-style', 'font-size', 'text-align', 'text-decoration',
    'display', 'gap', 'align-items', 'justify-content', 'flex-wrap',
    'width', 'max-width', 'line-height', 'list-style', 'white-space',
  ]);

  function isSafeHref(rawHref = '') {
    const cleaned = String(rawHref || '').replace(/[\u0000-\u001f\u007f\s]+/g, '').toLowerCase();
    if (!cleaned) return false;
    if (cleaned.startsWith('/') || cleaned.startsWith('#') || cleaned.startsWith('./') || cleaned.startsWith('../')) {
      return true;
    }
    return cleaned.startsWith('https://') || cleaned.startsWith('http://') || cleaned.startsWith('mailto:');
  }

  function sanitizeInlineStyle(rawStyle = '') {
    const safeDecls = [];
    String(rawStyle || '').split(';').forEach((decl) => {
      const colonIdx = decl.indexOf(':');
      if (colonIdx <= 0) return;
      const prop = decl.slice(0, colonIdx).trim().toLowerCase();
      const val = decl.slice(colonIdx + 1).trim();
      if (!ALLOWED_CSS_PROPS.has(prop) || !val) return;
      if (/url\s*\(|expression\s*\(|javascript:|vbscript:|@import|-moz-binding|behavior/i.test(val)) return;
      safeDecls.push(`${prop}: ${val}`);
    });
    return safeDecls.join('; ');
  }

  /**
   * Strict DOM-based allowlist HTML sanitizer for inline/mixed LLM responses
   */
  function sanitizeHtmlFragment(rawHtml = '') {
    if (!rawHtml) return '';
    if (typeof DOMParser === 'undefined') {
      return rawHtml.replace(/<(script|style|iframe|object|embed|form)[\s\S]*?<\/\1>/gi, '');
    }

    const doc = new DOMParser().parseFromString(rawHtml, 'text/html');
    const body = doc.body;
    if (!body) return '';

    function cleanNode(node) {
      if (node.nodeType === 3) {
        return doc.createTextNode(node.nodeValue || '');
      }
      if (node.nodeType !== 1) {
        return null;
      }

      const tag = node.tagName.toLowerCase();
      if (STRIP_HTML_TAGS.has(tag)) {
        return null;
      }

      if (!ALLOWED_HTML_TAGS.has(tag)) {
        const frag = doc.createDocumentFragment();
        Array.from(node.childNodes).forEach((child) => {
          const cleaned = cleanNode(child);
          if (cleaned) frag.appendChild(cleaned);
        });
        return frag;
      }

      const el = doc.createElement(tag);
      Array.from(node.attributes).forEach((attr) => {
        const name = attr.name.toLowerCase();
        if (name.startsWith('on') || name === 'srcdoc' || !ALLOWED_HTML_ATTRS.has(name)) {
          return;
        }
        if (name === 'href') {
          if (tag === 'a' && isSafeHref(attr.value)) {
            el.setAttribute('href', attr.value.trim());
          }
          return;
        }
        if (name === 'style') {
          const safeStyle = sanitizeInlineStyle(attr.value);
          if (safeStyle) el.setAttribute('style', safeStyle);
          return;
        }
        if (name === 'class') {
          const safeCls = attr.value.replace(/[^a-zA-Z0-9_\-\s]/g, '').trim();
          if (safeCls) el.setAttribute('class', safeCls);
          return;
        }
        el.setAttribute(name, attr.value);
      });

      if (tag === 'a' && el.hasAttribute('href')) {
        const href = el.getAttribute('href') || '';
        if (href.startsWith('http://') || href.startsWith('https://')) {
          el.setAttribute('target', '_blank');
          el.setAttribute('rel', 'noopener noreferrer');
        }
      }

      Array.from(node.childNodes).forEach((child) => {
        const cleaned = cleanNode(child);
        if (cleaned) el.appendChild(cleaned);
      });
      return el;
    }

    const out = doc.createElement('div');
    Array.from(body.childNodes).forEach((child) => {
      const cleaned = cleanNode(child);
      if (cleaned) out.appendChild(cleaned);
    });
    return out.innerHTML;
  }

  const ALLOWED_TAG_SPLIT_REGEX =
    /(<\/?(?:div|span|p|br|hr|h[1-6]|strong|b|em|i|u|s|del|ins|mark|small|sup|sub|kbd|code|pre|blockquote|ul|ol|li|dl|dt|dd|table|caption|thead|tbody|tfoot|tr|th|td|details|summary|a|figure|figcaption)(?:\s[^<>]*)?\/?>)/gi;

  /**
   * Apply inline markdown formatting + citation pills ONLY on non-tag text segments
   */
  function applyInlineFormatting(text, citations = [], regKey = '') {
    if (!text) return '';
    const parts = text.split(ALLOWED_TAG_SPLIT_REGEX);
    return parts
      .map((part) => {
        if (!part) return '';
        if (part.startsWith('<') && part.endsWith('>') && ALLOWED_TAG_SPLIT_REGEX.test(part)) {
          ALLOWED_TAG_SPLIT_REGEX.lastIndex = 0;
          return part;
        }
        ALLOWED_TAG_SPLIT_REGEX.lastIndex = 0;

        let s = part;
        // Bold & Italic (word-boundary safe for underscores so snake_case identifiers stay intact)
        s = s.replace(/\*\*\*(.+?)\*\*\*/g, '<strong><em>$1</em></strong>');
        s = s.replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>');
        s = s.replace(/\*([^\*\n]+?)\*/g, '<em>$1</em>');
        s = s.replace(/(^|[\s(>])__([^_\n]+?)__(?=[\s.,;:!?<)]|$)/g, '$1<strong>$2</strong>');
        s = s.replace(/(^|[\s(>])_([^_\n]+?)_(?=[\s.,;:!?<)]|$)/g, '$1<em>$2</em>');

        // Markdown links with scheme validation
        s = s.replace(/\[([^\]]+)\]\(([^)]+)\)/g, (m, label, url) => {
          const trimmedUrl = (url || '').trim();
          if (!isSafeHref(trimmedUrl)) {
            return RAG.utils.escapeHtml(label);
          }
          return `<a href="${RAG.utils.escapeHtml(trimmedUrl)}" target="_blank" rel="noopener noreferrer">${label}</a>`;
        });

        // Inline citations: supports [1] and [1, 2]
        if (citations && citations.length > 0 && regKey) {
          s = s.replace(/\[(\d+(?:\s*,\s*\d+)*)\]/g, (match, group) => {
            const nums = group.split(',').map((n) => n.trim());
            const rendered = nums.map((num) => {
              const idx = parseInt(num, 10) - 1;
              const citation = citations[idx];
              if (citation) {
                const title = RAG.utils.escapeHtml(`${citation.filename || 'Document'} (Page ${citation.page || 1} - Click to inspect evidence proof)`);
                return `<span class="inline-citation" data-cite-reg="${regKey}" data-cite-idx="${idx}" role="button" tabindex="0" title="${title}">[${num}]</span>`;
              }
              return `[${num}]`;
            });
            return rendered.join(' ');
          });
        }

        return s;
      })
      .join('');
  }

  /**
   * Render nested markdown lists (supports indented sub-items)
   */
  function renderMarkdownList(listLines, citations, regKey) {
    const rootItems = [];
    const stack = [];

    listLines.forEach((line) => {
      const m = line.match(/^([ \t]*)(?:([-*•])|(\d+)\.)\s+(.*)$/);
      if (!m) return;
      const indent = m[1].replace(/\t/g, '  ').length;
      const ordered = Boolean(m[3]);
      const startNum = ordered ? parseInt(m[3], 10) : 1;
      const htmlContent = applyInlineFormatting(m[4], citations, regKey);

      while (stack.length > 0 && indent < stack[stack.length - 1].indent) {
        stack.pop();
      }

      if (stack.length === 0 || indent > stack[stack.length - 1].indent) {
        const listObj = { ordered, indent, items: [] };
        if (stack.length === 0) {
          rootItems.push(listObj);
        } else {
          const parentItems = stack[stack.length - 1].items;
          if (parentItems.length > 0) {
            parentItems[parentItems.length - 1].children.push(listObj);
          } else {
            rootItems.push(listObj);
          }
        }
        stack.push(listObj);
      } else if (stack[stack.length - 1].ordered !== ordered) {
        stack.pop();
        const listObj = { ordered, indent, items: [] };
        if (stack.length === 0) {
          rootItems.push(listObj);
        } else {
          const parentItems = stack[stack.length - 1].items;
          if (parentItems.length > 0) {
            parentItems[parentItems.length - 1].children.push(listObj);
          } else {
            rootItems.push(listObj);
          }
        }
        stack.push(listObj);
      }

      stack[stack.length - 1].items.push({ html: htmlContent, value: startNum, children: [] });
    });

    function serializeList(listObj) {
      const tag = listObj.ordered ? 'ol' : 'ul';
      const inner = listObj.items
        .map((item) => {
          const valAttr = listObj.ordered ? ` class="ol-item" value="${item.value}"` : '';
          const childHtml = item.children.map(serializeList).join('');
          return `<li${valAttr}>${item.html}${childHtml}</li>`;
        })
        .join('');
      return `<${tag}>${inner}</${tag}>`;
    }

    return rootItems.map(serializeList).join('');
  }

  /**
   * Render non-code markdown + safe inline/block HTML segments (headings, bold, lists, tables, HTML, citations)
   */
  function renderMarkdownSegment(rawText, citations = [], options = {}) {
    if (!rawText) return '';

    // Register citations once per segment/message if present (stable key prevents registry leaks during streaming)
    let regKey = '';
    if (citations && citations.length > 0) {
      regKey = options.messageId
        ? `cite_${String(options.messageId).replace(/[^a-zA-Z0-9_-]/g, '')}`
        : `cite_${Math.floor(Math.random() * 1000000)}`;
      global.__citationsRegistry = global.__citationsRegistry || {};
      global.__citationsRegistry[regKey] = { citations, query: RAG.state?.lastUserQuery || '' };
    }

    // Fast incremental chunk caching during streaming for long multi-paragraph segments
    if (options.isStreaming && rawText.length > 240 && !options._skipChunkSplit) {
      const citTag = citations ? citations.length : 0;
      const msgTag = options.messageId || '';
      const renderedParts = [];
      let chunkStart = 0;
      let searchPos = 0;

      while (searchPos < rawText.length) {
        const sepIdx = rawText.indexOf('\n\n', searchPos);
        if (sepIdx === -1) break;
        const candidate = rawText.slice(chunkStart, sepIdx);
        // Only split at blank-line boundaries that contain no HTML/pre container tags
        if (candidate && !/<(?:pre|script|style|table|details|div|ul|ol|dl|blockquote|figure)\b/i.test(candidate)) {
          const cKey = `${msgTag}:${citTag}:${candidate.length}:${hashString(candidate)}`;
          let partHtml = streamChunkCache.get(cKey);
          if (partHtml === undefined) {
            partHtml = renderMarkdownSegment(candidate, citations, {
              ...options,
              isStreaming: false,
              _skipChunkSplit: true,
            });
            cacheSetBounded(streamChunkCache, cKey, partHtml, 300);
          }
          if (partHtml) renderedParts.push(partHtml);
          chunkStart = sepIdx + 2;
        }
        searchPos = sepIdx + 2;
      }

      if (chunkStart > 0) {
        const tailText = rawText.slice(chunkStart);
        if (tailText) {
          const tailHtml = renderMarkdownSegment(tailText, citations, {
            ...options,
            _skipChunkSplit: true,
          });
          if (tailHtml) renderedParts.push(tailHtml);
        }
        return renderedParts.join('\n');
      }
    }

    let text = rawText;

    // 1. Strip dangerous raw HTML tags (<script>, <style>, <iframe>, etc.) before processing
    text = text.replace(/<(script|style|iframe|frame|frameset|object|embed|applet|form|noscript|template)\b[^>]*>[\s\S]*?<\/\1>/gi, '');
    text = text.replace(/<(script|style|iframe|frame|frameset|object|embed|applet|form|input|textarea|select|button|link|meta|base)\b[^>]*\/?>/gi, '');

    // 2. If streaming, escape an incomplete trailing HTML tag so DOMParser doesn't swallow subsequent output
    if (options.isStreaming) {
      text = text.replace(/<\/?[a-zA-Z][a-zA-Z0-9-]*(?:\s[^>]*)?$/, (m) => RAG.utils.escapeHtml(m));
    }

    // 3. Protect inline code spans (`...`) before HTML/markdown processing
    const inlineCodes = [];
    text = text.replace(/`([^`\n]+)`/g, (_, code) => {
      const idx = inlineCodes.length;
      inlineCodes.push(`<code>${RAG.utils.escapeHtml(code)}</code>`);
      return `@@RAGINLINECODE_${idx}@@`;
    });

    // 4. Escape unknown/non-allowlisted tags (e.g., <String>, <T>, <retrieved_context>)
    text = text.replace(/<(\/?)([a-zA-Z][a-zA-Z0-9-]*)(\s[^<>]*)?(\/?)>/g, (full, slash, tagName, attrs, selfClose) => {
      if (ALLOWED_HTML_TAGS.has(tagName.toLowerCase())) {
        return full;
      }
      return RAG.utils.escapeHtml(full);
    });
    // Also escape bare '<' followed by non-tag character (e.g., 'x < 5' or 'x<5')
    text = text.replace(/<(?![\/a-zA-Z])/g, '&lt;');

    // 5. Extract <pre>...</pre> HTML blocks intact
    const protectedBlocks = [];
    text = text.replace(/<pre\b[^>]*>[\s\S]*?<\/pre>/gi, (match) => {
      const idx = protectedBlocks.length;
      protectedBlocks.push(sanitizeHtmlFragment(match));
      return `\n\n@@RAGHTMLBLOCK_${idx}@@\n\n`;
    });

    // 6. Extract GFM Markdown tables (render inline markdown, <br>, and citations inside cells)
    text = text.replace(
      /((?:^|\n)[ \t]*\|?[^\n]*\|[^\n]*\r?\n[ \t]*\|?[\s:]*-{2,}[\s:]*(?:\|[\s:]*-{2,}[\s:]*)+\|?[ \t]*(?:\r?\n[ \t]*\|?[^\n]*\|[^\n]*)*)/g,
      (match) => {
        const lines = match.trim().split(/\r?\n/).filter((l) => l.includes('|'));
        if (lines.length < 2) return match;
        const splitRow = (line) => {
          let trimmed = line.trim();
          if (trimmed.startsWith('|')) trimmed = trimmed.slice(1);
          if (trimmed.endsWith('|')) trimmed = trimmed.slice(0, -1);
          return trimmed.split('|').map((c) => c.trim());
        };
        const headerCells = splitRow(lines[0]);
        const bodyRows = lines.slice(2).map(splitRow);

        let tableHtml = `<div class="markdown-table-wrapper"><table class="markdown-table"><thead><tr>`;
        headerCells.forEach((h) => {
          tableHtml += `<th>${applyInlineFormatting(h, citations, regKey)}</th>`;
        });
        tableHtml += `</tr></thead><tbody>`;
        bodyRows.forEach((row) => {
          tableHtml += `<tr>`;
          for (let cIdx = 0; cIdx < Math.max(row.length, headerCells.length); cIdx++) {
            const cell = row[cIdx] !== undefined ? row[cIdx] : '';
            tableHtml += `<td>${applyInlineFormatting(cell, citations, regKey)}</td>`;
          }
          tableHtml += `</tr>`;
        });
        tableHtml += `</tbody></table></div>`;

        const idx = protectedBlocks.length;
        protectedBlocks.push(tableHtml);
        return `\n\n@@RAGHTMLBLOCK_${idx}@@\n\n`;
      }
    );

    // 7. Extract balanced top-level multi-line HTML block containers (<table>, <details>, <div>, <ul>, <ol>, <dl>, <blockquote>, <figure>)
    const lines = text.split(/\r?\n/);
    const processedLines = [];
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      const openBlockMatch = line.match(/^\s*<(table|details|div|ul|ol|dl|blockquote|figure)\b[^>]*>/i);
      if (openBlockMatch) {
        const tag = openBlockMatch[1].toLowerCase();
        if (BLOCK_CONTAINER_TAGS.has(tag)) {
          let depth = 0;
          const openRe = new RegExp(`<${tag}\\b[^>]*>`, 'gi');
          const closeRe = new RegExp(`<\\/${tag}\\s*>`, 'gi');
          const chunk = [];
          let j = i;
          for (; j < lines.length; j++) {
            const cur = lines[j];
            chunk.push(cur);
            const opens = (cur.match(openRe) || []).length;
            const closes = (cur.match(closeRe) || []).length;
            depth += opens - closes;
            if (depth <= 0) break;
          }
          const rawHtmlBlock = chunk.join('\n');
          const formattedHtmlBlock = applyInlineFormatting(rawHtmlBlock, citations, regKey);
          const idx = protectedBlocks.length;
          protectedBlocks.push(formattedHtmlBlock);
          processedLines.push(`@@RAGHTMLBLOCK_${idx}@@`);
          i = j;
          continue;
        }
      }
      processedLines.push(line);
    }

    // 8. Block-level Markdown parsing on remaining lines
    const htmlChunks = [];
    let paraLines = [];

    function flushParagraph() {
      if (paraLines.length === 0) return;
      const joined = paraLines.join('<br>');
      paraLines = [];
      const trimmed = joined.trim();
      if (!trimmed) return;
      if (/^@@RAGHTMLBLOCK_\d+@@$/.test(trimmed)) {
        htmlChunks.push(trimmed);
      } else {
        htmlChunks.push(`<p>${applyInlineFormatting(joined, citations, regKey)}</p>`);
      }
    }

    for (let i = 0; i < processedLines.length; i++) {
      const line = processedLines[i];
      const trimmed = line.trim();

      if (!trimmed) {
        flushParagraph();
        continue;
      }

      if (/^@@RAGHTMLBLOCK_\d+@@$/.test(trimmed)) {
        flushParagraph();
        htmlChunks.push(trimmed);
        continue;
      }

      // Standalone single-line block HTML (e.g., <h3>Title</h3>, <hr>, <p>...</p>)
      if (/^<(?:h[1-6]|p|hr|br)\b[^>]*>(?:.*<\/(?:h[1-6]|p)>)?$/i.test(trimmed)) {
        flushParagraph();
        htmlChunks.push(applyInlineFormatting(trimmed, citations, regKey));
        continue;
      }

      // Horizontal rule
      if (/^(?:-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
        flushParagraph();
        htmlChunks.push('<hr>');
        continue;
      }

      // Headings
      const headingMatch = line.match(/^(#{1,4})\s+(.*)$/);
      if (headingMatch) {
        flushParagraph();
        const level = headingMatch[1].length;
        htmlChunks.push(`<h${level}>${applyInlineFormatting(headingMatch[2], citations, regKey)}</h${level}>`);
        continue;
      }

      // Consecutive blockquotes
      if (/^>\s?/.test(line)) {
        flushParagraph();
        const quoteLines = [];
        while (i < processedLines.length && /^>\s?/.test(processedLines[i])) {
          quoteLines.push(processedLines[i].replace(/^>\s?/, ''));
          i++;
        }
        i--;
        htmlChunks.push(`<blockquote>${applyInlineFormatting(quoteLines.join('<br>'), citations, regKey)}</blockquote>`);
        continue;
      }

      // Ordered / unordered lists (including indented sub-items)
      if (/^[ \t]*(?:[-*•]|\d+\.)\s+/.test(line)) {
        flushParagraph();
        const listLines = [];
        while (i < processedLines.length && /^[ \t]*(?:[-*•]|\d+\.)\s+/.test(processedLines[i])) {
          listLines.push(processedLines[i]);
          i++;
        }
        i--;
        htmlChunks.push(renderMarkdownList(listLines, citations, regKey));
        continue;
      }

      paraLines.push(line);
    }
    flushParagraph();

    let assembled = htmlChunks.join('\n');

    // 9. Reinsert protected HTML blocks and inline code spans
    assembled = assembled.replace(/@@RAGHTMLBLOCK_(\d+)@@/g, (_, idx) => protectedBlocks[Number(idx)] || '');
    assembled = assembled.replace(/@@RAGINLINECODE_(\d+)@@/g, (_, idx) => inlineCodes[Number(idx)] || '');

    // 10. Final strict allowlist sanitization pass
    return sanitizeHtmlFragment(assembled);
  }

  /**
   * Main Markdown Renderer with Delimiter & Streaming Block Support
   */
  function renderMarkdown(rawText, citations = [], options = {}) {
    if (!rawText) return '';
    const isStreaming = Boolean(options.isStreaming);
    const messageId = options.messageId || '';

    // Fast cache for completed messages
    const cacheKey = !isStreaming && !messageId && rawText.length < 800 ? `${rawText}:${citations.length}` : null;
    if (cacheKey && markdownCache.has(cacheKey)) {
      return markdownCache.get(cacheKey);
    }

    const parsedBlocks = parseContentBlocks(rawText, isStreaming, messageId);
    const citCount = citations ? citations.length : 0;
    const htmlParts = [];

    for (let idx = 0; idx < parsedBlocks.length; idx++) {
      const block = parsedBlocks[idx];
      const isTrailingBlock = idx === parsedBlocks.length - 1;
      const canCacheBlock = isStreaming && !isTrailingBlock && !block.isStreaming;

      if (block.type === 'code') {
        if (canCacheBlock) {
          const activeTab = (window.__activePreviewTabs && window.__activePreviewTabs[block.blockId]) || 'preview';
          const bKey = `code:${block.blockId}:${activeTab}:${block.code.length}:${hashString(block.code)}`;
          let cachedHtml = streamingBlockCache.get(bKey);
          if (cachedHtml === undefined) {
            cachedHtml = renderCodeBlockHtml(block, options);
            cacheSetBounded(streamingBlockCache, bKey, cachedHtml, 250);
          }
          htmlParts.push(cachedHtml);
        } else {
          htmlParts.push(renderCodeBlockHtml(block, options));
        }
      } else {
        if (canCacheBlock) {
          const sKey = `seg:${messageId}:${citCount}:${block.content.length}:${hashString(block.content)}`;
          let cachedSeg = streamingBlockCache.get(sKey);
          if (cachedSeg === undefined) {
            cachedSeg = renderMarkdownSegment(block.content, citations, { isStreaming: false, messageId });
            cacheSetBounded(streamingBlockCache, sKey, cachedSeg, 250);
          }
          htmlParts.push(cachedSeg);
        } else {
          htmlParts.push(renderMarkdownSegment(block.content, citations, { isStreaming, messageId }));
        }
      }
    }
    const htmlOutput = htmlParts.join('');

    if (cacheKey) {
      cacheSetBounded(markdownCache, cacheKey, htmlOutput, 200);
    }

    return htmlOutput;
  }

  /**
   * Replace container HTML while preserving existing browser-preview iframes so streaming never flickers
   */
  function applyHtmlPreservingIframes(target, html) {
    const hasExistingIframes = target.getElementsByClassName
      ? target.getElementsByClassName('browser-preview-iframe').length > 0
      : true;

    if (!hasExistingIframes) {
      target.innerHTML = html;
      return;
    }

    const existingIframes = new Map();
    target.querySelectorAll('.browser-preview-iframe').forEach((iframe) => {
      if (iframe.id) existingIframes.set(iframe.id, iframe);
    });

    target.innerHTML = html;

    if (existingIframes.size > 0) {
      target.querySelectorAll('.browser-preview-iframe').forEach((newIframe) => {
        const preserved = existingIframes.get(newIframe.id);
        if (preserved && newIframe.parentNode) {
          newIframe.parentNode.replaceChild(preserved, newIframe);
        }
      });
    }
  }

  /**
   * Progressive stream renderer called on every SSE token.
   * Uses requestAnimationFrame and debounced iframe updates for smooth rendering.
   */
  function renderStreaming(containerEl, accumulatedContent, options = {}) {
    if (!containerEl) return;
    const citLen = options.citations ? options.citations.length : 0;
    const renderSig = `${accumulatedContent.length}:${citLen}`;
    if (containerEl._lastStreamSig === renderSig && containerEl._lastStreamText === accumulatedContent) {
      return;
    }
    if (options.messageId && containerEl.dataset && !containerEl.dataset.messageId) {
      containerEl.dataset.messageId = options.messageId;
    }
    const effectiveMsgId = options.messageId || containerEl.dataset?.messageId || '';
    latestStreamJob = { containerEl, accumulatedContent, renderSig, options: Object.assign({}, options, { messageId: effectiveMsgId }) };

    if (!streamRaf) {
      streamRaf = requestAnimationFrame(() => {
        streamRaf = null;
        if (!latestStreamJob) return;
        const { containerEl: target, accumulatedContent: content, renderSig: sig, options: opt } = latestStreamJob;
        target._lastStreamSig = sig;
        target._lastStreamText = content;
        const html = renderMarkdown(content, opt.citations || [], { isStreaming: true, messageId: opt.messageId });
        applyHtmlPreservingIframes(target, html);
        initBrowserPreviewIframes(target, true);
        if (RAG.utils?.scheduleScrollToBottom) {
          RAG.utils.scheduleScrollToBottom();
        }
      });
    }
  }

  function classifyResponse(content, meta = {}, citations = []) {
    let responseType = meta.response_type;

    if (!responseType) {
      if (meta.guardrail_blocked || (content && (content.includes('GUARDRAIL REFUSAL') || content.includes('SAFETY & ETHICAL GUARDRAIL')))) {
        responseType = 'guardrail_violation';
      } else if (meta.is_app_creation || meta.intent === 'app_creation' || (content && content.includes('Application Blueprint'))) {
        responseType = 'app_creation';
      } else if (meta.intent === 'greeting') {
        responseType = 'greeting';
      } else if (
        content.includes('do not contain sufficient information') ||
        content.includes('Please upload relevant files') ||
        meta.is_relevant === false
      ) {
        responseType = 'insufficient_info';
      } else if (citations && citations.length > 0 && meta.generation_grounded === false) {
        responseType = 'unverified';
      } else if (citations && citations.length > 0 && meta.generation_grounded !== false) {
        responseType = 'grounded';
      } else {
        responseType = 'ungrounded_sensible';
      }
    }

    const configs = {
      app_creation: {
        badgeClass: 'grounded',
        badgeIcon: '🚀',
        badgeText: 'APPLICATION BLUEPRINT & PROJECT REQUEST',
        avatarIcon: '🚀',
        avatarClass: 'grounded',
      },
      grounded: {
        badgeClass: 'grounded',
        badgeIcon: '🛡️',
        badgeText: 'GROUNDED ANSWER',
        avatarIcon: '🛡️',
        avatarClass: 'grounded',
      },
      unverified: {
        badgeClass: 'insufficient',
        badgeIcon: '⚠️',
        badgeText: 'UNVERIFIED / REVIEW EVIDENCE',
        avatarIcon: '⚠️',
        avatarClass: 'insufficient_info',
      },
      ungrounded_sensible: {
        badgeClass: 'general',
        badgeIcon: '💡',
        badgeText: 'DOMAIN SYNTHESIS',
        avatarIcon: '💡',
        avatarClass: '',
      },
      insufficient_info: {
        badgeClass: 'insufficient',
        badgeIcon: '⚠️',
        badgeText: 'INSUFFICIENT INFORMATION',
        avatarIcon: '⚠️',
        avatarClass: 'insufficient_info',
      },
      greeting: {
        badgeClass: 'greeting',
        badgeIcon: '✨',
        badgeText: 'CONVERSATIONAL GREETING',
        avatarIcon: '✨',
        avatarClass: 'greeting',
      },
      general: {
        badgeClass: 'general',
        badgeIcon: '💡',
        badgeText: 'GENERAL SYNTHESIS',
        avatarIcon: '⚡',
        avatarClass: '',
      },
      error: {
        badgeClass: 'error',
        badgeIcon: '❌',
        badgeText: 'EXECUTION ERROR',
        avatarIcon: '❌',
        avatarClass: 'insufficient_info',
      },
      guardrail_violation: {
        badgeClass: 'guardrail',
        badgeIcon: '⛔',
        badgeText: 'POLICY VIOLATION & ACCESS CAUTION',
        avatarIcon: '⛔',
        avatarClass: 'guardrail',
      },
    };

    return configs[responseType] || configs.general;
  }

  function generateCitationsHtml(citations, query = '', meta = {}) {
    if (!citations || !citations.length) return '';
    const regKey = 'pill_cite_' + Math.floor(Math.random() * 1000000);
    global.__citationsRegistry = global.__citationsRegistry || {};
    global.__citationsRegistry[regKey] = { citations, query: query || RAG.state?.lastUserQuery || '' };
    const isUnverified = meta?.generation_grounded === false || meta?.response_type === 'unverified';
    const headerTitleText = isUnverified ? 'DOCUMENT EVIDENCE SOURCES' : 'VERIFIED SOURCES';
    const liveBadgeText = isUnverified ? 'REVIEW EVIDENCE' : 'GROUNDED PROOF';
    const pillBadgeText = isUnverified ? '📄 Source' : '✓ Verified';

    return `
      <div class="citations-section" aria-label="Verified evidence sources">
        <div class="citations-header">
          <div class="citations-header-title">
            <span class="citations-header-shield" aria-hidden="true">
              <svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.8">
                <path d="M8 1.5l5.5 2v4.5c0 3.5-2.5 6-5.5 7-3-1-5.5-3.5-5.5-7V3.5l5.5-2z" fill="rgba(16, 185, 129, 0.15)" stroke="#10b981"/>
                <path d="M5.5 8l2 2 3.5-3.5" stroke="#34d399" stroke-linecap="round" stroke-linejoin="round"/>
              </svg>
            </span>
            <span class="citations-title-text">${headerTitleText}</span>
            <span class="citations-live-badge">${liveBadgeText}</span>
          </div>
          <div class="citations-header-meta">
            <span class="citations-count-pill">${citations.length} ${citations.length === 1 ? 'REFERENCE' : 'REFERENCES'}</span>
          </div>
        </div>
        <div class="citation-pills-row">
          ${citations
            .map((c, i) => {
              const matchPct = Math.round((c.relevance_score || 0) * 100);
              const pageNum = c.page || 1;
              const lineBadge = (c.start_line != null && c.end_line != null)
                ? (c.start_line === c.end_line ? `L.${c.start_line}` : `L.${c.start_line}-${c.end_line}`)
                : '';
              const sectionSuffix = c.section ? ` • § ${RAG.utils.escapeHtml(String(c.section).slice(0, 36))}` : '';
              const filename = c.filename || 'Source Document';
              const escapedName = RAG.utils.escapeHtml(filename);
              const fileExt = (filename.split('.').pop() || 'doc').toLowerCase();

              let fileIconSvg = `
                <svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.6" class="doc-icon-svg">
                  <path d="M3 2.5a1 1 0 011-1h5.5l4 4V13.5a1 1 0 01-1 1H4a1 1 0 01-1-1v-11z" fill="rgba(99, 102, 241, 0.12)" stroke="#818cf8"/>
                  <path d="M9 1.5v4h4" stroke="#818cf8"/>
                </svg>
              `;
              if (fileExt === 'pdf') {
                fileIconSvg = `
                  <svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.6" class="doc-icon-svg icon-pdf">
                    <path d="M3 2.5a1 1 0 011-1h5.5l4 4V13.5a1 1 0 01-1 1H4a1 1 0 01-1-1v-11z" fill="rgba(244, 63, 94, 0.15)" stroke="#fb7185"/>
                    <path d="M9 1.5v4h4" stroke="#fb7185"/>
                  </svg>
                `;
              } else if (fileExt === 'csv' || fileExt === 'xlsx' || fileExt === 'xls') {
                fileIconSvg = `
                  <svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.6" class="doc-icon-svg icon-data">
                    <path d="M3 2.5a1 1 0 011-1h5.5l4 4V13.5a1 1 0 01-1 1H4a1 1 0 01-1-1v-11z" fill="rgba(16, 185, 129, 0.15)" stroke="#34d399"/>
                    <path d="M9 1.5v4h4" stroke="#34d399"/>
                  </svg>
                `;
              }

              let scoreClass = 'score-high';
              if (matchPct < 50) scoreClass = 'score-low';
              else if (matchPct < 70) scoreClass = 'score-mid';

              let excerptSnippet = '';
              const quoteSource = (c.matched_quote && c.matched_quote.trim()) ? c.matched_quote : c.excerpt;
              if (quoteSource && quoteSource.trim()) {
                let cleaned = quoteSource.replace(/\s+/g, ' ').trim();
                if (cleaned.length > 160) cleaned = cleaned.substring(0, 157) + '...';
                excerptSnippet = `
                  <div class="citation-card-excerpt" title="${RAG.utils.escapeHtml(quoteSource)}">
                    <span class="excerpt-quote" aria-hidden="true">“</span>
                    <span class="excerpt-text">${RAG.utils.escapeHtml(cleaned)}</span>
                  </div>
                `;
              }

              return `
                <div class="citation-pill obsidian-pill" onclick="window.openEvidenceModal('${regKey}', ${i})" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();window.openEvidenceModal('${regKey}', ${i});}" role="button" tabindex="0" title="Click to inspect realtime document evidence on page ${pageNum} ${lineBadge ? '(' + lineBadge + ') ' : ''}(${escapedName})">
                  <div class="citation-pill-main">
                    <div class="citation-pill-left">
                      <span class="citation-badge-verified">${pillBadgeText}</span>
                      <span class="citation-pill-index">[${i + 1}]</span>
                      <span class="citation-pill-icon">${fileIconSvg}</span>
                      <span class="citation-pill-name" title="${escapedName}">${escapedName}${sectionSuffix}</span>
                    </div>
                    <div class="citation-pill-right">
                      <span class="citation-pill-page" title="Source document page ${pageNum}${lineBadge ? ', ' + lineBadge : ''}">
                        <svg viewBox="0 0 16 16" width="10" height="10" fill="none" stroke="currentColor" stroke-width="1.8" class="page-mini-icon">
                          <rect x="3" y="2" width="10" height="12" rx="1.5"/>
                          <line x1="6" y1="5" x2="10" y2="5"/>
                          <line x1="6" y1="8" x2="10" y2="8"/>
                        </svg>
                        <span>p.${pageNum}${lineBadge ? ` • ${lineBadge}` : ''}</span>
                      </span>
                      ${matchPct > 0 ? `
                        <span class="citation-pill-score ${scoreClass}" title="Semantic relevance match score">
                          <span class="score-pulse-dot"></span>
                          <span>${matchPct}%</span>
                        </span>
                      ` : ''}
                      <span class="citation-pill-arrow" aria-hidden="true">
                        <svg viewBox="0 0 16 16" width="10" height="10" fill="none" stroke="currentColor" stroke-width="2">
                          <path d="M4.5 11.5L11.5 4.5M11.5 4.5H6.5M11.5 4.5V9.5" stroke-linecap="round" stroke-linejoin="round"/>
                        </svg>
                      </span>
                    </div>
                  </div>
                  ${excerptSnippet}
                </div>
              `;
            })
            .join('')}
        </div>
      </div>
    `;
  }

  function buildVisualizationCardHtml(vis) {
    if (!vis || (!vis.image_base64 && !vis.code && !vis.error)) return '';
    const visId = 'vis_' + Math.floor(Math.random() * 1000000);
    const isSuccess = vis.success !== false && (vis.image_base64 || !vis.error);
    const statusBadge = isSuccess
      ? `<span class="vis-badge-success" style="font-size: 11px; padding: 2px 7px; border-radius: 4px; background: rgba(16, 185, 129, 0.15); color: #059669; font-weight: 600;">✓ Python Executed</span>`
      : `<span class="vis-badge-error" style="font-size: 11px; padding: 2px 7px; border-radius: 4px; background: rgba(239, 68, 68, 0.15); color: #dc2626; font-weight: 600;">Execution Warning</span>`;

    const timeStr = vis.execution_time_ms ? `<span style="font-size: 11px; color: var(--text-muted, #64748b);">(${vis.execution_time_ms}ms)</span>` : '';

    return `
      <div class="visualization-card" style="margin-top: 14px; border: 1px solid var(--border-color, #e2e8f0); border-radius: 10px; overflow: hidden; background: var(--bg-surface, #ffffff);">
        <div class="vis-card-header" style="padding: 8px 12px; display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid var(--border-color, #e2e8f0); background: rgba(99, 102, 241, 0.04);">
          <div style="display: flex; align-items: center; gap: 8px; font-weight: 600; font-size: 12px; color: #4338ca;">
            <span>📈</span>
            <span>VISUAL REPRESENTATION</span>
            ${statusBadge}
            ${timeStr}
          </div>
          ${vis.code ? `
            <button class="vis-toggle-btn" onclick="const d = document.getElementById('${visId}_code'); if(d) d.style.display = d.style.display === 'none' ? 'block' : 'none';" style="background: none; border: 1px solid #cbd5e1; border-radius: 5px; padding: 2px 8px; font-size: 11px; color: #475569; cursor: pointer;">
              Toggle Code
            </button>
          ` : ''}
        </div>
        ${vis.image_base64 ? `
          <div class="vis-image-container" style="padding: 12px; text-align: center; background: #ffffff;">
            <img src="${vis.image_base64}" alt="Generated Visualization" style="max-width: 100%; height: auto; border-radius: 6px; box-shadow: 0 2px 5px rgba(0,0,0,0.06);" />
          </div>
        ` : ''}
        ${vis.error && !vis.image_base64 ? `
          <div class="vis-error-msg" style="padding: 10px 12px; font-size: 12px; color: #b91c1c; background: #fef2f2;">
            ⚠️ Sandbox execution notice: ${RAG.utils.escapeHtml(vis.error)}
          </div>
        ` : ''}
        ${vis.code ? `
          <div id="${visId}_code" class="vis-code-drawer" style="display: none; border-top: 1px solid #e2e8f0; padding: 10px 12px; background: #0f172a; color: #f8fafc; font-family: monospace; font-size: 11.5px; max-height: 220px; overflow-y: auto; text-align: left;">
            <pre style="margin: 0; white-space: pre-wrap;"><code>${RAG.utils.escapeHtml(vis.code)}</code></pre>
          </div>
        ` : ''}
      </div>
    `;
  }

  function buildGuardrailBannerHtml(content, meta = {}) {
    const isGuardrail = meta?.guardrail_blocked || meta?.response_type === 'guardrail_violation' || (content && (content.includes('GUARDRAIL REFUSAL') || content.includes('SAFETY & ETHICAL GUARDRAIL')));
    if (!isGuardrail) return '';
    const strikeText = meta?.strike_count ? `(Strike ${meta.strike_count}/${meta.max_strikes || 3})` : '';
    const restrictedBadge = meta?.is_restricted ? '<span class="guardrail-pill-restricted">ACCESS SUSPENDED</span>' : '';
    const authorityBadge = meta?.reported_to_authority ? '<span class="guardrail-pill-reported">REPORTED TO AUTHORITIES</span>' : '<span class="guardrail-pill-monitored">FLAGGED FOR REVIEW</span>';

    return `
      <div class="guardrail-caution-box" role="alert">
        <div class="guardrail-caution-header">
          <div class="guardrail-caution-header-left">
            <span class="guardrail-caution-icon">⚠️</span>
            <span class="guardrail-caution-title">SECURITY & COMPLIANCE ENFORCEMENT ${strikeText}</span>
          </div>
          <div class="guardrail-caution-badges">
            ${restrictedBadge}
            ${authorityBadge}
          </div>
        </div>
        <div class="guardrail-caution-body">
          <strong>CRITICAL POLICY CAUTION:</strong>
          Queries soliciting <em>illegal</em>, <em>dangerous</em>, or <em>unethical</em> instructions are strictly blocked.
          <strong>Continuous or repeated similar questionnaire submissions will restrict your platform access and be formally reported to the appropriate security administrators and legal authorities.</strong>
        </div>
      </div>
    `;
  }

  function buildAppRequestCardHtml(content, meta = {}) {
    const isAppCreation = meta?.is_app_creation || meta?.response_type === 'app_creation' || (meta?.intent === 'app_creation') || (content && content.includes('Application Blueprint'));
    if (!isAppCreation) return '';
    const cardId = 'app_card_' + Math.floor(Math.random() * 1000000);
    const appName = meta?.suggested_app_name || 'Custom Application Project';
    const currentUser = (global.API && global.API.getCurrentUser) ? global.API.getCurrentUser() : null;
    const clientName = currentUser ? (currentUser.full_name || currentUser.username || '') : '';
    const email = currentUser ? (currentUser.email || '') : '';

    return `
      <div class="app-request-card" id="${cardId}">
        <div class="app-request-header">
          <div class="app-request-title-wrap">
            <span class="app-request-icon">🚀</span>
            <span class="app-request-title">Application Development Project Request</span>
          </div>
          <span class="app-request-badge">Projects Table Synchronized</span>
        </div>
        <div class="app-request-desc">
          Your application request has been formulated from the LLM prompt. Specify your contact details and preferred channel (<strong>Google Meet</strong>, <strong>Microsoft Teams</strong>, or <strong>Zoom</strong>) to register this request into the <strong>projects</strong> table and initiate a consultation call accompanied by the full conversation transcripts.
        </div>
        
        <div class="app-request-form-grid">
          <div class="app-req-field-group">
            <label>Application / Project Name</label>
            <input type="text" class="app-req-name-input" value="${RAG.utils.escapeHtml(appName)}" placeholder="Project Name">
          </div>
          <div class="app-req-field-group">
            <label>Your Full Name</label>
            <input type="text" class="app-req-client-name-input" value="${RAG.utils.escapeHtml(clientName)}" placeholder="e.g. John Doe">
          </div>
          <div class="app-req-field-group">
            <label>Email Address</label>
            <input type="email" class="app-req-email-input" value="${RAG.utils.escapeHtml(email)}" placeholder="e.g. john@company.com">
          </div>
          <div class="app-req-field-group">
            <label>Phone Number</label>
            <input type="tel" class="app-req-phone-input" placeholder="+1 (555) 019-2834">
          </div>
          <div class="app-req-field-group" style="grid-column: 1 / -1;">
            <label>Communication Channel</label>
            <select class="app-req-channel-select">
              <option value="Gmeet">🟢 Google Meet (Gmeet)</option>
              <option value="Teams">🟣 Microsoft Teams</option>
              <option value="Zoom">🔵 Zoom</option>
              <option value="others">⚪ Others (Phone / Slack / Direct)</option>
            </select>
          </div>
        </div>

        <div class="app-request-actions">
          <div style="font-size: 0.72rem; color: #94a3b8; display: flex; align-items: center; gap: 5px;">
            <span>📜</span>
            <span>Full conversation transcripts will be attached automatically to the call.</span>
          </div>
          <button type="button" class="app-req-btn-submit" onclick="window.submitAppProjectRequest('${cardId}')">
            <span>🚀 Submit Project Request &amp; Prepare Call</span>
          </button>
        </div>

        <div class="app-req-status-area" style="display: none; margin-top: 10px;"></div>
      </div>
    `;
  }

  function renderAssistantMessage({ content, citations = [], meta = {}, timestamp }) {
    const config = classifyResponse(content, meta, citations);
    const messagesContainer = document.getElementById('messages-container');
    if (!messagesContainer) return;

    const messageId = 'msg_' + Date.now() + '_' + Math.random().toString(36).slice(2, 7);
    const row = document.createElement('div');
    row.className = 'message-row assistant';
    row.dataset.messageId = messageId;

    let badgesHtml = `
      <div class="message-meta-header">
        <span class="response-type-pill ${config.badgeClass}">
          <span>${config.badgeIcon}</span>
          <span>${config.badgeText}</span>
        </span>
    `;

    if (meta.provider && meta.model) {
      badgesHtml += `
        <span class="response-model-tag">
          ${RAG.utils.escapeHtml(meta.provider.toUpperCase())} / ${RAG.utils.escapeHtml(meta.model)}
        </span>
      `;
    }

    if (meta.retrieval_retry_count && meta.retrieval_retry_count > 0) {
      badgesHtml += `
        <span class="meta-tag-pill" title="Query was automatically rewritten and re-retrieved">
          🔄 ${meta.retrieval_retry_count} retries
        </span>
      `;
    }

    if (meta.semantic_intent_label && meta.intent !== 'greeting' && meta.intent !== 'app_creation') {
      badgesHtml += `
        <span class="meta-tag-pill semantic-intent-pill" title="System prompt & similarity search dynamically aligned with user query meaning${meta.meaning_query ? ': ' + RAG.utils.escapeHtml(meta.meaning_query) : ''}">
          🎯 ${RAG.utils.escapeHtml(meta.semantic_intent_label)}
        </span>
      `;
    }

    badgesHtml += `</div>`;

    const citationsHtml = generateCitationsHtml(citations, RAG.state?.lastUserQuery || '', meta);
    const visualizationHtml = buildVisualizationCardHtml(meta?.visualization);
    const cautionBannerHtml = buildGuardrailBannerHtml(content, meta);
    const isGuardrail = Boolean(cautionBannerHtml);
    const appRequestCardHtml = buildAppRequestCardHtml(content, meta);

    const htmlBody = renderMarkdown(content, citations, { messageId });

    row.innerHTML = `
      <div class="message-avatar ${config.avatarClass}">${config.avatarIcon}</div>
      <div class="message-content-wrapper">
        ${badgesHtml}
        <div class="message-bubble ${isGuardrail ? 'guardrail-bubble' : ''}">
          ${cautionBannerHtml}
          <div class="bubble-markdown" data-message-id="${messageId}">${htmlBody}</div>
          ${visualizationHtml}
          ${citationsHtml}
          ${appRequestCardHtml}
        </div>
        <div class="message-actions-bar">
          <div class="msg-action-time">${timestamp ? new Date(timestamp).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : ''}</div>
          <div class="msg-action-buttons">
            <button class="msg-action-btn" onclick="window.copyAnswer(this)" title="Copy entire response">
              <span class="btn-icon">📋</span>
              <span>Copy</span>
            </button>
            <button class="msg-action-btn" onclick="window.retryLastQuery()" title="Regenerate this response">
              <span class="btn-icon">🔄</span>
              <span>Retry</span>
            </button>
          </div>
        </div>
      </div>
    `;

    messagesContainer.appendChild(row);
    // Initialize any browser preview iframes
    initBrowserPreviewIframes(row, false);

    // Respect user scroll intent: do not force scroll down if the user has scrolled up to read initial content
    if (!RAG.utils?.getIsUserScrolledUp?.()) {
      RAG.utils.scheduleScrollToBottom(true);
    }
  }

  /**
   * Finalize an active streaming row in-place without reloading iframes or causing flicker
   */
  function finalizeStreaming(assistantRow, { content, citations = [], meta = {}, timestamp }) {
    if (!assistantRow) return;

    // 1. Remove streaming status badge
    const statusBanner = assistantRow.querySelector('.streaming-status');
    if (statusBanner) statusBanner.remove();

    // 2. Classify response and update avatar icon
    const config = classifyResponse(content, meta, citations);
    const avatarEl = assistantRow.querySelector('.message-avatar');
    if (avatarEl) {
      avatarEl.className = `message-avatar ${config.avatarClass}`;
      avatarEl.textContent = config.avatarIcon;
    }

    const contentWrapper = assistantRow.querySelector('.message-content-wrapper');
    const bubble = assistantRow.querySelector('.message-bubble');
    if (!contentWrapper || !bubble) return;

    const bubbleMarkdown = bubble.querySelector('.bubble-markdown') || bubble;
    const messageId = assistantRow.dataset?.messageId || bubbleMarkdown.dataset?.messageId || ('msg_' + Date.now());
    if (assistantRow.dataset) assistantRow.dataset.messageId = messageId;

    // 3. Badges Header
    let badgesHtml = `
      <div class="message-meta-header">
        <span class="response-type-pill ${config.badgeClass}">
          <span>${config.badgeIcon}</span>
          <span>${config.badgeText}</span>
        </span>
    `;
    if (meta.provider && meta.model) {
      badgesHtml += `
        <span class="response-model-tag">
          ${RAG.utils.escapeHtml(meta.provider.toUpperCase())} / ${RAG.utils.escapeHtml(meta.model)}
        </span>
      `;
    }
    if (meta.retrieval_retry_count && meta.retrieval_retry_count > 0) {
      badgesHtml += `
        <span class="meta-tag-pill" title="Query was automatically rewritten and re-retrieved">
          🔄 ${meta.retrieval_retry_count} retries
        </span>
      `;
    }

    if (meta.semantic_intent_label && meta.intent !== 'greeting' && meta.intent !== 'app_creation') {
      badgesHtml += `
        <span class="meta-tag-pill semantic-intent-pill" title="System prompt & similarity search dynamically aligned with user query meaning${meta.meaning_query ? ': ' + RAG.utils.escapeHtml(meta.meaning_query) : ''}">
          🎯 ${RAG.utils.escapeHtml(meta.semantic_intent_label)}
        </span>
      `;
    }
    badgesHtml += `</div>`;

    const existingMeta = contentWrapper.querySelector('.message-meta-header');
    if (existingMeta) existingMeta.remove();
    contentWrapper.insertAdjacentHTML('afterbegin', badgesHtml);

    // 4. Final markdown render (preserves active iframes without flicker and closes any open streaming blocks)
    const finalHtml = renderMarkdown(content, citations, { isStreaming: false, messageId });
    applyHtmlPreservingIframes(bubbleMarkdown, finalHtml);
    bubbleMarkdown.classList.remove('streaming-markdown');
    bubble.classList.remove('streaming-bubble');

    const cursor = bubble.querySelector('.streaming-cursor');
    if (cursor) cursor.remove();

    // 5. Guardrail Caution Banner, Visualization Card, Verified Citations, and App Request Card
    const existingCaution = bubble.querySelector('.guardrail-caution-box');
    if (existingCaution) existingCaution.remove();
    const cautionBannerHtml = buildGuardrailBannerHtml(content, meta);
    if (cautionBannerHtml) {
      bubble.classList.add('guardrail-bubble');
      bubble.insertAdjacentHTML('afterbegin', cautionBannerHtml);
    }

    const existingVis = bubble.querySelector('.visualization-card');
    if (existingVis) existingVis.remove();
    const visualizationHtml = buildVisualizationCardHtml(meta?.visualization);
    if (visualizationHtml) {
      bubble.insertAdjacentHTML('beforeend', visualizationHtml);
    }

    const existingCitations = bubble.querySelector('.citations-section');
    if (existingCitations) existingCitations.remove();
    if (citations && citations.length > 0) {
      const citationsHtml = generateCitationsHtml(citations, RAG.state?.lastUserQuery || '', meta);
      bubble.insertAdjacentHTML('beforeend', citationsHtml);
    }

    const existingAppCard = bubble.querySelector('.app-request-card');
    if (existingAppCard) existingAppCard.remove();
    const appRequestCardHtml = buildAppRequestCardHtml(content, meta);
    if (appRequestCardHtml) {
      bubble.insertAdjacentHTML('beforeend', appRequestCardHtml);
    }

    // 6. Initialize all browser preview iframes in final state
    initBrowserPreviewIframes(bubbleMarkdown, false);

    // 7. Action Bar
    let existingActions = contentWrapper.querySelector('.message-actions-bar');
    if (!existingActions) {
      const actionsBarHtml = `
        <div class="message-actions-bar">
          <div class="msg-action-time">${timestamp ? new Date(timestamp).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : ''}</div>
          <div class="msg-action-buttons">
            <button class="msg-action-btn" onclick="window.copyAnswer(this)" title="Copy entire response">
              <span class="btn-icon">📋</span>
              <span>Copy</span>
            </button>
            <button class="msg-action-btn" onclick="window.retryLastQuery()" title="Regenerate this response">
              <span class="btn-icon">🔄</span>
              <span>Retry</span>
            </button>
          </div>
        </div>
      `;
      contentWrapper.insertAdjacentHTML('beforeend', actionsBarHtml);
    }
  }

  // Register on RAG.markdown
  RAG.markdown = {
    renderMarkdown,
    renderStreaming,
    finalizeStreaming,
    classifyResponse,
    renderAssistantMessage,
    generateCitationsHtml,
    sanitizeHtmlFragment,
    updateIframePreview,
    initBrowserPreviewIframes,
    buildIframeDocument,
    togglePreviewTab,
    openInNewTab,
    refreshPreview,
  };

  // Expose globally
  global.renderMarkdown = renderMarkdown;
  global.renderStreaming = renderStreaming;
  global.finalizeStreaming = finalizeStreaming;
  global.classifyResponse = classifyResponse;
  global.renderAssistantMessage = renderAssistantMessage;
  global.generateCitationsHtml = generateCitationsHtml;
  global.sanitizeHtmlFragment = sanitizeHtmlFragment;
  global.togglePreviewTab = togglePreviewTab;
  global.openInNewTab = openInNewTab;
  global.refreshPreview = refreshPreview;
})(window);
