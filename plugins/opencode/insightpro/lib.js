/**
 * Zero-dependency OpenCode v2 plugin helpers for InsightPro.
 * Pure Node/Bun ESM so skill loading, path extraction, and fail-open validation
 * can be verified directly without the OpenCode host runtime.
 */
import { execFile } from 'node:child_process'
import { readFile } from 'node:fs/promises'
import { isAbsolute, join, resolve, sep } from 'node:path'

const SKILL_NAME = 'insightpro'
const FRONTMATTER_RE = /^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/u
const PATCH_FILE_RE = /^\*\*\* (?:Add File|Update File|Move to):\s*(.+?)\s*$/gm
const WRITE_TOOLS = new Set(['write', 'edit', 'write_file', 'edit_file', 'multiedit'])
const PATCH_TOOLS = new Set(['patch', 'apply_patch'])
const ARTIFACT_SEGMENT_RE = /(?:^|\/)tasks\/[^/]+\/(?:ideas|blueprints|reviews)\//
const MAX_CANDIDATES = 10
const VALIDATION_TIMEOUT_MS = 15_000
const VALIDATION_MAX_BUFFER = 1024 * 1024

/**
 * Strip YAML frontmatter from SKILL.md and combine with generated `skill_metadata.json`.
 */
export function parseSkillMarkdown(raw, meta = null, filePath = 'SKILL.md') {
  const match = FRONTMATTER_RE.exec(String(raw || ''))
  if (!match) {
    throw new Error(`opencode-plugin-insightpro: ${filePath} has no YAML frontmatter`)
  }
  const fm = match[1]
  let skillName = (meta && typeof meta.name === 'string' && meta.name.trim()) || ''
  let description = (meta && typeof meta.description === 'string' && meta.description.trim()) || ''

  if (!skillName) {
    const nameMatch = /^name:\s*(?:"([^"]+)"|'([^']+)'|([^\n>|][^\n]*))$/mu.exec(fm)
    skillName = (nameMatch && (nameMatch[1] || nameMatch[2] || nameMatch[3]) || SKILL_NAME).trim()
  }
  if (!description) {
    const descMatch = /^description:\s*(?:"([^"]+)"|'([^']+)'|([^\n>|][^\n]*))$/mu.exec(fm)
    if (descMatch) {
      description = (descMatch[1] || descMatch[2] || descMatch[3] || '').trim()
    }
  }
  if (!description) {
    throw new Error(`opencode-plugin-insightpro: ${filePath} lacks skill description metadata`)
  }
  return {
    name: skillName,
    description,
    content: String(raw).slice(match[0].length).trim(),
  }
}

/**
 * Load InsightPro `SKILL.md` and append resolved local CLI/reference paths.
 */
export async function loadInsightProSkill(pluginRoot) {
  const skillDir = join(pluginRoot, 'skills', SKILL_NAME)
  const skillFile = join(skillDir, 'SKILL.md')
  const metaFile = join(skillDir, 'resources', 'skill_metadata.json')
  const raw = await readFile(skillFile, 'utf8')

  let meta = null
  try {
    meta = JSON.parse(await readFile(metaFile, 'utf8'))
  } catch {
    // Fallback to frontmatter metadata if skill_metadata.json is absent.
  }

  const parsed = parseSkillMarkdown(raw, meta, skillFile)
  const normSkillDir = skillDir.split(sep).join('/')
  const cliPath = join(skillDir, 'scripts', 'insightpro_cli.py').split(sep).join('/')
  const refsDir = join(skillDir, 'references').split(sep).join('/')
  const runtimeBlock = [
    '## Resolved OpenCode Runtime Paths',
    '',
    `- \`skill_dir\`: \`${normSkillDir}\``,
    `- \`cli_path\`: \`python3 "${cliPath}"\``,
    `- \`references_dir\`: \`${refsDir}\``,
  ].join('\n')

  return {
    id: SKILL_NAME,
    name: parsed.name,
    description: parsed.description,
    autoinvoke: true,
    path: skillFile,
    content: `${parsed.content}\n\n${runtimeBlock}`,
  }
}

