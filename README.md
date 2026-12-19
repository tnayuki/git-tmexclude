# git-tmexclude

Keep what git ignores out of Time Machine — but keep backing up the files that matter.

Build output, dependencies, caches and test data are gitignored because they can be made again.
Time Machine backs them up anyway, every hour: a `node_modules` reinstall or a test run that writes
a few hundred megabytes goes to the backup disk each time, and one directory nested past the path
length limit stops backups altogether.

Some gitignored files are the opposite: `.env`, `config/master.key`, `terraform.tfvars`,
`*.tfstate`. They are kept out of git precisely because they matter, and the backup is the only
other copy. `git tmexclude` excludes the first kind and leaves the second alone.

## Setup

**Nothing is protected until you say so.** Write `keep` before anything else, then look before you
exclude. A `keep` added later takes effect on what is already excluded the next time you run
`git tmexclude` yourself (the hook only adds).

1. Install:

   ```sh
   brew install tnayuki/git-tmexclude/git-tmexclude
   ```

2. Say what must stay backed up, in `~/.gitconfig` (a starting point — adjust it to what you have):

   ```gitconfig
   [tmexclude]
   	# secrets and state kept out of git on purpose
   	keep = .env*
   	keep = *.key
   	keep = *.pem
   	keep = *.p12
   	keep = *.jks
   	keep = *.keystore
   	keep = *.tfstate
   	keep = *.tfstate.*
   	keep = *.tfvars
   	keep = *.properties
   	keep = *credentials*
   	keep = *secret*
   	# local settings and work that git ignores
   	keep = .claude
   	keep = .vscode
   	keep = .idea
   	keep = CLAUDE.local.md
   ```

   A repository's own `.git/config` can add `keep` lines for that repository alone.

3. Read what would be excluded, and add `keep` lines until nothing on the list matters:

   ```sh
   git tmexclude --all -n
   ```

4. Then turn it on:

   ```sh
   git tmexclude --install    # from now on, after every commit, checkout, merge and rewrite
   git tmexclude --all        # once, for the repositories you already have under ~/Developer
   ```

   `--install` adds this to `~/.gitconfig`. The command is an absolute path, so a git started from
   a GUI client without Homebrew on its `PATH` still finds it, and `|| true` keeps a missing or
   broken install from failing your checkout:

   ```gitconfig
   [hook "tmexclude"]
   	event = post-checkout
   	event = post-merge
   	event = post-commit
   	event = post-rewrite
   	command = /opt/homebrew/bin/git-tmexclude --hook || true
   ```

## Usage

```sh
git tmexclude              # bring this repository in line with .gitignore and keep
git tmexclude -n           # show what would change ("exclude PATH" / "include PATH"), change nothing
git tmexclude --all [DIR]  # every repository under DIR (default ~/Developer)
git tmexclude --install    # add the hook
git tmexclude --uninstall  # remove the hook
```

## What gets excluded

Whatever git says is ignored — `git ls-files --ignored` and `git status --ignored=matching` — files
and directories alike. There is no list of names like `node_modules` or `build`: your `.gitignore`
decides.

A directory is excluded as a whole only when an ignore pattern matches the directory itself
(`build/`). When the patterns only match what is inside it (`node_modules/*`, or a `config/` that
holds nothing but an ignored `master.key`), its contents are excluded one by one instead, so a file
you add there later is still backed up, and a key inside it is still protected by `keep` below.

## What stays backed up: `tmexclude.keep`

A `keep` is a negated `.gitignore` line: think of it as `!pattern` added after your `.gitignore`.
It is written the same way — `.env*` or `*.key` match at any depth, `/.claude` or `apps/*/.env`
(with a `/`) from the top of the repository, `**` spans directories, a trailing `/` matches
directories only — and it protects what it matches and everything inside it.

