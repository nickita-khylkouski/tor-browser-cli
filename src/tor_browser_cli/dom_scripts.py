"""Battle-tested DOM JS modules ported from browser-use/ax.py and agent-browser/dom_walk.rs.

All snapshot/probe/actionability scripts run inside a WebDriver BiDi isolated sandbox
realm (`sandbox="tor-agent"`) with ZERO DOM mutation (no `data-tb-ref` attributes).
"""

from __future__ import annotations

# 1. Interleaved reading-order snapshot walker.
# Runs via BiDi script.callFunction(target={context, sandbox}).
# Returns [jsonMetadataString, el1, el2, ...] so BiDi natively attaches a real `sharedId`
# to every interactive Element in one round-trip with ZERO DOM mutation!
SNAPSHOT_WALK_FN = r"""function(interactiveOnly, scopeSelector, viewportOnly) {
  // Prototype-chain safe accessors (defeats DOM clobbering like <form><input name="children">)
  const getTag = (el) => {
    try { return (Object.getOwnPropertyDescriptor(Element.prototype, 'tagName').get.call(el) || '').toLowerCase(); }
    catch { return (el.tagName || '').toLowerCase(); }
  };
  const getAttr = (el, k) => {
    try { return Element.prototype.getAttribute.call(el, k); }
    catch { return null; }
  };
  const hasAttr = (el, k) => {
    try { return Element.prototype.hasAttribute.call(el, k); }
    catch { return false; }
  };
  const getChildren = (node) => {
    try {
      if (node.nodeType === 1) return Array.from(Object.getOwnPropertyDescriptor(Node.prototype, 'childNodes').get.call(node));
      return Array.from(node.childNodes || []);
    } catch { return []; }
  };

  const INTERACTIVE_TAGS = new Set(['a', 'button', 'input', 'textarea', 'select', 'summary']);
  const INTERACTIVE_ROLES = new Set([
    'button', 'link', 'textbox', 'searchbox', 'combobox', 'listbox', 'option',
    'checkbox', 'radio', 'switch', 'slider', 'spinbutton', 'tab', 'menuitem',
    'menuitemcheckbox', 'menuitemradio', 'treeitem'
  ]);
  const BLOCK_TAGS = new Set([
    'p', 'div', 'li', 'tr', 'section', 'article', 'main', 'nav', 'header', 'footer',
    'aside', 'form', 'fieldset', 'blockquote', 'pre', 'dt', 'dd', 'figcaption', 'dialog'
  ]);
  const HEADING_TAGS = { h1: 1, h2: 2, h3: 3, h4: 4, h5: 5, h6: 6 };
  const SKIP_TAGS = new Set(['script', 'style', 'template', 'head', 'meta', 'link', 'title']);

  const norm = (s) => String(s || '').replace(/[ \t\n\r\f\ufeff]+/g, ' ').trim();
  const visCache = new WeakMap();

  function isVisible(el) {
    if (!el || el.nodeType !== 1) return false;
    if (visCache.has(el)) return visCache.get(el);
    let e = el;
    // display:contents has no box so checkVisibility() returns false; climb to nearest boxed ancestor
    while (e && e.parentElement && getComputedStyle(e).display === 'contents') e = e.parentElement;
    let ok = true;
    try {
      if (typeof e.checkVisibility === 'function') {
        ok = e.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true });
      } else {
        const cs = getComputedStyle(e);
        ok = cs.display !== 'none' && cs.visibility !== 'hidden' && parseFloat(cs.opacity) > 0;
      }
    } catch { ok = true; }
    if (ok) {
      const r = e.getBoundingClientRect();
      if (r.width < 1 || r.height < 1) ok = false;
      else if (viewportOnly && (r.bottom < 0 || r.top > window.innerHeight || r.right < 0 || r.left > window.innerWidth)) {
        ok = false;
      }
    }
    visCache.set(el, ok);
    return ok;
  }

  function inferRole(el, tag) {
    const explicit = (getAttr(el, 'role') || '').trim().toLowerCase();
    if (explicit) return explicit;
    if (tag === 'a') return hasAttr(el, 'href') ? 'link' : '';
    if (tag === 'button') return 'button';
    if (tag === 'summary') return 'button';
    if (tag === 'textarea') return 'textbox';
    if (tag === 'select') return 'select';
    if (tag === 'input') {
      const t = (getAttr(el, 'type') || 'text').toLowerCase();
      if (t === 'hidden') return '';
      if (t === 'checkbox') return 'checkbox';
      if (t === 'radio') return 'radio';
      if (t === 'submit' || t === 'button' || t === 'reset' || t === 'image') return 'button';
      if (t === 'file') return 'file';
      if (t === 'search') return 'searchbox';
      if (t === 'range') return 'slider';
      if (t === 'number') return 'spinbutton';
      return 'textbox';
    }
    if (el.isContentEditable) return 'textbox';
    return '';
  }

  function getAccessibleName(el, tag) {
    const aria = norm(getAttr(el, 'aria-label'));
    if (aria) return aria;
    const labelledBy = getAttr(el, 'aria-labelledby');
    if (labelledBy) {
      const root = el.getRootNode();
      const parts = labelledBy.trim().split(/\s+/).map(id => {
        const ref = root.getElementById ? root.getElementById(id) : document.getElementById(id);
        return ref ? norm(ref.textContent) : '';
      }).filter(Boolean);
      if (parts.length) return parts.join(' ');
    }
    if (tag === 'input' || tag === 'textarea' || tag === 'select') {
      const id = getAttr(el, 'id');
      if (id) {
        const root = el.getRootNode();
        const lbl = root.querySelector ? root.querySelector(`label[for="${CSS.escape(id)}"]`) : null;
        if (lbl) {
          const lt = norm(lbl.textContent);
          if (lt) return lt;
        }
      }
      const wrapLabel = el.closest && el.closest('label');
      if (wrapLabel) {
        const lt = norm(wrapLabel.textContent);
        if (lt) return lt;
      }
      if (tag === 'input') {
        const t = (getAttr(el, 'type') || 'text').toLowerCase();
        if (['submit', 'button', 'reset'].includes(t) && el.value) return norm(el.value);
      }
      const ph = norm(getAttr(el, 'placeholder'));
      if (ph) return ph;
      return norm(getAttr(el, 'title') || getAttr(el, 'name') || '');
    }
    let txt = norm(el.innerText || el.textContent);
    if (!txt) {
      const img = el.querySelector && el.querySelector('img[alt]');
      if (img) txt = norm(getAttr(img, 'alt'));
    }
    return txt || norm(getAttr(el, 'title') || getAttr(el, 'aria-description') || '');
  }

  function getHint(el) {
    const tid = getAttr(el, 'data-testid') || getAttr(el, 'name') || '';
    if (tid && tid.length <= 32 && !/^[0-9a-f-]{12,}$/i.test(tid)) return tid;
    const svg = el.querySelector && el.querySelector('svg');
    if (svg) {
      const icon = getAttr(svg, 'data-icon') || getAttr(svg, 'aria-label') || '';
      if (icon) return 'icon:' + icon;
    }
    const row = el.closest && el.closest('tr, li, article, [role="row"], [role="listitem"]');
    if (row && row !== el) {
      const rt = norm(row.innerText || row.textContent);
      if (rt) return 'in:' + rt.slice(0, 48);
    }
    return '';
  }

  function safeHref(el, tag) {
    if (tag !== 'a') return '';
    try {
      const raw = getAttr(el, 'href') || '';
      if (!raw || raw.startsWith('javascript:') || raw === '#') return '';
      if (raw.startsWith('data:')) return raw.slice(0, 40) + '...';
      const resolved = typeof el.href === 'string' ? el.href : raw;
      // Compact same-origin links to path+query (saves tokens on 56-char .onion URLs!)
      if (resolved.startsWith(window.location.origin + '/')) {
        return resolved.slice(window.location.origin.length).slice(0, 140);
      }
      return resolved.slice(0, 180);
    } catch { return ''; }
  }

  // Modal dialog auto-scoping when no explicit selector is passed
  let rootEl = null;
  let modalScoped = false;
  if (scopeSelector) {
    rootEl = document.querySelector(scopeSelector);
  } else {
    const modals = Array.from(document.querySelectorAll('dialog[open], [role="dialog"][aria-modal="true"], [role="alertdialog"][aria-modal="true"]'))
      .filter(m => isVisible(m));
    if (modals.length) {
      rootEl = modals[modals.length - 1];
      modalScoped = true;
    }
  }
  if (!rootEl) rootEl = document.body || document.documentElement;

  const items = [];
  const nodes = [];
  const seenFileInputs = new WeakSet();
  let textBuf = [];

  const flushText = () => {
    if (interactiveOnly || !textBuf.length) { textBuf = []; return; }
    const joined = norm(textBuf.join(' '));
    textBuf = [];
    if (joined) items.push({ kind: 'text', text: joined });
  };

  function recordControl(el, tag, role, extraHidden) {
    if (nodes.length >= 260) return;
    flushText();
    const idx = nodes.length;
    nodes.push(el);

    const name = getAccessibleName(el, tag).slice(0, 150);
    const states = [];
    let value = '';
    let options = null;

    if (role === 'checkbox' || role === 'radio' || role === 'switch') {
      const ac = getAttr(el, 'aria-checked');
      if (ac === 'mixed') states.push('mixed');
      else if (el.checked === true || ac === 'true') states.push('checked');
      else states.push('unchecked');
    } else if (role === 'select' && tag === 'select') {
      const opts = Array.from(el.options || []).filter(o => !o.disabled);
      const sel = el.selectedOptions && el.selectedOptions[0];
      if (sel) value = norm(sel.label || sel.text).slice(0, 80);
      options = opts.slice(0, 6).map(o => norm(o.label || o.text).slice(0, 40));
      if (opts.length > 6) options.push(`… ${opts.length - 6} more`);
    } else if (tag === 'input') {
      const t = (getAttr(el, 'type') || 'text').toLowerCase();
      if (t === 'password') value = el.value ? `<${el.value.length} chars>` : '';
      else if (!['submit', 'button', 'reset', 'image', 'file'].includes(t)) value = String(el.value || '').slice(0, 100);
      else if (t === 'file' && el.files && el.files.length) value = Array.from(el.files).map(f => f.name).join(', ').slice(0, 80);
    } else if (tag === 'textarea') {
      value = String(el.value || '').slice(0, 100);
    } else if (el.isContentEditable) {
      value = norm(el.innerText).slice(0, 100);
    }

    const exp = getAttr(el, 'aria-expanded');
    if (exp === 'true') states.push('expanded');
    else if (exp === 'false') states.push('collapsed');
    if (getAttr(el, 'aria-selected') === 'true') states.push('selected');
    if (el.disabled === true || (el.matches && el.matches(':disabled'))) states.push('disabled');
    if (document.activeElement === el) states.push('focused');
    if (extraHidden) states.push('hidden');

    const href = safeHref(el, tag);
    const hint = !name ? getHint(el) : '';

    // Deduplicate immediately preceding identical label text line
    if (items.length && items[items.length - 1].kind === 'text' && name && items[items.length - 1].text.toLowerCase() === name.toLowerCase()) {
      items.pop();
    }

    items.push({
      kind: 'control',
      idx,
      role: role || tag,
      name,
      value,
      states,
      href,
      options,
      hint,
    });
  }

  function walk(node, inCursorPointer, insideText) {
    if (!node || nodes.length >= 260) return;

    if (node.nodeType === 3) {
      if (interactiveOnly) return;
      const t = norm(node.nodeValue);
      if (!t) return;
      const parent = node.parentElement;
      if (parent && !isVisible(parent)) return;
      if (insideText && insideText.includes(t.toLowerCase())) return;
      textBuf.push(t);
      return;
    }

    if (node.nodeType !== 1 && node.nodeType !== 11) return;
    if (node.nodeType === 11) {
      for (const ch of getChildren(node)) walk(ch, inCursorPointer, insideText);
      return;
    }

    const tag = getTag(node);
    if (SKIP_TAGS.has(tag)) return;
    if (getAttr(node, 'aria-hidden') === 'true' && !isVisible(node)) return;

    // Hidden <input type=file> is still surfaced for upload!
    if (tag === 'input' && (getAttr(node, 'type') || '').toLowerCase() === 'file') {
      seenFileInputs.add(node);
      recordControl(node, tag, 'file', !isVisible(node));
      return;
    }

    // Label wrapping a display:none radio/checkbox (promote to radio/checkbox)
    if (tag === 'label' && isVisible(node)) {
      const hiddenInput = node.querySelector && node.querySelector('input[type="checkbox"], input[type="radio"]');
      if (hiddenInput && !isVisible(hiddenInput)) {
        const t = (getAttr(hiddenInput, 'type') || '').toLowerCase();
        recordControl(node, 'label', t, false);
        const last = items[items.length - 1];
        if (last && last.kind === 'control') {
          last.states = [hiddenInput.checked ? 'checked' : 'unchecked'];
        }
        return;
      }
    }

    if (!isVisible(node)) return;

    // Headings
    if (HEADING_TAGS[tag]) {
      flushText();
      const htxt = norm(node.innerText || node.textContent);
      if (htxt && !interactiveOnly) {
        items.push({ kind: 'heading', level: HEADING_TAGS[tag], text: htxt.slice(0, 180) });
      }
      const nextInside = htxt ? htxt.toLowerCase() : insideText;
      for (const ch of getChildren(node)) walk(ch, inCursorPointer, nextInside);
      if (node.shadowRoot) walk(node.shadowRoot, inCursorPointer, nextInside);
      flushText();
      return;
    }

    const role = inferRole(node, tag);
    let isClickableCustom = false;
    if (!role && !INTERACTIVE_TAGS.has(tag)) {
      const hasClick = hasAttr(node, 'onclick') || getAttr(node, 'tabindex') === '0';
      let cursorPtr = false;
      if (!inCursorPointer && !hasClick) {
        try { cursorPtr = getComputedStyle(node).cursor === 'pointer'; } catch {}
      }
      if (hasClick || cursorPtr) {
        // Only treat non-semantic pointer elements as controls if they don't wrap semantic buttons/links
        const hasInnerControl = node.querySelector && node.querySelector('a[href], button, input, select, textarea');
        if (!hasInnerControl) isClickableCustom = true;
      }
    }

    const isControl = (role && (INTERACTIVE_ROLES.has(role) || role === 'select' || role === 'file')) || isClickableCustom;
    if (isControl) {
      const effRole = role || 'button';
      recordControl(node, tag, effRole, false);
      // Skip child walk for self-contained controls (native selects, inputs, simple buttons/links)
      if (tag === 'select' || tag === 'input' || tag === 'textarea') return;
      const last = items[items.length - 1];
      const printedName = last ? (last.name || '').toLowerCase() : '';
      // If a card link had more text than our 150-char clip, walk children with only the printed portion suppressed
      const fullLen = norm(node.innerText || node.textContent).length;
      if (fullLen > 155) {
        for (const ch of getChildren(node)) walk(ch, true, printedName);
        if (node.shadowRoot) walk(node.shadowRoot, true, printedName);
        flushText();
      }
      return;
    }

    const isBlock = BLOCK_TAGS.has(tag);
    if (isBlock) flushText();
    const nextPtr = inCursorPointer || isClickableCustom;
    for (const ch of getChildren(node)) walk(ch, nextPtr, insideText);
    if (node.shadowRoot) walk(node.shadowRoot, nextPtr, insideText);
    if (isBlock) flushText();
  }

  walk(rootEl, false, '');
  flushText();

  // Catch any hidden <input type=file> anywhere in document not yet visited
  try {
    for (const fi of document.querySelectorAll('input[type="file"]')) {
      if (!seenFileInputs.has(fi) && nodes.length < 260) {
        seenFileInputs.add(fi);
        recordControl(fi, 'input', 'file', !isVisible(fi));
      }
    }
  } catch {}

  const docEl = document.documentElement;
  const scrollY = Math.round(window.scrollY || 0);
  const maxScroll = Math.max(0, (docEl ? docEl.scrollHeight : 0) - window.innerHeight);

  const meta = {
    url: window.location.href,
    title: document.title || '',
    viewport: [window.innerWidth, window.innerHeight],
    scrollY,
    maxScroll,
    modalScoped,
    items,
  };
  return [JSON.stringify(meta), ...nodes];
}"""

