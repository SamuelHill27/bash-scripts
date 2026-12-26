# CLAUDE.md

Personal scripts that live in `~/bin` and are pushed to GitHub. Treat everything
committed here as public, including comments, help text, examples, test files,
logs and commit messages.

## Never commit personal or security-sensitive information

Before writing a file or committing, make sure none of this goes in:

- **Personal media**: real photos, videos or audio, even as test samples. Phone
  photos carry GPS coordinates in their metadata. Test files belong in the
  gitignored `*-test/` folders.
- **Device identifiers**: serial numbers, IMEIs, MAC addresses, and MTP/USB mount
  names such as `/run/user/.../gvfs/mtp:host=...` (they contain the serial). Match
  them with a wildcard or read them from config.
- **Network details**: Wi-Fi network names (SSIDs), the ISP, IP addresses other
  than localhost, and home machine hostnames.
- **Credentials**: passwords, API keys, tokens, cookies, private keys. Read them
  from a gitignored config file or an environment variable.
- **Personal identity**: email addresses, real names, phone numbers, addresses,
  and lists of accounts or sites used.
- **Details of personal collections**: the music library's folder and playlist
  names, the songs and artists in it, and the apps used with it. Keep them in the
  library's own files (`~/Music/Songs/.cleanup/songrules.py` for `tagsong.py`),
  and use made-up examples (`"Joe Example"`) in comments and prompts.
- **Hardcoded home paths**: use `$HOME` / `os.path.expanduser("~")` instead of
  `/home/<user>`, and `$(id -u)` instead of a fixed `/run/user/1000`.
- **Generated files**: `*.log`, `__pycache__/` and other output, which tends to
  contain all of the above.

Machine-specific values go in gitignored files (`config.ini`,
`~/.config/<script>/`), with only a `.example` file of placeholders committed.

## Before committing

- Read `git diff --cached` for anything in the list above.
- Don't add photos or other media at all. Check any other new binary file with
  `exiftool` first.
- Commits should use the GitHub noreply email, not a personal address.
- If something sensitive is already in history, a new commit that deletes it is
  not enough: tell the user, because it needs a history rewrite and force-push.

## Security in scripts

- Run subprocesses with argument lists, never `shell=True`; quote shell variables.
- Don't add new code that installs or upgrades packages automatically at runtime.
- Use `$XDG_RUNTIME_DIR` or `mktemp` for temporary files, not fixed names in `/tmp`.
- Download only over HTTPS, and never extract archive members to paths taken
  from the archive without checking them.
