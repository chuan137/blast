"""Register zsh completion and resolve candidates from the live CLI parser."""
import argparse
import os
from pathlib import Path

from .code import RULES

ZSH = """(( $+functions[compdef] )) || { autoload -Uz compinit && compinit; }
_blast() {
  local output
  local -a candidates
  output=$(command blast autocompletion --complete "${words[@]:1:$((CURRENT-2))}") || return
  candidates=("${(@f)output}")
  if [[ -n $output ]] && compadd -V blast -- "${candidates[@]}"; then
    return 0
  fi
  _files
}
compdef _blast blast"""
STARTUP = 'eval "$(blast autocompletion zsh)"'


def candidates(parser, words):
    pending = None
    code = False
    for index, word in enumerate(words):
        if pending is not None:
            pending = None
            continue
        if word == "--":
            return []
        if code:
            rules = RULES.get(word)
            if rules and index == len(words) - 1:
                return [*rules.flags, *rules.valued, *(name + "=" for name in rules.attached)]
            return []
        option = parser._option_string_actions.get(word)
        if option:
            if option.nargs != 0:
                pending = option
            continue
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction) and word in action.choices:
                parser = action.choices[word]
                code = parser.prog == "blast code"
                break
    if pending is not None:
        if pending.nargs != "?":
            return list(pending.choices or ())
    if code:
        return list(RULES)
    result = []
    for action in parser._actions:
        if action.help == argparse.SUPPRESS:
            continue
        result.extend(action.option_strings or list(action.choices or ()))
    return result


def cmd_autocompletion(args):
    if args.complete is not None:
        from .parser import build_parser
        print("\n".join(candidates(build_parser(), args.complete)))
    elif args.install:
        rc = Path(os.environ.get("ZDOTDIR") or Path.home()) / ".zshrc"
        rc.parent.mkdir(parents=True, exist_ok=True)
        with rc.open("a+", encoding="utf-8") as stream:
            stream.seek(0)
            content = stream.read()
            if STARTUP not in content.splitlines():
                if content and not content.endswith("\n"):
                    stream.write("\n")
                stream.write(STARTUP + "\n")
        print(f"Completion configured in {rc}. Open a new zsh session to activate.")
    else:
        print(ZSH)
