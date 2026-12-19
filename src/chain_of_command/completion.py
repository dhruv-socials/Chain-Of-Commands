"""Shell completion for bash, zsh, fish and PowerShell.

Each shell's script is a thin wrapper that calls `coc __complete --cur=<word being typed> <words before it>` and
offers the lines it prints. The candidates come from the argparse parser itself, so completion can never drift
from the real commands and options; run ids come from the run database. When there is nothing to offer (a file
argument, the task text), the shell falls back to completing file names.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable

SHELLS = ("bash", "zsh", "fish", "powershell")

# Positional arguments that take a run id, by command path.
RUN_ID_ARGS = {("show",), ("answer",), ("cancel",), ("runs", "delete")}

BASH = r'''# coc completion for bash. Add to ~/.bashrc:  eval "$(coc completion bash)"
_coc_complete() {
    local IFS=$'\n'
    local cur="${COMP_WORDS[COMP_CWORD]}"
    local out
    out=$(coc __complete "--cur=$cur" "${COMP_WORDS[@]:1:COMP_CWORD-1}" 2>/dev/null)
    COMPREPLY=($(compgen -W "$out" -- "$cur"))
}
complete -o default -o bashdefault -F _coc_complete coc
'''

ZSH = r'''#compdef coc
# coc completion for zsh. Add to ~/.zshrc (after compinit):  eval "$(coc completion zsh)"
_coc() {
    local -a candidates
    candidates=("${(@f)$(coc __complete "--cur=${words[CURRENT]}" "${(@)words[2,CURRENT-1]}" 2>/dev/null)}")
    if (( ${#candidates} )) && [[ -n "${candidates[1]}" ]]; then
        compadd -- "${candidates[@]}"
    else
        _files
    fi
}
compdef _coc coc
'''

FISH = r'''# coc completion for fish. Save it:  coc completion fish > ~/.config/fish/completions/coc.fish
function __coc_complete
    set -l words (commandline -opc)
    coc __complete "--cur="(commandline -ct) $words[2..-1] 2>/dev/null
end
complete -c coc -a '(__coc_complete)'
'''

POWERSHELL = r'''# coc completion for PowerShell. Add to $PROFILE:  coc completion powershell | Out-String | Invoke-Expression
Register-ArgumentCompleter -Native -CommandName coc -ScriptBlock {
    param($wordToComplete, $commandAst, $cursorPosition)
    $words = @($commandAst.CommandElements | Select-Object -Skip 1 |
        Where-Object { $_.Extent.EndOffset -lt $cursorPosition -or $_.ToString() -ne $wordToComplete } |
        ForEach-Object { $_.ToString() })
    coc __complete "--cur=$wordToComplete" @words 2>$null | ForEach-Object {
        [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterValue', $_)
    }
}
'''

SCRIPTS = {"bash": BASH, "zsh": ZSH, "fish": FISH, "powershell": POWERSHELL}


def script(shell: str) -> str:
    return SCRIPTS[shell]


def _subparsers(parser: argparse.ArgumentParser) -> argparse._SubParsersAction | None:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action
    return None


def _visible_options(parser: argparse.ArgumentParser) -> list[str]:
    out = []
    for action in parser._actions:
        if action.help == argparse.SUPPRESS:
            continue
        out += [o for o in action.option_strings if o.startswith("--") or len(action.option_strings) == 1]
    return out


def candidates(parser: argparse.ArgumentParser, words: list[str], cur: str,
               run_ids: Callable[[], list[str]], commands: list[str] | None = None) -> list[str]:
    """What may come next after `coc <words>` when the word being typed starts with `cur`."""
    path: list[str] = []
    p = parser
    expecting: argparse.Action | None = None  # an option whose value comes next
    for w in words:
        if expecting is not None:
            expecting = None
            continue
        sub = _subparsers(p)
        if not path and w == "help":
            path = ["help"]
            continue
        if path == ["help"] or (path and path[0] == "help"):
            path.append(w)
            continue
        if sub is not None and w in sub.choices:
            p = sub.choices[w]
            path.append(w)
            continue
        action = p._option_string_actions.get(w.split("=", 1)[0])
        if action is not None and action.nargs != 0 and "=" not in w:
            expecting = action
    if expecting is not None:  # the value of an option
        return sorted(str(c) for c in expecting.choices if str(c).startswith(cur)) if expecting.choices else []
    if path[:1] == ["help"]:
        names = commands or list((_subparsers(parser) or argparse.Namespace(choices={})).choices)
        level = len(path) - 1
        nxt = {n.split()[level] for n in names if len(n.split()) > level and n.split()[:level] == path[1:]}
        return sorted(n for n in nxt if n.startswith(cur))
    if cur.startswith("-"):
        return sorted(o for o in _visible_options(p) if o.startswith(cur))
    out: list[str] = []
    sub = _subparsers(p)
    if sub is not None:
        out += [c for c in sub.choices if not c.startswith("_")]
        if not path:
            out.append("help")
    if tuple(path) in RUN_ID_ARGS:
        out += run_ids()
    if path == ["completion"]:
        out += list(SHELLS)
    return sorted(c for c in set(out) if c.startswith(cur))
