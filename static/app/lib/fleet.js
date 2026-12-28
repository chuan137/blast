// The fleet metadata the server sends with each task (`director_roles`, `director`, `fleet_roles`,
// `close_mode`). No role name is known here; a snapshot without the metadata falls back to the table
// in legacy-fields.js. Every function reads the task it is given and nothing else.
import { LEGACY_DIRECTORS, LEGACY_RESULT_FIELD } from './legacy-fields.js';

export function directorRolesOf(task) {
  var r = task && task.director_roles;
  return r && r.length ? r : LEGACY_DIRECTORS;   // legacy fallback: a snapshot without fleet metadata
}
export function isDirector(role, task) { return directorRolesOf(task).indexOf(role) >= 0; }
// The role that directs `task`: its `director` (none: a person directs it, so the first director role names it).
export function directorOf(task) {
  var d = task && task.director;
  return d && d !== 'none' ? d : directorRolesOf(task)[0];
}
// The name shown for a role: the fleet's label, else the role name.
export function label(role, task) {
  var r = task && task.fleet_roles && task.fleet_roles[role];
  return (r && r.label) || role;
}
// The form field that carries `role`'s verdict ('' when it has none). Without fleet metadata the legacy field.
export function verdictField(role, task) {
  if (!task || !task.fleet_roles) return LEGACY_RESULT_FIELD.name;
  var r = task.fleet_roles[role];
  return (r && r.verdict_field) || '';
}
