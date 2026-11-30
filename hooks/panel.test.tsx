import type { AgentInfo, ConfigRow, FsEntry, On, PromptEditInput, PromptEditResult } from 'claude-code'
import { expect, mock, test, type Engine, type Mounted } from 'claude-code/testing'

import type { Entry, Message, MessageItem, Notice, Question, Request } from './types'

const HOME = '/home/ada'
const SESSION = 's1'

const PANEL = {
  plugin: 'projector',
  surface: 'terminal',
  component: 'AbovePrompt',
  props: {
    hasSurvey: false,
    isCollapsed: false,
    isWorking: false,
    maxRows: 12,
    bodyColumns: 120,
    scroll: { offset: 0, bodyRows: 12 },
    view: {},
  },
} as const

/**
 * How wide the panel's rows are in a terminal: `bodyColumns` less the panel's
 * one-column inset, its padding of one column at each side, and the rows' own
 * padding of one more.
 */
const COLUMNS = PANEL.props.bodyColumns - 5

/** How wide the panel's header and key hint are: they start a column before the rows and end where the rows do. */
const EDGE = COLUMNS + 1

const COMMAND = {
  command: 'projector',
  args: '',
  origin: { kind: 'composer' },
  presentation: { isFullscreen: true, columns: 120 },
} as const

const NOW = Date.UTC(2026, 9, 12, 12, 0)
/** The operator, as the daemon's `daemon.json` names them. */
const VIEWER = 'ada'
const SEVEN = 'https://github.com/x/y/pull/7'
const SUMMARY = 'https://example.com/site/reviews/7'
const PREVIEW = 'https://y-git-fix-branch.vercel.app'

const pr = (number: number, title: string, fields: Record<string, unknown> = {}) => ({
  number,
  title,
  url: `https://github.com/o/r/pull/${number}`,
  state: 'OPEN',
  isDraft: false,
  reviewDecision: null,
  mergeable: 'MERGEABLE',
  reviewThreads: { nodes: [] },
  author: { login: VIEWER },
  ...fields,
})

// What GitHub answers for each repository, whatever alias the query gives it.
const BY_REPO: Record<string, Record<string, unknown>> = {
  'o/r': {
    p1: pr(1, 'Signed-off change', { labels: { nodes: [{ name: 'clean' }] } }),
    p2: pr(2, 'Change under review', {
      isDraft: true,
      reviewThreads: { nodes: [{ isResolved: false }] },
      updatedAt: new Date(NOW - 45_000).toISOString(),
    }),
    p3: pr(3, 'Already merged', { state: 'MERGED' }),
    p4: pr(4, 'First change by grace', { author: { login: 'grace' } }),
    p5: pr(5, 'Change by bob', { author: { login: 'bob' } }),
    p6: pr(6, 'Second change by grace', { author: { login: 'grace' } }),
    p9: pr(9, 'Another change of my own', { author: { login: VIEWER } }),
    p10: pr(10, 'Change held back', {
      mergeable: 'CONFLICTING',
      reviewDecision: 'CHANGES_REQUESTED',
      reviewThreads: { nodes: [{ isResolved: false }] },
    }),
    p12: pr(12, 'Change failing its checks', {
      commits: { nodes: [{ commit: { statusCheckRollup: { state: 'FAILURE' } } }] },
    }),
    p11: pr(11, 'Approved change', {
      reviewDecision: 'APPROVED',
      reviewThreads: { nodes: [{ isResolved: false }, { isResolved: false }, { isResolved: false }] },
    }),
    p13: pr(13, 'Change waiting for review'),
    p14: pr(14, 'Change a review is reading', { labels: { nodes: [{ name: 'Reviewing' }, { name: 'clean' }] } }),
    p15: pr(15, 'Signed-off change held for a suggestion', { isDraft: true, labels: { nodes: [{ name: 'clean' }] } }),
    p16: pr(16, 'Draft that conflicts', { isDraft: true, mergeable: 'CONFLICTING' }),
    p17: pr(17, 'Signed-off change that now conflicts', {
      mergeable: 'CONFLICTING',
      commits: { nodes: [{ commit: { statusCheckRollup: { state: 'FAILURE' } } }] },
      labels: {
        nodes: [
          { name: 'clean', color: '0E8A16' },
          { name: 'good first issue', color: '7057ff' },
          { name: 'Docs', color: 'fbca04' },
          { name: 'breaking', color: 'b60205' },
          { name: 'legacy' },
        ],
      },
    }),
    p18: pr(18, 'Change a review sent back', {
      reviewDecision: 'CHANGES_REQUESTED',
      reviewThreads: { nodes: [{ isResolved: false }] },
    }),
    p19: pr(19, 'Draft no review has read', { isDraft: true }),
    p20: pr(20, 'Change by a deleted account', { author: null }),
    p21: pr(21, 'Signed-off change failing its checks', {
      commits: { nodes: [{ commit: { statusCheckRollup: { state: 'FAILURE' } } }] },
      labels: { nodes: [{ name: 'clean' }] },
    }),
    p22: pr(22, 'Failing change a review is reading', {
      commits: { nodes: [{ commit: { statusCheckRollup: { state: 'FAILURE' } } }] },
      labels: { nodes: [{ name: 'reviewing' }] },
    }),
    // A label started a run that cancelled the only one, whose `if: always()` job then started and failed.
    p23: pr(23, 'Change whose run a label cancelled', {
      commits: {
        nodes: [
          {
            commit: {
              statusCheckRollup: {
                state: 'FAILURE',
                contexts: {
                  checkRunCountsByState: [
                    { state: 'CANCELLED', count: 1 },
                    { state: 'FAILURE', count: 1 },
                  ],
                  // The cancel ends `slow` two seconds before `complete` starts.
                  nodes: (
                    [
                      ['slow', 'CANCELLED', NOW - 50_000, NOW - 30_000],
                      ['complete', 'FAILURE', NOW - 28_000, NOW - 25_000],
                    ] as const
                  ).map(([name, conclusion, started, completed]) => ({
                    __typename: 'CheckRun',
                    name,
                    conclusion,
                    startedAt: new Date(started).toISOString(),
                    completedAt: new Date(completed).toISOString(),
                    checkSuite: {
                      conclusion: 'CANCELLED',
                      workflowRun: {
                        databaseId: 7,
                        createdAt: new Date(NOW - 60_000).toISOString(),
                        workflow: { databaseId: 1 },
                      },
                    },
                  })),
                },
              },
            },
          },
        ],
      },
    }),
    // An approved change whose checks pass, though another workflow's newest run on the head was cancelled.
    p24: pr(24, 'Approved change whose checks pass', {
      reviewDecision: 'APPROVED',
      commits: {
        nodes: [
          {
            commit: {
              statusCheckRollup: {
                state: 'FAILURE',
                contexts: {
                  checkRunCountsByState: [
                    { state: 'SUCCESS', count: 1 },
                    { state: 'CANCELLED', count: 1 },
                  ],
                  nodes: (
                    [
                      ['lint', 'SUCCESS', 1],
                      ['docs', 'CANCELLED', 2],
                    ] as const
                  ).map(([name, conclusion, workflow]) => ({
                    __typename: 'CheckRun',
                    name,
                    conclusion,
                    checkSuite: {
                      conclusion,
                      workflowRun: {
                        databaseId: workflow,
                        createdAt: new Date(NOW - 60_000).toISOString(),
                        workflow: { databaseId: workflow },
                      },
                    },
                  })),
                },
              },
            },
          },
        ],
      },
    }),
  },
  'x/y': {
    p7: pr(7, 'Conflicting change', {
      url: SEVEN,
      isDraft: true,
      mergeable: 'CONFLICTING',
      reviewThreads: {
        nodes: [
          {
            isResolved: false,
            isOutdated: false,
            path: 'src/fetch.ts',
            line: 40,
            comments: {
              nodes: [
                {
                  url: `${SEVEN}#discussion_r1`,
                  bodyText: 'P2 · The retry loop never sleeps between attempts, so a flaky server gets hammered\nMore.',
                  author: { login: 'grace' },
                },
              ],
            },
          },
          { isResolved: true, path: 'src/old.ts', line: 1 },
          {
            isResolved: false,
            isOutdated: true,
            path: 'src/[draft]_notes.md',
            line: null,
            originalLine: 3,
            comments: {
              nodes: [{ url: `${SEVEN}#discussion_r2`, bodyText: 'Why *this*?', author: { login: 'bob' } }],
            },
          },
        ],
      },
      author: { login: 'ada' },
      headRefName: 'fix-branch',
      additions: 12,
      deletions: 3,
      changedFiles: 2,
      updatedAt: new Date(NOW - 5 * 60_000).toISOString(),
      commits: {
        nodes: [
          {
            commit: {
              statusCheckRollup: { state: 'SUCCESS' },
            },
          },
        ],
      },
      body: `Why.\n\n<!-- projector-summary v=1 sha=${'b'.repeat(40)} -->\n📽️ **Projector summary** of bbbbbbb: ${SUMMARY}\n`,
    }),
  },
}

/** Answers a GraphQL query with each repository it names, under the alias it gave. */
function answer(query: string): string {
  const data: Record<string, unknown> = {}
  for (const [, alias, owner, name] of query.matchAll(/(r\d+): repository\(owner: "([^"]+)", name: "([^"]+)"\)/g)) {
    data[alias ?? ''] = BY_REPO[`${owner}/${name}`.toLowerCase()] ?? null
  }
  return JSON.stringify({ data })
}

const WATCH_ROOT = `${HOME}/.local/state/projector/watch`
const MODEL = 'claude-opus-5-5'
/** The files of `SESSION` under the daemon's folder `root`. */
const sessionFiles = (root = WATCH_ROOT) => {
  const folder = `${root}/sessions/${SESSION}`
  return { subscriptions: `${folder}/subscriptions`, events: `${folder}/events`, state: `${folder}/state.json` }
}
const { subscriptions: SUBSCRIPTIONS, events: EVENTS, state: STATE } = sessionFiles()

/** The daemon's cache file for a pull request of `repo`, holding the pull request as its query gave it. */
const cached = (repo: string, node: Record<string, unknown>) => ({
  [`${WATCH_ROOT}/cache/${repo.toLowerCase()}/pulls/${String(node.number)}.json`]: JSON.stringify({
    fetched_at: new Date(NOW - 60_000).toISOString(),
    etags: { pull: 'W/"1"' },
    repository: { visibility: 'PUBLIC', pullRequest: node },
    reviews: [],
  }),
})

/** What GitHub gives for a pull request of `BY_REPO`. */
const given = (repo: string, number: number) => (BY_REPO[repo]?.[`p${number}`] ?? {}) as Record<string, unknown>

/** The pull requests a session subscribes to, each as `owner/repo#number`: to fix them, and to review them. */
type Subscriptions = { fix?: readonly string[]; review?: readonly string[] }

/**
 * The daemon's files for `SESSION`: its `subscriptions`, each pull request's
 * cached result from `BY_REPO`, and the `daemon.json` of a daemon that names
 * ada as the operator. A pull request `BY_REPO` does not hold has no result
 * yet, so it draws as loading.
 */
function daemonFiles({ fix = [], review = [] }: Subscriptions): Record<string, string> {
  const lines = [...fix.map(named => `${named} fix`), ...review.map(named => `${named} review ${MODEL} ${VIEWER}`)]
  const files: Record<string, string> = {
    [`${WATCH_ROOT}/daemon.json`]: JSON.stringify({
      pid: 41,
      version: '0.9.0',
      started_at: '2026-10-12T11:00:00Z',
      operator: VIEWER,
    }),
    [SUBSCRIPTIONS]: lines.map(line => `${line}\n`).join(''),
  }
  for (const named of new Set([...fix, ...review])) {
    const [repo = '', number = ''] = named.split('#')
    const node = BY_REPO[repo.toLowerCase()]?.[`p${number}`] as Record<string, unknown> | undefined
    if (node !== undefined) Object.assign(files, cached(repo, node))
  }
  return files
}

const ran = (stdout: string) => ({
  exitCode: 0,
  stdout,
  stderr: '',
  isStdoutTruncated: false,
  isStderrTruncated: false,
})

/** What the engine draws above the prompt when the plugin hands it on. */
const ENGINE_SITE = 'the engine’s own AbovePrompt'

type Ran = ReturnType<typeof ran>

/**
 * What a `project` command comes to: its output, or `{ deny }` for a call that
 * rejects, as one still running at its timeout does.
 */
type Outcome = Ran | { deny: string }

const TAGLINE = 'Our minds are projectors, casting ideas onto the world.'

/**
 * GitHub's answer to a query, where a test needs another, or needs it late,
 * the settings `.projector.toml` holds, by dotted key, which a test may
 * change between reloads, what a Bash command prints, where a test needs it
 * to print something, and the session's id each time the mod asks for it,
 * `SESSION` unless a test moves the session.
 */
type Beneath = {
  github?: (query: string) => Ran | Promise<Ran>
  settings?: Record<string, unknown>
  bash?: (command: string) => { stdout: string; stderr: string }
  sessionId?: () => string
  previews?: Record<string, string>
}

/** `project preview <owner>/<repo>#<number>`, answered from `previews` as the CLI answers it. */
function previewOf(argv: readonly string[], previews: Record<string, string>): Ran {
  const url = previews[argv[2] ?? '']
  return url === undefined
    ? { ...ran(''), exitCode: 66, stderr: `project: ${argv[2] ?? ''} has no Vercel preview\n` }
    : ran(`${url}\n`)
}

/** `project config get <key> [--default <value>] --json`, answered from `settings` as the CLI answers it. */
function configGet(argv: readonly string[], settings: Record<string, unknown>): Ran {
  const key = argv[3] ?? ''
  const at = argv.indexOf('--default')
  const value = settings[key] ?? (at === -1 ? null : argv[at + 1])
  const source = key in settings ? `${HOME}/.projector.toml` : null
  return { ...ran(JSON.stringify({ key, schema_version: 2, source, value })), exitCode: value === null ? 1 : 0 }
}

/**
 * Answers the session, files, GitHub, prompt and Bash calls beneath the
 * plugin, `project config get` from `settings`, and any other `project`
 * command, with what it reads on standard input, when given. A file that
 * `files` does not hold is missing.
 */
function world(
  on: On,
  files: Record<string, string>,
  project?: (argv: string[], stdin?: string) => Outcome | Promise<Outcome>,
  {
    github = query => ran(answer(query)),
    settings = {},
    bash = () => ({ stdout: '', stderr: '' }),
    sessionId = () => SESSION,
    previews = { 'x/y#7': PREVIEW },
  }: Beneath = {},
) {
  const commands: string[][] = []
  const filled: string[] = []
  on('session.start', ($, e) => ({ cwd: e.cwd }))
  on('session.id', () => ({ value: sessionId() }))
  on('command.register', () => ({ value: { command: 'projector' } }))
  on('fs.stat', ($, e) => {
    const text = files[e.path]
    return text === undefined
      ? { deny: `ENOENT: no such file, stat '${e.path}'` }
      : { value: { kind: 'file' as const, size: text.length, mtimeMs: 0, isLink: false, realPath: e.path } }
  })
  on('fs.read', ($, e) => ({ value: files[e.path] ?? '' }))
  on('process.run', ($, e) => {
    commands.push([...e.argv])
    const answered = (outcome: Outcome) => ('deny' in outcome ? outcome : { value: outcome })
    const [command, group, verb] = e.argv
    const outcome =
      command !== 'project'
        ? github(e.argv.join(' '))
        : group === 'config' && verb === 'get'
          ? configGet(e.argv, settings)
          : group === 'preview'
            ? previewOf(e.argv, previews)
            : project !== undefined
            ? project([...e.argv], e.init?.stdin)
            : github(e.argv.join(' '))
    return outcome instanceof Promise ? outcome.then(answered) : answered(outcome)
  })
  on('prompt.fill', ($, e) => {
    filled.push(`${e.mode}:${e.text}`)
    return { isFilled: true }
  })
  on('tool.call', { tool: 'Bash' }, ($, e) => {
    const printed = bash(e.command)
    return { result: { ...printed, interrupted: false }, text: printed.stdout }
  })
  // The band is one row per plugin, which the engine stacks. This stands in for what the band shows when no
  // plugin draws a row, so it shows exactly when the panel passes.
  on('ui.render', { component: 'AbovePromptList' }, ($, e, next) => {
    if (e.props.rows.length > 0) return next(e)
    const { Text } = $.ui.resolve(e)
    return <Text>{ENGINE_SITE}</Text>
  })
  return { commands, filled }
}

/** A Text's pieces as drawn: its strings, and each nested Text's text and color. */
function partsOf(text: { children: unknown[] } | undefined) {
  const parts = (text?.children ?? []) as (string | { props: { color?: string }; children: string[] })[]
  return parts.map(part => (typeof part === 'string' ? part : [part.children.join(''), part.props.color]))
}

test('draws one line per open pull request the session subscribes to', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  // The daemon caches x/y#7 for another session, so the panel does not list it.
  const { commands } = world(on, {
    ...daemonFiles({ review: ['o/r#1', 'o/r#2', 'o/r#3'] }),
    ...cached('x/y', given('x/y', 7)),
  })

  await startSession($, clock)

  // The rows come from the daemon's cache, so the panel asks GitHub nothing for them.
  expect(commands.filter(argv => argv[0] === 'gh')).toEqual([])

  const ui = await $.ui.mount(PANEL)
  expect(await ui.find({ type: 'Text', text: 'Signed-off change' })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: 'Change under review' })).toBeDefined()
  // Open findings are the row's word, in yellow, and the row does not count them.
  expect((await ui.find({ type: 'Text', text: /^findings$/ }))?.props.color).toBe('warning')
  expect(await ui.find({ type: 'Text', text: /\d+ (findings?|threads?)|open thread/ })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: 'Conflicting change' })).toBeUndefined()
  // The panel's header starts with `/projector`, the command that shows and hides the panel, at its left. At its
  // right, it counts the two open pull requests the panel lists, not the merged one, and then says how long ago the
  // panel reloaded as the rows say their ages: in the short form, `0s` for a reload just now as for an item posted
  // just now. The two sit two spaces apart, so the time ends in the rows' age column, at the edge of the panel's
  // lines. All of it is `subtle`, and no rule runs through it.
  // The count is a button of its own, so the header is three pieces.
  const header = await headerOf(ui)
  expect(header).toBe(`/projector${'2 pull requests  0s'.padStart(EDGE - '/projector'.length)}`)
  const texts = await ui.findAll({ type: 'Text' })
  expect(texts.slice(0, 3).map(found => found.text)).toEqual([
    `/projector${' '.repeat(EDGE - '/projector'.length - '2 pull requests  0s'.length)}`,
    '2 pull requests',
    '  0s',
  ])
  expect(texts.slice(0, 3).map(found => found.props.color)).toEqual(['subtle', 'subtle', 'subtle'])
  expect(await ui.find({ type: 'Text', text: /─|updated|ago|just now/ })).toBeUndefined()
  // The rows start on the line under the header, with no blank line between.
  expect(texts.slice(3, 6).map(found => found.text)).toEqual(['#2', 'findings', 'Change under review'])
  expect(await ui.find({ type: 'Text', text: 'Already merged' })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: /Watching|Reviewing|session|Refresh/ })).toBeUndefined()
  expect(await ui.find({ key: 'github:o/r#1' })).toBeUndefined()
  await ui.unmount()
})

test('lists saved artifacts, opens them, and dismisses a row from this session', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const row = {
    id: 'cache-explorer', title: 'Cache explorer', description: 'Explore saved data',
    version: 'a'.repeat(64), key: 'b'.repeat(64), checkout: '/work/repo', remote: 'origin', preview: false,
  }
  let dismissed = false
  const { commands } = world(on, daemonFiles({ fix: ['o/r#1'] }), argv => {
    if (argv[1] === 'artifact' && argv[2] === 'panel') return ran(JSON.stringify({ artifacts: dismissed ? [] : [row] }))
    if (argv[1] === 'artifact' && argv[2] === 'dismiss') dismissed = true
    return ran('{}')
  })
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  expect(await ui.find({ type: 'Text', text: 'Artifacts' })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /Cache explorer/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: row.description })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /1 artifact/ })).toBeDefined()
  await ui.press({ key: 'count:artifact' })
  expect(await ui.find({ key: `open:artifact:${row.key}` })).toBeUndefined()
  await ui.press({ key: 'count:artifact' })
  await ui.press({ key: `open:artifact:${row.key}` })
  expect(await ui.find({ type: 'Text', text: row.description })).toBeDefined()
  await ui.press({ key: `visit:artifact:${row.key}` })
  expect(commands).toContainEqual(['project', 'artifact', 'open', row.id, '--checkout', row.checkout, '--remote', 'origin'])
  await ui.press({ key: `dismiss:artifact:${row.key}` })
  await clock.settle()
  expect(commands).toContainEqual(['project', 'artifact', 'dismiss', row.id, '--checkout', row.checkout,
    '--remote', 'origin', '--session', SESSION])
  expect(await ui.find({ type: 'Text', text: /Cache explorer/ })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: 'Signed-off change' })).toBeDefined()
  await ui.unmount()
})

test('artifact Open keeps the printed URL clickable when a browser cannot open', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const row = { id: 'explorer', title: 'Cache explorer', description: '',
    version: 'a'.repeat(64), key: 'b'.repeat(64), checkout: '/work/repo', remote: 'origin', preview: true }
  const url = 'http://127.0.0.1:8123/open-token/index.html'
  world(on, {}, argv => argv[1] === 'artifact' && argv[2] === 'panel'
    ? ran(JSON.stringify({ artifacts: [row] }))
    : ran(`${url}\n`))
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: `open:artifact:${row.key}` })
  await ui.press({ key: `visit:artifact:${row.key}` })
  expect((await ui.findAll({ type: 'Link' })).map(link => link.props.href)).toEqual([url])
  await ui.unmount()
})

test('a delayed artifact Open keeps other links and a revision hides its previous link', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const first = { id: 'explorer', title: 'Cache explorer', description: '',
    version: 'a'.repeat(64), key: 'b'.repeat(64), checkout: '/work/repo', remote: 'origin', preview: true }
  const second = { ...first, id: 'timeline', title: 'Timeline', key: 'c'.repeat(64) }
  const firstUrl = 'http://127.0.0.1:8123/first-token/index.html'
  const secondUrl = 'http://127.0.0.1:8123/second-token/index.html'
  world(on, {}, argv => {
    if (argv[1] !== 'artifact') return ran('{}')
    if (argv[2] === 'panel') return ran(JSON.stringify({ artifacts: [first, second] }))
    return argv[3] === first.id ? clock.sleep(1_000).then(() => ran(`${firstUrl}\n`)) : ran(`${secondUrl}\n`)
  })
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: `open:artifact:${first.key}` })
  const opened = ui.press({ key: `visit:artifact:${first.key}` })
  await clock.settle()
  await ui.press({ key: `open:artifact:${second.key}` })
  await ui.press({ key: `visit:artifact:${second.key}` })
  await clock.advance(1_000)
  await opened
  expect((await ui.findAll({ type: 'Link' })).map(link => link.props.href)).toEqual([secondUrl])
  second.version = 'd'.repeat(64)
  await clock.advance(35_000)
  await clock.settle()
  expect(await ui.findAll({ type: 'Link' })).toEqual([])
  await ui.unmount()
})

test('artifact discussion fills the prompt with its saved version and description', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const row = { id: 'explorer', title: 'Cache explorer', description: 'Compare cache policies',
    version: 'a'.repeat(64), key: 'b'.repeat(64), checkout: '/work/repo', remote: 'origin', preview: true }
  const { filled } = world(on, {}, argv => ran(JSON.stringify({ artifacts:
    argv[1] === 'artifact' && argv[2] === 'panel' ? [row] : [],
  })))
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: `open:artifact:${row.key}` })
  await ui.press({ key: `discuss:artifact:${row.key}` })
  expect(filled).toEqual([
    `insert:Artifact explorer@${'a'.repeat(64)}: Cache explorer\nDescription: Compare cache policies\nCheckout: /work/repo\nRemote: origin\n\n`,
  ])
  await ui.unmount()
})

test('artifact polling keeps the last rows on a failed read and loads a new version on the next poll', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  let fail = false
  let title = 'Original explorer'
  world(on, {}, argv => argv[1] === 'artifact' && argv[2] === 'panel'
    ? fail ? { ...ran(''), exitCode: 65, stderr: 'unavailable' } : ran(JSON.stringify({ artifacts: [{
      id: 'explorer', title, description: '', version: 'a'.repeat(64), key: 'b'.repeat(64),
      checkout: '/work/repo', remote: 'origin', preview: true,
    }] })) : ran('{}'))
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  expect(await ui.find({ type: 'Text', text: /Original explorer.*local preview/ })).toBeDefined()
  fail = true
  await clock.advance(35_000)
  await clock.settle()
  expect(await ui.find({ type: 'Text', text: /Original explorer/ })).toBeDefined()
  fail = false
  title = 'Revised explorer'
  await clock.advance(30_000)
  await clock.settle()
  expect(await ui.find({ type: 'Text', text: /Revised explorer/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /Original explorer/ })).toBeUndefined()
  await ui.unmount()
})

test('an artifact can be dismissed while the catalog is being read', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const row = { id: 'explorer', title: 'Cache explorer', description: '', version: 'a'.repeat(64),
    key: 'b'.repeat(64), checkout: '/work/repo', remote: 'origin', preview: true }
  let reads = 0
  let isDismissed = false
  world(on, {}, argv => {
    if (argv[1] === 'artifact' && argv[2] === 'dismiss') isDismissed = true
    if (argv[1] !== 'artifact' || argv[2] !== 'panel') return ran('{}')
    reads += 1
    if (reads === 2) {
      return clock.sleep(1_000).then(() => ran(JSON.stringify({ artifacts: [row] })))
    }
    return ran(JSON.stringify({ artifacts: isDismissed ? [] : [row] }))
  })
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: `open:artifact:${row.key}` })
  await clock.advance(35_000)
  expect(reads).toBe(2)
  const dismissed = ui.press({ key: `dismiss:artifact:${row.key}` })
  await clock.settle()
  await clock.advance(1_000)
  await dismissed
  await clock.settle()
  expect(isDismissed).toBe(true)
  expect(await ui.find({ type: 'Text', text: /Cache explorer/ })).toBeUndefined()
  await ui.unmount()
})

test('a row says what holds it back first, then reviewing, clean, draft, or ready, with a draft’s number and word in italic', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const numbers = [1, 2, 10, 11, 12, 13, 14, 15, 16, 18, 19]
  world(on, daemonFiles({ review: numbers.map(number => `o/r#${number}`) }))
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)

  type Drawn = [color: unknown, isItalic: boolean]
  const rows = new Map<string, { word: string; style: Drawn; number: Drawn }>()
  for (const [number, title] of [
    [1, 'Signed-off change'],
    [2, 'Change under review'],
    [10, 'Change held back'],
    [11, 'Approved change'],
    [12, 'Change failing its checks'],
    [13, 'Change waiting for review'],
    [14, 'Change a review is reading'],
    [15, 'Signed-off change held for a suggestion'],
    [16, 'Draft that conflicts'],
    [18, 'Change a review sent back'],
    [19, 'Draft no review has read'],
  ] as const) {
    // The word sits right before the title, or before the author column of someone else's.
    const texts = await ui.findAll({ type: 'Text' })
    const at = texts.findIndex(found => found.text === title)
    const word = texts
      .slice(Math.max(0, at - 2), at)
      .find(found =>
        ['conflict', 'failing', 'changes', 'findings', 'reviewing', 'clean', 'draft', 'ready'].includes(found.text),
      )
    // `dimColor` does not dim in every terminal, so the number's own style carries the draft state.
    const button = await ui.find({ type: 'Button', key: `pr:o/r#${number}` })
    expect(button?.props.dimColor).toBeUndefined()
    const digits = texts.find(found => found.text === `#${number}`)
    rows.set(title, {
      word: word?.text ?? '',
      style: [word?.props.color, word?.props.italic === true],
      number: [digits?.props.color, digits?.props.italic === true],
    })
  }
  expect(Object.fromEntries(rows)).toEqual({
    'Signed-off change': { word: 'clean', style: ['success', false], number: [undefined, false] },
    // A conflict comes before a change request and open threads, and a broken branch is red.
    'Change held back': { word: 'conflict', style: ['error', false], number: [undefined, false] },
    'Change failing its checks': { word: 'failing', style: ['error', false], number: [undefined, false] },
    // What a review wants is yellow: a change request first, then open threads, which come before an approval.
    'Change a review sent back': { word: 'changes', style: ['warning', false], number: [undefined, false] },
    'Approved change': { word: 'findings', style: ['warning', false], number: [undefined, false] },
    // What holds a draft back shows on it too, in italic.
    'Change under review': { word: 'findings', style: ['warning', true], number: [undefined, true] },
    'Draft that conflicts': { word: 'conflict', style: ['error', true], number: [undefined, true] },
    // A draft keeps the default color, which stays readable, and is drawn in italic.
    'Draft no review has read': { word: 'draft', style: [undefined, true], number: [undefined, true] },
    // A pull request no review has labeled says whether it is ready, in light blue.
    'Change waiting for review': { word: 'ready', style: ['suggestion', false], number: [undefined, false] },
    // A review in progress shows over a clean label an earlier head left.
    // Reviewing is orange, as the drawer's reviewer is, since yellow marks findings.
    'Change a review is reading': { word: 'reviewing', style: ['claude', false], number: [undefined, false] },
    // A held draft keeps its clean label's green, in italic, as its number is.
    'Signed-off change held for a suggestion': { word: 'clean', style: ['success', true], number: [undefined, true] },
  })
  await ui.unmount()
})

test('reserves the same status width before every pull request title', async ($, on) => {
  const { clock } = panelWorld(on, { subscriptions: { fix: ['o/r#13', 'o/r#14', 'o/r#16'] } })
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)

  const states = await Promise.all([13, 14, 16].map(number => ui.find({ key: `state:o/r#${number}` })))
  expect(states.map(state => [state?.text, state?.props.width])).toEqual([
    ['ready', 9],
    ['reviewing', 9],
    ['conflict', 9],
  ])
  await ui.unmount()
})

test('draws no background and no header on a surface that does not lay text out in columns', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  world(on, daemonFiles({ review: ['o/r#1'] }))

  await startSession($, clock)

  for (const surface of ['desktop', 'vscode', 'mobile'] as const) {
    const ui = await $.ui.mount({ ...PANEL, surface })
    expect(await ui.find({ key: 'panel' })).toBeUndefined()
    expect((await ui.findAll({ type: 'Box' })).filter(box => box.props.backgroundColor !== undefined)).toEqual([])
    // The panel starts with its first row.
    const texts = (await ui.findAll({ type: 'Text' })).map(found => found.text)
    expect(texts.filter(text => text.includes('─') || text.startsWith('/projector') || /\d+s$/.test(text))).toEqual([])
    expect(texts.slice(0, 2)).toEqual(['#1', 'clean'])
    expect(texts).not.toContain('ctrl+x tab to focus')
    expect(await ui.find({ type: 'Text', text: 'Signed-off change' })).toBeDefined()
    await ui.unmount()
  }
})

/**
 * The panel in a terminal: one column of inset in the terminal's own
 * background, then a Box on the panel's own, which holds every line.
 */
const inPanel = (backgroundColor: string) => ({
  type: 'Box',
  props: { width: PANEL.props.bodyColumns, paddingLeft: 1 },
  children: [
    {
      type: 'Box',
      props: { width: PANEL.props.bodyColumns - 1, paddingLeft: 1, paddingRight: 1, backgroundColor },
    },
  ],
})

/** The panel's background as drawn, or undefined when the panel draws none. */
const backgroundOf = async (ui: Pick<Mounted, 'find'>) => (await ui.find({ key: 'panel' }))?.props.backgroundColor

test('in a terminal the panel is inset a column and padded, on a background of its own', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  world(on, daemonFiles({ review: ['o/r#1'] }))

  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  // The panel pads one column at each side, and no row: its header is its first line and its key hint its last.
  // It ends at bodyColumns, where the engine draws the panel's `[-]`. A panel that has read no theme takes
  // `inverseText`.
  expect(await ui.drawn()).toMatchObject(inPanel('inverseText'))
  const panel = await ui.find({ key: 'panel' })
  expect([panel?.props.paddingTop, panel?.props.paddingBottom]).toEqual([undefined, undefined])
  // Only the panel paints a background, so its inset keeps the terminal's.
  expect((await ui.findAll({ type: 'Box' })).filter(box => box.props.backgroundColor !== undefined)).toHaveLength(1)
  await ui.unmount()
})

test('the panel’s last line says how to focus the panel, and once the panel has the keyboard, which keys work', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  world(on, daemonFiles({ review: ['o/r#1'] }))
  on('ui.focus', { plugin: '*' }, () => ({}))
  on('prompt.edit', ($, e) => ({ text: e.text, cursor: e.cursor }))
  on('prompt.submit', ($, e) => ({ text: e.text }))
  const invalidated: string[] = []
  on('ui.invalidate', ($, e, next) => {
    invalidated.push(e.event)
    return next(e)
  })
  // The person moves the ring onto a line of the panel, as ctrl+x tab or Tab does, or types in the prompt.
  const focus = (element: string) =>
    $.ui.focus({ component: 'AbovePrompt', requestId: 'above-prompt', plugin: 'projector', element, origin: { kind: 'person' } })
  // The kit raises `prompt.edit` as the prompt's editor does, though its typed `$` lists no call for it.
  const prompt = $.prompt as unknown as { edit: (e: PromptEditInput) => Promise<PromptEditResult> }
  const type = async (text: string) => {
    await prompt.edit({ origin: { kind: 'composer' }, text: '', cursor: 0, start: 0, end: 0, inputText: text })
    await clock.settle()
  }
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  const hint = async () => {
    const last = (await ui.findAll({ type: 'Text' })).at(-1)
    return [last?.text.trimStart(), last?.props.color]
  }
  // With the keyboard in the prompt, the hint names the chord that moves it into the panel, at the right of its line,
  // which ends where the rows do. Typing redraws nothing.
  expect(await hint()).toEqual(['ctrl+x tab to focus', 'subtle'])
  expect((await ui.findAll({ type: 'Text' })).at(-1)?.text).toBe('ctrl+x tab to focus'.padStart(EDGE))
  await type('a')
  expect(invalidated).toEqual([])

  // Once the ring lands in the panel, the hint names the keys that work there, and moving the ring on redraws
  // nothing more.
  await focus('pr:o/r#1')
  expect(await hint()).toEqual(['esc to return · enter to open', 'subtle'])
  await focus('pr:o/r#1')
  expect(invalidated).toEqual(['ui.render'])

  // Claude Code says nothing when Esc hands the keyboard back, so the next keystroke in the prompt puts the first
  // hint back, and only that one redraws the panel.
  await type('b')
  expect(await hint()).toEqual(['ctrl+x tab to focus', 'subtle'])
  await type('c')
  expect(invalidated).toEqual(['ui.render', 'ui.render'])

  // Sending a prompt from the terminal with no keystroke since Esc, as one a drawer filled, puts it back too, and
  // only once.
  const send = async () => {
    await $.prompt.submit({ text: 'go', wait: false, origin: { kind: 'composer' } })
    await clock.settle()
  }
  await focus('pr:o/r#1')
  expect(await hint()).toEqual(['esc to return · enter to open', 'subtle'])
  await send()
  expect(await hint()).toEqual(['ctrl+x tab to focus', 'subtle'])
  await send()
  expect(invalidated).toEqual(['ui.render', 'ui.render', 'ui.render', 'ui.render'])
  await ui.unmount()
})

