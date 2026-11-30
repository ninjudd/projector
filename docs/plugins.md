# Install Projector

Projector is two things to install: the `project` command, and the plugin
that gives Claude Code and Codex its skills. The framework is Projector; the
command it installs is `project`. The repository, the `projector-cli`
distribution, the Python package, and the `projector@projector` host plugin
all keep the longer name.

Projector keeps one canonical skill tree under `skills/`. The Claude Code
manifest at `.claude-plugin/plugin.json` and the Codex manifest at
`.codex-plugin/plugin.json` both point to that directory. A host loads the same
instructions and supporting scripts without a generated copy or host-specific
fork.

The plugin provides `spec`, `implement`, `finish`, `review-pr`, `fix-pr`,
`review-repo`, `summarize-pr`, `artifact`, `write`, `rewrite`, `cleanup`,
`write-tests`, and `work`.
`summarize-pr` summarizes a pull request's changes as a guided review page.
Claude invokes a plugin skill as `/projector:<skill>`; Codex invokes it as
`$<skill>`.
`spec` writes a project's technical spec under `docs/projects/`, opens it as
a draft pull request, and asks you in the inbox to review the plan as GitHub
renders it. The pull request stays a draft until you answer, so the
automated review reads the plan only after you have.
`implement` builds from that plan, or from a description of a change small
enough to need no spec, such as `/projector:implement fix the typo in the
install docs`.
`review-pr` reviews a pull request's current head, by the method in
`skills/review-pr/method.md`, publishes one labeled review, and goes on to
review each head pushed after it; `review-repo` does the same for every pull
request of yours in the repository and every one that requests your review,
including pull requests opened later. `fix-pr` answers one pull request's
findings, verifying each by the same protocol, and merges the base into a
branch that conflicts with it. `fix-pr` also implements or defers each
suggestion a review lists. While it builds a change that no review has read,
such as a suggestion it implements or a change you ask for, it converts the
pull request to a draft with `project review hold`, so the pull request
never looks ready to merge while the changes are coming. Once the push that
carries them lands, it marks the pull request ready for review again with
`project review ready`. A review can also list follow-ups, work outside the
change such as a bug already present at the base, which `fix-pr` leaves
alone while the pull request is open. When you merge a pull request, it
takes its follow-ups, and any suggestion on it not yet built or deferred as
reaching beyond the change, into a follow-up pull request without asking,
keeping those that still hold up, and leaves its review and merge to you. The
reviewer settles its own
findings on every head: it resolves one it verifies fixed, reopens one resolved
too early, and keeps one whose decline does not hold, so its verdict rests on
what it checked rather than on who clicked resolve. On another author's pull
request, a thread its author resolves stays resolved: that is the owner's
decision, and the reviewer does not reopen it. In a repository with a
Projector site, `review-pr` then runs `summarize-pr` on every pull request it
reviews and links the summary from its review;
`project config set review.summarize false` turns that off. All three of
`implement`, `review-pr`, and `fix-pr` share the code guidelines in
`skills/guidelines.md`, so the rules one follows are the rules the others
review and fix against. Every skill that writes prose a person reads, such
as a plan, a review, a summary, a pull request body, or a comment or
docstring in the code it changes, follows the writing guide in
`skills/writing.md`. The code guidelines make that guide a rule for
comments, so a review flags a comment that breaks it, such as one that
recounts the change's history. `write` applies the same guide to any other
prose. That includes what you ask for, such as
`/projector:write a README section on the site`, and what an agent writes on
its own, such as a reply to a review comment or an issue it opens.
`rewrite` revises text that already exists, such as a file, a pull request
description, a comment, or a Slack message, and writes the result back where
the text lives when it can, such as
`/projector:rewrite the install section of the README`. Every skill that
plans, writes, judges, or accepts a test follows the testing guide in
`skills/testing.md`, which asks each test to name the bug it catches: `spec`
in its acceptance criteria, `implement` and `fix-pr` in the tests they write,
`review-pr` in its written-rules pass, and `finish` in the evidence it
accepts. `write-tests` applies the same guide to tests you ask for, such as
`/projector:write-tests audit tests/test_site.py`. The core workflows use the
local CLI and do not require MCP.

A session keeps fixing and reviewing pull requests through subscriptions,
so there is no loop for you to start. When `implement`, `spec`, or `fix-pr`
opens or pushes to a pull request, it runs `project watch add` to subscribe
the session to fix it, every layer of a stack included. `review-pr`
subscribes the session to review the pull request it reviews, and
`review-repo` subscribes it to review the repository. In Claude Code,
Projector's mod also subscribes the session to fix each pull request that a
`git push`, `gh pr create`, or `gh stack submit`, `push`, `sync`, or `link`
command in the session opened or pushed to, inside a skill or not. A subagent's commands carry its session's
id, so a pull request that a subagent opens subscribes the session it
belongs to. One background process per machine, the watch daemon, polls
every subscribed pull request and sends each finding, conflict, CI failure,
and new head to one session, as a line that ends with what to do:

```text
CONFLICT acme/app#12 conflicts with main — run fix-pr on acme/app#12 in subagent fix-12
```

The session runs `fix-pr` or `review-pr` on it, in one subagent for each
pull request, and one for each stack. In Claude Code, the mod delivers the
lines as a prompt. In a local Codex session with trusted Projector hooks,
the daemon queues them as prompts through `codex queue --resume`.
On a host without automatic delivery, `project watch stream` prints them,
and a skill starts it under the host's monitor facility when
`project watch add` says that nothing delivers the session's events. Any
`project watch` command starts the daemon, which exits a few minutes after
the last session goes away, so you never start or stop it yourself. The
session that writes a pull request does not review it unless you ask, so
run `review-repo` or `review-pr` in a session to review it. The writing
session opens the pull request as a draft and marks it ready for review
with `project review ready` once its work is done. A review that signs off
the current head labels the pull request `clean`. To keep pushes from
subscribing a session, run
`project config set watch.auto_start false --user`, or leave out `--user` to
change only the current repository. [The CLI guide](cli.md) describes the
`project watch` commands.

To leave a session working while you are away, run `/projector:work`, or
name the work, as in `/projector:work finish the retry plan`. The session
then makes each decision that has a reasonable answer itself, and posts the
ones you must review to your inbox with the answer it recommends, building
on that answer where it is safe to change later. It marks each pull request
ready for review once its work on it is done, rather than holding every
pull request in draft until the end, and runs `fix-pr` on each one as its
review work arrives, without asking you first. It stops only when the work
is done or waits on you, and reports each pull request, each decision a
reviewer would want to know about, and each item waiting in your inbox.
Every other rule still holds: it opens pull requests and never merges them,
and it asks before an action that is hard to undo.

A permission prompt left open stops such a session until you come back. In
Claude Code, entering a worktree by a `path` that holds no checkout yet
raises one, as happens when the agent creates the worktree with
`git worktree add` in the same step. Projector's mod refuses that
`EnterWorktree` call at once and tells the agent to create the worktree by
`name` instead, so the session keeps going without the prompt.

When you are done with a session, run `/projector:cleanup` before you shut
it down. It checks each thing you asked the session for against evidence
that it was delivered, such as a pull request URL, and looks for work left
over: uncommitted or unpushed changes, open review findings, a pull request
held in draft while a change is built, a plan whose status is stale, or a
promise to do something later. For each gap, it
asks whether to do the work now, open an issue for it, or leave it. Then it
stops the session's subagents and background commands, finishes its
reviews, removes its subscriptions, withdraws its open inbox items, and
removes the worktrees, branches, and stash entries it made. Your request to
clean up is the go-ahead, so it removes a worktree or branch without asking
once it has checked that every commit on it is on a remote or in a merged
pull request. It keeps any change that exists nowhere else unless you say
to discard it. Last, it
checks that nothing is left and says that you can shut the session down.
Pull requests that wait for your review or merge stay open, and no session
fixes their findings until you run `fix-pr` on them again.

When dependent work needs more than one pull request to stay reviewable,
`implement` opens it as a stack that GitHub records, using the `gh stack`
GitHub CLI extension, and `fix-pr` carries a fix on a lower layer up through
the layers above it right away. Every layer stays on the current head of the
layer below it, so you can merge the whole stack, or any number of layers
from the bottom up, in one step from GitHub, and `fix-pr` reports which of
them are ready to merge together. The extension is optional. Without it, or
in a repository that does not have stacks enabled, `implement` chains the
pull requests by base branch and tells you once, and `fix-pr` finds a
stack's layers from those base branches. Install it with
`gh extension install github/gh-stack` to get real stacks.

