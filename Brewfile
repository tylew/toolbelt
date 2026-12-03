# Brewfile — privilege-free deps: formulae + user-level casks (fonts install to
# ~/Library/Fonts, no admin). Install with `brew bundle` or `./install.sh --deps`.
# GUI app casks that need admin (/Applications) live in Brewfile.admin.
# See configs/README.md for what the shell tools replace/provide.

# ── Shell tools ──
brew "eza"                    # modern ls
brew "bat"                    # modern cat
brew "fd"                     # modern find (also backs fzf + yazi search)
brew "ripgrep"                # fast grep (rg)
brew "zoxide"                 # smarter cd
brew "yazi"                   # terminal file manager
brew "fzf"                    # fuzzy finder
brew "starship"               # prompt
brew "atuin"                  # sqlite-backed shell history + fuzzy search
brew "tmux"                   # terminal multiplexer (config in configs/tmux.conf)
brew "herdr"                  # agent multiplexer for AI coding agents (herdr.dev; Claude skill in skills/herdr)
brew "zsh-autosuggestions"    # fish-like autosuggestions
brew "zsh-syntax-highlighting" # command syntax highlighting

# ── yazi preview deps ──
brew "poppler"                # PDF previews in yazi
brew "ffmpeg"                 # video thumbnails/previews in yazi

# ── CLI ──
brew "gh"                     # GitHub CLI
brew "fnm"                    # fast Node version manager
brew "jq"                     # JSON processor
brew "yq"                     # YAML/XML/TOML processor
brew "trash"                  # safe rm → macOS Trash

# ── Fonts (user-level cask: installs to ~/Library/Fonts, no admin) ──
cask "font-meslo-lg-nerd-font" # Nerd Font for terminal/starship glyphs
