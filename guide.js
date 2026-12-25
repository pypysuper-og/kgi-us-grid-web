'use strict';

const one = (selector, parent = document) => parent.querySelector(selector);
const all = (selector, parent = document) => Array.from(parent.querySelectorAll(selector));
const topics = all('.topic');
const chapters = all('#chapters a');
const lists = all('#topics [data-group]');
const links = all('#topics a');
const catalog = one('#catalog');
const query = one('#query');
const results = one('#results-list');
const viewer = one('#viewer');
const detail = one('.detail');

function mark(link, current) {
  if (current) link.setAttribute('aria-current', 'page');
  else link.removeAttribute('aria-current');
}

function showTopic(focus = false) {
  const active = topics.find(t => '#' + t.id === location.hash) || topics[0];
  const group = active.dataset.group;
  for (const node of topics) node.hidden = node !== active;
  for (const list of lists) list.hidden = list.dataset.group !== group;
  for (const chapter of chapters) mark(chapter, chapter.dataset.group === group);
  for (const link of links) mark(link, link.hash === '#' + active.id);
  document.title = one('h2', active).textContent + '｜美股網格工作台' + one('h1 small').textContent;
  if (focus && !document.activeElement.closest('#chapters')) {
    one('#topics [aria-current]').focus({ preventScroll: true });
  }
  window.scrollTo(0, 0);
}

function normalize(text) {
  return text.normalize('NFKC').toLowerCase().replace(/[\s／/、]/g, '');
}

function buildCatalog() {
  for (const list of lists) {
    const group = document.createElement('div');
    const label = document.createElement('h3');
    label.textContent = list.getAttribute('aria-label');
    group.append(label);
    for (const source of all('a', list)) {
      const link = source.cloneNode(true);
      const topic = document.getElementById(link.hash.slice(1));
      link.dataset.text = normalize([label.textContent, link.textContent,
        ...all('h3, p, strong, label', topic).map(node => node.textContent),
        ...all('img', topic).map(image => image.alt)].join(' '));
      group.append(link);
    }
    results.append(group);
  }
}

function filterCatalog() {
  const phrase = normalize(query.value);
  let count = 0;
  for (const group of results.children) {
    const before = count;
    for (const link of all('a', group)) {
      link.hidden = !link.dataset.text.includes(phrase);
      if (!link.hidden) count++;
      mark(link, link.hash === '#' + one('.topic:not([hidden])').id);
    }
    group.hidden = before === count;
  }
  one('#empty').hidden = count > 0;
}

function zoom(button) {
  const screen = one('.screen', button).cloneNode(true);
  const image = one('img', screen);
  image.loading = 'eager';
  const width = Number(image.getAttribute('width'));
  viewer.style.width = Math.min(1440, width, Math.max(620, width * 0.74)) + 'px';
  detail.style.setProperty('--image-width', width + 'px');
  one('#zoom-title').textContent = image.alt;
  detail.replaceChildren(screen);
  viewer.showModal();
  viewer.classList.toggle('wide', detail.scrollWidth > detail.clientWidth);
  const first = one('i', screen);
  detail.scrollTop = 0;
  detail.scrollLeft = first ? first.offsetLeft + (first.offsetWidth - detail.clientWidth) / 2 : 0;
}

// Fixed DEMO-01 example. Each level is evaluated only after a full fill and a new quote.
const example = one('#gap-example');
if (example) {
  const anchor = one('#trial-anchor');
  const policy = one('#trial-policy');
  function compareStartup() {
    const levels = [98, 96, 94].filter(price => price < Number(anchor.value));
    const orders = policy.value === 'recross' ? [] :
      policy.value === 'limit' ? levels.slice(0, 2) : levels;
    const total = orders.reduce((sum, price) => sum + price * 10, 0);
    one('#trial-prices').textContent = orders.length ?
      '委託限價  ' + orders.join(' → ') + ' 美元' : '等行情回到門檻內側，再重新觸價';
    one('#trial-shares').textContent = '最多先買 ' + orders.length * 10 + ' 股';
    one('#trial-total').textContent = '限價合計 ' + total.toLocaleString('zh-TW') + ' 美元';
  }
  example.addEventListener('change', compareStartup);
  compareStartup();
  example.hidden = false;
}

// The links and instructions also work as a linear document without JavaScript.
showTopic();
document.documentElement.classList.add('enhanced');
window.addEventListener('load', () => window.scrollTo(0, 0), { once: true });
window.addEventListener('hashchange', () => {
  for (const dialog of [viewer, catalog]) if (dialog.open) dialog.close();
  showTopic(true);
});
for (const nav of all('#topics, #chapters')) {
  nav.addEventListener('keydown', event => {
    if (!['ArrowLeft', 'ArrowRight'].includes(event.key) || event.altKey || event.metaKey) return;
    const items = all('a', nav).filter(a => !a.closest('[hidden]'));
    const index = items.indexOf(event.target);
    if (index === -1) return;
    event.preventDefault();
    const offset = event.key === 'ArrowLeft' ? -1 : 1;
    const next = items[(index + offset + items.length) % items.length];
    next.click();
    next.focus({ preventScroll: true });
  });
}

if (typeof viewer.showModal === 'function') {
  buildCatalog();
  one('#find').hidden = false;
  one('#find').addEventListener('click', () => {
    query.value = '';
    filterCatalog();
    catalog.showModal();
    catalog.scrollTop = 0;
  });
  query.addEventListener('input', filterCatalog);
  query.addEventListener('keydown', event => {
    if (event.key !== 'Enter' || event.isComposing) return;
    event.preventDefault();
    const matches = all('a:not([hidden])', results);
    const exact = matches.find(link => normalize(link.textContent) === normalize(query.value));
    (exact || matches[0])?.click();
  });
  results.addEventListener('click', event => {
    if (event.target.closest('a')) catalog.close();
  });
  for (const dialog of [viewer, catalog]) {
    one('.close', dialog).addEventListener('click', () => dialog.close());
    dialog.addEventListener('click', event => {
      if (event.target !== dialog) return;
      const b = dialog.getBoundingClientRect();
      if (event.clientX < b.left || event.clientX > b.right ||
          event.clientY < b.top || event.clientY > b.bottom) dialog.close();
    });
  }
  for (const button of all('.shot')) button.addEventListener('click', () => zoom(button));
  viewer.addEventListener('close', () => detail.replaceChildren());
}