GitHub's own `gh-stack` skill teaches an agent the extension's commands.
Projector does not copy it. Both hosts' Projector marketplaces serve a
`gh-stack` plugin that holds upstream's skill from
[`github/gh-stack`](https://github.com/github/gh-stack) unmodified. In
Claude Code, the `projector` plugin depends on it, so installing `projector`
installs it too, and you invoke it as `/gh-stack:gh-stack`. Codex has no
plugin dependencies, so there you add it as a plugin of its own, as
[Install for Codex](#install-for-codex) shows; Codex lists it as
`gh-stack:gh-stack`. Where upstream's skill and Projector's workflow
differ, `implement` says which rules win, such as drafting every layer and
never merging. Projector's skills work without upstream's skill, because
they name the `gh stack` commands they run.

Both marketplace entries, in `.claude-plugin/marketplace.json` and
`.agents/plugins/marketplace.json`, pin upstream to one tag, its commit, and
the matching `version`, so a newer upstream skill reaches you only when a
Projector release moves all three in both files. A packaging test fails when
the two entries disagree.

## Install with one command

The installer at projector.bot installs the CLI from the newest release and
the plugin for each host you have, without git:

```sh
curl -fsSL https://projector.bot/install.sh | bash
curl -fsSL https://projector.bot/install.sh | bash -s -- status
```

It takes the same targets as `./install.sh` below. Without a checkout it
installs the CLI with `pipx` from the source archive of `PROJECTOR_REF`
(default `v0`, which every release moves), or, without `pipx`, into a virtual
environment under `~/.local/share/projector` with `project` linked into
`~/.local/bin`. It adds the `PROJECTOR_REPO` marketplace (default
`ninjudd/projector`) to each host. Set `PROJECTOR_REF` to install a
particular release, such as `v0.5.7`, and `PROJECTOR_REPO` to install from a
fork.

`status` compares the installed versions with the release's: `cli-` rows for
the command, `plugin-` rows for each host's `projector` plugin, and a `hooks`
or `hooks-absent` row for Codex's `projector-hooks` plugin. A `plugin-ahead`
row means that a host installed a plugin newer than the release. Each host's
marketplace follows the default branch, which carries a new version a few
minutes before its release is published, so run the installer again once the
release is out.

projector.bot serves `install.sh` from the `v0` tag, which every release
moves, and caches it for a few minutes, so just after a release it can serve
the one before. `project upgrade` avoids that cache: it runs `install.sh` from
the newest release's own tag, such as `v0.9.0`, and then checks what it
installed against that release. If newer plugins are the only mismatch,
it waits and retries automatically unless you set `PROJECTOR_REF` (see
[the CLI guide](cli.md#upgrade)). Every `project` command also warns on stderr
when a newer release is out (see
[Know when a release is out](cli.md#know-when-a-release-is-out)).

The installer also installs or moves the `gh-stack` plugin on each host,
since `claude plugin update` neither installs a dependency a plugin newly
declares nor moves one already installed. A marketplace that does not serve
`gh-stack` yet leaves Projector installed and prints a `gh-stack` warning.
The `all` target, the default, also installs the `gh stack` extension with
`gh extension install github/gh-stack` when `gh` is installed and the
extension is not, and runs `gh extension upgrade stack` when the installed
extension is older than the release the marketplace pins. It leaves an
extension that provides `gh stack` from another owner alone, prints a
`skipped` row when `gh` is missing, and never fails the install over the
extension. `status` adds a `stack-` row comparing the extension with the
pin.

When the installer changes the version of a Claude Code plugin, Projector
or `gh-stack`, it prints a `reload` row. Claude Code itself says to
restart, but a session that is already open loads the new version when you
run `/reload-plugins` in it.

## Install only the CLI

`pipx` installs an isolated `project` from the newest release's source
archive. It needs Python 3.11 or newer:

```sh
pipx install https://github.com/ninjudd/projector/archive/v0.tar.gz
project help
```

## Install for Claude Code

Add the Projector marketplace and install its plugin at user scope:

```sh
claude plugin marketplace add ninjudd/projector --scope user
claude plugin install projector@projector --scope user
```

The install also installs the `gh-stack` plugin that `projector` depends on.
Invoke a skill with the plugin namespace, for example:

```text
/projector:spec a safer deploy workflow
```

To update by hand, refresh the marketplace and update both plugins.
`claude plugin update projector@projector` moves only Projector, and
Projector fails to load while `gh-stack` is missing, so install `gh-stack`
when you do not have it yet:

```sh
claude plugin marketplace update projector
claude plugin update projector@projector
claude plugin install gh-stack@projector --scope user   # when it is missing
claude plugin update gh-stack@projector
```

Validate a checkout before publishing it:

```sh
claude plugin validate .
claude plugin validate skills
claude plugin test .
hooks/typecheck.sh
```

`hooks/typecheck.sh` type-checks the hooks module against the declarations
Claude Code writes to `.claude-plugin/types/` when an interactive session
loads the checkout with `claude --plugin-dir .`. Start that session once, and
run `npm ci` in `site/`, before the first check, as
[Validate a change](develop.md#validate-a-change) describes. A linked
worktree that has no declarations or no `tsc` of its own uses the main
checkout's.

### See your session's pull requests in Projector's panel

In Claude Code, the plugin also ships a mod, the hooks module in `hooks/`,
which lists the open pull requests your session fixes or reviews in the
panel above the prompt, one line each. Run `/projector` to show or hide the
panel. It also appears when the session subscribes to a pull request it had
not subscribed to before.

```text
  /projector                            1 pull request · 1 review request  12s   [-]
   #267 ready List a loop's open pull requests above the Claude Code prompt 2h

   #258 findings grace Name the reviewed head in a rev… reviewing · passing 5m
        reviewer · sig-head · +84 −1 in 5 files · checks passing · reviewing
        7: Discuss  8: Dismiss
        open in github
        open in vercel
        open in projector
        - src/review.py 1 finding
          :412 · ada · P2 · The signature names the base, not the head
        + docs/cli.md 1 finding
                                                           ctrl+x tab to focus
```

Each line is the pull request's number, its state, its author when someone
else wrote it, and the title. The number is `#267` when the panel lists one
repository, and otherwise carries the repository's name, as `app#267`. Once
any two repositories share a name, every number carries its repository in
full, as `acme/app#267`. These lines name repositories in lowercase, because
GitHub ignores their case, so a repository you subscribed to as `Acme/App`
shows as `acme/app`. The number is in the default text color. While the pull
request is a draft, which means its author is still working on it, the
number and the state are both in italic. The state is the first of these
that applies. Red means the branch itself cannot merge, and yellow means a
review wants something:

- **`conflict`**, in red, while the branch conflicts with its base.
- **`failing`**, in red, while the head's checks fail. The panel leaves out
  the `projector/review` status a review posts, as the drawer's checks do.
  A review fails that status when it finds something, which the row already
  shows as `changes` or `findings`. It also leaves out a failed check run of
  a cancelled workflow run, as a newer run in the same concurrency group
  cancels it, such as one a review's label starts, when the check started
  at or after the cancel. Only a job that runs `if: always()` to gather the
  others starts then. A check that started before the cancel failed on its
  own, so the panel leaves it out only once a newer run of the same
  workflow tests the code again, by still running or by running a check of
  the same name rather than skipping or cancelling it.
- **`changes`**, in yellow, while a review requests changes.
- **`findings`**, in yellow, while review threads are unresolved. Each
  unresolved thread is a finding, whether a review or a person opened it.
- **`reviewing`**, in orange, while the pull request carries the
  `reviewing` label, which `project review setup` adds when a review starts.
- **`clean`**, in green, while it carries the `clean` label, which
  `project review publish` adds once a review signs off the current head,
  and `project review run` puts back on a signed-off head it refuses to
  review again.
- **`draft`**, in the default text color, while it is a draft.
- **`ready`**, in light blue, while it is ready for review and carries
  neither label. That covers a pull request no review has read yet, and also
  one whose `clean` label a push removed.

So a held draft, which keeps its `clean` label while a change is built,
reads as an italic number beside an italic green `clean`. The panel reads the
draft state and the labels with the rest of the line, from the watch
daemon's query of the pull request.

Notes follow the title and name every other state that applies, in the
order above and each in its color: `failing`, `changes`, `findings`,
`reviewing`, `clean`, and `draft` in italic, then `approved` in green,
`passing` in green while the head's checks pass, and last `cancelled`,
muted, while a workflow's newest run on the head was cancelled, so that
nothing has run its checks since. A check that failed in that run before
the cancel still counts, so such a head can read `failing` with a
`cancelled` note. So a signed-off pull request whose checks fail reads
`failing` with a green `clean` after its title, and a draft that conflicts
says `draft` as well as its italic number.
No note names `conflict`, which always takes the state, and no note repeats
the state. The row never counts the findings; the drawer counts each file's.
Opening a pull request's drawer leaves its row as it was, so the row reads
the same open or closed. The drawer's facts line gives the checks in full,
such as `checks failing`. The ` · ` between two notes keeps
the default text color. The line ends with how long ago the pull request
last changed, in the column where the inbox's items end with their ages.
Only the title shortens on a narrow terminal. A pull request that the watch
daemon has not queried yet has a muted number and reads `loading…` in place
of its title, with no state, author, or age, until the daemon's first result
for it arrives.

Your own pull requests come first, then everyone else's, which the panel
calls review requests, each author's together and the authors in order of
login, with no line between one author's group and the next. A blank line
sets the review requests apart from yours whenever both show something,
whether rows or a collapsed line. Within each, the pull requests go by
repository, and each repository's newest first, so a pull request keeps its
place from one look to the next. The header counts the two apart,
such as `14 pull requests · 10 review requests`. The panel tells which are
yours by the operator, the account `gh` is signed in as, which it reads from
the daemon's `daemon.json`. A pull request by a deleted account, which
GitHub names no author for, is a review request. One that is still loading
counts as yours until its author is known. A pull request that the session
both fixes and reviews is listed once.

In a terminal, the panel draws on a background of its own, so a line that
moves as the panel scrolls is plainly the panel's. It is inset one column
from the terminal's edge and ends where Claude Code's `[-]`, which collapses
the panel, begins. Its header and its key hint sit one column in from the
panel's left edge, and the pull requests and items between them two columns
in from each side, so every line ends two columns short of the panel's right
edge, where the ages line up. The panel's background follows your Claude
Code theme, a step darker than the terminal so that the panel reads as a
sunken surface:

- **`dark` and `dark-daltonized`** draw on `rgb(20,20,20)`.
- **`light` and `light-daltonized`** draw on `rgb(240,240,240)`.
- **A custom theme** takes the color of the theme it builds on, the `base`
  in its file under `~/.claude/themes/`, or under `$CLAUDE_CONFIG_DIR/themes/`
  when that variable is set. A file with no `base` builds on `dark`, and a
  file the panel cannot read gives `inverseText`.
- **Any other theme**, such as `dark-ansi` or `light-ansi`, draws on its own
  `inverseText` color.

A theme you pick with `/theme` recolors the panel at once. To choose
another shade, set `panel.background`, as
[Choose the panel's color](#choose-the-panels-color) describes.

The panel's first line is its header, drawn in the `subtle` color. It starts
with `/projector`, the command that shows and hides the panel, at its left.
At its right, it counts the pull requests the panel lists, a line each, such
as `2 pull requests`, and two spaces on, it says how long ago the panel
reloaded, drawn as the rows draw their ages: in the short form, such as
`12s`, and ending in their column. A reload just now reads `0s`, as an item
posted just now does. A count of zero is left out, so a panel with nothing
to count shows `/projector` and the time alone. The rows start on the line
under the header.

The panel's last line is a key hint, also in `subtle`, at its right, so it
ends in the ages' column. While the prompt has the keyboard, it reads
`ctrl+x tab to focus`. Once the panel has the keyboard, it reads
`esc to return · enter to open`. Claude Code says nothing when Esc gives the
keyboard back, so that hint stays until you next type in the prompt or send
a prompt from it. The hint leaves the arrow keys out, because which of them
moves between lines depends on whether the panel scrolls, as
[Use the panel from the keyboard](#use-the-panel-from-the-keyboard)
describes.

Claude Desktop, VS Code, and the mobile app do not set the panel's text in a
terminal's columns, so they draw no background, no header, and no hint, and
there the panel starts with its first row.

Click a pull request's number to open a drawer under it, and click it again
to close the drawer; opening one drawer closes any other. The drawer starts
one column past the number, under the state. It names the session's
roles on the pull request: `fixer` in the terminal palette's blue,
`reviewer` in Claude's orange, or `fixer and reviewer`. `reviewer` says that
this session is subscribed to review the pull request, whether or not a
review is running, while the row's `reviewing` label says a review is
running now, in any session. Then come its
branch, in the palette's cyan, its size, its checks, and every label it
carries. The size reads as a diff stat: the insertions, such as `+84`, in
green and the deletions, such as `−12`, in red. The checks' state takes a
color of its own. It counts every check run and commit status on the head
but the `projector/review` status and the failed check runs of a cancelled
workflow run that the cancel caused or that a newer run tests again. So a
head whose only failure is a review's verdict reads `checks passing`, one
whose only check is that status shows no checks at all, and one with
nothing failing or running whose every workflow's newest run was cancelled
reads `checks cancelled`, muted. The rest, ` in 5 files` and each `·`
included, keeps the default text color. Each label is its name, as GitHub
spells it, in the label's own color, set off from the one before it by a
`·`. When that color is too close to the panel's background to read, below
a 3:1 contrast ratio, the panel mixes it toward white on a dark background
and toward black on a light one until it reaches 3:1, so a dark red stays
red but lighter, and a pale yellow turns to a darker gold. When the panel
cannot know how dark its background is, as with an ANSI theme or an
`ansi256(n)` setting, it only lightens a label too dark to read on black. A
label whose color the panel has not read yet, which a daemon cache from
before the panel read colors leaves until its next poll, is drawn in the
default text color. The labels come last on the line, so a narrow terminal
cuts them first. Below that come two actions, side by side on one line, on
the digits `7` and `8`, as [Use the panel from the
keyboard](#use-the-panel-from-the-keyboard) describes. The links to the
pull request follow, one to a line, because a terminal that cannot draw
hyperlinks, as on a remote machine, shows each link's URL after its text,
and a row of them would wrap inside a URL the terminal could then no longer
open. Then come the unresolved review threads, gathered under their files:

- **Discuss** puts the pull request's number in the prompt at the
  cursor, as `#258`, or as `owner/repo#258` in lowercase when the panel
  lists more than one repository.
- **Dismiss** asks to be sure first, because a dismissed pull request
  leaves the panel at once. It replaces the actions with
  `8: Yes, dismiss it` and `9: No, keep it`, so a stray `8` only asks.
  Press `8` again to keep the pull request out of every role the session
  holds on it, and the panel drops its line and says which roles stopped,
  such as `stopped fixing and reviewing acme/app#258`. `9`, closing the
  drawer, or opening another keeps it.
- **open in github** opens the pull request on GitHub.
- **open in vercel** opens the URL that `project preview` prints for the
  pull request: the branch's Vercel preview that Vercel's comment names,
  such as `app-git-my-branch-acme.vercel.app`, or else the head's newest
  successful Vercel build. The drawer runs the command when it opens, and
  again on each poll while it stays open, so the link appears once Vercel
  comments, follows the head's build after a push, and stays while a new
  push builds. The command reads the watch daemon's cache, so polling it
  costs GitHub nothing. [Find a pull
  request's Vercel preview](cli.md#find-a-pull-requests-vercel-preview)
  gives the whole rule.
- **open in projector** opens its Projector summary, when the pull
  request's description links one.
- **Each file with an unresolved review thread** is a line that names the
  file and counts its findings in yellow, such as `2 findings`. Every file
  starts collapsed, marked `+`, so the drawer opens as a short list. Click a
  file, or press Enter with the focus ring on it, to show its threads and
  mark it `-`, and again to hide them. A file stays open while its drawer
  does, through each poll, and starts collapsed again the next time the
  drawer opens. One open file and one collapsed file look like this:

  ```text
  - src/audio/player.ts 2 findings
    :120 · grace · P2 · A failed retry blocks other downloads from recovering
    :188 · grace · outdated · P2 · A background refresh can overwrite a newer cached file
  + docs/notes.md 1 finding
  ```

  The threads run oldest first within a file, and the files come in the
  order of each file's oldest thread.
- **Each unresolved review thread** opens the thread's first comment on
  GitHub. Its line starts with the line number the thread is on, such as
  `:120`, or `file` for a comment on the whole file. Next comes who opened
  it, then `outdated` when a later push changed the lines it is on, and
  then the first line of its first comment, cut to end at the panel's edge.
  A terminal without hyperlinks draws the thread's URL after the text. These
  are the threads the files count. GitHub folds an outdated
  thread away, and hides an older one on a long timeline behind **Load
  more**, so the link reaches a thread the pull request's page does not
  show. The threads appear once GitHub answers the drawer's own query, a
  moment after the drawer opens.

**Dismiss** runs `project watch drop` once for each role the session holds
on the pull request, as `--role fix` or `--role review`. Each writes a `!`
line to the session's subscriptions, so the daemon tells this session
nothing more about the pull request in that role. When the command fails,
the panel shows its error and keeps the line. To bring a dismissed pull
request back, run `project watch restore` with the same reference and role,
such as `project watch restore acme/app#258 --role fix`. A drawer closes
whenever its pull request leaves the panel, dismissed here, dropped from a
terminal, or merged, so the line comes back with its drawer closed.

On the main screen, which Claude Code uses under tmux and when
`CLAUDE_CODE_NO_FLICKER=0` is set, use the panel from the keyboard, as
[Use the panel from the keyboard](#use-the-panel-from-the-keyboard)
describes. The **open in github**, **open in vercel**, **open in projector**,
and thread links take no press there; the terminal opens them the way it
opens any other link.

The panel lists only this session's subscriptions. The CLI keeps them in
`sessions/<session>/subscriptions` under the daemon's folder,
`$XDG_STATE_HOME/projector/watch/`, which is
`~/.local/state/projector/watch/` by default. A session subscribes to fix a
pull request when it pushes to it or opens it, and to review one when it
runs `review-pr` on it. When the session reviews a whole repository with
`review-repo`, the panel also lists each open pull request the daemon
adopted for that subscription: one you wrote, or one that requests your
review. The daemon names them in the session's `state.json`. Another
session's subscriptions stay out of this session's panel.

The panel reads each pull request's line from the daemon's cache,
`cache/<owner>/<repo>/pulls/<number>.json`, which the daemon rewrites each
time it queries the pull request. So the list costs no GraphQL query of its
own. While the panel is shown, it reads the session's subscriptions and the
cache every 5 seconds, so a change shows within a few seconds of the
daemon's query. Every 30 seconds it also reads `panel.background` with
`project config get`. An open drawer's threads cost a point of the
account's hourly GraphQL quota, because GitHub charges for each thread's
first comment. So the panel asks for them in a `gh api graphql` call of
their own, for that one pull request, when the drawer opens, every 30
seconds while it stays open, and as soon as the panel takes the daemon's
events. Taking events runs a whole poll, so `panel.background` is read
then too. The daemon writes its cache before its events, so the panel
reloads its lines then as well. It skips the threads call when the pull
request has no unresolved thread. The skills never
depend on the panel. In Codex or a terminal, `project console` shows the
same pull requests and items for every live session, as
[Use the console](cli.md#use-the-console) describes.

#### Get the daemon's events as prompts

In Claude Code, the mod keeps the session's subscriptions alive and brings
the daemon's events into the conversation, so no watcher runs in it:

- **At the session's start**, the mod runs
  `project watch renew --deliverer mod --session <id>`, which marks the
  session live and starts the daemon when none runs.
- **Every 5 seconds**, it checks the session's `events` file. When the file
  holds events, the mod runs `project watch take --json`, which empties the
  file, and submits the events as one prompt. The prompt waits until the
  session is idle, as an inbox answer for the main loop does. Events that
  arrive while a prompt waits go together in the next one. When no event
  comes for a minute, the mod runs `renew` again, because the daemon lets a
  session lapse after 5 minutes without a renewal. When the session moves to
  a new id, as `/clear` moves it, the mod renews the new id at the next
  check, so a skill that subscribes the session there finds the mod
  delivering its events.
- **After a Bash command that runs `git push`, `gh pr create`, or
  `gh stack submit`, `push`, `sync`, or `link`**, other than a run that
  asks for its help with `--help` or `-h`, the mod passes the command's
  output to `project watch add --from-output -`. The CLI subscribes the
  session to fix each open pull request that the output shows it opened or
  pushed to, in the checkout's repository or one the output pushed to, and
  adds nothing when `watch.auto_start` is `false`. When a pipe or `--quiet`
  left the output naming none, it subscribes to the open pull request from
  the checked-out branch whose head is the checkout's `HEAD`, whichever
  branch the push named. It also asks the watch
  daemon to read each of those pull requests again right away, so the
  panel shows the push within seconds rather than at the next pass. The command's result does not
  wait for it.

Each event line names what to do, such as
`CONFLICT acme/app#12 conflicts with main — run fix-pr on acme/app#12 in subagent fix-12`,
so a session that loaded no skill can act on it. In local Codex, trusted
command hooks register the parent session, and the daemon submits batches
with `codex queue --resume`. The session acknowledges each batch before
the daemon sends another. See [Codex delivery](cli.md#deliver-events-to-codex)
for hook setup, the idle lease, recovery, and status. On a host without
automatic delivery, or in Claude Code with mods off, `project watch stream`
renews the session and prints its events instead. A stream alone does not
start an idle Codex turn.

#### Choose the panel's color

The panel takes its background from your Claude Code theme unless you set
`panel.background`. Set it in `~/.projector.toml` to use one shade in every
repository:

```sh
project config set panel.background 'rgb(30,30,40)' --user
```

`panel.background` takes these values:

- **`auto`**, the default, leaves the color to the theme, and
  `project config unset panel.background --user` returns to it.
- **A literal color** draws as written: `rgb(r,g,b)` with each number from
  0 to 255, `#rgb` or `#rrggbb`, or `ansi256(n)` with `n` from 0 to 255.
- **`sidebar`** draws the grey of Claude Code's side panel, its theme's
  `composerSidebarBackground`.
- **`black`** draws `rgb(0,0,0)`, and **`white`** draws `rgb(255,255,255)`,
  whatever the theme.

Any other value, such as another theme color's name like `inverseText`, a
misspelling like `sidebr`, or `ansi:black`, leaves the color to the theme,
and the panel says so once. `subtle` is refused too, because the panel draws
its own muted text in `subtle`, which would vanish on it. The panel reads
the setting when the session starts and each time it reloads, so a change
shows within 30 seconds, without a restart.

### Use saved artifacts in the session panel

The session panel has an **Artifacts** section for artifacts published or
explicitly attached in that session. Publishing with `--session SESSION`
adds the saved artifact to that session's context. Other sessions in the
same checkout keep their own lists. Existing repository artifacts are
available through `project artifact list`; add one to a session with:

```sh
project artifact attach cache-explorer --session SESSION
```

Attach existing artifacts you want in the session; saved versions without
a session association stay in the repository's artifact directory.

The session keeps its list and dismissals across restarts, working-directory
changes, and watch delivery cleanup after an inactive week. Artifact context
lives in durable session state under `$XDG_STATE_HOME/projector/artifacts/`
(or `~/.local/state/projector/artifacts/` when `XDG_STATE_HOME` is unset).
The panel reads local and already fetched remote versions for those
artifacts, without fetching during a refresh. Each row shows
its name and any brief description saved in `artifact.json` with that
version in Git. The description stays visible when the row's drawer is
closed. Expand a row to open, discuss, or dismiss it. The section refreshes
without restarting the session, and its count collapses or expands the list.

**Open** uses the repository's configured site for a published artifact. A
local artifact, or one whose hosting cannot be confirmed, opens in a
temporary local preview. That preview preserves relative assets, listens
only on the loopback address, and stops after 15 minutes without a request.
Opening it again starts a new preview when needed.
Claude Code's drawer also keeps a clickable URL after Open, so you can
follow it when the command cannot launch a browser. After the list shows a
new revision, press Open again to get its link.

**Discuss** fills Claude Code's prompt with the artifact's ID, saved version,
title, description, checkout, and remote, ready for you to add your question.
In `project console`, press `7` and write your question, then press Enter
to send it with that context to the selected session. The saved version
stays attached if the artifact changes while you type.

**Dismiss** hides the artifact from this session's panel. Its saved versions
and published links stay available. Other sessions that have attached it
keep their own rows.
Revising the artifact does not undo the dismissal. Restore it from the
checkout with:

```sh
project artifact restore cache-explorer --session SESSION
```

The same rows and actions appear in `project console`. You can list or
dismiss them from the shell with `project artifact panel --session SESSION`
and `project artifact dismiss cache-explorer --session SESSION`.
When a console cannot open a browser, it shows the artifact's URL. A remote
console also sends the URL to the clipboard where the terminal allows it.

### Read your inbox in Projector's panel

An agent in Claude Code asks you a question with Projector's `ask` tool,
which the model sees as `mcp__projector__ask`, tells you something that
needs no answer with the `tell` tool, `mcp__projector__tell`, and asks you to
do something only you can do, such as running a command it may not run, with
the `request` tool, `mcp__projector__request`. Either way it keeps working.
When a request's start action is done, the agent marks it ready with the
`ready` tool, `mcp__projector__ready`, or says why it could not with the
`block` tool, `mcp__projector__block`.
When an item it posted no longer needs you, such as a question your reply
settled, the agent takes it back with the `withdraw` tool,
`mcp__projector__withdraw`, by the number `ask`, `tell`, or `request`
returned. The panel's list never shows that number, which appears only in
the quote a drawer puts in your prompt, so the agent names an item to you by
what it asks, tells, or requests. When your reply shows that an item
was unclear, or you send **I don't understand** for it, the agent rewrites
it in place with the `revise` tool, `mcp__projector__revise`, keeping its
number. When you tell it you dismissed, declined, or snoozed an item by
mistake, the agent brings the item back under its number with the `restore`
tool, `mcp__projector__restore`, rather than asking again. When a message
that starts `DISCUSS` brings it your words about an item, a pull request, or
the session, the agent answers in the conversation. An agent that runs
`project inbox ask`, `tell`, `request`, `withdraw`, `revise`, or `restore`
from the shell reaches the same inbox, as
[Use the inbox](cli.md#use-the-inbox) describes.

The items are a list below the pull requests, newest first, each line
starting with `-`. An open question's line is drawn in the theme's
`permission` color, the one Claude Code gives its own permission prompts,
because an agent's question usually asks leave to do something. An open
request's line is drawn in a pastel peach, `rgb(255,190,140)`, or in a
darker orange, `rgb(180,90,40)`, on the `light` and `light-daltonized`
themes, where the peach would read fainter than a resolved item. Claude
Code's themes give no key a pastel apart from the question's color, so the
panel picks the request's color by theme, as it picks its background. An
open notice's line is drawn in the theme's mid gray, `inactive`, apart from
the `subtle` of a resolved or snoozed item, so you can tell which items want
an answer, which want work, and which want a read. A message you send with
`project inbox discuss` is drawn like a notice. Each line ends with the
pull request the item is about, as the panel labels it, and how long ago it
was posted. An item about a pull request the panel does not list names it
as the agent wrote it, such as `Acme/App#12`. The
panel appears when an item arrives or is restored, even after you hid it, and
in a terminal the header counts the open questions, the open requests, and
the open notices after the pull requests, before its time.

```text
  /projector                1 pull request · 2 questions · 1 notice  12s   [-]
   #337 Retry failed webhook deliveries with backoff                  1h

   - Force-pushed #337 to drop a stray debug file               #337  1m
   - Run project init to add the publish rule?                        2m
   - Decline the finding about the retry budget?                #337  5m
                                                     ctrl+x tab to focus
```

Click a count in the header to collapse what it counts to one line, so a
long list of pull requests or a burst of notices does not push the questions
out of view. A collapsed line starts with `+`, where an item's starts with
`-`, to say it expands. Collapsed pull requests become a line such as
`+ #15 #14 #12` in their place, listing each in the rows' order. Your pull
requests and the review requests collapse apart, each to a line of its own,
and yours always come first. With no state beside it, each number takes the
color of its row's state: red for `conflict` or `failing`, yellow for
`changes` or `findings`, orange for `reviewing`, green for `clean`, the
default text color for `draft`, and light blue for `ready`. A draft's number
is italic as well, as on its row, so a held draft that keeps its `clean`
label reads as an italic green number. A pull request that is still loading
is muted. The numbers work as tabs:
click one to open that pull request's drawer below the line, with its number
drawn inverted, and click it again to close the drawer. The pull requests
stay collapsed, and only one drawer is open at a time, so clicking another
number moves the drawer to it.
A drawer that is open when you collapse its pull requests stays open under
their line. There it starts under the first number, where on its row it
starts one column past the number. Click the `+` to expand those pull
requests, and an open drawer moves back to its row. A collapsed kind of item
becomes a line such as `+ 2 questions` at the top of the items, drawn in the
kind's color. Click the line, or the count again, to expand it. Your pull
requests, the review requests, the questions, the requests, and the notices
collapse apart from each other, and each stays collapsed, new ones included,
until you expand it. While a collapsed kind has nothing open, the header has
no count for it, so its muted items show in the list.

Click anywhere on an item to open its drawer, and click it again to close
it. On the main screen, press Enter on it from the keyboard instead. While
its drawer is open, the item has the panel to itself, so its line is the
top row, in its usual colors, with `0` in its bullet's place to close the
drawer. In a terminal, the header steps aside too, which gives the drawer
another row before the panel scrolls, and the item's line takes the
header's place as the panel's top row: its subject, then its pull request
and age at the right, with nothing drawn between them, since the panel's
background already sets the drawer apart. The drawer is indented to start
under the item's text, so its detail and the digits of its lines sit under
the item's first letter:

```text
   0: Decline the finding about the retry budget?               #337  5m   [-]

      The review asks for a retry budget per host. The loop caps retries at
      three in total, which covers the case the finding names.

      1: Decline it: the total cap already bounds retries to one host
      (recommended)
      2: Add a budget of two retries per host, and keep the total cap

      6: I don't understand
      7: Discuss  8: Dismiss  9: Snooze
                                                     ctrl+x tab to focus
```

The first option is always the agent's recommendation. Press an option by
clicking it, by Enter, or by its digit, and the panel puts the question and
that answer in your prompt, for you to send as it stands or change first.
The quote starts with the question's number in brackets, so the panel and
the agent can tell apart two questions that ask the same thing, and the
answer starts with the option's number, as the drawer shows it:

```text
[3] "Decline the finding about the retry budget?"

2: Add a budget of two retries per host, and keep the total cap
```

The drawer stays open until you send. Sending the prompt with the option's
number still under the quote answers the question with that option and
closes its drawer, so the panel shows its list again. The number is what
answers, so you can edit the option's words before you send: the panel
records the option you numbered, and your prompt carries your words to the
agent. You can also add notes on the lines below the option, and your prompt
carries them with the answer:

```text
[3] "Decline the finding about the retry budget?"

2: Add a budget of three retries per host, and keep the total cap

Log each retry, so we can tune the budget later.
```

The panel finds each quoted question whose quote ends its line, and reads
the text after the quote, up to the next quoted item or the end of the
prompt. When that text starts with one of the question's option numbers and
a colon, after any blank lines and spaces, that option answers the question,
whatever words follow on its line. The colon needs a space or the end of the
line after it, so `1:30 tomorrow` reads as a time rather than as option 1.
When you delete the number, the text answers only when it starts with one of
the question's options and the option ends its line. Either way, the lines
after it are your notes.

Anything else you send under a quoted question is a reply, not an answer:
your own words, a number the question has no option for, an option with
more text after it on its own line and no number before it, notes written
above the option, or a question back. The panel records nothing and
closes the question's drawer, and the question stays in the list. Your
prompt carries the reply to the agent, which answers what you asked and then
settles the question. It withdraws the question if your reply settles it,
revises it if your reply shows it was unclear or the choice has changed, or
leaves it open while it still needs you. A revised question keeps its place
in the list, and the panel shows its new text as soon as the agent revises
it. An option that a drawer put in your prompt before the revision answers
no question, and neither does an option you type under a quote that
**Discuss** put there before it: either one replies to the revised question.
To answer, choose again in the revised question's drawer.

Each quote speaks to one question. A quote's number in brackets picks the
question it speaks to, whatever another drawer put in your prompt. When you
delete the number, or it names no question that asks that thing, the quote
speaks by its question's text alone, as the rest of this paragraph
describes. When two open questions ask the same thing, a quote that one's
drawer put in your prompt, with an option or
alone through **Discuss**, speaks to that question: one of its options
answers it, and anything else replies to it. When both drawers put the
quote there, the one you acted in last wins, unless it put a different
option there than the one you send. When that question is
answered, dismissed, or withdrawn before you send, the quote says nothing
at all, so it never answers the other question. A quote that no drawer put
there, such as one you type, goes to the older question that offers the
option, or else replies to the older one. A prompt that answers or replies
to one of them says nothing to the other and leaves its drawer alone.

Only a prompt you send, at the terminal or through Remote Control, answers
or replies to a question. Another session's message or a notification that
quotes one does neither. Your prompt is what carries the answer or the reply
to the main loop, and when a subagent asked, the main loop also reads a note
naming it, so it can pass the answer or the reply on.

The actions follow the options after a blank line: **I don't understand**
on a line of its own, then **Discuss**, **Dismiss**, and **Snooze** side
by side on the drawer's last line. Each key is drawn in Claude Code's
accent color and its label in the default text color, which Claude Code's
own `: ` after the key always takes, so under the pointer or the focus
ring an action inverts as the key and one block after it. A question's
drawer has four actions:

- **I don't understand** puts the quoted question in the prompt with
  `I don't understand` under it, for you to say what you don't follow, as
  the paragraph after this list describes.
- **Discuss** puts the quoted question in the prompt, followed
  by a blank line, and leaves the drawer open, so the options and detail
  stay in view while you type. Type your reply under the quote, or on the
  quote's own line, and send the prompt. The reply reaches the agent and
  answers nothing.
- **Dismiss** sets the question aside without an answer and
  closes the drawer.
- **Snooze** asks how long to put the question off, as the
  paragraph on **Snooze** below describes.

**I don't understand** is in the drawer of every open item, above
**Discuss**, until you send it. A press sends nothing. It puts the quoted
item in the prompt, followed by a blank line and `I don't understand `, and
leaves the drawer open, so you can finish the sentence with what you don't
follow before you send the prompt:

```text
[2] "Force-pushed #7 to drop a stray file"

I don't understand which file held the token
```

When you send it, your prompt carries your words to the main loop, beside a
note that starts with `UNCLEAR` and the item's number and subject. When a
subagent posted the item, the note names the subagent, so the main loop can
pass the line and your words on. Once the prompt has entered, the panel runs
`project inbox unclear` with the subject and detail you read, and closes the
drawer. The item's line then ends with `unclear`, in yellow. The agent
revises the item to explain it more simply or to add the context you lack.
The item keeps its place in the list, its line drops `unclear`, and its
drawer offers **I don't understand** again for the new text. If the agent
revised the item after you pressed, your prompt still carries your words,
but it carries no `UNCLEAR` note and marks nothing, so press again to say
it of the new text. A prompt that starts the text under an item's quote with
`I don't understand` says the same when you type it yourself. When two items
share a subject, it speaks to the one whose number the quote carries, else to
the one whose drawer put the quote in your prompt, through **Discuss** or an option, and otherwise to the older one.
When your prompt holds the quote once and both drawers put it there, the one
you acted in last wins, unless it put an option there.

When `project inbox unclear` is run from a terminal instead, the panel
delivers its `UNCLEAR` line: to a subagent that is still running directly,
and otherwise to the main loop as a prompt, with the name of the subagent
that posted the item. When that line cannot reach the agent, the panel takes
the mark back and says why. An answer, outcome, or dismissal you give before
the panel sends `UNCLEAR` takes its place, so the agent hears only that.

A notice's drawer shows its detail, then the same four actions: **I don't
understand**, **Discuss**, **Dismiss**, and **Snooze**. **Discuss** puts
the quoted notice in the prompt.
A prompt you send that quotes a notice answers nothing, but it closes the
notice's drawer; the notice stays in the panel until you dismiss it.
**Dismiss** clears the notice once you have read it and closes its
drawer, and nothing goes back to the agent.

You can also send the agent a message from outside the conversation, such
as from a terminal, with `project inbox discuss`, which
[Send the agent a message](cli.md#send-the-agent-a-message) describes. The
panel delivers each message as a line that starts `DISCUSS`, one at a time
and oldest first, after any line the item already owes. The item's line
reads `sending` until the message is delivered, and its drawer shows each
message you sent after `you:`, below the detail. The agent answers in the
conversation. When a message cannot reach the agent, the panel takes it
back and says why, so you send it again. A message about a pull request or
about the session is an item of its own, of kind `message`. Its drawer
shows your message, then **Discuss**, **Dismiss**, and **Snooze**, and it
leaves the panel 30 seconds after its message is delivered. Dismissing it
sends the agent nothing more. In the panel, **Discuss** still puts the
quoted item in the prompt, so you talk it over in the conversation.

A request's drawer shows its steps, then the options its agent gave, on `1`
and on, in the options' place, then **I don't understand**, **Discuss**,
**Dismiss**, and **Snooze**. A test's
options might be **Looks good** and **Some feedback**, and a request posted
without options offers a single **Done**.
Like a question's option, each records nothing at once: it puts the quoted
request, a blank line, and its words in the prompt, with the cursor below for
any notes. Every option marks the request done, and records which you chose.
Sending the prompt records the outcome, closes the drawer, and carries your
notes to the agent, so nothing else goes back. Only one of the request's
options, or a plain `Done` or `Declined`, alone on the first line under the
quote counts as the outcome.
Anything else there, such as `done?` or a question about which build to
test, is a reply: the request stays open, and the reply reaches the agent as
your prompt. **Dismiss** declines the request at once, and the
agent hears `DECLINED`. To give a reason, use **Discuss** instead.
A done request's drawer marks the choice it was resolved with, and a
dismissed one says `Declined` and offers **Restore**.

A request the agent must prepare for, such as installing a build on your
phone, has a start action. Its drawer says `Start:` and what the agent will
do, and offers **Start** first, on `1`, with the request's options after it
from `2`. Opening the drawer, reading the steps, or leaving it open sends
nothing. Press **Start** when you are ready to begin: the panel records
the start action its drawer shows, and the agent hears `STARTED` with that
action. If the agent revised the start action since the panel drew the
drawer, the press records nothing, and the drawer shows the new action for
you to read and press again. While the agent works, the drawer says
`Starting:`, and the line ends with `starting`. Once the agent is done, they
read `Ready:` and `ready`, in green, and you begin. When the agent could not
do it, they read `Blocked:` with its reason and `blocked`, in yellow, and
**Retry** takes the place of **Start**, for you to press once you have done
what the reason says. The options and **Dismiss** work throughout,
the options from `1` while there is no **Start** or **Retry** to press. A
request you sent **I don't understand** for reads `unclear` before
`starting`, `ready`, or `blocked`, so its line still says whether you can
begin. A request without a start action shows none of this.

**Dismiss**, **Restore**, and **Unsnooze** act at once. A dismissed item,
a request included, stays in the list a while, struck through, as the
paragraph on resolved items below describes, so you undo a dismissal you did
not mean by opening its line again and choosing **Restore**.

**Snooze** snoozes nothing at once. A question's options give way
to the lengths it offers, and the actions to a way back:

```text
   1: 15 min
   2: 1 hour
   3: 4 hours
   4: 1 day
   9: Cancel
```

Pick a length, and the panel runs
`project inbox snooze <number> --for <minutes>` with 15, 60, 240, or 1440
minutes, a day being the longest the CLI takes, and closes the drawer. A
notice, which has no options, shows the same lines. **Cancel** puts the
options and the actions back, and so does closing the drawer or opening
another, so a drawer always opens on its actions.

A snoozed item leaves the header's counts at once, and stays in the list
for 30 seconds in the `subtle` color, not struck through, so it reads as put
off rather than dismissed. Then it leaves the panel. When its time is up, it
returns to the list, and the panel appears if you hid it. To wake an item
now, or to pick a length the panel does not offer, find the item's number
with `project inbox list` in a terminal, then run
`project inbox snooze <number> --for <minutes>`. An item you answer or
dismiss from a terminal while it is snoozed does not return.

A resolved item stays in the list, muted, for 30 seconds after it is
delivered, and a dismissed one is struck through. A dismissed notice is
delivered at once, since nothing goes back to the agent. An item the agent
withdrew leaves the panel at once, its drawer with it, and sends nothing back,
not even `DISMISSED` for a question. A question's drawer still opens and
lists its options, without their digits and with nothing to press, and
marks the answer given with `✓`, listing an answer typed in a terminal with
`project inbox answer --text` after the options.

While a dismissed or snoozed item is still listed, click its line to open
its drawer again. There, **Restore** takes the place of **Dismiss** for a
dismissed item, which has no **Snooze**, since a resolved item cannot be
snoozed. **Unsnooze** takes the place of **Snooze** for a snoozed one.
Either runs `project inbox restore`, and the item is open again at once, in
its place in the list, with its drawer still open and **Dismiss** and
**Snooze** back in their places. A dismissed question whose `DISMISSED`
has not gone out sends its agent nothing; one whose agent already heard
`DISMISSED` sends `RESTORED`. Once the item has left the panel, ask the
agent to restore it, and the panel appears with the item open, even if you
hid it. A drawer closes when its line leaves the panel, so a pull request
or an item that comes back returns with its drawer closed.

An answer you give from a terminal with `project inbox answer` reaches the
agent through the panel of the session that asked. A subagent that is still
running receives it directly, as a message that starts `ANSWER`,
`DISMISSED` for a dismissal, or `RESTORED` when you restore a question
whose agent heard `DISMISSED`. Otherwise the main loop receives it as a prompt
of its own once its turn ends, with the name of the subagent that asked, and
`sending` follows the question until it has gone.

Shown or hidden, the panel lists the session's inbox directory every 5
seconds and runs `project inbox` only when the directory changed since
its last successful read or an answer is on its way, so a session with an
empty inbox starts no process. A read that fails runs again 5 seconds later.

### Use the panel from the keyboard

Claude Code moves the keyboard between the prompt and the panel, and draws
a focus ring, an inverted highlight, on the panel's line or action that has
it:

- **ctrl+x tab** moves the keyboard into the panel, onto its first line.
  Press it again to move to the next.
- **Tab** and **→** move the ring to the next line or action, and
  **shift+Tab** and **←** to the one before. **↑** and **↓** scroll a panel
  taller than the room it has.
- **Enter** presses what the ring is on, as a click does.
- **Esc** gives the keyboard back to the prompt.
- **ctrl+x ctrl+a** collapses the panel to one line, and shows it again.

In a terminal, the panel's last line names the chord that takes the
keyboard in, and once the panel has it, Esc and Enter.

Enter on a line opens its drawer and moves the ring onto the drawer's first
control: a question's first option, a request's **Start** or **Retry** when
it has one and its first option otherwise, and **Discuss** for any other item.
For a notice, the ring skips **I don't understand** above **Discuss**.
Tab then walks the options and the actions. Enter on the open line closes the
drawer and leaves the ring on the line. A click opens and closes a drawer
without moving the ring. In the same way, Enter on **Snooze** moves the
ring onto the first length, and Enter on **Cancel** moves it back onto
**Snooze**. Enter on a pull request's **Dismiss** moves it onto the
confirmation, and Enter on `No, keep it` back onto **Dismiss**.

An open question's options read `1:` and on, up to `5:`, the digit in the
accent color. Press a digit while the panel has the keyboard, or type it
first into an empty prompt while the option is wholly in view in the panel,
as you answer Claude Code's own surveys, and the panel puts that option in
your prompt as a click does. A digit only fills the prompt,
so nothing reaches the agent until you send. A resolved question's options
have no digits.

An open item's own line, at the top of its drawer, reads `0:` before it,
for every item, open or resolved, of every kind. Press `0` the same
two ways, while the panel has the keyboard or first into an empty prompt
while the line is wholly in view in the panel, and the drawer closes, as a
click or Enter on that line closes it. A pull
request's drawer has no `0`, since its number closes it.

A drawer's actions follow its options, each with the digit that presses it
before its label in the accent color, such as `7: Discuss`. **I don't
understand** has a line of its own, and the rest share the drawer's last
line, as `7: Discuss  8: Dismiss  9: Snooze`. The digits count down from 9,
so a question's choices and a request's, after any **Start** or **Retry**,
end at `5`, and the item's line keeps `0`.

- **6** presses **I don't understand**, which an open item's drawer offers
  until you send it. Like **Discuss**, it only fills the prompt.
- **7** presses **Discuss**.
- **8** presses **Dismiss**, or **Restore** in its place. An item's
  **Dismiss** acts at once. A pull request's asks to be sure, on `8` again
  to dismiss and `9` to keep it, so dismissing one from the keyboard is `8`
  `8`.
- **9** presses **Snooze**, or **Unsnooze** in its place, which a pull
  request's drawer does not offer. While **Snooze** asks how long, the
  lengths take `1` to `4` in the options' place and `9` cancels.

An action's digit works the two ways an option's does: while the panel has
the keyboard, or first into an empty prompt while its line is wholly in
view in the panel.

An item an older Projector stored can hold a choice on `6`: a question with
six choices, or a request with **Start** or **Retry** on `1` and five
options. Its drawer keeps each choice on its digit and draws **I don't
understand** without one, so you press it with a click or Enter.

## Install for Codex

Add the same repository as a Codex marketplace and install the plugin:

```sh
codex plugin marketplace add ninjudd/projector
codex plugin add projector@projector
codex plugin add projector-hooks@projector
codex plugin add gh-stack@projector
```

Then review and trust the five `projector-hooks` command hooks in `/hooks`
or the desktop app's hook settings. Each one runs
`project watch codex-hook`.

Invoke a skill directly, for example:

```text
$spec a safer deploy workflow
```

The Codex manifest exposes the same `skills/` path as Claude Code and adds
install-surface metadata. It does not wrap or rewrite skill instructions.

The command hooks for local event delivery ship as `projector-hooks@projector`,
a plugin of their own in `codex-hooks/`. Codex trusts a plugin's hooks by a
hash of every file in the plugin, so hooks in the main plugin would need
trusting again after every release. `codex-hooks/` holds only the hooks
plugin's manifest and `hooks.json`, and its version changes only when they
do. You therefore trust the hooks once, and they keep running across
Projector upgrades. When you change `codex-hooks/hooks.json`, bump the
version in `codex-hooks/.codex-plugin/plugin.json` in the same change. Codex
then asks you to trust the new hooks.

Codex has no plugin dependencies, so `gh-stack@projector` is a plugin of its
own there too. Projector's skills work without it. To update all three, run
`codex plugin marketplace upgrade projector`, then each `codex plugin add`
command again, since `add` installs a plugin again from the marketplace when
it is already there.

## Reach every session through the repository

A skill's instructions load only while the skill is invoked, and neither host
loads a plugin's own `CLAUDE.md` or `AGENTS.md` into other repositories. So the
plugin is not how Projector's conventions reach a session that never invokes a
skill. `project init` is: it writes a marked section into the repository's
`AGENTS.md`, which Codex reads directly, and links it as `CLAUDE.md`, which
Claude Code reads. The text lives in the repository, so every
collaborator gets it whether or not they installed the plugin, and `project
check` warns when it drifts from the template the CLI ships. See
[the CLI guide](cli.md#adopt-a-repository).

## Install from a checkout

Run the installer to add the repository this checkout was cloned from as both
hosts' marketplace, install its plugin, and install the CLI with `pipx` from
the checkout:

```sh
./install.sh all
```

Select one component with `cli`, `claude`, or `codex`. The host-only commands
do not install the CLI, so install it separately before running a project
workflow. `all` installs each host CLI it finds, skips a missing host, and exits
69 only when neither Claude Code nor Codex is installed.

A host command can be on your `PATH` and still fail to start, as Codex does
when its npm package has lost its native binary. The installer runs
`<host> --version` before anything else. When that fails, `all` prints a
`skipped` row with a ⚠️ marker that tells you to reinstall the host, and goes on
to the other host and the `gh stack` extension. `./install.sh claude` and
`./install.sh codex` exit 69 with the same message, and `status` prints a
`host-broken` row for that host. A host that does not run counts as missing
for `all`'s exit status.

The marketplace source is the checkout's `origin` remote, so a fork installs
from the fork. A GitHub remote becomes `owner/repo` for Claude Code and the
HTTPS URL for Codex; any other remote URL is handed to both hosts as it is;
a checkout with no `origin` installs from itself. The plugin reads the
repository rather than the checkout because a host refreshes a marketplace
from its source: one that reads a checkout installs whatever commit is
checked out and then reports itself current until someone pulls, while one
that reads the repository moves with every release.

The same command upgrades what it installed. A marketplace that reads a local
path is moved to the repository, removed and added again from that source,
and a `moved` row names the old path and the new source. One that already
reads a remote is refreshed from wherever it points rather than added again.
Codex's Git clone of a marketplace can time out on a slow connection, so the
installer runs a failed Codex `marketplace add` or `marketplace upgrade` of a
remote source once more after five seconds, with a `retrying` row, and stops
with Codex's exit status only when the second try fails too. A source that is
a local directory clones nothing, so its failure stops the installer at once.
An installed plugin is updated rather than installed again, because a host
asked to install a plugin it already has leaves it as it is; the update is
what moves it. Claude Code applies the update on its next start. A plugin
moves only when its manifest version does, because a host caches a plugin by
that version.

`pipx` installs a copy of the source rather than a link to your checkout, so
pulling new commits does not update the command. Ask which one you have:

```sh
./install.sh status
```

`cli-current` reports a command whose installed source matches the checkout.
`cli-stale` reports one that differs, or one too old to say where its source
lives, and tells you to run `./install.sh cli`. The comparison is of the files
themselves, so it holds whether or not anyone remembered to bump a version.

`marketplace` names each host's source for the `projector` marketplace, which
is where an upgrade refreshes from. `from-checkout` follows it, with a ⚠️
marker, when that source is a local path and the checkout names a repository
to move it to: the plugin goes stale with the checkout until `./install.sh
<host>` moves it. `plugin-current` reports an installed plugin at the
checkout's manifest version, `plugin-stale` one at another version, and
`plugin-absent` a host with none. `hooks-absent` reports a Codex without the
`projector-hooks` plugin, and `hooks` names the one it has. `deps-absent`,
with a ⚠️ marker, reports a host that has Projector but not the `gh-stack`
plugin, which Projector needs to load in Claude Code and which holds GitHub's
`gh-stack` skill in Codex, and `deps` names the one it has.

The first row is about the checkout itself. The installer fetches the current
branch's upstream and prints `repo-current` when the checkout matches it,
`repo-behind` with the commit count and a `git pull` hint when it does not,
and `repo-untracked` when a detached `HEAD` or a branch without an upstream
leaves nothing to compare against. `repo-behind` carries a ⚠️ marker and
prints in bold yellow on a terminal, because the command is built from the
checkout while a GitHub marketplace serves the plugin, so a checkout nobody
pulled installs an old command beside a current plugin and the two version
numbers look like a bug. Every install target prints the same row last. Set
`PROJECTOR_OFFLINE=1` to skip the fetch and compare against the last one; a
fetch that fails does the same and says so in the row. Set `NO_COLOR` to keep
the row plain.

`project upgrade <target>` runs this installer from any directory, for a
command installed from this checkout: `project upgrade cli` is
`./install.sh cli`, and `project upgrade status` is `./install.sh status`.
It then adds `init-` rows that say whether the install changed anything
`project init` writes; see [Know when to run `init`
again](cli.md#know-when-to-run-init-again).

A reinstall keeps the Python the existing venv was created with. Left to
itself, `pipx` builds under its default interpreter, which on some machines is
older than Projector's 3.11 floor and fails the reinstall even though the venv
already holds a Python that works.

Without `pipx`, the installer's own venv keeps its Python too. So
`PROJECTOR_PYTHON`, the interpreter the installer makes the venv with
(`python3` by default), matters only when the installer creates the venv. When
the venv's Python no longer runs, such as after a version manager removes it,
the installer makes the venv again with `PROJECTOR_PYTHON` and prints a
`rebuilt` row.

## Upgrade from agent-config

The old installer linked whole configuration and skill directories into each
host. Projector installs a named plugin instead. During an upgrade,
`install.sh` removes a legacy link only when its target exactly matches this
checkout's old source path. It leaves regular files, other symlinks, settings,
credentials, personal instructions, and unrelated plugins untouched.

Inspect the upgrade before applying it:

```sh
./install.sh status
./install.sh claude
./install.sh codex
```

The host plugin managers own installed copies and future updates after the
migration.

## Release an update

Projector has one version. `pyproject.toml` names it for the CLI, and
`.claude-plugin/plugin.json` and `.codex-plugin/plugin.json` name it for the
plugin, and a packaging test fails when the three disagree. One number means
one answer to "what am I running," and it lets a skill rely on the CLI that
shipped beside it.

The plugin version is what a release delivers: a host caches an installed
plugin in a directory named by that string, so an update that finds an
unchanged version resolves to the copy already on disk and installs nothing.
Claude Code records the path it used, which you can read back:

```sh
jq '.plugins["projector@projector"]' ~/.claude/plugins/installed_plugins.json
```

A release is a deliberate decision to ship what has merged, and only a
release changes the version. Other pull requests leave it alone, even when
they change skills or the CLI, so everything merged since the last tag ships
together in the next release rather than each change spending a number that
is never tagged.

Release from GitHub with the Release workflow. Start it by hand and choose
which part of the version to raise:

```sh
gh workflow run release.yml --repo ninjudd/projector -f bump=patch
```

`bump` is `patch`, `minor`, or `major`, and `patch` is the default in the
Actions tab. The workflow writes the next version to all three files on a
`release/vX.Y.Z` branch and opens a pull request for it. Merging that pull
request is the decision to ship: the same workflow runs on the merge, tags
the merged version, creates the GitHub release, and moves the major tag. The
workflow opens the pull request with its own token, which needs **Allow
GitHub Actions to create and approve pull requests** turned on under the
repository's **Settings > Actions > General**.

GitHub starts no workflow for a pull request that a workflow's own token
opened, so the Check workflow would never run on the release pull request by
itself. The Release workflow dispatches Check on the release branch instead,
both when it opens the pull request and when a rerun finds one already open,
because `workflow_dispatch` is the one event that token may trigger. The
dispatched run's checks land on the branch's commit, which is the pull
request's head, so they show on the release pull request like any other
checks. That is why `.github/workflows/check.yml` lists `workflow_dispatch`
among its triggers and the Release workflow's propose job has `actions: write`.

`main` requires the `projector/review` status, and no review session picks up
a pull request that the workflow's token opened. The propose job checks that
its release commit changes only the three version files and then posts a
`success` `projector/review` status on that commit, which is why the job also
has `statuses: write`. The status covers that commit alone, so a commit pushed
to the release branch waits for a Projector review. The job refuses a run
dispatched from any branch but `main`, because the release branch would carry
that branch's commits under the status.

The workflow runs `.github/scripts/release.py`, which also works by hand
from any checkout. `bump` raises one part of the version and `set` writes an
exact one, both refusing a version that does not go up:

```sh
.github/scripts/release.py bump minor
.github/scripts/release.py set 0.6.0
```

Once the bump merges, `tag` releases it. A version counts as released when
its `v0.6.0` tag and the major tag, `v0`, name the same commit and its GitHub
release exists. `released` exits 0 when all three are in place and 3 when any
is missing, which is how the workflow decides, on every `pyproject.toml`
change, whether there is anything to release:

```sh
.github/scripts/release.py released
.github/scripts/release.py tag
```

`tag` reads the version from `origin/main`, not from the checkout, so an
unmerged bump cannot name a release. It does only the steps the remote still
lacks, in this order: it pushes an immutable `v0.6.0` tag, creates the GitHub
release for `v0.6.0` with generated notes, and force-moves `v0` to the same
commit. `v0` moves last because `project upgrade` installs the newest GitHub
release while projector.bot serves the installer at `v0`, so by the time
`v0` names a release, `project upgrade` finds that release too. `tag` prints
what it did and what it found already done. `released` needs an
authenticated `gh`, because it looks for the GitHub release, and so does `tag`
unless you pass `--no-release`, which pushes only the tags and never calls
`gh`.

When a release stops partway, for example because GitHub rejects the push of
`v0`, re-run the failed Release workflow job. The job's `tag` finds the steps
that already happened and does the rest, and then the job asks the site
workflow to rebuild with the released action. You can instead run `tag` again
from a checkout. That finishes the tags and the GitHub release, but only the
job asks for the rebuild, so the site stays as the previous action built it
until you send the request yourself:

```sh
gh api repos/ninjudd/projector/dispatches -f event_type=projector-summaries
```

Once `v0.6.0` exists, its commit is the release's commit, so `tag` moves `v0`
there even after `main` has moved past it. Both commands exit 1 rather than
move a tag when `v0.6.0` cannot belong to this release: when `main` does not
contain the tagged commit, or when `main` named a different version at any
point between that commit and its head. Set a new version instead.

The immutable tag names an exact release; the major tag
is the channel that follows compatible releases, the convention GitHub's own
actions use. A breaking change starts the next major tag. Under `0.x` a minor
release may still break, so the `v0` channel promises less than a `v1` channel
will.

Update an installed copy with each host's own command, or run `./install.sh
all` from a checkout, which runs these for every host it finds. An open
Claude Code session applies the update when you run `/reload-plugins` in it
or restart it, and Codex refreshes a Git marketplace snapshot before it can
see the new version:

```sh
claude plugin update projector@projector
claude plugin update gh-stack@projector
codex plugin marketplace upgrade
codex plugin add projector@projector
codex plugin add projector-hooks@projector
codex plugin add gh-stack@projector
```

A release that first ships the `gh-stack` dependency leaves Projector unable
to load in Claude Code for anyone who updates only `projector@projector`,
because `update` does not install the new dependency. Run
`claude plugin install gh-stack@projector --scope user` once, or
`project upgrade`, which does it for you.

Taking a newer upstream `gh-stack` is a deliberate change of its own: set
the same `ref`, `sha`, and `version` on the `gh-stack` entry in both
marketplace files, and read upstream's new skill against the rules in
`implement`'s "Stack dependent work" section.

## Work without MCP

Projector currently ships no MCP server. The `ask`, `tell`, `withdraw`,
`revise`, and `restore` tools carry the `mcp__projector__` prefix, but
Projector's hooks module in Claude Code serves them: no MCP server runs, and
no skill depends on them. Every core skill uses the public `project` CLI and
ordinary Git or GitHub commands. A future MCP adapter can expose the same
versioned project operations without becoming the package that contains the
skills.
