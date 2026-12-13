import { render } from 'preact';
import { useState, useEffect, useRef, useLayoutEffect } from 'preact/hooks';
import { html } from './html.js';
import { Icon } from './icons.js';

async function request(path, body, session) {
  const response = await fetch(path, body ? {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  } : { headers: session ? { 'X-Blast-Session': session } : {} });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || response.statusText);
  return result;
}

function readFile(file) {
  return new Promise((resolve, reject) => {
    if (file.size > 2 * 1024 * 1024) return reject(new Error('Choose a file up to 2 MiB.'));
    const reader = new FileReader();
    reader.onerror = () => reject(reader.error);
    reader.onload = () => resolve(reader.result.split(',')[1]);
    reader.readAsDataURL(file);
  });
}

export function MeetingCard({ model }) {
  const { room, href } = model;
  const closed = room.state === 'closed';
  const minutes = closed && room.minutes;
  const preview = minutes || room.decision || room.purpose;
  const label = minutes ? 'Minutes' : room.decision ? 'Decision' : '';
  return html`<a class="meeting-card" data-room=${room.id} href=${href}>
    <div class="meeting-meta">
      <span class=${'meeting-status ' + room.state}>Meeting · ${room.state}</span>
      <span>${room.id}</span>
      <time>${new Date(room.timestamp * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })}</time>
    </div>
    <strong>${room.title}</strong>
    ${preview && html`<p>${label && html`<b>${label}</b>`}${preview}</p>`}
    <div class="meeting-actions">
      <span>${room.participants ? room.participants + (room.participants === 1 ? ' participant' : ' participants') : ''}</span>
      <span>${closed ? 'View record' : 'Open room'} ↗</span>
    </div>
  </a>`;
}

export function mount(root, project) {
  if (!project) {
    root.textContent = 'Register a project to use Rooms.';
    return;
  }
  const key = 'blast-room-session:' + project;
  let session = Array.from(crypto.getRandomValues(new Uint32Array(4))).join('-');
  try {
    session = localStorage.getItem(key) || session;
    localStorage.setItem(key, session);
  } catch {
    // Storage-disabled browsers can still take part during this page visit.
  }
  render(html`<${Rooms} project=${project} session=${session} />`, root);
}

function Rooms({ project, session }) {
  const [rooms, setRooms] = useState(null);
  const [route, setRoute] = useState(location.hash.slice(1));
  const [error, setError] = useState('');
  const [revision, refresh] = useState(0);
  const id = route.split('.')[0];
  const board = '?' + new URLSearchParams({ project });
  const task = new URLSearchParams(location.search).get('task');
  useEffect(() => {
    const navigate = () => setRoute(location.hash.slice(1));
    window.addEventListener('hashchange', navigate);
    return () => window.removeEventListener('hashchange', navigate);
  }, []);
  useEffect(() => {
    let cancelled = false;
    let timer;
    async function update() {
      try {
        const data = await request('/api/rooms' + board);
        if (!cancelled) { setRooms(data.rooms); setError(''); }
      } catch (e) { if (!cancelled) setError(e.message); }
      if (!cancelled) timer = setTimeout(update, 8000);
    }
    update();
    return () => { cancelled = true; clearTimeout(timer); };
  }, [board, revision]);
  // Keep the open conversation stable when another session creates a room.
  const firstRoom = useRef(null);
  if (!firstRoom.current && rooms?.length) firstRoom.current = rooms[0].id;
  const active = id || firstRoom.current;
  const changed = () => refresh(v => v + 1);
  const props = { project, session, board, changed };
  return html`<div class="rooms-layout" data-open=${!!route}>
    <nav class="rooms-sidebar">
      <div class="bar"><a href=${board + (task ? '#' + task : '')}>← ${task || 'Board'}</a><span class="truncate">${project}</span></div>
      <div class="rooms-row"><h1>Rooms</h1><a class="rooms-primary" href="?${new URLSearchParams({ project, rooms: 1 })}#new"><${Icon} name="plus" /> New room</a></div>
      ${error && html`<p role="alert">${error}</p>`}
      ${rooms && !rooms.length && html`<p>No meetings yet.</p>`}
      ${rooms && rooms.map(r => html`<a class="rooms-list-item" key=${r.id} href=${'#' + r.id} aria-current=${r.id === active ? 'page' : null}>
        <strong class="truncate">${r.title}</strong><small><i class=${r.state}></i>${r.state} · ${r.id}</small>
      </a>`)}
    </nav>
    ${id === 'new' || (rooms && !rooms.length && !id)
      ? html`<${CreateRoom} ...${props} task=${task} rooms=${rooms || []} />`
      : active && html`<${Meeting} ...${props} key=${active} id=${active} target=${route} />`}
  </div>`;
}

