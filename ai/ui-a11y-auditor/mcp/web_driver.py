"""Dual-engine Web UI Accessibility Driver (Chromium CDP + Firefox WebDriver BiDi).

Zero third-party dependencies (Python 3.9+ stdlib only). Automatically detects
available Chromium-family browsers (Chrome, Chromium, Brave, Edge, Arc, Playwright
Chromium) or Firefox and drives them over their native debugging WebSockets to
interact with live web apps and evaluate WCAG 2.1/2.2 accessibility.
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from scoring import compute_accessibility_score
from ws_client import JsonRpcWebSocketClient, WebSocketError


# Self-contained WCAG 2.1/2.2 live DOM + computed style + ARIA evaluator JS.
# Works identically in Chromium CDP, Firefox WebDriver BiDi, and any browser console.
WEB_A11Y_AUDIT_JS = r"""
(() => {
  const findings = [];
  let passedChecks = 0;

  const isVisible = (el) => {
    if (!el || el.nodeType !== 1) return false;
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) {
      return false;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };

  const cssPath = (el) => {
    if (!el || el.nodeType !== 1) return '';
    if (el.id) return '#' + CSS.escape(el.id);
    const parts = [];
    let cur = el;
    while (cur && cur.nodeType === 1 && parts.length < 4) {
      let seg = cur.tagName.toLowerCase();
      if (cur.classList && cur.classList.length > 0) {
        seg += '.' + Array.from(cur.classList).slice(0, 2).map(c => CSS.escape(c)).join('.');
      }
      parts.unshift(seg);
      cur = cur.parentElement;
    }
    return parts.join(' > ');
  };

  const snippet = (el) => {
    try {
      const html = el.outerHTML || '';
      return html.length > 160 ? html.slice(0, 160) + '...' : html;
    } catch (_) {
      return el.tagName ? '<' + el.tagName.toLowerCase() + '>' : '';
    }
  };

  const parseColor = (str) => {
    if (!str) return null;
    const m = str.match(/rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)(?:\s*,\s*([\d.]+))?\s*\)/i);
    if (!m) return null;
    return {
      r: parseFloat(m[1]),
      g: parseFloat(m[2]),
      b: parseFloat(m[3]),
      a: m[4] === undefined ? 1 : parseFloat(m[4]),
    };
  };

  const compositeOver = (fg, bg) => {
    const a = fg.a;
    return {
      r: fg.r * a + bg.r * (1 - a),
      g: fg.g * a + bg.g * (1 - a),
      b: fg.b * a + bg.b * (1 - a),
      a: 1,
    };
  };

  const effectiveBg = (el) => {
    const layers = [];
    let cur = el;
    while (cur && cur.nodeType === 1) {
      const c = parseColor(window.getComputedStyle(cur).backgroundColor);
      if (c && c.a > 0) {
        layers.unshift(c);
        if (c.a >= 0.999) break;
      }
      cur = cur.parentElement;
    }
    let acc = { r: 255, g: 255, b: 255, a: 1 };
    for (const layer of layers) {
      acc = compositeOver(layer, acc);
    }
    return acc;
  };

  const relLuminance = (c) => {
    const lin = (v) => {
      const s = v / 255;
      return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
    };
    return 0.2126 * lin(c.r) + 0.7152 * lin(c.g) + 0.0722 * lin(c.b);
  };

  const contrastRatio = (c1, c2) => {
    const l1 = relLuminance(c1);
    const l2 = relLuminance(c2);
    const hi = Math.max(l1, l2);
    const lo = Math.min(l1, l2);
    return (hi + 0.05) / (lo + 0.05);
  };

  const getAccessibleName = (el) => {
    if (!el) return '';
    const ariaLabel = (el.getAttribute('aria-label') || '').trim();
    if (ariaLabel) return ariaLabel;
    const labelledBy = (el.getAttribute('aria-labelledby') || '').trim();
    if (labelledBy) {
      const text = labelledBy.split(/\s+/)
        .map(id => document.getElementById(id))
        .filter(Boolean)
        .map(n => (n.textContent || '').trim())
        .join(' ')
        .trim();
      if (text) return text;
    }
    const tag = el.tagName.toLowerCase();
    if (tag === 'img' || tag === 'area') {
      const alt = el.getAttribute('alt');
      if (alt !== null) return alt.trim();
    }
    if (tag === 'input' || tag === 'select' || tag === 'textarea') {
      if (el.id) {
        const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
        if (lbl && (lbl.textContent || '').trim()) return lbl.textContent.trim();
      }
      const parentLbl = el.closest('label');
      if (parentLbl && (parentLbl.textContent || '').trim()) return parentLbl.textContent.trim();
      if (tag === 'input' && ['button', 'submit', 'reset'].includes((el.type || '').toLowerCase())) {
        if ((el.value || '').trim()) return el.value.trim();
      }
      if (tag === 'input' && (el.type || '').toLowerCase() === 'image') {
        if ((el.getAttribute('alt') || '').trim()) return el.getAttribute('alt').trim();
      }
    }
    if (tag === 'svg') {
      const t = el.querySelector('title');
      if (t && (t.textContent || '').trim()) return t.textContent.trim();
    }
    const imgChild = el.querySelector && el.querySelector('img[alt]');
    const inner = (el.innerText || el.textContent || '').trim();
    if (inner) return inner;
    if (imgChild && (imgChild.getAttribute('alt') || '').trim()) return imgChild.getAttribute('alt').trim();
    const title = (el.getAttribute('title') || '').trim();
    return title;
  };

  const addFinding = (rule_id, principle, severity, wcag, message, el, details) => {
    findings.push({
      rule_id,
      principle,
      severity,
      wcag,
      message,
      selector: el ? cssPath(el) : '',
      snippet: el ? snippet(el) : '',
      details: details || {},
    });
  };

  // 1. Document Language (WCAG 3.1.1 A)
  const htmlEl = document.documentElement;
  const lang = (htmlEl.getAttribute('lang') || '').trim();
  if (!lang) {
    addFinding('html-has-lang', 'understandable', 'serious', '3.1.1 Language of Page (A)',
      'Document <html> element is missing a lang attribute.', htmlEl);
  } else if (!/^[a-zA-Z]{2,3}(-[a-zA-Z0-9]{2,8})*$/.test(lang)) {
    addFinding('html-lang-valid', 'understandable', 'moderate', '3.1.1 Language of Page (A)',
      `Document <html lang="${lang}"> is not a valid BCP-47 language tag.`, htmlEl);
  } else {
    passedChecks++;
  }

  // 2. Document Title (WCAG 2.4.2 A)
  if (!(document.title || '').trim()) {
    addFinding('document-title', 'operable', 'serious', '2.4.2 Page Titled (A)',
      'Page is missing a non-empty <title> element.', document.head || htmlEl);
  } else {
    passedChecks++;
  }

  // 3. Viewport Zoom Lock (WCAG 1.4.4 AA)
  const vpMeta = document.querySelector('meta[name="viewport"]');
  if (vpMeta) {
    const content = (vpMeta.getAttribute('content') || '').toLowerCase();
    const maxScaleMatch = content.match(/maximum-scale\s*=\s*([\d.]+)/);
    const maxScale = maxScaleMatch ? parseFloat(maxScaleMatch[1]) : null;
    if (content.includes('user-scalable=no') || content.includes('user-scalable=0') || (maxScale !== null && maxScale < 2)) {
      addFinding('meta-viewport-zoom', 'perceivable', 'critical', '1.4.4 Resize Text (AA)',
        'Viewport meta tag disables or restricts pinch-to-zoom scaling.', vpMeta, { content });
    } else {
      passedChecks++;
    }
  } else {
    passedChecks++;
  }

  // 4. Landmarks (WCAG 1.3.1 / 2.4.1)
  const mainLandmarks = document.querySelectorAll('main, [role="main"]');
  if (mainLandmarks.length === 0) {
    addFinding('landmark-main', 'operable', 'moderate', '2.4.1 Bypass Blocks (A)',
      'Page has no <main> or role="main" landmark.', document.body);
  } else if (mainLandmarks.length > 1) {
    addFinding('landmark-main-unique', 'operable', 'minor', '1.3.1 Info and Relationships (A)',
      `Page has ${mainLandmarks.length} main landmarks; there should be at most one primary main landmark.`, mainLandmarks[1]);
  } else {
    passedChecks++;
  }

  // 5. Heading Hierarchy (WCAG 1.3.1 / 2.4.6)
  const headings = Array.from(document.querySelectorAll('h1,h2,h3,h4,h5,h6,[role="heading"]')).filter(isVisible);
  const h1Count = headings.filter(h => h.tagName === 'H1' || h.getAttribute('aria-level') === '1').length;
  if (headings.length > 0 && h1Count === 0) {
    addFinding('page-has-heading-one', 'operable', 'moderate', '2.4.6 Headings and Labels (AA)',
      'Page has visible headings but no <h1> top-level heading.', headings[0]);
  } else if (h1Count > 1) {
    addFinding('multiple-h1', 'operable', 'minor', '1.3.1 Info and Relationships (A)',
      `Page has ${h1Count} visible <h1> headings.`, headings[0]);
  } else if (h1Count === 1) {
    passedChecks++;
  }
  let prevLevel = 0;
  for (const h of headings) {
    const level = h.tagName.startsWith('H') ? parseInt(h.tagName.slice(1), 10) : parseInt(h.getAttribute('aria-level') || '2', 10);
    if (prevLevel > 0 && level > prevLevel + 1) {
      addFinding('heading-order', 'operable', 'moderate', '1.3.1 Info and Relationships (A)',
        `Heading level skipped from h${prevLevel} to h${level}.`, h, { from: prevLevel, to: level });
    }
    if (!(h.textContent || '').trim()) {
      addFinding('empty-heading', 'operable', 'serious', '2.4.6 Headings and Labels (AA)',
        'Visible heading element has no text content.', h);
    }
    prevLevel = level;
  }

  // 6. Images & Non-Text Content (WCAG 1.1.1 A)
  const imgs = Array.from(document.querySelectorAll('img')).filter(isVisible);
  let imgsOk = true;
  for (const img of imgs) {
    const role = (img.getAttribute('role') || '').toLowerCase();
    const ariaHidden = img.getAttribute('aria-hidden') === 'true';
    if (role === 'presentation' || role === 'none' || ariaHidden) continue;
    const hasAlt = img.hasAttribute('alt');
    const alt = img.getAttribute('alt') || '';
    if (!hasAlt && !img.getAttribute('aria-label') && !img.getAttribute('aria-labelledby')) {
      imgsOk = false;
      addFinding('image-alt', 'perceivable', 'critical', '1.1.1 Non-text Content (A)',
        'Visible <img> element is missing an alt attribute.', img);
    } else if (/\.(png|jpe?g|gif|webp|svg|bmp)$/i.test(alt.trim()) || /^img[_-]?\d+/i.test(alt.trim())) {
      imgsOk = false;
      addFinding('image-alt-suspicious', 'perceivable', 'moderate', '1.1.1 Non-text Content (A)',
        `Image alt text looks like a raw filename ("${alt.trim()}").`, img);
    }
  }
  if (imgs.length > 0 && imgsOk) passedChecks++;

  // SVGs with role="img"
  for (const svg of Array.from(document.querySelectorAll('svg[role="img"]')).filter(isVisible)) {
    if (!getAccessibleName(svg)) {
      addFinding('svg-img-alt', 'perceivable', 'serious', '1.1.1 Non-text Content (A)',
        'Visible <svg role="img"> is missing an accessible name (<title>, aria-label, or aria-labelledby).', svg);
    }
  }

  // Media captions
  for (const video of Array.from(document.querySelectorAll('video')).filter(isVisible)) {
    if (!video.querySelector('track[kind="captions"], track[kind="subtitles"]')) {
      addFinding('video-caption', 'perceivable', 'critical', '1.2.2 Captions (Prerecorded) (A)',
        'Visible <video> element has no captions or subtitles <track>.', video);
    }
  }

  // 7. Form Controls & Labels (WCAG 1.3.1 / 3.3.2 / 4.1.2)
  const formControls = Array.from(document.querySelectorAll('input, select, textarea')).filter(el => {
    const t = (el.type || '').toLowerCase();
    return t !== 'hidden' && isVisible(el);
  });
  let formsOk = true;
  for (const ctrl of formControls) {
    const name = getAccessibleName(ctrl);
    const placeholder = (ctrl.getAttribute('placeholder') || '').trim();
    if (!name) {
      formsOk = false;
      if (placeholder) {
        addFinding('label-placeholder-only', 'understandable', 'serious', '3.3.2 Labels or Instructions (A)',
          `Form control relies only on placeholder ("${placeholder}") instead of a programmatic label.`, ctrl);
      } else {
        addFinding('form-label', 'understandable', 'critical', '1.3.1 Info and Relationships (A)',
          'Visible form control has no programmatic <label>, aria-label, or aria-labelledby.', ctrl);
      }
    }
  }
  if (formControls.length > 0 && formsOk) passedChecks++;

  // 8. Buttons, Links, Icon Controls, Target Size (WCAG 4.1.2 / 2.4.4 / 2.5.8)
  const vagueLinkRe = /^(click here|here|more|read more|learn more|link|details|go)$/i;
  const interactiveSel = 'a[href], button, [role="button"], [role="link"], [role="menuitem"], [role="tab"], [role="checkbox"], [role="switch"], [role="radio"], summary';
  const interactives = Array.from(document.querySelectorAll(interactiveSel)).filter(isVisible);
  let namesOk = true;
  let targetsOk = true;
  let targetViolations = 0;

  for (const el of interactives) {
    const name = getAccessibleName(el);
    if (!name) {
      namesOk = false;
      const tag = el.tagName.toLowerCase();
      addFinding(
        tag === 'a' ? 'link-name' : 'button-name',
        'robust',
        'critical',
        '4.1.2 Name, Role, Value (A)',
        `Interactive <${tag}> element has no discernible accessible name.`,
        el
      );
    } else if (el.tagName === 'A' && vagueLinkRe.test(name) && !el.getAttribute('aria-label') && !el.getAttribute('aria-labelledby')) {
      addFinding('link-vague-text', 'operable', 'minor', '2.4.4 Link Purpose (In Context) (A)',
        `Link uses non-descriptive text "${name}".`, el);
    }

    // Target Size Minimum (WCAG 2.2 SC 2.5.8 AA: 24x24 CSS px, exempt inline text links inside paragraphs)
    const style = window.getComputedStyle(el);
    const isInlineLink = el.tagName === 'A' && style.display === 'inline';
    const rect = el.getBoundingClientRect();
    if (!isInlineLink && (rect.width < 24 || rect.height < 24)) {
      targetsOk = false;
      targetViolations++;
      if (targetViolations <= 15) {
        addFinding('target-size-minimum', 'operable', 'moderate', '2.5.8 Target Size (Minimum) (AA)',
          `Interactive target is ${Math.round(rect.width)}x${Math.round(rect.height)}px (below 24x24px WCAG 2.2 AA minimum).`,
          el, { width: Math.round(rect.width), height: Math.round(rect.height) });
      }
    }
  }
  if (interactives.length > 0 && namesOk) passedChecks++;
  if (interactives.length > 0 && targetsOk) passedChecks++;

  // Clickable non-interactive elements (div/span with onclick or cursor:pointer lacking role/tabindex)
  let nonInteractiveClickCount = 0;
  for (const el of Array.from(document.querySelectorAll('div, span, li, p, img, svg')).filter(isVisible)) {
    if (el.matches(interactiveSel) || el.closest('a[href], button, label, [role="button"], [role="link"]')) continue;
    const hasOnClick = el.hasAttribute('onclick') || typeof el.onclick === 'function';
    const role = el.getAttribute('role');
    const tabIndex = el.getAttribute('tabindex');
    if (hasOnClick && (!role || tabIndex === null)) {
      nonInteractiveClickCount++;
      if (nonInteractiveClickCount <= 10) {
        addFinding('clickable-non-interactive', 'operable', 'serious', '2.1.1 Keyboard (A)',
          `Non-interactive <${el.tagName.toLowerCase()}> has a click handler without keyboard role/tabindex.`, el);
      }
    }
  }

  // Positive tabindex
  for (const el of Array.from(document.querySelectorAll('[tabindex]')).filter(isVisible)) {
    const ti = parseInt(el.getAttribute('tabindex') || '0', 10);
    if (ti > 0) {
      addFinding('tabindex-positive', 'operable', 'moderate', '2.4.3 Focus Order (A)',
        `Element uses positive tabindex="${ti}", which disrupts natural keyboard focus order.`, el);
    }
  }

  // 9. ARIA Validity & Hidden Focusables (WCAG 4.1.2 A)
  const validRoles = new Set([
    'alert','alertdialog','application','article','banner','blockquote','button','caption','cell',
    'checkbox','code','columnheader','combobox','complementary','contentinfo','definition','deletion',
    'dialog','directory','document','emphasis','feed','figure','form','generic','grid','gridcell',
    'group','heading','img','insertion','link','list','listbox','listitem','log','main','marquee',
    'math','meter','menu','menubar','menuitem','menuitemcheckbox','menuitemradio','navigation','none',
    'note','option','paragraph','presentation','progressbar','radio','radiogroup','region','row',
    'rowgroup','rowheader','scrollbar','search','searchbox','separator','slider','spinbutton','status',
    'strong','subscript','superscript','switch','tab','table','tablist','tabpanel','term','textbox',
    'time','timer','toolbar','tooltip','tree','treegrid','treeitem'
  ]);
  for (const el of Array.from(document.querySelectorAll('[role]')).filter(isVisible)) {
    const roles = (el.getAttribute('role') || '').trim().toLowerCase().split(/\s+/).filter(Boolean);
    const invalid = roles.filter(r => !validRoles.has(r));
    if (invalid.length > 0) {
      addFinding('aria-valid-role', 'robust', 'serious', '4.1.2 Name, Role, Value (A)',
        `Invalid ARIA role(s): ${invalid.join(', ')}.`, el);
    }
  }

  for (const el of Array.from(document.querySelectorAll('[aria-labelledby], [aria-describedby], [aria-controls]'))) {
    for (const attr of ['aria-labelledby', 'aria-describedby', 'aria-controls']) {
      const val = (el.getAttribute(attr) || '').trim();
      if (!val) continue;
      const missing = val.split(/\s+/).filter(id => !document.getElementById(id));
      if (missing.length > 0 && isVisible(el)) {
        addFinding('aria-broken-idref', 'robust', 'serious', '4.1.2 Name, Role, Value (A)',
          `${attr} references missing element id(s): ${missing.join(', ')}.`, el);
      }
    }
  }

  const focusableSel = 'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
  for (const hiddenEl of Array.from(document.querySelectorAll('[aria-hidden="true"]'))) {
    const focusables = Array.from(hiddenEl.querySelectorAll(focusableSel)).filter(isVisible);
    if (focusables.length > 0) {
      addFinding('aria-hidden-focus', 'robust', 'critical', '4.1.2 Name, Role, Value (A)',
        `Container with aria-hidden="true" contains ${focusables.length} visible focusable descendant(s).`, focusables[0]);
    }
  }

  // Duplicate IDs
  const idCounts = new Map();
  for (const el of Array.from(document.querySelectorAll('[id]'))) {
    const id = el.id;
    if (!id) continue;
    idCounts.set(id, (idCounts.get(id) || 0) + 1);
  }
  const dupIds = Array.from(idCounts.entries()).filter(([, c]) => c > 1);
  if (dupIds.length > 0) {
    addFinding('duplicate-id', 'robust', 'moderate', '4.1.1 Parsing / Unique IDs (A)',
      `Found ${dupIds.length} duplicate DOM id(s): ${dupIds.slice(0, 5).map(([id]) => id).join(', ')}.`,
      document.getElementById(dupIds[0][0]));
  } else {
    passedChecks++;
  }

  // Iframes missing title
  for (const frame of Array.from(document.querySelectorAll('iframe')).filter(isVisible)) {
    if (!(frame.getAttribute('title') || '').trim() && !frame.getAttribute('aria-label')) {
      addFinding('frame-title', 'robust', 'serious', '4.1.2 Name, Role, Value (A)',
        'Visible <iframe> is missing a title attribute.', frame);
    }
  }

  // 10. Color Contrast (WCAG 1.4.3 AA: 4.5:1 normal, 3.0:1 large)
  const textCandidates = [];
  const walker = document.createTreeWalker(document.body || htmlEl, NodeFilter.SHOW_TEXT);
  const seenEls = new Set();
  let tNode;
  while ((tNode = walker.nextNode()) && textCandidates.length < 250) {
    if (!(tNode.nodeValue || '').trim()) continue;
    const parent = tNode.parentElement;
    if (!parent || seenEls.has(parent) || !isVisible(parent)) continue;
    if (['SCRIPT', 'STYLE', 'NOSCRIPT', 'SVG'].includes(parent.tagName)) continue;
    seenEls.add(parent);
    textCandidates.push(parent);
  }

  let contrastChecked = 0;
  let contrastFailures = 0;
  for (const el of textCandidates) {
    const style = window.getComputedStyle(el);
    const fg = parseColor(style.color);
    if (!fg || fg.a === 0) continue;
    const bg = effectiveBg(el);
    const fgComp = fg.a < 1 ? compositeOver(fg, bg) : fg;
    const ratio = contrastRatio(fgComp, bg);
    const fontSize = parseFloat(style.fontSize || '16');
    const fontWeight = parseInt(style.fontWeight || '400', 10) || (style.fontWeight === 'bold' ? 700 : 400);
    const isLarge = fontSize >= 24 || (fontSize >= 18.66 && fontWeight >= 700);
    const threshold = isLarge ? 3.0 : 4.5;
    contrastChecked++;
    if (ratio < threshold) {
      contrastFailures++;
      if (contrastFailures <= 15) {
        addFinding(
          'color-contrast',
          'perceivable',
          ratio < 2.5 ? 'critical' : 'serious',
          '1.4.3 Contrast (Minimum) (AA)',
          `Text contrast ratio is ${ratio.toFixed(2)}:1 (requires >= ${threshold.toFixed(1)}:1 for ${isLarge ? 'large' : 'normal'} text).`,
          el,
          {
            ratio: Number(ratio.toFixed(2)),
            required: threshold,
            fontSize: `${fontSize}px`,
            color: style.color,
            background: `rgb(${Math.round(bg.r)}, ${Math.round(bg.g)}, ${Math.round(bg.b)})`,
            text: (el.innerText || '').trim().slice(0, 60),
          }
        );
      }
    }
  }
  if (contrastChecked > 0 && contrastFailures === 0) passedChecks++;

  // Summary inventory of interactive elements so the agent can click/explore
  const interactiveInventory = interactives.slice(0, 40).map((el, idx) => {
    const r = el.getBoundingClientRect();
    return {
      index: idx,
      tag: el.tagName.toLowerCase(),
      role: el.getAttribute('role') || '',
      name: getAccessibleName(el).slice(0, 80),
      selector: cssPath(el),
      rect: { x: Math.round(r.x), y: Math.round(r.y), width: Math.round(r.width), height: Math.round(r.height) },
    };
  });

  return JSON.stringify({
    url: window.location.href,
    title: document.title,
    lang,
    viewport: { width: window.innerWidth, height: window.innerHeight },
    counts: {
      headings: headings.length,
      images: imgs.length,
      form_controls: formControls.length,
      interactive_elements: interactives.length,
      contrast_elements_checked: contrastChecked,
    },
    passed_checks: passedChecks,
    findings,
    interactive_elements: interactiveInventory,
  });
})();
"""


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def detect_installed_browsers() -> List[Dict[str, str]]:
    """Discover Chromium-family browsers and Firefox across macOS, Linux, and Windows."""
    found: List[Dict[str, str]] = []
    seen: set = set()

    def add(name: str, protocol: str, path: Optional[str]) -> None:
        if path and os.path.isfile(path) and os.access(path, os.X_OK) and path not in seen:
            seen.add(path)
            found.append({"name": name, "protocol": protocol, "binary": path})

    env_bin = os.environ.get("A11Y_BROWSER_BIN")
    if env_bin:
        proto = "bidi" if "firefox" in env_bin.lower() else "cdp"
        add("custom", proto, env_bin)

    chromium_candidates = [
        ("chrome", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        ("chromium", "/Applications/Chromium.app/Contents/MacOS/Chromium"),
        ("brave", "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
        ("edge", "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
        ("arc", "/Applications/Arc.app/Contents/MacOS/Arc"),
        ("chrome", shutil.which("google-chrome")),
        ("chrome", shutil.which("google-chrome-stable")),
        ("chromium", shutil.which("chromium")),
        ("chromium", shutil.which("chromium-browser")),
        ("edge", shutil.which("microsoft-edge")),
    ]
    for name, p in chromium_candidates:
        add(name, "cdp", p)

    # Check Playwright cached Chromium if present
    home = str(Path.home())
    for pattern in [
        os.path.join(home, "Library", "Caches", "ms-playwright", "chromium-*", "chrome-mac*", "*.app", "Contents", "MacOS", "*"),
        os.path.join(home, ".cache", "ms-playwright", "chromium-*", "chrome-linux", "chrome"),
    ]:
        for match in sorted(glob.glob(pattern), reverse=True):
            add("playwright-chromium", "cdp", match)

    firefox_candidates = [
        ("firefox", "/Applications/Firefox.app/Contents/MacOS/firefox"),
        ("firefox-dev", "/Applications/Firefox Developer Edition.app/Contents/MacOS/firefox"),
        ("firefox", shutil.which("firefox")),
    ]
    for name, p in firefox_candidates:
        add(name, "bidi", p)

    return found


class BaseBrowserSession:
    protocol: str = "unknown"
    browser_name: str = "unknown"

    def navigate(self, url: str) -> Dict[str, Any]:
        raise NotImplementedError

    def eval_json(self, expression: str) -> Any:
        raise NotImplementedError

    def set_viewport(self, width: int, height: int) -> None:
        raise NotImplementedError

    def press_key(self, key: str) -> None:
        raise NotImplementedError

    def get_ax_tree_summary(self) -> Optional[Dict[str, Any]]:
        return None

    def close(self) -> None:
        raise NotImplementedError


class CDPBrowserSession(BaseBrowserSession):
    """Chromium-family browser controlled via Chrome DevTools Protocol (CDP)."""

    protocol = "cdp"

    def __init__(self, binary: str, browser_name: str, headless: bool = True, width: int = 1280, height: int = 800) -> None:
        self.browser_name = browser_name
        self.port = find_free_port()
        self.user_data_dir = tempfile.mkdtemp(prefix="a11y_cdp_")
        cmd = [
            binary,
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self.user_data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            f"--window-size={width},{height}",
        ]
        if headless:
            cmd.append("--headless=new")
        cmd.append("about:blank")

        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        ws_url = self._wait_for_target_ws()
        self.rpc = JsonRpcWebSocketClient(ws_url, timeout=20.0)
        self.rpc.call("Page.enable")
        self.rpc.call("Runtime.enable")
        try:
            self.rpc.call("Accessibility.enable")
        except Exception:
            pass
        self.set_viewport(width, height)

    def _wait_for_target_ws(self, timeout: float = 15.0) -> str:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                err = (self.proc.stderr.read().decode(errors="replace") if self.proc.stderr else "")[:300]
                raise RuntimeError(f"Browser exited prematurely: {err}")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/list", timeout=1.5) as resp:
                    targets = json.loads(resp.read().decode("utf-8"))
                    for t in targets:
                        if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                            return str(t["webSocketDebuggerUrl"])
            except Exception:
                time.sleep(0.2)
        raise TimeoutError(f"Timed out waiting for Chromium CDP on port {self.port}.")

    def navigate(self, url: str) -> Dict[str, Any]:
        self.rpc.call("Page.navigate", {"url": url})
        # Wait for document readyState == complete
        deadline = time.time() + 15.0
        while time.time() < deadline:
            try:
                state = self.eval_json("JSON.stringify(document.readyState)")
                if state == "complete":
                    break
            except Exception:
                pass
            time.sleep(0.2)
        time.sleep(0.4)
        return self.eval_json("JSON.stringify({url: location.href, title: document.title})")

    def eval_json(self, expression: str) -> Any:
        res = self.rpc.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
        if isinstance(res, dict) and res.get("exceptionDetails"):
            raise RuntimeError(f"JS evaluation error: {res['exceptionDetails']}")
        val = (res or {}).get("result", {}).get("value")
        if isinstance(val, str):
            try:
                return json.loads(val)
            except json.JSONDecodeError:
                return val
        return val

    def set_viewport(self, width: int, height: int) -> None:
        self.rpc.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": width <= 480},
        )

    def press_key(self, key: str) -> None:
        key_codes = {"Tab": 9, "Enter": 13, "Escape": 27, "Space": 32, "ArrowDown": 40, "ArrowUp": 38}
        code = key_codes.get(key, 0)
        text = " " if key == "Space" else ("\r" if key == "Enter" else "")
        self.rpc.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": key, "windowsVirtualKeyCode": code, "text": text})
        self.rpc.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": key, "windowsVirtualKeyCode": code})

    def get_ax_tree_summary(self) -> Optional[Dict[str, Any]]:
        try:
            res = self.rpc.call("Accessibility.getFullAXTree")
            nodes = (res or {}).get("nodes") or []
            roles: Dict[str, int] = {}
            ignored = 0
            for n in nodes:
                if n.get("ignored"):
                    ignored += 1
                    continue
                role = (n.get("role") or {}).get("value", "unknown")
                roles[role] = roles.get(role, 0) + 1
            return {"total_ax_nodes": len(nodes), "ignored_nodes": ignored, "role_counts": roles}
        except Exception:
            return None

    def close(self) -> None:
        try:
            self.rpc.close()
        except Exception:
            pass
        try:
            self.proc.terminate()
            self.proc.wait(timeout=3)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass
        shutil.rmtree(self.user_data_dir, ignore_errors=True)


class FirefoxBiDiSession(BaseBrowserSession):
    """Firefox browser controlled via W3C WebDriver BiDi."""

    protocol = "bidi"

    def __init__(self, binary: str, browser_name: str = "firefox", headless: bool = True, width: int = 1280, height: int = 800) -> None:
        self.browser_name = browser_name
        self.port = find_free_port()
        self.profile_dir = tempfile.mkdtemp(prefix="a11y_ff_bidi_")
        cmd = [
            binary,
            "--no-remote",
            "--profile",
            self.profile_dir,
            f"--remote-debugging-port={self.port}",
            f"--window-size={width},{height}",
        ]
        if headless:
            cmd.append("--headless")

        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self._wait_for_port()
        self.rpc = JsonRpcWebSocketClient(f"ws://127.0.0.1:{self.port}/session", timeout=20.0)
        self.rpc.call("session.new", {"capabilities": {}})
        tree = self.rpc.call("browsingContext.getTree", {})
        contexts = (tree or {}).get("contexts") or []
        if not contexts:
            created = self.rpc.call("browsingContext.create", {"type": "tab"})
            self.context_id = created["context"]
        else:
            self.context_id = contexts[0]["context"]
        try:
            self.set_viewport(width, height)
        except Exception:
            pass

    def _wait_for_port(self, timeout: float = 15.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                err = (self.proc.stderr.read().decode(errors="replace") if self.proc.stderr else "")[:300]
                raise RuntimeError(f"Firefox exited prematurely: {err}")
            s = socket.socket()
            try:
                s.connect(("127.0.0.1", self.port))
                s.close()
                time.sleep(0.25)
                return
            except OSError:
                s.close()
                time.sleep(0.25)
        raise TimeoutError(f"Timed out waiting for Firefox WebDriver BiDi on port {self.port}.")

    def navigate(self, url: str) -> Dict[str, Any]:
        self.rpc.call("browsingContext.navigate", {"context": self.context_id, "url": url, "wait": "complete"}, timeout=25.0)
        time.sleep(0.35)
        return self.eval_json("JSON.stringify({url: location.href, title: document.title})")

    def eval_json(self, expression: str) -> Any:
        res = self.rpc.call(
            "script.evaluate",
            {
                "expression": expression,
                "target": {"context": self.context_id},
                "awaitPromise": True,
                "resultOwnership": "none",
            },
            timeout=25.0,
        )
        if not isinstance(res, dict):
            return res
        if res.get("type") == "exception":
            details = res.get("exceptionDetails") or {}
            raise RuntimeError(f"JS exception: {details.get('text') or details}")
        rv = res.get("result") or {}
        val = rv.get("value")
        if isinstance(val, str):
            try:
                return json.loads(val)
            except json.JSONDecodeError:
                return val
        return val

    def set_viewport(self, width: int, height: int) -> None:
        self.rpc.call(
            "browsingContext.setViewport",
            {"context": self.context_id, "viewport": {"width": width, "height": height}},
        )

    def press_key(self, key: str) -> None:
        key_map = {
            "Tab": "\uE004",
            "Enter": "\uE007",
            "Escape": "\uE00C",
            "Space": " ",
            "ArrowDown": "\uE015",
            "ArrowUp": "\uE013",
            "ArrowLeft": "\uE012",
            "ArrowRight": "\uE014",
        }
        val = key_map.get(key, key)
        self.rpc.call(
            "input.performActions",
            {
                "context": self.context_id,
                "actions": [
                    {
                        "type": "key",
                        "id": "keyboard",
                        "actions": [
                            {"type": "keyDown", "value": val},
                            {"type": "keyUp", "value": val},
                        ],
                    }
                ],
            },
        )

    def close(self) -> None:
        try:
            self.rpc.call("session.end", {})
        except Exception:
            pass
        try:
            self.rpc.close()
        except Exception:
            pass
        try:
            self.proc.terminate()
            self.proc.wait(timeout=3)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass
        shutil.rmtree(self.profile_dir, ignore_errors=True)


def open_browser_session(
    browser: Optional[str] = None,
    headless: bool = True,
    width: int = 1280,
    height: int = 800,
) -> BaseBrowserSession:
    installed = detect_installed_browsers()
    if not installed:
        raise RuntimeError(
            "No supported Chromium or Firefox browser binary found on this machine. "
            "Install Chrome/Chromium or Firefox, set A11Y_BROWSER_BIN, or use Antigravity's built-in browser subagent."
        )
    chosen = None
    if browser:
        b_low = browser.lower()
        for item in installed:
            if b_low in item["name"].lower() or b_low == item["protocol"]:
                chosen = item
                break
    if chosen is None:
        chosen = installed[0]

    if chosen["protocol"] == "cdp":
        return CDPBrowserSession(chosen["binary"], chosen["name"], headless=headless, width=width, height=height)
    return FirefoxBiDiSession(chosen["binary"], chosen["name"], headless=headless, width=width, height=height)


def run_keyboard_walk(session: BaseBrowserSession, max_tabs: int = 20) -> Dict[str, Any]:
    """Dispatch real Tab key presses to verify keyboard reachability, traps, and focus visibility."""
    # Blur any active element first
    session.eval_json("JSON.stringify((document.activeElement && document.activeElement.blur(), true))")

    visited: List[Dict[str, Any]] = []
    findings: List[Dict[str, Any]] = []
    missing_focus_indicator = 0
    consecutive_same = 0
    prev_sig = None

    inspect_active_js = r"""
    (() => {
      const el = document.activeElement;
      if (!el || el === document.body || el === document.documentElement) {
        return JSON.stringify({tag: 'BODY', selector: 'body', focus_visible: true, sig: 'BODY'});
      }
      const st = window.getComputedStyle(el);
      const outlineW = parseFloat(st.outlineWidth || '0');
      const hasOutline = st.outlineStyle !== 'none' && outlineW > 0;
      const hasShadow = st.boxShadow && st.boxShadow !== 'none';
      const sig = el.tagName + '|' + (el.id || '') + '|' + (el.getAttribute('name') || '') + '|' + (el.textContent || '').trim().slice(0, 30);
      return JSON.stringify({
        tag: el.tagName.toLowerCase(),
        id: el.id || '',
        role: el.getAttribute('role') || '',
        text: (el.innerText || el.getAttribute('aria-label') || '').trim().slice(0, 50),
        outline: `${st.outlineWidth} ${st.outlineStyle} ${st.outlineColor}`,
        boxShadow: st.boxShadow || 'none',
        focus_visible: Boolean(hasOutline || hasShadow),
        sig,
      });
    })()
    """

    for step in range(max_tabs):
        session.press_key("Tab")
        time.sleep(0.06)
        info = session.eval_json(inspect_active_js)
        if not isinstance(info, dict):
            break
        sig = info.get("sig", "")
        if sig == "BODY" and step > 0 and visited:
            break
        if sig == prev_sig and sig != "BODY":
            consecutive_same += 1
            if consecutive_same >= 3:
                findings.append(
                    {
                        "rule_id": "keyboard-trap",
                        "principle": "operable",
                        "severity": "critical",
                        "wcag": "2.1.2 No Keyboard Trap (A)",
                        "message": f"Keyboard focus appears trapped on <{info.get('tag')}> ('{info.get('text')}') after repeated Tab presses.",
                        "selector": f"#{info['id']}" if info.get("id") else info.get("tag", ""),
                    }
                )
                break
        else:
            consecutive_same = 0
        prev_sig = sig

        if sig != "BODY":
            visited.append(info)
            if not info.get("focus_visible"):
                missing_focus_indicator += 1
                if missing_focus_indicator <= 6:
                    findings.append(
                        {
                            "rule_id": "focus-visible",
                            "principle": "operable",
                            "severity": "serious",
                            "wcag": "2.4.7 Focus Visible (AA)",
                            "message": f"Focused <{info.get('tag')}> ('{info.get('text')}') has no visible CSS outline or box-shadow focus indicator.",
                            "selector": f"#{info['id']}" if info.get("id") else info.get("tag", ""),
                            "details": {"outline": info.get("outline"), "boxShadow": info.get("boxShadow")},
                        }
                    )

    return {
        "tabs_tested": len(visited),
        "missing_focus_indicators": missing_focus_indicator,
        "focus_sequence": visited[:15],
        "findings": findings,
    }


def run_reflow_check(session: BaseBrowserSession, restore_width: int, restore_height: int) -> Dict[str, Any]:
    """Check WCAG 1.4.10 Reflow at 320px CSS viewport width for horizontal overflow."""
    try:
        session.set_viewport(320, 640)
    except Exception as exc:
        return {"overflow_px": 0, "skipped": True, "note": f"Viewport resize not supported by browser driver: {exc}", "findings": []}
    time.sleep(0.25)
    res = session.eval_json(
        "JSON.stringify({innerWidth: window.innerWidth, scrollWidth: document.documentElement.scrollWidth})"
    )
    try:
        session.set_viewport(restore_width, restore_height)
    except Exception:
        pass
    time.sleep(0.15)

    findings: List[Dict[str, Any]] = []
    overflow_px = 0
    if isinstance(res, dict):
        overflow_px = int(res.get("scrollWidth", 320)) - int(res.get("innerWidth", 320))
        if overflow_px > 4:
            findings.append(
                {
                    "rule_id": "reflow-320px",
                    "principle": "perceivable",
                    "severity": "serious" if overflow_px > 40 else "moderate",
                    "wcag": "1.4.10 Reflow (AA)",
                    "message": f"Page overflows horizontally by {overflow_px}px at 320px viewport width (scrollWidth={res.get('scrollWidth')}px).",
                    "selector": "html",
                    "details": res,
                }
            )
    return {"overflow_px": max(0, overflow_px), "findings": findings}


def run_full_web_audit(
    session: BaseBrowserSession,
    include_keyboard_walk: bool = True,
    include_reflow_check: bool = True,
) -> Dict[str, Any]:
    base = session.eval_json(WEB_A11Y_AUDIT_JS)
    if not isinstance(base, dict):
        raise RuntimeError(f"Unexpected web audit payload: {base}")

    findings: List[Dict[str, Any]] = list(base.get("findings") or [])
    passed = int(base.get("passed_checks", 0))

    vp = base.get("viewport") or {"width": 1280, "height": 800}
    keyboard_report = None
    if include_keyboard_walk:
        keyboard_report = run_keyboard_walk(session, max_tabs=18)
        findings.extend(keyboard_report["findings"])
        if keyboard_report["tabs_tested"] > 0 and not keyboard_report["findings"]:
            passed += 1

    reflow_report = None
    if include_reflow_check:
        reflow_report = run_reflow_check(session, int(vp.get("width", 1280)), int(vp.get("height", 800)))
        findings.extend(reflow_report["findings"])
        if not reflow_report["findings"]:
            passed += 1

    ax_summary = session.get_ax_tree_summary()
    score = compute_accessibility_score(findings, passed_checks=passed, platform=f"web ({session.browser_name}/{session.protocol})")

    return {
        "url": base.get("url"),
        "title": base.get("title"),
        "browser": session.browser_name,
        "protocol": session.protocol,
        "score": score,
        "counts": base.get("counts"),
        "ax_tree_summary": ax_summary,
        "keyboard_audit": keyboard_report,
        "reflow_audit": reflow_report,
        "findings": findings,
        "interactive_elements": base.get("interactive_elements", []),
    }