/** Who owns Claude Code's own `/config` rows. */
const ENGINE = { plugin: 'engine', tier: 'core' } as const

test('the header’s age, a pull request’s age, and the key hint end in one column', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  world(on, daemonFiles({ review: ['o/r#2'] }))
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  // The header and the hint sit in the panel's padding of one column, and the rows in a Box one column further in at
  // each side, whose last column is each row's age.
  type Drawn = { type: string; props: Record<string, unknown>; children: (Drawn | string)[] }
  const inset = (await ui.findAll({ type: 'Box' }))[0]?.props ?? {}
  const panel = (await ui.find({ key: 'panel' })) as Drawn | undefined
  const [, rows, hint] = (panel?.children ?? []) as Drawn[]
  expect(rows?.props).toMatchObject({ flexDirection: 'column', paddingLeft: 1, paddingRight: 1 })
  const width = (value: unknown) => (typeof value === 'number' ? value : NaN)
  const textOf = (element: Drawn | undefined) => (element?.children ?? []).join('')
  const start = width(inset.paddingLeft) + width(panel?.props.paddingLeft)
  const end = width(inset.paddingLeft) + width(panel?.props.width) - width(panel?.props.paddingRight)
  const rowsEnd = end - width(rows?.props.paddingRight)
  expect(rowsEnd - start - width(rows?.props.paddingLeft)).toBe(COLUMNS)
  expect(await headerOf(ui)).toMatch(/^\/projector +1 pull request  \d+s$/)
  expect(start + (await headerOf(ui)).length).toBe(rowsEnd)
  expect(start + textOf(hint).length).toBe(rowsEnd)
  // A row fills the rows' width, its title giving way, so its age ends at their edge.
  expect(await ui.find({ type: 'Text', text: '45s' })).toBeDefined()
  await ui.unmount()
})

/** The `/config` row of Claude Code's theme, holding `value`. */
const themeRow = (value: string): ConfigRow => ({
  key: 'theme',
  label: 'Theme',
  kind: 'choice',
  value,
  provider: ENGINE,
  isLocked: false,
})

type PanelOptions = {
  theme?: string
  env?: Record<string, string>
  files?: Record<string, string>
  settings?: Record<string, unknown>
  github?: Beneath['github']
  subscriptions?: Subscriptions
  previews?: Beneath['previews']
}

/**
 * A session on a Claude Code theme that subscribes to `subscriptions`, by
 * default to review o/r#1, with the theme's `/config` row, the files, the
 * settings and GitHub's answers beneath the plugin. A change of theme to
 * `dark-ansi` is refused.
 */
function panelWorld(
  on: On,
  {
    theme = 'dark',
    env = {},
    files = {},
    settings = {},
    github,
    subscriptions = { review: ['o/r#1'] },
    previews,
  }: PanelOptions = {},
) {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME, ...env })
  const { commands } = world(on, { ...daemonFiles(subscriptions), ...files }, undefined, {
    settings,
    github,
    ...(previews === undefined ? {} : { previews }),
  })
  const toasts = toastsOf(on)
  on('config.list', () => ({ value: [themeRow(theme)] }))
  on('config.set', ($, e) => (e.value === 'dark-ansi' ? { deny: 'the theme stays' } : { value: e.value }))
  return { clock, commands, toasts }
}

const DARK = 'rgb(20,20,20)'
const LIGHT = 'rgb(240,240,240)'
const THEMES = `${HOME}/.claude/themes`

for (const [theme, color, files] of [
  ['dark', DARK, {}],
  ['dark-daltonized', DARK, {}],
  ['light', LIGHT, {}],
  ['light-daltonized', LIGHT, {}],
  ['dark-ansi', 'inverseText', {}],
  ['light-ansi', 'inverseText', {}],
  ['custom:dusk', DARK, { [`${THEMES}/dusk.json`]: '{"name": "Dusk", "base": "dark", "overrides": {}}' }],
  ['custom:dawn', LIGHT, { [`${THEMES}/dawn.json`]: '{"name": "Dawn", "base": "light-daltonized"}' }],
  ['custom:plain', DARK, { [`${THEMES}/plain.json`]: '{"name": "Plain"}' }],
  ['custom:retro', 'inverseText', { [`${THEMES}/retro.json`]: '{"base": "dark-ansi"}' }],
  ['custom:gone', 'inverseText', {}],
  ['auto', 'inverseText', {}],
] as const) {
  test(`the panel is ${color} on the ${theme} theme`, async ($, on) => {
    const { clock } = panelWorld(on, { theme, files })
    await startSession($, clock)

    const ui = await $.ui.mount(PANEL)
    expect(await ui.drawn()).toMatchObject(inPanel(color))
    await ui.unmount()
  })
}

test('a custom theme’s file is read from the Claude config directory CLAUDE_CONFIG_DIR names', async ($, on) => {
  const { clock } = panelWorld(on, {
    theme: 'custom:dawn',
    env: { CLAUDE_CONFIG_DIR: `${HOME}/claude-config` },
    files: {
      [`${HOME}/claude-config/themes/dawn.json`]: '{"base": "light"}',
      [`${THEMES}/dawn.json`]: '{"base": "dark"}',
    },
  })
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  expect(await backgroundOf(ui)).toBe(LIGHT)
  await ui.unmount()
})

test('a theme picked in /theme recolors the panel at once, and one the change refuses leaves it', async ($, on) => {
  const { clock } = panelWorld(on, { theme: 'dark' })
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  expect(await backgroundOf(ui)).toBe(DARK)

  // As the person picks a theme in `/theme`.
  const pick = (value: string, previous: string) =>
    $.config.set({ key: 'theme', value, previous, provider: ENGINE, origin: { kind: 'composer' } })
  expect(await pick('light', 'dark')).toEqual({ value: 'light' })
  expect(await backgroundOf(ui)).toBe(LIGHT)

  expect(await pick('dark-ansi', 'light')).toEqual({ deny: 'the theme stays' })
  expect(await backgroundOf(ui)).toBe(LIGHT)
  await ui.unmount()
})

test('panel.background colors the panel, and auto or no value leaves the color to the theme', async ($, on) => {
  const settings: Record<string, unknown> = { 'panel.background': '#202830' }
  const { clock, commands, toasts } = panelWorld(on, { theme: 'light', settings })
  await startSession($, clock)
  const reload = async () => {
    await $.command.run(COMMAND)
    await $.command.run(COMMAND)
    await clock.advance(1)
    await clock.settle()
  }

  // The panel reads the setting through the CLI, which merges the `.projector.toml` files.
  expect(commands).toContainEqual(['project', 'config', 'get', 'panel.background', '--default', 'auto', '--json'])
  const ui = await $.ui.mount(PANEL)
  expect(await backgroundOf(ui)).toBe('#202830')

  // Each reload reads it again, so an edit to the file shows without a restart. A literal color draws as written,
  // to the ends of its range, with a space after `(`, a comma, or before `)` as Claude Code reads one.
  const literals = ['#abc', '#FFFFFF', 'rgb(0,0,0)', 'rgb(255, 255, 255)', 'rgb( 30,30,40 )', 'ansi256(0)', 'ansi256(255)']
  for (const value of literals) {
    settings['panel.background'] = value
    await reload()
    expect(await backgroundOf(ui)).toBe(value)
  }
  // Each alias draws its color: `black` and `white` as literal colors, so they stay put whatever the theme.
  for (const [alias, color] of [
    ['sidebar', 'composerSidebarBackground'],
    ['black', 'rgb(0,0,0)'],
    ['white', 'rgb(255,255,255)'],
  ]) {
    settings['panel.background'] = alias
    await reload()
    expect(await backgroundOf(ui)).toBe(color)
  }
  settings['panel.background'] = 'auto'
  await reload()
  expect(await backgroundOf(ui)).toBe(LIGHT)
  delete settings['panel.background']
  await reload()
  expect(await backgroundOf(ui)).toBe(LIGHT)
  expect(toasts).toEqual([])
  await ui.unmount()
})

test('a panel.background the panel does not take leaves the color to the theme, and the panel says so once', async ($, on) => {
  const settings: Record<string, unknown> = { 'panel.background': 'ansi:black' }
  const { clock, toasts } = panelWorld(on, { theme: 'dark', settings })
  await startSession($, clock)
  const reload = async () => {
    await $.command.run(COMMAND)
    await $.command.run(COMMAND)
    await clock.advance(1)
    await clock.settle()
  }

  // The panel draws on the theme's color rather than not at all.
  const ui = await $.ui.mount(PANEL)
  expect(await ui.drawn()).toMatchObject(inPanel(DARK))
  await reload()
  expect(await backgroundOf(ui)).toBe(DARK)
  // Past the ends of a literal color's range, a theme key's name, which the panel no longer takes, `subtle`, the
  // color of the panel's own muted text, a misspelled alias, a color's plain name, and a value that is no string.
  const refused = [
    'rgb(256,0,0)',
    'rgb(1,2)',
    'ansi256(256)',
    '#12345',
    '#abcd',
    'inverseText',
    'composerSidebarBackground',
    'text',
    'subtle',
    'sidebr',
    'gray',
    '',
    3,
  ]
  for (const value of refused) {
    settings['panel.background'] = value
    await reload()
    expect(await backgroundOf(ui)).toBe(DARK)
  }
  // Each refused value is said once, however many reloads read it.
  settings['panel.background'] = 'sidebr'
  await reload()
  expect(toasts).toEqual(
    ['ansi:black', ...refused].map(
      value =>
        `projector: panel.background is ${JSON.stringify(value)}, which is not rgb(r,g,b), #rrggbb, ansi256(n), sidebar, black or white, so the panel takes its color from the theme`,
    ),
  )
  await ui.unmount()
})

test('a row’s notes name every other status that applies, and read the same with its drawer open', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  world(on, daemonFiles({ review: ['o/r#10', 'o/r#11', 'o/r#12', 'o/r#14', 'o/r#21', 'o/r#22', 'o/r#23', 'o/r#24'] }))
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)

  // A row's notes are the Text after its title, when it has any; the age comes after them.
  const notesOf = async (title: string) => {
    const texts = await ui.findAll({ type: 'Text' })
    const next = texts[texts.findIndex(found => found.text === title) + 1]
    return next === undefined || next.text === '' || /^\d+[smhd]$/.test(next.text) ? [] : partsOf(next)
  }
  const TITLES = [
    'Change held back',
    'Approved change',
    'Change failing its checks',
    'Change a review is reading',
    'Signed-off change failing its checks',
    'Failing change a review is reading',
    'Change whose run a label cancelled',
    'Approved change whose checks pass',
  ]
  const allNotes = async () => Object.fromEntries(await Promise.all(TITLES.map(async title => [title, await notesOf(title)])))

  expect(await allNotes()).toEqual({
    // A conflict always takes the word, so no note names it; the change request it beat follows, in short.
    'Change held back': [['changes', 'warning'], ' · ', ['findings', 'warning']],
    // Findings are this row's word, so its closed row names only the approval.
    'Approved change': [['approved', 'success']],
    // The word says what the one hold is, so the closed row does not repeat it.
    'Change failing its checks': [],
    // A label the word beat shows too, in its own color: the clean an earlier head left under a running review,
    // and the clean of a signed-off head whose checks fail.
    'Change a review is reading': [['clean', 'success']],
    'Signed-off change failing its checks': [['clean', 'success']],
    // A running review the failing checks beat shows as well, in the orange the drawer draws a reviewer in.
    'Failing change a review is reading': [['reviewing', 'claude']],
    // A run a label cancelled, with nothing run since, is no failure; the row says so last, muted.
    'Change whose run a label cancelled': [['cancelled', 'subtle']],
    // Passing checks follow the approval, in green, and come before the cancelled run's note.
    'Approved change whose checks pass': [
      ['approved', 'success'],
      ' · ',
      ['passing', 'success'],
      ' · ',
      ['cancelled', 'subtle'],
    ],
  })

  // Opening a drawer changes nothing on any row: every row reads as it did closed, its own included.
  const closed = await allNotes()
  for (const key of ['o/r#21', 'o/r#10', 'o/r#11', 'o/r#12', 'o/r#24']) {
    await ui.press({ key: `pr:${key}` })
    await clock.settle()
    expect(await allNotes()).toEqual(closed)
  }

  // A head whose only run was cancelled is ready, not failing, though its gathering job failed after the cancel,
  // and its drawer says its checks were cancelled, muted.
  await ui.press({ key: 'pr:o/r#23' })
  await clock.settle()
  const texts = await ui.findAll({ type: 'Text' })
  expect(texts[texts.findIndex(found => found.text === 'Change whose run a label cancelled') - 1]?.text).toBe('ready')
  const checks = await ui.find({ type: 'Text', text: /^checks cancelled$/ })
  expect(checks?.props.color).toBe('subtle')
  await ui.unmount()
})

test('a press on a pull request’s number opens its drawer, and discuss puts it in the prompt', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const { filled } = world(on, daemonFiles({ fix: ['x/y#7'], review: ['o/r#1'] }))

  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  // The number is a plain button, so no terminal draws a URL beside it.
  expect((await ui.find({ type: 'Button', key: 'pr:x/y#7' }))?.props.label).toBe('y#7')
  expect((await ui.find({ type: 'Button', key: 'pr:o/r#1' }))?.props.label).toBe('r#1')
  // The conflict is the row's status, so its notes name the findings it beat, that it is a draft, in italic,
  // and that its checks pass.
  expect((await ui.find({ type: 'Text', text: 'conflict' }))?.props.color).toBe('error')
  const notes = await ui.find({ type: 'Text', text: /^findings · draft · passing$/ })
  expect(partsOf(notes)).toEqual([['findings', 'warning'], ' · ', ['draft', undefined], ' · ', ['passing', 'success']])
  const draft = (notes?.children ?? []).at(2) as { props: { italic?: boolean } } | undefined
  expect(draft?.props.italic).toBe(true)

  await ui.press({ key: 'pr:x/y#7' })
  await clock.settle()
  // The drawer's facts name no author, whoever wrote the pull request.
  const facts = await ui.find({ type: 'Text', text: /^fixer · fix-branch · \+12 −3 in 2 files · checks passing$/ })
  expect(await ui.find({ type: 'Text', text: /\bby\b/ })).toBeUndefined()
  // What the session does takes its role's color, the branch the palette's cyan, and the size reads as a diff stat:
  // insertions green, deletions red. The checks take theirs, and the files and each `·` keep the default color.
  expect([facts?.props.color, facts?.props.dimColor]).toEqual([undefined, undefined])
  const pieces = (facts?.children ?? []) as (string | { props: { color?: string }; children: string[] })[]
  expect(
    pieces.map(piece => (typeof piece === 'string' ? piece : [piece.children.join(''), piece.props.color])),
  ).toEqual([
    ['fixer', 'ansi256(4)'],
    ' · ',
    ['fix-branch', 'ansi256(6)'],
    ' · ',
    ['+12', 'success'],
    ' ',
    ['−3', 'error'],
    ' in 2 files',
    ' · ',
    ['checks passing', 'success'],
  ])
  // The pull request's age ends its line, so the drawer does not repeat it.
  expect(await ui.find({ type: 'Text', text: /updated 5m ago/ })).toBeUndefined()
  // The drawer starts where the state does: past the three-column labels `r#1` and `y#7` and the gap after them.
  const opened = await ui.find({ key: 'drawer:x/y#7' })
  expect(opened).toBeDefined()
  expect(opened?.props.marginLeft).toBe(4)
  // The files come as one list among the children, so the children are flattened first.
  type Line = { type: string; props?: { key?: string }; children?: unknown[] }
  const lines = ((opened?.children ?? []) as unknown[]).flat() as Line[]
  expect(lines.map(line => line.props?.key ?? line.type)).toEqual([
    'Text',
    'actions:x/y#7',
    'links:x/y#7',
    'file:x/y#7:src/fetch.ts',
    'file:x/y#7:src/[draft]_notes.md',
  ])
  expect(await rowOf(ui, 'actions:x/y#7')).toEqual(['discuss:x/y#7 7 Discuss', 'dismiss:x/y#7 8 Dismiss'])
  const linksOf = async (key: string) => {
    const row = await ui.find({ key: `links:${key}` })
    // A row would wrap a terminal's plain `text (url)` links mid-URL, so each takes its own line.
    expect([row?.props.flexDirection, row?.props.columnGap]).toEqual(['column', undefined])
    return ((row?.children ?? []) as unknown[]).flat().map(part => (part as Line).props?.key)
  }
  expect(await linksOf('x/y#7')).toEqual(['github:x/y#7', 'vercel:x/y#7', 'projector:x/y#7'])
  expect((await ui.find({ key: 'github:x/y#7' }))?.props.text).toBe(`[open in github](${SEVEN})`)
  expect((await ui.find({ key: 'vercel:x/y#7' }))?.props.text).toBe(`[open in vercel](${PREVIEW})`)
  expect((await ui.find({ key: 'projector:x/y#7' }))?.props.text).toBe(`[open in projector](${SUMMARY})`)
  expect(await threadsOf(ui)).toEqual([
    {
      file: 'src/fetch.ts',
      threads: [
        [`${SEVEN}#discussion_r1`, ':40 · grace · P2 · The retry loop never sleeps between attempts, so a flaky server gets hammered'],
      ],
    },
    { file: 'src/[draft]_notes.md', threads: [[`${SEVEN}#discussion_r2`, ':3 · bob · outdated · Why *this*?']] },
  ])

  // discuss is a plain Button, so Enter fills the prompt on the main screen too.
  expect((await ui.find({ type: 'Button', key: 'discuss:x/y#7' }))?.props.plain).toBe(true)
  await ui.press({ key: 'discuss:x/y#7' })
  expect(filled).toEqual(['insert:x/y#7 '])

  await ui.press({ key: 'pr:x/y#7' })
  expect(await ui.find({ key: 'github:x/y#7' })).toBeUndefined()

  // #1's description links no Projector summary, so its drawer's links hold the GitHub link alone.
  await ui.press({ key: 'pr:o/r#1' })
  await clock.settle()
  expect(await linksOf('o/r#1')).toEqual(['github:o/r#1'])
  await ui.unmount()
})

// Each label is its name as GitHub spells it, set off by a `·` like the rest of the facts, in its own color but where
// that color stands too close to the panel's background: GitHub's dark red, lightened toward white on the dark theme's
// near-black, and its yellow, darkened toward black on the light theme's near-white. An ANSI theme's background has no
// shade the panel can know, so it counts as black there: the red only just misses 3:1 on it and is lightened a step,
// while the yellow is left alone. A label whose color is unknown keeps the default color.
for (const [theme, labels] of [
  [
    'dark',
    [
      ['clean', '#0e8a16'],
      ' · ',
      ['good first issue', '#7057ff'],
      ' · ',
      ['Docs', '#fbca04'],
      ' · ',
      ['breaking', '#c1282b'],
      ' · ',
      'legacy',
    ],
  ],
  [
    'light',
    [
      ['clean', '#0e8a16'],
      ' · ',
      ['good first issue', '#7057ff'],
      ' · ',
      ['Docs', '#a38303'],
      ' · ',
      ['breaking', '#b60205'],
      ' · ',
      'legacy',
    ],
  ],
  [
    'light-ansi',
    [
      ['clean', '#0e8a16'],
      ' · ',
      ['good first issue', '#7057ff'],
      ' · ',
      ['Docs', '#fbca04'],
      ' · ',
      ['breaking', '#ba0f12'],
      ' · ',
      'legacy',
    ],
  ],
] as const) {
  test(`a drawer ends its facts with every label in its color, made readable on the ${theme} theme, a clean the row’s word gave way to among them`, async ($, on) => {
    const { clock } = panelWorld(on, { theme, subscriptions: { review: ['o/r#17'] } })
    await startSession($, clock)
    const ui = await $.ui.mount(PANEL)

    // The conflict is the row's word, and the failing checks and the clean label it beat are its notes.
    expect((await ui.find({ type: 'Text', text: 'conflict' }))?.props.color).toBe('error')
    expect(partsOf(await ui.find({ type: 'Text', text: /^failing · clean$/ }))).toEqual([
      ['failing', 'error'],
      ' · ',
      ['clean', 'success'],
    ])

    await ui.press({ key: 'pr:o/r#17' })
    await clock.settle()
    const facts = partsOf(await ui.find({ type: 'Text', text: /^reviewer · .* · checks failing · / }))
    expect(facts.slice(facts.findIndex(piece => piece[0] === 'checks failing'))).toEqual([
      ['checks failing', 'error'],
      ' · ',
      ...labels,
    ])
    await ui.unmount()
  })
}

test('names pull requests by number alone when their one repository is spelled in two cases', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const { filled } = world(on, daemonFiles({ fix: ['O/R#2'], review: ['o/r#1'] }))

  await startSession($, clock)

  // GitHub ignores case in owner and repository names, so `o/r` and `O/R` are one repository.
  const ui = await $.ui.mount(PANEL)
  expect((await ui.find({ type: 'Button', key: 'pr:o/r#1' }))?.props.label).toBe('#1')
  expect((await ui.find({ type: 'Button', key: 'pr:o/r#2' }))?.props.label).toBe('#2')
  await ui.press({ key: 'pr:o/r#2' })
  await clock.settle()
  await ui.press({ key: 'discuss:o/r#2' })
  expect(filled).toEqual(['insert:#2 '])
  await ui.unmount()
})

test('reads a pull request’s threads only while its drawer is open, and only when the poll counted one', async ($, on) => {
  const { clock, commands } = panelWorld(on, { subscriptions: { fix: ['x/y#7'], review: ['o/r#1'] } })
  // The queries the panel sent GitHub since the last call.
  let read = 0
  const fresh = () => {
    const sent = commands.filter(argv => argv[0] === 'gh').map(argv => argv.join(' '))
    const since = sent.slice(read)
    read = sent.length
    return since
  }
  const isThreads = (query: string) => query.includes('comments(')

  await startSession($, clock)
  // Each thread's first comment is a connection of its own, which would cost a point per pull request, so with no
  // drawer open the panel asks GitHub nothing.
  expect(fresh()).toEqual([])

  const ui = await $.ui.mount(PANEL)
  // GitHub counted no open thread on #1, so its drawer asks it nothing.
  await ui.press({ key: 'pr:o/r#1' })
  await clock.settle()
  expect(fresh()).toEqual([])

  // #7's drawer asks for #7's threads alone as it opens, and again on each poll while it stays open.
  await ui.press({ key: 'pr:x/y#7' })
  await clock.settle()
  const [opening, ...rest] = fresh()
  expect(rest).toEqual([])
  expect(opening).toContain('r0: repository(owner: "x", name: "y") { p7: pullRequest(number: 7) { reviewThreads')
  expect(opening).not.toContain('name: "r"')
  expect(isThreads(opening ?? '')).toBe(true)
  await threadsOf(ui)
  expect((await ui.findAll({ type: 'Link' })).map(link => link.props.href)).toEqual([
    `${SEVEN}#discussion_r1`,
    `${SEVEN}#discussion_r2`,
  ])
  await clock.advance(30_000 + TICK)
  await clock.settle()
  expect(fresh().map(isThreads)).toEqual([true])

  // Once it closes, the poll reads no threads.
  await ui.press({ key: 'pr:x/y#7' })
  await clock.settle()
  await clock.advance(30_000 + TICK)
  await clock.settle()
  expect(fresh()).toEqual([])
  await ui.unmount()
})

test('a drawer links the preview `project preview` prints, and asks again on each poll while it stays open', async ($, on) => {
  // Catches a drawer that links without asking the command, shows a link when it exits 66, never asks again once
  // Vercel starts building, keeps an old head's build after a push, or keeps a link the command no longer prints.
  const previews: Record<string, string> = {}
  const { clock, commands } = panelWorld(on, { subscriptions: { fix: ['x/y#7'] }, previews })
  const asked = () => commands.filter(argv => argv[0] === 'project' && argv[1] === 'preview')
  const vercel = async () => (await ui.find({ key: 'vercel:x/y#7' }))?.props.text
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  expect(asked()).toEqual([])

  await ui.press({ key: 'pr:x/y#7' })
  await clock.settle()
  expect(asked()).toEqual([['project', 'preview', 'x/y#7']])
  expect(await vercel()).toBeUndefined()

  previews['x/y#7'] = PREVIEW
  await clock.advance(30_000 + TICK)
  await clock.settle()
  expect(asked().length).toBe(2)
  expect(await vercel()).toBe(`[open in vercel](${PREVIEW})`)

  // Without a branch preview the link is the head's own build, so a push changes it.
  const pushed = 'https://y-abc123-team.vercel.app'
  previews['x/y#7'] = pushed
  await clock.advance(30_000 + TICK)
  await clock.settle()
  expect(asked().length).toBe(3)
  expect(await vercel()).toBe(`[open in vercel](${pushed})`)

  delete previews['x/y#7']
  await clock.advance(30_000 + TICK)
  await clock.settle()
  expect(asked().length).toBe(4)
  expect(await vercel()).toBeUndefined()
  await ui.unmount()
})

/** An unresolved thread as GitHub answers it, whose first comment is `discussion_r<at>` on x/y#7. */
const threadNode = (path: string, line: number | null, body: string, login: string | null, at: number) => ({
  isResolved: false,
  isOutdated: false,
  path,
  line,
  comments: {
    nodes: [{ url: `${SEVEN}#discussion_r${at}`, bodyText: body, author: login === null ? null : { login } }],
  },
})

/** A panel with x/y#7's drawer open, listing `nodes` as its threads. */
async function drawerListing($: Engine, on: On, nodes: unknown[]) {
  const { clock } = panelWorld(on, {
    subscriptions: { fix: ['x/y#7'], review: ['o/r#1'] },
    github: query =>
      ran(query.includes('comments(') ? JSON.stringify({ data: { r0: { p7: { reviewThreads: { nodes } } } } }) : answer(query)),
  })

  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'pr:x/y#7' })
  await clock.settle()
  return ui
}

test('collapses each file in a drawer to its name and count, until a press opens it', async ($, on) => {
  const ui = await drawerListing($, on, [
    threadNode('src/a.ts', 1, 'First', 'ann', 1),
    threadNode('src/b.ts', 2, 'Second', 'ann', 2),
    threadNode('src/a.ts', 3, 'Third', 'bob', 3),
  ])
  const files = async () => (await fileLinesOf(ui)).map(file => file.text)
  const links = async () => (await ui.findAll({ type: 'Link' })).map(link => link.props.href)

  // Each file counts its own findings, the only count the panel draws, and no thread draws until its file opens.
  expect(await files()).toEqual(['+ src/a.ts 2 findings', '+ src/b.ts 1 finding'])
  expect(await links()).toEqual([])
  const toggle = await ui.find({ type: 'Button', key: 'toggle-file:x/y#7:src/a.ts' })
  const parts = (toggle?.children ?? []) as (string | { props?: { color?: string } })[]
  expect(parts.flatMap(part => (typeof part === 'string' ? [] : [part.props?.color]))).toEqual(['warning'])

  // A press opens that file alone, and another closes it.
  await ui.press({ key: 'toggle-file:x/y#7:src/a.ts' })
  expect(await files()).toEqual(['- src/a.ts 2 findings', '+ src/b.ts 1 finding'])
  expect(await links()).toEqual([`${SEVEN}#discussion_r1`, `${SEVEN}#discussion_r3`])
  await ui.press({ key: 'toggle-file:x/y#7:src/b.ts' })
  expect(await links()).toEqual([`${SEVEN}#discussion_r1`, `${SEVEN}#discussion_r3`, `${SEVEN}#discussion_r2`])
  await ui.press({ key: 'toggle-file:x/y#7:src/a.ts' })
  expect(await files()).toEqual(['+ src/a.ts 2 findings', '- src/b.ts 1 finding'])
  expect(await links()).toEqual([`${SEVEN}#discussion_r2`])
  await ui.unmount()
})

/** A panel listing x/y#7 and o/r#2, with no drawer open, whose drawers each list one thread on `src/a.ts`. */
async function twoDrawersListing($: Engine, on: On) {
  const nodes = [threadNode('src/a.ts', 1, 'First', 'ann', 1)]
  const { clock } = panelWorld(on, {
    subscriptions: { fix: ['x/y#7'], review: ['o/r#2'] },
    github: query =>
      ran(
        query.includes('comments(')
          ? JSON.stringify({
              data: { r0: { p7: { reviewThreads: { nodes } }, p2: { reviewThreads: { nodes } } } },
            })
          : answer(query),
      ),
  })
  await startSession($, clock)
  return { clock, ui: await $.ui.mount(PANEL) }
}

test('keeps a drawer’s open file open through a poll, and starts another pull request’s drawer collapsed', async ($, on) => {
  const { clock, ui } = await twoDrawersListing($, on)

  await ui.press({ key: 'pr:x/y#7' })
  await clock.settle()
  await ui.press({ key: 'toggle-file:x/y#7:src/a.ts' })
  await clock.advance(30_000 + TICK)
  await clock.settle()
  expect(await ui.findAll({ type: 'Link' })).toHaveLength(1)

  await ui.press({ key: 'pr:o/r#2' })
  await clock.settle()
  expect((await ui.find({ type: 'Button', key: 'toggle-file:o/r#2:src/a.ts' }))?.text).toBe('+ src/a.ts 1 finding')
  expect(await ui.findAll({ type: 'Link' })).toHaveLength(0)
  await ui.unmount()
})

test('starts a drawer’s files collapsed each time it opens, and keeps them while it stays open', async ($, on) => {
  const { clock, ui } = await twoDrawersListing($, on)
  const press = async (key: string) => {
    await ui.press({ key })
    await clock.settle()
  }
  const fileOfSeven = async () => (await ui.find({ type: 'Button', key: 'toggle-file:x/y#7:src/a.ts' }))?.text
  const openFile = async () => {
    await press('toggle-file:x/y#7:src/a.ts')
    expect(await fileOfSeven()).toBe('- src/a.ts 1 finding')
  }

  // Closing the drawer and pressing its line again opens it collapsed.
  await press('pr:x/y#7')
  await openFile()
  await press('pr:x/y#7')
  await press('pr:x/y#7')
  expect(await fileOfSeven()).toBe('+ src/a.ts 1 finding')
  expect(await ui.findAll({ type: 'Link' })).toHaveLength(0)

  // So does coming back from another drawer in which no file was opened.
  await openFile()
  await press('pr:o/r#2')
  await press('pr:x/y#7')
  expect(await fileOfSeven()).toBe('+ src/a.ts 1 finding')

  // Collapsing the pull requests keeps the open drawer, below their line, so its file stays open.
  await openFile()
  await press('count:pr')
  expect(await fileOfSeven()).toBe('- src/a.ts 1 finding')

  // A label that opens the drawer anew starts it collapsed, as its line does.
  await press('open:o/r#2')
  await press('open:x/y#7')
  expect(await fileOfSeven()).toBe('+ src/a.ts 1 finding')
  await ui.unmount()
})

test('cuts a thread’s line to the drawer’s width, so a line that fits stays whole', async ($, on) => {
  // The drawer starts past the label `y#7` and the gap after it, and a thread sits two columns inside its file.
  const width = COLUMNS - 4 - 2
  const lead = ':8 · ann · '
  const fits = 'x'.repeat(width - lead.length)
  const ui = await drawerListing($, on, [
    threadNode('src/a.ts', 8, fits, 'ann', 1),
    threadNode('src/a.ts', 8, `${fits}y`, 'ann', 2),
  ])

  const [file] = await threadsOf(ui)
  const shown = (file?.threads ?? []).map(thread => thread[1])
  expect(shown).toEqual([`${lead}${fits}`, `${lead}${fits.slice(0, -1)}…`])
  expect(shown.map(line => line?.length)).toEqual([width, width])
  await ui.unmount()
})

test('gathers a drawer’s threads under their files, each file where its oldest thread comes', async ($, on) => {
  const ui = await drawerListing($, on, [
    threadNode('src/audio/player.ts', 120, 'A failed retry blocks other downloads', 'grace', 1),
    threadNode('docs/notes.md', null, 'Why this file?', 'bob', 2),
    threadNode('src/audio/player.ts', 188, 'A background refresh can overwrite a newer file', 'grace', 3),
    threadNode('src/audio/player.ts', 154, 'Reloading a playlist can reset its volume', 'bob', 4),
    threadNode('docs/empty.md', null, '', null, 5),
  ])

  // A thread keeps its place within its file, so the lines stay oldest first rather than sorted by number, and a
  // comment on a whole file, which has no line, still has text for its link.
  expect(await threadsOf(ui)).toEqual([
    {
      file: 'src/audio/player.ts',
      threads: [
        [`${SEVEN}#discussion_r1`, ':120 · grace · A failed retry blocks other downloads'],
        [`${SEVEN}#discussion_r3`, ':188 · grace · A background refresh can overwrite a newer file'],
        [`${SEVEN}#discussion_r4`, ':154 · bob · Reloading a playlist can reset its volume'],
      ],
    },
    { file: 'docs/notes.md', threads: [[`${SEVEN}#discussion_r2`, 'file · bob · Why this file?']] },
    { file: 'docs/empty.md', threads: [[`${SEVEN}#discussion_r5`, 'file']] },
  ])
  await ui.unmount()
})

test('keeps listing a drawer’s threads when GitHub cannot say what they are now', async ($, on) => {
  let isOffline = false
  const offline = { ...ran(''), exitCode: 1, stderr: 'error connecting to api.github.com\n' }
  const { clock } = panelWorld(on, {
    subscriptions: { fix: ['x/y#7'], review: ['o/r#1'] },
    github: query => (isOffline && query.includes('comments(') ? offline : ran(answer(query))),
  })

  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'pr:x/y#7' })
  await clock.settle()
  await threadsOf(ui)
  expect(await ui.findAll({ type: 'Link' })).toHaveLength(2)

  isOffline = true
  await clock.advance(30_000 + TICK)
  await clock.settle()
  expect(await ui.findAll({ type: 'Link' })).toHaveLength(2)
  await ui.unmount()
})

test('ends each pull request’s line with its age, in one column as wide as the widest', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  world(on, daemonFiles({ fix: ['x/y#7'], review: ['o/r#1', 'o/r#2'] }))

  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  // Ages of different widths sit right-aligned in one column, so the titles and notes before them line up.
  const ages = await Promise.all(['o/r#1', 'o/r#2', 'x/y#7'].map(key => ui.find({ key: `age:${key}` })))
  expect(ages.map(age => [age?.props.width, age?.props.justifyContent])).toEqual([
    [3, 'flex-end'],
    [3, 'flex-end'],
    [3, 'flex-end'],
  ])
  expect((await ui.find({ type: 'Text', text: /^45s$/ }))?.props.color).toBe('subtle')
  expect((await ui.find({ type: 'Text', text: /^5m$/ }))?.props.color).toBe('subtle')
  // A pull request GitHub gave no time for shows no age.
  expect(ages[0]?.text).toBe('')
  await ui.unmount()
})