# 2. Browser Use's PROBE_JS — DOM mutation observer across window + same-origin frames
PROBE_JS = r"""function() {
  const w = window;
  const watch = (win, counted) => {
    const doc = win.document;
    if (!doc || doc.__tbWatched) return;
    doc.__tbWatched = true;
    if (counted) {
      w.__tbLast = performance.now();
      w.__tbN++;
    }
    const styled = new WeakMap();
    try {
      new MutationObserver((records) => {
        const now = performance.now();
        let real = false;
        for (const r of records) {
          if (r.attributeName && r.oldValue === r.target.getAttributeNS(r.attributeNamespace, r.attributeName)) continue;
          if (r.attributeName !== 'style') real = true;
          else if (now - (styled.get(r.target) ?? -1e9) > 200) real = true;
          if (r.attributeName === 'style') styled.set(r.target, now);
        }
        if (real) {
          w.__tbLast = now;
          w.__tbN++;
        }
      }).observe(doc, { subtree: true, childList: true, attributes: true, attributeOldValue: true, characterData: true });
      for (const type of ['input', 'change']) win.addEventListener(type, () => { w.__tbLast = performance.now(); w.__tbN++; }, true);
      // Also watch open shadow roots for in-component mutations
      for (const el of doc.querySelectorAll('*')) {
        if (el.shadowRoot && !el.shadowRoot.__tbWatched) {
          el.shadowRoot.__tbWatched = true;
          new MutationObserver(() => { w.__tbLast = performance.now(); w.__tbN++; })
            .observe(el.shadowRoot, { subtree: true, childList: true, attributes: true, characterData: true });
        }
      }
    } catch {}
  };
  const first = !w.__tbObs;
  if (first) {
    w.__tbObs = true;
    w.__tbLast = performance.now();
    w.__tbN = 0;
    w.__tbDoc = Math.random();
    watch(w, false);
  }
  const frames = (win) => {
    for (let i = 0; i < win.frames.length; i++) {
      let f;
      try { f = win.frames[i]; if (!f.document) continue; } catch { continue; }
      watch(f, !first);
      frames(f);
    }
  };
  try { frames(w); } catch {}
  return JSON.stringify({
    idle: Math.round(performance.now() - w.__tbLast),
    ready: document.readyState,
    url: location.href,
    title: document.title || '',
    n: w.__tbN,
    doc: w.__tbDoc,
  });
}"""

