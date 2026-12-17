// The session side of the page: one card per task (input, context summaries, log, question, result), the session's name
// and the "new session" button. A card is only rebuilt when something in it changed, so a half-typed answer stays put.
import {$, h} from './dom.js';
import {logLine} from './roleview.js';
import {showSession} from './sessionview.js';
import {getSession, getTasks, answerTask, renameSession, newSession, getSkillsets, setSessionSkillset, attachmentUrl} from './api.js';

const cards = {};            // task id -> its card element
const opened = {};           // task id -> whether the user left its log open

const stateOf = (g, run) => g.result ? (g.result.ok ? 'completed' : 'failed') : (run ? run.state : 'running');

function contextBlock(contexts) {
  if (!contexts.length) return null;
  const last = contexts[contexts.length - 1];
  return h('div', {class: 'dctx'},
    h('b', {}, `Context, after ${last.after}`), h('pre', {}, last.text),
    contexts.length > 1 && h('details', {},
      h('summary', {}, `earlier context (${contexts.length - 1})`),
      contexts.slice(0, -1).flatMap(c => [h('b', {}, `after ${c.after}`), h('pre', {}, c.text)])));
}

// The log as nodes: the role in `[role]` at the start of a line is a link that shows that role's rules (roleview.js).
function logNodes(lines) {
  return lines.flatMap((l, i) => [...logLine((l.kind === 'question' ? 'ask: ' : l.kind === 'answer' ? 'you: ' : '') + l.text), i < lines.length - 1 ? '\n' : '']);
}

// What the task cost in tokens, sub-agents included: the totals, the model calls, and who spent what. Nothing for a task that
// called no model (a plain agent). An offline run says "estimated": the stand-in counts about four characters a token.
function tokenLine(t) {
  if (!t || !(t.calls || t.total)) return null;
  const n = v => (v || 0).toLocaleString();
  const roles = Object.entries(t.by_role || {}).map(([role, v]) => `${role} ${n(v.total)}`).join(' · ');
  return h('small', {class: 'dtok'},
    `${n(t.total)} tokens (in ${n(t.input)}, out ${n(t.output)}) · ${t.calls} model call${t.calls === 1 ? '' : 's'}`
    + (t.estimated ? ' · estimated' : '') + (roles ? ' · ' + roles : ''));
}

// The files that came with a result, each a download link. One that could not be saved says why instead.
function attachmentList(files) {
  if (!files || !files.length) return null;
  return h('ul', {class: 'dfiles'}, files.map(a => h('li', {},
    a.file ? h('a', {href: attachmentUrl(a.file), download: a.name}, a.name) : a.name,
    h('small', {}, ` ${a.media_type}, ${(a.size || 0).toLocaleString()} bytes` + (a.error ? ` · ${a.error}` : '')))));
}

export function cardChildren(g, run) {
  const input = g.input, lines = g.log ? g.log.lines : [], state = stateOf(g, run), result = g.result;
  const open = input.task_id in opened ? opened[input.task_id] : !result;
  return [
    h('h3', {},
      h('span', {class: 'd ' + (state === 'completed' ? 'up' : state === 'failed' ? 'down' : 'busy')}),
      input.role,
      h('small', {}, state + (result && result.secs != null ? ` · ${result.secs}s` : '') + ` · task ${input.task_id}`)),
    h('div', {class: 'din'}, h('b', {}, 'Input'), h('pre', {}, input.text),
      input.guardrails && h('small', {}, 'guardrails: ' + JSON.stringify(input.guardrails))),
    g.debug && h('div', {}, h('a', {href: `debug?id=${encodeURIComponent(input.task_id)}`}, 'debug'),
      h('small', {}, ' what every agent was given, did and answered')),
    contextBlock(g.contexts || []),
    h('details', {dataset: {id: input.task_id}, open},
      h('summary', {}, `Log (${lines.length} lines)`), h('pre', {class: 'l'}, ...logNodes(lines))),
    state === 'asking' && run && h('div', {class: 'ask'},
      h('div', {class: 'q'}, run.question),
      h('input', {class: 'ans', placeholder: 'your answer', dataset: {asked: run.asked}}), ' ',
      h('button', {class: 'sendans', dataset: {id: input.task_id, asked: run.asked}}, 'Answer')),
    result && h('div', {class: result.ok ? 'dout' : 'dout dfail'},
      h('b', {}, result.ok ? (result.media_type === 'application/json' ? 'Result (JSON)' : 'Result') : 'Failed'),
      h('pre', {}, result.text), attachmentList(result.attachments), tokenLine(result.tokens)),
  ];
}

// Group the session's steps by task: {input, log, result, contexts: [...]}, in the order the tasks were sent.
export function groupSteps(steps) {
  const groups = {}, order = [];
  for (const s of steps) {
    const g = groups[s.task_id] || (order.push(s.task_id), groups[s.task_id] = {});
    if (s.type === 'context') (g.contexts = g.contexts || []).push(s); else g[s.type] = s;
  }
  return {groups, order};
}

