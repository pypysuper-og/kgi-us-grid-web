'use strict';

const select = (selector, parent = document) => parent.querySelector(selector);
const all = (selector, parent = document) => [...parent.querySelectorAll(selector)];

function initNavigation() {
  const bar = select('.mast');
  const menu = select('.menu');
  const links = all('#nav a[href^="#"]');
  const compact = matchMedia('(max-width: 990px)');

  function show(open) {
    bar.classList.toggle('open', open);
    menu.setAttribute('aria-expanded', String(open));
    menu.setAttribute('aria-label', open ? '收合導覽選單' : '展開導覽選單');
  }

  bar.classList.add('compact');
  menu.hidden = false;
  menu.addEventListener('click', () => {
    const open = !bar.classList.contains('open');
    show(open);
    if (open) links[0].focus({preventScroll: true});
  });
  bar.addEventListener('click', event => {
    if (event.target.closest('a')) show(false);
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && bar.classList.contains('open')) {
      show(false);
      menu.focus();
    }
  });
  for (const type of ['pointerdown', 'focusin']) {
    document.addEventListener(type, event => {
      if (!bar.contains(event.target) && bar.classList.contains('open')) show(false);
    });
  }
  compact.addEventListener('change', () => show(false));

  const sections = links.map(a => select(a.hash));
  function lightCurrentLink() {
    const line = bar.offsetHeight + Math.min(innerHeight * .35, 260);
    sections.forEach((section, index) => {
      const rect = section.getBoundingClientRect();
      if (rect.top <= line && rect.bottom > line) links[index].setAttribute('aria-current', 'location');
      else links[index].removeAttribute('aria-current');
    });
  }
  window.addEventListener('scroll', lightCurrentLink, {passive: true});
  window.addEventListener('resize', lightCurrentLink);
  lightCurrentLink();

  // Deep links take readers straight to the expanded answer.
  function revealAnswer() {
    const item = document.getElementById(location.hash.slice(1));
    if (!item?.matches('#faq details')) return;
    item.open = true;
    item.scrollIntoView({behavior: 'instant', block: 'start'});
  }
  window.addEventListener('hashchange', revealAnswer);
  revealAnswer();
}

