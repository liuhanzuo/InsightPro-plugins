/**
 * Zero-dependency Pi package helpers for InsightPro.
 * Pure Node ESM so candidate-path extraction, fail-open artifact validation,
 * and `tool_result` patching can be verified directly without the Pi runtime.
 */
import { execFile } from 'node:child_process'
import { isAbsolute, join } from 'node:path'

const WRITE_TOOLS = new Set(['write', 'edit'])
const ARTIFACT_SEGMENT_RE = /(?:^|\/)tasks\/[^/]+\/(?:ideas|blueprints|reviews)\//
const VALIDATION_TIMEOUT_MS = 15_000
const VALIDATION_MAX_BUFFER = 1024 * 1024

function isCandidateArtifactPath(rawPath) {
  if (typeof rawPath !== 'string') return false
  const trimmed = rawPath.trim()
  if (!trimmed || !trimmed.toLowerCase().endsWith('.json')) return false
  const normalized = trimmed.replace(/\\/g, '/')
  return ARTIFACT_SEGMENT_RE.test(normalized)
}

/**
 * Extract the candidate InsightPro task JSON path from a Pi `write`/`edit` tool input.
 * Returns `[]` quickly for unrelated tools/files so Python is never spawned on normal edits.
 */
export function extractCandidatePaths(toolName, input) {
  const name = String(toolName || '').trim().toLowerCase()
  if (!WRITE_TOOLS.has(name) || !input || typeof input !== 'object') return []

  for (const candidate of [input.path, input.file_path, input.filePath]) {
    if (typeof candidate === 'string' && candidate.trim()) {
      const trimmed = candidate.trim()
      return isCandidateArtifactPath(trimmed) ? [trimmed] : []
    }
  }
  return []
}

/**
 * Run the shared stdlib validator hook on a single candidate path (strictly fail-open).
 */
export function runArtifactValidation(pluginRoot, filePath, { cwd, pythonBin = 'python3', signal } = {}) {
  if (typeof filePath !== 'string' || !filePath.trim()) return Promise.resolve(null)
  const trimmed = filePath.trim()
  const resolvedPath = (cwd && !isAbsolute(trimmed)) ? join(cwd, trimmed) : trimmed
  const scriptPath = join(pluginRoot, 'hooks', 'validate_artifact.py')
  const payload = JSON.stringify({ file_path: resolvedPath, ...(cwd ? { cwd } : {}) })

  return new Promise((resolvePromise) => {
    let child
    try {
      const opts = {
        timeout: VALIDATION_TIMEOUT_MS,
        maxBuffer: VALIDATION_MAX_BUFFER,
        windowsHide: true,
      }
      if (signal) opts.signal = signal
      child = execFile(
        pythonBin,
        [scriptPath],
        opts,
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
 * Append validation summaries to a Pi `tool_result` event while preserving `structuredContent`.
 * Returns `undefined` when there are no non-empty summaries so Pi leaves the result untouched.
 */
export function appendValidationToToolResult(event, summaries) {
  if (!Array.isArray(summaries)) return undefined
  const clean = summaries.filter((s) => typeof s === 'string' && s.trim())
  if (clean.length === 0) return undefined

  const block = { type: 'text', text: `[InsightPro Validation]\n${clean.join('\n')}` }
  const existing = Array.isArray(event?.content) ? event.content : []
  const patch = { content: [...existing, block] }
  if (event && Object.prototype.hasOwnProperty.call(event, 'structuredContent') && event.structuredContent !== undefined) {
    patch.structuredContent = event.structuredContent
  }
  return patch
}
