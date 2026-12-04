# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.6.0] - 2026-12-04

### Added

- `outdated` and `upgrade` commands now report outdated casks with brew's rules: a cask is outdated when its version differs from the catalog's, `:latest` casks never are, and casks that update themselves are left out unless `--greedy`/`-g` is passed or the cask is named; `list` and `info` now mark such casks `Auto-Updates`
- Casks now install natively, with any cask brewery can't handle falling back to `brew` individually with the reason logged; native installs cover apps, suites, fonts, Quick Look plugins, prefpanes, screen savers and every other `~/Library` artifact, binaries, manpages, completions (including those generated from the cask's own executable), keyboard layouts, command wrappers, generated scripts, pkgs and installer scripts. `depends_on formula` and `depends_on cask` are installed first
- Native cask installs also handle `dmg`, `zip`, `tar`, flat `pkg`/`xar`, naked and nested containers, git-checkout font casks, downloads that need a `POST`, a cask's `preflight`/`postflight` steps, and language variants chosen from `--language` or `AppleLanguages`; an `installer manual` cask's instructions are printed after the summary
- Casks now uninstall natively, and `uninstall --zap` also removes a cask's settings, caches and other files; quitting and signalling apps, removing `launchctl` jobs, login items, pkg receipts and kexts, running uninstall scripts and steps, and deleting or trashing files all run without `brew`; only a cask with no install receipt, or with Ruby `uninstall_preflight`/`uninstall_postflight` blocks, falls back to `brew`
- A native cask uninstall that fails partway is reported as stopped and keeps its receipt, so running it again finishes the job; `uninstall --force` carries on past a failing step and passes `--force` on to `brew`
- Casks now upgrade natively; an app whose signer hasn't changed keeps its Gatekeeper approval, and any app the upgrade quit is reopened; a failed upgrade restores the old version before falling back to `brew`
- `sudo` prompts during `install`, `upgrade` and `uninstall`, from brewery or `brew`, are answered through brewery, which pauses the live display around the prompt; when root will be needed the password is asked for once up front and reused by `brew`; `HOMEBREW_NO_SUDO` refuses anything that needs root
- `HOMEBREW_CASK_OPTS` is honoured, including directory overrides, `--no-binaries`, `--require-sha` and `--language`
- Casks are installed into a Caskroom compatible with `brew`, so `brew` can still list, upgrade and uninstall anything brewery installed

### Changed

- `install` without `--formula`/`--cask` now checks the catalog, so a name that is only a cask installs the cask rather than being tried as a formula
- Formulae and casks install and upgrade together in one display; casks handed to `brew` run up to eight at a time, each in its own row, and a failed `brew` run shows its last error line
- Cask downloads run concurrently, and each cask is installed as soon as its download finishes; on APFS the download is cloned into place rather than copied, so a large app no longer takes twice its size on disk while it installs
- Uninstalling a pinned formula or cask is refused, with a note naming the `unpin` command
- A cask brewery's catalog doesn't know, such as one from a third-party tap, is handed to `brew` rather than rejected
- A cask Mac can't run, such as one that needs a newer macOS, now fails with a reason naming the dependency chain, rather than being handed to `brew` to fail; an upgrade it blocks leaves the old version installed

### Fixed

- `brew`'s `sudo` prompt is no longer hidden behind the live display
- Cancelling an install while a formula is being poured now finishes its post-install and linking first, rather than leaving it half-installed
- An error from one of several concurrent installs or upgrades now exits with that error's message and code, rather than a generic failure
- A cask that another brewery or `brew` process is working on is now reported as locked, rather than counted as up to date; the cask lock uses the same format as `brew`'s
- A cask artifact that can't be installed because something else is in its place now names it

### Security

- Cask downloads stay quarantined, so Gatekeeper still checks every newly installed app; a cask whose quarantine can't be set falls back to `brew` rather than being installed unquarantined
- `brotli` is pinned to >=1.2.1 for CVE-2026-111497

## [0.5.0] - 2026-10-25

### Changed