# 3. Browser Use's POINT_JS + named blocker walk (runs with `this = {sharedId}`)
POINT_JS = r"""function(editableCover) {
  const e = this.nodeType === 1 ? this : this.parentElement;
  if (!e || !e.isConnected) return JSON.stringify({ err: 'Target detached (run snapshot again)' });
  if (e.matches && (e.matches(':disabled') || e.closest('[inert]'))) return JSON.stringify({ err: 'Target disabled' });
  if (e.matches && e.matches('input[type=file]')) return JSON.stringify({ err: 'File input: use `tor-browser upload @ref <path>` instead of click' });
  if (typeof e.checkVisibility === 'function' && !e.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) {
    return JSON.stringify({ err: 'Target hidden' });
  }
  const r = e.getBoundingClientRect();
  const x = r.x + r.width / 2, y = r.y + r.height / 2;
  if (!r.width || !r.height) return JSON.stringify({ err: 'Target has zero size' });
  const inView = x >= 0 && y >= 0 && x < window.innerWidth && y < window.innerHeight;
  if (!inView) return JSON.stringify({ needScroll: true });

  const root = e.getRootNode();
  const hit = (root.elementFromPoint ? root.elementFromPoint(x, y) : document.elementFromPoint(x, y));
  const textField = (n) => n && (['INPUT', 'TEXTAREA'].includes(n.tagName) || n.isContentEditable);
  const covered = !!(
    hit &&
    !e.contains(hit) &&
    !(hit.contains(e) && getComputedStyle(hit).pointerEvents !== 'none' && hit.tagName === 'LABEL') &&
    !(editableCover && textField(e) && textField(hit))
  );
  let blocker = '';
  if (covered && hit) {
    let cur = hit;
    while (cur && cur !== document.body && cur !== document.documentElement) {
      const lbl = (cur.getAttribute && (cur.getAttribute('aria-label') || cur.getAttribute('role') || '')) || '';
      const txt = (cur.innerText || cur.textContent || '').replace(/\s+/g, ' ').trim();
      if (lbl || (txt && txt.length <= 80)) {
        const tag = (cur.tagName || '').toLowerCase();
        const id = cur.id ? '#' + cur.id : '';
        blocker = `<${tag}${id}> "${(lbl || txt).slice(0, 60)}"`;
        break;
      }
      cur = cur.parentElement;
    }
    if (!blocker) blocker = `<${(hit.tagName || 'element').toLowerCase()}${hit.id ? '#' + hit.id : ''}>`;
  }
  return JSON.stringify({ x: Math.round(x), y: Math.round(y), covered, blocker });
}"""

