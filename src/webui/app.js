// Entry point of every page: mount the menu, then wire and poll what this page has (the Tasks page has the form and the
// session, the Agents page the process list, the Skills page the role definitions; all have the mode banner). The monitor is polled once a second.
import {$} from './dom.js';
import {getAgents, sendTask} from './api.js';
import {mountMenu} from './menu.js';
import {wireRoleLinks} from './roleview.js';
import {initAgents, updateAgents} from './agents.js';
import {initSendOptions, sendOptions} from './sendoptions.js';
import {initSession, refreshSession} from './session.js';
import {loadSkills} from './skills.js';
import {loadRoles} from './roles.js';
import {loadWorkers} from './workers.js';
import {loadSkillsets} from './skillsets.js';
import {loadSaved} from './saved.js';
import {loadSessions} from './sessions.js';
import {refreshRun} from './run.js';
import {refreshDebug} from './debug.js';
import {loadInterfaces} from './interfaces.js';
import {loadSetup} from './setup.js';
import {initMcp} from './mcp.js';

// Run fn now and then every `ms`, never two at once (a slow answer must not pile requests up); a failure is logged, not fatal.
function every(fn, ms) {
  let running = false;
  const tick = async () => {
    if (running) return;
    running = true;
    try { await fn(); } catch (err) { console.error(err); } finally { running = false; }
  };
  tick();
  setInterval(tick, ms);
}

mountMenu();
wireRoleLinks(document);                       // a role name in a log or the agent list opens its rules
initAgents();
every(async () => updateAgents(await getAgents()), 1000);

if ($('sendform')) {
  initSendOptions();
  $('sendform').onsubmit = async ev => {
    ev.preventDefault();
    const text = $('txt').value.trim(), who = $('who').value, msg = $('msg');
    msg.textContent = '';
    if (!text || !who) { msg.textContent = 'pick a running agent and write a task'; return; }
    const r = await sendTask(+who, text, sendOptions());
    if (r.ok) { $('txt').value = ''; refreshSession(); } else msg.textContent = r.error;
  };
}

if ($('skmine')) loadSkills();
if ($('setuplist')) loadSetup();                   // a form: read once and after a save, never polled over what is typed
if ($('mcpform')) initMcp();                       // asks a server only when the button is pressed
if ($('skills')) loadRoles();
if ($('workers')) loadWorkers();                  // the classes come from the code, so they are read once, not polled
if ($('skillsets')) every(loadSkillsets, 5000);       // the files can change on disk, so this page is read again now and then
if ($('sessionlist')) every(loadSessions, 3000);
if ($('savedskillsets')) every(loadSaved, 5000);
if ($('runview')) every(refreshRun, 1000);             // a run is live
if ($('debugview')) every(refreshDebug, 1000);         // records arrive as the agents work
if ($('interfaces')) loadInterfaces();             // the definitions are files, so they are read once, not polled

if ($('doc')) {
  initSession();
  every(refreshSession, 1000);
}