- **Breaking:** `--kind` is replaced by the mutually exclusive `--formula`/`-f` and `--cask`/`-c` flags on `install`, `uninstall`, `upgrade`, `list` and `info`, matching brew; `list -k` is dropped
- Installing a large dependency tree is around five times faster: relocation reads each file directly rather than memory-mapping it, which on macOS stalled every other formula's extraction and linking
- Bottles extract in about half the time, by deciding that a tar member stays inside the staging directory from its name rather than by resolving every member against the filesystem
- Formulae that ship thousands of individual files link around four times faster due to reduced object allocations
- Mach-O install names are rewritten natively instead of by spawning `install_name_tool` subprocesses, cutting the relocation step time of an install on binary-heavy formulae; `install_name_tool` is still used where a rewritten path no longer fits its load command, and `BREWERY_NO_NATIVE_MACHO=1` forces every binary through it
- An install that collides with a concurrent `brew` or brewery process now reports the conflict after a single lock timeout instead of one timeout per formula waiting behind it
- A binary that already lists the relocated search path no longer fails to install; the duplicate `LC_RPATH` entry is harmless to the dynamic loader, where `install_name_tool` rejected it outright
- Install timestamps in the table view are shown as `YYYY-MM-DD HH:MM` local time instead of a full ISO-8601 string
- Upgrading a formula by name when it is already up to date now reports it as up to date instead of reinstalling it, matching the way a bulk upgrade already treated it
- A package revision is shown the way Homebrew shows it, so the displayed version now matches the keg directory name
- A formula with no bottle for this platform now fails immediately with a command hint (`brew install --build-from-source <name>`), instead of being handed to `brew` only to fail there; its dependents are reported as skipped
- Every package in an install now gets its own progress row, including ones handed to `brew` and ones skipped or left unbottled, rather than being passed over without being shown

### Fixed

- Versions are now compared by Homebrew's own ordering rather than tested for inequality, which prevents formulae whose installed version is newer than the catalog's being erroneously marked as outdated
- A formula built from `HEAD` whose install receipt has gone missing is no longer reported as outdated and overwritten, the `HEAD` build is recognised from the keg name and ranks above every released version
- Formulae that ship default config (`etc` and `var` files) are copied into the prefix as real files, instead of being left in the keg and never appearing
- An edited config is never overwritten; the new default is added beside it as `<name>.default`, while a config left untouched since an earlier version is updated in place
- Post-install steps run again for the formulae that define them; they had stopped firing entirely after Homebrew moved the flag brewery was reading
- The link plan is now built under the same lock that applies it, so a peer can no longer replace a directory while the plan is still reading it
- A formula shipping the same file under two names no longer intermittently fails to install with a permission error, and both names keep the permissions the bottle shipped instead of one being left writable
- The keg size cache is merged rather than rebuilt, so partial/failed commands no longer empty it and leave the next command measuring every keg again; it is also written atomically, so a concurrent refresh cannot catch it half-written
- Install, upgrade, uninstall, link/unlink and cleanup now take Homebrew's own per-formula lock, so brewery and a concurrent `brew` no longer modify the same formula at the same time; a formula another process is holding is reported rather than waited on
- Changes to shared prefix directories are serialised across brewery processes, so a background cleanup or a second brewery run can no longer interleave with linking
- Two formulae installing at once that both provide the same file are now reported as a conflict instead of one silently overwriting the other's link; the formula that loses the race leaves the prefix untouched and falls back to `brew link`
- A bottle containing a hard link to a file it does not ship is now reported as a failed extraction instead of aborting the install with a traceback
- A corrupt or older-schema installed-records cache now rebuilds itself instead of failing the command
- An unexpected error installing one formula no longer discards the whole install report, and no longer lets worker threads keep writing to the Cellar after the command has returned
- A formula that fell back to `brew` successfully is no longer reported as an error
- The bottle cache directory is created before it is probed, so a first run with no existing Homebrew cache works
- A bottle download that pauses for a few seconds on a slow or congested connection is no longer abandoned and handed to `brew` to start over
- A failed upgrade is no longer reported as up to date; each failure now gives its reason, including a failed dependency named as the reason its dependents were skipped
- Cancelling a run now stops every `brew` process it started, giving each a short grace period to release its lock and clean up its partial keg before it is force-killed