function isCandidateArtifactPath(rawPath) {
  if (typeof rawPath !== 'string') return false
  const trimmed = rawPath.trim()
  if (!trimmed || !trimmed.toLowerCase().endsWith('.json')) return false
  const normalized = trimmed.replace(/\\/g, '/')
  return ARTIFACT_SEGMENT_RE.test(normalized)
}

/**
 * Extract deduplicated candidate InsightPro task JSON paths from an OpenCode tool call.
 * Returns `[]` quickly for unrelated files so Python is never spawned on normal edits.
 */
export function extractCandidatePaths(toolName, input) {
  const name = String(toolName || '').trim().toLowerCase()
  if (!input || typeof input !== 'object') return []

  const rawPaths = []
  if (WRITE_TOOLS.has(name)) {
    for (const candidate of [input.path, input.filePath, input.file_path]) {
      if (typeof candidate === 'string' && candidate.trim()) {
        rawPaths.push(candidate)
        break
      }
    }
  } else if (PATCH_TOOLS.has(name)) {
    if (typeof input.patchText === 'string') {
      PATCH_FILE_RE.lastIndex = 0
      let match
      while ((match = PATCH_FILE_RE.exec(input.patchText)) !== null) {
        if (match[1]) rawPaths.push(match[1])
      }
    }
  } else {
    return []
  }

  const seen = new Set()
  const out = []
  for (const raw of rawPaths) {
    if (!isCandidateArtifactPath(raw)) continue
    const trimmed = raw.trim()
    if (!seen.has(trimmed)) {
      seen.add(trimmed)
      out.push(trimmed)
      if (out.length >= MAX_CANDIDATES) break
    }
  }
  return out
}

/**
 * Run the shared stdlib validator hook on a single candidate path (strictly fail-open).
 */
export function runArtifactValidation(pluginRoot, filePath, { cwd, pythonBin = 'python3' } = {}) {
  if (typeof filePath !== 'string' || !filePath.trim()) return Promise.resolve(null)
  const trimmed = filePath.trim()
  const resolvedPath = (cwd && !isAbsolute(trimmed)) ? resolve(cwd, trimmed) : trimmed
  const scriptPath = join(pluginRoot, 'hooks', 'validate_artifact.py')
  const payload = JSON.stringify({ file_path: resolvedPath, ...(cwd ? { cwd } : {}) })

  return new Promise((resolvePromise) => {
    let child
    try {
      child = execFile(
        pythonBin,
        [scriptPath],
        {
          timeout: VALIDATION_TIMEOUT_MS,
          maxBuffer: VALIDATION_MAX_BUFFER,
          windowsHide: true,
        },
        (err, stdout) => {
          if (err || !stdout) {
            resolvePromise(null)
            return
          }
          try {
            const parsed = JSON.parse(String(stdout).trim())
            const summary = parsed && typeof parsed.summary === 'string' ? parsed.summary.trim() : ''
            resolvePromise(summary || null)
          } catch {
            resolvePromise(null)
          }
        },
      )
      if (child.stdin) {
        child.stdin.on('error', () => {})
        child.stdin.end(payload)
      }
    } catch {
      resolvePromise(null)
    }
  })
}

/**
 * Append validation summaries to an OpenCode v2 `Tool.Result` without losing existing fields.
 */
export function appendValidationToResult(result, summaries) {
  if (!Array.isArray(summaries)) return result
  const clean = summaries.filter((s) => typeof s === 'string' && s.trim())
  if (clean.length === 0) return result

  const block = `[InsightPro Validation]\n${clean.join('\n')}`
  if (typeof result === 'string') {
    return result ? `${result}\n\n${block}` : block
  }
  const base = result && typeof result === 'object' ? result : {}
  if (Array.isArray(base.content)) {
    return { ...base, content: [...base.content, { type: 'text', text: block }] }
  }
  if (typeof base.content === 'string') {
    return { ...base, content: base.content ? `${base.content}\n\n${block}` : block }
  }
  return { ...base, content: block }
}
