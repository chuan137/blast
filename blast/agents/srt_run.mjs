// Add the service (Keychain) and process restrictions of the run's policy to SRT's macOS profile.
//
//   node srt_run.mjs <SRT's dist/index.js> <policy.json> <command>
import { spawn } from 'node:child_process'
import { readFileSync } from 'node:fs'
import { pathToFileURL } from 'node:url'

const [library, policy, command] = process.argv.slice(2)
const { SandboxManager } = await import(pathToFileURL(library))
const { blastExecutables, blastDeniedServices, ...settings } = JSON.parse(readFileSync(policy, 'utf8'))
await SandboxManager.initialize(settings)
const wrapped = await SandboxManager.wrapWithSandbox('true')
// The profile is one single-quoted word starting "(version 1)", followed by `<shell> -c`.
const start = wrapped.indexOf("'(version 1)")
const end = /' \/\S+ -c true$/g
end.lastIndex = start + 1
const tail = start < 0 ? null : end.exec(wrapped)
if (!tail) {
  console.error('blast: SRT profile not recognised; refusing to run')
  process.exit(97)
}
// SRT normally enters the sandbox through a shell. Replace that final shell invocation
// with the argv quoted by isolation.wrap, so even the first sandboxed process needs no shell.
const paths = blastExecutables.map(path => `(literal ${JSON.stringify(path)})`).join(' ')
const services = blastDeniedServices.map(name => `(global-name ${JSON.stringify(name)})`).join(' ')
const rules = (services && `\n(deny mach-lookup ${services})`) + `\n(deny process-exec)\n(allow process-exec ${paths})`
const launch = wrapped.slice(0, tail.index) + rules.replaceAll("'", "'\\''") + "' " + command
spawn(launch, { shell: true, stdio: 'inherit' })
  .on('error', () => process.exit(97))
  .on('exit', (code) => process.exit(code ?? 1))