export function CreateRoom({ project, task, changed, rooms = [], onCreated, cancel }) {
  const related = task ? rooms.filter(r => r.tasks.includes(task)) : [];
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  async function create(e) {
    e.preventDefault();
    const data = new FormData(e.currentTarget);
    setBusy(true);
    try {
      const room = await request('/api/rooms', { project, action: 'create', title: data.get('title'),
        purpose: data.get('purpose'), draft: data.has('draft'), tasks: onCreated || data.has('link') ? [task] : [] });
      if (onCreated) return onCreated(room);
      changed();
      location.hash = room.id;
    } catch (e) { setError(e.message); setBusy(false); }
  }
  return html`<div class="rooms-create">
    ${!onCreated && html`<a class="rooms-mobile" href="#">← Rooms</a>`}
    <form onSubmit=${create}>
      <h1>${onCreated ? 'Start meeting · ' + task : 'New room'}</h1>
      <label>Meeting title<input class="field" name="title" required placeholder="What are we discussing?" /></label>
      <label>Purpose<textarea class="field" name="purpose" placeholder="Agenda or context (optional)" /></label>
      ${task && !onCreated && html`<label><input type="checkbox" name="link" defaultChecked /> Link to ${task}</label>`}
      <label><input type="checkbox" name="draft" /> Save as draft</label>
      ${error && html`<p role="alert">${error}</p>`}
      <div class="rooms-row">
        ${cancel && html`<button type="button" class="text-btn" disabled=${busy} onClick=${cancel}>Cancel</button>`}
        <button class="rooms-primary" disabled=${busy}>Create room</button>
      </div>
      ${related.length > 0 && html`<section class="rooms-related">
        <h3>Discussions for ${task}</h3>
        ${related.map(r => html`<a key=${r.id} href=${'#' + r.id}>${r.title} · ${r.id}</a>`)}
      </section>`}
    </form>
  </div>`;
}

const labels = { CREATE: 'created the room', JOIN: 'joined', LEAVE: 'left', START: 'started the meeting',
  CLOSE: 'closed the room', PAUSE: 'paused the meeting', RESUME: 'resumed the meeting', LINK: 'linked' };

function Transcript({ room, target, fileLink, board, onCreate }) {
  const list = useRef(null);
  const follow = useRef(true);
  useLayoutEffect(() => {
    const focus = document.getElementById(target);
    if (focus) { focus.scrollIntoView({ block: 'center' }); follow.current = false; }
    else follow.current = true;
  }, [target]);
  useLayoutEffect(() => {
    if (follow.current) list.current.scrollTop = list.current.scrollHeight;
  }, [target, room.events.length]);
  return html`<div class="rooms-scroll" ref=${list} onScroll=${e => {
    const node = e.currentTarget;
    follow.current = node.scrollHeight - node.clientHeight - node.scrollTop < 50;
  }}>
    <div class="rooms-transcript">
      ${room.events.map(event => {
        const { id, author, text, action } = event;
        const stamp = new Date(event.timestamp * 1000);
        const link = html`<a class="rooms-stamp" href=${'#' + id} title=${stamp.toLocaleString()}>${id} · ${stamp.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}</a>`;
        if (labels[action]) return html`<div id=${id} key=${id} class="rooms-activity">
          ${author} ${labels[action]} ${action === 'LINK' && html`<a href=${board + '#' + text}>${text}</a>`} ${link}</div>`;
        return html`<article key=${id} id=${id} class=${'rooms-event ' + action}>
          <div class="rooms-avatar">${Array.from(author)[0]}</div>
          <div><strong>${author}</strong> ${link}
            ${action !== 'SEND' && html`<b>${action === 'SHARE' ? 'File' : action.toLowerCase()}</b>`}
            <p>${action === 'SHARE' ? fileLink(text) : text}</p>
            ${room.state !== 'closed' && action !== 'SHARE' && html`<button onClick=${() => onCreate(event)}>Create task</button>`}
          </div>
        </article>`;
      })}
    </div>
  </div>`;
}

