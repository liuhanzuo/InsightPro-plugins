/**
 * Zero-dependency DeepSeek Harness (DSH) Cordis skill provider for InsightPro.
 * Reads generated discovery metadata (`skill_metadata.json`) and exposes `SKILL.md` to `ctx.skills`.
 */
import { readFile } from 'node:fs/promises'
import { isAbsolute, join, resolve, sep } from 'node:path'
import { fileURLToPath } from 'node:url'

const SKILL_NAME = 'insightpro'
const DEFAULT_SKILL_RANK = 600
const FRONTMATTER_RE = /^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/u

export const name = 'insightpro'
export const inject = ['skills']

/**
 * Strip YAML frontmatter from SKILL.md and combine with generated `skill_metadata.json`.
 */
export function parseSkillMarkdown(raw, meta = null, filePath = 'SKILL.md') {
  const match = FRONTMATTER_RE.exec(raw)
  if (!match) {
    throw new Error(`dsh-plugin-insightpro: ${filePath} has no YAML frontmatter`)
  }
  let skillName = meta?.name || SKILL_NAME
  let description = meta?.description || ''

  if (!description) {
    const descMatch = /^description:\s*(?:"([^"]+)"|'([^']+)'|([^\n>|][^\n]*))$/mu.exec(match[1])
    if (descMatch) {
      description = (descMatch[1] || descMatch[2] || descMatch[3] || '').trim()
    }
  }
  if (!description || typeof description !== 'string') {
    throw new Error(`dsh-plugin-insightpro: ${filePath} lacks skill description metadata`)
  }
  return {
    name: skillName,
    description,
    content: raw.slice(match[0].length).trim(),
  }
}

function persistentReadFailure(error) {
  const code = error && typeof error === 'object' && 'code' in error ? error.code : undefined
  return code === 'ENOENT' || code === 'ENOTDIR'
}

export function apply(ctx, config = {}) {
  const assetRoot = config.assetRoot
    ? resolve(String(config.assetRoot))
    : fileURLToPath(new URL('./skills/', import.meta.url))
  if (!isAbsolute(assetRoot)) {
    throw new Error('dsh-plugin-insightpro: assetRoot must be an absolute directory')
  }
  const configuredRank = Number.isFinite(Number(config.rank)) ? Number(config.rank) : DEFAULT_SKILL_RANK

  let lastFailure = null

  async function readInsightProSkill(signal) {
    const skillDir = join(assetRoot, SKILL_NAME)
    const skillFile = join(skillDir, 'SKILL.md')
    const metaFile = join(skillDir, 'resources', 'skill_metadata.json')
    let raw
    try {
      raw = await readFile(skillFile, { encoding: 'utf8', ...(signal ? { signal } : {}) })
    } catch (error) {
      if (signal?.aborted === true) throw error
      const msg = String(error)
      if (lastFailure !== msg) {
        lastFailure = msg
        ctx.logger?.warn?.(`dsh-plugin-insightpro: skill "${SKILL_NAME}" unavailable: ${msg}`)
      }
      return { kind: 'failed', error, persistent: persistentReadFailure(error) }
    }

    let meta = null
    try {
      const rawMeta = await readFile(metaFile, { encoding: 'utf8', ...(signal ? { signal } : {}) })
      meta = JSON.parse(rawMeta)
    } catch (error) {
      if (signal?.aborted === true) throw error
      // Fallback to frontmatter extraction when standalone assetRoot omits resources/skill_metadata.json
    }

    try {
      const parsed = parseSkillMarkdown(raw, meta, skillFile)
      lastFailure = null
      return { kind: 'loaded', skillDir, skillFile, ...parsed }
    } catch (error) {
      const msg = String(error)
      if (lastFailure !== msg) {
        lastFailure = msg
        ctx.logger?.warn?.(`dsh-plugin-insightpro: invalid SKILL.md: ${msg}`)
      }
      return { kind: 'failed', error, persistent: true }
    }
  }

  return ctx.skills.registerProvider(control => ({
    name: 'dsh-insightpro',
    async list(options = {}) {
      const res = await readInsightProSkill(options.signal)
      if (res.kind === 'failed') {
        return { candidates: [], complete: res.persistent }
      }
      return {
        candidates: [
          {
            name: res.name,
            description: res.description,
            invocation: { modelInvocable: true, userInvocable: true },
            provider: 'dsh-insightpro',
            source: 'bundled',
            rank: configuredRank,
            resourceBase: { kind: 'directory', path: res.skillDir.split(sep).join('/') },
            locator: res.skillFile,
            path: res.skillFile,
          },
        ],
        complete: true,
      }
    },
    async get(candidate, options = {}) {
      const { rank: _rank, locator: _locator, ...summary } = candidate
      const res = await readInsightProSkill(options.signal)
      if (res.kind === 'failed') {
        if (!res.persistent) throw res.error
        control?.invalidate?.()
        return undefined
      }
      const cliPath = join(res.skillDir, 'scripts', 'insightpro_cli.py').split(sep).join('/')
      const refsDir = join(res.skillDir, 'references').split(sep).join('/')
      const runtimeBlock = [
        '## Resolved DSH Runtime Paths',
        '',
        `- \`skill_dir\`: \`${res.skillDir.split(sep).join('/')}\``,
        `- \`cli_path\`: \`python3 "${cliPath}"\``,
        `- \`references_dir\`: \`${refsDir}\``,
      ].join('\n')
      return { ...summary, content: `${res.content}\n\n${runtimeBlock}` }
    },
  }))
}
