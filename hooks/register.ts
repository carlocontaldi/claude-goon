import type { EngineInterface, Register, Timer } from 'claude-code'

const STALE_MS = 86_400_000
const TYPING_RECHECK_MS = 30_000
const DRAFT_IDLE_MS = 60_000 // a draft left untouched this long is not being written: it no longer holds the resume
const KEY_PREFIX = 'armed:'
const OFF_EXIT = 3 // goon.py's exit code for "switched off"; any other failure is a crash
const RETRY_MS = 60_000
const PAGE = 4 // the dialog shows 2 to 4 options and takes anything typed under its Other
const MORE = 'More presets…'
const HOOK_TIMEOUT_MS = 20_000
const DOG = '🐕‍🦺' // Goon's mark, in front of what it shows the person
const LAST_CALL_POLL_MS = 5_000
const LAST_CALL_SLOW_POLL_MS = 30_000 // once an answer is in, only a cancel or a new answer is waited for, possibly for hours
// Prompts no one typed: a finished background task or subagent reporting back is not the person going on.
const AUTOMATED_ORIGINS = ['task-notification', 'scheduled-trigger', 'peer']

let quietHours = ''
let optionEnv: Record<string, string> = {}
let skipWhileTyping = true
let timer: Timer | undefined
let peekTimer: Timer | undefined
let isWaitingForTyping = false
let seenDraft = ''
let draftChangedAtMs = 0
let turns = 0
let turnStartedAt = 0
let isNextTurnAutomated = false
let watchedTurn = -1 // the turn whose end started the Last call watch still running

const toast = ($: EngineInterface, text: string) => $.ui.toast(`${DOG} ${text}`)

const disarm = async ($: EngineInterface, sessionId: string) => {
  timer?.cancel()
  timer = undefined
  peekTimer?.cancel()
  peekTimer = undefined
  isWaitingForTyping = false
  await $.store.delete(KEY_PREFIX + sessionId)
}

// The first that runs: Linux often has only `python3`, Windows `python`, and a default python.org install only `py`.
const PYTHONS: readonly (readonly string[])[] = [['python3'], ['python'], ['py', '-3']]
let python: Promise<readonly string[]> | undefined

const runs = async ($: EngineInterface, command: readonly string[]) => {
  try {
    return (await $.process.run([...command, '-c', ''])).exitCode === 0
  } catch {
    return false
  }
}

const pickPython = async ($: EngineInterface) => {
  for (const command of PYTHONS) if (await runs($, command)) return command
  return PYTHONS[0]!
}

const interpreter = ($: EngineInterface) => (python ??= pickPython($))

// The script reads the options from its environment, as it does when Claude Code runs it as a hook.
const goonWith = async ($: EngineInterface, args: string[], stdin?: string) =>
  $.process.run([...(await interpreter($)), `${$.plugin.root}/hooks/goon.py`, ...args], {
    env: optionEnv,
    ...(stdin === undefined ? {} : { stdin, timeoutMs: HOOK_TIMEOUT_MS }),
  })

const goon = ($: EngineInterface, ...args: string[]) => goonWith($, args)

// goon.py reads the transcript's limit error and the quiet hours: one parser for both halves.
const resumeAt = async ($: EngineInterface, sessionId: string) => {
  const { exitCode, stdout } = await goon($, 'reset', '--session', sessionId, '--quiet', quietHours)
  if (exitCode !== 0 || !stdout.trim()) return undefined
  const parsed = JSON.parse(stdout).resumeAt
  return typeof parsed === 'number' ? parsed * 1000 : undefined
}

type Plan = { message: string; presets: string[] }

const readPlan = (stdout: string): Plan | undefined => {
  try {
    const { message, presets } = JSON.parse(stdout)
    if (typeof message !== 'string' || message === '' || !Array.isArray(presets)) return undefined
    return { message, presets: presets.filter(preset => typeof preset === 'string') }
  } catch {
    return undefined
  }
}

const planFor = async ($: EngineInterface, sessionId: string) => {
  const { exitCode, stdout } = await goon($, 'plan', '--session', sessionId)
  return { exitCode, plan: exitCode === 0 ? readPlan(stdout) : undefined }
}

