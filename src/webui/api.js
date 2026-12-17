// The monitor's JSON API: every endpoint the page uses is here. Paths are relative so the page works on whatever port the
// monitor got. Reads return the parsed JSON (and throw on a failure); writes return {ok, error, data}.

async function get(url) {
  const r = await fetch(url);
  if (!r.ok) throw new Error(`${url}: ${r.status}`);
  return r.json();
}

async function post(url, body) {
  const r = await fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
  const data = await r.json().catch(() => ({}));
  return {ok: r.ok, error: data.error || (r.ok ? '' : `${url}: ${r.status}`), data};
}

export const getAgents = () => get('api/agents');          // every agent process: registry entry + live status + input/output formats
export const getSkills = skillset => get(skillset ? `api/skills?skillset=${encodeURIComponent(skillset)}` : 'api/skills');   // every role with its definition, its values as under the skillset
export const getWorkers = () => get('api/workers');          // the worker implementations, each with the text that explains it
export const getInterfaces = () => get('api/interfaces');  // limits and metadata keys quoted on the Interfaces page
export const getSettings = () => get('api/settings');        // the current session's settings: {service_id, skillset: {name, policy, user_skills}}
export const getSetup = () => get('api/setup');            // {names: [{name, secret, set, value (not for a secret), used_by}], file}
export const saveSetup = body => post('api/setup', body);    // {values: {name: value}} in .env; null removes
export const inspectMcp = body => post('api/mcp/inspect', body);   // {url, key: '@name', header} -> what the MCP server offers; calls no tool
export const getMcpServers = () => get('api/mcp/servers');    // [{name, mode, url, auth_key, read, write, tools, error}]
export const getMcpServer = name => get(`api/mcp/servers/${encodeURIComponent(name)}`);
export const saveMcpServer = (server, replace) => post('api/mcp/servers', {server, replace});
export const deleteMcpServer = name => post(`api/mcp/servers/${encodeURIComponent(name)}/delete`, {});
export const getSkillsets = () => get('api/skillsets');      // [{name, description, builtin, summary, error}]
export const getSkillsetOptions = () => get('api/skillset-options');   // what the skillset form offers: roles, tools, credentials, limits
export const getSkillset = name => get(`api/skillsets/${encodeURIComponent(name)}`);
export const getSkillErrors = () => get('api/skills/errors');          // {file: reason} for the user skills that were skipped
export const getSkillOptions = () => get('api/skill-options');         // what the skill form offers: kinds, runnables, tools
export const getSkillTemplate = name => get(`api/skills/${encodeURIComponent(name)}/template`);   // {fields, instructions} of any role, to copy
export const getSkillSource = name => get(`api/skills/${encodeURIComponent(name)}/source`);   // {fields, instructions} of a user skill
export const getTasks = () => get('api/tasks');            // the runs: {id, state, question, ...}
export const getSessions = () => get('api/sessions');      // the saved sessions, newest first: {name, current, tasks, first, last, at, skillset, ...}
export const sessionFileUrl = (name, kind) => name ? `api/sessions/${encodeURIComponent(name)}/${kind}` : `api/session.${kind}`;   // kind: md | json; null = the current session
export const attachmentUrl = file => `api/session/attachments/${encodeURIComponent(file)}`;   // a file of a result of the current session
export const openSession = name => post('api/session/open', {name});   // make a saved session the current one (409 while a task runs)
export const getSession = () => get('api/session');      // {name, file, steps: [input, log, result, context, debug (counted) ...]}
export const getDebug = (id, from = 0) => get(`api/session/debug/${encodeURIComponent(id)}?from=${from}`);   // {id, role, records, total, state, full}

export const sendTask = (port, text, options = {}) => post('api/tasks', {port, text, ...options});   // options: {context: bool, history: number, debug: bool, guardrails: {}}
export const answerTask = (id, text, asked) => post(`api/tasks/${encodeURIComponent(id)}/answer`, {text, asked});
export const renameSession = name => post('api/session/name', {name});
export const newSession = (name, skillset) => post('api/session/new', {...(name ? {name} : {}), ...(skillset ? {skillset} : {})});
export const setSessionSkillset = name => post('api/session/skillset', {name});   // only while the session has no task
export const saveSkillset = sk => post('api/skillsets', sk);
export const previewSkillset = sk => post('api/skillset-preview', sk);         // {json, md, problems, warnings, status} of what a save would write; saves nothing
export const importSkillset = text => post('api/skillset-import', {text});     // a JSON or Markdown document -> {skillset, format, reaches, problems}; saves nothing
export const draftSkillset = description => post('api/skillset-draft', {description});   // {skillset, explanation, notes, problems, warnings, source}: a model's proposal; saves nothing
export const skillsetFileUrl = (name, kind, download = true) => `api/skillsets/${encodeURIComponent(name)}/${kind}${download ? '?download=1' : ''}`;   // kind: json | md
export const skillsetsExportUrl = 'api/skillset-export?download=1';             // every skillset in one JSON document
export const deleteSkillset = name => post(`api/skillsets/${encodeURIComponent(name)}/delete`, {});
export const saveSkill = (fields, instructions) => post('api/skills', {fields, instructions});
export const deleteSkill = name => post(`api/skills/${encodeURIComponent(name)}/delete`, {});
