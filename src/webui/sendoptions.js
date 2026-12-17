// The options under the task box: send the task with the session's context (the running summary and earlier tasks), how many earlier
// tasks go along, debug, and the guardrails. They are kept in the browser, so they are as you left them next time. The server checks
// them again.
import {$} from './dom.js';

const KEY = 'bootagents.sendOptions';

function limits() {
  const n = $('history');
  return {min: +n.min, max: +n.max, fallback: +n.defaultValue};
}

// A whole number from 0 to the maximum; anything else (empty, text, 2.5) becomes the default, a number too big or small is cut.
function history() {
  const {min, max, fallback} = limits(), n = Number($('history').value);
  return $('history').value.trim() === '' || !Number.isInteger(n) ? fallback : Math.min(max, Math.max(min, n));
}

const FLAGS = ['read_only', 'no_network', 'no_questions'];
const NUMBERS = ['max_seconds', 'max_tokens', 'max_agents'];
const LISTS = ['deny_roles', 'deny_tools'];

// What is set of the guardrails; an empty or unusable field sets nothing.
function guardrails() {
  const out = {};
  for (const name of FLAGS) if ($('g_' + name).checked) out[name] = true;
  for (const name of NUMBERS) {
    const box = $('g_' + name), n = Number(box.value);
    if (box.value.trim() !== '' && Number.isInteger(n) && n >= Number(box.min)) out[name] = n;
  }
  for (const name of LISTS) {
    const items = $('g_' + name).value.split(',').map(s => s.trim()).filter(Boolean);
    if (items.length) out[name] = items;
  }
  return out;
}

// The folded guardrails say what is set, so that a limit kept from last time is not a surprise.
function summarize() {
  const set = Object.entries(guardrails()).map(([name, value]) => value === true ? name.replace('_', ' ')
    : `${name.replace('_', ' ')} ${Array.isArray(value) ? value.join(', ') : value}`);
  $('guardsum').textContent = set.length ? `Guardrails: ${set.join(' · ')}` : 'Guardrails';
}

export function sendOptions() {
  const set = guardrails();
  return {context: $('withctx').checked, history: history(), debug: $('debug').checked,
          ...(Object.keys(set).length ? {guardrails: set} : {})};
}

export function initSendOptions() {
  const box = $('withctx'), number = $('history');
  try {
    const saved = JSON.parse(localStorage.getItem(KEY) || '{}');
    if (typeof saved.context === 'boolean') box.checked = saved.context;
    if (Number.isInteger(saved.history)) number.value = saved.history;
    if (typeof saved.debug === 'boolean') $('debug').checked = saved.debug;
    const set = saved.guardrails || {};
    for (const name of FLAGS) $('g_' + name).checked = set[name] === true;
    for (const name of NUMBERS) if (Number.isInteger(set[name])) $('g_' + name).value = set[name];
    for (const name of LISTS) if (Array.isArray(set[name])) $('g_' + name).value = set[name].join(', ');
  } catch (err) { /* nothing usable saved: keep the defaults */ }
  const apply = () => {
    number.disabled = !box.checked;                      // without context there is no history to count
    number.value = history();                            // show what will really be sent
    try { localStorage.setItem(KEY, JSON.stringify(sendOptions())); } catch (err) { /* storage may be off: not fatal */ }
    summarize();
  };
  box.onchange = number.onchange = $('debug').onchange = apply;
  for (const name of [...FLAGS, ...NUMBERS, ...LISTS]) $('g_' + name).onchange = apply;
  apply();
}