CENTER_JS = r"""function() {
  const e = this.nodeType === 1 ? this : this.parentElement;
  if (e && e.scrollIntoView) e.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
  return true;
}"""

# Browser Use KIND_JS: CSS visibility only (allows opacity:0 native <select>)
KIND_JS = r"""function() {
  const e = this.nodeType === 1 ? this : this.parentElement;
  if (!e || !e.isConnected) return JSON.stringify({ err: 'Target detached' });
  if (e.matches && (e.matches(':disabled') || e.closest('[inert]'))) return JSON.stringify({ err: 'Target disabled' });
  if (typeof e.checkVisibility === 'function' && !e.checkVisibility({ checkVisibilityCSS: true })) {
    return JSON.stringify({ err: 'Target hidden' });
  }
  return JSON.stringify({ tag: (e.tagName || '').toUpperCase(), type: (e.type || '').toLowerCase(), ce: !!e.isContentEditable });
}"""

SELECT_JS = r"""function(want) {
  const n = (s) => String(s || '').replace(/\s+/g, ' ').trim().toLowerCase();
  const opts = [...this.options].filter(o => !o.disabled);
  const pre = opts.filter(o => n(o.label).startsWith(n(want)));
  const o = opts.find(o => n(o.label) === n(want) || n(o.value) === n(want)) ?? (pre.length === 1 ? pre[0] : undefined);
  if (!o) {
    const list = (pre.length > 1 ? pre : opts).slice(0, 40).map(x => x.label).join(' | ');
    return JSON.stringify({ err: (pre.length > 1 ? 'Several options start with ' : 'No option matching ') + JSON.stringify(want) + '. Options: ' + list });
  }
  this.value = o.value;
  this.dispatchEvent(new Event('input', { bubbles: true }));
  this.dispatchEvent(new Event('change', { bubbles: true }));
  return JSON.stringify({ ok: true, label: o.label });
}"""

