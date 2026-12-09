// Entry point. The page's classic script computes state and calls these; each function
// renders one region into its container. Preact diffs against the previous render, so
// scroll position, focus and selection inside a region survive every refresh.
import { render } from 'preact';
import { html } from './html.js';
import { TasksList } from './tasks-list.js';
import { FilesList } from './files-list.js';
import { Timeline } from './timeline.js';
import { Audit } from './audit.js';
import { Block } from './html-bridge.js';
import { Stream } from './stream.js';
import * as store from './store.js';
import * as lib from './lib/index.js';
import { TagChips, Constraints, Options, FileTabs, ThemeIcon } from './chrome.js';
import { RefChips } from './file-link.js';
import { ItemView, ItemCrumb } from './item-view.js';
import { Composer, TaskDock } from './composer.js';
import { RightTimeline, RightTabs } from './right-timeline.js';
import { Diff, changesKey, changesMenuOpen } from './changes.js';
import { Backlog } from './backlog.js';
import { Inbox } from './inbox.js';
import { SettingsPage } from './settings-page.js';
import * as sideView from './side-view.js';
import { SpeakerMark, SpeakerName } from './blocks.js';

// The page's script still calls these by bare name: put them where it looks
Object.assign(window, lib);

window.blastUI = {
  store,
  lib,
  renderTasksList(container, props) {
    render(html`<${TasksList} ...${props} />`, container);
  },
  renderFilesList(container, props) {
    render(html`<${FilesList} ...${props} />`, container);
  },
  renderTimeline(container, props) {
    render(html`<${Timeline} ...${props} />`, container);
  },
  renderAudit(container, props) {
    render(html`<${Audit} ...${props} />`, container);
  },
  renderBacklog(container, props) { render(html`<${Backlog} ...${props} />`, container); },
  renderInbox(container, props) { render(html`<${Inbox} ...${props} />`, container); },
  renderSettings(container, props) {
    render(html`<${SettingsPage} ...${props} />`, container);
  },
  renderStream(container, props) {
    render(html`<${Stream} ...${props} />`, container);
  },
  // The goal message's avatar and name (the page's static head row): sp is lib speakerModel
  renderSpeaker(mark, who, sp) { render(html`<${SpeakerMark} speaker=${sp} />`, mark); render(html`<${SpeakerName} speaker=${sp} />`, who); },
  renderTags(container, props) { render(html`<${TagChips} ...${props} />`, container); },
  renderConstraints(container, props) { render(html`<${Constraints} ...${props} />`, container); },
  // A task's typed source refs (projects.md §4.8): props { refs, ctx }
  renderRefs(container, props) { render(html`<${RefChips} ...${props} />`, container); },
  renderOptions(container, options) { render(html`<${Options} options=${options} />`, container); },
  renderTabs(container, props) { render(html`<${FileTabs} ...${props} />`, container); },
  renderThemeIcon(container, dark) { render(html`<${ThemeIcon} dark=${dark} />`, container); },
  // The thread view of one item (#<task>/<item>): the thread, its docked composer, the crumb in the
  // center bar, and the right panel's Timeline tab
  renderItemView(container, props) { render(html`<${ItemView} ...${props} />`, container); },
  renderTaskDock(container, props) { render(html`<${TaskDock} ...${props} />`, container); },
  renderComposer(container, props) { render(html`<${Composer} ...${props} />`, container); },
  renderItemCrumb(container, props) { render(html`<${ItemCrumb} ...${props} />`, container); },
  renderRightTimeline(container, props) { render(html`<${RightTimeline} ...${props} />`, container); },
  // The Changes tab: the one diff view (app/changes.js)
  renderChanges(container, props) { render(html`<${Diff} ...${props} />`, container); },
  // The Changes tab's keys (j k files, , . steps, Escape closes its popovers): true when handled
  changesKey,
  changesMenuOpen,
  // Side Thread (app/side-view.js): its thread into #view-item, its dock into #item-dock, the timeline link
  side: sideView.side,
  renderSide(view, dock, props) {
    const s = sideView.side, ctx = props.ctx;
    render(html`<${sideView.SideView} target=${s.target} turns=${sideView.mine()} busy=${s.busy} error=${s.error} ctx=${ctx} />`, view);
    render(html`<${sideView.SideDock} task=${props.task} target=${s.target} mode=${s.mode} busy=${s.busy} ctx=${ctx} />`, dock);
  },
  renderSideLink(container, props) { render(html`<${sideView.SideLink} ...${props} />`, container); },
  renderRightTabs(container, props) { render(html`<${RightTabs} ...${props} />`, container); },
  // A region that is just one piece of markup (a notice)
  renderHtml(container, markup) {
    render(html`<${Block} html=${markup} />`, container);
  },
  // Empty a region this module draws into. Never set innerHTML on such a region yourself:
  // Preact would still hold the old nodes and the next render would patch ones that are gone.
  clear(container) {
    render(null, container);
  },
};