const later = ($: EngineInterface, sessionId: string, delay: number) => {
  timer = $.clock.after(delay, () => void fire($, sessionId).catch(error => $.ui.log(`goon: ${error}`, { to: 'debug' })))
}

// When the draft last changed, as far as the samples show: each check, and one a minute before the resume.
const sampleDraft = async ($: EngineInterface) => {
  const text = (await $.prompt.read()).text
  const nowMs = await $.clock.now()
  if (text !== seenDraft) {
    seenDraft = text
    draftChangedAtMs = nowMs
  }
  return { text, idleMs: nowMs - draftChangedAtMs }
}

// The message and the switches are read from goon.py each time, so a change made while waiting counts.
const fire = async ($: EngineInterface, sessionId: string) => {
  const { exitCode, plan } = await planFor($, sessionId)
  if (exitCode === OFF_EXIT) {
    await disarm($, sessionId)
    toast($, 'Goon is off: this session was not continued')
    return
  }
  if (plan === undefined) {
    $.ui.log(`goon: could not read the plan (exit ${exitCode})`, { to: 'debug' })
    later($, sessionId, RETRY_MS)
    return
  }
  const draft = skipWhileTyping ? await sampleDraft($) : undefined
  if (draft && draft.text.trim() !== '' && draft.idleMs < DRAFT_IDLE_MS) {
    if (!isWaitingForTyping) toast($, 'Goon: waiting for you to finish typing')
    isWaitingForTyping = true
    later($, sessionId, Math.min(TYPING_RECHECK_MS, DRAFT_IDLE_MS - draft.idleMs))
    return
  }
  await disarm($, sessionId)
  toast($, 'Goon: the limit has reset, continuing')
  await $.prompt.submit({ text: plan.message })
  await goon($, 'command', 'session', sessionId, 'reset') // the choices were for this interruption only
}

const arm = async ($: EngineInterface, sessionId: string, at: number) => {
  const delay = Math.max(0, at - (await $.clock.now()))
  timer?.cancel() // after the await, so two overlapping calls cannot both slip past it
  later($, sessionId, delay)
  peekTimer?.cancel()
  if (skipWhileTyping) {
    peekTimer = $.clock.after(Math.max(0, delay - DRAFT_IDLE_MS), () =>
      void sampleDraft($).catch(error => $.ui.log(`goon: ${error}`, { to: 'debug' })),
    )
  }
  await $.store.set(KEY_PREFIX + sessionId, at)
  toast($, `Goon will continue this session at ${new Date(at).toISOString().slice(11, 16)} UTC`)
}

// The presets one page at a time: the default first, then "More presets…" while some are left.
const askMessage = async ($: EngineInterface, { message, presets }: Plan) => {
  const options = [message, ...presets.filter(preset => preset !== message)]
  const question = `What should Goon send this session when the limit resets (dismiss to keep "${message}")?`
  for (let from = 0; ; ) {
    const rest = options.slice(from)
    const shown = rest.length <= PAGE ? rest : rest.slice(0, PAGE - 1)
    const labels = shown.map((text, i) => (from + i === 0 ? `${text} (default)` : text))
    const answer = await $.ui.ask(question, { options: shown.length < rest.length ? [...labels, MORE] : labels, header: `${DOG} Goon` })
    if (answer === MORE) {
      from += shown.length
      continue
    }
    const picked = labels.indexOf(answer)
    if (picked === -1) return answer.trim() === '' ? undefined : answer // typed under Other
    return from + picked === 0 ? undefined : shown[picked]
  }
}

// A choice left from an earlier interruption is dropped, then the person picks one for this.
const chooseMessage = async ($: EngineInterface, sessionId: string, seen: number) => {
  await goon($, 'command', 'session', sessionId, 'reset')
  const { plan } = await planFor($, sessionId)
  if (plan === undefined) return
  const answer = await askMessage($, plan).catch(() => undefined) // dismissed, or nobody to ask
  if (answer === undefined || turns !== seen) return
  toast($, (await goon($, 'command', 'session', sessionId, 'message', answer)).stdout.trim())
}

