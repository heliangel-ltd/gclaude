#!/bin/sh
# GitHub owner/repo this installer fetches from. If the repository moves, change this one line.
GCLAUDE_DEFAULT_REPO="heliangel-ltd/gclaude"

# gclaude installer and updater (the same command does both).
#
#   curl -fsSL https://raw.githubusercontent.com/<owner/repo>/main/install.sh | sh     (<owner/repo> = GCLAUDE_DEFAULT_REPO)
#
# Settings (environment):
#   GCLAUDE_VERSION   release tag to install, e.g. v0.2.3 (default: the latest release)
#   GCLAUDE_PREFIX    install prefix; files go to $GCLAUDE_PREFIX/bin (default: $HOME/.local)
#   GCLAUDE_REPO      GitHub owner/repo (default: GCLAUDE_DEFAULT_REPO at the top of this file)
#   GCLAUDE_RAW_URL   where the files are fetched from (default: https://raw.githubusercontent.com/$GCLAUDE_REPO/$GCLAUDE_VERSION)
#   GCLAUDE_SUMS_URL  the SHA256SUMS file (default: the release asset https://github.com/$GCLAUDE_REPO/releases/download/$GCLAUDE_VERSION/SHA256SUMS)
#
# It installs gclaude, gaents.py and gclaude.example.json side by side in $GCLAUDE_PREFIX/bin after checking each file
# against the release's SHA256SUMS. It never writes gclaude.json (your settings) and never uses sudo. It sends nothing
# anywhere except the downloads above.
set -eu

REPO="${GCLAUDE_REPO:-$GCLAUDE_DEFAULT_REPO}"
PREFIX="${GCLAUDE_PREFIX:-${HOME:?HOME is not set}/.local}"
BIN="$PREFIX/bin"
FILES="gclaude gaents.py gclaude.example.json"

die() { printf 'gclaude install: ERROR: %s\n' "$*" >&2; exit 1; }
say() { printf 'gclaude install: %s\n' "$*"; }

# ---- requirements
command -v curl >/dev/null 2>&1 || die "curl not found (needed to download)"
PY="$(command -v python3 2>/dev/null || true)"
[ -n "$PY" ] || die "python3 not found; gclaude needs Python 3.10 or newer"
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' \
  || die "$("$PY" -V 2>&1) is too old; gclaude needs Python 3.10 or newer"
if [ -n "${GCLAUDE_REAL_CLAUDE:-}" ]; then
  { [ -f "$GCLAUDE_REAL_CLAUDE" ] && [ -x "$GCLAUDE_REAL_CLAUDE" ]; } || die "GCLAUDE_REAL_CLAUDE=$GCLAUDE_REAL_CLAUDE is not an executable file"
else
  command -v claude >/dev/null 2>&1 || die "claude (Claude Code CLI) not found on PATH; gclaude wraps it. Install it first, or set GCLAUDE_REAL_CLAUDE"
fi

# ---- version
VERSION="${GCLAUDE_VERSION:-}"
if [ -z "$VERSION" ]; then
  url="$(curl -fsSLI -o /dev/null -w '%{url_effective}' "https://github.com/$REPO/releases/latest")" \
    || die "could not look up the latest release of $REPO (set GCLAUDE_VERSION=vX.Y.Z)"
  VERSION="${url##*/}"
  case "$url" in */releases/tag/*) ;; *) die "no release found for $REPO (set GCLAUDE_VERSION=vX.Y.Z)" ;; esac
fi
case "$VERSION" in
  *[!A-Za-z0-9._-]* | "") die "bad version '$VERSION'" ;;
esac
RAW="${GCLAUDE_RAW_URL:-https://raw.githubusercontent.com/$REPO/$VERSION}"
SUMS="${GCLAUDE_SUMS_URL:-https://github.com/$REPO/releases/download/$VERSION/SHA256SUMS}"

# ---- download into a temp dir and verify
TMP="$(mktemp -d)" || die "mktemp failed"
cleanup() { rm -rf "$TMP"; for f in $FILES; do rm -f "$BIN/.$f.new.$$"; done; }
trap cleanup EXIT INT TERM
say "installing gclaude $VERSION from $RAW"
curl -fsSL "$SUMS" -o "$TMP/SHA256SUMS" || die "could not download $SUMS"
for f in $FILES; do
  curl -fsSL "$RAW/$f" -o "$TMP/$f" || die "could not download $RAW/$f"
done

sha256() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
  elif command -v shasum >/dev/null 2>&1; then shasum -a 256 "$1" | cut -d' ' -f1
  else "$PY" -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$1"
  fi
}
for f in $FILES; do
  want="$(awk -v f="$f" '{n=$2; sub(/^\*/, "", n)} n == f {print $1; exit}' "$TMP/SHA256SUMS")"
  [ -n "$want" ] || die "$f is not listed in SHA256SUMS; nothing installed"
  got="$(sha256 "$TMP/$f")"
  [ "$got" = "$want" ] || die "checksum mismatch for $f (expected $want, got $got); nothing installed"
done
say "checksums OK ($FILES)"

# ---- install: write all the new files first, then rename them into place, so a full disk leaves the old set as it was
# (gclaude.json is never touched)
mkdir -p "$BIN" || die "cannot create $BIN"
for f in gaents.py gclaude.example.json gclaude; do
  cp "$TMP/$f" "$BIN/.$f.new.$$" || die "cannot write to $BIN; nothing installed"
  case "$f" in gclaude) chmod 755 "$BIN/.$f.new.$$" ;; *) chmod 644 "$BIN/.$f.new.$$" ;; esac || die "cannot chmod in $BIN"
done
for f in gaents.py gclaude.example.json gclaude; do
  mv -f "$BIN/.$f.new.$$" "$BIN/$f" || die "cannot replace $BIN/$f"
done

installed="$("$PY" "$BIN/gclaude" --gclaude-version 2>&1)" || die "installed gclaude does not run: $installed"
say "installed: $installed -> $BIN/gclaude"
if [ -f "$BIN/gclaude.json" ]; then
  say "settings: $BIN/gclaude.json (kept as is)"
else
  say "settings: none yet, so every call goes to the real claude unchanged. To route calls: cp $BIN/gclaude.example.json $BIN/gclaude.json"
fi
w="$(command -v gclaude 2>/dev/null || true)"
if [ -z "$w" ]; then
  say "which gclaude: not on PATH. Add this to your shell profile: export PATH=\"$BIN:\$PATH\""
elif [ "$w" != "$BIN/gclaude" ]; then
  say "which gclaude: $w (NOT the one just installed; $BIN comes later on PATH)"
else
  say "which gclaude: $w"
fi