### Security

- Bottle downloads are capped, so a response that overruns its advertised length is aborted rather than filling the disk before the checksum is verified
- Bottle extraction is capped on total size and member count, rejecting a decompression bomb before anything is written
- A bottle can no longer write outside the keg through a symlink it ships itself, and a bottle whose top-level entry is a symlink is rejected rather than followed into the Cellar

## [0.4.0] - 2026-07-21

### Added

- Linux support: bottle selection and install at the default `/home/linuxbrew/.linuxbrew` prefix, ELF dynamic-linkage relocation via `patchelf` for non-default prefixes, and a systemd user-timer background daemon
- Cache and log directories honour `$XDG_CACHE_HOME`/`$XDG_STATE_HOME` on Linux
- Missing external tools (`patchelf`, `install_name_tool`, `codesign`, `systemctl`) now report an actionable error instead of a traceback

## [0.3.0] - 2026-07-19

### Added

- Native install pipeline, replacing shell-outs to `brew install`: SHA256-verified content-addressed bottle downloads, archive extraction with format detection and security filtering, Mach-O relocation engine brew-compatible `INSTALL_RECEIPT.json` generation, and clonefile-backed atomic Cellar placement
- Platform-aware GHCR OCI manifest selection for bottle downloads
- Brew-compatible keg linker with conflict detection pre-pass
- Native uninstall pipeline with manifest-based unlinking and blocking on dependent packages
- Native upgrade pipeline with old-keg swap, receipt inheritance, and automatic fallback to brew
- `link`/`unlink` and `pin`/`unpin` commands, with `--dry-run` support
- `cleanup` command for stale kegs, with age, count, and size-cap retention strategies; the daemon now runs a daily cleanup sweep
- `config` command and a user settings file (refresh interval, retention age)
- Live progress reporting for install and upgrade, with per-stage status glyphs and a fixed-column layout
- Compact brew-style multi-column output for `list` and `search`

### Changed

- Standardised exit codes on partial failure across multi-package commands
- Pinned packages are now honoured when upgrading by name
- Overhauled package-details rendering and pagination
- Codesigning is now batched across all rewritten Mach-O files in a keg, speeding up install relocation

### Fixed

- Aliases are resolved before install/uninstall/upgrade verification
- Catalog rows absent from a fresh full-feed download are now pruned
- Relocator resolves formula tokens and rejects unresolved placeholders; text and symlink substitution apply even when relocation is skipped
- Linker serialises shared-directory mutations under a lock, skips self-referential keg symlinks, and removes the `opt` symlink when unlinking the keg it points at
- Link/pin state changes now invalidate the package cache

## [0.2.0] - 2026-06-09

### Added

- SQLite catalog store for formula and cask metadata, populated from the Homebrew API feeds by an async fetcher
- Full-text search and catalog-only lookup for packages that are not installed
- Filesystem-derived installed-state scanner (Cellar/Caskroom), including linked/pinned detection and a reverse-dependency graph
- Keg size measurement with an mtime-keyed disk cache

### Changed

- Replaced the brew-JSON provider pipeline with a merge-on-read join of filesystem state and the catalog, removing `brew info --json` from the read path
- Converted the read pipeline from async to sync
- Daemon management switched to the modern `launchctl bootstrap`/`bootout` API

### Fixed

- `outdated` no longer misreports packages after a cache refresh

## [0.1.0] - 2026-05-31

Initial release.

### Added

- CLI for managing Homebrew packages: `list`, `search`, `info`, `install`, `uninstall`, `upgrade`, and `outdated`, with multi-package support and batch execution with concurrency control
- Auto-detection of formula vs cask in `info`
- Pagination for large package lists
- Background catalog-refresh daemon managed via launchd
- Passthrough of unknown commands to `brew`
- Package size calculation

[Unreleased]: https://github.com/rdawebb/brewery/compare/v0.6.0...HEAD
[0.6.0]: https://github.com/rdawebb/brewery/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/rdawebb/brewery/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/rdawebb/brewery/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/rdawebb/brewery/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/rdawebb/brewery/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/rdawebb/brewery/releases/tag/v0.1.0