function Meeting({ id, project, session, board, changed, target }) {
  const [room, setRoom] = useState(null);
  const [info, setInfo] = useState(false);
  const [error, setError] = useState('');
  const [offline, setOffline] = useState('');
  const [busy, setBusy] = useState(false);
  const [minutes, setMinutes] = useState(null);
  const [text, setText] = useState('');
  const [mode, setMode] = useState('send');
  const [task, setTask] = useState('');
  const [source, setSource] = useState(null);
  const version = useRef(0);
  const base = { project, room: id };
  useEffect(() => {
    let timer;
    let stopped = false;
    async function update() {
      const seq = version.current;
      try {
        const data = await request('/api/rooms?' + new URLSearchParams({ project, room: id }), null, session);
        if (!stopped && seq === version.current) { setRoom(data); setOffline(''); }
      } catch (e) { if (!stopped) setOffline(e.message); }
      if (!stopped) timer = setTimeout(update, 3000);
    }
    update();
    return () => { stopped = true; clearTimeout(timer); };
  }, [id, project, session]);

  async function act(action, fields = {}) {
    if (busy) return;
    setBusy(true);
    setError('');
    let created;
    try {
      if (action === 'share') fields = { name: fields.file.name, text: await readFile(fields.file) };
      if (action === 'declare') {
        const result = await request('/api/tasks/declare', { project, title: fields.title, refs: [source.id] });
        created = result.task;
        setSource(null);
        setTask(created);
        setInfo(true);
        action = 'link';
        fields = { task: created };
      }
      const result = await request('/api/rooms', { ...base, session, action, author: room.me || 'human', ...fields });
      version.current++;
      setRoom(result);
      if (action === 'minutes') setMinutes(null);
      if (action === 'link') setTask('');
      if (action === 'send' || action === 'decision') setText('');
      if (!['send', 'decision', 'join', 'leave'].includes(action)) changed();
    } catch (e) {
      setError((created ? 'Created ' + created + '. Retry linking it. ' : '') + e.message);
    } finally { setBusy(false); }
  }
  const fileLink = name => html`<a download href=${'/api/rooms/file?' + new URLSearchParams({ ...base, name })}>${name}</a>`;
  if (!room) return html`<div class="rooms-create"><a href="#">← Rooms</a><p>${offline || 'Loading…'}</p></div>`;
  const closed = room.state === 'closed';
  const live = room.state === 'live';
  const next = { live: 'pause', draft: 'start', paused: 'resume' }[room.state];
  const files = room.events.filter(e => e.action === 'SHARE');
  function submit(e) {
    e.preventDefault();
    if (!busy && text.trim()) act(mode, { text });
  }
  return html`<div class="rooms-meeting" data-info=${info}>
    <header class="bar">
      <a class="rooms-mobile" href="#">← Rooms</a>
      <h2 class="truncate" title=${room.title}>${room.title}</h2>
      <small><i class=${room.state}></i>${room.state}</small>
      ${next && html`<button class="text-btn" disabled=${busy} onClick=${() => act(next)}>${next}</button>`}
      <button class="rooms-toggle text-btn" aria-expanded=${info} onClick=${() => setInfo(!info)}>${info ? 'Chat' : 'Details'}</button>
    </header>
    ${(error || offline) && html`<p role="alert">${error || offline}</p>`}
    <section class="rooms-chat">
      <${Transcript} room=${room} target=${target} fileLink=${fileLink} board=${board} onCreate=${setSource} />
      <div class="rooms-footer">
        ${source && !closed && html`<form class="rooms-row" onSubmit=${e => {
          e.preventDefault();
          act('declare', { title: e.currentTarget.elements.title.value });
        }}>
          <input key=${source.id} class="field" required name="title" aria-label="Task title" placeholder="Task title" />
          <button disabled=${busy} class="rooms-primary">Create from ${source.id}</button>
          <button type="button" onClick=${() => setSource(null)}>Cancel</button>
        </form>`}
        ${closed ? html`<p>Closed · Read-only transcript</p>` : !room.me ? html`<form class="rooms-row" onSubmit=${e => {
          e.preventDefault();
          act('join', { name: e.currentTarget.elements.name.value });
        }}>
          <input class="field" name="name" required maxLength="64" aria-label="Display name" placeholder="Your display name" />
          <button class="rooms-primary" disabled=${busy}>Join room</button>
        </form>` : live ? html`<form class="rooms-compose" onSubmit=${submit}>
          <textarea aria-label="Message" value=${text} readOnly=${busy} onInput=${e => setText(e.target.value)}
            placeholder=${mode === 'send' ? 'Message everyone or @mention a participant' : 'Record a decision'}
            onKeyDown=${e => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) submit(e); }} />
          <div class="rooms-row"><span class="truncate">@${room.me}</span>
            <select class="quiet-select" aria-label="Message type" value=${mode} onChange=${e => setMode(e.target.value)}>
              <option value="send">Message</option><option value="decision">Decision</option>
            </select>
            <button class="rooms-primary" disabled=${busy || !text.trim()}>${mode === 'send' ? 'Send' : 'Record'} <${Icon} name="next" /></button>
          </div>
        </form>` : html`<p>${room.state === 'draft' ? 'Start the meeting to send messages.' : 'Meeting paused.'}</p>`}
      </div>
    </section>
    <aside class="rooms-details">
      ${room.purpose && html`<h3>Purpose</h3><p>${room.purpose}</p>`}
      <div class="rooms-row"><h3>Participants · ${room.members.length}</h3>
        ${room.me && !closed && html`<button disabled=${busy} onClick=${() => act('leave')}>Leave</button>`}</div>
      ${room.members.map(m => html`<p key=${m.name}><i class=${m.online ? 'live' : ''}></i>${m.name}${m.name === room.me ? ' (you)' : ''}</p>`)}
      <h3>Linked tasks</h3>
      ${room.tasks.map(t => html`<a class="rooms-task" href=${board + '#' + t}>${t} ↗</a>`)}
      ${!closed && html`<form class="rooms-row" onSubmit=${e => { e.preventDefault(); act('link', { task: task.trim() }); }}>
        <input class="field" aria-label="Task ID" placeholder="Task ID" value=${task} onInput=${e => setTask(e.target.value)} />
        <button disabled=${busy || !task.trim()}>Link</button>
      </form>`}
      <div class="rooms-row"><h3>Shared files</h3>
        ${!closed && html`<label class="rooms-upload">Upload<input type="file" disabled=${busy} onChange=${e => {
          const file = e.target.files[0];
          if (file) act('share', { file });
          e.target.value = '';
        }} /></label>`}</div>
      ${files.map(f => html`<p>${fileLink(f.text)}</p>`)}
      <div class="rooms-row"><h3>Minutes</h3>
        ${!closed && minutes === null && html`<button onClick=${() => setMinutes(room.minutes)}>Edit</button>`}</div>
      ${minutes === null || closed ? html`<p>${room.minutes || 'No minutes yet.'}</p>` : html`<textarea class="field" aria-label="Minutes"
        value=${minutes} onInput=${e => setMinutes(e.target.value)} />
        <div class="rooms-row"><button onClick=${() => setMinutes(null)}>Cancel</button>
          ${!minutes && html`<button onClick=${() => setMinutes(['Summary', 'Decisions', 'Open questions', 'Action items', 'References', 'Learnings'].map(title => '## ' + title).join('\n\n'))}>Template</button>`}
          <button disabled=${busy || !minutes.trim()} onClick=${() => act('minutes', { text: minutes })}>Save</button></div>`}
      ${!closed && html`<button class="text-btn rooms-close" disabled=${busy} onClick=${() => {
        if (confirm('Close this room? Its transcript and minutes will become read-only.')) act('close');
      }}>Close room</button>`}
    </aside>
  </div>`;
}
