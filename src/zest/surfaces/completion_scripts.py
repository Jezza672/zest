"""The shell scripts that `zest --completions SHELL` prints (wiki Architecture §8, Completion).

Each script registers completion for the `zest` command. When the user presses Tab, the script runs
`zest __complete WORD...` (see `zest.surfaces.completion`) and offers the lines it prints as candidates.
This module imports nothing, so printing a script costs no more than starting Python.
"""

SHELLS = ("bash", "zsh", "fish")

_BASH = r"""# zest tab completion for bash. Load it with: source <(zest --completions bash)
_zest_complete() {
    # COMP_WORDS is split at `=`, so the words are rebuilt from the text before the cursor.
    local line=${COMP_LINE:0:COMP_POINT} words cur out candidate
    read -r -a words <<< "$line"
    case "$line" in *[[:space:]]) words+=("") ;; esac
    COMPREPLY=()
    [ "${#words[@]}" -gt 0 ] || return 0
    cur=${words[${#words[@]}-1]}
    out=$(command zest __complete "${words[@]:1}" 2>/dev/null) || return 0
    while IFS= read -r candidate; do
        [ -n "$candidate" ] || continue
        candidate=${candidate%%$'\t'*}
        # Readline replaces only the text after `=` when `=` separates words.
        case "$cur" in
            *=*) case "$COMP_WORDBREAKS" in *=*) candidate=${candidate#*=} ;; esac ;;
        esac
        COMPREPLY+=("$candidate")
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
_zest() {
    local line candidate word description
    local -a found keep joined
    line=("${(@f)$(command zest __complete "${(@)words[2,CURRENT]}" 2>/dev/null)}")
    for candidate in "${line[@]}"; do
        [[ -n $candidate ]] || continue
        word=${candidate%%$'\t'*}
        description=
        [[ $candidate == *$'\t'* ]] && description=${candidate#*$'\t'}
        word=${word//:/\\:}
        if [[ $word == */ || $word == *= ]]; then
            joined+=("${word}:${description}")
        else
            found+=("${word}:${description}")
        fi
    done
    (( ${#found} )) && _describe -t zest 'zest' found
    (( ${#joined} )) && _describe -t zest-prefix 'zest' joined -S ''
    return 0
}
compdef _zest zest
"""

_FISH = r"""# zest tab completion for fish. Load it with: zest --completions fish | source
function __zest_complete
    set -l words (commandline -opc)
    set -e words[1]
    command zest __complete $words (commandline -ct) 2>/dev/null
end
complete -c zest -f -a '(__zest_complete)'
"""

_SCRIPTS = {"bash": _BASH, "zsh": _ZSH, "fish": _FISH}


def script(shell: str) -> str:
    """Return the completion script for a shell.

    Args:
        shell: One of `SHELLS`.

    Returns:
        The script text, ending with a newline.

    Raises:
        ValueError: The shell isn't one of `SHELLS`.

    Examples:
        `source <(zest --completions bash)` in `~/.bashrc` loads the bash script.
    """
    try:
        return _SCRIPTS[shell]
    except KeyError:
        raise ValueError(f"unknown shell `{shell}`: use one of {', '.join(SHELLS)}") from None