function initCampaign() {
  const stage = select('.campaign');
  const controls = select('.slider', stage);
  const stories = all('[data-story]', stage);
  const images = all('.gallery img', stage);
  const buttons = all('.segments button', stage);
  let current = 0;

  function show(index) {
    const next = (index + stories.length) % stories.length;
    if (next === current) return;
    current = next;
    stories.forEach((story, i) => {
      story.hidden = i !== current;
      story.classList.toggle('reveal', i === current);
      images[i].classList.toggle('active', i === current);
      buttons[i].setAttribute('aria-pressed', String(i === current));
    });
    select('#slide-index').textContent = String(current + 1).padStart(2, '0');
  }

  controls.hidden = false;
  buttons.forEach((b, i) => b.addEventListener('click', () => show(i)));
  select('.prev', stage).addEventListener('click', () => show(current - 1));
  select('.next', stage).addEventListener('click', () => show(current + 1));
  controls.addEventListener('keydown', event => {
    if (!['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
    event.preventDefault();
    show(current + (event.key === 'ArrowRight' ? 1 : -1));
    if (buttons.includes(event.target)) buttons[current].focus({preventScroll: true});
  });

  let touch;
  stage.addEventListener('touchstart', event => {
    touch = event.touches.length === 1 && !event.target.closest('a,button') ? event.touches[0] : null;
  }, {passive: true});
  stage.addEventListener('touchend', event => {
    if (!touch) return;
    const x = event.changedTouches[0].clientX - touch.clientX;
    const y = event.changedTouches[0].clientY - touch.clientY;
    if (Math.abs(x) > 52 && Math.abs(x) > 2 * Math.abs(y)) show(current + (x < 0 ? 1 : -1));
    touch = null;
  }, {passive: true});
}

// A short replay of the first cycle in the workbench presentation.
// A submitted order leaves holdings unchanged until the simulated fill report.
function initReplay() {
  const steps = [
    {sample: 0, quantity: 0, anchor: 100, text: select('#event').textContent},
    {sample: 3, quantity: 0, anchor: 100, text: '股價跌到 98 美元，觸發 10 股買單。還在等成交回報，持股仍是 0 股。'},
    {sample: 4, quantity: 10, anchor: 98, text: '10 股以 98 美元買進，最新行情已到 97.90 美元。下一格買點是 96 美元，賣點是 100 美元。'},
    {sample: 7, quantity: 10, anchor: 98, text: '股價回到 100 美元，觸發 10 股賣單。送單後還沒收到成交回報，持股仍是 10 股。'},
    {sample: 8, quantity: 0, anchor: 100, text: '10 股以 100 美元賣出，最新行情已到 100.10 美元。持股歸零，下一個買點回到 98 美元。'}
  ];
  const progress = select('#progress');
  const tick = select('#tick');
  const stepsNav = select('.stepbar');
  const jumps = all('button', stepsNav);
  const play = select('#toggle-play');
  const back = select('#back');
  const forward = select('#forward');
  const meter = select('.replay-meter');
  const track = select('.replay-track', meter);
  const status = select('#replay-status');
  const time = select('#replay-time');
  const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
  const cues = steps.map((_, i) => i === 0 ? 0 : 2300 + (i - 1) * 4400);
  const duration = cues[cues.length - 1];
  let index = 0;
  let elapsed = 0;
  let startedAt = null;
  let frame;

  function paintMeter() {
    const reduced = reducedMotion.matches;
    const position = reduced && elapsed < duration ? Math.floor(elapsed / 500) * 500 : elapsed;
    track.style.setProperty('--played', position / duration * 100 + '%');
    const percent = String(Math.floor(elapsed / duration * 100));
    if (track.getAttribute('aria-valuenow') !== percent) track.setAttribute('aria-valuenow', percent);
    let label;
    if (elapsed === duration) label = '共 ' + steps.length + ' 步';
    else if (!elapsed && startedAt === null) label = '全程 ' + duration / 1000 + ' 秒';
    else {
      const left = cues[index + 1] - elapsed;
      const seconds = reduced ? Math.ceil(left / 1000) : (Math.ceil(left / 100) / 10).toFixed(1);
      label = '下一步倒數 ' + seconds + ' 秒';
    }
    if (time.textContent !== label) time.textContent = label;
  }

  function render() {
    const {sample, quantity, anchor, text} = steps[index];
    const {x, y} = progress.points.getItem(sample);
    // 600 × 200 viewBox; the reference quote of USD 100 is at y=60.
    const left = x / 6;
    const last = index === steps.length - 1;
    const playing = startedAt !== null;
    select('#price').textContent = (100 + (60 - y) / 40).toFixed(2);
    select('#quantity').textContent = quantity;
    select('#anchor').textContent = anchor;
    if (select('#event').textContent !== text) select('#event').textContent = text;
    progress.style.clipPath = 'inset(-6px ' + (last ? '-6px' : (100 - left) + '%') + ' -6px -5px)';
    tick.style.left = left + '%';
    tick.style.top = y / 2 + '%';
    select('.point.buy').classList.toggle('reached', index >= 1);
    select('.point.sell').classList.toggle('reached', index >= 3);
    jumps.forEach((btn, i) => btn.setAttribute('aria-pressed', String(i === index)));
    back.disabled = index === 0;
    forward.disabled = last;
    select('span', play).textContent = playing ? '暫停試跑' : last ? '再跑一次' : elapsed ? '繼續試跑' : '開始試跑';
    select('use', play).setAttribute('href', playing ? '#pause' : last ? '#icon-replay' : '#play');
    const state = playing ? '播放中' : last ? '已完成' : elapsed ? '已暫停' : '共 ' + steps.length + ' 步';
    if (status.textContent !== state) status.textContent = state;
    meter.classList.toggle('playing', playing);
    paintMeter();
  }

  // Both the countdown and the price changes use the same playback position.
  function advance() {
    elapsed = Math.min(duration, performance.now() - startedAt);
    if (elapsed < cues[index + 1]) return false;
    while (index < steps.length - 1 && elapsed >= cues[index + 1]) index++;
    if (elapsed === duration) startedAt = null;
    return true;
  }
  function update() {
    if (advance()) render();
    else paintMeter();
    if (startedAt !== null) frame = requestAnimationFrame(update);
  }
  function pause() {
    if (startedAt === null) return;
    cancelAnimationFrame(frame);
    advance();
    startedAt = null;
    render();
  }
  function jump(i) {
    cancelAnimationFrame(frame);
    startedAt = null;
    index = i;
    elapsed = cues[i];
    render();
  }
  function start(restart = false) {
    cancelAnimationFrame(frame);
    if (restart || elapsed === duration) {
      index = 0;
      elapsed = 0;
    }
    startedAt = performance.now() - elapsed;
    render();
    frame = requestAnimationFrame(update);
  }
  stepsNav.hidden = select('.demo-controls').hidden = meter.hidden = false;
  render();
  jumps.forEach((b, i) => b.addEventListener('click', () => jump(i)));
  stepsNav.addEventListener('keydown', event => {
    if (!['ArrowRight', 'ArrowLeft', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    const next = {ArrowRight: index + 1, ArrowLeft: index - 1, Home: 0, End: steps.length - 1};
    jump(Math.max(0, Math.min(next[event.key], steps.length - 1)));
    jumps[index].focus({preventScroll: true});
  });
  back.addEventListener('click', () => jump(index - 1));
  forward.addEventListener('click', () => jump(index + 1));
  play.addEventListener('click', () => {
    if (startedAt !== null) pause();
    else start();
  });
  select('#try-it').addEventListener('click', event => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    start(true);
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) pause();
  });
  if ('IntersectionObserver' in window) {
    let entered = false;
    new IntersectionObserver(entries => {
      const visible = entries[entries.length - 1].intersectionRatio >= 0.15;
      if (entered && !visible) pause();
      entered = visible;
    }, {threshold: 0.15}).observe(select('.plot'));
  }
}

function initTour() {
  const tour = select('#tour');
  const features = all('.feature', tour);
  const preview = select('#screen-image');
  const guide = select('#tour-guide', tour);
  const links = all('#screen-link, .enlarge', tour);
  const dialog = select('#viewer');
  const photo = select('img', dialog);
  const zoom = select('.zoom', dialog);
  const frame = select('.photo-scroll', dialog);
  let caption;

  function show(index) {
    features.forEach((feature, i) => {
      feature.classList.toggle('selected', i === index);
      select('button', feature).setAttribute('aria-pressed', String(i === index));
    });
    const data = select('button', features[index]).dataset;
    caption = data.caption;
    preview.alt = '美股網格工作台模擬畫面，' + caption;
    preview.src = 'assets/' + data.src + '.webp';
    guide.href = 'guide.html#' + data.guide;
    guide.setAttribute('aria-label', '看操作圖解，' + select('button', features[index]).textContent.trim());
    links.forEach(link => {
      link.href = preview.src;
      link.setAttribute('aria-label', '放大畫面，' + caption);
    });
  }
  features.forEach((feature, i) => select('button', feature).addEventListener('click', () => show(i)));
  show(0);
  tour.classList.add('enhanced');

  if (!dialog.showModal) return;
  function zoomTo(original) {
    frame.classList.toggle('zoomed', original);
    zoom.setAttribute('aria-pressed', String(original));
    select('span', zoom).textContent = original ? '符合視窗' : '原始尺寸';
    frame.scrollTo(0, 0);
  }
  links.forEach(link => link.addEventListener('click', event => {
    if (event.metaKey || event.altKey || event.shiftKey || event.ctrlKey) return;
    event.preventDefault();
    photo.src = preview.src;
    photo.alt = preview.alt;
    select('#viewer-title').textContent = caption + '（模擬資料）';
    zoomTo(false);
    dialog.showModal();
  }));
  zoom.addEventListener('click', () => zoomTo(!frame.classList.contains('zoomed')));
  setupDismiss(dialog);
}

function initFilm() {
  const link = select('.film-link');
  const dialog = select('#film');
  const video = select('video', dialog);
  if (!dialog.showModal || !video.canPlayType('video/mp4')) return;
  link.setAttribute('aria-haspopup', 'dialog');
  link.addEventListener('click', event => {
    if (event.ctrlKey || event.altKey || event.shiftKey || event.metaKey) return;
    event.preventDefault();
    if (!video.hasAttribute('src')) video.src = link.href;
    video.currentTime = 0;
    dialog.showModal();
    video.play().catch(() => {
      // Native controls and the MP4 link stay available if autoplay is blocked.
      if (dialog.open) video.focus();
    });
  });
  dialog.addEventListener('close', () => {
    video.pause();
    select('details', dialog).open = false;
  });
  setupDismiss(dialog);
}

function setupDismiss(dialog) {
  select('.close', dialog).addEventListener('click', () => dialog.close());
  dialog.addEventListener('click', event => {
    if (event.target !== dialog) return;
    const rect = dialog.getBoundingClientRect();
    if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) dialog.close();
  });
}

initNavigation();
initCampaign();
initReplay();
initTour();
initFilm();