test('lists your pull requests first, then everyone else’s by author, naming theirs before the title', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const { commands } = world(on, daemonFiles({ fix: ['x/y#7'], review: ['o/r#4', 'o/r#9', 'o/r#5', 'o/r#6'] }))

  await startSession($, clock)

  // The operator is the login the daemon's `daemon.json` names, so the panel asks GitHub nothing for it.
  expect(commands.filter(argv => argv[0] === 'gh')).toEqual([])

  const ui = await $.ui.mount(PANEL)
  // Yours by repository, each repository's newest first, whatever order they came in; then bob's, then grace's two,
  // newest first, with nothing between the groups.
  const keys = (await ui.findAll({ type: 'Button' })).map(button => button.key ?? '').filter(key => key.startsWith('pr:'))
  expect(keys).toEqual(['pr:o/r#9', 'pr:x/y#7', 'pr:o/r#5', 'pr:o/r#6', 'pr:o/r#4'])
  // The header counts your pull requests apart from the review requests, everyone else's.
  expect(await headerOf(ui)).toMatch(/^\/projector +2 pull requests · 3 review requests  \d+s$/)
  // A blank line sets the review requests apart from yours, and only that one.
  const texts = (await ui.findAll({ type: 'Text' })).map(found => found.text)
  expect(texts.filter(text => text === ' ')).toEqual([' '])
  const gap = texts.indexOf(' ')
  expect(texts.slice(0, gap)).not.toContain('bob')
  expect(texts.slice(gap)).toContain('bob')

  // Only someone else's line names its author, in `subtle`, in a column as wide as the longest login.
  expect(await ui.find({ key: 'author:x/y#7' })).toBeUndefined()
  expect(await ui.find({ key: 'author:o/r#9' })).toBeUndefined()
  const authors = await Promise.all(['o/r#5', 'o/r#4', 'o/r#6'].map(key => ui.find({ key: `author:${key}` })))
  expect(authors.map(author => [author?.text, author?.props.width])).toEqual([
    ['bob', 5],
    ['grace', 5],
    ['grace', 5],
  ])
  for (const name of await ui.findAll({ type: 'Text', text: /^(bob|grace)$/ })) expect(name.props.color).toBe('subtle')
  await ui.unmount()
})

test('your pull requests and the review requests collapse apart, yours always first', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  world(on, daemonFiles({ fix: ['x/y#7'], review: ['o/r#4', 'o/r#9', 'o/r#5', 'o/r#20', 'o/r#6'] }))
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  /** The panel's lines, a pull request by its key and a collapsed section by what it reads. */
  const lines = async () => {
    const buttons = (await ui.findAll({ type: 'Button' })).filter(button => /^(pr|expand):/.test(button.key ?? ''))
    return Promise.all(
      buttons.map(async button =>
        button.key?.startsWith('expand:') === true
          ? ((await ui.find({ key: `collapsed:${button.key.slice('expand:'.length)}` }))?.text ?? '')
          : (button.key ?? ''),
      ),
    )
  }

  // GitHub names no author for a deleted account's pull request, which is someone else's, so it is a review request.
  expect(await headerOf(ui)).toMatch(/^\/projector +2 pull requests · 4 review requests  \d+s$/)

  // The review requests collapse to one line under your pull requests, listing them in their rows' order.
  await ui.press({ key: 'count:review' })
  expect(await lines()).toEqual(['pr:o/r#9', 'pr:x/y#7', '+ r#20 r#5 r#6 r#4'])
  expect(await headerOf(ui)).toMatch(/^\/projector +2 pull requests · 4 review requests  \d+s$/)

  // Yours collapse apart from them, and their line still comes first.
  await ui.press({ key: 'count:pr' })
  expect(await lines()).toEqual(['+ r#9 y#7', '+ r#20 r#5 r#6 r#4'])
  // The blank line still sets the two collapsed lines apart.
  const collapsed = (await ui.findAll({ type: 'Text' })).map(found => found.text)
  expect(collapsed.slice(collapsed.indexOf('y#7'), collapsed.indexOf('y#7') + 3)).toEqual(['y#7', ' ', '+'])

  // A label opens its drawer under its own section's line.
  await ui.press({ key: 'open:o/r#4' })
  const boxes = (await ui.findAll({ type: 'Box' })).map(box => box.key ?? '')
  expect(boxes.filter(key => key === 'collapsed:review' || key.startsWith('drawer:'))).toEqual([
    'collapsed:review',
    'drawer:o/r#4',
  ])

  // Expanding the review requests leaves yours collapsed, and the drawer moves back to its row.
  await ui.press({ key: 'expand:review' })
  expect(await lines()).toEqual(['+ r#9 y#7', 'pr:o/r#20', 'pr:o/r#5', 'pr:o/r#6', 'pr:o/r#4'])
  expect(await ui.find({ key: 'drawer:o/r#4' })).toBeDefined()
  await ui.press({ key: 'count:pr' })
  expect(await lines()).toEqual(['pr:o/r#9', 'pr:x/y#7', 'pr:o/r#20', 'pr:o/r#5', 'pr:o/r#6', 'pr:o/r#4'])
  await ui.unmount()
})

/** Records each toast the panel shows. */
function toastsOf(on: On): string[] {
  const toasts: string[] = []
  on('ui.toast', ($, e) => {
    toasts.push(e.text)
    return { value: undefined }
  })
  return toasts
}

test('a pull request’s drawer closes when its line leaves the panel, so it does not open again when the line returns', async ($, on) => {
  const { clock, files } = watchWorld(on, {
    files: { [SUBSCRIPTIONS]: 'x/y#7 fix\n', ...cached('x/y', given('x/y', 7)) },
  })
  await startSession($, clock)
  // Hiding and showing the panel reloads it.
  const reload = async () => {
    await $.command.run(COMMAND)
    await $.command.run(COMMAND)
    await clock.advance(1)
    await clock.settle()
  }

  const ui = await $.ui.mount(PANEL)
  // Dropped from a terminal while its drawer is open, the pull request leaves the panel.
  await ui.press({ key: 'pr:x/y#7' })
  files[SUBSCRIPTIONS] = 'x/y#7 fix\n!x/y#7 fix\n'
  await reload()
  expect(await ui.find({ type: 'Text', text: 'Conflicting change' })).toBeUndefined()
  // Subscribing to it again brings its line back with the drawer closed.
  files[SUBSCRIPTIONS] = 'x/y#7 fix\n'
  await reload()
  expect(await ui.find({ type: 'Text', text: 'Conflicting change' })).toBeDefined()
  expect(await ui.find({ key: 'github:x/y#7' })).toBeUndefined()

  // So does dismissing it from its drawer.
  await ui.press({ key: 'pr:x/y#7' })
  await ui.press({ key: 'dismiss:x/y#7' })
  await ui.press({ key: 'confirm:x/y#7' })
  await clock.settle()
  expect(await ui.find({ type: 'Text', text: 'Conflicting change' })).toBeUndefined()
  files[SUBSCRIPTIONS] = 'x/y#7 fix\n'
  await reload()
  expect(await ui.find({ type: 'Text', text: 'Conflicting change' })).toBeDefined()
  expect(await ui.find({ key: 'github:x/y#7' })).toBeUndefined()
  await ui.unmount()
})

/**
 * What the session does with a pull request, as its open drawer's facts line
 * starts: each word with its color, and the `and` between.
 */
async function rolesOf(ui: Pick<Mounted, 'find'>, key: string) {
  const drawer = await ui.find({ key: `drawer:${key}` })
  const facts = ((drawer?.children ?? []) as { children?: unknown[] }[])[0]
  type Piece = string | { props: { color?: string }; children: string[] }
  const pieces = (facts?.children ?? []) as Piece[]
  const roles = pieces.slice(0, pieces.findIndex(piece => piece === ' · '))
  return roles.map(piece => (typeof piece === 'string' ? piece : [piece.children.join(''), piece.props.color]))
}

test('opening one drawer closes the one that was open', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  world(on, daemonFiles({ fix: ['x/y#7'], review: ['o/r#1'] }))

  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'pr:x/y#7' })
  expect(await rolesOf(ui, 'x/y#7')).toEqual([['fixer', 'ansi256(4)']])
  await ui.press({ key: 'pr:o/r#1' })
  expect(await ui.find({ key: 'github:o/r#1' })).toBeDefined()
  expect(await ui.find({ key: 'github:x/y#7' })).toBeUndefined()
  // The reviewer takes the theme's `claude` orange, as the fixer takes the palette's blue.
  expect(await rolesOf(ui, 'o/r#1')).toEqual([['reviewer', 'claude']])
  await ui.unmount()
})

test('lists a pull request the session both fixes and reviews once, and counts it once', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  world(on, daemonFiles({ fix: ['o/r#1'], review: ['o/r#1'] }))

  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  // The header counts its one line once, in the singular.
  expect(await headerOf(ui)).toMatch(/^\/projector +1 pull request  \d+s$/)
  await ui.press({ key: 'pr:o/r#1' })
  expect(await ui.find({ type: 'Text', text: /^fixer and reviewer/ })).toBeDefined()
  // Each role takes its own color, and the `and` between them the default color.
  expect(await rolesOf(ui, 'o/r#1')).toEqual([['fixer', 'ansi256(4)'], ' and ', ['reviewer', 'claude']])
  await ui.unmount()
})

test('`/projector` only shows or hides the panel, whatever follows it', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const { commands } = world(on, { ...cached('x/y', given('x/y', 7)) })

  // Arguments that read as a subscription line subscribe the session to nothing.
  await $.command.run({ ...COMMAND, args: 'x/y#7 fix' })
  await clock.advance(1)
  await clock.settle()

  const ui = await $.ui.mount(PANEL)
  expect(await ui.find({ type: 'Text', text: ` ${TAGLINE}` })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: 'Conflicting change' })).toBeUndefined()
  // Showing the panel reads its settings and artifact catalog without changing subscriptions.
  expect(commands.filter(argv => !['project config get', 'project artifact panel'].includes(argv.slice(0, 3).join(' ')))).toEqual([])
  await ui.unmount()
})

test('draws over a snapshot an earlier version left in the session', async ($, on) => {
  const clock = mock.clock(on)
  mock.env(on, { HOME })
  world(on, daemonFiles({ review: ['o/r#1'] }))
  const earlier = { watching: [], reviewing: [], fetchedAt: null, error: null }
  on('state.get', { plugin: 'projector', key: 'panelSnapshot' }, () => ({
    value: { value: earlier as never, version: 1 },
  }))

  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  expect(await ui.find({ type: 'Text', text: 'Looking for pull requests…' })).toBeDefined()
  await ui.unmount()
})

test('draws over a snapshot whose labels an earlier version kept as names alone', async ($, on) => {
  const clock = mock.clock(on)
  mock.env(on, { HOME })
  world(on, daemonFiles({ review: ['o/r#1'] }))
  const row = { pr: { repo: 'o/r', number: 1, title: 'Signed-off change', labels: ['clean'] }, roles: ['reviewing'] }
  const earlier = { rows: [row], viewer: null, fetchedAt: null, error: null }
  on('state.get', { plugin: 'projector', key: 'panelSnapshot' }, () => ({
    value: { value: earlier as never, version: 1 },
  }))

  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  expect(await ui.find({ type: 'Text', text: 'Looking for pull requests…' })).toBeDefined()
  await ui.unmount()
})

test('shows its tagline, one space in and in the subtle color, when the session subscribes to no open pull request', async ($, on) => {
  const clock = mock.clock(on)
  mock.env(on, { HOME })
  world(on, {})

  await $.command.run(COMMAND)
  await clock.advance(1)
  await clock.settle()

  const ui = await $.ui.mount(PANEL)
  // `dimColor` does not dim in every terminal, so the tagline takes the theme's subtle color.
  expect((await ui.find({ type: 'Text', text: ` ${TAGLINE}` }))?.props.color).toBe('subtle')
  expect(await ui.find({ type: 'Text', text: /No open pull requests/ })).toBeUndefined()
  // With nothing to count, the header is `/projector` and the reload's age alone, at the right of the panel's line,
  // and the tagline is the line under it, in the panel.
  const header = await ui.find({ type: 'Text', text: /^\/projector +\d+s$/ })
  expect(header?.text.length).toBe(EDGE)
  expect(header?.props.color).toBe('subtle')
  expect((await ui.findAll({ type: 'Text' })).map(found => found.text)).toEqual([
    header?.text,
    ` ${TAGLINE}`,
    'ctrl+x tab to focus'.padStart(EDGE),
  ])
  expect(await ui.drawn()).toMatchObject(inPanel('inverseText'))
  await ui.unmount()

  const desktop = await $.ui.mount({ ...PANEL, surface: 'desktop' })
  const texts = (await desktop.findAll({ type: 'Text' })).map(found => found.text)
  expect(texts).toEqual([` ${TAGLINE}`])
  expect(await desktop.find({ key: 'panel' })).toBeUndefined()
  await desktop.unmount()
})

const STORE = `${HOME}/.local/state/projector/inbox/${SESSION}`
/** What the CLI says, exiting 75, when another command holds the store's lock. */
const BUSY = `another command holds ${STORE}/.lock; try again once it finishes`
const TICK = 5_000

type HeldQuestion = Omit<Question, 'session'>
type HeldNotice = Omit<Notice, 'session'>
type HeldRequest = Omit<Request, 'session'>
type HeldMessage = Omit<MessageItem, 'session'>
type Held = HeldQuestion | HeldNotice | HeldRequest | HeldMessage
type Clock = ReturnType<typeof mock.clock>

const HOUR = 3_600_000

const held = (fields: Partial<HeldQuestion> = {}): HeldQuestion => ({
  ref: '1',
  kind: 'question',
  number: 1,
  pr: 'x/y#7',
  postedAt: NOW - 120_000,
  subject: 'Decline the finding?',
  detail: 'The loop caps retries at three.',
  choices: ['Decline it', 'Add a budget'],
  ...fields,
})

const notice = (fields: Partial<HeldNotice> = {}): HeldNotice => ({
  ref: '2',
  kind: 'notice',
  number: 2,
  pr: 'x/y#7',
  postedAt: NOW - 60_000,
  subject: 'Force-pushed #7 to drop a stray file',
  detail: 'The file held a debug token.',
  ...fields,
})

const requested = (fields: Partial<HeldRequest> = {}): HeldRequest => ({
  ref: '3',
  kind: 'request',
  number: 3,
  pr: null,
  postedAt: NOW - 30_000,
  subject: 'Test the gutters',
  detail: '1. Open Fyra.',
  choices: ['Looks good', 'Some feedback'],
  ...fields,
})

/** A message you sent about a pull request or the session, as `project inbox discuss` without a number posts it. */
const messageItem = (fields: Partial<HeldMessage> = {}): HeldMessage => ({
  ref: '4',
  kind: 'message',
  number: 4,
  pr: null,
  postedAt: NOW - 10_000,
  subject: 'About this session',
  detail: '',
  messages: [{ text: 'Why the retry?', at: NOW - 10_000 }],
  ...fields,
})

/** A message you sent about an item, not yet delivered. */
const yours = (text: string, at = NOW - 1_000): Message => ({ text, at })

/** A held item when it is a request, so a test reads a request's own fields. */
const heldRequest = (item: Held | undefined): HeldRequest | undefined => (item?.kind === 'request' ? item : undefined)

/** An item with the named fields cleared. */
const without = <T extends Held>(item: T, ...keys: string[]): T =>
  Object.fromEntries(Object.entries(item).filter(([key]) => !keys.includes(key))) as T

/** A question or request with its answer and claim cleared, as `reopen` leaves it. */
const reopened = <T extends HeldQuestion | HeldRequest>(item: T): T => without(item, 'answer', 'claim')

/** `project inbox`, answered from items held in memory the way the CLI keeps them. */
function questionStore(clock: Clock, seed: readonly Held[], entries: readonly Entry[] = []) {
  const store = new Map<string, Held>()
  const times = new Map<string, number>()
  /** How the tools' commands fail: an exit code and its message, or `rejection` when the command never finishes. */
  const refusal: { code?: number; message?: string; rejection?: string } = {}
  /**
   * How many of the next `list` commands fail, how many run past the CLI's
   * timeout, and how many of the next item commands find the lock held.
   */
  const failing = { lists: 0, hangs: 0, locks: 0 }
  /** A write that lands while the next `list` runs, after that list read the store. */
  const during: { list?: () => void } = {}
  let writes = 0
  let posted = 0
  const put = (item: Held) => {
    writes += 1
    store.set(item.ref, item)
    times.set(item.ref, writes)
    return item
  }
  for (const item of seed) put(item)

  const failed = (exitCode: number, message: string): Ran => ({ ...ran(''), exitCode, stderr: `project: ${message}\n` })
  const printed = (item: Held, extra: Record<string, unknown> = {}) =>
    ran(JSON.stringify({ schema_version: 2, ...extra, item }))
  const flag = (args: readonly string[], name: string) => {
    const joined = args.find(arg => arg.startsWith(`--${name}=`))
    if (joined !== undefined) return joined.slice(name.length + 3)
    const at = args.indexOf(`--${name}`)
    return at === -1 ? undefined : args[at + 1]
  }
  /** Whether an open request's start waits for its `STARTED` line, as the CLI owes it. */
  const owesStart = (item: Held): item is HeldRequest =>
    item.kind === 'request' && item.answer === undefined && item.started !== undefined && item.started.deliveredAt === undefined
  /** Whether an open item of any kind waits for its `UNCLEAR` line, as the CLI owes it. */
  const owesUnclear = (item: Held) =>
    item.answer === undefined && item.unclear !== undefined && item.unclear.deliveredAt === undefined
  /** An item without `unclear` and without a claim on its `UNCLEAR` line, as a revision leaves it. */
  const unmarked = <T extends Held>(item: T): T =>
    without(item, 'unclear', ...(item.claim?.line === 'unclear' ? ['claim'] : []))
  /** The index of the oldest message you sent not yet delivered, as the CLI owes it; -1 for none. */
  const owedMessage = (item: Held) => item.messages?.findIndex(said => said.deliveredAt === undefined) ?? -1
  const textOf = (item: Held) => {
    const { answer, ref, subject } = item
    if (item.claim?.line === 'discuss') return `DISCUSS ${ref} ${subject} → ${item.messages?.[item.claim.entry ?? 0]?.text ?? ''}`
    // A notice owes no other line but `UNCLEAR`.
    if (item.claim?.line === 'unclear' || item.kind === 'notice') return `UNCLEAR ${ref} ${subject}`
    if (item.kind === 'request' && item.claim?.line === 'started') {
      return `STARTED ${ref} ${subject} → ${item.started?.action ?? ''}`
    }
    // A message item owes nothing but `DISCUSS`.
    if (item.kind !== 'message' && item.restoredAt !== undefined) return `RESTORED ${ref} ${subject}`
    if (answer !== undefined && 'letter' in answer) return `ANSWER ${ref}.${answer.letter} ${subject} → ${answer.text}`
    if (answer !== undefined && ('done' in answer || 'declined' in answer)) {
      const said = answer.text === undefined ? '' : ` → ${answer.text}`
      return `${'done' in answer ? 'DONE' : 'DECLINED'} ${ref} ${subject}${said}`
    }
    return `DISMISSED ${ref} ${subject}`
  }

  const run = (argv: string[]): Outcome | Promise<Outcome> => {
    const [, group, command = '', ...args] = argv
    const time = clock.now()
    if (group !== 'inbox') return failed(2, `invalid choice: '${group ?? ''}'`)
    // A repository inbox entry, such as r1, is the CLI's to record and seal; the panel only runs the command.
    if (args[0]?.startsWith('r') === true) return ran(JSON.stringify({ item: {} }))
    if (command === 'list') {
      if (failing.hangs > 0) {
        failing.hangs -= 1
        return { deny: 'project timed out after 15000 ms' }
      }
      if (failing.lists > 0) {
        failing.lists -= 1
        return failed(1, 'the store could not be read')
      }
      const items = [...store.values()].map(one => ({ ...one, session: SESSION }))
      // An entry snoozed until a time that has passed lists as open again, as the CLI works it out from the clock.
      const awake = entries.map(entry =>
        entry.state === 'snoozed' && entry.snoozed_until !== undefined && time >= entry.snoozed_until
          ? { ...entry, state: 'open' as const }
          : entry,
      )
      const listed = ran(JSON.stringify({ schema_version: 2, items: [...items, ...awake] }))
      const write = during.list
      if (write === undefined) return listed
      delete during.list
      return clock
        .sleep(10)
        .then(() => {
          write()
          return clock.sleep(10)
        })
        .then(() => listed)
    }
    if (['ask', 'tell', 'request', 'withdraw', 'revise', 'restore'].includes(command)) {
      if (refusal.rejection !== undefined) return { deny: refusal.rejection }
      if (refusal.code !== undefined) return failed(refusal.code, refusal.message ?? '')
    }
    if (command === 'ask' || command === 'tell' || command === 'request') {
      posted += 1
      const ref = String(posted)
      const agentId = flag(args, 'agent')
      const common = {
        ref,
        number: posted,
        pr: flag(args, 'pr') ?? null,
        postedAt: time,
        subject: args[args.indexOf('--') + 1] ?? '',
        detail: flag(args, 'detail') ?? '',
        ...(agentId === undefined ? {} : { agentId }),
      }
      const options = args.filter(arg => arg.startsWith('--option=')).map(arg => arg.slice('--option='.length))
      const start = flag(args, 'start')
      put(
        command === 'ask'
          ? { ...common, kind: 'question', choices: [flag(args, 'recommend') ?? '', ...options] }
          : command === 'tell'
            ? { ...common, kind: 'notice' }
            : {
                ...common,
                kind: 'request',
                ...(start === undefined ? {} : { start }),
                ...(options.length === 0 ? {} : { choices: options }),
              },
      )
      return ran(`${ref}\n`)
    }

    const written = args[0] ?? ''
    const ref = command === 'answer' ? written.slice(0, written.lastIndexOf('.')) : written
    const item = store.get(ref)
    if (item === undefined) return failed(66, `no item ${ref}`)
    if (failing.locks > 0) {
      failing.locks -= 1
      return failed(75, BUSY)
    }
    if (item.answer !== undefined && ['answer', 'dismiss', 'done', 'decline', 'withdraw', 'revise', 'snooze'].includes(command)) {
      return failed(65, `${ref} is already answered`)
    }
    if (command === 'restore') {
      if (item.answer === undefined) {
        if (item.snoozedUntil === undefined || time >= item.snoozedUntil) {
          return failed(65, `${ref} is open, so there is nothing to restore`)
        }
        return printed(put(without(item, 'snoozedUntil', 'snoozedAt')))
      }
      if ('withdrawn' in item.answer) {
        return failed(65, `${ref} was withdrawn by the agent that posted it, so it is that agent's to post again`)
      }
      if (!('dismissed' in item.answer)) return failed(65, `${ref} is already answered`)
      const restored = without(item, 'answer', 'deliveredAt', 'claim')
      const isAnswerable = restored.kind === 'question' || restored.kind === 'request'
      if (isAnswerable && (item.deliveredAt !== undefined || 'claim' in item)) {
        return printed(put({ ...restored, restoredAt: time }))
      }
      return printed(put(restored))
    }
    // Dismissing or answering an item drops word of a restore not yet claimed, as the CLI does, and word that you
    // don't understand it unless a deliverer holds that word. A claimed message of yours keeps its claim too.
    const isUnclearClaimed = item.claim?.line === 'unclear'
    const isHeld = isUnclearClaimed || item.claim?.line === 'discuss'
    const awake = without(
      item,
      'snoozedUntil',
      'snoozedAt',
      'restoredAt',
      ...(isHeld ? [] : ['claim']),
      ...(isUnclearClaimed ? [] : ['unclear']),
    )
    const isUnsaid = 'restoredAt' in item && !('claim' in item)
    if (command === 'dismiss') {
      const answer = { dismissed: true as const, answeredAt: time }
      const isDelivered = awake.kind === 'notice' || awake.kind === 'message' || isUnsaid
      const declined = awake.kind === 'request' ? { declined: true as const } : {}
      const recorded = { ...awake, answer: { ...answer, ...declined } } as Held
      return printed(put(isDelivered ? { ...recorded, deliveredAt: time } : recorded))
    }
    if (command === 'start' || command === 'ready' || command === 'block') {
      if (awake.kind !== 'request') return failed(65, `${ref} is a ${awake.kind}, and only a request can be marked ${command}`)
      if (item.answer !== undefined) return failed(65, `${ref} is already resolved`)
      if (command === 'start') {
        if (item.kind !== 'request' || item.start === undefined) return failed(65, `${ref} has no start action`)
        if (flag(args, 'action') !== item.start) {
          return failed(65, `${ref}'s start action is now '${item.start}'; read it and press start again`)
        }
        return printed(put({ ...without(item, 'progress'), started: { action: item.start, startedAt: time } }))
      }
      if (item.kind !== 'request' || item.started === undefined || item.progress !== undefined) {
        return failed(65, `${ref} is not started`)
      }
      const reason = flag(args, 'reason')
      const progress =
        command === 'ready'
          ? { state: 'ready' as const, at: time }
          : { state: 'blocked' as const, ...(reason === undefined ? {} : { reason }), at: time }
      return printed(put({ ...item, progress }))
    }
    if (command === 'done' || command === 'decline') {
      if (awake.kind !== 'request') return failed(65, `${ref} is a ${awake.kind}, and only a request can be marked ${command}`)
      const said = flag(args, 'text')
      const text = said === undefined ? {} : { text: said }
      const answer =
        command === 'done'
          ? { done: true as const, ...text, answeredAt: time }
          : { dismissed: true as const, declined: true as const, ...text, answeredAt: time }
      return printed(put({ ...awake, answer }))
    }
    if (command === 'withdraw') {
      const answer = { dismissed: true as const, withdrawn: true as const, answeredAt: time }
      return printed(put({ ...awake, answer, deliveredAt: time }))
    }
    if (command === 'snooze') {
      const minutes = Number(flag(args, 'for') ?? 60)
      return printed(put({ ...item, snoozedAt: time, snoozedUntil: time + minutes * 60_000 }))
    }
    if (command === 'unclear') {
      if (item.answer !== undefined) return failed(65, `${ref} is already resolved`)
      if (item.unclear !== undefined) return failed(65, `${ref} is already marked unclear; its agent has yet to revise it`)
      if (flag(args, 'subject') !== item.subject || flag(args, 'detail') !== item.detail) {
        return failed(65, `${ref} was revised since you read it; read it and press I don't understand again`)
      }
      return printed(put({ ...item, unclear: { at: time } }))
    }
    // An item owes its answer, outcome, `RESTORED`, or `STARTED` before its `UNCLEAR`, and that before a message of
    // yours, `DISCUSS`. A notice owes only `UNCLEAR` and `DISCUSS`, and a message item only `DISCUSS`.
    if (command === 'claim') {
      const isOwed =
        (item.kind === 'question' || item.kind === 'request') &&
        (item.restoredAt !== undefined || (item.answer !== undefined && item.deliveredAt === undefined))
      const renew = flag(args, 'renew')
      const isNothing = !isOwed && !owesStart(item) && !owesUnclear(item) && owedMessage(item) === -1
      if (isNothing && renew === undefined) return failed(65, 'nothing to deliver')
      if (renew !== undefined) {
        if (item.claim?.token !== renew) return failed(65, 'not claimed with that token')
        put({ ...item, claim: { ...item.claim, renewedAt: time } })
        return ran('')
      }
      if (item.claim !== undefined && time - item.claim.renewedAt < 60_000) return failed(65, 'already claimed')
      const line = isOwed
        ? item.restoredAt !== undefined && item.answer === undefined
          ? 'restored'
          : 'answer'
        : owesStart(item)
          ? 'started'
          : owesUnclear(item)
            ? 'unclear'
            : 'discuss'
      const entry = line === 'discuss' ? { entry: owedMessage(item) } : {}
      const claimed = { ...item, claim: { token: `token-${writes}`, renewedAt: time, line, ...entry } } as Held
      return printed(put(claimed), { token: claimed.claim?.token, text: textOf(claimed) })
    }
    // A message of yours is marked delivered, or taken back when it failed. A message item with none left to
    // send is resolved, as delivered when one of its messages was.
    if ((command === 'delivered' || command === 'reopen') && item.claim?.line === 'discuss') {
      if (item.claim.token !== flag(args, 'claim')) return failed(65, 'not claimed with that token')
      const at = item.claim.entry ?? 0
      const messages = (item.messages ?? []).flatMap((said, index) =>
        index !== at ? [said] : command === 'delivered' ? [{ ...said, deliveredAt: time }] : [],
      )
      const settled = messages.length === 0 ? without(item, 'claim', 'messages') : { ...without(item, 'claim'), messages }
      if (settled.kind !== 'message' || settled.answer !== undefined || owedMessage(settled) !== -1) {
        return printed(put(settled))
      }
      const answer = messages.length === 0 ? { dismissed: true as const, answeredAt: time } : { delivered: true as const, answeredAt: time }
      return printed(put({ ...settled, answer, deliveredAt: time }))
    }
    // Word that you don't understand an item is marked delivered, or taken back when it failed.
    if ((command === 'delivered' || command === 'reopen') && item.claim?.line === 'unclear') {
      if (item.claim.token !== flag(args, 'claim')) return failed(65, 'not claimed with that token')
      const settled = without(item, 'claim')
      return printed(
        put(
          command === 'delivered' && item.unclear !== undefined
            ? { ...settled, unclear: { ...item.unclear, deliveredAt: time } }
            : without(settled, 'unclear'),
        ),
      )
    }
    if (command === 'revise' && item.kind === 'notice') {
      return printed(
        put({ ...unmarked(item), subject: flag(args, 'notice') ?? item.subject, detail: flag(args, 'detail') ?? item.detail }),
      )
    }
    if (item.kind === 'notice' || item.kind === 'message') {
      return failed(65, `${ref} is a ${item.kind}; dismiss it with \`project inbox dismiss\``)
    }
    if (command === 'revise' && item.kind === 'request') {
      // A revised request returns to open, as the CLI resets it.
      const start = flag(args, 'start') ?? item.start
      const revised = without(unmarked(item), 'started', 'progress', 'start')
      return printed(
        put({
          ...revised,
          subject: flag(args, 'request') ?? item.subject,
          detail: flag(args, 'detail') ?? item.detail,
          ...(start === undefined || start === '' ? {} : { start }),
        }),
      )
    }
    if (command === 'answer' && item.kind === 'request') {
      return failed(65, `${ref} is a request, which takes no answer; record its outcome with \`project inbox done\``)
    }
    if (command === 'revise' && item.kind === 'question') {
      const options = args.filter(arg => arg.startsWith('--option=')).map(arg => arg.slice('--option='.length))
      const [recommended = '', ...others] = item.choices
      const kept = args.includes('--no-options') ? [] : options.length > 0 ? options : others
      return printed(
        put({
          ...unmarked(item),
          subject: flag(args, 'question') ?? item.subject,
          detail: flag(args, 'detail') ?? item.detail,
          choices: [flag(args, 'recommend') ?? recommended, ...kept],
        }),
      )
    }
    if (command === 'answer' && item.kind === 'question') {
      const letter = written.slice(written.lastIndexOf('.') + 1)
      const text = flag(args, 'text') ?? item.choices[letter.charCodeAt(0) - 'a'.charCodeAt(0)] ?? ''
      return printed(put({ ...(awake as HeldQuestion), answer: { letter, text, answeredAt: time } }))
    }
    if (command === 'delivered' || command === 'reopen') {
      if (item.claim?.token !== flag(args, 'claim')) return failed(65, 'not claimed with that token')
      // A start's line marks the start delivered, or takes it back when it failed.
      if (item.kind === 'request' && item.claim?.line === 'started') {
        const settled = without(item, 'claim')
        return printed(
          put(
            command === 'delivered' && item.started !== undefined
              ? { ...settled, started: { ...item.started, deliveredAt: time } }
              : without(settled, 'started'),
          ),
        )
      }
      // A restore's line is done either way.
      if (item.restoredAt !== undefined) return printed(put(without(item, 'claim', 'restoredAt')))
      return printed(put(command === 'delivered' ? { ...item, deliveredAt: time } : reopened(item)))
    }
    return failed(2, `invalid choice: '${command}'`)
  }

  const files = (): FsEntry[] =>
    [...store.keys()].map(ref => ({
      name: `${encodeURIComponent(ref)}.json`,
      kind: 'file' as const,
      size: 100,
      mtimeMs: times.get(ref) ?? 0,
      isLink: false,
    }))

  return { run, files, store, refusal, failing, during, write: put }
}

type Options = Beneath & {
  agents?: AgentInfo[]
  drop?: string
  isTurnRunning?: boolean
  /** What the session subscribes to, by default to review x/y#7. A session that subscribes to nothing keeps its panel hidden. */
  subscriptions?: Subscriptions
  entries?: Entry[]
}

/** Where the session's registration and its repository's inbox live, for a session registered in x/y. */
const REGISTRATION = `${HOME}/.local/state/projector/watch/sessions/${SESSION}/agent.json`
const MIRROR = `${HOME}/.local/state/projector/repo-inbox/x/y`

/** A session that subscribes to `options.subscriptions`, with a store of questions beneath the plugin. */
function questionWorld(on: On, clock: Clock, seed: readonly Held[] = [], options: Options = {}) {
  const store = questionStore(clock, seed, options.entries)
  const registration: Record<string, string> =
    options.entries === undefined ? {} : { [REGISTRATION]: '{"schema_version": 1, "repo": "x/y"}' }
  const files = daemonFiles(options.subscriptions ?? { review: ['x/y#7'] })
  const { commands, filled } = world(on, { ...files, ...registration }, store.run, options)
  const registered: unknown[] = []
  const notified: string[] = []
  const toasts: string[] = []
  const sent: { to: string; text: string }[] = []
  const submitted: { text: string; context: readonly string[] }[] = []
  on('tool.register', ($, e) => {
    registered.push(e)
    return { value: { tool: `mcp__projector__${e.name}` } }
  })
  const mirrored = (options.entries ?? []).map(entry => ({
    name: `${entry.ref}.json`,
    kind: 'file' as const,
    size: 100,
    mtimeMs: 0,
    isLink: false,
  }))
  on('fs.list', ($, e) => ({ value: e.path === STORE ? store.files() : e.path === MIRROR ? mirrored : [] }))
  on('agent.list', () => ({ value: options.agents ?? [] }))
  on('session.send', ($, e) => {
    sent.push({ to: e.to, text: e.text })
    return { isDelivered: true as const }
  })
  // A submit waits for the running turn; `release` ends that turn.
  let release = () => undefined as void
  const turn = new Promise<void>(resolve => {
    release = resolve
  })
  if (options.isTurnRunning !== true) release()
  on('prompt.submit', async ($, e) => {
    submitted.push({ text: e.text, context: e.context ?? [] })
    await turn
    return options.drop === undefined ? { text: e.text } : { drop: options.drop }
  })
  on('ui.notify', ($, e) => {
    notified.push(e.text)
    return { value: { isSent: true as const, channel: 'terminal_bell' as const } }
  })
  on('ui.toast', ($, e) => {
    toasts.push(e.text)
    return { value: undefined }
  })
  const project = () => commands.filter(argv => argv[0] === 'project').map(argv => argv.slice(1).join(' '))
  return { store, registered, notified, toasts, sent, submitted, filled, project, release }
}

/** The panel's header as it reads, pieced together when its counts are buttons. */
async function headerOf(ui: Pick<Mounted, 'find'>): Promise<string> {
  return (await ui.find({ key: 'header' }))?.text ?? ''
}

