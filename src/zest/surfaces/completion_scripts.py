"""The shell scripts that `zest --completions SHELL` prints (wiki Architecture §8, Completion).

Each script registers completion for the `zest` command. When the user presses Tab, the script runs
`zest __complete WORD...` (see `zest.surfaces.completion`) and offers the lines it prints as candidates.
This module imports nothing.
"""

_BASH = r"""# zest tab completion for bash. Load it with: eval "$(zest --completions bash)"
_zest_complete() {
    # COMP_WORDS is split at `=` and `:`, so the words are rebuilt from the text before the cursor.
    # Backslashes and single or double quotes group and escape characters as the shell does; an
    # escape inside double quotes is treated as it is outside them, and `$` isn't expanded.
    # `prefix` is the part of the word that readline keeps: it replaces only the text after the last
    # unquoted word-break character, or after the opening quote inside a quoted word.
    local line=${COMP_LINE:0:COMP_POINT} cur= have=0 quote= esc=0 i ch out candidate prefix= quoted
    local -a words=()
    for ((i = 0; i < ${#line}; i++)); do
        ch=${line:i:1}
        if ((esc)); then
            cur+=$ch esc=0 have=1
        elif [[ $quote == "'" ]]; then
            if [[ $ch == "'" ]]; then quote=; else cur+=$ch; fi
        elif [[ $ch == '\' ]]; then
            esc=1 have=1
        elif [[ -n $quote ]]; then
            if [[ $ch == "$quote" ]]; then quote=; else cur+=$ch; fi
        elif [[ $ch == "'" || $ch == '"' ]]; then
            quote=$ch have=1 prefix=$cur
        elif [[ $ch == [[:space:]] ]]; then
            if ((have)); then words+=("$cur"); cur=; have=0; prefix=; fi
        else
            cur+=$ch have=1
            case "$ch" in
                = | :) case "$COMP_WORDBREAKS" in *"$ch"*) prefix=$cur ;; esac ;;
            esac
        fi
    done
    words+=("$cur")
    COMPREPLY=()
    [ "${#words[@]}" -gt 1 ] || return 0
    out=$(command zest __complete "${words[@]:1}" 2>/dev/null) || return 0
    while IFS= read -r candidate; do
        [ -n "$candidate" ] || continue
        candidate=${candidate%%$'\t'*}
        candidate=${candidate#"$prefix"}
        case "$quote" in
            "'") quoted=${candidate//\'/\'\\\'\'} ;;
            '"') quoted=$candidate
                 for ch in '\' '"' '$' '`'; do quoted=${quoted//"$ch"/"\\$ch"}; done ;;
            *) printf -v quoted %q "$candidate" ;;
        esac
        COMPREPLY+=("$quoted")
    done <<< "$out"
    if [ "${#COMPREPLY[@]}" -eq 1 ]; then
        case "${COMPREPLY[0]}" in
            */ | *=) compopt -o nospace 2>/dev/null || true ;;
        esac
    fi
}
complete -F _zest_complete zest
"""

_ZSH = r"""# zest tab completion for zsh. Load it with: eval "$(zest --completions zsh)"
# The line goes after `compinit` in ~/.zshrc, because it registers the function with `compdef`.
_zest() {
    local candidate word description entry ret=1
    local -a lines found joined
    # A word with an unclosed quote is passed on with the quote in it, so it completes nothing.
    lines=("${(@f)$(command zest __complete "${(@Q)words[2,CURRENT]}" 2>/dev/null)}")
    for candidate in "${lines[@]}"; do
        [[ -n $candidate ]] || continue
        word=${candidate%%$'\t'*}
        description=
        [[ $candidate == *$'\t'* ]] && description=${candidate#*$'\t'}
        entry=${word//\\/\\\\}
        entry=${entry//:/\\:}
        [[ -n $description ]] && entry+=":${description}"
        if [[ $word == */ || $word == *= ]]; then
            joined+=("$entry")
        else
            found+=("$entry")
        fi
    done
    (( ${#found} )) && _describe -t zest 'zest' found && ret=0
    (( ${#joined} )) && _describe -t zest-prefix 'zest' joined -S '' && ret=0
    return ret
}
compdef _zest zest
"""

_FISH = r"""# zest tab completion for fish. Load it with: zest --completions fish | source
function __zest_complete
    set -l words (commandline -opc)
    set -e words[1]
    # An empty word still has to reach `zest` as one empty argument.
    set -l cur (commandline -ct | string unescape)
    test (count $cur) -gt 0; or set cur ''
    command zest __complete $words $cur[1] 2>/dev/null
end
complete -c zest -f -a '(__zest_complete)'
"""

_SCRIPTS = {"bash": _BASH, "zsh": _ZSH, "fish": _FISH}

SHELLS = tuple(_SCRIPTS)


def script(shell: str) -> str:
    """Return the completion script for a shell.

    Args:
        shell: One of `SHELLS`.

    Returns:
        The script text, ending with a newline.

    Raises:
        ValueError: The shell isn't one of `SHELLS`.

    Examples:
        `eval "$(zest --completions bash)"` in `~/.bashrc` loads the bash script.
    """
    if shell not in _SCRIPTS:
        raise ValueError(f"unknown shell `{shell}`: use one of {', '.join(SHELLS)}")
    return _SCRIPTS[shell]
