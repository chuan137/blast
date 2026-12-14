// Run a command under SRT's macOS profile plus Blast's own denials. SRT always allows the
// macOS security services (they serve the Keychain) and has no option to deny them, so its
// library builds the command and a trailing rule, which wins, takes them away.
//
//   node srt_run.mjs <SRT's dist/index.js> <policy.json> <command>
import { spawn } from 'node:child_process'
import { readFileSync } from 'node:fs'
import { pathToFileURL } from 'node:url'

const DENY = '\n(deny mach-lookup (global-name "com.apple.SecurityServer") (global-name "com.apple.securityd.xpc"))'

const [library, policy, command] = process.argv.slice(2)
const { SandboxManager } = await import(pathToFileURL(library))
await SandboxManager.initialize(JSON.parse(readFileSync(policy, 'utf8')))
const wrapped = await SandboxManager.wrapWithSandbox(command)
// The profile is one single-quoted word starting "(version 1)", followed by `<shell> -c`.
const start = wrapped.indexOf("'(version 1)")
const end = /' \/\S+ -c /g
end.lastIndex = start + 1
const tail = start < 0 ? null : end.exec(wrapped)
if (!tail) {
  console.error('blast: SRT profile not recognised; refusing to run')
  process.exit(97)
}
spawn(wrapped.slice(0, tail.index) + DENY + wrapped.slice(tail.index), { shell: true, stdio: 'inherit' })
  .on('error', () => process.exit(97))
  .on('exit', (code) => process.exit(code ?? 1))