/** Starts the session and lets the timers its start sets run: the first renewal, and the panel its subscriptions show. */
async function startSession($: Engine, clock: Clock) {
  await $.session.start({ cwd: '/w', surface: 'terminal', isInteractive: true })
  for (let step = 0; step < 3; step += 1) {
    await clock.advance(1)
    await clock.settle()
  }
}

const running = (status: AgentInfo['status']): AgentInfo =>
  ({ id: 'agent-1', description: 'Fix #7', type: 'general-purpose', status }) as AgentInfo

/** What a tool's result tells the agent to do when `UNCLEAR` arrives for the item it posted or revised. */
const unclearSaid = (kind: Held['kind'], ref: string) =>
  `When a message that starts UNCLEAR ${ref} arrives, the person does not understand the ${kind}: revise it to explain it more simply or to add the context they lack.`

test('asks through the tool, and the panel lists the question below the pull requests', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock)
  await startSession($, clock)

  const called = await $.tool.call({
    tool: 'mcp__projector__ask',
    question: 'Decline the finding?',
    recommendation: 'Decline it',
    options: ['Add a budget'],
    pr: 'x/y#7',
  })
  expect(String(called.text ?? called.result)).toBe(
    `Asked 1. Keep working on anything the answer does not block; it arrives as a message that starts ANSWER 1 or DISMISSED 1. ${unclearSaid('question', '1')} Projector’s panel never shows this number, so name the question to the person by what it asks.`,
  )
  expect(session.registered).toEqual([
    expect.objectContaining({ name: 'ask', isDeferred: false }),
    expect.objectContaining({ name: 'tell', isDeferred: false }),
    expect.objectContaining({ name: 'request', isDeferred: false }),
    expect.objectContaining({ name: 'ready', isDeferred: false }),
    expect.objectContaining({ name: 'block', isDeferred: false }),
    expect.objectContaining({ name: 'withdraw', isDeferred: false }),
    expect.objectContaining({ name: 'revise', isDeferred: false }),
    expect.objectContaining({ name: 'restore', isDeferred: false }),
  ])
  expect(session.project()).toContain(
    'inbox ask --session=s1 --recommend=Decline it --option=Add a budget --pr=x/y#7 -- Decline the finding?',
  )
  // You never need the number, so the notification holds the question alone.
  expect(session.notified).toEqual(['Decline the finding?'])

  await clock.advance(1)
  await clock.settle()
  const ui = await $.ui.mount(PANEL)
  // The header counts the pull request and then the question before the reload's age, ending at the panel's edge.
  const header = await headerOf(ui)
  expect(header).toMatch(/^\/projector +1 pull request · 1 question  \d+s$/)
  expect(header.length).toBe(EDGE)
  const texts = (await ui.findAll({ type: 'Text' })).map(found => found.text)
  expect(texts).toContain('Conflicting change')
  expect(texts.indexOf('Conflicting change')).toBeLessThan(texts.indexOf('Decline the finding?'))
  // The line names the question's pull request as the panel labels it.
  expect(await ui.find({ type: 'Text', text: '#7' })).toBeDefined()
  expect(await ui.find({ type: 'Button', key: 'item:1' })).toBeDefined()
  await ui.unmount()
})

test('every item takes the `-` bullet, an open question the permission color, an open notice gray, and a resolved or snoozed one subtle', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const answer = { letter: 'a', text: 'Decline it', answeredAt: NOW - 1_000 }
  const dismissed = { dismissed: true as const, answeredAt: NOW - 1_000 }
  questionWorld(on, clock, [
    held(),
    notice(),
    held({ ref: '3', number: 3, subject: 'Rebase first?', answer, deliveredAt: NOW - 1_000 }),
    notice({ ref: '4', number: 4, subject: 'Pushed a fix', answer: dismissed, deliveredAt: NOW - 1_000 }),
    notice({ ref: '5', number: 5, subject: 'Merged #6', snoozedAt: NOW - 1_000, snoozedUntil: NOW + HOUR }),
  ])
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  type Part = { props?: { color?: string; strikethrough?: boolean; inverse?: boolean }; children: string[] }
  /** Each part of an item's line, the bullet then the subject: its text, color, and strikethrough. */
  const lineOf = async (key: string) => {
    const parts = ((await ui.find({ type: 'Button', key }))?.children ?? []) as Part[]
    return parts.map(part => [part.children.join(''), part.props?.color, part.props?.strikethrough === true])
  }

  expect(await lineOf('item:1')).toEqual([
    ['- ', 'permission', false],
    ['Decline the finding?', 'permission', false],
  ])
  // An open notice's line takes the theme's mid gray, `inactive`, apart from the `subtle` of a resolved item.
  expect(await lineOf('item:2')).toEqual([
    ['- ', 'inactive', false],
    [FORCE_PUSHED, 'inactive', false],
  ])
  expect(await lineOf('item:3')).toEqual([
    ['- ', 'subtle', false],
    ['Rebase first?', 'subtle', false],
  ])
  expect(await lineOf('item:4')).toEqual([
    ['- ', 'subtle', false],
    ['Pushed a fix', 'subtle', true],
  ])
  expect(await lineOf('item:5')).toEqual([
    ['- ', 'subtle', false],
    ['Merged #6', 'subtle', false],
  ])
  expect((await ui.findAll({ type: 'Text' })).filter(text => text.props.dimColor !== undefined)).toEqual([])

  // An open item's line drops its bullet, for the `0` the engine draws in its place, and is not inverted: its subject
  // keeps the item's color, `permission` for an open question.
  await ui.press({ key: 'item:1' })
  const opened = ((await ui.find({ type: 'Button', key: 'close:1' }))?.children ?? []) as Part[]
  expect(opened.map(part => [part.children.join(''), part.props?.color, part.props?.inverse])).toEqual([
    ['Decline the finding?', 'permission', undefined],
  ])
  await ui.press({ key: 'close:1' })
  await ui.press({ key: 'item:2' })
  const openNotice = ((await ui.find({ type: 'Button', key: 'close:2' }))?.children ?? []) as Part[]
  expect(openNotice.map(part => [part.children.join(''), part.props?.color, part.props?.inverse])).toEqual([
    [FORCE_PUSHED, 'inactive', undefined],
  ])
  // No rule follows it.
  expect(await ui.find({ type: 'Text', text: /─/ })).toBeUndefined()
  await ui.press({ key: 'close:2' })
  // A resolved or snoozed item's open line keeps `subtle`, which shows its state.
  await ui.press({ key: 'item:3' })
  const resolved = ((await ui.find({ type: 'Button', key: 'close:3' }))?.children ?? []) as Part[]
  expect(resolved.map(part => [part.children.join(''), part.props?.color])).toEqual([['Rebase first?', 'subtle']])
  await ui.press({ key: 'close:3' })
  await ui.press({ key: 'item:5' })
  const snoozed = ((await ui.find({ type: 'Button', key: 'close:5' }))?.children ?? []) as Part[]
  expect(snoozed.map(part => [part.children.join(''), part.props?.color])).toEqual([['Merged #6', 'subtle']])
  await ui.unmount()
})

test('a pull request’s age and an item’s age end in one column', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  questionWorld(on, clock, [held({ postedAt: NOW - 12 * 60_000 })])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  // The pull request changed 5m ago and the question was posted 12m ago, so both ages take the wider one's width.
  const ages = await Promise.all(['x/y#7', 'item:1'].map(key => ui.find({ key: `age:${key}` })))
  expect(ages.map(age => [age?.text, age?.props.width, age?.props.justifyContent])).toEqual([
    ['5m', 3, 'flex-end'],
    ['12m', 3, 'flex-end'],
  ])
  await ui.unmount()
})

test('refuses what the CLI refuses, asks an old CLI to upgrade, and says when it hangs', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock)
  await startSession($, clock)
  const ask = { tool: 'mcp__projector__ask' as const, question: 'Decline the finding?', recommendation: 'Decline it' }

  Object.assign(session.store.refusal, { code: 65, message: 'the question must be one line; put the rest in --detail' })
  const refused = await $.tool.call(ask)
  expect(refused.deny ?? refused.text).toBe('the question must be one line; put the rest in --detail')

  Object.assign(session.store.refusal, { code: 75, message: BUSY })
  const busy = await $.tool.call(ask)
  expect(busy.deny ?? busy.text).toBe(BUSY)

  Object.assign(session.store.refusal, { code: 2, message: "error: argument command: invalid choice: 'inbox'" })
  const old = await $.tool.call(ask)
  expect(old.deny ?? old.text).toBe("error: argument command: invalid choice: 'inbox'; run project upgrade")

  Object.assign(session.store.refusal, { rejection: 'project timed out after 15000 ms' })
  const hung = await $.tool.call(ask)
  expect(hung.deny ?? hung.text).toMatch(
    /^project did not finish \(.*project timed out after 15000 ms\); ask in the conversation instead$/,
  )
})

test('a question asked from the shell shows the hidden panel within a tick', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  questionWorld(on, clock, [held({ pr: null, subject: 'Run project init?' })], { subscriptions: {} })
  await startSession($, clock)
  await clock.advance(TICK)
  await clock.settle()

  const ui = await $.ui.mount(PANEL)
  expect(await ui.find({ type: 'Text', text: 'Run project init?' })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /1 question/ })).toBeDefined()
  await ui.unmount()
})

test('an idle session with no questions runs no inbox command', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock)
  await startSession($, clock)
  await clock.advance(3 * TICK)
  await clock.settle()

  // The artifact catalog and settings are separate from inbox delivery.
  expect(session.project().filter(command => command.startsWith('inbox '))).toEqual([])
  const ui = await $.ui.mount(PANEL)
  expect(await headerOf(ui)).toMatch(/^\/projector +1 pull request  \d+s$/)
  await ui.unmount()
})

/** The Buttons of a question's options, in the order its drawer draws them. */
async function optionsOf(ui: Pick<Mounted, 'findAll'>) {
  return (await ui.findAll({ type: 'Button' })).filter(button => button.key?.startsWith('answer:'))
}

/** The keys of the panel's Buttons that a digit presses. */
async function digitsOf(ui: Pick<Mounted, 'findAll'>) {
  const buttons = await ui.findAll({ type: 'Button' })
  return buttons.flatMap(button => (/^\d$/.test(String(button.props.hotkey ?? '')) ? [button.key] : []))
}

test('an option puts the question and its answer in the prompt, and sending it answers the question and closes its drawer', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const later = held({ ref: '2', number: 2, subject: 'Rebase first?', postedAt: NOW - 60_000 })
  const session = questionWorld(on, clock, [held({ agentId: 'agent-1' }), later], { agents: [running('running')] })
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:1' })
  // The open question has the panel to itself, its header included, so it is the top row, and the key hint stays
  // the last.
  expect(await ui.drawn()).toMatchObject(inPanel('inverseText'))
  expect((await ui.findAll({ type: 'Text' }))[0]?.text).toBe('Decline the finding?')
  expect((await ui.findAll({ type: 'Text' })).at(-1)?.text.trimStart()).toBe('ctrl+x tab to focus')
  expect(await ui.find({ type: 'Text', text: 'Rebase first?' })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: /^\/projector/ })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: 'Conflicting change' })).toBeUndefined()
  expect((await ui.find({ key: 'detail:1' }))?.props.text).toBe('The loop caps retries at three.')
  // An answer in your own words goes through discuss, so only the options are numbered.
  expect(await ui.find({ type: 'Input' })).toBeUndefined()
  expect(await ui.find({ key: 'answer:1.c' })).toBeUndefined()
  expect(await ui.find({ type: 'Button', key: 'discuss:1' })).toBeDefined()
  expect(await ui.find({ type: 'Button', key: 'dismiss:1' })).toBeDefined()
  // Each option is a plain Button on its digit, which the engine draws before it, so the panel draws no number.
  const options = await optionsOf(ui)
  expect(options.map(option => [option.key, option.props.hotkey, option.props.plain, option.text])).toEqual([
    ['answer:1.a', '1', true, 'Decline it (recommended)'],
    ['answer:1.b', '2', true, 'Add a budget'],
  ])
  expect(await ui.find({ type: 'Text', text: /^\d\.$/ })).toBeUndefined()

  // Choosing an option answers nothing yet: it fills the prompt, and the drawer stays open.
  await ui.press({ key: 'answer:1.b' })
  expect(session.filled).toEqual(['insert:[1] "Decline the finding?"\n\n2: Add a budget\n'])
  expect(session.store.store.get('1')?.answer).toBeUndefined()
  expect(await ui.find({ key: 'detail:1' })).toBeDefined()

  const text = 'Thanks.\n[1] "Decline the finding?"\n\n2: Add a budget\n'
  await $.prompt.submit({ text, wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.submitted).toEqual([
    {
      text,
      context: ['The subagent Fix #7 (agent-1) asked [1] "Decline the finding?"; send it the answer this prompt gives.'],
    },
  ])
  expect(session.store.store.get('1')?.answer).toEqual(expect.objectContaining({ letter: 'b' }))
  expect(session.store.store.get('1')?.deliveredAt).toBeDefined()
  // The prompt delivered it, so the panel sends nothing more.
  expect(session.sent).toEqual([])

  // Sending the answer closed the drawer, so the panel shows its list again.
  expect(await ui.find({ key: 'detail:1' })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: 'Rebase first?' })).toBeDefined()

  // The resolved question still opens, its choice marked, the rest muted, and nothing left to press or number.
  await ui.press({ key: 'item:1' })
  expect(await ui.find({ type: 'Text', text: ' ✓' })).toBeDefined()
  expect((await ui.find({ type: 'Text', text: /^Add a budget/ }))?.props.color).toBeUndefined()
  expect((await ui.find({ type: 'Text', text: /^Decline it/ }))?.props.color).toBe('subtle')
  expect((await ui.find({ type: 'Text', text: /^Decline the finding\?$/ }))?.props.color).toBe('subtle')
  expect(await optionsOf(ui)).toEqual([])
  // Only the line itself, on `0`, and discuss, on `7`, take a digit.
  expect(await digitsOf(ui)).toEqual(['close:1', 'discuss:1'])
  expect(await ui.find({ type: 'Button', key: 'dismiss:1' })).toBeUndefined()

  await ui.press({ key: 'close:1' })
  expect(await ui.find({ type: 'Text', text: 'Rebase first?' })).toBeDefined()
  expect(await headerOf(ui)).toMatch(/^\/projector +1 pull request · 1 question  \d+s$/)
  await clock.advance(30_000 + TICK)
  await clock.settle()
  expect(await ui.find({ type: 'Text', text: /Decline the finding/ })).toBeUndefined()
  await ui.unmount()
})

test('requests through the tool, and a request’s drawer offers the agent’s options in the options’ place, then discuss, dismiss, and snooze', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock)
  await startSession($, clock)

  const called = await $.tool.call({
    tool: 'mcp__projector__request',
    request: 'Test the gutters',
    detail: '1. Open Fyra.',
    options: ['Looks good', 'Some feedback'],
  })
  expect(String(called.text ?? called.result)).toBe(
    `Requested 1. Keep working on anything the result does not block. Its outcome arrives as the person’s prompt, quoting the request after [1], with the option they chose, or as a message that starts DONE 1; a decline arrives as a message that starts DECLINED 1. ${unclearSaid('request', '1')} Projector’s panel never shows this number, so name the request to the person by what it asks them to do.`,
  )
  expect(session.project()).toContain(
    'inbox request --session=s1 --option=Looks good --option=Some feedback --detail=1. Open Fyra. -- Test the gutters',
  )
  expect(session.notified).toEqual(['Test the gutters'])

  await clock.advance(1)
  await clock.settle()
  const ui = await $.ui.mount(PANEL)
  expect(await headerOf(ui)).toMatch(/^\/projector +1 pull request · 1 request  \d+s$/)
  expect((await ui.find({ type: 'Text', text: 'Test the gutters' }))?.props.color).toBe('rgb(255,190,140)')
  await ui.press({ key: 'item:1' })
  expect((await ui.find({ key: 'detail:1' }))?.props.text).toBe('1. Open Fyra.')
  const outcomes = (await ui.findAll({ type: 'Button' })).filter(button => button.key?.startsWith('outcome:'))
  expect(outcomes.map(button => [button.key, button.props.hotkey, button.props.plain, button.text])).toEqual([
    ['outcome:1.a', '1', true, 'Looks good'],
    ['outcome:1.b', '2', true, "Some feedback"],
  ])
  expect(await actionLinesOf(ui)).toEqual([
    "unclear:1 6 I don't understand",
    'discuss:1 7 Discuss',
    'dismiss:1 8 Dismiss',
    'snooze:1 9 Snooze',
  ])
  await ui.unmount()
})

test('a done with text from a terminal marks a request’s Done option and shows the text beside it, on one line', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const answer = { done: true as const, text: "Step 4 didn't work", answeredAt: NOW - 1_000 }
  questionWorld(on, clock, [requested({ choices: undefined, answer, deliveredAt: NOW - 1_000 })])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:3' })
  expect((await ui.findAll({ type: 'Text', text: /^Done/ })).map(found => found.text)).toEqual([
    "Done ✓ Step 4 didn't work",
  ])
  await ui.unmount()
})

test('a request posted without options offers a single Done, which records done with no text', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [requested({ choices: undefined })])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:3' })
  const outcomes = (await ui.findAll({ type: 'Button' })).filter(button => button.key?.startsWith('outcome:'))
  expect(outcomes.map(button => [button.key, button.props.hotkey, button.text])).toEqual([['outcome:3.a', '1', 'Done']])
  await ui.press({ key: 'outcome:3.a' })
  expect(session.filled).toEqual(['insert:[3] "Test the gutters"\n\nDone\n\n'])
  await $.prompt.submit({ text: '[3] "Test the gutters"\n\nDone\n', wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.project().filter(command => command.startsWith('inbox done'))).toEqual(['inbox done 3 --session s1 --json'])

  // The resolved drawer marks that Done, and draws no second Done line.
  await ui.press({ key: 'item:3' })
  expect((await ui.findAll({ type: 'Text', text: /^Done/ })).length).toBe(1)
  expect(await ui.find({ type: 'Text', text: ' ✓' })).toBeDefined()
  await ui.unmount()
})

test('dismiss request on 8 declines it at once, strikes the line through, and offers restore in its place', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [requested()])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:3' })
  expect((await ui.find({ type: 'Button', key: 'dismiss:3' }))?.text).toBe('Dismiss')
  await ui.press({ key: 'dismiss:3' })
  await clock.settle()
  expect(session.project().filter(command => command.startsWith('inbox dismiss'))).toEqual([
    'inbox dismiss 3 --session s1 --json',
  ])
  expect(session.filled).toEqual([])
  // Dismissing a request records it declined, so its agent hears DECLINED.
  expect(session.store.store.get('3')?.answer).toEqual(expect.objectContaining({ dismissed: true, declined: true }))
  const line = await ui.find({ type: 'Text', text: 'Test the gutters' })
  expect([line?.props.color, line?.props.strikethrough]).toEqual(['subtle', true])

  await ui.press({ key: 'item:3' })
  expect(await ui.find({ type: 'Text', text: /^Declined/ })).toBeDefined()
  expect(await ui.find({ type: 'Button', key: 'restore:3' })).toBeDefined()
  expect(await ui.find({ type: 'Button', key: 'dismiss:3' })).toBeUndefined()
  await ui.unmount()
})

test('an open request is peach on a dark theme and a darker orange on a light one, as the theme changes', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  questionWorld(on, clock, [requested()])
  on('config.list', () => ({ value: [themeRow('light')] }))
  on('config.set', ($, e) => ({ value: e.value }))
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  const lineColor = async () => (await ui.find({ type: 'Text', text: 'Test the gutters' }))?.props.color
  expect(await lineColor()).toBe('rgb(180,90,40)')
  await $.config.set({ key: 'theme', value: 'dark', previous: 'light', provider: ENGINE, origin: { kind: 'composer' } })
  expect(await lineColor()).toBe('rgb(255,190,140)')
  await $.config.set({ key: 'theme', value: 'light-daltonized', previous: 'dark', provider: ENGINE, origin: { kind: 'composer' } })
  expect(await lineColor()).toBe('rgb(180,90,40)')
  await ui.unmount()
})

test('Some feedback puts the request and its words in the prompt, and sending it records done with them once', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [requested({ agentId: 'agent-1' })], { agents: [running('running')] })
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:3' })
  // Choosing an outcome records nothing yet: it fills the prompt, with room for notes under it.
  await ui.press({ key: 'outcome:3.b' })
  expect(session.filled).toEqual(['insert:[3] "Test the gutters"\n\nSome feedback\n\n'])
  expect(session.store.store.get('3')?.answer).toBeUndefined()

  const text = '[3] "Test the gutters"\n\nSome feedback\n\nStep 4 didn’t work.\n'
  await $.prompt.submit({ text, wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.submitted).toEqual([
    { text, context: ['The subagent Fix #7 (agent-1) requested [3] "Test the gutters"; send it the outcome this prompt gives.'] },
  ])
  expect(session.project().filter(command => command.startsWith('inbox done'))).toEqual([
    "inbox done 3 --text=Some feedback --session s1 --json",
  ])
  expect(session.store.store.get('3')?.answer).toEqual(expect.objectContaining({ done: true, text: "Some feedback" }))
  expect(session.store.store.get('3')?.deliveredAt).toBeDefined()
  // The prompt carried the outcome and the notes, so the panel sends nothing more.
  await clock.advance(TICK)
  await clock.settle()
  expect(session.sent).toEqual([])
  expect(session.submitted).toHaveLength(1)

  // The done request still opens, the choice it was made with marked, the rest muted, and nothing left to press.
  await ui.press({ key: 'item:3' })
  expect(await ui.find({ type: 'Text', text: ' ✓' })).toBeDefined()
  expect((await ui.find({ type: 'Text', text: /^Some feedback/ }))?.props.color).toBeUndefined()
  expect((await ui.find({ type: 'Text', text: /^Looks good/ }))?.props.color).toBe('subtle')
  expect((await ui.findAll({ type: 'Button' })).filter(button => button.key?.startsWith('outcome:'))).toEqual([])
  await ui.unmount()
})

test('a reply under a quoted request leaves it open, and a decline from a terminal reaches the agent as DECLINED', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [requested()])
  await startSession($, clock)

  await $.prompt.submit({ text: '"Test the gutters"\n\nWhich build?', wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.store.store.get('3')?.answer).toBeUndefined()
  expect(session.project().filter(command => /^inbox (done|decline)/.test(command))).toEqual([])

  const answer = { dismissed: true as const, declined: true as const, text: 'No phone today', answeredAt: NOW }
  session.store.write({ ...requested(), answer })
  await clock.advance(TICK)
  await clock.settle()
  expect(session.submitted.at(-1)?.text).toBe('DECLINED 3 Test the gutters → No phone today')
  expect(session.store.store.get('3')?.deliveredAt).toBeDefined()
})

const INSTALL = 'Install build c0d62a3b on your iPhone'

test('start, first on 1, records the start action the drawer shows, and STARTED reaches the agent that posted the request', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [requested({ start: INSTALL, agentId: 'agent-1' })], {
    agents: [running('running')],
  })
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:3' })
  expect(await ui.find({ type: 'Text', text: `Start: ${INSTALL}` })).toBeDefined()
  const start = await ui.find({ type: 'Button', key: 'start:3' })
  expect([start?.props.hotkey, start?.text]).toEqual(['1', 'Start'])
  // Start comes first, so done and declined follow it on 2 and 3, and the actions offer no start of their own.
  const outcomes = (await ui.findAll({ type: 'Button' })).filter(button => button.key?.startsWith('outcome:'))
  expect(outcomes.map(button => [button.props.hotkey, button.text])).toEqual([
    ['2', 'Looks good'],
    ['3', "Some feedback"],
  ])
  expect(await actionLinesOf(ui)).toEqual([
    "unclear:3 6 I don't understand",
    'discuss:3 7 Discuss',
    'dismiss:3 8 Dismiss',
    'snooze:3 9 Snooze',
  ])
  // Opening the drawer records nothing and sends nothing.
  expect(session.project().filter(command => command.startsWith('inbox start'))).toEqual([])

  await ui.press({ key: 'start:3' })
  await clock.settle()
  expect(session.project().filter(command => command.startsWith('inbox start'))).toEqual([
    `inbox start 3 --action=${INSTALL} --session s1 --json`,
  ])
  // The drawer stays open, saying the agent is at work, with nothing left to start.
  expect(await ui.find({ type: 'Text', text: `Starting: ${INSTALL}` })).toBeDefined()
  expect(await ui.find({ type: 'Button', key: 'start:3' })).toBeUndefined()

  await clock.advance(TICK)
  await clock.settle()
  expect(session.sent).toEqual([{ to: 'agent-1', text: `STARTED 3 Test the gutters → ${INSTALL}` }])
  expect(session.store.store.get('3')).toEqual(
    expect.objectContaining({ started: expect.objectContaining({ deliveredAt: expect.any(Number) }) }),
  )
  await ui.press({ key: 'close:3' })
  expect((await ui.find({ type: 'Text', text: 'starting' }))?.props.color).toBe('subtle')
  await ui.unmount()
})

test('a press of start on a drawer the agent revised since records nothing and shows the new start action', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [requested({ start: INSTALL })])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:3' })
  // The agent revises the start action from its shell, which the panel reads only on a later tick.
  session.store.write(requested({ start: 'Install build d41f on your iPhone' }))
  await ui.press({ key: 'start:3' })
  await clock.settle()
  expect(heldRequest(session.store.store.get('3'))?.started).toBeUndefined()
  await clock.advance(TICK)
  await clock.settle()
  expect(await ui.find({ type: 'Text', text: 'Start: Install build d41f on your iPhone' })).toBeDefined()
  expect(session.sent).toEqual([])
  expect(session.submitted).toEqual([])
  await ui.unmount()
})

test('a blocked request shows its reason and retry on 1, and a ready one says so with nothing to start', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const started = { action: INSTALL, startedAt: NOW - 5_000, deliveredAt: NOW - 4_000 }
  const blocked = { state: 'blocked' as const, reason: 'The phone is locked. Unlock it and press retry.', at: NOW - 1_000 }
  const session = questionWorld(on, clock, [
    requested({ start: INSTALL, started, progress: blocked }),
    requested({ ref: '4', number: 4, subject: 'Sign in', start: 'Open the sign-in page', started, progress: { state: 'ready', at: NOW } }),
  ])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  const marks = [await ui.find({ type: 'Text', text: 'blocked' }), await ui.find({ type: 'Text', text: 'ready' })]
  expect(marks.map(mark => mark?.props.color)).toEqual(['warning', 'success'])
  await ui.press({ key: 'item:3' })
  expect(await ui.find({ type: 'Text', text: `Blocked: ${blocked.reason}` })).toBeDefined()
  const retry = await ui.find({ type: 'Button', key: 'start:3' })
  expect([retry?.props.hotkey, retry?.text]).toEqual(['1', 'Retry'])
  await ui.press({ key: 'start:3' })
  await clock.settle()
  expect(session.project()).toContain(`inbox start 3 --action=${INSTALL} --session s1 --json`)
  expect(heldRequest(session.store.store.get('3'))?.progress).toBeUndefined()

  await ui.press({ key: 'close:3' })
  await ui.press({ key: 'item:4' })
  expect(await ui.find({ type: 'Text', text: `Ready: ${INSTALL}` })).toBeDefined()
  expect(await ui.find({ type: 'Button', key: 'start:4' })).toBeUndefined()
  expect(await ui.find({ type: 'Button', key: 'outcome:4.a' })).toBeDefined()
  await ui.unmount()
})

test('a STARTED that cannot be delivered takes the start back, says so, and offers start again', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const started = { action: INSTALL, startedAt: NOW - 1_000 }
  const session = questionWorld(on, clock, [requested({ start: INSTALL, started })], { drop: 'a hook refused it' })
  await startSession($, clock)
  await clock.advance(TICK)
  await clock.settle()

  expect(session.submitted.map(one => one.text)).toEqual([`STARTED 3 Test the gutters → ${INSTALL}`])
  expect(session.toasts).toEqual([
    'projector: the start of "Test the gutters" did not reach its agent (a hook refused it); press start again',
  ])
  expect(heldRequest(session.store.store.get('3'))?.started).toBeUndefined()
  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:3' })
  expect(await ui.find({ type: 'Button', key: 'start:3' })).toBeDefined()
  await ui.unmount()
})

test('a request without a start action shows no start line, no start, and no mark', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  questionWorld(on, clock, [requested()])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  for (const mark of ['starting', 'ready', 'blocked']) expect(await ui.find({ type: 'Text', text: mark })).toBeUndefined()
  await ui.press({ key: 'item:3' })
  expect(await ui.find({ type: 'Text', text: /^(Start|Starting|Ready|Blocked): / })).toBeUndefined()
  expect(await ui.find({ type: 'Button', key: 'start:3' })).toBeUndefined()
  expect(await ui.find({ type: 'Button', key: 'outcome:3.a' })).toBeDefined()
  await ui.unmount()
})

test('the request, revise, and restore results say STARTED comes first for a request with a start action', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock)
  await startSession($, clock)
  const first =
    'Once the person presses start, a message that starts STARTED 1 arrives first, quoting the start action; do exactly that, then mark the request ready or blocked.'

  const posted = await $.tool.call({ tool: 'mcp__projector__request', request: 'Test the gutters', start: INSTALL })
  expect(String(posted.text ?? posted.result)).toContain(first)
  expect(session.project()).toContain(`inbox request --session=s1 --start=${INSTALL} -- Test the gutters`)
  const revised = await $.tool.call({ tool: 'mcp__projector__revise', number: 1, detail: '1. Open Fyra.' })
  expect(String(revised.text ?? revised.result)).toBe(
    `Revised 1. Projector’s panel shows the new text, and the request is open again. ${first} Its outcome arrives as a message that starts DONE 1 or DECLINED 1. ${unclearSaid('request', '1')}`,
  )
  session.store.write({ ...requested({ ref: '1', number: 1, start: INSTALL }), answer: { dismissed: true, declined: true, answeredAt: NOW } })
  const restored = await $.tool.call({ tool: 'mcp__projector__restore', number: 1 })
  expect(String(restored.text ?? restored.result)).toContain(first)

  const plain = await $.tool.call({ tool: 'mcp__projector__request', request: 'Sign in' })
  expect(String(plain.text ?? plain.result)).not.toContain('STARTED')
})

test('the ready and block tools mark a started request, and the panel shows it at once', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const started = { action: INSTALL, startedAt: NOW - 5_000, deliveredAt: NOW - 4_000 }
  const session = questionWorld(on, clock, [requested({ start: INSTALL, started })])
  await startSession($, clock)

  const blocked = await $.tool.call({ tool: 'mcp__projector__block', number: 3, reason: 'Unlock the phone' })
  expect(String(blocked.text ?? blocked.result)).toBe(
    'Marked 3 blocked. Projector’s panel shows the person your reason; when they press retry, a new message that starts STARTED 3 arrives.',
  )
  expect(session.project()).toContain('inbox block 3 --reason=Unlock the phone --session s1 --json')
  const ui = await $.ui.mount(PANEL)
  expect((await ui.find({ type: 'Text', text: 'blocked' }))?.props.color).toBe('warning')
  const refused = await $.tool.call({ tool: 'mcp__projector__ready', number: 3 })
  expect(refused.deny ?? refused.text).toBe('3 is not started')
  await ui.unmount()
})

/** The keys of the panel's item lines, in the order the list draws them. */
async function itemOrderOf(ui: Pick<Mounted, 'findAll'>): Promise<string[]> {
  return (await ui.findAll({ type: 'Button' })).map(button => button.key ?? '').filter(key => key.startsWith('item:'))
}

/** What the main loop reads beside a prompt that says you don't understand an item: its `UNCLEAR` line first. */
const unclearNoteOf = (line: string, kind: string, relay = '') =>
  `${line}\n\nThe person does not understand this ${kind}, and this prompt says what they do not follow.${relay}`

test('I don’t understand fills the prompt, and sending it marks a running subagent’s notice unclear until a revise', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [held(), notice({ agentId: 'agent-1' })], { agents: [running('running')] })
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  expect(await itemOrderOf(ui)).toEqual(['item:2', 'item:1'])

  await ui.press({ key: 'item:2' })
  const action = await ui.find({ type: 'Button', key: 'unclear:2' })
  expect([action?.props.hotkey, action?.props.plain, action?.text]).toEqual(['6', true, "I don't understand"])
  // The press only puts the quoted notice and the words in the prompt, and the drawer stays open while you say what
  // you don't follow. Nothing is recorded or sent yet.
  await ui.press({ key: 'unclear:2' })
  await clock.advance(1)
  await clock.settle()
  expect(session.filled).toEqual([`insert:[2] "${FORCE_PUSHED}"\n\nI don't understand `])
  expect(session.project().filter(command => command.startsWith('inbox unclear'))).toEqual([])
  expect(session.store.store.get('2')?.unclear).toBeUndefined()
  expect(session.sent).toEqual([])
  expect(session.submitted).toEqual([])
  expect((await ui.find({ key: 'detail:2' }))?.props.text).toBe('The file held a debug token.')

  // Sending it carries your words to the main loop, beside the UNCLEAR line and the subagent to pass it to, and
  // marks the notice unclear with the subject and detail you read. The prompt delivered the line, so the panel sends
  // the subagent nothing itself, and the drawer closes.
  const text = `[2] "${FORCE_PUSHED}"\n\nI don't understand which file held the token`
  await $.prompt.submit({ text, wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  const relay =
    ' The subagent Fix #7 (agent-1) posted it; send it this UNCLEAR line with what the prompt says, or revise the item yourself.'
  expect(session.submitted).toEqual([{ text, context: [unclearNoteOf(`UNCLEAR 2 ${FORCE_PUSHED}`, 'notice', relay)] }])
  expect(session.project().filter(command => command.startsWith('inbox unclear'))).toEqual([
    `inbox unclear 2 --subject=${FORCE_PUSHED} --detail=The file held a debug token. --session s1 --json`,
  ])
  expect(session.store.store.get('2')?.unclear).toEqual({ at: expect.any(Number), deliveredAt: expect.any(Number) })
  expect(session.sent).toEqual([])
  expect(await ui.find({ key: 'detail:2' })).toBeUndefined()

  // The line ends with `unclear` in the warning color, and its drawer no longer offers the action.
  expect((await ui.find({ type: 'Text', text: 'unclear' }))?.props.color).toBe('warning')
  await ui.press({ key: 'item:2' })
  expect(await actionLinesOf(ui)).toEqual([
    'discuss:2 7 Discuss',
    'dismiss:2 8 Dismiss',
    'snooze:2 9 Snooze',
  ])
  await ui.press({ key: 'close:2' })
  await clock.advance(TICK)
  await clock.settle()
  expect(session.sent).toEqual([])
  expect(session.submitted).toHaveLength(1)

  // The agent revises the notice: it keeps its number and its place, shows the new text without the mark, and
  // offers I don't understand again.
  const reworded = 'Force-pushed #7 to drop a file that held a debug token'
  const revised = await $.tool.call({ tool: 'mcp__projector__revise', number: 2, notice: reworded })
  expect(String(revised.text ?? revised.result)).toBe(
    `Revised 2. Projector’s panel shows the new text until the person dismisses it. ${unclearSaid('notice', '2')}`,
  )
  expect(session.project()).toContain(`inbox revise 2 --session s1 --notice=${reworded} --json`)
  expect(await ui.find({ type: 'Text', text: reworded })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: 'unclear' })).toBeUndefined()
  expect(await itemOrderOf(ui)).toEqual(['item:2', 'item:1'])
  await ui.press({ key: 'item:2' })
  expect((await ui.find({ type: 'Button', key: 'unclear:2' }))?.props.hotkey).toBe('6')
  await ui.unmount()
})

