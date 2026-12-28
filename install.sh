#!/usr/bin/env bash
# Install the funes systemd user timer for THIS checkout: sync 2 min after boot and every 6 h.
#
#   ./install.sh            render the units, install them and enable the timer
#   ./install.sh --dry-run  print the rendered units and where they would go; change nothing
#
# The service runs `uv run --project <this checkout> funes sync` with the uv found on PATH
# now. FUNES_* variables set when you run this (FUNES_DB, FUNES_BACKUP_DIR,
# FUNES_BACKUP_MOUNT, ...) are written into the unit: the systemd user manager does not
# see your shell's environment.
set -euo pipefail
# Pattern matches below must not inherit a case-blind setting (BASHOPTS=nocasematch).
shopt -u nocasematch

dry_run=0
if (( $# > 1 )); then
  echo "usage: $0 [--dry-run]" >&2; exit 2
fi
case "${1:-}" in
  --dry-run) dry_run=1 ;;
  "") ;;
  *) echo "usage: $0 [--dry-run]" >&2; exit 2 ;;
esac

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
uv="$(command -v uv || true)"
if [[ -z "$uv" ]]; then
  echo "uv not found on PATH; install it first (https://docs.astral.sh/uv/)" >&2
  exit 1
fi
uv="$(cd "$(dirname "$uv")" && pwd -P)/$(basename "$uv")"

# A value written into the unit must stay one line, or it would add directives of its own.
one_line() {
  if [[ "$2" == *$'\n'* || "$2" == *$'\r'* ]]; then
    echo "$1 contains a line break; refusing to write it into a unit" >&2
    exit 1
  fi
}

# One argument of a systemd command line or assignment: double-quoted, with \ and "
# escaped and % doubled (systemd expands %-specifiers before splitting). Plain string
# replacement, never a pattern: bash 5.2 expands & in a ${var//x/y} replacement.
quote() {
  local s="$1" out="" c i
  for (( i = 0; i < ${#s}; i++ )); do
    c="${s:i:1}"
    case "$c" in
      \\) out+='\\' ;;
      '"') out+='\"' ;;
      %) out+='%%' ;;
      *) out+="$c" ;;
    esac
  done
  printf '"%s"' "$out"
}

one_line "uv path" "$uv"
if [[ "$uv" == *=* ]]; then
  # env would take it for a VAR=value assignment, even after --.
  echo "uv's path contains '=' ($uv); install uv somewhere without one" >&2
  exit 1
fi
one_line "checkout path" "$repo"
# ":" turns off $VAR expansion in ExecStart=, so a "$" in a path stays a "$". systemd
# refuses an executable path with characters such as ' or [ even when quoted, so the
# executable is env and uv's path is an ordinary argument.
exec_line="ExecStart=:/usr/bin/env $(quote "$uv") run --project $(quote "$repo") funes sync"
environment=()
settings=(FUNES_DB FUNES_SOURCES FUNES_PERSONAL_ROOT FUNES_WORK_ROOT FUNES_BACKUP_DIR FUNES_BACKUP_MOUNT FUNES_BACKUP_KEEP XDG_DATA_HOME)
for name in "${settings[@]}"; do
  value="${!name:-}"
  [[ -n "$value" ]] || continue
  one_line "$name" "$value"
  if [[ "$name" == FUNES_BACKUP_KEEP ]]; then
    if [[ ! "$value" =~ ^[0-9]{1,6}$ ]] || (( 10#$value < 1 )); then
      echo "FUNES_BACKUP_KEEP must be a whole number of at least 1 (got '$value')" >&2
      exit 1
    fi
  elif [[ "$name" == FUNES_SOURCES ]]; then
    # Spaces and tabs only around the names, as the CLI reads it.
    sources_re=$'^[ \t]*(personal|work)[ \t]*(,[ \t]*(personal|work)[ \t]*)*$'
    if [[ ! "$value" =~ $sources_re ]]; then
      echo "FUNES_SOURCES must list personal, work or both, comma-separated (got '$value')" >&2
      exit 1
    fi
  elif [[ "$value" != /* ]]; then
    echo "$name must be an absolute path (got '$value'): the service does not run in this directory" >&2
    exit 1
  fi
  environment+=("Environment=$(quote "$name=$value")")
done

# Fill the template line by line: the placeholders are whole lines.
service=""
while IFS= read -r line || [[ -n "$line" ]]; do
  case "$line" in
    "ExecStart=@EXEC@") service+="$exec_line"$'\n' ;;
    # ${a[@]+"${a[@]}"}: bash 3.2 (macOS) calls an empty array unbound under set -u.
    "@ENVIRONMENT@") for env_line in ${environment[@]+"${environment[@]}"}; do service+="$env_line"$'\n'; done ;;
    *) service+="$line"$'\n' ;;
  esac
done < "$repo/systemd/funes.service.in"
service="${service%$'\n'}"

# The unit is rewritten from this shell's environment: a setting the installed unit has
# and this shell does not would silently go away (another archive, another backup dir).
installed="$unit_dir/funes.service"
if [[ -f "$installed" ]]; then
  # Anywhere in the unit, so every form systemd takes counts (quotes, spaces around =,
  # several per line, continuation lines); a false alarm costs less than a lost setting.
  # Dropping a profile restriction would merge the other profile into this archive on
  # the next sync, and that cannot be undone by restoring the old unit: refuse it.
  sources_found=0
  grep -q "FUNES_SOURCES=" "$installed" || sources_found=$?
  if (( sources_found > 1 )); then  # 1 is "not there"; anything else is a failed look
    echo "could not read $installed to check FUNES_SOURCES (grep exit $sources_found); refusing to rewrite it" >&2
    exit 1
  fi
  if (( sources_found == 0 )) && [[ -z "${FUNES_SOURCES:-}" ]]; then
    echo "the installed unit sets FUNES_SOURCES and this shell does not; refusing to widen it to both profiles" >&2
    echo "  (grep FUNES_SOURCES $installed, and set the same value, or FUNES_SOURCES=personal,work to read both)" >&2
    exit 1
  fi
  for name in "${settings[@]}"; do
    if grep -q "${name}=" "$installed" && [[ -z "${!name:-}" ]]; then
      echo "warning: the installed unit sets $name and this shell does not; the new unit drops it" >&2
      if (( dry_run )); then
        echo "         (to keep it: grep $name $installed, set it in this shell, then run $0)" >&2
      else
        echo "         (the old unit is kept as $installed.previous: grep $name there, set it and run $0 again)" >&2
      fi
    fi
  done
fi

if (( dry_run )); then
  printf '# %s/funes.service\n%s\n\n# %s/funes.timer\n' "$unit_dir" "$service" "$unit_dir"
  cat "$repo/systemd/funes.timer"
  exit 0
fi

mkdir -p "$unit_dir"
if [[ -f "$installed" ]]; then
  cp -p "$installed" "$installed.previous"  # what the warnings above point to
fi
printf '%s\n' "$service" > "$unit_dir/funes.service"
cp "$repo/systemd/funes.timer" "$unit_dir/funes.timer"
systemctl --user daemon-reload
systemctl --user enable --now funes.timer

echo "funes.timer enabled for $repo. Next runs:"
systemctl --user list-timers funes.timer --no-pager