DATE_JS = r"""function(v) {
  const s = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
  const old = this.value;
  s.call(this, v);
  if (this.value !== v) {
    s.call(this, old);
    return JSON.stringify({ err: 'Invalid native date/time value; use ISO format (e.g. YYYY-MM-DD)' });
  }
  this.dispatchEvent(new Event('input', { bubbles: true }));
  this.dispatchEvent(new Event('change', { bubbles: true }));
  return JSON.stringify({ ok: true, value: this.value });
}"""

MOVED_JS = r"""function() {
  const e = this.nodeType === 1 ? this : this.parentElement;
  let a = document.activeElement;
  while (a && a.shadowRoot && a.shadowRoot.activeElement) a = a.shadowRoot.activeElement;
  return !!a && a !== e && !e.contains(a) && (['INPUT', 'TEXTAREA'].includes(a.tagName) || a.isContentEditable);
}"""

VALUE_JS = r"""function() {
  const e = this.nodeType === 1 ? this : this.parentElement;
  if (!e) return '';
  return e.isContentEditable ? (e.innerText || '') : String(e.value ?? '');
}"""

ACTIVE_VALUE_JS = r"""function() {
  let a = document.activeElement;
  while (a && a.shadowRoot && a.shadowRoot.activeElement) a = a.shadowRoot.activeElement;
  return a ? (a.isContentEditable ? (a.innerText || '') : String(a.value ?? '')) : '';
}"""

