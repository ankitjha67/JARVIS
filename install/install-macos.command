#!/bin/zsh
# Installs Jarvis from this folder on an Apple Silicon Mac (macOS 13 or newer). Double-click, or run:
#   ./install/install-macos.command            (add --unattended to skip questions)
# It installs "uv" (the Python manager from astral.sh) if missing, creates a private Python environment in
# this folder, and adds a "Jarvis.command" launcher next to this folder's README. Nothing else is changed.
set -euo pipefail

unattended=""
[[ "${1:-}" == "--unattended" ]] && unattended=1
root="${0:A:h:h}"
cd "$root"

echo
echo "Jarvis installer (macOS, beta)"
echo "  Folder: $root"

if [[ "$(uname -m)" != "arm64" ]]; then
  echo "Jarvis on macOS needs an Apple Silicon Mac (M1 or newer). Intel Macs are not supported yet." >&2
  exit 1
fi
[[ -f pyproject.toml ]] || { echo "pyproject.toml is missing: run this from the unzipped Jarvis bundle." >&2; exit 1; }
[[ -f ui/dist/index.html ]] || { echo "The display files (ui/dist) are missing. Download the release bundle, or run ./setup-macos.sh to build them." >&2; exit 1; }

export PATH="$HOME/.local/bin:$PATH"
if ! command -v uv >/dev/null 2>&1; then
  echo "  Jarvis needs \"uv\" (a small tool from astral.sh that manages Python). It is not installed yet."
  if [[ -z "$unattended" ]]; then
    read "answer?  Download and install uv now from https://astral.sh/uv ? [Y/n] "
    [[ -z "$answer" || "$answer" == [Yy]* ]] || { echo "uv is required: https://docs.astral.sh/uv/" >&2; exit 1; }
  fi
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
  command -v uv >/dev/null 2>&1 || { echo "uv was installed but is not on PATH. Open a new Terminal window and run this again." >&2; exit 1; }
fi
echo "  uv: $(uv --version)"

echo "  Installing Python and dependencies (several minutes on the first run)..."
uv sync --locked --no-dev

launcher="$root/Jarvis.command"
cat > "$launcher" <<'EOF'
#!/bin/zsh
cd "${0:A:h}"
export PATH="$HOME/.local/bin:$PATH"
exec uv run jarvis
EOF
chmod +x "$launcher"

echo "  Checking what works on this Mac..."
uv run jarvis --doctor || true
echo
echo "Jarvis is installed. Start it by double-clicking Jarvis.command in this folder, or run:  uv run jarvis"
echo "First run: macOS asks to allow Accessibility, Screen Recording and Microphone for Terminal."
echo "macOS support is a beta that has only been verified on a CI Mac. Details: docs/MACOS.md"