test('I don’t understand sent as filled on the main loop’s own request gives it the UNCLEAR line and marks it beside its stage', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const started = { action: INSTALL, startedAt: NOW - 5_000, deliveredAt: NOW - 4_000 }
  const ready = requested({ start: INSTALL, started, progress: { state: 'ready', at: NOW - 1_000 } })
  const session = questionWorld(on, clock, [ready])
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)

  await ui.press({ key: 'item:3' })
  await ui.press({ key: 'unclear:3' })
  expect(session.filled).toEqual(['insert:[3] "Test the gutters"\n\nI don\'t understand '])
  // Sent with nothing added, it still says you don't understand the request, and names no subagent.
  const text = '[3] "Test the gutters"\n\nI don\'t understand '
  await $.prompt.submit({ text, wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.sent).toEqual([])
  expect(session.submitted).toEqual([{ text, context: [unclearNoteOf('UNCLEAR 3 Test the gutters', 'request')] }])
  expect(session.store.store.get('3')?.unclear?.deliveredAt).toBeDefined()

  // The line reads `unclear` and then the request's stage, each in its own color.
  const marks = (await ui.findAll({ type: 'Text' })).filter(text => text.text === 'unclear' || text.text === 'ready')
  expect(marks.map(mark => [mark.text, mark.props.color])).toEqual([
    ['unclear', 'warning'],
    ['ready', 'success'],
  ])
  await ui.unmount()
})

test('an UNCLEAR from a terminal that cannot be delivered takes the mark back, says so, and a dropped prompt records nothing', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  // `project inbox unclear` from a terminal leaves the line for the panel to deliver.
  const session = questionWorld(on, clock, [held({ unclear: { at: NOW - 1_000 } })], { drop: 'a hook refused it' })
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)

  await clock.advance(1)
  await clock.settle()
  expect(session.submitted.map(one => one.text)).toEqual(['UNCLEAR 1 Decline the finding?'])
  expect(session.toasts).toEqual([
    'projector: word that you don\'t understand "Decline the finding?" did not reach its agent (a hook refused it); press I don\'t understand again',
  ])
  expect(session.store.store.get('1')).toEqual(held())
  expect(await ui.find({ type: 'Text', text: 'unclear' })).toBeUndefined()
  await ui.press({ key: 'item:1' })
  expect((await ui.find({ type: 'Button', key: 'unclear:1' }))?.props.hotkey).toBe('6')
  await clock.advance(TICK)
  await clock.settle()
  expect(session.submitted).toHaveLength(1)

  // A prompt that says you don't understand the question but does not enter records nothing.
  await ui.press({ key: 'unclear:1' })
  const text = '"Decline the finding?"\n\nI don\'t understand the cap'
  await $.prompt.submit({ text, wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.project().filter(command => command.startsWith('inbox unclear'))).toEqual([])
  expect(session.store.store.get('1')).toEqual(held())
  await ui.unmount()
})

test('I don’t understand pressed on a drawer the agent revised since says nothing when sent, and a new press says it of what you read now', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [notice()])
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)

  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'unclear:2' })
  // The agent revises the notice's detail from its shell, and the panel reads it on its next tick. The drawer stays
  // open on the new text.
  const detail = 'The file held a debug token, which is now rotated.'
  session.store.write(notice({ detail }))
  await clock.advance(TICK)
  await clock.settle()
  expect((await ui.find({ key: 'detail:2' }))?.props.text).toBe(detail)

  // What you read is gone, so the prompt carries your words with no UNCLEAR line, and the panel records nothing.
  const text = `"${FORCE_PUSHED}"\n\nI don't understand which token`
  await $.prompt.submit({ text, wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.submitted).toEqual([{ text, context: [] }])
  expect(session.project().filter(command => command.startsWith('inbox unclear'))).toEqual([])
  expect(session.store.store.get('2')).toEqual(notice({ detail }))
  expect(await ui.find({ type: 'Text', text: 'unclear' })).toBeUndefined()

  // Pressed again, it says so of what you read now.
  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'unclear:2' })
  await $.prompt.submit({ text, wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.project()).toContain(`inbox unclear 2 --subject=${FORCE_PUSHED} --detail=${detail} --session s1 --json`)
  expect(session.submitted.at(-1)).toEqual({ text, context: [unclearNoteOf(`UNCLEAR 2 ${FORCE_PUSHED}`, 'notice')] })
  expect(session.store.store.get('2')?.unclear?.deliveredAt).toBeDefined()
  expect(session.sent).toEqual([])
  await ui.unmount()
})

test('I don’t understand pressed before a revision of only the subject, or one the panel has yet to read, says nothing when sent', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [notice()])
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  const unclearRuns = () => session.project().filter(command => command.startsWith('inbox unclear'))

  // The agent revises only the notice's subject from its shell, and the panel reads it on its next tick.
  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'unclear:2' })
  const reworded = 'Force-pushed #7 to drop a file that held a token'
  session.store.write(notice({ subject: reworded }))
  await clock.advance(TICK)
  await clock.settle()
  const old = `"${FORCE_PUSHED}"\n\nI don't understand which token`
  await $.prompt.submit({ text: old, wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.submitted).toEqual([{ text: old, context: [] }])
  expect(unclearRuns()).toEqual([])
  expect(session.store.store.get('2')?.unclear).toBeUndefined()

  // Pressed on the new subject, then revised again before the panel's next tick: the panel reads the store before
  // it reads the prompt, so the prompt carries no UNCLEAR line for text the notice no longer holds.
  await ui.press({ key: 'unclear:2' })
  session.store.write(notice({ subject: reworded, detail: 'The token is rotated.' }))
  const text = `"${reworded}"\n\nI don't understand which token`
  await $.prompt.submit({ text, wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.submitted.at(-1)).toEqual({ text, context: [] })
  expect(unclearRuns()).toEqual([])
  expect(session.store.store.get('2')?.unclear).toBeUndefined()
  await ui.unmount()
})

test('a question another shares the text of takes only the answer its own drawer put in the prompt', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const newer = held({ ref: '2', number: 2, pr: 'x/y#8', postedAt: NOW - 60_000 })
  const session = questionWorld(on, clock, [held(), newer])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'answer:2.a' })
  expect(session.filled).toEqual(['insert:[2] "Decline the finding?"\n\n1: Decline it\n'])
  await $.prompt.submit({ text: '[2] "Decline the finding?"\n\n1: Decline it\n', wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.store.store.get('2')?.answer).toEqual(expect.objectContaining({ letter: 'a' }))
  expect(session.store.store.get('1')?.answer).toBeUndefined()
  await ui.unmount()
})

test('a proposal you cleared from the prompt does not take the answer you sent for another question', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const newer = held({ ref: '2', number: 2, pr: 'x/y#8', postedAt: NOW - 60_000 })
  const session = questionWorld(on, clock, [held({ postedAt: NOW - 30_000 }), newer])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'answer:2.a' })
  // You clear that from the prompt, then choose the other answer in the older question's drawer.
  await ui.press({ key: 'close:2' })
  await ui.press({ key: 'item:1' })
  await ui.press({ key: 'answer:1.b' })
  await $.prompt.submit({ text: '[1] "Decline the finding?"\n\n2: Add a budget\n', wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.store.store.get('1')?.answer).toEqual(expect.objectContaining({ letter: 'b' }))
  expect(session.store.store.get('2')?.answer).toBeUndefined()
  await ui.unmount()
})

test('only a prompt you sent answers a question', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [held()])
  await startSession($, clock)

  const text = 'Waiting on the person for:\n"Decline the finding?"\nI will keep fixing the other threads meanwhile.'
  const others = [
    { kind: 'peer-send-message' },
    { kind: 'peer' },
    { kind: 'task-notification' },
    { kind: 'scheduled-trigger' },
    { kind: 'channel', server: 'chat' },
    { kind: 'unclassified' },
  ] as const
  for (const origin of others) await $.prompt.submit({ text, wait: false, origin })
  await clock.settle()
  expect(session.project().filter(command => command.startsWith('inbox answer'))).toEqual([])
  expect(session.store.store.get('1')?.answer).toBeUndefined()

  await $.prompt.submit({ text: '"Decline the finding?"\n\nAdd a budget', wait: false, origin: { kind: 'bridge' } })
  await clock.settle()
  expect(session.store.store.get('1')?.answer).toEqual(expect.objectContaining({ letter: 'b' }))
})

test('discuss keeps the drawer open with the question above a blank line, a reply under it answers nothing, and dismiss resolves it', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const typed = { letter: 'c', text: 'keep the cap', answeredAt: NOW - 1_000 }
  const squashed = held({ ref: '3', number: 3, subject: 'Squash the fixups?', answer: typed, deliveredAt: NOW - 1_000 })
  const session = questionWorld(on, clock, [held(), held({ ref: '2', number: 2, subject: 'Rebase first?' }), squashed])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:1' })
  await ui.press({ key: 'discuss:1' })
  expect(session.filled).toEqual(['insert:[1] "Decline the finding?"\n\n'])
  // The drawer stays open, so its options and detail stay in view while you type.
  expect(await ui.find({ key: 'detail:1' })).toBeDefined()

  // What you type under the quote, or on its line, replies: the prompt carries it, and the question stays open.
  for (const reply of ['"Decline the finding?"\n\nkeep the cap', '"Decline the finding?" what does the cap cover?']) {
    await $.prompt.submit({ text: reply, wait: false, origin: { kind: 'composer' } })
    await clock.settle()
    expect(session.submitted.at(-1)).toEqual({ text: reply, context: [] })
    expect(session.store.store.get('1')).toEqual(held())
    // Sending the reply closed the drawer, and the question is still listed.
    expect(await ui.find({ key: 'detail:1' })).toBeUndefined()
    expect(await ui.find({ type: 'Text', text: 'Decline the finding?' })).toBeDefined()
    await ui.press({ key: 'item:1' })
  }
  expect(session.project().filter(command => command.startsWith('inbox answer'))).toEqual([])
  await ui.press({ key: 'close:1' })

  // An answer typed from a terminal shows after the options, marked.
  await ui.press({ key: 'item:3' })
  const typedAnswer = await ui.find({ type: 'Text', text: /^keep the cap ✓$/ })
  expect(typedAnswer?.props.color).toBeUndefined()
  const texts = (await ui.findAll({ type: 'Text' })).map(found => found.text)
  expect(texts.indexOf(typedAnswer?.text ?? '')).toBeGreaterThan(texts.findIndex(text => text.startsWith('Add a budget')))

  await ui.press({ key: 'close:3' })
  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'dismiss:2' })
  expect(session.project()).toContain('inbox dismiss 2 --session s1 --json')
  await clock.advance(1)
  await clock.settle()
  expect(session.submitted.map(one => one.text)).toContain('DISMISSED 2 Rebase first?')
  await ui.unmount()
})

test('a sent reply leaves the question listed, closes its drawer, and records no answer, naming the subagent that asked', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const asked = held({ agentId: 'agent-1' })
  const session = questionWorld(on, clock, [asked], { agents: [running('running')] })
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:1' })
  // You choose an option, then delete its number and add to its words before you send.
  await ui.press({ key: 'answer:1.b' })
  const text = '[1] "Decline the finding?"\n\nAdd a budget, but what does the cap cover?\n'
  await $.prompt.submit({ text, wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.submitted).toEqual([
    {
      text,
      context: [
        'The subagent Fix #7 (agent-1) asked [1] "Decline the finding?"; send it the reply this prompt gives, which leaves the question open.',
      ],
    },
  ])
  expect(session.project().filter(command => /^inbox (answer|dismiss|claim|delivered)/.test(command))).toEqual([])
  expect(session.store.store.get('1')).toEqual(asked)
  expect(await ui.find({ key: 'detail:1' })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: 'Decline the finding?' })).toBeDefined()
  expect(await headerOf(ui)).toMatch(/^\/projector +1 pull request · 1 question  \d+s$/)

  // The question waits for its agent to settle it, and the panel sends nothing.
  await clock.advance(TICK)
  await clock.settle()
  expect(session.sent).toEqual([])
  expect(session.submitted).toHaveLength(1)
  expect(await ui.find({ type: 'Text', text: 'Decline the finding?' })).toBeDefined()
  await ui.unmount()
})

test('a chosen option answers its question with its words edited and notes below, and the prompt carries them to the subagent that asked', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [held({ agentId: 'agent-1' })], { agents: [running('running')] })
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:1' })
  await ui.press({ key: 'answer:1.b' })
  const text = '[1] "Decline the finding?"\n\n2: Add a budget of two per host\n\nBut what does the cap cover?\n'
  await $.prompt.submit({ text, wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.submitted).toEqual([
    {
      text,
      context: ['The subagent Fix #7 (agent-1) asked [1] "Decline the finding?"; send it the answer this prompt gives.'],
    },
  ])
  expect(session.store.store.get('1')?.answer).toEqual(expect.objectContaining({ letter: 'b' }))
  expect(session.store.store.get('1')?.deliveredAt).toBeDefined()
  expect(session.sent).toEqual([])
  expect(await ui.find({ key: 'detail:1' })).toBeUndefined()
  await ui.unmount()
})

test('a prompt about one of two questions that share a subject leaves the other alone', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const fixer = (id: string, description: string) =>
    ({ id, description, type: 'general-purpose', status: 'running' }) as AgentInfo
  const merge = { subject: 'Merge it?', choices: ['Yes', 'No'] }
  const first = held({ ...merge, agentId: 'agent-a' })
  const second = held({ ...merge, ref: '2', number: 2, pr: 'x/y#8', postedAt: NOW - 60_000, agentId: 'agent-b' })
  const agents = [fixer('agent-a', 'Fix #7'), fixer('agent-b', 'Fix #8')]
  const session = questionWorld(on, clock, [first, second], { agents })
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  // You discuss the second question: your reply goes to its subagent alone.
  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'discuss:2' })
  const reply = '[2] "Merge it?"\n\nwhy now?'
  await $.prompt.submit({ text: reply, wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.submitted.at(-1)).toEqual({
    text: reply,
    context: ['The subagent Fix #8 (agent-b) asked [2] "Merge it?"; send it the reply this prompt gives, which leaves the question open.'],
  })
  expect(await ui.find({ key: 'detail:2' })).toBeUndefined()

  // Then you pick No in its drawer and open the first question's drawer before you send. The
  // prompt answers the second question, and the first hears nothing and keeps its drawer open.
  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'answer:2.b' })
  await ui.press({ key: 'close:2' })
  await ui.press({ key: 'item:1' })
  const answer = '[2] "Merge it?"\n\n2: No\n'
  await $.prompt.submit({ text: answer, wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.submitted.at(-1)).toEqual({
    text: answer,
    context: ['The subagent Fix #8 (agent-b) asked [2] "Merge it?"; send it the answer this prompt gives.'],
  })
  expect(session.project().filter(command => command.startsWith('inbox answer'))).toEqual([
    'inbox answer 2.b --session s1 --json',
  ])
  expect(session.store.store.get('1')).toEqual(first)
  expect(await ui.find({ key: 'detail:1' })).toBeDefined()
  await ui.unmount()
})

test('a quote’s reference picks one of two questions that share a subject, over the drawer that last put it there', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const fixer = (id: string, description: string) =>
    ({ id, description, type: 'general-purpose', status: 'running' }) as AgentInfo
  const merge = { subject: 'Merge it?', choices: ['Yes', 'No'] }
  const first = held({ ...merge, agentId: 'agent-a' })
  const second = held({ ...merge, ref: '2', number: 2, pr: 'x/y#8', postedAt: NOW - 60_000, agentId: 'agent-b' })
  const agents = [fixer('agent-a', 'Fix #7'), fixer('agent-b', 'Fix #8')]
  const session = questionWorld(on, clock, [first, second], { agents })
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  // You pick No in the second question's drawer, then write to the first question by its reference instead.
  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'answer:2.b' })
  expect(session.filled).toEqual(['insert:[2] "Merge it?"\n\n2: No\n'])
  const reply = '[1] "Merge it?"\n\nwhy now?'
  await $.prompt.submit({ text: reply, wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.submitted.at(-1)).toEqual({
    text: reply,
    context: ['The subagent Fix #7 (agent-a) asked [1] "Merge it?"; send it the reply this prompt gives, which leaves the question open.'],
  })

  // The second question's pick still stands, so its quote with the reference edited out answers it, with
  // the option's words edited too.
  await $.prompt.submit({ text: '"Merge it?"\n\n2: No, not yet\n', wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.project().filter(command => command.startsWith('inbox answer'))).toEqual([
    'inbox answer 2.b --session s1 --json',
  ])
  expect(session.store.store.get('1')?.answer).toBeUndefined()
  await ui.unmount()
})

test('a quote two questions share goes to the one whose drawer you acted in last', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const merge = { subject: 'Merge it?', choices: ['Yes', 'No'] }
  const second = held({ ...merge, ref: '2', number: 2, pr: 'x/y#8', postedAt: NOW - 60_000 })
  const session = questionWorld(on, clock, [held(merge), second])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  // You pick Yes in the second question's drawer, think better of it, and discuss the first instead.
  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'answer:2.a' })
  await ui.press({ key: 'close:2' })
  await ui.press({ key: 'item:1' })
  await ui.press({ key: 'discuss:1' })
  await $.prompt.submit({ text: '"Merge it?"\n\nYes\n', wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.project().filter(command => command.startsWith('inbox answer'))).toEqual([
    'inbox answer 1.a --session s1 --json',
  ])
  expect(session.store.store.get('2')).toEqual(second)
  await ui.unmount()
})

test('an answer from a terminal reaches the live subagent that asked', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const answer = { letter: 'a', text: 'Decline it', answeredAt: NOW - 1_000 }
  const session = questionWorld(on, clock, [held({ agentId: 'agent-1', answer })], {
    agents: [running('running')],
    subscriptions: {},
  })
  await startSession($, clock)
  await clock.advance(TICK)
  await clock.settle()

  expect(session.sent).toEqual([
    { to: expect.stringContaining('agent-1'), text: 'ANSWER 1.a Decline the finding? → Decline it' },
  ])
  expect(session.submitted).toEqual([])
  expect(session.store.store.get('1')?.deliveredAt).toBeDefined()
})

test('an answer from a terminal for a subagent that ended goes to the main loop, naming it', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const answer = { letter: 'b', text: 'Add a budget', answeredAt: NOW - 1_000 }
  const session = questionWorld(on, clock, [held({ agentId: 'agent-1', answer })], {
    agents: [running('completed')],
    subscriptions: {},
  })
  await startSession($, clock)
  await clock.advance(TICK)
  await clock.settle()

  expect(session.sent).toEqual([])
  expect(session.submitted[0]?.text).toContain('ANSWER 1.b Decline the finding? → Add a budget')
  expect(session.submitted[0]?.text).toContain('The subagent Fix #7 (agent-1) asked this')
  expect(session.store.store.get('1')?.deliveredAt).toBeDefined()
})

test('a dropped submit reopens the question and says why', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const answer = { letter: 'a', text: 'Decline it', answeredAt: NOW - 1_000 }
  const session = questionWorld(on, clock, [held({ answer })], { drop: 'a hook refused it' })
  await startSession($, clock)
  await clock.advance(TICK)
  await clock.settle()

  expect(session.toasts).toEqual([
    'projector: the answer to "Decline the finding?" did not reach its agent (a hook refused it); answer it again',
  ])
  expect(session.store.store.get('1')?.answer).toBeUndefined()
  const ui = await $.ui.mount(PANEL)
  expect(await ui.find({ type: 'Button', key: 'item:1' })).toBeDefined()
  await ui.unmount()
})

test('a dropped RESTORED says so without asking for an answer, and is not sent again', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [held({ restoredAt: NOW - 1_000 })], { drop: 'a hook refused it' })
  await startSession($, clock)
  await clock.advance(TICK)
  await clock.settle()

  expect(session.submitted.map(one => one.text)).toEqual(['RESTORED 1 Decline the finding?'])
  expect(session.toasts).toEqual([
    'projector: word that "Decline the finding?" is open again did not reach its agent (a hook refused it)',
  ])
  expect(session.store.store.get('1')).toEqual(held())
  await clock.advance(TICK)
  await clock.settle()
  expect(session.submitted).toHaveLength(1)
})

test('a dropped outcome reopens its request and asks you to mark it again', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const answer = { done: true as const, answeredAt: NOW - 1_000 }
  const session = questionWorld(on, clock, [requested({ answer })], { drop: 'a hook refused it' })
  await startSession($, clock)
  await clock.advance(TICK)
  await clock.settle()

  expect(session.submitted.map(one => one.text)).toEqual(['DONE 3 Test the gutters'])
  expect(session.toasts).toEqual([
    'projector: the outcome of "Test the gutters" did not reach its agent (a hook refused it); mark it done or declined again',
  ])
  expect(session.store.store.get('3')?.answer).toBeUndefined()
})

test('an answer from a terminal waits behind a long turn on one claim, renewed without reading the store', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const answer = { letter: 'a', text: 'Decline it', answeredAt: NOW - 1_000 }
  const session = questionWorld(on, clock, [held({ answer })], { subscriptions: {}, isTurnRunning: true })
  await startSession($, clock)
  await clock.advance(TICK)
  await clock.settle()
  const lists = () => session.project().filter(command => command.startsWith('inbox list')).length
  const before = lists()

  for (let at = 0; at < 6; at += 1) await clock.advance(TICK)
  await clock.settle()
  const claims = session.project().filter(command => command.startsWith('inbox claim'))
  expect(claims.filter(command => !command.includes('--renew'))).toHaveLength(1)
  expect(claims.filter(command => command.includes('--renew')).length).toBeGreaterThanOrEqual(6)
  expect(lists()).toBe(before)
  expect(session.submitted.map(one => one.text)).toEqual(['ANSWER 1.a Decline the finding? → Decline it'])

  session.release()
  await clock.advance(TICK)
  await clock.settle()
  expect(session.store.store.get('1')?.deliveredAt).toBeDefined()
  expect(session.submitted).toHaveLength(1)
})

test('a store read that fails runs again on the next tick', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const answer = { letter: 'a', text: 'Decline it', answeredAt: NOW - 1_000 }
  const session = questionWorld(on, clock, [held({ answer })], { subscriptions: {} })
  session.store.failing.lists = 1
  await startSession($, clock)
  for (let at = 0; at < 3; at += 1) await clock.advance(TICK)
  await clock.settle()

  expect(session.project().filter(command => command.startsWith('inbox list')).length).toBeGreaterThanOrEqual(2)
  expect(session.submitted.map(one => one.text)).toEqual(['ANSWER 1.a Decline the finding? → Decline it'])
  expect(session.store.store.get('1')?.deliveredAt).toBeDefined()
})

test('a store read that runs past the CLI’s timeout still renews the claim of an answer waiting to be sent', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const answer = { letter: 'a', text: 'Decline it', answeredAt: NOW - 1_000 }
  const session = questionWorld(on, clock, [held({ answer })], { subscriptions: {}, isTurnRunning: true })
  await startSession($, clock)
  await clock.advance(TICK)
  await clock.settle()
  const renewals = () => session.project().filter(command => command.includes('--renew')).length
  const before = renewals()

  // A notice arrives, so each tick reads the store, and each read hangs.
  session.store.write(notice())
  session.store.failing.hangs = 6
  for (let at = 0; at < 6; at += 1) await clock.advance(TICK)
  await clock.settle()
  expect(session.store.failing.hangs).toBe(0)
  expect(renewals() - before).toBeGreaterThanOrEqual(6)

  session.release()
  await clock.advance(TICK)
  await clock.settle()
  const claims = session.project().filter(command => command.startsWith('inbox claim'))
  expect(claims.filter(command => !command.includes('--renew'))).toHaveLength(1)
  expect(session.submitted.map(one => one.text)).toEqual(['ANSWER 1.a Decline the finding? → Decline it'])
  expect(session.store.store.get('1')?.deliveredAt).toBeDefined()
})

test('a submit an earlier copy of the module left keeps its claim and settles when its prompt arrives', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const text = 'ANSWER 1.a Decline the finding? → Decline it'
  const answer = { letter: 'a', text: 'Decline it', answeredAt: NOW - 1_000 }
  const claimed = held({ answer, claim: { token: 'old', renewedAt: NOW } })
  const session = questionWorld(on, clock, [claimed], { subscriptions: {} })
  let pending: Record<string, unknown> = { '1': { ref: '1', session: SESSION, token: 'old', route: 'submit', text } }
  let version = 1
  on('state.get', { plugin: 'projector', key: 'panelSending' }, () => ({ value: { value: pending as never, version } }))
  on('state.set', { plugin: 'projector', key: 'panelSending' }, ($, e) => {
    pending = e.value as Record<string, unknown>
    version += 1
    return { value: { isSet: true as const, version } }
  })
  await startSession($, clock)
  await clock.advance(2 * TICK)
  await clock.settle()

  const claims = session.project().filter(command => command.startsWith('inbox claim'))
  expect(claims.length).toBeGreaterThanOrEqual(2)
  for (const claim of claims) expect(claim).toBe('inbox claim 1 --renew old --session s1')
  await $.prompt.submit({ text, wait: false, origin: { kind: 'plugin', name: 'projector' } })
  expect(session.project()).toContain('inbox delivered 1 --claim old --session s1 --json')
  expect(session.store.store.get('1')?.deliveredAt).toBeDefined()
  expect(pending).toEqual({})
})

test('a submit the release before the rename left under bandSending keeps its claim and settles when its prompt arrives', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const text = 'ANSWER 1.a Decline the finding? → Decline it'
  const answer = { letter: 'a', text: 'Decline it', answeredAt: NOW - 1_000 }
  const claimed = held({ answer, claim: { token: 'old', renewedAt: NOW } })
  const session = questionWorld(on, clock, [claimed], { subscriptions: {} })
  // The release before the rename kept the panel's deliveries under `bandSending`.
  const stored = {
    bandSending: {
      value: { '1': { ref: '1', session: SESSION, token: 'old', route: 'submit', text } } as object,
      version: 1,
    },
    panelSending: { value: {} as object, version: 1 },
  }
  const put = (key: keyof typeof stored, value: unknown) => {
    stored[key] = { value: value as object, version: stored[key].version + 1 }
    return { value: { isSet: true as const, version: stored[key].version } }
  }
  on('state.get', { plugin: 'projector', key: 'bandSending' }, () => ({
    value: { value: stored.bandSending.value as never, version: stored.bandSending.version },
  }))
  on('state.set', { plugin: 'projector', key: 'bandSending' }, ($, e) => put('bandSending', e.value))
  on('state.get', { plugin: 'projector', key: 'panelSending' }, () => ({
    value: { value: stored.panelSending.value as never, version: stored.panelSending.version },
  }))
  on('state.set', { plugin: 'projector', key: 'panelSending' }, ($, e) => put('panelSending', e.value))
  await startSession($, clock)
  await clock.advance(90_000)
  await clock.settle()

  // The panel takes the entry over, so it keeps renewing the claim past its 60 seconds and submits nothing again.
  expect(session.submitted).toEqual([])
  expect(stored.bandSending.value).toEqual({})
  const claims = session.project().filter(command => command.startsWith('inbox claim'))
  expect(claims.length).toBeGreaterThanOrEqual(2)
  for (const claim of claims) expect(claim).toBe('inbox claim 1 --renew old --session s1')
  await $.prompt.submit({ text, wait: false, origin: { kind: 'plugin', name: 'projector' } })
  expect(session.project()).toContain('inbox delivered 1 --claim old --session s1 --json')
  expect(stored.panelSending.value).toEqual({})
})

test('a number or an old reference typed in the prompt reaches the agent as plain text', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [held()])
  await startSession($, clock)
  const before = session.project().length

  await $.prompt.submit({ text: 'go with 1.b', wait: false, origin: { kind: 'composer' } })
  await $.prompt.submit({ text: 'go with #7.1.b', wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.submitted).toEqual([
    { text: 'go with 1.b', context: [] },
    { text: 'go with #7.1.b', context: [] },
  ])
  expect(session.project().slice(before)).toEqual([])
  expect(session.store.store.get('1')?.answer).toBeUndefined()
})

const FORCE_PUSHED = 'Force-pushed #7 to drop a stray file'

test('a subagent tells through the tool, and the panel lists the notice in gray', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock)
  await startSession($, clock)

  const called = await $.tool.call({ tool: 'mcp__projector__tell', notice: FORCE_PUSHED, pr: 'x/y#7', agentId: 'agent-1' })
  expect(String(called.text ?? called.result)).toBe(
    `Posted 1. It waits in Projector’s panel until the person dismisses it. ${unclearSaid('notice', '1')} Nothing else comes back to you. Projector’s panel never shows this number, so name the notice to the person by what it tells.`,
  )
  expect(session.project()).toContain(`inbox tell --session=s1 --pr=x/y#7 --agent=agent-1 -- ${FORCE_PUSHED}`)
  expect(session.notified).toEqual([FORCE_PUSHED])

  await clock.advance(1)
  await clock.settle()
  const ui = await $.ui.mount(PANEL)
  expect(await headerOf(ui)).toMatch(/^\/projector +1 pull request · 1 notice  \d+s$/)
  expect((await ui.find({ type: 'Text', text: FORCE_PUSHED }))?.props.color).toBe('inactive')
  expect(await ui.find({ type: 'Text', text: '#7' })).toBeDefined()
  expect(await ui.find({ type: 'Button', key: 'item:1' })).toBeDefined()
  await ui.unmount()
})

test('the tools number a session’s items in one count, and notify with the subject alone', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock)
  await startSession($, clock)

  const asked = await $.tool.call({
    tool: 'mcp__projector__ask',
    question: 'Decline the finding?',
    recommendation: 'Decline it',
    agentId: 'agent-1',
  })
  expect(String(asked.text ?? asked.result)).toMatch(/^Asked 1\. .*ANSWER 1 or DISMISSED 1\. /)
  const told = await $.tool.call({ tool: 'mcp__projector__tell', notice: FORCE_PUSHED, agentId: 'agent-1' })
  expect(String(told.text ?? told.result)).toMatch(/^Posted 2\. /)
  expect(session.notified).toEqual(['Decline the finding?', FORCE_PUSHED])
})

test('no line or drawer shows an item’s number', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  questionWorld(on, clock, [held({ ref: '42', number: 42 }), notice({ ref: '43', number: 43 })])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  const drawn = async () => (await ui.findAll({ type: 'Text' })).map(found => found.text).join('\n')
  expect(await drawn()).toContain('Decline the finding?')
  expect(await drawn()).not.toMatch(/42|43/)
  for (const ref of ['42', '43']) {
    await ui.press({ key: `item:${ref}` })
    expect(await ui.find({ key: `detail:${ref}` })).toBeDefined()
    expect(await drawn()).not.toMatch(/42|43/)
    await ui.press({ key: `close:${ref}` })
  }
  await ui.unmount()
})

test('the tell tool refuses what the CLI refuses, and says when it hangs', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock)
  await startSession($, clock)
  const tell = { tool: 'mcp__projector__tell' as const, notice: FORCE_PUSHED }

  Object.assign(session.store.refusal, { code: 65, message: 'the notice must be one line; put the rest in --detail' })
  const refused = await $.tool.call(tell)
  expect(refused.deny ?? refused.text).toBe('the notice must be one line; put the rest in --detail')

  Object.assign(session.store.refusal, { code: 75, message: BUSY })
  const busy = await $.tool.call(tell)
  expect(busy.deny ?? busy.text).toBe(BUSY)

  Object.assign(session.store.refusal, { code: undefined, rejection: 'project timed out after 15000 ms' })
  const hung = await $.tool.call(tell)
  expect(hung.deny ?? hung.text).toMatch(/^project did not finish \(.*\); tell the person in the conversation instead$/)
})

const ENTRY = { scope: 'repo', id: 'u-11111111111111111111111111111111', peer: 'jason', opened_at: NOW } as const
/** A peer's question, the first of the entries. */
const INCOMING: Entry = {
  ...ENTRY,
  ref: 'r1',
  role: 'incoming',
  kind: 'question',
  subject: 'Keep the old parser?',
  detail: 'It is slower.',
  choices: ['Yes', 'No'],
  line: "jason's agent lexer asks: Keep the old parser?",
  state: 'open',
}
const ENTRIES: Entry[] = [
  INCOMING,
  {
    ...ENTRY,
    id: 'u-22222222222222222222222222222222',
    ref: 'r2',
    role: 'sent',
    kind: 'request',
    subject: 'What is your progress?',
    line: 'you requested of jason: What is your progress?',
    state: 'open',
    replies: ['r3'],
  },
  {
    ...ENTRY,
    id: 'u-33333333333333333333333333333333',
    ref: 'r3',
    role: 'reply',
    subject: 'What is your progress?',
    answers: 'u-22222222222222222222222222222222',
    text: 'Half done',
    line: 'jason replied: Half done',
    state: 'open',
  },
]

test('the repository inbox’s entries show by their roles, and an option answers a peer as you with no line to the session', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [], { entries: ENTRIES })
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  for (const line of ENTRIES.map(entry => entry.line)) expect(await ui.find({ type: 'Text', text: line })).toBeDefined()
  await ui.press({ key: 'entry:r2' })
  expect((await ui.find({ key: 'drawer:entry:r2' }))?.text).toContain('jason replied: Half done')
  expect(await ui.find({ type: 'Button', key: 'close:r2' })).toBeDefined()
  await ui.press({ key: 'entry:r1' })
  expect(await ui.find({ type: 'Button', key: 'answer-b:r1' })).toBeDefined()
  await ui.press({ key: 'answer-a:r1' })
  await clock.settle()

  expect(session.project().filter(command => /^inbox (answer|done|dismiss|close)/.test(command))).toEqual([
    'inbox answer r1.a --as user --session s1 --json',
  ])
  expect(session.submitted).toEqual([])
  expect(session.sent).toEqual([])
  expect(session.filled).toEqual([])
})

test('the repository inbox’s entries are drawn when they are all the panel has, and a new one shows a hidden panel', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  // The session subscribes to no pull request, so its panel starts hidden, and it has no item of its own.
  questionWorld(on, clock, [], { entries: ENTRIES, subscriptions: {} })
  await startSession($, clock)
  await clock.advance(TICK)
  await clock.settle()

  const ui = await $.ui.mount(PANEL)
  expect(await ui.find({ type: 'Text', text: ENGINE_SITE })).toBeUndefined()
  for (const line of ENTRIES.map(entry => entry.line)) expect(await ui.find({ type: 'Text', text: line })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: ` ${TAGLINE}` })).toBeUndefined()
  await ui.unmount()
})