SET_VALUE_FALLBACK_JS = r"""function(text) {
  const e = this.nodeType === 1 ? this : this.parentElement;
  if (!e) return false;
  if (e.isContentEditable) {
    e.textContent = text;
  } else {
    const proto = e.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
    if (setter) setter.call(e, text);
    else e.value = text;
  }
  e.dispatchEvent(new Event('input', { bubbles: true }));
  e.dispatchEvent(new Event('change', { bubbles: true }));
  return true;
}"""

# Temporary overlay for `screenshot --annotate` (removed immediately in finally)
ANNOTATE_JS = r"""function(pairsJson) {
  const pairs = JSON.parse(pairsJson);
  const old = document.getElementById('__tb_annot__');
  if (old) old.remove();
  const box = document.createElement('div');
  box.id = '__tb_annot__';
  box.style.cssText = 'position:fixed;inset:0;pointer-events:none;z-index:2147483647;';
  for (let i = 0; i < pairs.length; i++) {
    const label = pairs[i];
    const el = arguments[i + 1];
    if (!el || !el.getBoundingClientRect) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2 || r.bottom < 0 || r.top > window.innerHeight) continue;
    const outline = document.createElement('div');
    outline.style.cssText = `position:fixed;left:${r.left}px;top:${r.top}px;width:${r.width}px;height:${r.height}px;border:2px solid #e11d48;box-sizing:border-box;`;
    const tag = document.createElement('span');
    tag.textContent = label;
    tag.style.cssText = 'position:absolute;top:-14px;left:-2px;background:#e11d48;color:#fff;font:bold 10px/12px monospace;padding:1px 3px;border-radius:2px;';
    outline.appendChild(tag);
    box.appendChild(outline);
  }
  (document.documentElement || document.body).appendChild(box);
  return true;
}"""

UNANNOTATE_JS = r"""function() {
  const old = document.getElementById('__tb_annot__');
  if (old) old.remove();
  return true;
}"""