It also works the way git does: git cannot re-include a file whose parent directory is excluded,
and `keep` cannot bring back something inside a directory `.gitignore` ignores as a whole. It is
checked against what `.gitignore` matches — a `node_modules`, a `build/`, an ignored `.env` or
`config/master.key` — and those are excluded or kept as they are. So a test key or a `.vscode`
inside a package in `node_modules` does not stop `node_modules` from being excluded whole, and
neither does a `terraform.tfstate` inside an ignored `.terraform/`. To keep a file inside an ignored
directory, ignore the contents instead of the directory (`.terraform/*` rather than `.terraform/`,
so each entry is matched on its own), or keep the whole directory. If the directory is already
excluded, take that off by hand once (`tmutil removeexclusion .terraform`): it is no longer what
`.gitignore` matches, so `git tmexclude` does not touch it.

There is no other exception. Another repository inside an ignored directory — a package checked out
by SwiftPM under `.build`, one fetched from git into `node_modules` — is excluded with it, as git
ignores it with it, and `--all` leaves such a repository alone. If it holds work of its own, the
same choice applies as for a file: keep the ignored directory, or ignore its contents (`vendor/*`
rather than `vendor/`) and keep the repository by its path (`vendor/lib`). In a kept place it is a repository like any other: a worktree under a kept
`.claude/worktrees` excludes what its own `.gitignore` ignores, judged by its own `keep` from its
own top.

A file with more than one hard link is left alone: the exclusion belongs to the file, not the name,
so marking an ignored `debug.log` would also exclude a `.env` it is linked to. The hook looks
inside a directory only the first time it meets it; once excluded, it is not walked again (run by
hand, `git tmexclude` looks again).

Whether a file matters is judged by its path alone. Something irreplaceable with an ordinary name —
a `logs/` of experiment results, a `renders/` of finished videos — is excluded unless you name it.
Run `git tmexclude -n` first and read the list.

## How

The exclusion is the same extended attribute `tmutil addexclusion` writes
(`com.apple.metadata:com_apple_backup_excludeItem`), set directly: `tmutil` asks `backupd`, which
during a backup can take several seconds per item. It is sticky — it moves with the file — and
`tmutil isexcluded` reports it. Symbolic links are not followed.

The hook uses git's config-based hooks (`hook.<name>.event` / `hook.<name>.command`, git 2.54), so it
runs alongside a repository's own hooks — husky or a `core.hooksPath` — instead of replacing them.
It returns at once and does the work in the background; failures go to
`~/Library/Logs/git-tmexclude.log`.

## After changing `keep`

The hook only adds exclusions: it looks at what is not excluded yet, so it stays quick. A name added
to `keep` therefore does not free what is already excluded until you run it yourself:

```sh
git tmexclude --all -n   # read what would change
git tmexclude --all
```

Run by hand, `git tmexclude` makes the plan from the rules alone, as if nothing were excluded yet,
and brings what git ignores in line with it: it excludes what the plan names and takes the exclusion
off everything else git ignores — something `keep` now protects, or a file inside a directory that is
now excluded whole (so the exclusion does not stay with the file if it is moved out). It looks inside
directories it has already excluded, so it is slower than the hook. It walks with directory file
descriptors, so a tree nested past the 1024-byte path limit is no obstacle.

It never touches a path git does not ignore, so an exclusion you set by hand with `tmutil` on a
tracked file stays — with one exception: a hard link. The exclusion belongs to the file, not the name, so
when an ignored name of a file is protected by `keep`, its exclusion comes off for every name of it;
what `keep` names is backed up first. An ignored hard link that `keep` does not name keeps its
exclusion. The flip side: when you take a line out of `.gitignore`, what it excluded stays
excluded — undo that by hand with `tmutil removeexclusion PATH`.

## Requirements

macOS, and the `git` and `python3` of the Xcode Command Line Tools. Nothing else: the script uses
only Python's standard library. The hook needs a git that runs hooks written in git config
(`hook.<name>.event`); `--install` checks, and refuses on an older one.

## Test

```sh
zsh test.sh
```

It builds a throwaway repository under this directory — not in `/tmp`, which Time Machine never
backs up, so every path there reports as excluded — and checks the result through a real commit
hook.
