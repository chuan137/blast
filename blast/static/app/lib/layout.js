// How the sidebar, the thread and the file panel share the window's width. Pure: the page keeps the
// flags and the DOM, this decides what they become.
export const SIDEBAR_WIDTH = 288;      // default; the user can drag it between MIN and MAX
export const MIN_SIDEBAR_WIDTH = 200;
export const MAX_SIDEBAR_WIDTH = 560;
export const MIN_THREAD_WIDTH = 400;
export const MIN_PANEL_WIDTH = 280;
export const DEFAULT_PANEL_WIDTH = 420;
export const OVERLAY_MARGIN = 48;  // what stays visible beside a panel floating over the thread

// Width left over for a docked file panel once the thread has its minimum.
export function panelRoom(windowWidth, withSidebar, sidebarWidth = SIDEBAR_WIDTH) {
  return windowWidth - (withSidebar ? sidebarWidth : 0) - MIN_THREAD_WIDTH;
}

// The panel docks beside the thread whenever both fit, narrowing from its preferred width down to
// MIN_PANEL_WIDTH first. If that is not enough, the sidebar folds away to make room (and comes back
// once there is room again). Only when even that will not do: a panel the user just opened floats over
// the thread, and one that was already docked closes until there is room.
// who: 'resize', 'user-panel' (opened/closed the panel) or 'user-sidebar' (toggled the sidebar: that
// choice is kept, the panel adapts to it).
// s: { windowWidth, sidebarOpen, panelOpen, overlay, panelAutoClosed, sidebarAutoCollapsed, prefWidth, sidebarWidth? }
// Returns the same flags as they should now, plus panelWidth.
export function planLayout(s, who) {
  let { sidebarOpen, panelOpen, overlay, panelAutoClosed, sidebarAutoCollapsed } = s;
  const fitsWith = (sidebar) => panelRoom(s.windowWidth, sidebar, s.sidebarWidth) >= MIN_PANEL_WIDTH;
  const canFoldSidebar = () => sidebarOpen && who !== 'user-sidebar';

  if (!panelOpen && panelAutoClosed && who !== 'user-panel' &&
      (fitsWith(sidebarOpen) || (canFoldSidebar() && fitsWith(false)))) {
    panelOpen = true;
    panelAutoClosed = false;
  }
  if (panelOpen) {
    if (fitsWith(sidebarOpen)) {
      overlay = false;
    } else if (canFoldSidebar() && fitsWith(false)) {
      sidebarOpen = false;
      sidebarAutoCollapsed = true;
      overlay = false;
    } else if (who === 'user-panel' || overlay) {
      overlay = true;
    } else {
      panelOpen = false;
      panelAutoClosed = true;
      overlay = false;
    }
  }
  // Give the sidebar back once the panel no longer needs its space.
  if (sidebarAutoCollapsed && !sidebarOpen && (!panelOpen || overlay || fitsWith(true))) {
    sidebarOpen = true;
    sidebarAutoCollapsed = false;
  }
  const room = overlay ? s.windowWidth - OVERLAY_MARGIN : panelRoom(s.windowWidth, sidebarOpen, s.sidebarWidth);
  const panelWidth = Math.max(MIN_PANEL_WIDTH, Math.min(s.prefWidth, room));
  return { sidebarOpen, panelOpen, overlay, panelAutoClosed, sidebarAutoCollapsed, panelWidth };
}