test('Projector’s local notice in the repository inbox dismisses and offers no snooze, which the CLI refuses', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const notice: Entry = {
    scope: 'repo',
    id: 'u-44444444444444444444444444444444',
    ref: 'r4',
    role: 'local',
    kind: 'notice',
    subject: 'Relay off: the AWS sign-in for profile acme-relay expired.',
    line: 'Projector: Relay off: the AWS sign-in for profile acme-relay expired.',
    state: 'open',
    peer: null,
    opened_at: NOW,
  }
  const session = questionWorld(on, clock, [], { entries: [notice] })
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  expect(await ui.find({ type: 'Text', text: notice.line })).toBeDefined()
  await ui.press({ key: 'entry:r4' })
  const snooze = await ui.find({ type: 'Button', key: 'snooze:r4' })
  await ui.press({ key: 'dismiss:r4' })
  await clock.settle()

  expect(snooze).toBeUndefined()
  expect(session.project().filter(command => /^inbox (dismiss|snooze)/.test(command))).toEqual([
    'inbox dismiss r4 --session s1 --json',
  ])
})

test('a snoozed entry comes back to a shown panel when its snooze ends', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const snoozed: Entry = { ...INCOMING, state: 'snoozed', snoozed_until: NOW + 3 * TICK }
  questionWorld(on, clock, [], { entries: [snoozed, ...ENTRIES.slice(1)] })
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  expect(await ui.find({ type: 'Text', text: snoozed.line })).toBeUndefined()
  await clock.advance(3 * TICK)
  await clock.settle()
  expect(await ui.find({ type: 'Text', text: snoozed.line })).toBeDefined()
  await ui.unmount()
})

test('an entry whose snooze ends while the panel is hidden brings the panel back', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const snoozed: Entry = { ...INCOMING, state: 'snoozed', snoozed_until: NOW + 3 * TICK }
  questionWorld(on, clock, [], { entries: [snoozed], subscriptions: {} })
  await startSession($, clock)
  await clock.advance(TICK)
  await clock.settle()
  const hidden = await $.ui.mount(PANEL)
  expect(await hidden.find({ type: 'Text', text: ENGINE_SITE })).toBeDefined()
  await hidden.unmount()

  await clock.advance(3 * TICK)
  await clock.settle()
  const woken = await $.ui.mount(PANEL)
  expect(await woken.find({ type: 'Text', text: snoozed.line })).toBeDefined()
  await woken.unmount()
})

test('what you type under a peer entry’s Discuss leaves the session’s item with the same subject alone', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const local = held({ subject: INCOMING.subject, choices: ['Yes', 'No'] })
  const session = questionWorld(on, clock, [local], { entries: [INCOMING] })
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'entry:r1' })
  await ui.press({ key: 'discuss:r1' })
  expect(session.filled).toEqual(['insert:[r1] "Keep the old parser?"\n\n'])
  await $.prompt.submit({ text: '[r1] "Keep the old parser?"\n\nYes', wait: false, origin: { kind: 'composer' } })
  await clock.settle()

  expect(session.project().filter(command => /^inbox (answer|done|decline|unclear)/.test(command))).toEqual([])
  expect(session.store.store.get('1')?.answer).toBeUndefined()
  await ui.unmount()
})

test('a notice’s drawer quotes it, and dismiss clears it without sending anything', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [held(), notice()])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  expect(await headerOf(ui)).toMatch(/^\/projector +1 pull request · 1 question · 1 notice  \d+s$/)
  await ui.press({ key: 'item:2' })
  // An open notice has the panel to itself, its header included, as an open question does.
  expect(await ui.drawn()).toMatchObject(inPanel('inverseText'))
  expect(await ui.find({ type: 'Text', text: /^\/projector/ })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: 'Decline the finding?' })).toBeUndefined()
  expect((await ui.find({ key: 'detail:2' }))?.props.text).toBe('The file held a debug token.')
  expect(await ui.find({ type: 'Text', text: ' (recommended)' })).toBeUndefined()
  for (const name of ['discuss', 'dismiss', 'snooze']) {
    expect((await ui.find({ type: 'Button', key: `${name}:2` }))?.props.plain).toBe(true)
  }
  expect(await actionLinesOf(ui)).toEqual([
    "unclear:2 6 I don't understand",
    'discuss:2 7 Discuss',
    'dismiss:2 8 Dismiss',
    'snooze:2 9 Snooze',
  ])

  await ui.press({ key: 'discuss:2' })
  expect(session.filled).toEqual([`insert:[2] "${FORCE_PUSHED}"\n\n`])

  await ui.press({ key: 'dismiss:2' })
  await clock.settle()
  expect(session.project().filter(command => command.startsWith('inbox dismiss'))).toEqual([
    'inbox dismiss 2 --session s1 --json',
  ])
  // Dismissing closes the drawer, and the line stays, muted and struck through.
  const line = await ui.find({ type: 'Text', text: FORCE_PUSHED })
  expect([line?.props.color, line?.props.strikethrough]).toEqual(['subtle', true])
  expect(await ui.find({ type: 'Button', key: 'discuss:2' })).toBeUndefined()
  // Its line opens the drawer again, where restore takes dismiss's place.
  await ui.press({ key: 'item:2' })
  expect(await ui.find({ type: 'Button', key: 'discuss:2' })).toBeDefined()
  expect(await ui.find({ type: 'Button', key: 'restore:2' })).toBeDefined()
  expect(await ui.find({ type: 'Button', key: 'dismiss:2' })).toBeUndefined()
  expect(await ui.find({ type: 'Button', key: 'snooze:2' })).toBeUndefined()

  await clock.advance(TICK)
  await clock.settle()
  expect(session.sent).toEqual([])
  expect(session.submitted).toEqual([])
  expect(session.project().filter(command => command.startsWith('inbox claim'))).toEqual([])

  await ui.press({ key: 'close:2' })
  expect(await headerOf(ui)).toMatch(/^\/projector +1 pull request · 1 question  \d+s$/)
  await clock.advance(30_000 - 2 * TICK)
  await clock.settle()
  expect(await ui.find({ type: 'Text', text: FORCE_PUSHED })).toBeDefined()
  await clock.advance(2 * TICK)
  await clock.settle()
  expect(await ui.find({ type: 'Text', text: FORCE_PUSHED })).toBeUndefined()
  await ui.unmount()
})

test('the withdraw tool takes an item out of the panel at once, and nothing goes back to the agent', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [held(), notice()])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:1' })
  expect(await ui.find({ key: 'detail:1' })).toBeDefined()

  const called = await $.tool.call({ tool: 'mcp__projector__withdraw', number: 1 })
  expect(String(called.text ?? called.result)).toBe(
    'Withdrew 1. It has left Projector’s panel, and nothing comes back to you.',
  )
  expect(session.project()).toContain('inbox withdraw 1 --session s1 --json')
  // Before the panel reads the store again, the item has gone and its drawer with it.
  expect(await ui.find({ type: 'Text', text: 'Decline the finding?' })).toBeUndefined()
  expect(await ui.find({ key: 'detail:1' })).toBeUndefined()
  expect(await headerOf(ui)).toMatch(/^\/projector +1 pull request · 1 notice  \d+s$/)
  expect(await ui.find({ type: 'Text', text: FORCE_PUSHED })).toBeDefined()

  await clock.advance(TICK)
  await clock.settle()
  expect(await ui.find({ type: 'Text', text: 'Decline the finding?' })).toBeUndefined()
  expect(session.sent).toEqual([])
  expect(session.submitted).toEqual([])
  expect(session.project().filter(command => command.startsWith('inbox claim'))).toEqual([])
  await ui.unmount()
})

test('the withdraw tool refuses what the CLI refuses, asks an old CLI to upgrade, and says when it hangs', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const answer = { letter: 'a', text: 'Decline it', answeredAt: NOW - 1_000 }
  const answered = held({ answer, deliveredAt: NOW - 1_000 })
  const session = questionWorld(on, clock, [answered])
  await startSession($, clock)
  const withdraw = { tool: 'mcp__projector__withdraw' as const, number: 1 }

  const resolved = await $.tool.call(withdraw)
  expect(resolved.deny ?? resolved.text).toBe('1 is already answered')

  const unknown = await $.tool.call({ ...withdraw, number: 9 })
  expect(unknown.deny ?? unknown.text).toBe('no item 9')

  session.store.failing.locks = 1
  const busy = await $.tool.call(withdraw)
  expect(busy.deny ?? busy.text).toBe(BUSY)

  Object.assign(session.store.refusal, { code: 2, message: "error: argument inbox_command: invalid choice: 'withdraw'" })
  const old = await $.tool.call(withdraw)
  expect(old.deny ?? old.text).toBe("error: argument inbox_command: invalid choice: 'withdraw'; run project upgrade")

  Object.assign(session.store.refusal, { code: undefined, rejection: 'project timed out after 15000 ms' })
  const hung = await $.tool.call(withdraw)
  expect(hung.deny ?? hung.text).toMatch(
    /^project did not finish \(.*\); tell the person in the conversation that it no longer needs them$/,
  )
  expect(session.store.store.get('1')).toEqual(answered)
})

test('a count in the header collapses its kind to one line at the top of the items, and the line expands it', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [
    held(),
    notice(),
    held({ ref: '3', number: 3, subject: 'Rebase first?', postedAt: NOW - 30_000 }),
  ])
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  /** The lines under the pull requests, an item by its key and a collapsed kind by what it reads. */
  const lines = async () =>
    (await ui.findAll({ type: 'Button' }))
      .filter(button => /^(item|expand):/.test(button.key ?? ''))
      .map(button => (button.key?.startsWith('expand:') === true ? button.text : (button.key ?? '')))

  expect(await headerOf(ui)).toMatch(/^\/projector +1 pull request · 2 questions · 1 notice  \d+s$/)
  expect(await lines()).toEqual(['item:3', 'item:2', 'item:1'])

  // The notices collapse to one line in their color, and the header keeps counting them.
  await ui.press({ key: 'count:notice' })
  expect(await lines()).toEqual(['+ 1 notice', 'item:3', 'item:1'])
  expect((await ui.find({ type: 'Text', text: '+ 1 notice' }))?.props.color).toBe('inactive')
  expect(await headerOf(ui)).toMatch(/^\/projector +1 pull request · 2 questions · 1 notice  \d+s$/)

  // The questions collapse apart from the notices, their line first.
  await ui.press({ key: 'count:question' })
  expect(await lines()).toEqual(['+ 2 questions', '+ 1 notice'])

  // The line expands its kind, and so does the count again.
  await ui.press({ key: 'expand:question' })
  expect(await lines()).toEqual(['+ 1 notice', 'item:3', 'item:1'])
  await ui.press({ key: 'count:question' })
  await ui.press({ key: 'count:question' })
  expect(await lines()).toEqual(['+ 1 notice', 'item:3', 'item:1'])

  // A kind with nothing open has no count to expand it from, so its items show; a new one collapses again.
  session.store.run(['project', 'inbox', 'dismiss', '2', '--session', SESSION])
  await clock.advance(TICK)
  await clock.settle()
  expect(await lines()).toEqual(['item:3', 'item:2', 'item:1'])
  session.store.write(notice({ ref: '4', number: 4, subject: 'Merged #6', postedAt: clock.now() }))
  await clock.advance(TICK)
  await clock.settle()
  expect(await lines()).toEqual(['+ 1 notice', 'item:3', 'item:1'])
  await ui.unmount()
})

test('the pull requests’ count in the header collapses them to one line in their place, and the line expands them', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  questionWorld(on, clock, [held()])
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  /** The panel's lines, a pull request or an item by its key, and a collapsed section by what it reads. */
  const lines = async () => {
    const collapsed = (await ui.find({ key: 'collapsed:pr' }))?.text ?? ''
    return (await ui.findAll({ type: 'Button' }))
      .filter(button => /^(pr|item|expand):/.test(button.key ?? ''))
      .map(button =>
        button.key === 'expand:pr'
          ? collapsed
          : button.key?.startsWith('expand:') === true
            ? button.text
            : (button.key ?? ''),
      )
  }

  expect(await lines()).toEqual(['pr:x/y#7', 'item:1'])

  // The pull requests collapse to one line, bulleted `+`, that lists them, and the header keeps counting them.
  await ui.press({ key: 'count:pr' })
  expect(await lines()).toEqual(['+ #7', 'item:1'])
  expect((await ui.find({ type: 'Text', text: '#7' }))?.props.color).toBe('error')
  expect(await ui.find({ type: 'Text', text: 'Conflicting change' })).toBeUndefined()
  expect(await headerOf(ui)).toMatch(/^\/projector +1 pull request · 1 question  \d+s$/)

  // They collapse apart from the items, and stay collapsed when the panel reloads.
  await ui.press({ key: 'count:question' })
  expect(await lines()).toEqual(['+ #7', '+ 1 question'])
  await clock.advance(TICK)
  await clock.settle()
  expect(await lines()).toEqual(['+ #7', '+ 1 question'])

  // The line expands them, and so does the count again.
  await ui.press({ key: 'expand:pr' })
  expect(await lines()).toEqual(['pr:x/y#7', '+ 1 question'])
  await ui.press({ key: 'count:pr' })
  await ui.press({ key: 'count:pr' })
  expect(await lines()).toEqual(['pr:x/y#7', '+ 1 question'])
  await ui.unmount()
})

test('a collapsed number takes the color of its row’s word, and is italic for a draft', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const numbers = ['#1', '#2', '#10', '#11', '#12', '#13', '#14', '#15', '#16', '#17', '#18', '#19']
  world(on, daemonFiles({ review: numbers.map(number => `o/r${number}`) }))
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)

  // Each row's word is the Text right after its number.
  const texts = await ui.findAll({ type: 'Text' })
  const words = numbers.map(number => {
    const word = texts[texts.findIndex(found => found.text === number) + 1]
    return [word?.text, word?.props.color]
  })

  await ui.press({ key: 'count:pr' })
  const drawn = await Promise.all(
    numbers.map(async text => {
      const props = (await ui.find({ type: 'Text', text: new RegExp(`^${text}$`) }))?.props
      return [props?.color, props?.italic === true]
    }),
  )
  expect(Object.fromEntries(numbers.map((number, at) => [number, [...(words[at] ?? []), ...(drawn[at] ?? [])]]))).toEqual({
    '#1': ['clean', 'success', 'success', false],
    '#2': ['findings', 'warning', 'warning', true],
    '#10': ['conflict', 'error', 'error', false],
    '#11': ['findings', 'warning', 'warning', false],
    '#12': ['failing', 'error', 'error', false],
    '#13': ['ready', 'suggestion', 'suggestion', false],
    '#14': ['reviewing', 'claude', 'claude', false],
    '#15': ['clean', 'success', 'success', true],
    '#16': ['conflict', 'error', 'error', true],
    // A `clean` label gives way to the hold, collapsed as on its row.
    '#17': ['conflict', 'error', 'error', false],
    '#18': ['changes', 'warning', 'warning', false],
    '#19': ['draft', undefined, undefined, true],
  })
  await ui.unmount()
})

test('collapsed pull requests list their labels in the rows’ order and status colors, and each label is a tab for its drawer', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  world(on, daemonFiles({ review: ['o/r#1', 'o/r#2', 'o/r#10', 'o/r#12'] }))
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  const label = async (text: string) => (await ui.find({ type: 'Text', text: new RegExp(`^${text}$`) }))?.props
  const drawers = async () =>
    (await ui.findAll({ type: 'Box' })).map(box => box.key ?? '').filter(key => key.startsWith('drawer:'))

  await ui.press({ key: 'count:pr' })
  expect((await ui.find({ key: 'collapsed:pr' }))?.text).toBe('+ #12 #10 #2 #1')
  expect(await ui.find({ type: 'Text', text: 'Signed-off change' })).toBeUndefined()
  // Clean is green and findings yellow, as the drawer's file counts are; a conflict, a change request, or failing
  // checks is red.
  const colors = await Promise.all(['#1', '#2', '#10', '#12'].map(async text => (await label(text))?.color))
  expect(colors).toEqual(['success', 'warning', 'error', 'error'])
  expect(await Promise.all(['#1', '#2', '#10', '#12'].map(async text => (await label(text))?.inverse))).toEqual([
    false,
    false,
    false,
    false,
  ])
  expect((await ui.findAll({ type: 'Button' })).map(button => button.key).filter(key => /^open:/.test(key ?? ''))).toEqual([
    'open:o/r#12',
    'open:o/r#10',
    'open:o/r#2',
    'open:o/r#1',
  ])

  // A label opens its drawer below the line and draws inverted, and the pull requests stay collapsed.
  await ui.press({ key: 'open:o/r#10' })
  expect((await ui.find({ key: 'collapsed:pr' }))?.text).toBe('+ #12 #10 #2 #1')
  expect(await ui.find({ key: 'pr:o/r#10' })).toBeUndefined()
  expect(await drawers()).toEqual(['drawer:o/r#10'])
  expect((await label('#10'))?.inverse).toBe(true)
  expect((await ui.find({ key: 'drawer:o/r#10' }))?.props.marginLeft).toBe(2)

  // Another label moves the one open drawer onto its pull request.
  await ui.press({ key: 'open:o/r#2' })
  expect(await drawers()).toEqual(['drawer:o/r#2'])
  expect((await label('#2'))?.inverse).toBe(true)
  expect((await label('#10'))?.inverse).toBe(false)

  // The open label closes its drawer again.
  await ui.press({ key: 'open:o/r#2' })
  expect(await drawers()).toEqual([])
  expect((await label('#2'))?.inverse).toBe(false)

  // A drawer opened before the pull requests collapsed stays open under their line, and expanding keeps it on its row.
  await ui.press({ key: 'expand:pr' })
  await ui.press({ key: 'pr:o/r#12' })
  await ui.press({ key: 'count:pr' })
  expect(await drawers()).toEqual(['drawer:o/r#12'])
  expect((await label('#12'))?.inverse).toBe(true)
  await ui.press({ key: 'expand:pr' })
  expect(await drawers()).toEqual(['drawer:o/r#12'])
  expect(await ui.find({ key: 'pr:o/r#12' })).toBeDefined()
  await ui.unmount()
})

test('the panel lists its items newest first, and a revised question keeps its place', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [
    held(),
    notice(),
    held({ ref: '3', number: 3, subject: 'Rebase first?', postedAt: NOW - 30_000 }),
  ])
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  const order = async () =>
    (await ui.findAll({ type: 'Button' })).map(button => button.key ?? '').filter(key => key.startsWith('item:'))

  expect(await order()).toEqual(['item:3', 'item:2', 'item:1'])

  // Revising the oldest question leaves it where it was posted.
  await $.tool.call({ tool: 'mcp__projector__revise', number: 1, question: 'Decline the retry finding?' })
  await clock.settle()
  expect(await order()).toEqual(['item:3', 'item:2', 'item:1'])

  // An item posted now goes on top.
  session.store.write(notice({ ref: '4', number: 4, subject: 'Merged #6', postedAt: clock.now() }))
  await clock.advance(TICK)
  await clock.settle()
  expect(await order()).toEqual(['item:4', 'item:3', 'item:2', 'item:1'])
  await ui.unmount()
})

test('the revise tool redraws the question with its new text at once, keeping its number', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [held()])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:1' })
  // You choose an option from the question as it reads now, and have not sent it yet.
  await ui.press({ key: 'answer:1.b' })

  const options = ['Add a budget of two per host', 'Ask the reviewer']
  const called = await $.tool.call({ tool: 'mcp__projector__revise', number: 1, options, detail: 'The cap is three.' })
  expect(String(called.text ?? called.result)).toBe(
    `Revised 1. Projector’s panel shows the new text, and its answer still arrives as a message that starts ANSWER 1 or DISMISSED 1. ${unclearSaid('question', '1')}`,
  )
  expect(session.project()).toContain(
    'inbox revise 1 --session s1 --option=Add a budget of two per host --option=Ask the reviewer --detail=The cap is three. --json',
  )
  // Before the panel reads the store again, the open drawer shows the new text.
  expect((await ui.find({ key: 'detail:1' }))?.props.text).toBe('The cap is three.')
  expect((await optionsOf(ui)).map(option => [option.props.hotkey, option.text])).toEqual([
    ['1', 'Decline it (recommended)'],
    ['2', 'Add a budget of two per host'],
    ['3', 'Ask the reviewer'],
  ])

  await ui.press({ key: 'close:1' })
  await $.tool.call({ tool: 'mcp__projector__revise', number: 1, question: 'Decline the retry finding?' })
  expect(await ui.find({ type: 'Text', text: 'Decline the retry finding?' })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: 'Decline the finding?' })).toBeUndefined()
  expect(await ui.find({ type: 'Button', key: 'item:1' })).toBeDefined()
  expect(await headerOf(ui)).toMatch(/^\/projector +1 pull request · 1 question  \d+s$/)

  // The answer you chose from the old text answers nothing.
  await $.prompt.submit({ text: '"Decline the finding?"\n\nAdd a budget\n', wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.store.store.get('1')?.answer).toBeUndefined()

  await ui.press({ key: 'item:1' })
  await ui.press({ key: 'answer:1.c' })
  expect(session.filled.at(-1)).toBe('insert:[1] "Decline the retry finding?"\n\n3: Ask the reviewer\n')
  await $.prompt.submit({ text: '[1] "Decline the retry finding?"\n\n3: Ask the reviewer\n', wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.store.store.get('1')?.answer).toEqual(expect.objectContaining({ letter: 'c', text: 'Ask the reviewer' }))
  expect(session.store.store.get('1')?.ref).toBe('1')
  await ui.unmount()
})

test('an answer chosen before a revise answers no question, and a pick from the new drawer answers the revised one', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const newer = held({ ref: '2', number: 2, pr: 'x/y#8', postedAt: NOW - 60_000, agentId: 'agent-1' })
  const session = questionWorld(on, clock, [held(), newer], { agents: [running('running')] })
  await startSession($, clock)
  const decline = '"Decline the finding?"\n\nDecline it\n'

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'answer:2.a' })
  await $.tool.call({ tool: 'mcp__projector__revise', number: 2, detail: 'The cap is three.' })
  expect((await ui.find({ key: 'detail:2' }))?.props.text).toBe('The cap is three.')

  // You chose that answer from the text the question had: sent, it answers neither question, though
  // the older one shares the text and offers the option. It replies to the revised question.
  await $.prompt.submit({ text: decline, wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.project().filter(command => command.startsWith('inbox answer'))).toEqual([])
  expect(session.store.store.get('1')?.answer).toBeUndefined()
  expect(session.store.store.get('2')?.answer).toBeUndefined()
  expect(session.submitted.at(-1)).toEqual({
    text: decline,
    context: [
      'The subagent Fix #7 (agent-1) asked [2] "Decline the finding?"; send it the reply this prompt gives, which leaves the question open.',
    ],
  })
  expect(await ui.find({ key: 'detail:2' })).toBeUndefined()
  expect(await ui.findAll({ type: 'Text', text: /^Decline the finding\?$/ })).toHaveLength(2)

  // The same option, picked again in the revised question's drawer, answers it.
  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'answer:2.a' })
  await $.prompt.submit({ text: decline, wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.store.store.get('2')?.answer).toEqual(expect.objectContaining({ letter: 'a' }))
  expect(session.store.store.get('1')?.answer).toBeUndefined()
  await ui.unmount()
})

test('an answer chosen before a revise rewords its question does not answer another question with the old words', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const newer = held({ ref: '2', number: 2, pr: 'x/y#8', postedAt: NOW - 60_000 })
  const session = questionWorld(on, clock, [held(), newer])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'answer:2.a' })
  await $.tool.call({ tool: 'mcp__projector__revise', number: 2, question: 'Decline the retry finding?' })
  expect(await ui.find({ key: 'detail:2' })).toBeDefined()

  await $.prompt.submit({ text: '"Decline the finding?"\n\nDecline it\n', wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.project().filter(command => command.startsWith('inbox answer'))).toEqual([])
  expect(session.store.store.get('1')?.answer).toBeUndefined()
  // The reply was to the revised question, so its drawer closes though the prompt no longer quotes it.
  expect(await ui.find({ key: 'detail:2' })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: 'Decline the retry finding?' })).toBeDefined()
  await ui.unmount()
})

test('the same answer picked for another question that shares the subject leaves a pick from before a revise answering nothing', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const newer = held({ ref: '2', number: 2, pr: 'x/y#8', postedAt: NOW - 60_000 })
  const session = questionWorld(on, clock, [held(), newer])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:1' })
  await ui.press({ key: 'answer:1.a' })
  await $.tool.call({ tool: 'mcp__projector__revise', number: 1, detail: 'The cap is three.' })
  // You pick the same option in the other question's drawer, then send the first question's quote, chosen
  // from the text it had before the revision.
  await ui.press({ key: 'close:1' })
  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'answer:2.a' })
  await $.prompt.submit({ text: '[1] "Decline the finding?"\n\nDecline it\n', wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.project().filter(command => command.startsWith('inbox answer'))).toEqual([])
  expect(session.store.store.get('1')?.answer).toBeUndefined()
  expect(session.store.store.get('2')?.answer).toBeUndefined()

  // The second question's pick still stands, so its own quote answers it.
  await $.prompt.submit({ text: '[2] "Decline the finding?"\n\nDecline it\n', wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.project().filter(command => command.startsWith('inbox answer'))).toEqual([
    'inbox answer 2.a --session s1 --json',
  ])
  expect(session.store.store.get('1')?.answer).toBeUndefined()
  await ui.unmount()
})

test('an option typed under a quote discussed before a revise answers no question, and replies to the revised one', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const newer = held({ ref: '2', number: 2, pr: 'x/y#8', postedAt: NOW - 60_000, agentId: 'agent-1' })
  const session = questionWorld(on, clock, [held(), newer], { agents: [running('running')] })
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'discuss:2' })
  await $.tool.call({ tool: 'mcp__projector__revise', number: 2, detail: 'The cap is three.' })
  // You type one of the options under the quote that discuss put there before the revision.
  const typed = '"Decline the finding?"\n\nDecline it\n'
  await $.prompt.submit({ text: typed, wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.project().filter(command => command.startsWith('inbox answer'))).toEqual([])
  expect(session.store.store.get('1')?.answer).toBeUndefined()
  expect(session.store.store.get('2')?.answer).toBeUndefined()
  expect(session.submitted.at(-1)).toEqual({
    text: typed,
    context: [
      'The subagent Fix #7 (agent-1) asked [2] "Decline the finding?"; send it the reply this prompt gives, which leaves the question open.',
    ],
  })
  expect(await ui.find({ key: 'detail:2' })).toBeUndefined()
  await ui.unmount()
})

const DECLINE = '"Decline the finding?"\n\nDecline it\n'

test('a pick for a question withdrawn before you send answers no other question', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [held(), held({ ref: '2', number: 2, pr: 'x/y#8', postedAt: NOW - 60_000 })])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'answer:2.a' })
  await $.tool.call({ tool: 'mcp__projector__withdraw', number: 2 })
  await $.prompt.submit({ text: DECLINE, wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.project().filter(command => command.startsWith('inbox answer'))).toEqual([])
  expect(session.store.store.get('1')?.answer).toBeUndefined()
  await ui.unmount()
})

test('a pick made before a revise, for a question dismissed before you send, answers no other question', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [held(), held({ ref: '2', number: 2, pr: 'x/y#8', postedAt: NOW - 60_000 })])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'answer:2.a' })
  await $.tool.call({ tool: 'mcp__projector__revise', number: 2, detail: 'The cap is three.' })
  await ui.press({ key: 'dismiss:2' })
  await clock.settle()
  expect(session.store.store.get('2')?.answer).toEqual(expect.objectContaining({ dismissed: true }))
  await $.prompt.submit({ text: DECLINE, wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.project().filter(command => command.startsWith('inbox answer'))).toEqual([])
  expect(session.store.store.get('1')?.answer).toBeUndefined()
  await ui.unmount()
})

test('the revise tool refuses what the CLI refuses, asks an old CLI to upgrade, and says when it hangs', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const answer = { letter: 'a', text: 'Decline it', answeredAt: NOW - 1_000 }
  const answered = held({ answer, deliveredAt: NOW - 1_000 })
  const session = questionWorld(on, clock, [answered])
  await startSession($, clock)
  const revise = { tool: 'mcp__projector__revise' as const, number: 1, question: 'Decline the retry finding?' }

  const resolved = await $.tool.call(revise)
  expect(resolved.deny ?? resolved.text).toBe('1 is already answered')

  const unknown = await $.tool.call({ ...revise, number: 9 })
  expect(unknown.deny ?? unknown.text).toBe('no item 9')

  const empty = await $.tool.call({ tool: 'mcp__projector__revise', number: 1 })
  expect(empty.deny ?? empty.text).toBe(
    'give what changes: `question`, `notice`, `request`, `start`, `detail`, `recommendation`, or `options`',
  )

  session.store.failing.locks = 1
  const busy = await $.tool.call(revise)
  expect(busy.deny ?? busy.text).toBe(BUSY)

  Object.assign(session.store.refusal, { code: 2, message: "error: argument inbox_command: invalid choice: 'revise'" })
  const old = await $.tool.call(revise)
  expect(old.deny ?? old.text).toBe("error: argument inbox_command: invalid choice: 'revise'; run project upgrade")

  Object.assign(session.store.refusal, { code: undefined, rejection: 'project timed out after 15000 ms' })
  const hung = await $.tool.call(revise)
  expect(hung.deny ?? hung.text).toMatch(/^project did not finish \(.*\); ask the revised question in the conversation instead$/)
  expect(session.store.store.get('1')).toEqual(answered)
})

test('snooze hides either kind for an hour, then brings a hidden panel back', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [held(), notice()])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:1' })
  await ui.press({ key: 'snooze:1' })
  await ui.press({ key: 'snooze-60:1' })
  await clock.settle()
  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'snooze:2' })
  await ui.press({ key: 'snooze-60:2' })
  await clock.settle()
  expect(session.project()).toContain('inbox snooze 1 --for 60 --session s1 --json')
  expect(session.project()).toContain('inbox snooze 2 --for 60 --session s1 --json')
  // Each stays listed for 30 seconds, out of the header's counts, and then leaves the panel.
  expect(await ui.find({ type: 'Text', text: 'Decline the finding?' })).toBeDefined()
  expect(await headerOf(ui)).toMatch(/^\/projector +1 pull request  \d+s$/)
  await clock.advance(30_000 + TICK)
  await clock.settle()
  expect(await ui.find({ type: 'Text', text: /Decline the finding|Force-pushed/ })).toBeUndefined()
  await ui.unmount()

  await clock.advance(TICK)
  await clock.settle()
  await $.command.run(COMMAND)
  await clock.advance(HOUR - 2 * TICK - 30_000)
  await clock.settle()
  const hidden = await $.ui.mount(PANEL)
  expect(await hidden.find({ type: 'Text', text: ENGINE_SITE })).toBeDefined()
  await hidden.unmount()

  await clock.advance(2 * TICK)
  await clock.settle()
  const woken = await $.ui.mount(PANEL)
  expect(await woken.find({ type: 'Text', text: ENGINE_SITE })).toBeUndefined()
  expect(await woken.find({ type: 'Text', text: 'Decline the finding?' })).toBeDefined()
  expect(await woken.find({ type: 'Text', text: FORCE_PUSHED })).toBeDefined()
  expect(await headerOf(woken)).toMatch(/^\/projector +1 pull request · 1 question · 1 notice  \d+s$/)
  await woken.unmount()
})

test('a dismiss or snooze that finds the store locked says so and leaves the item open', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [held()])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:1' })
  session.store.failing.locks = 2
  for (const keys of [['dismiss:1'], ['snooze:1', 'snooze-60:1']]) {
    for (const key of keys) await ui.press({ key })
    await clock.settle()
  }
  expect(session.toasts).toEqual([`projector: ${BUSY}`, `projector: ${BUSY}`])
  expect(session.store.store.get('1')).toEqual(held())
  expect(await ui.find({ type: 'Button', key: 'dismiss:1' })).toBeDefined()
  await ui.unmount()
})

test('a snooze ended while a tick reads the store brings a hidden panel back', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [held({ snoozedUntil: NOW + HOUR })])
  await startSession($, clock)
  await $.command.run(COMMAND)
  await clock.advance(TICK)
  await clock.settle()

  // `snooze --for 0` lands after the next tick's `list` read the store, before that list returns.
  session.store.during.list = () => session.store.write({ ...held(), snoozedUntil: clock.now() })
  session.store.write(held({ snoozedUntil: NOW + HOUR }))
  await clock.advance(TICK)
  await clock.settle()
  const hidden = await $.ui.mount(PANEL)
  expect(await hidden.find({ type: 'Text', text: ENGINE_SITE })).toBeDefined()
  await hidden.unmount()

  await clock.advance(2 * TICK)
  await clock.settle()
  const woken = await $.ui.mount(PANEL)
  expect(await woken.find({ type: 'Text', text: ENGINE_SITE })).toBeUndefined()
  expect(await woken.find({ type: 'Text', text: 'Decline the finding?' })).toBeDefined()
  await woken.unmount()
})

test('an item dismissed from a terminal while snoozed does not return', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [notice()])
  await startSession($, clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'snooze:2' })
  await ui.press({ key: 'snooze-60:2' })
  await clock.advance(TICK)
  await clock.settle()
  await ui.unmount()
  await $.command.run(COMMAND)
  session.store.run(['project', 'inbox', 'dismiss', '2', '--session', SESSION])

  await clock.advance(HOUR + 2 * TICK)
  await clock.settle()
  const hidden = await $.ui.mount(PANEL)
  expect(await hidden.find({ type: 'Text', text: ENGINE_SITE })).toBeDefined()
  await hidden.unmount()
})

test('a sent prompt that quotes a notice answers nothing, and closes its drawer', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [notice()])
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:2' })
  expect(await ui.find({ type: 'Button', key: 'discuss:2' })).toBeDefined()

  await $.prompt.submit({ text: `"${FORCE_PUSHED}"\n\nThanks`, wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.project().filter(command => /^inbox (answer|dismiss|claim)/.test(command))).toEqual([])
  expect(session.store.store.get('2')?.answer).toBeUndefined()
  // The notice stays in the panel, but the reply is done with its drawer.
  expect(await ui.find({ type: 'Button', key: 'discuss:2' })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: FORCE_PUSHED })).toBeDefined()
  await ui.unmount()
})

test('a snoozed item read at the start leaves a hidden panel hidden until its time', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  questionWorld(on, clock, [notice({ snoozedUntil: NOW + 3 * TICK })], { subscriptions: {} })
  await startSession($, clock)
  await clock.advance(TICK)
  await clock.settle()
  const hidden = await $.ui.mount(PANEL)
  expect(await hidden.find({ type: 'Text', text: ENGINE_SITE })).toBeDefined()
  await hidden.unmount()

  await clock.advance(3 * TICK)
  await clock.settle()
  const woken = await $.ui.mount(PANEL)
  expect(await woken.find({ type: 'Text', text: FORCE_PUSHED })).toBeDefined()
  await woken.unmount()
})

test('an item whose snooze ends while the panel is hidden is drawn the moment the panel returns', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  questionWorld(on, clock, [notice({ snoozedUntil: NOW + 3 * TICK })])
  await startSession($, clock)
  await $.command.run(COMMAND)

  // The tick that sees the snooze end brings the panel back.
  await clock.advance(3 * TICK)
  await clock.settle()
  const woken = await $.ui.mount(PANEL)
  expect(await woken.find({ type: 'Text', text: FORCE_PUSHED })).toBeDefined()
  expect(await headerOf(woken)).toMatch(/^\/projector +1 pull request · 1 notice  \d+s$/)
  await woken.unmount()
})