// The turn that hit the limit ended with an API error; a newer turn means the person got there first.
const onLimit = async ($: EngineInterface) => {
  const seen = turns
  const sessionId = await $.session.id()
  const at = await resumeAt($, sessionId)
  if (at === undefined || turns !== seen) return
  await arm($, sessionId, at)
  await goon($, 'track', '--session', sessionId, '--resume-at', String(Math.floor(at / 1000))) // for /goon list
  await chooseMessage($, sessionId, seen)
}

type LastCall = { notedAt: number; resetsAt: string; choice: string; answeredAt: number }

const readLastCall = (text: string): LastCall | undefined => {
  try {
    const { notedAt, resetsAt, choice, answeredAt } = JSON.parse(text)
    return typeof notedAt === 'number' && typeof resetsAt === 'string' && typeof choice === 'string' ? { notedAt, resetsAt, choice, answeredAt: Number(answeredAt) || 0 } : undefined
  } catch {
    return undefined
  }
}

const lastCallPath = async ($: EngineInterface, sessionId: string) => {
  const home = (await $.env.get('USERPROFILE')) ?? (await $.env.get('HOME'))
  return `${(await $.env.get('CLAUDE_CONFIG_DIR')) ?? `${home}/.claude`}/last-call/${sessionId}.json`
}

// Timelord's Last call asks, once the turn has ended, what to do at the reset; Goon carries out "here" and "fresh".
// The answer can change while the session stays open (Timelord's bell cancels it or asks again): each new one is acted on.
const watchLastCall = async ($: EngineInterface, seen: number) => {
  const sessionId = await $.session.id()
  const path = await lastCallPath($, sessionId)
  let handled = ''
  let isContinuing = false
  while (turns === seen && (await $.fs.exists(path))) {
    const marker = readLastCall(await $.fs.read(path))
    if (!marker || marker.notedAt < turnStartedAt || Date.parse(marker.resetsAt) < (await $.clock.now())) return
    const answer = `${marker.choice}@${marker.answeredAt}`
    if (marker.choice !== 'ask' && answer !== handled) {
      handled = answer
      if (marker.choice === 'here' || marker.choice === 'fresh') {
        isContinuing = true
        await onLastCall($, sessionId, marker.choice, seen)
      } else if (isContinuing) {
        isContinuing = false
        await disarm($, sessionId)
        toast($, 'Last call cancelled: this session will not be continued')
      }
    }
    const pollMs = handled === '' ? LAST_CALL_POLL_MS : LAST_CALL_SLOW_POLL_MS
    await new Promise(resolve => $.clock.after(pollMs, () => resolve(undefined)))
  }
}

// goon.py registers the session for its reset either way: a closed session is resumed or restarted from there.
const onLastCall = async ($: EngineInterface, sessionId: string, choice: string, seen: number) => {
  const { exitCode, stdout } = await goon($, 'lastcall', '--session', sessionId, '--quiet', quietHours)
  if (exitCode !== 0 || !stdout.trim() || turns !== seen) return
  const at = Number(JSON.parse(stdout).resumeAt) * 1000
  if (choice === 'here') return arm($, sessionId, at)
  toast($, `Goon will go on with this work in a fresh session at ${new Date(at).toISOString().slice(11, 16)} UTC`)
}

// A Last call's handover, put in this session's prompt box to read over before sending; shown in full when it cannot be.
const continueByHand = async ($: EngineInterface, target: string) => {
  const { exitCode, stdout } = await goon($, 'continue', '--session', await $.session.id(), '--target', target)
  if (exitCode !== 0) return 'Goon could not read the Last calls.'
  const { prompt, title, said } = JSON.parse(stdout) as { prompt?: string; title?: string; said?: string }
  if (!prompt) return said ?? 'No Last call to continue.'
  // An older Claude Code has no prompt.fill: the call throws before it returns a promise.
  const filled = await Promise.resolve()
    .then(() => $.prompt.fill({ text: prompt }))
    .catch(() => ({ isFilled: false }))
  if (filled.isFilled) return `The handover of "${title}" is in the prompt box: read it over, then send it.`
  return `Send this to go on with "${title}":\n\n${prompt}`
}

