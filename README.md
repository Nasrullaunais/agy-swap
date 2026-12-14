# agy-swap

Manual account switcher and quota checker for Google Antigravity (`agy` CLI and T3 Code) on Linux, with experimental macOS support.

## What it does

- Saves each Antigravity account in its own folder under `~/.config/agy-swap/accounts/<id>/` with its own `antigravity-oauth-token`, `installation_id`, and `jetski_state.pbtxt`.
- Verifies `id_token_email` inside the active token file before saving a rotated token back, so one account never overwrites another.
- Stops running `agy acp` background processes for the managed T3 Code slot before swapping files, so old sessions do not keep the previous login or overwrite the active token file.
- Checks quota usage one account at a time using a persistent home folder per account (`~/.cache/agy-swap/homes/<id>/`), reusing each account's own `installation_id`.
- Supports `--json` on every command so desktop bars and widgets (DankMaterialShell, Waybar, Polybar, Quickshell, SketchyBar) can sit in front of it.

## Requirements

- Linux (tested) or macOS (experimental: `ps` and `route` fallbacks are covered by unit tests, but macOS Keychain behavior still needs verification on real macOS hardware because `agy` prefers the OS keyring when reachable)
- Python 3.9 or newer (works with macOS built-in `python3`; uses the standard library only, no third-party packages)
- Official `agy` CLI installed and in `PATH`

## Install

```bash
git clone https://github.com/Nasrullaunais/agy-swap.git
cd agy-swap
./install.sh
```

`install.sh` creates a symlink at `~/.local/bin/agy-swap` (set `BIN_DIR` to install to another folder). If `~/.local/bin` is not in your `PATH` (common on macOS), add this line to `~/.zshrc` (macOS) or `~/.bashrc` (Linux):

```bash
export PATH="$HOME/.local/bin:$PATH"
```

## Uninstall

```bash
rm -f ~/.local/bin/agy-swap
rm -rf ~/.cache/agy-swap
```

Saved account tokens live in `~/.config/agy-swap/`. Delete that folder only if you want to remove saved account backups too.

## Quick start

If you already signed in to Antigravity inside T3 Code, import those accounts first:

```bash
agy-swap import-t3
```

If you only use the `agy` CLI without T3 Code, skip `import-t3` and add each account directly with `agy-swap add`.

To sign in to a new account without touching your active session:

```bash
agy-swap add "Work"
```

List saved accounts (`*` marks the active one):

```bash
agy-swap list
```

Switch manually to another saved account:

```bash
agy-swap switch Work
```

Check quota usage across all saved accounts:

```bash
agy-swap usage
```

## Commands

- `agy-swap import-t3 [--json]`: imports signed-in Antigravity slots from `~/.t3/userdata/providers/antigravity/`.
- `agy-swap add [name] [--no-browser] [--activate] [--json]`: runs official `agy login` in an isolated temporary home and saves the new account.
- `agy-swap list [--json]`: prints saved accounts and cached usage state.
- `agy-swap switch <id|name|email> [--no-stop] [--json]`: saves back the outgoing account's token, stops running `agy acp` processes for the managed T3 Code slot (unless `--no-stop` is set), and atomically installs the target account's identity files.
- `agy-swap usage [--force] [--cached-only] [--max-age SECONDS] [--json]`: checks quota usage sequentially using the official `agy usage --json` command. Default `--max-age` is `600` seconds. When offline or when a background refresh fails, returns cached data with a notice.
- `agy-swap rename <id|name|email> <new-name> [--json]`: changes an account's display name.
- `agy-swap remove <id|name|email> [--force] [--json]`: removes a saved account (refuses to remove the active account without `--force`).
- `agy-swap status [--json]`: prints the target mode, T3 slot ID, active account, and running `agy acp` process count.
- `agy-swap config [--target t3|cli|both] [--slot-id ID] [--json]`: views or changes which target folders `agy-swap` manages.

## Target modes

- `t3`: manages one T3 Code Antigravity slot under `~/.t3/userdata/providers/antigravity/<sha256(slotId)>/antigravity-acp/`. Default when `~/.t3/userdata` exists.
- `cli`: manages `~/.gemini/antigravity-cli/`. Default when T3 Code is not installed.
- `both`: keeps both the T3 Code slot and `~/.gemini/antigravity-cli/` synced to the same account.

## Environment variables

- `AGY_SWAP_CONFIG_DIR`: overrides `~/.config/agy-swap`
- `AGY_SWAP_CACHE_DIR`: overrides `~/.cache/agy-swap`
- `AGY_SWAP_T3_DIR`: overrides `~/.t3/userdata`
- `AGY_SWAP_CLI_DIR`: overrides `~/.gemini/antigravity-cli`
- `AGY_SWAP_SLOT_ID`: default T3 Code provider slot ID when creating a new config (default `antigravity`)

## JSON output for widgets

`agy-swap usage --json` returns:

```json
{
  "ok": true,
  "installed": true,
  "fetchedAt": 1797241370,
  "activeId": "personal",
  "activeEmail": "you@example.com",
  "accounts": [
    {
      "id": "personal",
      "name": "Personal",
      "email": "you@example.com",
      "active": true,
      "ok": true,
      "error": "",
      "groups": [
        {
          "name": "Gemini Models",
          "shortName": "Gemini",
          "buckets": [
            {
              "id": "gemini-5h",
              "window": "5h",
              "label": "5h",
              "remainingPct": 100,
              "usedPct": 0,
              "resetTime": "2026-12-14T20:00:00Z"
            }
          ]
        }
      ]
    }
  ],
  "error": ""
}
```

`agy-swap switch <account> --json` returns:

```json
{
  "ok": true,
  "switched": true,
  "from": { "id": "personal", "name": "Personal", "email": "you@example.com" },
  "to": { "id": "work", "name": "Work", "email": "work@example.com" },
  "stoppedPids": [12345]
}
```

## How switching stays safe

1. Acquires an exclusive lock (`swap.lock`) so two switches cannot overlap.
2. Reads `id_token_email` from the active token file and saves it back only to the matching saved account folder.
3. Stops running `agy acp` processes for the managed T3 Code slot (`SIGTERM`, then `SIGKILL` after 3 seconds) so an old session cannot refresh and write its token over the new account.
4. Re-checks the outgoing token file once those processes exit.
5. Writes the target account's `antigravity-oauth-token`, `installation_id`, and `jetski_state.pbtxt` using temporary files plus atomic `os.replace`, with `0600` permissions.

## Security

`~/.config/agy-swap/accounts/` stores live sign-in tokens (`antigravity-oauth-token`) so you can switch accounts without signing in again. `agy-swap` writes token files with private `0600` permissions inside `0700` folders so other users on the machine cannot read them. Never commit `~/.config/agy-swap/` to git or share it.

## Usage note

`agy-swap` is manual only and does not auto-rotate accounts. Google's Antigravity terms prohibit pooling accounts or automating account switching to bypass limits, so use this only to switch manually between your own accounts.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT. See [LICENSE](LICENSE).