/** The keys of an item's drawer actions, in the order its row draws them. */
async function actionsOf(ui: Pick<Mounted, 'findAll'>, ref: string): Promise<string[]> {
  const pattern = new RegExp(`^(unclear|discuss|dismiss|snooze|unsnooze|restore):${ref}$`)
  return (await ui.findAll({ type: 'Button' })).map(button => button.key ?? '').filter(key => pattern.test(key))
}

test('dismiss closes an item’s drawer and strikes it through, and its drawer offers restore in dismiss’s place', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [held()])
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  const line = () => ui.find({ type: 'Text', text: 'Decline the finding?' })

  await ui.press({ key: 'item:1' })
  expect(await actionsOf(ui, '1')).toEqual(['unclear:1', 'discuss:1', 'dismiss:1', 'snooze:1'])
  await ui.press({ key: 'dismiss:1' })
  await clock.settle()
  // The drawer closes, and the line stays, muted in the subtle color and struck through.
  expect(await ui.find({ key: 'detail:1' })).toBeUndefined()
  const dismissed = await line()
  expect([dismissed?.props.color, dismissed?.props.dimColor, dismissed?.props.strikethrough]).toEqual([
    'subtle',
    undefined,
    true,
  ])

  // Its line opens the drawer again, where restore takes dismiss's place.
  await ui.press({ key: 'item:1' })
  expect(await actionsOf(ui, '1')).toEqual(['discuss:1', 'restore:1'])
  await ui.press({ key: 'restore:1' })
  await clock.settle()
  expect(session.project()).toContain('inbox restore 1 --session s1 --json')
  // The drawer stays open on the question, open again, with dismiss back in its place.
  expect(await ui.find({ key: 'detail:1' })).toBeDefined()
  expect(await ui.find({ key: 'answer:1.a' })).toBeDefined()
  expect(await actionsOf(ui, '1')).toEqual(['unclear:1', 'discuss:1', 'dismiss:1', 'snooze:1'])
  const restored = await line()
  expect([restored?.props.color, restored?.props.strikethrough]).toEqual(['permission', false])
  expect(session.store.store.get('1')).toEqual(held())

  // The dismissal had not gone out, so the restore sends nothing.
  await clock.advance(TICK)
  await clock.settle()
  expect(session.submitted).toEqual([])

  // Once the agent has heard DISMISSED, a restore sends RESTORED after it.
  await ui.press({ key: 'dismiss:1' })
  await clock.advance(1)
  await clock.settle()
  expect(session.submitted.map(one => one.text)).toEqual(['DISMISSED 1 Decline the finding?'])
  await ui.press({ key: 'item:1' })
  await ui.press({ key: 'restore:1' })
  await clock.advance(1)
  await clock.settle()
  expect(session.submitted.map(one => one.text)).toEqual([
    'DISMISSED 1 Decline the finding?',
    'RESTORED 1 Decline the finding?',
  ])
  expect(Object.keys(session.store.store.get('1') ?? {})).not.toContain('restoredAt')

  // Picking an option answers it as if it had never been dismissed.
  await ui.press({ key: 'answer:1.b' })
  await $.prompt.submit({ text: '"Decline the finding?"\n\nAdd a budget\n', wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.store.store.get('1')?.answer).toEqual(expect.objectContaining({ letter: 'b' }))
  await ui.unmount()
})

test('snooze closes an item’s drawer and mutes it for 30 seconds, and its drawer offers unsnooze in snooze’s place', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [held(), notice()])
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  const line = () => ui.find({ type: 'Text', text: FORCE_PUSHED })

  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'snooze:2' })
  await ui.press({ key: 'snooze-60:2' })
  await clock.settle()
  expect(session.project()).toContain('inbox snooze 2 --for 60 --session s1 --json')
  // The drawer closes, and the line stays in the subtle color, not struck through, out of the header's count.
  expect(await ui.find({ key: 'detail:2' })).toBeUndefined()
  const snoozed = await line()
  expect([snoozed?.props.color, snoozed?.props.dimColor, snoozed?.props.strikethrough]).toEqual([
    'subtle',
    undefined,
    false,
  ])
  expect(await headerOf(ui)).toMatch(/^\/projector +1 pull request · 1 question  \d+s$/)

  // Its line opens the drawer again, where unsnooze takes snooze's place.
  await ui.press({ key: 'item:2' })
  expect(await actionsOf(ui, '2')).toEqual(['unclear:2', 'discuss:2', 'dismiss:2', 'unsnooze:2'])
  await ui.press({ key: 'unsnooze:2' })
  await clock.settle()
  expect(session.project()).toContain('inbox restore 2 --session s1 --json')
  expect(await ui.find({ key: 'detail:2' })).toBeDefined()
  expect(await actionsOf(ui, '2')).toEqual(['unclear:2', 'discuss:2', 'dismiss:2', 'snooze:2'])
  expect((await line())?.props.color).toBe('inactive')
  expect(session.store.store.get('2')).toEqual(notice())

  // Snoozed again, it leaves the panel 30 seconds later, and nothing reached the agent.
  await ui.press({ key: 'snooze:2' })
  await ui.press({ key: 'snooze-15:2' })
  await clock.advance(30_000 - TICK)
  await clock.settle()
  expect(await line()).toBeDefined()
  await clock.advance(2 * TICK)
  await clock.settle()
  expect(await line()).toBeUndefined()
  expect(session.submitted).toEqual([])
  expect(session.project().filter(command => command.startsWith('inbox claim'))).toEqual([])
  await ui.unmount()
})

test('the restore tool brings a dismissed item back at once, its old drawer closed, and its agent hears RESTORED', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const dismissed = { dismissed: true as const, answeredAt: NOW - 1_000 }
  const heard = held({ answer: dismissed, deliveredAt: NOW - 1_000 })
  const read = notice({ answer: dismissed, deliveredAt: NOW - 1_000 })
  const session = questionWorld(on, clock, [heard, read])
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)

  // You open the dismissed question's drawer, and the question leaves the panel 30 seconds after its dismissal.
  await ui.press({ key: 'item:1' })
  expect(await actionsOf(ui, '1')).toEqual(['discuss:1', 'restore:1'])
  await clock.advance(30_000)
  await clock.settle()
  expect(await ui.find({ type: 'Text', text: 'Decline the finding?' })).toBeUndefined()

  const called = await $.tool.call({ tool: 'mcp__projector__restore', number: 1 })
  expect(String(called.text ?? called.result)).toBe(
    'Restored 1. It is open in Projector’s panel again, and its answer arrives as a message that starts ANSWER 1 or DISMISSED 1. An agent that already heard DISMISSED 1 hears RESTORED 1 first.',
  )
  expect(session.project()).toContain('inbox restore 1 --session s1 --json')
  // Before the panel reads the store again, the question is open in the panel, and its old drawer stays closed.
  const line = await ui.find({ type: 'Text', text: 'Decline the finding?' })
  expect([line?.props.color, line?.props.strikethrough]).toEqual(['permission', false])
  expect(await ui.find({ key: 'detail:1' })).toBeUndefined()
  expect(await headerOf(ui)).toMatch(/^\/projector +1 pull request · 1 question  \d+s$/)
  await clock.advance(TICK)
  await clock.settle()
  expect(session.submitted.map(one => one.text)).toEqual(['RESTORED 1 Decline the finding?'])

  // A notice comes back too, and nothing goes to the agent.
  const told = await $.tool.call({ tool: 'mcp__projector__restore', number: 2 })
  expect(String(told.text ?? told.result)).toBe(
    `Restored 2. It is back in Projector’s panel until the person dismisses it. ${unclearSaid('notice', '2')} Nothing else comes back to you.`,
  )
  expect(await ui.find({ type: 'Text', text: FORCE_PUSHED })).toBeDefined()
  await clock.advance(TICK)
  await clock.settle()
  expect(session.submitted).toHaveLength(1)
  await ui.unmount()
})

test('a restore brings a hidden panel back, from the tool or from a terminal, as a new item does', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const dismissed = { dismissed: true as const, answeredAt: NOW - 60_000 }
  const session = questionWorld(on, clock, [
    held({ answer: dismissed, deliveredAt: NOW - 60_000 }),
    notice({ snoozedAt: NOW - 60_000, snoozedUntil: NOW + HOUR }),
    held({ ref: '3', number: 3, subject: 'Rebase first?', answer: dismissed, deliveredAt: NOW - 60_000 }),
  ])
  await startSession($, clock)
  const isHidden = async () => {
    const ui = await $.ui.mount(PANEL)
    const hidden = (await ui.find({ type: 'Text', text: ENGINE_SITE })) !== undefined
    await ui.unmount()
    return hidden
  }
  const hide = async () => {
    await $.command.run(COMMAND)
    await clock.advance(TICK)
    await clock.settle()
    expect(await isHidden()).toBe(true)
  }

  await hide()
  await $.tool.call({ tool: 'mcp__projector__restore', number: 1 })
  await clock.advance(1)
  await clock.settle()
  expect(await isHidden()).toBe(false)

  // Unsnoozing or restoring from a terminal brings it back on the next tick.
  for (const ref of ['2', '3']) {
    await hide()
    session.store.run(['project', 'inbox', 'restore', ref, '--session', SESSION])
    await clock.advance(TICK)
    await clock.settle()
    expect(await isHidden()).toBe(false)
  }
  const ui = await $.ui.mount(PANEL)
  expect(await headerOf(ui)).toMatch(/^\/projector +1 pull request · 2 questions · 1 notice  \d+s$/)
  await ui.unmount()
})

test('the restore tool refuses what the CLI refuses, asks an old CLI to upgrade, and says when it hangs', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const answer = { letter: 'a', text: 'Decline it', answeredAt: NOW - 1_000 }
  const answered = held({ answer, deliveredAt: NOW - 1_000 })
  const session = questionWorld(on, clock, [answered, notice()])
  await startSession($, clock)
  const restore = { tool: 'mcp__projector__restore' as const, number: 1 }

  const resolved = await $.tool.call(restore)
  expect(resolved.deny ?? resolved.text).toBe('1 is already answered')

  const open = await $.tool.call({ ...restore, number: 2 })
  expect(open.deny ?? open.text).toBe('2 is open, so there is nothing to restore')

  const unknown = await $.tool.call({ ...restore, number: 9 })
  expect(unknown.deny ?? unknown.text).toBe('no item 9')

  session.store.failing.locks = 1
  const busy = await $.tool.call(restore)
  expect(busy.deny ?? busy.text).toBe(BUSY)

  Object.assign(session.store.refusal, { code: 2, message: "error: argument inbox_command: invalid choice: 'restore'" })
  const old = await $.tool.call(restore)
  expect(old.deny ?? old.text).toBe("error: argument inbox_command: invalid choice: 'restore'; run project upgrade")

  Object.assign(session.store.refusal, { code: undefined, rejection: 'project timed out after 15000 ms' })
  const hung = await $.tool.call(restore)
  expect(hung.deny ?? hung.text).toMatch(
    /^project did not finish \(.*\); tell the person in the conversation that it could not be restored$/,
  )
  expect(session.store.store.get('1')).toEqual(answered)
  expect(session.store.store.get('2')).toEqual(notice())
})

test('an open question’s options are Buttons on the digits 1 to 5, only while its drawer is open, and 6 says you don’t understand', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  // The recommendation and four more options, the most the ask tool takes.
  const choices = ['Decline it', 'Add a budget', 'Cap per host', 'Ask the reviewer', 'Split the change']
  const session = questionWorld(on, clock, [held({ choices }), notice()])
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  const digits = () => digitsOf(ui)

  // A closed drawer leaves the digits to the prompt, and a notice's drawer takes only `0`, on its line, and its actions'.
  expect(await digits()).toEqual([])
  await ui.press({ key: 'item:2' })
  expect(await digits()).toEqual(['close:2', 'unclear:2', 'discuss:2', 'dismiss:2', 'snooze:2'])
  await ui.press({ key: 'close:2' })

  await ui.press({ key: 'item:1' })
  expect((await optionsOf(ui)).map(option => [option.key, option.props.hotkey])).toEqual([
    ['answer:1.a', '1'],
    ['answer:1.b', '2'],
    ['answer:1.c', '3'],
    ['answer:1.d', '4'],
    ['answer:1.e', '5'],
  ])
  expect((await ui.find({ type: 'Button', key: 'unclear:1' }))?.props.hotkey).toBe('6')
  // Pressing the fifth, by its digit or Enter, fills the prompt as clicking its number did, and sending it answers.
  await ui.press({ key: 'answer:1.e' })
  expect(session.filled).toEqual(['insert:[1] "Decline the finding?"\n\n5: Split the change\n'])
  await $.prompt.submit({ text: '[1] "Decline the finding?"\n\n5: Split the change\n', wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.store.store.get('1')?.answer).toEqual(expect.objectContaining({ letter: 'e', text: 'Split the change' }))

  // The answered question's drawer lists its options with no digits; only its line and discuss take one.
  await ui.press({ key: 'item:1' })
  expect(await ui.find({ type: 'Text', text: /^Split the change ✓$/ })).toBeDefined()
  expect(await digits()).toEqual(['close:1', 'discuss:1'])
  await ui.unmount()
})

test('a question stored with six choices, or a request with Start and five options, keeps them on 1 to 6 and offers I don’t understand without a digit', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const choices = ['Decline it', 'Add a budget', 'Cap per host', 'Ask the reviewer', 'Wait a day', 'Split the change']
  const options = ['Looks good', 'Some feedback', 'Crashed', 'Wrong build', 'Could not sign in']
  const session = questionWorld(on, clock, [held({ choices }), requested({ start: INSTALL, choices: options })])
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  const lines = async () =>
    (await ui.findAll({ type: 'Button' })).map(button => `${button.key ?? ''} ${String(button.props.hotkey ?? '')}`)

  await ui.press({ key: 'item:1' })
  expect(await lines()).toEqual([
    'close:1 0',
    'answer:1.a 1',
    'answer:1.b 2',
    'answer:1.c 3',
    'answer:1.d 4',
    'answer:1.e 5',
    'answer:1.f 6',
    'unclear:1 ',
    'discuss:1 7',
    'dismiss:1 8',
    'snooze:1 9',
  ])
  await ui.press({ key: 'close:1' })

  await ui.press({ key: 'item:3' })
  expect(await lines()).toEqual([
    'close:3 0',
    'start:3 1',
    'outcome:3.a 2',
    'outcome:3.b 3',
    'outcome:3.c 4',
    'outcome:3.d 5',
    'outcome:3.e 6',
    'unclear:3 ',
    'discuss:3 7',
    'dismiss:3 8',
    'snooze:3 9',
  ])
  // A click or Enter still presses it, and what it puts in the prompt says so once sent.
  await ui.press({ key: 'unclear:3' })
  expect(session.filled.at(-1)).toBe('insert:[3] "Test the gutters"\n\nI don\'t understand ')
  await $.prompt.submit({ text: '[3] "Test the gutters"\n\nI don\'t understand ', wait: false, origin: { kind: 'composer' } })
  await clock.settle()
  expect(session.project()).toContain('inbox unclear 3 --subject=Test the gutters --detail=1. Open Fyra. --session s1 --json')
  expect(session.store.store.get('3')?.unclear).toBeDefined()
  await ui.unmount()
})

test('an open item’s line closes its drawer on 0, and no other line takes 0', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const answer = { letter: 'a', text: 'Decline it', answeredAt: NOW - 1_000 }
  const dismissed = { dismissed: true as const, answeredAt: NOW - 1_000 }
  const snoozed = { snoozedAt: NOW - 1_000, snoozedUntil: NOW + HOUR }
  questionWorld(on, clock, [
    held(),
    notice(),
    held({ ref: '3', number: 3, subject: 'Rebase first?', answer, deliveredAt: NOW - 1_000 }),
    notice({ ref: '4', number: 4, subject: 'Pushed a fix', answer: dismissed, deliveredAt: NOW - 1_000 }),
    notice({ ref: '5', number: 5, subject: 'Merged #6', ...snoozed }),
  ])
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  const zeros = async () =>
    (await ui.findAll({ type: 'Button' })).flatMap(button => (button.props.hotkey === '0' ? [button.key] : []))

  // No line of the list takes `0`, nor a pull request's drawer.
  expect(await zeros()).toEqual([])
  await ui.press({ key: 'pr:x/y#7' })
  expect(await zeros()).toEqual([])
  await ui.press({ key: 'pr:x/y#7' })

  // Each open item's line takes `0`, whatever state the item is in, and pressing it closes the drawer.
  for (const ref of ['1', '2', '3', '4', '5']) {
    await ui.press({ key: `item:${ref}` })
    const line = await ui.find({ type: 'Button', key: `close:${ref}` })
    expect([line?.props.hotkey, line?.props.plain]).toEqual(['0', true])
    expect(await zeros()).toEqual([`close:${ref}`])
    await ui.press({ key: `close:${ref}` })
    expect(await ui.find({ type: 'Button', key: `close:${ref}` })).toBeUndefined()
    expect(await ui.find({ type: 'Button', key: `item:${ref}` })).toBeDefined()
  }
  await ui.unmount()
})

/** The open drawer's action lines, in order: each one's key, the letter that presses it, and its label. */
async function actionLinesOf(ui: Pick<Mounted, 'findAll'>): Promise<string[]> {
  const actions = (await ui.findAll({ type: 'Button' })).filter(button =>
    /^(unclear|discuss|dismiss|snooze|unsnooze|restore):/.test(button.key ?? ''),
  )
  return actions.map(action => `${action.key ?? ''} ${String(action.props.hotkey ?? '')} ${action.text}`)
}

/**
 * How far an item's open drawer is indented, beside the width of the key prefix
 * the engine draws before the item's line, as `0: `: equal when the drawer's
 * lines start under the item's text.
 */
async function drawerIndentOf(ui: Pick<Mounted, 'find'>, ref: string): Promise<[unknown, number]> {
  const drawer = await ui.find({ key: `drawer:item:${ref}` })
  const line = await ui.find({ type: 'Button', key: `close:${ref}` })
  return [drawer?.props.marginLeft, `${String(line?.props.hotkey ?? '')}: `.length]
}

/** An item's open drawer, row by row: a Text by its text, any other element by its key or type. */
async function drawerRowsOf(ui: Pick<Mounted, 'findAll'>): Promise<string[]> {
  const drawer = (await ui.findAll({ type: 'Box' })).find(box => box.key?.startsWith('drawer:item:'))
  type Row = { type: string; props: { key?: string }; children?: unknown[] }
  return ((drawer?.children ?? []) as Row[]).map(row =>
    row.type === 'Text'
      ? `text:${(row.children ?? []).filter(part => typeof part === 'string').join('')}`
      : (row.props.key ?? row.type),
  )
}

/** The Button that names each file in x/y#7's open drawer, with its key and the text it draws. */
async function fileLinesOf(ui: Pick<Mounted, 'findAll'>) {
  const buttons = await ui.findAll({ type: 'Button' })
  return buttons.flatMap(button => {
    const key = button.props.key
    return typeof key === 'string' && key.startsWith('toggle-file:x/y#7:') ? [{ key, text: button.text }] : []
  })
}

/**
 * What x/y#7's open drawer lists once every file is open: each file's name, and each of its threads' link and text.
 * Each thread's line sits inside its file's. It leaves its Text free to wrap, because a terminal without hyperlinks
 * draws the URL after the text, and a Text that truncates would cut the URL.
 */
async function threadsOf(ui: Pick<Mounted, 'find' | 'findAll' | 'press'>) {
  type Node = { type: string; props?: { key?: string; href?: string; wrap?: string; marginLeft?: number }; children: Node[] }
  for (const toggle of await fileLinesOf(ui)) {
    if (toggle.text.startsWith('+')) await ui.press({ key: toggle.key })
  }
  const drawer = await ui.find({ key: 'drawer:x/y#7' })
  const files = ((drawer?.children ?? []) as unknown[]).flat() as (Node | false | null)[]
  return files.flatMap(file => {
    if (!file || !file.props?.key?.startsWith('file:')) return []
    const inner = file.children.flat().find(child => child && child.type === 'Box')
    expect(inner?.props?.marginLeft).toBe(2)
    return [
      {
        file: file.props.key.slice('file:x/y#7:'.length),
        threads: (inner?.children ?? []).flat().map(line => {
          expect(line.props?.wrap).toBeUndefined()
          const link = line.children[0]
          expect(link?.type).toBe('Link')
          return [link?.props?.href, link?.children.join('')]
        }),
      },
    ]
  })
}

/** The buttons a drawer's actions row draws side by side, named as `actionLinesOf` names them. */
async function rowOf(ui: Pick<Mounted, 'find'>, key: string): Promise<string[]> {
  const row = await ui.find({ key })
  expect(row?.props.flexDirection).toBe('row')
  const keys = ((row?.children ?? []) as unknown[]).flat().map(part => (part as { props: { key?: string } }).props.key)
  return Promise.all(
    keys.map(async name => {
      const button = await ui.find({ type: 'Button', key: name })
      return `${name ?? ''} ${String(button?.props.hotkey ?? '')} ${button?.text ?? ''}`
    }),
  )
}

test('a drawer’s actions follow its options: I don’t understand on 6, then discuss, dismiss, and snooze on one line', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const declined = { dismissed: true as const, declined: true as const, answeredAt: NOW - 1_000 }
  questionWorld(on, clock, [
    held(),
    notice(),
    requested(),
    requested({ ref: '4', number: 4, subject: 'Sign in', answer: declined, deliveredAt: NOW - 1_000 }),
  ])
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)

  // No line of the list takes a key; only an open drawer's lines do.
  expect((await ui.findAll({ type: 'Button' })).filter(button => button.props.hotkey !== undefined)).toEqual([])

  // A question's options and actions are one list: the options from 1, then the actions on 6 to 9, I don't
  // understand first, above discuss.
  await ui.press({ key: 'item:1' })
  expect((await ui.findAll({ type: 'Button' })).map(button => button.key)).toEqual([
    'close:1',
    'answer:1.a',
    'answer:1.b',
    'unclear:1',
    'discuss:1',
    'dismiss:1',
    'snooze:1',
  ])
  expect(await actionLinesOf(ui)).toEqual([
    "unclear:1 6 I don't understand",
    'discuss:1 7 Discuss',
    'dismiss:1 8 Dismiss',
    'snooze:1 9 Snooze',
  ])
  // The drawer starts under the item's text, past the `0: ` the engine draws before it, so `1:` and the detail sit
  // under the question's first letter.
  expect(await drawerIndentOf(ui, '1')).toEqual([3, 3])
  // A blank line sets the actions apart from the options, as one sets the detail apart, and no `|` joins them.
  // I don't understand has a line of its own, and discuss, dismiss, and snooze share the drawer's last line.
  expect(await drawerRowsOf(ui)).toEqual([
    'text: ',
    'detail:1',
    'text: ',
    'answer:1.a',
    'answer:1.b',
    'text: ',
    'unclear:1',
    'actions:1',
  ])
  expect(await rowOf(ui, 'actions:1')).toEqual(['discuss:1 7 Discuss', 'dismiss:1 8 Dismiss', 'snooze:1 9 Snooze'])
  expect(await ui.findAll({ type: 'Text', text: '|' })).toEqual([])

  // The lengths snooze offers take the options' place, under the detail, with the blank line above them.
  await ui.press({ key: 'snooze:1' })
  expect(await drawerRowsOf(ui)).toEqual([
    'text: ',
    'detail:1',
    'text: ',
    'snooze-15:1',
    'snooze-60:1',
    'snooze-240:1',
    'snooze-1440:1',
    'actions:1',
  ])
  expect(await rowOf(ui, 'actions:1')).toEqual(['cancel:1 9 Cancel'])

  // Snoozed, unsnooze takes snooze's place.
  await ui.press({ key: 'snooze-60:1' })
  await clock.settle()
  await ui.press({ key: 'item:1' })
  expect(await actionLinesOf(ui)).toEqual([
    "unclear:1 6 I don't understand",
    'discuss:1 7 Discuss',
    'dismiss:1 8 Dismiss',
    'unsnooze:1 9 Unsnooze',
  ])

  // Dismissed, restore takes dismiss's place, and a resolved item has nothing to snooze and nothing to explain.
  await ui.press({ key: 'dismiss:1' })
  await clock.settle()
  await ui.press({ key: 'item:1' })
  expect(await actionLinesOf(ui)).toEqual(['discuss:1 7 Discuss', 'restore:1 8 Restore'])
  // A resolved question still lists its options, with the blank line under them, under the item's text.
  expect((await drawerRowsOf(ui)).slice(2)).toEqual([
    'text: ',
    'text:Decline it',
    'text:Add a budget',
    'text: ',
    'actions:1',
  ])
  expect(await rowOf(ui, 'actions:1')).toEqual(['discuss:1 7 Discuss', 'restore:1 8 Restore'])
  expect(await drawerIndentOf(ui, '1')).toEqual([3, 3])
  await ui.press({ key: 'close:1' })

  // A notice's drawer offers the same actions.
  await ui.press({ key: 'item:2' })
  expect(await actionLinesOf(ui)).toEqual([
    "unclear:2 6 I don't understand",
    'discuss:2 7 Discuss',
    'dismiss:2 8 Dismiss',
    'snooze:2 9 Snooze',
  ])
  expect(await drawerRowsOf(ui)).toEqual(['text: ', 'detail:2', 'text: ', 'unclear:2', 'actions:2'])
  expect(await drawerIndentOf(ui, '2')).toEqual([3, 3])
  await ui.press({ key: 'close:2' })

  // A request's drawer offers them too, and a declined one, being resolved, offers no I don't understand.
  await ui.press({ key: 'item:3' })
  expect(await actionLinesOf(ui)).toEqual([
    "unclear:3 6 I don't understand",
    'discuss:3 7 Discuss',
    'dismiss:3 8 Dismiss',
    'snooze:3 9 Snooze',
  ])
  await ui.press({ key: 'close:3' })
  await ui.press({ key: 'item:4' })
  expect(await actionLinesOf(ui)).toEqual(['discuss:4 7 Discuss', 'restore:4 8 Restore'])
  await ui.press({ key: 'close:4' })

  // A pull request's drawer has its actions above its links, the links with no letters.
  await ui.press({ key: 'pr:x/y#7' })
  expect(await actionLinesOf(ui)).toEqual(['discuss:x/y#7 7 Discuss', 'dismiss:x/y#7 8 Dismiss'])
  await ui.unmount()
})

test('a keyed line’s label takes the color of the `: ` before it, so it inverts as one block', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  questionWorld(on, clock, [held()])
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)

  // The engine draws a plain Button's key in its accent color and the `: ` in
  // the Button's own color, which takes no color, `hover`, or `dimColor` from
  // the panel. A label of plain text, with no colored child, takes that same
  // color, at rest and inverted.
  const partsOf = async (key: string) => {
    const line = await ui.find({ type: 'Button', key })
    return {
      key: line?.props.hotkey,
      plain: line?.props.plain,
      line: [line?.props.color, line?.props.hover, line?.props.dimColor],
      label: [line?.props.label, line?.children],
    }
  }
  await ui.press({ key: 'item:1' })
  expect(await partsOf('answer:1.a')).toEqual({
    key: '1',
    plain: true,
    line: [undefined, undefined, undefined],
    label: ['Decline it (recommended)', []],
  })
  expect(await partsOf('answer:1.b')).toEqual({
    key: '2',
    plain: true,
    line: [undefined, undefined, undefined],
    label: ['Add a budget', []],
  })
  expect(await partsOf('dismiss:1')).toEqual({
    key: '8',
    plain: true,
    line: [undefined, undefined, undefined],
    label: ['Dismiss', []],
  })
  await ui.press({ key: 'close:1' })

  await ui.press({ key: 'pr:x/y#7' })
  expect(await partsOf('discuss:x/y#7')).toEqual({
    key: '7',
    plain: true,
    line: [undefined, undefined, undefined],
    label: ['Discuss', []],
  })
  await ui.unmount()
})

/**
 * Moves the panel's focus ring as the person's Tab or ctrl+x tab does, and
 * records each element the panel then tried to move the ring onto. The kit
 * serves no `$.ui.focus`, so it refuses every move the panel tries, and the
 * debug line the panel writes for a refused move names the element.
 */
function keyboardOf(on: On) {
  const tried: string[] = []
  on('ui.focus', { plugin: '*' }, () => ({}))
  on('ui.log', ($, e) => {
    const element = /^projector: the focus stayed off (\S+): /.exec(e.text)?.[1]
    if (element !== undefined) tried.push(element)
    return { value: undefined }
  })
  const tab = ($: Engine, element: string) =>
    $.ui.focus({
      component: 'AbovePrompt',
      requestId: 'above-prompt',
      plugin: 'projector',
      element,
      origin: { kind: 'person' },
    })
  return { tried, tab }
}

test('Enter on a line moves the ring into the drawer it opens and back onto the line, and a click moves nothing', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const answer = { letter: 'a', text: 'Decline it', answeredAt: NOW - 1_000 }
  const answered = held({ ref: '3', number: 3, answer, deliveredAt: NOW - 1_000 })
  const starting = requested({ ref: '4', number: 4, start: INSTALL })
  const plain = requested({ ref: '5', number: 5, subject: 'Sign in to TestFlight' })
  questionWorld(on, clock, [held(), notice(), answered, starting, plain])
  const { tried, tab } = keyboardOf(on)
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)

  // A click, with the ring on nothing or on another line, leaves the ring alone.
  await ui.press({ key: 'item:1' })
  await ui.press({ key: 'close:1' })
  await tab($, 'pr:x/y#7')
  await ui.press({ key: 'item:1' })
  await ui.press({ key: 'close:1' })
  expect(tried).toEqual([])

  // Enter on a question's line moves the ring onto its first option, and Enter
  // on the open line moves it back onto the line in the list.
  await tab($, 'item:1')
  await ui.press({ key: 'item:1' })
  expect(tried).toEqual(['answer:1.a'])
  await tab($, 'close:1')
  await ui.press({ key: 'close:1' })
  expect(tried).toEqual(['answer:1.a', 'item:1'])

  // A notice's drawer and an answered question's have no options to press, so the ring goes onto discuss.
  await tab($, 'item:2')
  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'close:2' })
  await tab($, 'item:3')
  await ui.press({ key: 'item:3' })
  await ui.press({ key: 'close:3' })
  expect(tried).toEqual(['answer:1.a', 'item:1', 'discuss:2', 'discuss:3'])

  // A request's drawer puts the ring on Start while there is one to press, and otherwise on Looks good.
  await tab($, 'item:4')
  await ui.press({ key: 'item:4' })
  await ui.press({ key: 'close:4' })
  await tab($, 'item:5')
  await ui.press({ key: 'item:5' })
  await ui.press({ key: 'close:5' })
  expect(tried.slice(4)).toEqual(['start:4', 'outcome:5.a'])

  // A pull request's drawer opens under its line, so closing it leaves the ring where it is.
  await tab($, 'pr:x/y#7')
  await ui.press({ key: 'pr:x/y#7' })
  await ui.press({ key: 'pr:x/y#7' })
  expect(tried.slice(6)).toEqual(['discuss:x/y#7'])
  await ui.unmount()
})

test('snooze asks how long on 1 to 4 in the options’ place, and only a length it offers snoozes the item', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [held(), notice()])
  const { tried, tab } = keyboardOf(on)
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  /** The open drawer's keyed lines under its own line, each by its key, its digit, and what it reads. */
  const lines = async (ref: string) =>
    (await ui.findAll({ type: 'Button' }))
      .filter(button => button.key?.endsWith(`:${ref}`) && button.key !== `close:${ref}`)
      .filter(button => !button.key?.startsWith('answer:') || button.key.startsWith(`answer:${ref}.`))
      .map(button => `${button.key ?? ''} ${String(button.props.hotkey ?? '')} ${button.text}`)
  const lengths = (ref: string) => [
    `snooze-15:${ref} 1 15 min`,
    `snooze-60:${ref} 2 1 hour`,
    `snooze-240:${ref} 3 4 hours`,
    `snooze-1440:${ref} 4 1 day`,
    `cancel:${ref} 9 Cancel`,
  ]
  const snoozes = () => session.project().filter(command => command.startsWith('inbox snooze'))

  // A question's options give way to the lengths, on 1 to 4, and its actions to cancel, on 9, so no digit is shared.
  await ui.press({ key: 'item:1' })
  await ui.press({ key: 'snooze:1' })
  expect(await optionsOf(ui)).toEqual([])
  expect(await lines('1')).toEqual(lengths('1'))
  expect(await digitsOf(ui)).toEqual([
    'close:1',
    'snooze-15:1',
    'snooze-60:1',
    'snooze-240:1',
    'snooze-1440:1',
    'cancel:1',
  ])
  expect(snoozes()).toEqual([])
  // 9 cancels: the options and actions come back.
  await ui.press({ key: 'cancel:1' })
  expect((await optionsOf(ui)).map(option => option.key)).toEqual(['answer:1.a', 'answer:1.b'])
  expect(await actionLinesOf(ui)).toEqual([
    "unclear:1 6 I don't understand",
    'discuss:1 7 Discuss',
    'dismiss:1 8 Dismiss',
    'snooze:1 9 Snooze',
  ])
  await ui.press({ key: 'close:1' })

  // A notice shows the same lines, and snoozes nothing yet.
  const actions = [
    "unclear:2 6 I don't understand",
    'discuss:2 7 Discuss',
    'dismiss:2 8 Dismiss',
    'snooze:2 9 Snooze',
  ]
  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'snooze:2' })
  expect(await lines('2')).toEqual(lengths('2'))
  expect(await ui.findAll({ type: 'Text', text: '|' })).toEqual([])
  expect(snoozes()).toEqual([])
  await ui.press({ key: 'cancel:2' })
  expect(await lines('2')).toEqual(actions)

  // Closing the drawer puts the actions back too, so it opens again on its actions.
  await ui.press({ key: 'snooze:2' })
  await ui.press({ key: 'close:2' })
  await ui.press({ key: 'item:2' })
  expect(await lines('2')).toEqual(actions)
  expect(snoozes()).toEqual([])

  // From the keyboard, snooze moves the ring onto the first length, and cancel moves it back onto snooze.
  await tab($, 'snooze:2')
  await ui.press({ key: 'snooze:2' })
  await tab($, 'cancel:2')
  await ui.press({ key: 'cancel:2' })
  expect(tried).toEqual(['snooze-15:2', 'snooze:2'])

  // Each length snoozes the item for its minutes.
  for (const minutes of [15, 60, 240, 1440]) {
    await ui.press({ key: 'snooze:2' })
    await ui.press({ key: `snooze-${minutes}:2` })
    await clock.settle()
    expect(session.store.store.get('2')?.snoozedUntil).toBe(clock.now() + minutes * 60_000)
    await ui.press({ key: 'item:2' })
    await ui.press({ key: 'unsnooze:2' })
    await clock.settle()
  }
  expect(snoozes()).toEqual([15, 60, 240, 1440].map(minutes => `inbox snooze 2 --for ${minutes} --session s1 --json`))
  await ui.unmount()
})

