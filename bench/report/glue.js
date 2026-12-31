// Blood draws. This only hands it the data and what was clicked, and puts its HTML into the page.
const by = id => document.getElementById(id);
const pictures = JSON.parse(by('pictures').textContent);
const code = Uint8Array.from(atob(by('wasm').textContent), c => c.charCodeAt(0));
const { instance: { exports: blood } } = await WebAssembly.instantiate(code);
const put = text => {
  const bytes = new TextEncoder().encode(text), at = blood.blood_alloc(bytes.length, 16);
  new Uint8Array(blood.memory.buffer, at, bytes.length).set(bytes);
  return [at, bytes.length];
};
const data = put(by('data').textContent), ROOM = 1 << 18, room = blood.blood_alloc(ROOM, 16);
const state = { groups: { pick: 0, at: -1 }, timeline: { pick: 0, at: -1 }, shots: { pick: 0, at: 0 } };

const showPictures = () => document.querySelectorAll('[data-shot]').forEach(img => { img.src = pictures[img.dataset.shot]; });
showPictures();

function draw(view) {
  const ask = put(JSON.stringify({ view, ...state[view] }));
  const length = Number(blood.bench_draw(...data, ...ask, room, ROOM));
  blood.blood_free(...ask);
  if (!length) return;
  const box = by(view), focus = box.contains(document.activeElement) && document.activeElement.id;
  box.innerHTML = new TextDecoder().decode(new Uint8Array(blood.memory.buffer, room, length));
  showPictures();
  if (focus) by(focus)?.focus({ preventScroll: true });
}
const show = (view, change) => { Object.assign(state[view], change); draw(view); };

document.addEventListener('click', e => {
  const b = e.target.closest('button[data-view]');
  if (!b) return;
  const { view, pick, at } = b.dataset;
  show(view, { pick: +pick, at: at === undefined ? (view === 'shots' ? 0 : state[view].at) : +at });
});
document.addEventListener('pointermove', e => {
  const chart = e.target.closest?.('#chart');
  if (!chart) return;
  const box = chart.getBoundingClientRect(), count = +chart.dataset.count;
  const at = Math.min(count - 1, Math.max(0, Math.floor((e.clientX - box.left) / box.width * count)));
  if (at !== state.timeline.at) show('timeline', { at });
});
document.addEventListener('keydown', e => {
  const step = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
  if (!step) return;
  const tab = e.target.closest('[role=tab]');
  if (tab) {
    const all = [...tab.parentElement.children], next = all[(all.indexOf(tab) + step + all.length) % all.length];
    next.focus(); next.click();
  } else if (e.target.id === 'chart') {
    const now = +e.target.getAttribute('aria-valuenow'), last = +e.target.dataset.count - 1;
    show('timeline', { at: Math.min(last, Math.max(0, now + step)) });
  } else return;
  e.preventDefault();
});
