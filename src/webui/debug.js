// The Debug page: what every agent of one task was given, each step it took and what it answered, as they happen. `debug?id=<task id>`
// opens a task; without an id the newest task of the session that was sent with debug. Records are only ever added, so the page asks
// for the new ones and appends them: what you have opened stays open. Sub-agents are shown inside the agent that started them.
import {$, h} from './dom.js';
import {getDebug} from './api.js';

let shown = null;            // the task on the screen
let count = 0;               // records of it already there
let agents = {};             // task id (the agent's own) -> {box, steps, kids}

const TITLES = {task: 'got the task', model_input: 'to the model', model: 'from the model', tool: 'tool', round: 'round',
                verdict: 'verdict of the checker', question: 'asks', answer: 'got an answer', shrunk: 'old tool results shortened',
                result: 'result', failed: 'failed'};

// A short line about a record; everything it holds is in the fold under it.
function gist(r) {
  if (r.event === 'tool') return `${r.name}${r.error ? ' (error)' : ''}`;
  if (r.event === 'model') {
    const calls = (r.blocks || []).filter(b => b.type === 'tool_use').map(b => b.name);
    return (calls.length ? 'calls ' + calls.join(', ') : 'an answer') + (r.usage ? ` · ${(r.usage.total || 0).toLocaleString()} tokens` : '');
  }
  if (r.event === 'model_input') return `step ${r.step}: ${(r.messages || []).length} new message(s)${r.system ? ', the instructions' : ''}${r.tools ? ', the tools' : ''}`;
  if (r.event === 'question') return `the ${r.to}: ${r.text}`;
  if (r.event === 'round') return String(r.round);
  if (r.event === 'verdict') return r.done ? 'done' : `not done: ${r.feedback}`;
  return String(r.text || '').split('\n')[0].slice(0, 140);
}

// Everything in the record, each value under its name: texts as they are, the rest as indented JSON.
function detail(r) {
  const data = Object.entries(r).filter(([k]) => !['time', 'role', 'task', 'event'].includes(k));
  return data.flatMap(([name, value]) => [h('b', {}, name),
    h('pre', {}, typeof value === 'string' ? value : JSON.stringify(value, null, 2))]);
}

// The box of one agent, made when its first record comes. A sub-agent's first record names its caller's task.
function agentFor(r) {
  if (agents[r.task]) return agents[r.task];
  const steps = h('div', {class: 'dsteps'}), kids = h('div', {class: 'dkids'});
  const box = h('details', {class: 'c dagent', open: true}, h('summary', {}, h('b', {}, r.role), h('small', {}, ` task ${r.task}`)), steps, kids);
  const parent = r.event === 'task' && r.parent && agents[r.parent];
  (parent ? parent.kids : $('debugview')).append(box);
  return agents[r.task] = {box, steps, kids};
}

function add(r, start) {
  const at = start ? `+${(r.time - start).toFixed(1)}s` : '';
  agentFor(r).steps.append(h('details', {class: 'dstep' + (r.event === 'failed' || r.error ? ' e' : '')},
    h('summary', {}, h('small', {}, at + ' '), h('b', {}, TITLES[r.event] || r.event), ' ', h('small', {}, gist(r))),
    ...detail(r)));
}

let start = 0;

export async function refreshDebug() {
  const wanted = new URLSearchParams(location.search).get('id') || 'latest';
  let data;
  try { data = await getDebug(shown && wanted !== 'latest' ? shown : wanted, shown ? count : 0); }
  catch (err) { $('debugempty').hidden = !!shown; return; }          // none yet, or the session changed
  if (data.id !== shown) {                                           // another task: start over, from its first record
    if (shown) { shown = null; $('debugview').replaceChildren(); agents = {}; count = 0; start = 0; return; }
    shown = data.id;
  }
  if (data.total < count) { shown = null; $('debugview').replaceChildren(); agents = {}; count = 0; start = 0; return; }
  for (const r of data.records) { if (!start) start = r.time; add(r, start); }
  count += data.records.length;
  $('debugempty').hidden = count > 0;
  $('debughead').hidden = false;
  const head = [h('b', {}, data.state || 'finished'), h('span', {}, ` · ${data.role} · ${count} record${count === 1 ? '' : 's'}`),
                data.full && h('span', {class: 'e'}, ' · not all were stored: the session file is full'), h('pre', {class: 'l'}, data.text)];
  $('debughead').replaceChildren(...head.filter(Boolean));           // (replaceChildren would write "false" as text)
}