// The skillset select: the skillsets there are, with the session's chosen. It can be changed until the session has its first
// task (then the rules stay as the record of what ran under them; "new session" starts one under whichever is chosen).
let skillsetNames = '';
let saidAt = 0;              // when the message line (#dmsg) was last set: an old message goes away on its own
function say(text) { $('dmsg').textContent = text; saidAt = Date.now(); }
let chosen = null;           // a skillset picked in the select that is not the session's (a session with tasks keeps its own): "new session" uses it
let linked = new URLSearchParams(location.search).get('skillset');   // a link from the Skillsets pages: use this skillset
async function showSkillset(doc) {
  const sel = $('dskill'), mine = doc.settings && doc.settings.skillset ? doc.settings.skillset.name : 'default';
  const started = doc.steps.length > 0;
  if (linked) {
    const want = linked;
    linked = null;
    history.replaceState(null, '', location.pathname);
    if ((await getSkillsets()).some(s => !s.error && s.name === want) && want !== mine) {
      if (started) chosen = want;                                   // a session with tasks keeps its rules: "new session" will use it
      else { const r = await setSessionSkillset(want); if (r.ok) doc = await getSession(); else say(r.error); }
    }
  }
  const mineNow = doc.settings && doc.settings.skillset ? doc.settings.skillset.name : 'default';
  return showSkillsetNow(doc, sel, mineNow, started);
}
async function showSkillsetNow(doc, sel, mine, started) {
  if (chosen === mine || !started) chosen = null;
  if (document.activeElement !== sel) {
    const list = (await getSkillsets()).filter(s => !s.error).map(s => s.name);
    if (!list.includes(mine)) list.push(mine);               // a skillset deleted since: still shown, as what the session ran under
    if (list.join('\n') !== skillsetNames) { skillsetNames = list.join('\n'); sel.replaceChildren(...list.map(n => h('option', {value: n}, n))); }
    sel.value = chosen && list.includes(chosen) ? chosen : mine;
  }
  $('skhint').textContent = chosen ? `${mine} stays the skillset of this session (it has tasks). "new session" will use ${chosen}.`
    : started ? 'The skillset is stored on the session, so every task in it runs under the same rules. To use another, pick it and press "new session".'
    : 'The skillset is stored on the session. This session has no task yet, so you can still change it.';
  return {mine, started};
}

// Show one task in its card: rebuilt only when something in it changed, so a half-typed answer stays put.
export function fillCard(card, g, run) {
  const lastLine = g.log && g.log.lines.length ? g.log.lines[g.log.lines.length - 1].at : 0;
  const sig = JSON.stringify([g.log ? g.log.lines.length : 0, lastLine, !!g.result, run && run.state, run && run.question, run && run.asked,
                              (g.contexts || []).length]);
  if (card.dataset.sig === sig) return;
  const old = card.querySelector('.ans'), typed = old ? old.value : '', focused = old && document.activeElement === old;
  const typedFor = old && old.dataset.asked;
  card.replaceChildren(...cardChildren(g, run).filter(Boolean));
  card.dataset.sig = sig;
  const input = card.querySelector('.ans');
  if (input && input.dataset.asked === typedFor) { input.value = typed; if (focused) input.focus(); }    // never into another question
}

export async function refreshSession(force) {
  const [doc, runs] = await Promise.all([getSession(), getTasks()]);
  const byId = Object.fromEntries(runs.map(r => [r.id, r]));
  const name = $('dname');
  if (force || document.activeElement !== name) name.value = doc.name;      // do not overwrite a name being typed
  const service = doc.settings && doc.settings.service_id ? ' · service ' + doc.settings.service_id : '';
  $('dfile').textContent = (doc.file ? 'saved as ' + doc.file : 'saved when the first task is sent') + service;
  await showSkillset(doc);
  if (doc.error) say(doc.error);
  else if ($('dmsg').textContent && Date.now() - saidAt > 8000) $('dmsg').textContent = '';

  const {groups, order} = groupSteps(doc.steps);
  $('dempty').hidden = order.length > 0;
  for (const id in cards) if (!groups[id]) { cards[id].remove(); delete cards[id]; }     // after "new session"
  for (const id of order) {
    const g = groups[id], run = byId[id];
    let card = cards[id];
    if (!card) { card = cards[id] = h('div', {class: 'c'}); $('doc').prepend(card); }    // newest on top
    fillCard(card, g, run);
  }
}

async function answer(button, refresh) {
  const input = button.parentElement.querySelector('.ans');
  await answerTask(button.dataset.id, input.value, Number(button.dataset.asked));
  input.value = '';
  refresh();
}

// Make the cards inside `root` work: remember which logs were opened or closed, and send an answer to an agent's question.
export function wireCards(root, refresh) {
  root.addEventListener('toggle', ev => {                 // remember which logs the user opened or closed (toggle does not bubble)
    if (ev.target.dataset && ev.target.dataset.id) opened[ev.target.dataset.id] = ev.target.open;
  }, true);
  root.onclick = ev => { if (ev.target.classList.contains('sendans')) answer(ev.target, refresh); };
  root.onkeydown = ev => {
    if (ev.key === 'Enter' && ev.target.classList.contains('ans')) answer(ev.target.parentElement.querySelector('.sendans'), refresh);
  };
}

export function initSession() {
  const doc = $('doc');
  $('dname').onchange = async () => {
    const r = await renameSession($('dname').value);
    say(r.ok ? '' : r.error);
    refreshSession(true);
  };
  $('dskill').onchange = async () => {
    chosen = $('dskill').value;                                   // an empty session takes it now; one with tasks, when Send starts a new session
    const doc = await getSession();
    if (!doc.steps.length) { const r = await setSessionSkillset(chosen); say(r.ok ? '' : r.error); }
    refreshSession(true);
  };
  $('dnew').onclick = async () => {
    const r = await newSession(null, $('dskill').value);
    chosen = null;
    say(r.ok ? '' : r.error);
    refreshSession(true);
  };
  $('dview').onclick = () => showSession(null, $('dname').value);
  wireCards(doc, refreshSession);
}
