# unreleased

## Features

- Map `.flake8`, `.pypirc` and `pip.conf` to INI syntax highlighting, see #4169 (@Harp404)
- Map `.ignore` (read by ripgrep and fd) to Git Ignore syntax highlighting, see #4168 (@Harp404)
- Map `composer.lock` and `deno.lock` to JSON syntax highlighting, see #4179 (@shreyanshj10)

## Bugfixes

- Track blink (SGR 5 / 25), conceal (SGR 8 / 28), and overline (SGR 53 / 55) in the ANSI style tracker so they are re-emitted like bold, dim, italic, and underline, and are no longer dropped after the first wrapped line when displaying ANSI input, see #4184 (@waw666waw666)
- Reject an unknown `--map-syntax` target when the output is not highlighted, instead of silently ignoring it and exiting 0. Closes #4120, see #4166 (@Fleeting-Starfall)
- Keep backslashes in the config file and `BAT_OPTS` on Windows, so `--pager=C:\tools\less.exe` is found instead of becoming `C:toolsless.exe`, see #4164 (@GuangminJu)
- Respect `NO_COLOR` in `--help`, and don't color the binary content warning when colors are disabled, see #4182 (@imeerkhurram)
- Only use 24-bit colors in `--help` when `COLORTERM` is `truecolor` or `24bit`, like regular file output, see #4190 (@AresWei)
- Highlight the right lines for `--highlight-line` ranges that count from the end of the file (`-N:`, `:-N`), see #4199 (@konaito)
- Only color the `[bat error]` and `[bat warning]` prefixes when stderr is a terminal. Closes #4194, see #4195 (@konaito)

## Other

- Avoid copying the buffered prefix when identifying input content, see #4214 (@gibkim)
- Cancel superseded PR runs, see #4191 (@niteshb3495)
- CI: pin GitHub Actions to commit SHAs and declare workflow permissions, see #3881 (@Totara-thib)
- Speed up builtin syntax mapping with compile-time fast matchers/prefilters and lazily deserialize integrated themes, see #4165 (@alexander-src)
- CI: add Plumber workflow security check, see #3882 (@Totara-thib)
- CI: pin Linux GNU `cross` images in `Cross.toml` to preserve older glibc compatibility. Closes #4212, see #4213 (@ShianMike)

## Syntaxes

## Themes

## `bat` as a library

# v0.27.0

## Features

- Map `.yamllint`, `.prettierrc` and `.eslintrc` to YAML syntax highlighting, see #4156 (@yusufemreboyraz)
- Map `.clang-tidy` to YAML syntax highlighting, see #4150 (@yusufemreboyraz)
- Automatically build the syntax/theme cache on first run when custom themes or syntaxes are present but no cache exists yet, so newly installed dotfiles work without a manual `bat cache --build`. Use `--no-custom-assets` to opt out. Closes #4017, see #4038 (@mmustafasenoglu)
- Add `-b` / `--number-nonblank` flag to only number non-blank lines, for `cat -b` compatibility. Closes #3856, see #3857 (@MeGaurav4)
- Add a `--sanitize=<auto|always|never>` flag for safe display of untrusted input. It substitutes terminal-active control bytes (escape, cursor moves, charset switches, beep, etc.) and Unicode bidi / zero-width formatting characters with the Unicode replacement character (U+FFFD). Mitigates Trojan-Source-style spoofing (CVE-2021-42574). See #3729 (@curious-rabbit)
- Map justfile, Justfile, .justfile, and *.justfile to Makefile syntax highlighting, see #3623 (@zachvalenta)
- Map `.kube/config` to YAML syntax highlighting, see #3911 (@logarithmone1128)
- Preserve `--diff` change markers and snip separators when `--plain` is set. Closes #3630, see #3643 (@mvanhorn)
- Added support for `hidden_file_extensions` from `.sublime-syntax` files, see #3613 (@Matei02355)
- Add word wrapping mode via `--wrap=word`, see #3597 (@veeceey)
- Support configuring `--terminal-width` via `BAT_WIDTH`, see #3679 (@officialasishkumar)
- Implement `--unbuffered` mode for streaming input, allowing partial lines to display immediately (e.g. `tail -f | bat -u`). Closes #3555, see #3583 (@mainnebula)
- Added an initial `flake.nix` for a ready made development environment; see #3578 (@vorburger)
- Add `--quiet-empty` (`-E`) flag to suppress output when input is empty. Closes #1936, see #3563 (@NORMAL-EX