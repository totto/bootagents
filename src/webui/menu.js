// The top menu shared by every page: each page has an empty <nav id="menu"></nav> and its entry script calls mountMenu().
// A new page is a new HTML file in webui/, a route in monitor.PAGES and a line in PAGES below.
import {$, h} from './dom.js';
import {getSettings} from './api.js';

// The pages are grouped in four sections; the menu shows the sections, and under it the pages of the one you are in.
export const SECTIONS = [
  {label: 'Work', pages: [
    {href: './', label: 'Tasks'},                        // send a task, and the session it is in
    {href: 'sessions', label: 'Sessions'},               // start a session or open a saved one to go on in
    {href: 'run', label: 'Run'},                         // one run, live, with its result
    {href: 'debug', label: 'Debug'},                     // what every agent of a task was given, did and answered
  ]},
  {label: 'Skillsets', pages: [
    {href: 'skillsets', label: 'Suggest and edit'},      // the editor, and the draft from a description
    {href: 'saved-skillsets', label: 'Saved'},           // the skillsets there are
    {href: 'setup', label: 'Setup'},                     // the credentials and parameters the roles declare
  ]},
  {label: 'Roles', pages: [
    {href: 'roles', label: 'Catalog'},                   // every agent role and its skill definition
    {href: 'skills', label: 'My skills'},                // the roles you write yourself: the editor
  ]},
  {label: 'System', pages: [
    {href: 'agents', label: 'Agents'},                   // the agent processes
    {href: 'workers', label: 'Workers'},                 // the bare worker implementations, one class per kind of agent
    {href: 'interfaces', label: 'Interfaces'},           // how agents talk to each other
    {href: 'mcp', label: 'MCP'},                         // read what an MCP server offers
  ]},
];
export const PAGES = SECTIONS.flatMap(s => s.pages);

const here = href => { const link = h('a', {href}); return link.pathname === location.pathname; };

export function mountMenu() {
  const nav = $('menu');
  nav.setAttribute('aria-label', 'Pages');
  const service = h('span', {class: 'service', title: 'the service id this stack runs for (BOOTAGENTS_SERVICE_ID); it is stamped on every message'});
  const current = SECTIONS.find(s => s.pages.some(p => here(p.href))) || SECTIONS[0];
  nav.replaceChildren(
    h('strong', {class: 'brand'}, 'Agent monitor'),
    ...SECTIONS.map(s => {
      const link = h('a', {href: s.pages[0].href}, s.label);
      if (s === current) { link.classList.add('current'); link.setAttribute('aria-current', 'true'); }
      return link;
    }),
    service);
  if (current.pages.length > 1) {                          // the tabs of the section, in their own row under the menu
    const sub = h('nav', {id: 'submenu', 'aria-label': current.label},
      ...current.pages.map(p => {
        const link = h('a', {href: p.href}, p.label);
        if (here(p.href)) { link.classList.add('current'); link.setAttribute('aria-current', 'page'); }
        return link;
      }));
    nav.after(sub);
  }
  showService(service);
}

// The service id sits at the right end of the menu, on every page. It is a setting of the monitor's process, so it is read once.
async function showService(el) {
  try {
    const id = (await getSettings()).service_id;
    el.textContent = id ? `service id: ${id}` : 'no service id';
    el.classList.toggle('none', !id);
  } catch (err) {
    console.error(err);
  }
}