// A reopened session has no timer: the stored resume time re-arms it, and stale ones are dropped.
const restore = async ($: EngineInterface) => {
  const sessionId = await $.session.id()
  const now = await $.clock.now()
  for (const key of await $.store.keys()) {
    if (!key.startsWith(KEY_PREFIX)) continue
    const at = Number(await $.store.get(key))
    if (key === KEY_PREFIX + sessionId && at > now) await arm($, sessionId, at)
    else if (key === KEY_PREFIX + sessionId || at + STALE_MS < now) await $.store.delete(key)
  }
}

export const register: Register = (on, options) => {
  python = undefined
  quietHours = String(options.quiet_hours ?? '')
  optionEnv = Object.fromEntries(
    Object.entries(options).flatMap(([name, value]) => {
      const text = String(value ?? '').trim()
      return text === '' ? [] : [[`CLAUDE_PLUGIN_OPTION_${name.toUpperCase()}`, text]]
    }),
  )
  skipWhileTyping = options.skip_while_typing !== false

  // Second path for the StopFailure hook, with no shell; Claude Code skips it under an org's cc-plugin-sec-default,
  // so hooks.json carries the command hook too and the script runs once for both.
  on('classic.StopFailure', async ($, e, next) => {
    if (e.error === 'rate_limit') await goonWith($, [], JSON.stringify(e)).catch(() => undefined)
    return next(e)
  }).catch(($, e, next) => next(e))

  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'goon',
      description: 'Turn Goon on or off, choose what it sends each session, or set up its ntfy topic',
      argumentHint: 'on|off|status|list|presets|preset|message|session|topic|test|continue',
    })
    const started = await next(e)
    void restore($).catch(error => $.ui.log(`goon: restore failed: ${error}`, { to: 'debug' }))
    return started
  }).catch(($, e, next) => next(e))

  on('command.run', { command: 'goon' }, async ($, e) => {
    const args = e.args.trim()
    const words = args.split(/\s+/).filter(Boolean)
    const word = words.join(' ')
    if (['topic', 'topic new', 'test'].includes(word)) return { text: (await goonWith($, words)).stdout.trim() }
    if (words[0] === 'continue') return { text: await continueByHand($, words.slice(1).join(' ')) }
    if (['on', 'off', 'status', ''].includes(word)) return { text: (await goon($, 'power', word || 'status')).stdout.trim() }
    const forwarded = /^session\s+this\b/i.test(args) ? args.replace(/^session\s+this\b/i, `session ${await $.session.id()}`) : args
    return { text: (await goon($, 'command', forwarded)).stdout.trim() }
  })

  on('turn.complete', async ($, e, next) => {
    if (e.agentId === undefined && e.reason === 'error') {
      void onLimit($).catch(error => $.ui.log(`goon: could not arm: ${error}`, { to: 'debug' }))
    } else if (e.agentId === undefined && watchedTurn !== turns) {
      const seen = (watchedTurn = turns)
      void watchLastCall($, seen)
        .catch(error => $.ui.log(`goon: Last call: ${error}`, { to: 'debug' }))
        .finally(() => {
          if (watchedTurn === seen) watchedTurn = -1
        })
    }
    return next(e)
  }).catch(($, e, next) => next(e))

  on('prompt.submit', async ($, e, next) => {
    isNextTurnAutomated = AUTOMATED_ORIGINS.includes(e.origin?.kind ?? '')
    return next(e)
  }).catch(($, e, next) => next(e))

  on('turn.start', async ($, e, next) => {
    const isAutomated = isNextTurnAutomated
    if (e.agentId === undefined) isNextTurnAutomated = false // a subagent's turn in between leaves it to the main one
    if (e.agentId === undefined && !isAutomated) {
      turns += 1
      turnStartedAt = await $.clock.now()
      await disarm($, await $.session.id())
    }
    return next(e)
  }).catch(($, e, next) => next(e))

  on('session.end', async ($, e, next) => {
    timer?.cancel()
    timer = undefined
    if (e.reason === 'clear') await $.store.delete(KEY_PREFIX + (await $.session.id()))
    return next(e)
  }).catch(($, e, next) => next(e))
}