test('an item’s dismiss, restore, and unsnooze act at once, and a pull request’s dismiss asks to be sure', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const dismissed = { dismissed: true as const, answeredAt: NOW - 1_000 }
  const session = questionWorld(on, clock, [
    held(),
    notice(),
    held({ ref: '3', number: 3, subject: 'Rebase first?', answer: dismissed, deliveredAt: NOW - 1_000 }),
    notice({ ref: '4', number: 4, subject: 'Merged #6', snoozedAt: NOW - 1_000, snoozedUntil: NOW + HOUR }),
  ])
  const { tried, tab } = keyboardOf(on)
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  /** The open drawer's keyed lines under its options, each by its key, its digit, and what it reads. */
  const lines = async (id: string) =>
    (await ui.findAll({ type: 'Button' }))
      .filter(button => /^(discuss|dismiss|snooze|unsnooze|restore|confirm|keep):/.test(button.key ?? ''))
      .filter(button => button.key?.endsWith(`:${id}`))
      .map(button => `${button.key ?? ''} ${String(button.props.hotkey ?? '')} ${button.text}`)
  const ran = (command: string) => session.project().filter(line => line.startsWith(`inbox ${command}`))

  // No line of an open drawer takes a letter any more.
  await ui.press({ key: 'item:1' })
  const keys = (await ui.findAll({ type: 'Button' })).map(button => String(button.props.hotkey ?? ''))
  expect(keys.filter(key => key !== '' && !/^\d$/.test(key))).toEqual([])

  // 8 dismisses at once, and closes the drawer.
  expect(await lines('1')).toEqual([
    'discuss:1 7 Discuss',
    'dismiss:1 8 Dismiss',
    'snooze:1 9 Snooze',
  ])
  await ui.press({ key: 'dismiss:1' })
  await clock.settle()
  expect(ran('dismiss')).toEqual(['inbox dismiss 1 --session s1 --json'])
  expect(await ui.find({ key: 'detail:1' })).toBeUndefined()

  // A notice's dismiss acts at once too.
  await ui.press({ key: 'item:2' })
  await ui.press({ key: 'dismiss:2' })
  await clock.settle()
  expect(ran('dismiss')).toEqual(['inbox dismiss 1 --session s1 --json', 'inbox dismiss 2 --session s1 --json'])

  // Restore and unsnooze act at once.
  await ui.press({ key: 'item:3' })
  await ui.press({ key: 'restore:3' })
  await clock.settle()
  expect(ran('restore')).toEqual(['inbox restore 3 --session s1 --json'])
  await ui.press({ key: 'close:3' })
  await ui.press({ key: 'item:4' })
  await ui.press({ key: 'unsnooze:4' })
  await clock.settle()
  expect(ran('restore')).toEqual(['inbox restore 3 --session s1 --json', 'inbox restore 4 --session s1 --json'])
  await ui.press({ key: 'close:4' })

  // A pull request's dismiss asks to be sure, and 9 keeps the session subscribed to it.
  await ui.press({ key: 'pr:x/y#7' })
  expect(await lines('x/y#7')).toEqual(['discuss:x/y#7 7 Discuss', 'dismiss:x/y#7 8 Dismiss'])
  await ui.press({ key: 'dismiss:x/y#7' })
  expect(await lines('x/y#7')).toEqual(['confirm:x/y#7 8 Yes, dismiss it', 'keep:x/y#7 9 No, keep it'])
  await ui.press({ key: 'keep:x/y#7' })
  expect(await lines('x/y#7')).toEqual(['discuss:x/y#7 7 Discuss', 'dismiss:x/y#7 8 Dismiss'])
  expect(session.project().filter(line => line.startsWith('watch drop'))).toEqual([])

  // From the keyboard, the ring goes onto the confirmation, and from 9 back onto dismiss.
  await tab($, 'dismiss:x/y#7')
  await ui.press({ key: 'dismiss:x/y#7' })
  await tab($, 'keep:x/y#7')
  await ui.press({ key: 'keep:x/y#7' })
  expect(tried).toEqual(['confirm:x/y#7', 'dismiss:x/y#7'])
  await ui.unmount()
})

test('a question a drawer asked is forgotten once its item is resolved or snoozed, so a restored item opens on its actions', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [held()])
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  /** The open drawer's keyed lines under its options. */
  const lines = async () =>
    (await ui.findAll({ type: 'Button' }))
      .map(button => button.key ?? '')
      .filter(key => key.endsWith(':1') && !key.startsWith('close:') && !key.startsWith('answer:'))
  const actions = ['unclear:1', 'discuss:1', 'dismiss:1', 'snooze:1']

  // A terminal dismisses the question while its drawer asks how long to snooze; restoring it from a terminal opens
  // its drawer on its actions, not on the snooze it was asking about.
  await ui.press({ key: 'item:1' })
  await ui.press({ key: 'snooze:1' })
  session.store.run(['project', 'inbox', 'dismiss', '1', '--session', SESSION])
  await clock.advance(TICK)
  await clock.settle()
  expect(await lines()).toEqual(['discuss:1', 'restore:1'])
  session.store.run(['project', 'inbox', 'restore', '1', '--session', SESSION])
  await clock.advance(TICK)
  await clock.settle()
  expect(await lines()).toEqual(actions)
  expect(session.project().filter(command => command.startsWith('inbox dismiss'))).toEqual([])

  // Snooze asks how long, and a terminal snoozes it meanwhile; unsnoozing it brings back its options and actions.
  await ui.press({ key: 'snooze:1' })
  session.store.run(['project', 'inbox', 'snooze', '1', '--session', SESSION])
  await clock.advance(TICK)
  await clock.settle()
  expect(await lines()).toEqual(['unclear:1', 'discuss:1', 'dismiss:1', 'unsnooze:1'])
  await ui.press({ key: 'unsnooze:1' })
  await clock.settle()
  expect(await lines()).toEqual(actions)
  expect((await optionsOf(ui)).map(option => option.key)).toEqual(['answer:1.a', 'answer:1.b'])
  await ui.unmount()
})

test('an open item’s line draws its title with no rule after it', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const long = 'Should the panel '.padEnd(112, 'x')
  questionWorld(on, clock, [held(), held({ ref: '2', number: 2, pr: null, subject: long })])
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  const texts = async () => (await ui.findAll({ type: 'Text' })).map(found => found.text)

  // The open line is the title in its Button, then its pull request and its age; the panel's background, not a rule,
  // sets the drawer apart. The title keeps `permission`.
  await ui.press({ key: 'item:1' })
  expect((await ui.find({ type: 'Button', key: 'close:1' }))?.text).toBe('Decline the finding?')
  expect((await ui.find({ type: 'Text', text: 'Decline the finding?' }))?.props.color).toBe('permission')
  expect((await texts()).slice(0, 3)).toEqual(['Decline the finding?', '#7', '2m'])
  expect((await texts()).filter(text => text.includes('─'))).toEqual([])

  // Nor does a title too long for the line, or any surface.
  await ui.press({ key: 'close:1' })
  await ui.press({ key: 'item:2' })
  expect((await texts()).filter(text => text.includes('─'))).toEqual([])
  await ui.unmount()
  const desktop = await $.ui.mount({ ...PANEL, surface: 'desktop' })
  await desktop.press({ key: 'close:2' })
  await desktop.press({ key: 'item:1' })
  expect(await desktop.find({ type: 'Text', text: /─/ })).toBeUndefined()
  await desktop.unmount()
})

/** The messages you sent that an open drawer shows, in order. */
async function messagesOf(ui: Pick<Mounted, 'findAll'>): Promise<string[]> {
  return (await ui.findAll({ type: 'Text' })).map(one => one.text).filter(text => /^(you|agent): \S/.test(text))
}

test('messages discussed from a terminal reach the agent as DISCUSS, each once and in order, and the item stays open', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const messages = [yours('Why decline?', NOW - 2_000), yours('What does the budget cost?')]
  const session = questionWorld(on, clock, [held({ messages })], { subscriptions: {} })
  await startSession($, clock)
  for (let tick = 0; tick < 3; tick += 1) {
    await clock.advance(TICK)
    await clock.settle()
  }

  expect(session.submitted.map(one => one.text)).toEqual([
    'DISCUSS 1 Decline the finding? → Why decline?',
    'DISCUSS 1 Decline the finding? → What does the budget cost?',
  ])
  const item = session.store.store.get('1')
  expect([item?.answer, item?.messages?.map(said => said.deliveredAt !== undefined)]).toEqual([undefined, [true, true]])
})

test('a message that cannot be delivered is taken back, and the panel says to send it again', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [held({ messages: [yours('Why decline?')] })], { drop: 'a hook refused it' })
  await startSession($, clock)
  await clock.advance(TICK)
  await clock.settle()

  expect(session.toasts).toEqual([
    'projector: your message about "Decline the finding?" did not reach its agent (a hook refused it); send it again',
  ])
  expect(session.store.store.get('1')?.messages).toBeUndefined()
})

/** A claim another deliverer holds on an item's `DISCUSS` line, which lapses a minute after `NOW`. */
const elsewhere = (entry: number) => ({ token: 'elsewhere', renewedAt: NOW, line: 'discuss' as const, entry })

/** Moves the clock past the claim `elsewhere` holds, and through the tick that claims the line itself. */
async function outlast(clock: Clock): Promise<void> {
  await clock.advance(60_000 + TICK)
  await clock.settle()
}

test('an item’s line reads `sending` until your message is delivered, and its drawer shows what you sent', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const messages = [{ ...yours('Why decline?', NOW - 3_000), deliveredAt: NOW - 2_000 }, yours('Which hosts?')]
  const session = questionWorld(on, clock, [held({ messages, claim: elsewhere(1) })])
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  expect(await ui.find({ type: 'Text', text: 'sending' })).toBeDefined()
  expect(await messagesOf(ui)).toEqual([])

  await ui.press({ key: 'item:1' })
  expect(await messagesOf(ui)).toEqual(['you: Why decline?', 'you: Which hosts?'])
  await outlast(clock)
  expect(session.submitted.map(one => one.text)).toEqual(['DISCUSS 1 Decline the finding? → Which hosts?'])
  expect(await ui.find({ type: 'Text', text: 'sending' })).toBeUndefined()
  expect(await messagesOf(ui)).toEqual(['you: Why decline?', 'you: Which hosts?'])
  // Nothing comes back to the item: the agent answers in its conversation.
  expect(session.project().filter(command => /^inbox (read|reply)/.test(command))).toEqual([])
  await ui.unmount()
})

test('a message about the session is counted and drawn like a notice, takes no I don’t understand, and leaves once delivered', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [held(), messageItem({ claim: elsewhere(0) })])
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  expect(await headerOf(ui)).toMatch(/^\/projector +1 pull request · 1 question · 1 message  \d+s$/)
  expect((await ui.find({ type: 'Text', text: 'About this session' }))?.props.color).toBe('inactive')

  await ui.press({ key: 'item:4' })
  expect(await messagesOf(ui)).toEqual(['you: Why the retry?'])
  expect((await ui.findAll({ type: 'Button' })).filter(button => /^(answer|outcome|start):4/.test(button.key ?? ''))).toEqual([])
  expect(await actionLinesOf(ui)).toEqual(['discuss:4 7 Discuss', 'dismiss:4 8 Dismiss', 'snooze:4 9 Snooze'])
  await outlast(clock)
  expect(session.submitted.map(one => one.text)).toEqual(['DISCUSS 4 About this session → Why the retry?'])
  expect(session.store.store.get('4')?.answer).toEqual({ delivered: true, answeredAt: expect.any(Number) })

  await clock.advance(30_000 + TICK)
  await clock.settle()
  expect(await ui.find({ type: 'Text', text: 'About this session' })).toBeUndefined()
  await ui.unmount()
})

test('dismissing a message about the session sends the agent nothing but the message itself', async ($, on) => {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME })
  const session = questionWorld(on, clock, [messageItem({ claim: elsewhere(0) })])
  await startSession($, clock)
  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'item:4' })
  await ui.press({ key: 'dismiss:4' })
  await outlast(clock)
  await outlast(clock)
  expect(session.project().filter(command => /^inbox dismiss/.test(command))).toEqual(['inbox dismiss 4 --session s1 --json'])
  expect(session.submitted.map(one => one.text)).toEqual(['DISCUSS 4 About this session → Why the retry?'])
  expect(session.store.store.get('4')?.answer).toEqual({ dismissed: true, answeredAt: expect.any(Number) })
  await ui.unmount()
})

// The daemon's events, which the mod delivers, and the subscriptions a push or a dismiss changes.

/** What the panel delivers when the daemon reports a finding and a conflict. */
const EVENT_LINES = [
  'FINDING x/y#7 src/fetch.ts:40 by grace — run fix-pr on x/y#7 in subagent fix-7',
  'CONFLICT x/y#7 conflicts with main — run fix-pr on x/y#7 in subagent fix-7',
]

type WatchOptions = {
  files?: Record<string, string>
  env?: Record<string, string>
  bash?: Beneath['bash']
  /** Why `project watch drop` refuses, exiting 75, when it does. */
  refusal?: string
  /** The session's id each time the mod asks for it, `SESSION` unless a test moves the session. */
  sessionId?: () => string
}

/**
 * A session of ada's, whose daemon runs, with the `project watch` commands
 * the panel runs answered as the CLI answers them: `take` prints and empties
 * the events, `add --from-output` subscribes to fix the pull request each URL
 * on standard input names, and `drop` writes its exclusion. A prompt the
 * panel submits waits while `hold` holds it, until `release`.
 */
function watchWorld(on: On, { files = {}, env = {}, bash, refusal, sessionId = () => SESSION }: WatchOptions = {}) {
  const clock = mock.clock(on, { now: NOW })
  mock.env(on, { HOME, ...env })
  const root = env.XDG_STATE_HOME === undefined ? WATCH_ROOT : `${env.XDG_STATE_HOME}/projector/watch`
  const own = sessionFiles(root)
  const all: Record<string, string> = {
    [`${root}/daemon.json`]: JSON.stringify({ pid: 41, version: '0.9.0', started_at: '2026-10-12T11:00:00Z', operator: VIEWER }),
    ...files,
  }
  const piped: { argv: string[]; stdin: string }[] = []
  const append = (path: string, line: string) => {
    all[path] = `${all[path] ?? ''}${line}\n`
  }
  const cli = (argv: string[], stdin?: string): Outcome => {
    const [, group, verb, target = '', , value = ''] = argv
    if (group !== 'watch') return { ...ran(''), exitCode: 2, stderr: `project: invalid choice: '${group ?? ''}'\n` }
    if (verb === 'take') {
      const events = (all[own.events] ?? '').split('\n').filter(line => line !== '')
      all[own.events] = ''
      return ran(JSON.stringify({ session: SESSION, events }))
    }
    if (verb === 'add') {
      piped.push({ argv, stdin: stdin ?? '' })
      for (const [, repo, number] of (stdin ?? '').matchAll(/https:\/\/github\.com\/([\w.-]+\/[\w.-]+)\/pull\/(\d+)/g)) {
        append(own.subscriptions, `${repo ?? ''}#${number ?? ''} fix auto`)
      }
      return ran('events: mod\n')
    }
    if (verb === 'drop') {
      if (refusal !== undefined) return { ...ran(''), exitCode: 75, stderr: `project: ${refusal}\n` }
      append(own.subscriptions, value === 'review' ? `!${target} review ${MODEL} ${VIEWER}` : `!${target} ${value}`)
      return ran('')
    }
    return ran('')
  }
  const { commands } = world(on, all, cli, { bash, sessionId })
  const toasts = toastsOf(on)
  const submitted: string[] = []
  let isHeld = false
  let release = () => undefined as void
  on('prompt.submit', async ($, e) => {
    submitted.push(e.text)
    if (isHeld) await new Promise<void>(resolve => (release = resolve))
    return { text: e.text }
  })
  return {
    clock,
    files: all,
    piped,
    submitted,
    toasts,
    hold: () => {
      isHeld = true
    },
    release: () => {
      isHeld = false
      release()
    },
    /** The `project` commands the panel ran, less `project`. */
    project: () => commands.filter(argv => argv[0] === 'project').map(argv => argv.slice(1).join(' ')),
    /** The `gh` commands the panel ran, each one line. */
    gh: () => commands.filter(argv => argv[0] === 'gh').map(argv => argv.join(' ')),
  }
}

/** The pull requests the panel lists, by their lines' Buttons, in its order. */
async function rowsOf(ui: Pick<Mounted, 'findAll'>) {
  return (await ui.findAll({ type: 'Button' })).map(button => button.key ?? '').filter(key => key.startsWith('pr:'))
}

test('lists the session’s subscriptions from the daemon’s cache, with their roles, and asks GitHub nothing', async ($, on) => {
  const session = watchWorld(on, {
    files: {
      [SUBSCRIPTIONS]: [
        'x/y#7 fix',
        `x/y#7 review ${MODEL} ${VIEWER}`,
        `O/R#4 review ${MODEL} ${VIEWER}`,
        'o/r#13 fix auto',
        'o/r#5 fix',
        '!o/r#5 fix',
        '',
      ].join('\n'),
      ...cached('x/y', given('x/y', 7)),
      ...cached('o/r', given('o/r', 4)),
      ...cached('o/r', given('o/r', 5)),
    },
  })
  await startSession($, session.clock)

  // The session's new subscriptions showed the panel. The operator daemon.json names is ada, so her pull request
  // and the one still loading, whose author nobody knows yet, so it counts as hers, come first, by repository; then
  // grace's review request, whose cache file the panel finds under the repository's name in lowercase. The `!` line
  // keeps #5 out.
  const ui = await $.ui.mount(PANEL)
  expect(await rowsOf(ui)).toEqual(['pr:o/r#13', 'pr:x/y#7', 'pr:o/r#4'])
  expect(await headerOf(ui)).toMatch(/^\/projector +2 pull requests · 1 review request  \d+s$/)
  expect(await ui.find({ type: 'Text', text: 'Conflicting change' })).toBeDefined()
  expect(await ui.find({ key: 'author:x/y#7' })).toBeUndefined()
  expect((await ui.find({ key: 'author:o/r#4' }))?.text).toBe('grace')
  expect(await ui.find({ type: 'Text', text: 'Change by bob' })).toBeUndefined()
  // A pull request the daemon has no result for yet says so in its title's place, with no state, author, or age.
  expect((await ui.find({ type: 'Text', text: 'loading…' }))?.props.color).toBe('subtle')
  // Its number is muted as its collapsed number is, while a loaded row's keeps the default color.
  expect((await ui.find({ type: 'Text', text: 'r#13' }))?.props.color).toBe('subtle')
  expect((await ui.find({ type: 'Text', text: 'y#7' }))?.props.color).toBeUndefined()
  expect(await ui.find({ key: 'author:o/r#13' })).toBeUndefined()
  expect((await ui.find({ key: 'age:o/r#13' }))?.text).toBe('')
  expect((await ui.find({ key: 'age:x/y#7' }))?.text).toBe('5m')
  expect(session.gh()).toEqual([])

  // A drawer names each role the session holds, the fixer in blue and the reviewer in orange, with the pull request's
  // changed lines from the cache. The open drawer still asks GitHub for its threads, and nothing else does.
  await ui.press({ key: 'pr:x/y#7' })
  await session.clock.settle()
  expect(await rolesOf(ui, 'x/y#7')).toEqual([['fixer', 'ansi256(4)'], ' and ', ['reviewer', 'claude']])
  expect(
    await ui.find({ type: 'Text', text: /^fixer and reviewer · fix-branch · \+12 −3 in 2 files · checks passing$/ }),
  ).toBeDefined()
  expect(session.gh()).toHaveLength(1)
  expect(session.gh()[0]).toContain('r0: repository(owner: "x", name: "y") { p7: pullRequest(number: 7) { reviewThreads')
  await ui.press({ key: 'pr:o/r#4' })
  expect(await rolesOf(ui, 'o/r#4')).toEqual([['reviewer', 'claude']])
  // A loading pull request's drawer names its role and nothing the daemon has yet to say.
  await ui.press({ key: 'pr:o/r#13' })
  expect(await ui.find({ type: 'Text', text: /^fixer$/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /in 0 files/ })).toBeUndefined()
  expect(session.gh()).toHaveLength(1)
  await ui.unmount()
})

test('lists the pull requests the daemon adopted for a repository the session reviews', async ($, on) => {
  const session = watchWorld(on, {
    files: {
      [SUBSCRIPTIONS]: `o/r review ${MODEL} ${VIEWER}\n`,
      [STATE]: JSON.stringify({ adopted: { 'o/r': [1, 11] }, heads: { 'o/r#1': 'a'.repeat(40) } }),
      ...cached('o/r', given('o/r', 1)),
      ...cached('o/r', given('o/r', 11)),
    },
  })
  await startSession($, session.clock)

  const ui = await $.ui.mount(PANEL)
  expect(await rowsOf(ui)).toEqual(['pr:o/r#11', 'pr:o/r#1'])
  expect(session.gh()).toEqual([])
  await ui.press({ key: 'pr:o/r#11' })
  expect(await rolesOf(ui, 'o/r#11')).toEqual([['reviewer', 'claude']])
  await ui.unmount()
})

test('reads its rows from the cache on each tick, and asks GitHub nothing for them, at a poll too', async ($, on) => {
  const daemonSaw = (title: string) => cached('o/r', { ...given('o/r', 1), title })
  const session = watchWorld(on, {
    files: { [SUBSCRIPTIONS]: `o/r#1 review ${MODEL} ${VIEWER}\n`, ...daemonSaw('Signed off, as the daemon saw it') },
  })
  await startSession($, session.clock)

  const ui = await $.ui.mount(PANEL)
  expect(await ui.find({ type: 'Text', text: 'Signed off, as the daemon saw it' })).toBeDefined()

  // The daemon's next result shows within a tick, with no query of the panel's own.
  Object.assign(session.files, daemonSaw('Signed off, after the next pass'))
  await session.clock.advance(TICK)
  await session.clock.settle()
  expect(await ui.find({ type: 'Text', text: 'Signed off, after the next pass' })).toBeDefined()
  await session.clock.advance(30_000)
  await session.clock.settle()
  expect(session.gh()).toEqual([])
  await ui.unmount()
})

test('reads the open drawer’s threads again as soon as the daemon’s events arrive, rather than at the next poll', async ($, on) => {
  const label = 'LABEL x/y#7 +clean head=9f3c2a1b: labeled clean, so a review signed off its head — tell the user it is clean'
  const session = watchWorld(on, { files: { [SUBSCRIPTIONS]: 'x/y#7 fix\n', ...cached('x/y', given('x/y', 7)) } })
  const threads = () => session.gh().filter(query => query.includes('p7: pullRequest(number: 7) { reviewThreads'))
  await startSession($, session.clock)
  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'pr:x/y#7' })
  await session.clock.settle()
  expect(threads()).toHaveLength(1)

  // A tick between polls reads the daemon's cache and asks GitHub nothing.
  await session.clock.advance(TICK)
  await session.clock.settle()
  expect(threads()).toHaveLength(1)

  // The daemon writes its cache before its events, so the drawer reads its threads with them.
  Object.assign(session.files, cached('x/y', { ...given('x/y', 7), labels: { nodes: [{ name: 'clean' }] } }))
  session.files[EVENTS] = `${label}\n`
  await session.clock.advance(TICK)
  await session.clock.settle()
  expect(session.submitted).toEqual([label])
  expect(threads()).toHaveLength(2)
  await ui.unmount()
})

test('renews the session at its start, which starts the daemon, and once a minute while no event comes', async ($, on) => {
  const session = watchWorld(on)
  const watched = () => session.project().filter(command => command.startsWith('watch'))
  await startSession($, session.clock)
  expect(watched()).toEqual(['watch renew --deliverer mod --session s1'])

  await session.clock.advance(55_000)
  await session.clock.settle()
  expect(watched()).toHaveLength(1)
  await session.clock.advance(10_000)
  await session.clock.settle()
  expect(watched()).toEqual(['watch renew --deliverer mod --session s1', 'watch renew --deliverer mod --session s1'])
  // A session with no events takes none, and its idle panel stays hidden.
  const ui = await $.ui.mount(PANEL)
  expect(await ui.find({ type: 'Text', text: ENGINE_SITE })).toBeDefined()
  await ui.unmount()
})

test('renews a new session id at the next tick, as after /clear, rather than a minute after the old id', async ($, on) => {
  let id = 's1'
  const session = watchWorld(on, { sessionId: () => id })
  const watched = () => session.project().filter(command => command.startsWith('watch'))
  await startSession($, session.clock)
  expect(watched()).toEqual(['watch renew --deliverer mod --session s1'])

  await session.clock.advance(20_000)
  await session.clock.settle()
  id = 's2'
  await session.clock.advance(TICK)
  await session.clock.settle()
  expect(watched()).toEqual(['watch renew --deliverer mod --session s1', 'watch renew --deliverer mod --session s2'])
  // The new id then renews once a minute, like any other.
  await session.clock.advance(30_000)
  await session.clock.settle()
  expect(watched()).toHaveLength(2)
})

test('submits the daemon’s events as one prompt and empties the file, which renews the session', async ($, on) => {
  const session = watchWorld(on, { files: { [EVENTS]: EVENT_LINES.map(line => `${line}\n`).join('') } })
  const watched = () => session.project().filter(command => command.startsWith('watch'))
  await startSession($, session.clock)

  expect(session.submitted).toEqual([EVENT_LINES.join('\n')])
  expect(session.files[EVENTS]).toBe('')
  expect(watched()).toEqual(['watch take --json --session s1'])
  // The take renewed the session, so the next renewal comes a minute after it.
  await session.clock.advance(55_000)
  await session.clock.settle()
  expect(watched()).toEqual(['watch take --json --session s1'])
  await session.clock.advance(10_000)
  await session.clock.settle()
  expect(watched()).toEqual(['watch take --json --session s1', 'watch renew --deliverer mod --session s1'])
  expect(session.submitted).toHaveLength(1)
})

test('finds the session’s events under XDG_STATE_HOME when it is set', async ($, on) => {
  const { events } = sessionFiles('/state/projector/watch')
  const session = watchWorld(on, {
    env: { XDG_STATE_HOME: '/state' },
    files: { [events]: 'MERGED x/y#7 merged — finish subagent fix-7\n', [EVENTS]: `${EVENT_LINES[0] ?? ''}\n` },
  })
  await startSession($, session.clock)
  expect(session.submitted).toEqual(['MERGED x/y#7 merged — finish subagent fix-7'])
})

test('holds the events that arrive while a batch waits for the session, and sends them as one prompt after it', async ($, on) => {
  const first = 'NEW HEAD o/r#4 9f3c2a1 — run review-pr on o/r#4 in subagent review-4 with --loop s1'
  const session = watchWorld(on, { files: { [EVENTS]: `${first}\n` } })
  const takes = () => session.project().filter(command => command.startsWith('watch take')).length
  session.hold()
  await startSession($, session.clock)
  expect(session.submitted).toEqual([first])

  // The session is busy, so the daemon's next events stay in the file.
  session.files[EVENTS] = EVENT_LINES.map(line => `${line}\n`).join('')
  await session.clock.advance(2 * TICK)
  await session.clock.settle()
  expect(takes()).toBe(1)
  expect(session.submitted).toHaveLength(1)

  session.release()
  await session.clock.settle()
  await session.clock.advance(TICK)
  await session.clock.settle()
  expect(takes()).toBe(2)
  expect(session.submitted).toEqual([first, EVENT_LINES.join('\n')])
  expect(session.files[EVENTS]).toBe('')
})

test('passes the output of a push, a new pull request, or a stack command to project watch add --from-output, even an empty one', async ($, on) => {
  const pushed = { stdout: '', stderr: 'To github.com:x/y.git\n   1111111..2222222  fix-branch -> fix-branch\n' }
  const opened = { stdout: 'https://github.com/x/y/pull/7\n', stderr: 'Creating pull request for fix-branch into main in x/y\n' }
  const session = watchWorld(on, {
    files: cached('x/y', given('x/y', 7)),
    bash: command =>
      command.startsWith('gh pr create')
        ? opened
        : command.includes(' -q ')
          ? { stdout: '', stderr: '' }
          : command.includes('push')
            ? pushed
            : { stdout: 'push\n', stderr: '' },
  })
  await startSession($, session.clock)
  const ui = await $.ui.mount(PANEL)
  expect(await ui.find({ type: 'Text', text: ENGINE_SITE })).toBeDefined()

  const commands = [
    'git status',
    'echo git push',
    'gh stack checkout --help',
    'cd /w && git push -u origin fix-branch',
    'gh pr create --fill',
    'gh stack push',
    // A quiet push piped through `tail` prints nothing, and the CLI looks the checkout's branch up instead.
    'git push -q origin fix-branch 2>&1 | tail -2',
  ]
  for (const command of commands) {
    await $.tool.call({ tool: 'Bash', command })
  }
  await session.clock.settle()
  const add = ['project', 'watch', 'add', '--from-output', '-', '--session', SESSION]
  expect(session.piped).toEqual([
    { argv: add, stdin: `\n${pushed.stderr}` },
    { argv: add, stdin: `${opened.stdout}\n${opened.stderr}` },
    { argv: add, stdin: `\n${pushed.stderr}` },
    { argv: add, stdin: '\n' },
  ])

  // The new pull request's subscription shows the panel, which names the session its fixer.
  for (let step = 0; step < 2; step += 1) {
    await session.clock.advance(1)
    await session.clock.settle()
  }
  expect(await rowsOf(ui)).toEqual(['pr:x/y#7'])
  await ui.press({ key: 'pr:x/y#7' })
  expect(await rolesOf(ui, 'x/y#7')).toEqual([['fixer', 'ansi256(4)']])
  await ui.unmount()
})

test('refuses EnterWorktree on a path that holds no checkout, and leaves every other entry to the engine', async ($, on) => {
  const CHECKOUT = '/w/.claude/worktrees/made'
  on('fs.exists', ($, e) => ({ value: e.path === `${CHECKOUT}/.git` }))
  on('tool.check', { tool: 'EnterWorktree' }, () => ({ decision: 'allow' as const }))
  const check = (input: Record<string, string>) => $.tool.check({ tool: 'EnterWorktree', input })

  // Claude Code asks a person about a path that does not exist yet, as when the `git worktree add` sent beside
  // the call was refused, and nobody may be there to answer.
  const missing = await check({ path: '/w/.claude/worktrees/unmade' })
  expect(missing.decision).toBe('deny')
  expect(missing.reason).toContain('/w/.claude/worktrees/unmade holds no checkout yet')
  expect(missing.reason).toContain('EnterWorktree `name`')

  expect((await check({ path: CHECKOUT })).decision).toBe('allow')
  expect((await check({ name: 'fresh' })).decision).toBe('allow')
})

test('a new subscription shows a panel you hid, and one the panel knew keeps it hidden', async ($, on) => {
  const session = watchWorld(on, {
    files: {
      [SUBSCRIPTIONS]: 'x/y#7 fix\n',
      ...cached('x/y', given('x/y', 7)),
      ...cached('o/r', given('o/r', 4)),
    },
  })
  await startSession($, session.clock)
  const ui = await $.ui.mount(PANEL)
  expect(await rowsOf(ui)).toEqual(['pr:x/y#7'])

  await $.command.run(COMMAND)
  await session.clock.advance(2 * TICK)
  await session.clock.settle()
  expect(await ui.find({ type: 'Text', text: ENGINE_SITE })).toBeDefined()

  session.files[SUBSCRIPTIONS] = `x/y#7 fix\no/r#4 review ${MODEL} ${VIEWER}\n`
  await session.clock.advance(TICK)
  await session.clock.settle()
  await session.clock.advance(1)
  await session.clock.settle()
  expect(await rowsOf(ui)).toEqual(['pr:x/y#7', 'pr:o/r#4'])
  await ui.unmount()
})

test('dismiss drops a pull request from each role the session holds, and its line goes', async ($, on) => {
  const session = watchWorld(on, {
    files: {
      [SUBSCRIPTIONS]: `x/y#7 fix auto\nx/y#7 review ${MODEL} ${VIEWER}\no/r#4 fix\n`,
      ...cached('x/y', given('x/y', 7)),
      ...cached('o/r', given('o/r', 4)),
    },
  })
  await startSession($, session.clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'pr:x/y#7' })
  // The drawer's actions are lines of their own, as an item's are.
  expect(await ui.findAll({ type: 'Text', text: '|' })).toEqual([])
  expect((await ui.find({ type: 'Button', key: 'dismiss:x/y#7' }))?.props.plain).toBe(true)
  await ui.press({ key: 'dismiss:x/y#7' })
  await ui.press({ key: 'confirm:x/y#7' })
  await session.clock.settle()

  expect(session.project().filter(command => command.startsWith('watch drop'))).toEqual([
    'watch drop x/y#7 --role fix --session s1',
    'watch drop x/y#7 --role review --session s1',
  ])
  expect(session.toasts).toEqual(['projector: stopped fixing and reviewing x/y#7'])
  expect(await rowsOf(ui)).toEqual(['pr:o/r#4'])
  expect(await ui.find({ key: 'github:x/y#7' })).toBeUndefined()
  expect(await headerOf(ui)).toMatch(/^\/projector +1 review request  \d+s$/)
  // With none of your own pull requests left, no blank line opens the list.
  expect((await ui.findAll({ type: 'Text' })).filter(found => found.text === ' ')).toEqual([])
  await ui.unmount()
})

test('dismissing a pull request the daemon adopted takes its line away at once, before the daemon’s next pass', async ($, on) => {
  // The repository line names the model with a context-window variant, and the drop names it without one: the
  // daemon takes both for one reviewer, and so does the panel.
  const session = watchWorld(on, {
    files: {
      [SUBSCRIPTIONS]: `o/r review ${MODEL}[1m] ${VIEWER}\n`,
      [STATE]: JSON.stringify({ adopted: { 'o/r': [1, 11] } }),
      ...cached('o/r', given('o/r', 1)),
      ...cached('o/r', given('o/r', 11)),
    },
  })
  await startSession($, session.clock)

  const ui = await $.ui.mount(PANEL)
  expect(await rowsOf(ui)).toEqual(['pr:o/r#11', 'pr:o/r#1'])
  await ui.press({ key: 'pr:o/r#11' })
  await ui.press({ key: 'dismiss:o/r#11' })
  await ui.press({ key: 'confirm:o/r#11' })
  await session.clock.settle()

  // The daemon's state still lists #11 as adopted, as it does until its next pass.
  expect(session.project().filter(command => command.startsWith('watch drop'))).toEqual([
    'watch drop o/r#11 --role review --session s1',
  ])
  expect(session.files[STATE]).toContain('11')
  expect(session.toasts).toEqual(['projector: stopped reviewing o/r#11'])
  expect(await rowsOf(ui)).toEqual(['pr:o/r#1'])
  await ui.unmount()
})

test('a drop the CLI refuses says why and keeps the line', async ($, on) => {
  const busy = `another command holds ${SUBSCRIPTIONS}.lock; try again once it finishes`
  const session = watchWorld(on, {
    refusal: busy,
    files: { [SUBSCRIPTIONS]: 'x/y#7 fix\n', ...cached('x/y', given('x/y', 7)) },
  })
  await startSession($, session.clock)

  const ui = await $.ui.mount(PANEL)
  await ui.press({ key: 'pr:x/y#7' })
  await ui.press({ key: 'dismiss:x/y#7' })
  await ui.press({ key: 'confirm:x/y#7' })
  await session.clock.settle()

  expect(session.toasts).toEqual([`projector: ${busy}`])
  expect(await rowsOf(ui)).toEqual(['pr:x/y#7'])
  expect(await ui.find({ key: 'github:x/y#7' })).toBeDefined()
  await ui.unmount()
})
